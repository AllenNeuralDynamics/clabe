"""The host role: list experiment repositories and run one experiment at a time in its repository's environment."""

import contextlib
import datetime
import json
import logging
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from .._process import NO_WINDOW, Job, popen_in_job
from ..server import free_port
from ..server._server import ANNOUNCE_ENV
from ..versions import VersionError
from ..workflow import ExperimentListing
from . import _terminal
from ._settings import MAIN_FILE, DaemonSettings, RepositoryConfig
from ._versions import CheckedOut, Versions, version_of

logger = logging.getLogger(__name__)

#: Seconds to wait for a repository to list its experiments (a first `uv run` may install its environment).
LIST_TIMEOUT = 300.0
#: Seconds between checks for ended runs to archive.
ARCHIVE_INTERVAL = 3.0
#: How many of the latest launched runs a (re)started daemon looks at, to archive those that ended unarchived.
RECOVERED_RUNS = 20
#: Days the files of launched runs are kept in the runs directory.
RUNS_KEPT_DAYS = 30


def default_runs_directory() -> Path:
    """Where launched runs' files go by default: ``%LOCALAPPDATA%\\clabe\\runs``, next to the daemon's log. Not the
    temporary folder: a cleanup there (e.g. Storage Sense) would delete a going run's files, and the daemon would
    no longer reach it."""
    from ._install import default_working_directory

    return default_working_directory() / "runs"


class HostError(Exception):
    """A request the host cannot honour; ``status`` is the HTTP status to answer with."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


class RepositoryInfo(BaseModel):
    """A configured repository."""

    name: str
    path: str
    exists: bool


#: What a launched run shows on the rig's screen, besides being served to browsers: nothing, the terminal UI in a
#: console window, or the run's page in the rig's default browser.
Frontend = Literal["none", "tui", "browser"]


class LaunchBody(BaseModel):
    """Which experiment to run."""

    repository: str
    file: str = MAIN_FILE
    experiment: str | None = None
    frontend: Frontend = Field(
        default="none", description="What the run shows on the rig: nothing, the terminal UI (tui), or the browser"
    )
    window: bool = Field(
        default=True,
        description="With the terminal UI: open a window on the rig showing it (false: whoever launched shows it)",
    )
    from_rig: bool = Field(default=False, description="Launched at the rig (its desktop icon) rather than remotely")
    arguments: list[str] = Field(default_factory=list, description="More `clabe run` arguments")
    ref: str | None = Field(
        default=None, description="The version to run, ready to start: a tag or a commit (prod without one)"
    )


class AttachBody(BaseModel):
    """A run started on this machine outside the daemon (e.g. from a terminal), announcing itself."""

    port: int
    token: str | None = None
    pid: int
    repository: str
    file: str = MAIN_FILE
    experiment: str | None = None
    record_dir: str | None = Field(
        default=None, description="The run's record directory: archived as a session once the run has ended"
    )


class RunInfo(BaseModel):
    """The run the host launched last."""

    repository: str
    file: str
    experiment: str | None
    version: str | None = Field(default=None, description="The version it runs, when it is not prod")
    status: Literal["starting", "running", "exited"]
    started_at: datetime.datetime
    pid: int
    origin: Literal["daemon", "terminal"] = "daemon"
    from_rig: bool = Field(default=False, description="Launched at the rig rather than remotely")
    terminal: bool = Field(default=False, description="It shows the terminal UI, which a window on the rig can show")
    port: int | None = None
    exit_code: int | None = None
    log_tail: list[str] = []


def ip_address() -> str | None:
    """This machine's IPv4 address (that of the interface with the default route), or ``None`` when it has none."""
    import socket

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("10.255.255.255", 1))  # UDP: sends nothing, only picks the outgoing interface
            return probe.getsockname()[0]
    except OSError:
        pass
    try:
        address = socket.gethostbyname(socket.gethostname())
    except OSError:
        return None
    return None if address.startswith("127.") else address


