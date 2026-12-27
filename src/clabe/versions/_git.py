"""`GitRepository` for versions: its errors as `VersionError`, and the git commands that need a time limit or can be
cancelled."""

import contextlib
import threading
from collections.abc import Generator
from pathlib import Path

from git import GitCommandError, GitError

from ..repository import GitRepository
from ._hooks import VersionError, capture, check

#: Seconds `fetch` may take.
FETCH_TIMEOUT = 30.0

#: git's housekeeping stays off: it prunes worktrees.
_GIT = ("git", "-c", "gc.auto=0", "-c", "maintenance.auto=false")


@contextlib.contextmanager
def git_errors() -> Generator[None, None, None]:
    """Raises what `GitRepository` raises in the block as `VersionError`."""
    try:
        yield
    except GitCommandError as exc:
        raise VersionError(f"git failed: {exc.stderr.strip() or exc}") from exc
    except (GitError, ValueError) as exc:
        raise VersionError(str(exc)) from exc


def open_repository(folder: Path) -> GitRepository:
    """The checkout ``folder`` is in."""
    try:
        repository = GitRepository(folder, search_parent_directories=True)
    except (GitError, OSError) as exc:
        raise VersionError(f"{folder} is not in a git repository.") from exc
    if repository.working_tree_dir is None:
        raise VersionError(f"{folder} is in a git repository without a checkout.")
    return repository


def toplevel(folder: Path) -> Path:
    """The root of the checkout ``folder`` is in."""
    return Path(open_repository(folder).working_tree_dir)


def fetch(repository: Path) -> bool:
    """Gets the tags (moved ones too) and branches of ``origin``; whether it could."""
    refs = ("+refs/heads/*:refs/remotes/origin/*", "+refs/tags/*:refs/tags/*")
    command = [*_GIT, "fetch", "--quiet", "--no-recurse-submodules", "origin", *refs]
    try:
        return capture(command, cwd=repository, timeout=FETCH_TIMEOUT)[0] == 0
    except VersionError:
        return False


def add_worktree(repository: Path, checkout: Path, commit: str, log: Path, cancelled: threading.Event) -> None:
    """Checks out ``commit``, detached, with its submodules, in the new folder ``checkout``."""
    # --force: git may still know a folder that is gone
    steps = (
        (repository, ("worktree", "add", "--force", "--detach", str(checkout), commit)),
        (checkout, ("submodule", "update", "--init", "--recursive")),
    )
    for folder, args in steps:
        check(f"git {args[0]}", [*_GIT, *args], cwd=folder, log=log, cancelled=cancelled)
