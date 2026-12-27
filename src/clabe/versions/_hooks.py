"""Running the commands a version needs: each with everything it starts in one job, its output in a log."""

import contextlib
import logging
import os
import re
import signal
import subprocess
import sys
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Self

from .._process import NO_WINDOW, Job, _without_secrets, popen_in_job

logger = logging.getLogger(__name__)

#: git asks nothing: nobody would answer.
_UNATTENDED = {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}

#: The colours a program may write to its log.
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


class VersionError(Exception):
    """A version cannot be found, prepared, deleted or started; the message says why."""


class VersionCancelled(VersionError):
    """The user cancelled."""


class Command:
    """A command and every process it starts; leaving the block ends those still going."""

    def __init__(self, args: Sequence[str], **kwargs: Any) -> None:
        self._job = _job()
        try:
            self.process = popen_in_job(
                self._job,
                list(args),
                creationflags=NO_WINDOW,
                start_new_session=sys.platform != "win32",
                **({"stdin": subprocess.DEVNULL} | kwargs),
            )
        except OSError as exc:
            if self._job is not None:
                self._job.close()
            raise VersionError(f"Could not start {args[0]}: {exc}") from exc

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        if self._job is not None:
            self._job.terminate()
            self._job.close()
        elif sys.platform != "win32":
            with contextlib.suppress(OSError):
                os.killpg(self.process.pid, signal.SIGKILL)
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait()


def _job() -> Job | None:
    """A job that also ends with this process; ``None`` off Windows or when Windows refuses."""
    if sys.platform != "win32":
        return None
    try:
        return Job(kill_on_close=True)
    except OSError as exc:
        logger.warning("Cancelling may leave processes running: %s", exc)
        return None


def capture(args: Sequence[str], *, cwd: Path, timeout: float, text: str | None = None) -> tuple[int, str, str]:
    """Runs a short command, ``text`` its input; its exit code, output and errors.

    Raises:
        VersionError: It cannot be started, or takes longer than ``timeout`` seconds.
    """
    stdin = subprocess.DEVNULL if text is None else subprocess.PIPE
    with Command(
        args,
        cwd=cwd,
        env=environment() | _UNATTENDED,
        stdin=stdin,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    ) as command:
        try:
            out, err = command.process.communicate(text, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise VersionError(f"`{' '.join(args)}` took longer than {timeout:g} s.") from exc
        return command.process.returncode, out, err


def run(args: Sequence[str], *, cwd: Path, log: Path, cancelled: threading.Event, output: Path | None = None) -> int:
    """Runs a command to its end, adding what it prints to ``log`` (its standard output to ``output``, if given);
    its exit code.

    Raises:
        VersionCancelled: ``cancelled`` was set; the command and all it started have ended.
        VersionError: It cannot be started.
    """
    with log.open("ab") as sink, output.open("wb") if output else contextlib.nullcontext(sink) as out:
        sink.write(f"> {' '.join(map(str, args))}\n".encode())
        sink.flush()
        with Command(args, cwd=cwd, env=_hook_environment(), stdout=out, stderr=sink) as command:
            while True:
                if cancelled.is_set():
                    raise VersionCancelled("Cancelled.")
                with contextlib.suppress(subprocess.TimeoutExpired):
                    return command.process.wait(0.1)


def check(what: str, args: Sequence[str], *, cwd: Path, log: Path, cancelled: threading.Event) -> None:
    """`run`, with an error naming ``what`` and the end of the log when the command fails."""
    if code := run(args, cwd=cwd, log=log, cancelled=cancelled):
        raise VersionError(f"{what} failed (exit code {code}): {said(log)}")


def script_command(script: Path) -> list[str]:
    """How to run a ``prepare`` or ``verify`` script, by its suffix."""
    match script.suffix.lower():
        case ".ps1":
            return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)]
        case ".py":
            return ["uv", "run", str(script)]
        case ".cmd" | ".bat":
            return ["cmd", "/c", str(script)]
        case _:
            return [str(script)]


def environment(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """This process's environment for a command of another checkout: without this Python environment, with long paths
    in git."""
    env = dict(os.environ if source is None else source)
    own = {
        _key(path)
        for path in (env.pop("VIRTUAL_ENV", None), sys.prefix if sys.prefix != sys.base_prefix else None)
        if path
    }
    env["PATH"] = os.pathsep.join(
        entry for entry in env.get("PATH", "").split(os.pathsep) if entry and _key(Path(entry).parent) not in own
    )
    count = int(env.get("GIT_CONFIG_COUNT") or 0)
    env |= {
        "GIT_CONFIG_COUNT": str(count + 1),
        f"GIT_CONFIG_KEY_{count}": "core.longpaths",
        f"GIT_CONFIG_VALUE_{count}": "true",
    }
    return env


def _hook_environment() -> dict[str, str]:
    """`environment` without clabe's tokens, for plain UTF-8 output, written at once."""
    plain = {"NO_COLOR": "1", "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
    return _without_secrets(environment()) | _UNATTENDED | plain


def _key(path: str | Path) -> str:
    """A path to compare with others."""
    return os.path.normcase(os.path.abspath(path))


def said(log: Path) -> str:
    """The end of what the last command of a log printed, in one line."""
    lines = tail(log)
    start = max((index for index, line in enumerate(lines) if line.startswith("> ")), default=-1)
    return " / ".join(lines[start + 1 :][-5:]) or "it printed nothing."


def tail(log: Path, lines: int = 40) -> list[str]:
    """The last lines of a log that say something."""
    try:
        text = log.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    found = [_ANSI.sub("", line).rstrip() for line in text.splitlines()]
    return [line for line in found if line][-lines:]