class HostInfo(BaseModel):
    """Who the host is and whether it is busy."""

    hostname: str
    ip: str | None = Field(default=None, description="This machine's IPv4 address, if it has one")
    clabe_version: str
    terminals: bool = Field(
        default=False, description="Runs launched here can show the terminal UI in windows that close and reopen"
    )
    status: Literal["idle", "busy", "leased"]
    run: RunInfo | None
    leased_by: str | None = None
    preparing: str | None = Field(
        default=None, description="The version being prepared, reset or repaired: nothing can be launched meanwhile"
    )
    reports_waiting: int = Field(default=0, description="Issue reports on this machine, not collected by the hub yet")
    sessions_waiting: int = Field(
        default=0, description="Archives of ended sessions on this machine, not collected by the hub yet"
    )


class _Launched:
    """A `clabe run` process started by the host (directly, or under a terminal host), or found again after a
    daemon restart (then only known by its process id)."""

    def __init__(
        self,
        body: LaunchBody,
        process: subprocess.Popen | None,
        log: Path,
        announce: Path,
        token: str,
        *,
        pid: int | None = None,
        job: Job | None = None,
        terminal: Path | None = None,
        terminal_token: str | None = None,
        started_at: datetime.datetime | None = None,
        commit: str | None = None,
        version: str | None = None,
    ) -> None:
        self.body = body
        self.commit = commit  # the version it was launched in, unless prod
        self.version = version
        self.checked_out: CheckedOut | None = None
        self.process = process
        self.pid = process.pid if process is not None else int(pid or 0)
        self.log = log
        self.announce = announce
        self.token = token
        self.job = job
        self.terminal = terminal
        self.terminal_token = terminal_token
        self.started_at = started_at or datetime.datetime.now(datetime.UTC)
        self.port: int | None = None
        self.stopped = False  # the daemon stopped it (see Host.stop)
        self.origin: Literal["daemon", "terminal"] = "daemon"

    def alive(self) -> bool:
        """Whether the run's process is still going."""
        return self.process.poll() is None if self.process is not None else pid_alive(self.pid)

    def ended(self) -> bool:
        """Whether the run's process is gone (its session can be archived)."""
        return not self.alive()

    def record_dir(self) -> Path | None:
        """The run's record directory, as its server announced it."""
        try:
            value = json.loads(self.announce.read_text(encoding="utf-8")).get("record_dir")
        except (ValueError, OSError, AttributeError):
            return None
        return Path(value) if value else None

    @property
    def archived_marker(self) -> Path:
        """Exists once the run's session is archived (a restarted daemon does not archive it twice)."""
        return self.announce.with_suffix(".archived")

    def exit_code(self) -> int | None:
        """The run's exit code, once it has ended and when it is known."""
        return self.process.poll() if self.process is not None else None

    def poll_port(self) -> int | None:
        """The run server's port, once it has announced it."""
        if self.port is None and self.announce.is_file():
            try:
                self.port = int(json.loads(self.announce.read_text(encoding="utf-8"))["port"])
            except (ValueError, KeyError, OSError):
                return None
        return self.port

    def terminal_address(self) -> tuple[int, str] | None:
        """Where windows reach the run's terminal UI (port and token), once its host listens."""
        if self.terminal is None or self.terminal_token is None or not self.terminal.is_file():
            return None
        try:
            return int(json.loads(self.terminal.read_text(encoding="utf-8"))["port"]), self.terminal_token
        except (ValueError, KeyError, OSError):
            return None

    def kill(self) -> None:
        """Ends the run's process and every process it started (but those started to outlive it)."""
        if self.job is not None:
            self.job.terminate()
        else:  # found again after a restart: its job is gone, its processes are not
            for pid in (_announced_pid(self.announce), self.pid):
                if pid:
                    terminate_pid(pid)
        if self.process is not None and self.process.poll() is None:
            self.process.kill()

    def info(self, tail: int = 40) -> RunInfo:
        """The run's state, with the end of its output."""
        alive = self.alive()
        port = self.poll_port()
        if self.version is None and port is not None:  # another version may have taken over (`clabe run`)
            self.version = version_of(self.record_dir())
        status = "exited" if not alive else "running" if port is not None else "starting"
        try:
            lines = self.log.read_text(encoding="utf-8", errors="replace").splitlines()[-tail:] if tail else []
        except OSError:
            lines = []
        return RunInfo(
            repository=self.body.repository,
            file=self.body.file,
            experiment=self.body.experiment,
            version=self.version,
            status=status,
            started_at=self.started_at,
            pid=self.pid,
            from_rig=self.body.from_rig,
            terminal=self.terminal is not None,
            port=port,
            exit_code=None if alive else self.exit_code(),
            log_tail=lines,
        )

    def record(self) -> dict:
        """What a restarted daemon needs to find this run again."""
        return {
            "body": self.body.model_dump(),
            "pid": self.pid,
            "log": str(self.log),
            "announce": str(self.announce),
            "token": self.token,
            "terminal": str(self.terminal) if self.terminal else None,
            "terminal_token": self.terminal_token,
            "started_at": self.started_at.isoformat(),
            "commit": self.commit,
            "version": self.version,
        }

    @classmethod
    def from_record(cls, record: dict) -> "_Launched":
        """A run a previous daemon launched, from its `record`."""
        return cls(
            LaunchBody.model_validate(record["body"]),
            None,
            Path(record["log"]),
            Path(record["announce"]),
            record["token"],
            pid=int(record["pid"]),
            terminal=Path(record["terminal"]) if record.get("terminal") else None,
            terminal_token=record.get("terminal_token"),
            started_at=datetime.datetime.fromisoformat(record["started_at"]),
            commit=record.get("commit"),
            version=record.get("version"),
        )


