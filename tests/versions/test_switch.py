"""``clabe run --ref`` starts another version in the same window; ``clabe versions``."""

import json
import sys
import threading
import time
from pathlib import Path

import pytest

from clabe import cli
from clabe.daemon import DaemonSettings, Host, LaunchBody, RepositoryConfig, _terminal
from clabe.daemon._host import pid_alive
from clabe.daemon._terminal import TerminalConnection
from clabe.launcher import _session_lock
from clabe.server import RunClient, free_port
from clabe.versions import VersionCancelled, VersionError, VersionState, _store
from clabe.versions._switch import follow, start_version, version_arguments

from .conftest import commit


@pytest.fixture
def here(rig, monkeypatch):
    """The rig, with prod as the working directory, its clabe the default one, and a session lock of its own."""
    monkeypatch.chdir(rig.repository)
    monkeypatch.setitem(_store.VersionStore.__init__.__kwdefaults__, "command", rig.command)
    monkeypatch.setattr(_session_lock, "SESSION_LOCK_PATH", rig.tmp / "session.lock")
    monkeypatch.setattr(_session_lock.single_session_lock.__wrapped__, "__defaults__", (rig.tmp / "session.lock",))
    monkeypatch.setattr("clabe._process.contain_children", lambda: None)
    monkeypatch.setenv("RAN", str(rig.tmp / "ran.json"))
    monkeypatch.setenv("CLABE_SERVER_ANNOUNCE", str(rig.tmp / "announce.json"))
    return rig


def _clabe(monkeypatch, *args: str) -> int | str | None:
    """Runs ``clabe`` with ``args``; what it exits with."""
    monkeypatch.setattr(sys, "argv", ["clabe", *args])
    try:
        cli.main()
    except SystemExit as exc:
        return exc.code
    return None


def _ran(rig) -> dict:
    return json.loads((rig.tmp / "ran.json").read_text())


class TestArguments:
    def _for(self, *argv: str, **fields) -> list[str]:
        return version_arguments(["run", *argv], cli._RunCli.model_construct(**fields))

    @pytest.mark.parametrize("ref", [["--ref", "X"], ["--ref=X"]])
    def test_everything_but_ref_is_kept_in_order(self, here, ref):
        before = ["main.py", "--allow-dirty", "--port", "9000", "--token=-a=b", "--no-serve"]
        after = ["--experiment-name", "main.py", "--single-session"]
        assert self._for(*before, *ref, *after) == ["run", *before, *after]

    def test_paths_hold_in_the_version(self, here):
        assert self._for(str(here.repository / "sub" / "a.py")) == ["run", "sub/a.py"]
        assert self._for("--clabe-yml", "local/x.yml") == ["run", f"--clabe-yml={(here.repository / 'local/x.yml')}"]
        assert self._for() == ["run"]

    def test_an_experiment_elsewhere_is_refused(self, here):
        with pytest.raises(VersionError, match="is not in"):
            self._for(str(here.tmp / "loose.py"))
        with pytest.raises(VersionError, match="--repository-directory"):
            self._for(repository_directory=here.repository)


