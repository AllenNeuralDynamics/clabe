"""`GitRepository` for versions: its errors as `VersionError`."""

import contextlib
from collections.abc import Generator
from pathlib import Path

from git import GitCommandError, GitError

from ..repository import CommandCancelled, GitRepository
from ._hooks import VersionCancelled, VersionError, said


@contextlib.contextmanager
def git_errors(log: Path | None = None) -> Generator[None, None, None]:
    """Raises what `GitRepository` raises in the block as `VersionError`; ``log`` has git's output, if given."""
    try:
        yield
    except CommandCancelled as exc:
        raise VersionCancelled(str(exc)) from exc
    except GitCommandError as exc:
        raise VersionError(f"git failed: {said(log) if log else exc.stderr.strip() or exc}") from exc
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