def _announced_pid(announce: Path) -> int | None:
    """The process id a run server announced (the ``clabe run`` process itself)."""
    try:
        return int(json.loads(announce.read_text(encoding="utf-8"))["pid"])
    except (ValueError, KeyError, OSError):
        return None


class _Attached:
    """A run started outside the daemon that announced itself; followed until its process ends or it withdraws."""

    def __init__(self, body: AttachBody) -> None:
        self.body = body
        self.token = body.token
        self.version = version_of(self.record_dir())
        self.port: int | None = body.port
        self.started_at = datetime.datetime.now(datetime.UTC)
        self.stopped = False
        self.origin: Literal["daemon", "terminal"] = "terminal"

    def alive(self) -> bool:
        """Whether the run's process is still going (and it has not withdrawn)."""
        return self.port is not None and pid_alive(self.body.pid)

    def ended(self) -> bool:
        """Whether the run's process is gone (it withdraws a moment before it ends)."""
        return not pid_alive(self.body.pid)

    def record_dir(self) -> Path | None:
        """The run's record directory, as it announced it."""
        return Path(self.body.record_dir) if self.body.record_dir else None

    def exit_code(self) -> int | None:
        """Not known: the run is not the daemon's child."""
        return None

    def poll_port(self) -> int | None:
        """The run server's port."""
        return self.port

    def kill(self) -> None:
        """Ends the run's process (it takes the processes it started with it)."""
        terminate_pid(self.body.pid)

    def info(self, tail: int = 40) -> RunInfo:
        """The run's state (its output is in its own terminal)."""
        return RunInfo(
            repository=self.body.repository,
            file=self.body.file,
            experiment=self.body.experiment,
            version=self.version,
            status="running" if self.alive() else "exited",
            started_at=self.started_at,
            pid=self.body.pid,
            origin="terminal",
            from_rig=True,
            port=self.port,
        )


def terminate_pid(pid: int) -> None:
    """Ends process ``pid`` (a ``clabe run`` process takes the processes it started with it)."""
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(0x0001, False, pid)  # PROCESS_TERMINATE
        if handle:
            kernel32.TerminateProcess(handle, 1)
            kernel32.CloseHandle(handle)
        return
    import signal

    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def pid_alive(pid: int) -> bool:
    """Whether process ``pid`` is running (without signalling it: on Windows, ``os.kill`` would end it)."""
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def run_arguments(body: LaunchBody, port: int, token: str) -> list[str]:
    """The ``clabe run`` arguments of a launched run: served on ``port`` with ``token``, showing ``body.frontend``."""
    frontend = "tui" if body.frontend == "tui" else "headless"
    args = ["run", body.file, "--frontend", frontend, "--serve", "--host", "127.0.0.1"]
    args += ["--port", str(port), f"--token={token}", "--single-session"]  # "=": a token may start with "-"
    if body.frontend == "browser":
        args.append("--open-browser")
    if body.experiment:
        args += ["--experiment-name", body.experiment]
    return args + body.arguments


