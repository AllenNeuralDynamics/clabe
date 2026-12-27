"""Running the commands a version needs: each with everything it starts in one job, its output in a log."""

import contextlib
import logging
import os
import re
import sys
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path

from .._process import CommandCancelled, _without_secrets, run_command
from ..repository import UNATTENDED

logger = logging.getLogger(__name__)

#: The colours a program may write to its log.
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


class VersionError(Exception):
    """A version cannot be found, prepared, deleted or started; the message says why."""


class VersionCancelled(VersionError):
    """The user cancelled."""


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
        try:
            return run_command(
                args, cancelled=cancelled, cwd=cwd, env=_hook_environment(), stdout=out, stderr=sink
            ).returncode
        except CommandCancelled as exc:
            raise VersionCancelled(str(exc)) from exc
        except OSError as exc:
            raise VersionError(f"Could not start {args[0]}: {exc}") from exc


def check(what: str, args: Sequence[str], *, cwd: Path, log: Path, cancelled: threading.Event) -> None:
    """`run`, with an error naming ``what`` and the end of the log when the command fails."""
    if code := run(args, cwd=cwd, log=log, cancelled=cancelled):
        raise VersionError(f"{what} failed (exit code {code}): {said(log)}")


def script_command(script: Path) -> list[str]:
    """How to run a ``prepare`` script, by its suffix."""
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
    return _without_secrets(environment()) | UNATTENDED | plain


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