class TestRef:
    def test_it_is_prepared_runs_and_gives_its_exit_code(self, here, monkeypatch, capfd):
        sha = here.release("v1", **{"exit.txt": "7"})
        assert _clabe(monkeypatch, "run", "main.py", "--ref", "v1", "--allow-dirty") == 7
        out = capfd.readouterr().out
        assert out.index("Preparing v1") < out.index("Prepare (prepare.py)") < out.index("Starting v1...")
        ran = _ran(here)
        assert ran["args"] == ["run", "main.py", "--allow-dirty"]
        assert Path(ran["cwd"]) == here.store().path(sha)
        assert _clabe(monkeypatch, "run", f"--ref={sha[:8]}") == 7
        assert "Preparing" not in capfd.readouterr().out

    def test_this_environment_stays_behind(self, here, monkeypatch):
        monkeypatch.setenv("VIRTUAL_ENV", str(here.tmp / "venv"))
        monkeypatch.setenv("CLABE_TOKEN", "the run's")
        here.release("v1")
        assert _clabe(monkeypatch, "run", "--ref", "v1") == 0
        env = _ran(here)["env"]
        assert "VIRTUAL_ENV" not in env and env["CLABE_TOKEN"] == "the run's"
        assert env["CLABE_SERVER_ANNOUNCE"] == str(here.tmp / "announce.json")

    def test_the_session_lock_is_free_when_the_version_starts(self, here, monkeypatch):
        here.release("v1")
        monkeypatch.setattr("clabe.cli.switch_to", _held(here, monkeypatch))
        free = []

        def start(*_):
            with _session_lock.single_session_lock():
                free.append(True)
            return 0

        monkeypatch.setattr("clabe.cli.start_version", start)
        assert _clabe(monkeypatch, "run", "--ref", "v1", "--single-session") == 0
        assert free == [True]

    def test_prod_s_own_commit_runs_prod(self, here, monkeypatch):
        ran = []
        monkeypatch.setattr("clabe.cli.Launcher", lambda settings: type("L", (), {"run_experiment": ran.append})())
        monkeypatch.setattr("clabe.cli.select", lambda launcher, path, name: "prod's")
        assert _clabe(monkeypatch, "run", "--ref", here.store().head()) is None
        assert ran == ["prod's"]

    @pytest.mark.parametrize("args", [["--ref", "nope"], ["--ref", "v1", "../loose.py"], ["--ref="]])
    def test_what_cannot_run_is_one_line(self, here, monkeypatch, capfd, args):
        here.release("v1")
        assert _clabe(monkeypatch, "run", *args) == 1
        err = capfd.readouterr().err
        assert err.strip() and "Traceback" not in err and len(err.strip().splitlines()) == 1
        assert here.store().find("v1").state is VersionState.NEW

    def test_a_version_in_use_is_not_started_twice(self, here):
        sha = here.release("v1")
        here.prepare(sha)
        with here.store().using(sha), pytest.raises(VersionError, match="in use"):
            start_version(here.store(), sha, ["run"])


def _held(rig, monkeypatch):
    """`switch_to`, checking that the session lock is held meanwhile."""
    from clabe.versions._switch import switch_to

    def checked(ref):
        with pytest.raises(_session_lock.SessionAlreadyRunningError), _session_lock.single_session_lock():
            pass
        return switch_to(ref)

    return checked


def test_ctrl_c_cancels_and_waits():
    import _thread

    ended = []

    def work(report, cancelled):
        report("one")
        threading.Timer(0.3, _thread.interrupt_main).start()
        assert cancelled.wait(10)
        time.sleep(0.3)
        ended.append(True)
        raise VersionCancelled("Cancelled.")

    steps = []
    with pytest.raises(VersionCancelled):
        follow(work, steps.append)
    assert ended and steps == ["one"]


def test_the_versions_commands(here, monkeypatch, capfd):
    sha = here.release("v1")

    def versions(*args):
        code = _clabe(monkeypatch, "versions", *args)
        return code, capfd.readouterr()

    code, said = versions("prepare", "v1")
    assert code is None and "v1 is ready." in said.out
    code, said = versions("list")
    assert code is None and f"{sha[:7]}  ready      v1" in said.out and "prod" in said.out
    code, said = versions("list", "--json", "--repository", str(here.store().path(sha)))  # asked from a version
    assert [v["state"] for v in json.loads(said.out)] == ["prod", "ready"]
    assert versions("reset", "v1")[0] is None
    code, said = versions("reset", here.store().head())
    assert code == 1 and "repair it" in said.err
    with here.store().using(sha):
        code, said = versions("clear")
        assert code == 1 and "in use" in said.err
    assert "Deleted 1" in versions("clear")[1].out
    assert versions("repair")[0] is None and (here.repository / "prepared.txt").is_file()
    with _session_lock.single_session_lock():
        code, said = versions("repair")
        assert code == 1 and "session is running" in said.err


_MAIN = """
import os, subprocess, sys
from pathlib import Path
from clabe import ui
from clabe.workflow import Workflow

first = Workflow("{name}-alpha", exit_prompt_timeout=0)
second = Workflow("{name}-beta", exit_prompt_timeout=0)


@first.step
def hardware():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    Path(os.environ["RAN"]).write_text(f"{{os.getpid()}} {{child.pid}}")
    return ui.confirm("Ready in {name}?")
"""