def _python() -> str:
    """The Python of this environment with a console (the daemon itself may run windowless, as pythonw)."""
    executable = Path(sys.executable)
    console = executable.with_name("python.exe")
    return str(console if executable.name.lower() == "pythonw.exe" and console.is_file() else executable)


def open_window() -> None:
    """Opens a window on this machine's screen showing the current run's terminal UI (`clabe daemon view`)."""
    flags = subprocess.CREATE_NEW_CONSOLE | subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
    try:
        subprocess.Popen([_python(), "-m", "clabe", "daemon", "view"], creationflags=flags | 0x01000000)
    except PermissionError:  # not allowed out of the daemon's job: fine, the daemon's job never ends its children
        subprocess.Popen([_python(), "-m", "clabe", "daemon", "view"], creationflags=flags)


class Host:
    """Lists the configured repositories and runs one experiment at a time.

    A run is started as ``clabe run <file> --serve`` in the repository's own environment (``settings.command``),
    bound to localhost with a token only the host knows; the daemon proxies it. It runs headless, or, showing the
    terminal UI, under a terminal host (see `clabe.daemon._terminal`) that windows on the rig show and leave. Each
    run is in a job, so stopping it ends what it started. A restarted daemon finds the run it had launched again.
    """

    def __init__(self, settings: DaemonSettings, *, leased_by: Callable[[], str | None] = lambda: None) -> None:
        self.settings = settings
        self._leased_by = leased_by
        self._lock = threading.Lock()
        self._current: _Launched | _Attached | None = None
        self._runs_dir = settings.runs_directory or default_runs_directory()
        self._unarchived: list[_Launched | _Attached] = []  # runs whose session is archived once they end
        self._archive_lock = threading.Lock()
        self.versions = Versions(
            self.repository,
            settings.command,
            starting=self.archive_ended,
            refuse=self._refuse_if_taken,
            lock=self._lock,
        )
        self._current = self._find_running()
        self._prune_runs()

    def _find_running(self) -> "_Launched | None":
        """The run a previous daemon launched, if it is still going (its record is in the runs directory, or in the
        temporary folder an older daemon used by default). The recent runs it launched that ended unarchived (e.g.
        while no daemon ran) are archived later."""
        folders = [self._runs_dir]
        if self.settings.runs_directory is None:
            folders.append(Path(tempfile.gettempdir()) / "clabe-daemon")  # where older daemons kept them
        records = []
        for folder in folders:
            try:
                records += list(folder.glob("*.run.json"))
            except OSError:
                continue
        records.sort(key=lambda p: p.name, reverse=True)
        running = None
        for index, path in enumerate(records[:RECOVERED_RUNS]):
            try:
                launched = _Launched.from_record(json.loads(path.read_text(encoding="utf-8")))
            except (ValueError, KeyError, TypeError, OSError, ValidationError):
                continue
            if launched.archived_marker.exists():
                continue
            if index == 0 and launched.alive():
                logger.info("Found the run of %s (pid %s) again", launched.body.repository, launched.pid)
                running = launched
                self._hold_version(launched)
            self._unarchived.append(launched)
        return running

    def _hold_version(self, run: _Launched) -> None:
        """Keeps the version of a run found again from being deleted."""
        if run.commit is None:
            return
        try:
            run.checked_out = self.versions.check_out(run.body.repository, run.commit)
        except (VersionError, HostError) as exc:
            logger.warning("The version of the run of %s could be deleted: %s", run.body.repository, exc)

    def archive_ended(self) -> int:
        """Archives the session of every followed run that has ended (see `clabe.daemon._sessions`); returns how
        many were archived. A failure is logged, and the run is not tried again."""
        from ._sessions import archive_session

        with self._archive_lock:
            with self._lock:
                ended = [run for run in self._unarchived if run.ended()]
                self._unarchived = [run for run in self._unarchived if run not in ended]
            archived = 0
            for run in ended:
                record_dir = run.record_dir()
                try:
                    if record_dir is not None and record_dir.is_dir():
                        archived += (
                            archive_session(
                                record_dir,
                                repository=run.body.repository,
                                experiment=run.body.experiment or run.body.file,
                                exit_code=run.exit_code(),
                                stopped=run.stopped,
                                origin=run.origin,
                                directory=self.settings.sessions_path(),
                                max_bytes=self.settings.sessions_max_bytes,
                            )
                            is not None
                        )
                    else:
                        logger.info("No records to archive for the run of %s", run.body.repository)
                except Exception:
                    logger.exception("Could not archive the session of %s", run.body.repository)
                if isinstance(run, _Launched):
                    try:
                        run.archived_marker.touch()
                    except OSError:
                        pass
                    if run.checked_out is not None:
                        run.checked_out.release()
            return archived

    def archive_forever(self, stop: threading.Event, interval: float = ARCHIVE_INTERVAL) -> None:
        """Archives ended runs every ``interval`` seconds until ``stop`` is set (the daemon's background thread)."""
        while not stop.wait(interval):
            self.archive_ended()

    def _prune_runs(self, days: float = RUNS_KEPT_DAYS) -> None:
        """Deletes the files of launched runs older than ``days`` days (their output logs, records and terminal
        addresses), but those of the run going on."""
        cutoff = time.time() - days * 86400
        going = self._current.log.name.removesuffix(".log") if isinstance(self._current, _Launched) else None
        try:
            files = list(self._runs_dir.iterdir()) if self._runs_dir.is_dir() else []
        except OSError:
            return
        for path in files:
            try:
                if path.is_file() and not (going and path.name.startswith(going)) and path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                continue

    def repositories(self) -> list[RepositoryInfo]:
        """The configured repositories."""
        return [
            RepositoryInfo(name=r.display_name, path=str(r.path), exists=r.path.is_dir())
            for r in self.settings.find_repositories()
        ]

    def repository(self, name: str) -> RepositoryConfig:
        """The repository called ``name``."""
        for repository in self.settings.find_repositories():
            if repository.display_name == name:
                return repository
        raise HostError(f"No repository named {name!r}.", status=404)

    def _command(self, repository: RepositoryConfig, *args: str) -> list[str]:
        """``clabe <args>`` in ``repository``'s environment (``settings.command``)."""
        return [part.replace("{repository}", str(repository.path)) for part in self.settings.command] + list(args)

    def _refuse_if_taken(self) -> None:
        """Raises while a run is going or someone has leased this machine."""
        if self._current is not None and self._current.alive():
            raise HostError("A run is already going on this machine.", status=409)
        if (owner := self._leased_by()) is not None:
            raise HostError(f"This machine is in use by {owner}.", status=423)

    def _refuse_if_preparing(self) -> None:
        """Raises while a version is being prepared, reset or repaired."""
        if (task := self.versions.running()) is not None:
            raise HostError(f"This machine is preparing {task.label} of {task.repository}.", status=409)

    def experiments(self, name: str, ref: str | None = None) -> ExperimentListing:
        """The experiments a repository (or a version of it that is ready) offers, listed in its own environment
        (``clabe list --json``)."""
        repository = self.repository(name)
        if not repository.path.is_dir():
            raise HostError(f"{repository.path} does not exist.", status=404)
        repository = repository.model_copy(update={"path": self.versions.folder(name, ref)})
        command = self._command(repository, "list", MAIN_FILE, "--json")
        try:
            done = subprocess.run(
                command,
                cwd=repository.path,
                capture_output=True,
                text=True,
                timeout=LIST_TIMEOUT,
                check=False,
                creationflags=NO_WINDOW,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise HostError(f"Could not list the experiments of {name}: {exc}", status=502) from exc
        try:
            return ExperimentListing.model_validate_json(done.stdout)
        except ValidationError as exc:
            detail = (done.stderr or done.stdout).strip().splitlines()[-5:]
            raise HostError(f"`{' '.join(command)}` failed: {' / '.join(detail)}", status=502) from exc

    def launch(self, body: LaunchBody) -> RunInfo:
        """Starts ``body``'s experiment; refused while another run is going or a version is being prepared."""
        if body.frontend == "tui" and not _terminal.available():
            raise HostError("The terminal UI can only be shown on a Windows rig (with pywinpty).", status=400)
        repository = self.repository(body.repository)
        commit = self.versions.find(body.repository, body.ref)[1].commit if body.ref else None
        if commit is not None:
            self.archive_ended()  # lets go of the version of the last run
        with self._lock, contextlib.ExitStack() as undo:
            self._refuse_if_taken()
            self._refuse_if_preparing()
            checked_out = self.versions.check_out(body.repository, commit)
            if checked_out is not None:
                undo.callback(checked_out.release)
                repository = repository.model_copy(update={"path": checked_out.folder})
            self._runs_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%SZ")
            log = self._runs_dir / f"{stamp}-{repository.display_name}.log"
            announce = self._runs_dir / f"{stamp}-{repository.display_name}.json"
            token = secrets.token_urlsafe(24)
            port = free_port("127.0.0.1", self.settings.port + 21)
            args = run_arguments(body, port, token)
            command = self._command(repository, *args, *self.settings.run_arguments)
            hidden = ("CLABE_TOKEN", "DAEMON_CLABE_TOKEN")  # the run gets its own token, not the daemon's
            env = {k: v for k, v in os.environ.items() if k not in hidden} | {
                ANNOUNCE_ENV: str(announce),
                "PYTHONUNBUFFERED": "1",
            }
            logger.info("Launching %s", " ".join(command))
            job = _new_job()
            terminal = terminal_token = None
            if body.frontend == "tui":  # in a hidden console, under a host that windows connect to
                terminal = self._runs_dir / f"{stamp}-{repository.display_name}.terminal.json"
                terminal_token = secrets.token_urlsafe(24)
                spec = self._runs_dir / f"{stamp}-{repository.display_name}.terminal-spec.json"
                spec.write_text(
                    json.dumps(
                        {
                            "argv": command,
                            "cwd": str(repository.path),
                            "token": terminal_token,
                            "address_file": str(terminal),
                            # closing the last window at the closing screen ends the run
                            "close_url": f"http://127.0.0.1:{port}/api/close",
                            "close_token": token,
                        }
                    ),
                    encoding="utf-8",
                )
                command = [_python(), "-m", "clabe.daemon._terminal", str(spec)]
            with log.open("w", encoding="utf-8") as output:
                if terminal is not None:
                    output.write("Started with the terminal UI: what it shows is in its window.\n")
                    output.flush()
                process = popen_in_job(
                    job,
                    command,
                    cwd=repository.path,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0) | NO_WINDOW,
                )
            launched = _Launched(
                body,
                process,
                log,
                announce,
                token,
                job=job,
                terminal=terminal,
                terminal_token=terminal_token,
                commit=checked_out.commit if checked_out else None,
                version=checked_out.label if checked_out else None,
            )
            launched.checked_out = checked_out
            undo.pop_all()
            record = self._runs_dir / f"{stamp}-{repository.display_name}.run.json"
            record.write_text(json.dumps(launched.record()), encoding="utf-8")
            self._current = launched
            self._unarchived.append(launched)
            if terminal is not None and body.window:
                open_window()
            return launched.info()

    def current(self) -> "_Launched | _Attached | None":
        """The run launched (or attached) last, running or not."""
        return self._current

    def attach(self, body: AttachBody) -> RunInfo:
        """Follows a run started outside the daemon on this machine; refused while another run is going."""
        with self._lock:
            current = self._current
            again = isinstance(current, _Attached) and current.body.pid == body.pid
            if current is not None and current.alive() and not again:
                raise HostError("A run is already going on this machine.", status=409)
            if (owner := self._leased_by()) is not None:
                raise HostError(f"This machine is in use by {owner}.", status=423)
            self._refuse_if_preparing()
            self._current = _Attached(body)
            if not again:
                self._unarchived.append(self._current)
            logger.info("Following %s (pid %s), started from a terminal", body.repository, body.pid)
            return self._current.info()

    def detach(self, pid: int) -> None:
        """Stops following the run of process ``pid``: it has ended."""
        with self._lock:
            if isinstance(self._current, _Attached) and self._current.body.pid == pid:
                self._current.port = None

    def stop(self, *, wait: bool = True) -> RunInfo:
        """Stops the current run: asks it to abort and close, then ends it, and all it started, if it has not within
        ``settings.stop_grace`` seconds. Without ``wait``, returns once it is asked (the rest happens behind)."""
        current = self._current
        if current is None or not current.alive():
            raise HostError("No run is going.", status=409)
        current.stopped = True
        asked = _ask_to_abort(current)
        logger.info("Stopping the run of %s (pid %s)", current.body.repository, current.info(tail=0).pid)
        grace = self.settings.stop_grace if asked else min(self.settings.stop_grace, 2.0)
        if wait:
            _end(current, grace)
        else:
            threading.Thread(target=_end, args=(current, grace), name="clabe-stop-run", daemon=True).start()
        return current.info()

    def terminal_address(self) -> tuple[int, str]:
        """Where a window reaches the current run's terminal UI (port and token)."""
        current = self._current
        if not isinstance(current, _Launched) or current.terminal is None or not current.alive():
            raise HostError("The current run does not show the terminal UI.", status=404)
        address = current.terminal_address()
        if address is None:
            raise HostError("The run's terminal UI is starting.", status=409)
        return address

    def info(self) -> HostInfo:
        """Who the host is and what it runs."""
        import socket

        from .. import __version__

        current = self._current
        run = current.info(tail=0) if current is not None else None
        busy = run is not None and run.status != "exited"
        owner = self._leased_by()
        task = self.versions.running()
        status = "busy" if busy else "leased" if owner is not None else "idle"
        return HostInfo(
            hostname=socket.gethostname(),
            ip=ip_address(),
            clabe_version=__version__,
            terminals=_terminal.available(),
            status=status,
            run=run,
            leased_by=owner,
            preparing=task.label if task is not None else None,
        )

    def busy(self) -> bool:
        """Whether a run launched (or attached) here is going."""
        return self._current is not None and self._current.alive()


