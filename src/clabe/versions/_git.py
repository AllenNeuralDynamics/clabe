"""The git calls behind versions. Nothing here changes the checkout of the repository itself."""

import fnmatch
import os
import re
import threading
from pathlib import Path

from ._hooks import VersionError, capture, run

#: Seconds `fetch` may take.
FETCH_TIMEOUT = 30.0
_TIMEOUT = 60.0

#: git's housekeeping stays off: it prunes worktrees.
_GIT = ("git", "-c", "gc.auto=0", "-c", "maintenance.auto=false")

_PEELED = "%(if)%(*objecttype)%(then)%(*objecttype) %(*objectname)%(else)%(objecttype) %(objectname)%(end)"


def _git(folder: Path, *args: str, timeout: float = _TIMEOUT, text: str | None = None) -> str | None:
    """git's output in ``folder``; ``None`` when it fails."""
    code, out, _ = capture([*_GIT, *args], cwd=folder, timeout=timeout, text=text)
    return out if code == 0 else None


def fetch(repository: Path) -> bool:
    """Gets the tags (moved ones too) and branches of ``origin``; whether it could."""
    refs = ("+refs/heads/*:refs/remotes/origin/*", "+refs/tags/*:refs/tags/*")
    try:
        done = _git(repository, "fetch", "--quiet", "--no-recurse-submodules", "origin", *refs, timeout=FETCH_TIMEOUT)
    except VersionError:
        return False
    return done is not None


def head(repository: Path) -> str:
    """The commit ``repository`` is on."""
    commit = _git(repository, "rev-parse", "--verify", "--quiet", "HEAD")
    if not commit:
        raise VersionError(f"{repository} is not a git repository with a commit.")
    return commit.strip()


def tags(repository: Path, patterns: list[str]) -> list[tuple[str, str]]:
    """The tags matching one of ``patterns`` and their commits, newest first."""
    listing = _git(
        repository,
        "for-each-ref",
        "--sort=-version:refname",
        "--sort=-creatordate",
        f"--format={_PEELED} %(refname:strip=2)",
        "refs/tags",
    )
    found = (line.split(" ", 2) for line in (listing or "").splitlines())
    return [
        (name, commit)
        for kind, commit, name in found
        if kind == "commit" and any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)
    ]


def resolve(repository: Path, ref: str) -> str:
    """The full commit of a tag or of a commit (short or full).

    Raises:
        VersionError: It is neither, several commits match, or ``origin`` does not have the commit.
    """
    ref = ref.strip()
    if not ref or ref.startswith("-"):
        raise VersionError(f"{ref!r} is not a tag or a commit.")
    if _git(repository, "show-ref", "--verify", "--quiet", f"refs/tags/{ref}") is not None:
        commit = _git(repository, "rev-parse", "--verify", "--quiet", f"refs/tags/{ref}^{{commit}}")
        if commit is None:
            raise VersionError(f"The tag {ref} is not on a commit.")
        return commit.strip()
    commits = _commits(repository, ref)
    if len(commits) > 1:
        raise VersionError(f"{ref} matches several commits: give more of it.")
    if not commits:
        raise VersionError(f"{ref} is not a tag or a commit of this repository.")
    if not _git(
        repository, "for-each-ref", f"--contains={commits[0]}", "--count=1", "refs/remotes/origin", "refs/tags"
    ):
        raise VersionError(f"The commit {ref} is on no branch of origin and no tag.")
    return commits[0]


def _commits(repository: Path, prefix: str) -> list[str]:
    """The commits whose hash starts with ``prefix``."""
    if not re.fullmatch(r"[0-9a-fA-F]{4,40}", prefix):
        return []
    objects = _git(repository, "rev-parse", f"--disambiguate={prefix.lower()}")
    kinds = _git(repository, "cat-file", "--batch-check=%(objecttype) %(objectname)", text=objects) if objects else None
    return [line.split()[1] for line in (kinds or "").splitlines() if line.startswith("commit ")]


def show(repository: Path, commit: str, path: str) -> str | None:
    """A file's text at ``commit``; ``None`` when it is not there."""
    return _git(repository, "show", f"{commit}:{path}")


def ignored(checkout: Path, path: Path) -> bool:
    """Whether git ignores ``path`` in ``checkout`` (it does not ignore a tracked file)."""
    return _git(checkout, "check-ignore", "--quiet", str(path)) is not None


def toplevel(folder: Path) -> Path:
    """The root of the checkout ``folder`` is in."""
    root = _git(folder, "rev-parse", "--show-toplevel")
    if not root:
        raise VersionError(f"{folder} is not in a git repository.")
    return Path(root.strip())


def worktrees(repository: Path) -> list[Path]:
    """The checkouts git knows of."""
    listing = _git(repository, "worktree", "list", "--porcelain") or ""
    return [Path(line.removeprefix("worktree ")) for line in listing.splitlines() if line.startswith("worktree ")]


def add_worktree(repository: Path, checkout: Path, commit: str, log: Path, cancelled: threading.Event) -> None:
    """Checks out ``commit``, detached, with its submodules, in the new folder ``checkout``."""
    # --force: git may still know a folder that is gone
    steps = (
        (repository, ("worktree", "add", "--force", "--detach", str(checkout), commit)),
        (checkout, ("submodule", "update", "--init", "--recursive")),
    )
    for folder, args in steps:
        if code := run([*_GIT, *args], cwd=folder, log=log, cancelled=cancelled):
            raise VersionError(f"git {args[0]} failed (exit code {code})")


def forget_worktree(repository: Path, checkout: Path) -> None:
    """Makes git forget the worktree at ``checkout`` (deleting it, if it is still there), if it knows it."""
    known = {os.path.normcase(path) for path in worktrees(repository)}
    if os.path.normcase(checkout) in known:
        _git(repository, "worktree", "remove", "--force", str(checkout))
