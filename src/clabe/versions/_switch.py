"""Starting another version in the same window."""

import contextlib
import queue
import signal
import subprocess
import threading
from collections.abc import Callable, Generator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar

from ._git import toplevel
from ._hooks import VersionError, environment
from ._store import MAIN_FILE, Report, VersionState, VersionStore, open_store

if TYPE_CHECKING:
    from ..launcher import LauncherCliArgs

_T = TypeVar("_T")


@dataclass(frozen=True)
class SwitchTo:
    """The version to run instead of this one."""

    store: VersionStore
    commit: str


def switch_to(ref: str) -> SwitchTo | None:
    """The version of a tag or a commit, prepared if needed, printing its steps; ``None`` when it is this one."""
    store, here = open_store(Path.cwd())
    info = store.find(ref)
    if info.commit == (here or store.head()):
        return None
    if info.state not in (VersionState.READY, VersionState.PROD):
        print(f"Preparing {info.label}. This happens once per version. Ctrl+C cancels.", flush=True)
        follow(lambda report, cancelled: store.prepare(info.commit, report, cancelled), print_step)
    return SwitchTo(store, info.commit)


def print_step(step: str) -> None:
    """Prints a step that starts."""
    print(f"  {step}...", flush=True)


def follow(work: Callable[[Report, threading.Event], _T], show: Report) -> _T:
    """Does ``work`` on a thread while ``show`` is told its steps here; Ctrl+C cancels it and waits for it to end."""
    steps: queue.Queue[str | None] = queue.Queue()
    cancelled = threading.Event()
    results: list[_T] = []
    errors: list[BaseException] = []

    def target() -> None:
        try:
            results.append(work(steps.put, cancelled))
        except BaseException as exc:  # noqa: BLE001 -- raised again below
            errors.append(exc)
        finally:
            steps.put(None)

    with _on_interrupt(cancelled.set):
        thread = threading.Thread(target=target, name="clabe-version")
        thread.start()
        while True:
            try:
                step = steps.get(timeout=0.1)  # a wait without an end cannot be interrupted on Windows
            except queue.Empty:
                continue
            if step is None:
                break
            show(step)
        thread.join()
    if errors:
        raise errors[0]
    return results[0]


def version_arguments(argv: Sequence[str], cli: "LauncherCliArgs") -> list[str]:
    """The arguments a version gets from this command's: without ``--ref``, and with paths that hold in its folder.

    Raises:
        VersionError: The experiment is not in this repository.
    """
    if cli.repository_directory is not None:
        raise VersionError("Another version cannot be run with --repository-directory.")
    root = toplevel(Path.cwd()).resolve()
    valued = [
        "--" + name.replace("_", "-")
        for name, field in type(cli).model_fields.items()
        if field.annotation is not bool and name != "experiment_path"
    ]
    words, kept, paths = iter(argv), [], 0
    for word in words:
        if not word.startswith("-"):
            paths += 1  # the first is the command
            kept.append(word if paths == 1 else _inside(word, root))
            continue
        name, equals, value = word.partition("=")
        option = name if name in valued else next((o for o in valued if len(name) > 2 and o.startswith(name)), None)
        if option is None:  # a flag
            kept.append(word)
            continue
        if not equals:
            value = next(words, "")
        if option == "--clabe-yml":
            kept.append(f"{option}={Path(value).resolve()}")
        elif option != "--ref":
            kept += [word] if equals else [word, value]
    if paths < 2 and (main := _inside(MAIN_FILE, root)) != MAIN_FILE:
        kept.append(main)
    return kept


def _inside(path: str, root: Path) -> str:
    """``path`` relative to ``root``."""
    target = Path(path).resolve()
    if not target.is_relative_to(root):
        raise VersionError(f"{target} is not in {root}: another version cannot run it.")
    return target.relative_to(root).as_posix()


def start_version(store: VersionStore, commit: str, argv: Sequence[str]) -> int:
    """Runs ``clabe <argv>`` of a ready version (or of prod) in this console, to its end; its exit code."""
    prod = commit == store.head()
    with contextlib.nullcontext() if prod else store.using(commit):
        checkout = store.ready_to_start(commit)
        print(f"Starting {store.info(commit).label}...", flush=True)
        with _on_interrupt(lambda: None):  # the console sends it to the version too
            try:
                return subprocess.call([*store.command(checkout), *argv], cwd=checkout, env=environment())
            except OSError as exc:
                raise VersionError(f"Could not start {store.info(commit).label}: {exc}") from exc


@contextlib.contextmanager
def _on_interrupt(act: Callable[[], None]) -> Generator[None, None, None]:
    """Has Ctrl+C call ``act`` during the block, instead of raising (on the main thread, the one it is raised in)."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    before = signal.signal(signal.SIGINT, lambda *_: act())
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, before)