def _new_job() -> Job | None:
    """A job for a launched run: it is never ended with the daemon (a restarted daemon finds the run again)."""
    if sys.platform != "win32":
        return None
    try:
        return Job(kill_on_close=False)
    except OSError as exc:
        logger.warning("Stopping a run will not end what it started: %s", exc)
        return None


def _ask_to_abort(run: "_Launched | _Attached") -> bool:
    """Asks ``run`` to abort, through its API; whether it was asked."""
    import httpx

    port = run.poll_port()
    if port is None:
        return False
    headers = {"Authorization": f"Bearer {run.token}"} if run.token else {}
    try:
        answer = httpx.post(
            f"http://127.0.0.1:{port}/api/abort", json={"reason": "Stopped."}, headers=headers, timeout=5.0
        )
    except httpx.HTTPError as exc:
        logger.info("Could not ask the run to abort: %s", exc)
        return False
    return answer.status_code < 400


def _end(run: "_Launched | _Attached", grace: float) -> None:
    """Closes ``run`` once it has aborted (its closing screen), or ends it after ``grace`` seconds."""
    import httpx

    deadline = time.monotonic() + grace
    port = run.poll_port()
    headers = {"Authorization": f"Bearer {run.token}"} if run.token else {}
    while run.alive() and time.monotonic() < deadline:
        if port is not None:
            try:
                httpx.post(
                    f"http://127.0.0.1:{port}/api/close", json={"client": "daemon"}, headers=headers, timeout=2.0
                )
            except httpx.HTTPError:
                pass
        time.sleep(0.5)
    if run.alive():
        logger.warning("The run did not end within %.0f s: ending it and all it started", grace)
        run.kill()