_DRIVER = """
import sys
from pathlib import Path
from clabe.launcher import _session_lock
from clabe.versions import _store

_session_lock.single_session_lock.__wrapped__.__defaults__ = (Path({lock!r}),)
_store.VersionStore.__init__.__kwdefaults__["command"] = (sys.executable, __file__)
_store.script_command = lambda path: [sys.executable, str(path)]
from clabe.cli import main

main()
"""


class _Screen:
    """What a window shows, as raw text."""

    def __init__(self, connection: TerminalConnection) -> None:
        self.text = ""
        self.closed = threading.Event()
        threading.Thread(target=self._follow, args=(connection,), daemon=True).start()

    def _follow(self, connection: TerminalConnection) -> None:
        for chunk in connection.output():
            self.text += chunk
        self.closed.set()

    def shows(self, needle: str, timeout: float = 60.0) -> bool:
        return _until(lambda: needle in self.text, timeout)


def _until(what, timeout: float = 30.0):
    deadline = time.monotonic() + timeout
    while not (value := what()) and time.monotonic() < deadline:
        time.sleep(0.05)
    return value


@pytest.fixture
def window(rig, monkeypatch):
    """Launches prod through a daemon's host in a window: yields a function of its arguments, giving the host, the
    connection and the screen. The versions and the session lock are the test's own."""
    driver = rig.tmp / "driver" / "driver.py"  # away from the stand-in called clabe.py
    driver.parent.mkdir()
    driver.write_text(_DRIVER.format(lock=str(rig.tmp / "session.lock")), encoding="utf-8")
    monkeypatch.setenv("RAN", str(rig.tmp / "pids.txt"))
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[2]))
    hosts = []

    def launch(*arguments: str):
        settings = DaemonSettings(
            port=free_port("127.0.0.1", 18470),
            repository_roots=[],
            repositories=[RepositoryConfig(path=rig.repository)],
            command=[sys.executable, str(driver)],
            run_arguments=["--skip-hardware-validation", "--allow-dirty"],
            runs_directory=rig.tmp / "runs",
            sessions_directory=rig.tmp / "sessions",
            stop_grace=6,
        )
        host = Host(settings)
        hosts.append(host)
        host.launch(LaunchBody(repository="Exp", frontend="tui", window=False, arguments=list(arguments)))

        def address():
            try:
                return host.terminal_address()
            except Exception:  # noqa: BLE001 -- starting
                return None

        connection = TerminalConnection(*_until(address))
        screen = _Screen(connection)
        connection.resize(120, 30)
        return host, connection, screen

    yield launch
    for host in hosts:
        if host.busy():
            host.current().kill()


@pytest.mark.skipif(not _terminal.available(), reason="needs Windows and pywinpty")
@pytest.mark.parametrize("chosen", ["--ref=v1", "on the screen"])
def test_a_version_takes_over_the_window_of_a_run_the_daemon_hosts(rig, window, chosen):
    commit(rig.repository, {"main.py": _MAIN.format(name="prod")})
    sha = rig.release("v1", main__py=_MAIN.format(name="old"))
    host, connection, screen = window(*[chosen] if chosen.startswith("--") else [])
    if not chosen.startswith("--"):
        assert screen.shows("prod-beta") and screen.shows("Repair prod")
        connection.write("v")
        assert screen.shows("Type a tag or commit")
        connection.write("2")
    assert screen.shows("old-beta"), screen.text[-2000:] + "\n".join(host.current().info().log_tail)
    assert screen.shows("not prod") and not screen.closed.is_set()
    connection.write("1")
    assert screen.shows("Ready in old?")
    run = host.current()
    port = _until(run.poll_port)
    assert port and run.info().status == "running"
    assert RunClient(f"http://127.0.0.1:{port}", token=run.token).state().workflow == "old-alpha"
    assert run.record_dir().is_relative_to(rig.store().path(sha))
    pids = [run.pid, *map(int, (rig.tmp / "pids.txt").read_text().split())]
    assert all(map(pid_alive, pids))
    with pytest.raises(VersionError, match="in use"):
        rig.store().clear()
    host.stop(wait=True)
    assert _until(lambda: not any(map(pid_alive, pids)), 15)
    assert host.archive_ended() == 1
    assert rig.store().clear() == 1
