"""The versions of an experiment repository kept on this machine: prepared, reset, repaired and deleted.

The layout, in the versions directory::

    <repository name>-<hash of its path>/
        <commit>.lock           held while the version is prepared, deleted or run
        records/                session records of deleted versions
        <commit>/               (12 characters)
            version.json        its state
            prepare.log
            <repository name>/  the checkout
"""

import contextlib
import datetime
import fnmatch
import hashlib
import logging
import os
import re
import shutil
import sys
import threading
import time
import tomllib
from collections.abc import Callable, Generator, Sequence
from enum import StrEnum
from pathlib import Path
from typing import ClassVar, Literal, NamedTuple

from pydantic import BaseModel, Field, ValidationError

from .._project import ProjectConfig, ProjectError, parse_project, read_project
from ..launcher._session_lock import SessionAlreadyRunningError, single_session_lock
from ..settings import EnvSettings
from ..workflow import ExperimentListing
from . import _files, _git
from ._hooks import VersionCancelled, VersionError, check, run, script_command, tail
from ._releases import cached_names, label, release_names

logger = logging.getLogger(__name__)

#: How clabe is called in a checkout's own environment.
COMMAND = ("uv", "run", "--directory", "{repository}", "clabe")
MAIN_FILE = "main.py"
#: The settings file of a checkout that declares none.
DEFAULT_CONFIG = Path("local/clabe.yml")
#: The first clabe that lists experiments and serves a run as versions need.
MINIMUM_CLABE = (0, 18)
#: Seconds for which what `origin` said last is current.
FETCH_AGE = 60.0
_LOCK_WAIT = 1.0
_NAME = re.compile(r"[0-9a-f]{12}")

#: Told each step as it starts.
Report = Callable[[str], None]


class VersionState(StrEnum):
    """What can be done with a version."""

    PROD = "prod"
    READY = "ready"
    NEW = "new"
    PREPARING = "preparing"
    BROKEN = "broken"


class VersionInfo(BaseModel):
    """A version of a repository."""

    commit: str
    tag: str | None = None
    release: str | None = Field(default=None, description="The name of its release")
    label: str = Field(description="Its release's name, else its tag, else its short commit")
    state: VersionState = Field(
        description="prod: the repository itself; ready: can be started; new: needs preparing; preparing; broken"
    )
    error: str | None = Field(default=None, description="Why it is broken")


class VersionsSettings(EnvSettings):
    """Where versions are kept, from environment variables (``CLABE_VERSIONS_<FIELD>``)."""

    __env_prefix__: ClassVar[str | None] = "CLABE_VERSIONS_"

    directory: Path | None = Field(
        default=None, description="Where versions are kept; defaults to %LOCALAPPDATA%\\clabe\\experiments"
    )
    keep: int = Field(default=3, ge=1, description="Ready versions kept per repository, the last used ones")

    def path(self) -> Path:
        """``directory``, or its default."""
        from ..daemon._install import default_working_directory

        return self.directory or default_working_directory() / "experiments"


class _Record(BaseModel):
    """A version's ``version.json``."""

    repository: Path
    commit: str
    label: str
    state: Literal["preparing", "ready", "broken"]
    error: str | None = None
    config: Path | None = None  # the settings file copied from prod
    used_at: datetime.datetime

    def write(self, folder: Path) -> None:
        """Replaces the record in ``folder``."""
        new = folder / "version.json.new"
        new.write_text(self.model_dump_json(indent=2), encoding="utf-8")
        new.replace(folder / "version.json")


def read_record(folder: Path) -> _Record | None:
    """The record of the version kept in ``folder``, if it is one."""
    try:
        return _Record.model_validate_json((folder / "version.json").read_text(encoding="utf-8"))
    except (OSError, ValidationError, UnicodeDecodeError):
        return None


class _Step(NamedTuple):
    """One step of preparing a checkout."""

    name: str
    work: Callable[[], None]


class VersionStore:
    """The versions of ``repository`` (prod).

    Args:
        repository: The root of the repository people normally run.
        settings: Where versions are kept.
        command: How to call clabe in a checkout; ``{repository}`` is its path.
    """

    def __init__(
        self, repository: Path, *, settings: VersionsSettings | None = None, command: Sequence[str] = COMMAND
    ) -> None:
        self.repository = Path(repository).resolve()
        self.settings = settings or VersionsSettings()
        self._clabe = tuple(command)
        digest = hashlib.sha256(os.path.normcase(self.repository).encode()).hexdigest()[:8]
        self._root = self.settings.path().resolve() / f"{self.repository.name}-{digest}"
        self._fetched_at: float | None = None

    # --- finding ----------------------------------------------------------------------------------------

    def project(self) -> ProjectConfig:
        """Prod's ``[tool.clabe]``."""
        try:
            return read_project(self.repository)
        except ProjectError as exc:
            raise VersionError(str(exc)) from exc

    def refresh(self) -> None:
        """Asks ``origin`` for its tags, branches and release names; without a network, nothing changes."""
        _git.fetch(self.repository)
        release_names(self.repository, self._names)
        self._fetched_at = time.monotonic()

    def head(self) -> str:
        """Prod's commit."""
        return _git.head(self.repository)

    def find(self, ref: str) -> VersionInfo:
        """The version of a tag or a commit (short or full), asking ``origin`` unless it was asked just now or
        ``ref`` is a commit already here.

        Raises:
            VersionError: There is none.
        """
        commit = None
        if re.fullmatch(r"[0-9a-fA-F]{7,40}", ref.strip()) and not self._is_tag(ref):
            with contextlib.suppress(VersionError):
                commit = _git.resolve(self.repository, ref)
        if commit is None:
            if self._fetched_at is None or time.monotonic() - self._fetched_at > FETCH_AGE:
                self.refresh()
            commit = _git.resolve(self.repository, ref)
        info = self.info(commit)
        if self._is_tag(ref):
            release = cached_names(self._names).get(ref.strip())
            info = info.model_copy(
                update={"tag": ref.strip(), "release": release, "label": label(commit, ref.strip(), release)}
            )
        return info

    def info(self, commit: str) -> VersionInfo:
        """The version of a full commit."""
        return self._info(commit, *self._labels().get(commit, (None, None)), prod=commit == self.head())

    def path(self, commit: str) -> Path:
        """The checkout of a version; the repository for prod's commit."""
        if commit == self.head():
            return self.repository
        return self._checkout(commit)

    def log(self, commit: str) -> Path:
        """The log of the last time a version (or prod, by its commit) was prepared."""
        return self._root / "prod.log" if commit == self.head() else self._folder(commit) / "prepare.log"

    def _is_tag(self, ref: str) -> bool:
        """Whether ``ref`` is the name of a tag."""
        return any(tag == ref.strip() for tag, _ in _git.tags(self.repository, ["*"]))

    def _labels(self) -> dict[str, tuple[str, str | None]]:
        """The tag and release name of each tagged commit: an offered tag first, then one with a release."""
        return self._best(self._tags())

    def _tags(self) -> list[tuple[str, str, bool]]:
        """Every tag, its commit and whether it is offered, newest first."""
        patterns = self.project().versions or []
        return [
            (tag, commit, any(fnmatch.fnmatchcase(tag, pattern) for pattern in patterns))
            for tag, commit in _git.tags(self.repository, ["*"])
        ]

    def _best(self, tags: list[tuple[str, str, bool]]) -> dict[str, tuple[str, str | None]]:
        """`_labels`, from ``tags``."""
        names = cached_names(self._names)
        best: dict[str, tuple[str, str | None]] = {}
        for tag, commit, _ in sorted(tags, key=lambda item: (not item[2], item[0] not in names)):
            best.setdefault(commit, (tag, names.get(tag)))
        return best

    def _info(self, commit: str, tag: str | None, release: str | None, *, prod: bool) -> VersionInfo:
        """A version with its state now."""
        state, error = (VersionState.PROD, None) if prod else self._state(commit)
        return VersionInfo(
            commit=commit, tag=tag, release=release, label=label(commit, tag, release), state=state, error=error
        )

    def _state(self, commit: str, *, mine: bool = False) -> tuple[VersionState, str | None]:
        """A version's state and what is wrong with it; ``mine``: its lock is held here."""
        folder = self._folder(commit)
        if not folder.exists():
            return VersionState.NEW, None
        record = read_record(folder)
        if record is None:
            return VersionState.BROKEN, "Its version.json cannot be read."
        if record.state == "preparing":
            if not mine and self._locked(commit):
                return VersionState.PREPARING, None
            return VersionState.BROKEN, "Preparing it was interrupted."
        if record.state == "ready" and not _linked(self._checkout(commit)):
            return VersionState.BROKEN, "Its folder is damaged, or the repository was cloned again."
        return VersionState(record.state), record.error

    # --- changing ---------------------------------------------------------------------------------------

    def steps(self, commit: str) -> list[str]:
        """The steps `prepare` or `reset` reports (`repair`, for prod's commit)."""
        log, never = Path(), threading.Event()
        if commit == self.head():
            return [step.name for step in self._setup(self.repository, self.project(), log, never)]
        return [step.name for step in self._plan(commit, log, never)]

    def prepare(self, commit: str, report: Report, cancelled: threading.Event) -> VersionInfo:
        """Makes a version ready to start, unless it is.

        Raises:
            VersionCancelled: ``cancelled`` was set; nothing is left of it.
            VersionError: It failed (the version is then broken), is broken already, or is in use.
        """
        if commit == self.head():
            return self.info(commit)
        with self.using(commit):
            state, error = self._state(commit, mine=True)
            if state is VersionState.BROKEN:
                raise VersionError(f"{self._label(commit)} is broken: {error} Reset it first.")
            if state is not VersionState.READY:
                self._check_clabe(commit)
                self._prepare(commit, report, cancelled)
        return self.info(commit)

    def reset(self, commit: str, report: Report, cancelled: threading.Event) -> VersionInfo:
        """Deletes a version, keeping its session records, and prepares it again. Raises as `prepare` does; a version
        in use is untouched."""
        if commit == self.head():
            raise VersionError("This is prod: repair it instead.")
        self._check_clabe(commit)
        with self.using(commit):
            self._delete(commit[:12])
            self._prepare(commit, report, cancelled)
        return self.info(commit)

    def repair(self, report: Report, cancelled: threading.Event) -> None:
        """Runs ``prepare`` and ``verify`` again in prod, at the commit it is on.

        Raises:
            VersionCancelled: ``cancelled`` was set.
            VersionError: It failed, a session is running, or this Python is the one to repair.
        """
        for own in (sys.prefix, sys.executable):
            if Path(own).absolute().is_relative_to(self.repository) or Path(own).resolve().is_relative_to(
                self.repository
            ):
                raise VersionError(f"This clabe runs from {self.repository}, which it cannot repair: use another one.")
        log = self.log(self.head())
        with self._lock("prod", "Prod is being repaired already."), _no_session():
            log.unlink(missing_ok=True)
            for step in self._setup(self.repository, self.project(), log, cancelled):
                self._do(step, report, cancelled)

    def clear(self) -> int:
        """Deletes every version, keeping session records; how many.

        Raises:
            VersionError: Some are in use; the others are deleted.
        """
        deleted, kept = 0, []
        for folder in self._folders():
            try:
                with self._lock(folder.name, f"{folder} is in use."):
                    self._delete(folder.name)
                deleted += 1
            except VersionError as exc:
                kept.append(str(exc))
        self._sweep()
        if kept:
            raise VersionError(f"Deleted {deleted}; not deleted: {' '.join(kept)}")
        return deleted

    def ready_to_start(self, commit: str) -> Path:
        """The checkout to start a ready version (or prod) in, with a fresh copy of prod's settings file."""
        if commit == self.head():
            return self.repository
        state, error = self._state(commit)
        if state is not VersionState.READY:
            raise VersionError(f"{self._label(commit)} is not ready to start: {error or state.value}")
        self._write(commit, "ready", config=self._copy_config(commit))
        return self._checkout(commit)

    @contextlib.contextmanager
    def using(self, commit: str) -> Generator[None, None, None]:
        """Keeps a version from being prepared, deleted or started by anyone else during the block.

        Raises:
            VersionError: Someone else has it.
        """
        with self._lock(commit[:12], f"{self._label(commit)} is in use or being prepared."):
            yield

    def command(self, checkout: Path) -> list[str]:
        """How to call clabe in ``checkout``."""
        return [part.replace("{repository}", str(checkout)) for part in self._clabe]

    # --- how --------------------------------------------------------------------------------------------

    @property
    def _names(self) -> Path:
        """Where the release names are kept."""
        return self._root / "releases.json"

    def _folder(self, commit: str) -> Path:
        """The folder of a version."""
        return self._root / commit[:12]

    def _checkout(self, commit: str) -> Path:
        """The checkout of a version."""
        return self._folder(commit) / self.repository.name

    def _folders(self) -> list[Path]:
        """The folders of versions, the last used first."""
        if not self._root.is_dir():
            return []
        folders = [path for path in self._root.iterdir() if _NAME.fullmatch(path.name) and path.is_dir()]
        records = {path: read_record(path) for path in folders}
        never = datetime.datetime.min.replace(tzinfo=datetime.UTC)
        return sorted(folders, key=lambda path: record.used_at if (record := records[path]) else never, reverse=True)

    def _label(self, commit: str) -> str:
        """What a version is called."""
        return label(commit, *self._labels().get(commit, (None, None)))

    def _write(
        self,
        commit: str,
        state: Literal["preparing", "ready", "broken"],
        error: str | None = None,
        config: Path | None = None,
    ) -> None:
        """Records a version's state, and that it was used now."""
        _Record(
            repository=self.repository,
            commit=commit,
            label=self._label(commit),
            state=state,
            error=error,
            config=config,
            used_at=datetime.datetime.now(datetime.UTC),
        ).write(self._folder(commit))

    @contextlib.contextmanager
    def _lock(self, name: str, held: str, wait: float = _LOCK_WAIT) -> Generator[None, None, None]:
        """Holds the lock called ``name``; ``held`` is the error when someone else does."""
        self._root.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + wait
        with contextlib.ExitStack() as stack:
            while True:
                try:
                    stack.enter_context(single_session_lock(self._root / f"{name}.lock"))
                    break
                except SessionAlreadyRunningError as exc:
                    if time.monotonic() >= deadline:
                        raise VersionError(held) from exc
                    time.sleep(0.05)
            yield

    def _locked(self, commit: str) -> bool:
        """Whether someone holds the lock of a version."""
        try:
            with self._lock(commit[:12], "held", wait=0):
                return False
        except VersionError:
            return True

    def _prepare(self, commit: str, report: Report, cancelled: threading.Event) -> None:
        """Prepares a version that has no folder; its lock is held here."""
        self._sweep()
        self._folder(commit).mkdir(parents=True)
        self._write(commit, "preparing")
        try:
            for step in self._plan(commit, self.log(commit), cancelled):
                self._do(step, report, cancelled)
        except VersionCancelled:
            try:
                self._delete(commit[:12])
            except VersionError as exc:
                self._write(commit, "broken", f"Cancelled, but not deleted: {exc}")
            raise
        except (VersionError, ProjectError, OSError) as exc:
            self._write(commit, "broken", str(exc))
            raise VersionError(str(exc)) from exc
        record = read_record(self._folder(commit))
        self._write(commit, "ready", config=record.config if record else None)
        self._prune(commit)

    @staticmethod
    def _do(step: _Step, report: Report, cancelled: threading.Event) -> None:
        """Reports a step and does it."""
        if cancelled.is_set():
            raise VersionCancelled("Cancelled.")
        report(step.name)
        step.work()

    def _plan(self, commit: str, log: Path, cancelled: threading.Event) -> list[_Step]:
        """The steps that prepare a version."""
        checkout = self._checkout(commit)

        def check_out() -> None:
            _git.add_worktree(self.repository, checkout, commit, log, cancelled)
            self._write(commit, "preparing", config=self._copy_config(commit))

        return [
            _Step("Check out the code and submodules", check_out),
            *self._setup(checkout, self._declared(commit), log, cancelled),
        ]

    def _setup(self, checkout: Path, project: ProjectConfig, log: Path, cancelled: threading.Event) -> list[_Step]:
        """The steps that make ``checkout`` runnable, and check that it is."""

        def script(name: str, path: Path) -> _Step:
            def work() -> None:
                if not (checkout / path).is_file():
                    raise VersionError(f"{path.as_posix()} is not in this version.")
                check(path.as_posix(), script_command(checkout / path), cwd=checkout, log=log, cancelled=cancelled)

            return _Step(f"{name} ({path.as_posix()})", work)

        def sync() -> None:
            check("uv sync", ["uv", "sync"], cwd=checkout, log=log, cancelled=cancelled)

        steps = [script("Prepare", project.prepare) if project.prepare else _Step("Prepare (uv sync)", sync)]
        if project.verify:
            steps.append(script("Verify", project.verify))
        return [*steps, _Step("Check the experiments load", lambda: self._check_loads(checkout, log, cancelled))]

    def _declared(self, commit: str) -> ProjectConfig:
        """A version's ``[tool.clabe]``, with prod's scripts for those it does not declare. Prod's ``verify`` is left out
        of a version that does not have the script."""
        try:
            text = _git.show(self.repository, commit, "pyproject.toml") or ""
            own = parse_project(text, f"pyproject.toml of {commit[:7]}")
        except ProjectError as exc:
            raise VersionError(str(exc)) from exc
        prod = self.project()
        verify = own.verify or prod.verify
        if verify and not own.verify and _git.show(self.repository, commit, verify.as_posix()) is None:
            verify = None
        return own.model_copy(update={"prepare": own.prepare or prod.prepare, "verify": verify})

    def _check_clabe(self, commit: str) -> None:
        """Refuses a version whose ``uv.lock`` has a clabe that cannot be started by this one."""
        text = _git.show(self.repository, commit, "uv.lock")
        try:
            packages = tomllib.loads(text or "").get("package", [])
        except tomllib.TOMLDecodeError as exc:
            raise VersionError(f"The uv.lock of {self._label(commit)} cannot be read: {exc}") from exc
        locked = next((str(p.get("version") or "") for p in packages if p.get("name") == "aind-clabe"), "")
        parts = re.match(r"(\d+)\.(\d+)", locked)
        if parts and (int(parts[1]), int(parts[2])) < MINIMUM_CLABE:
            needed = ".".join(map(str, MINIMUM_CLABE))
            raise VersionError(f"{self._label(commit)} uses clabe {locked}; versions need {needed} or later.")

    def _check_loads(self, checkout: Path, log: Path, cancelled: threading.Event) -> None:
        """Checks that clabe lists the experiments of ``checkout`` in its environment."""
        output = log.with_name(f"{log.stem}-experiments.json")
        try:
            args = [*self.command(checkout), "list", MAIN_FILE, "--json"]
            run(args, cwd=checkout, log=log, cancelled=cancelled, output=output)
            listing = ExperimentListing.model_validate_json(output.read_bytes())
        except ValidationError as exc:
            raise VersionError(f"The experiments could not be listed: {' / '.join(tail(log, 5))}") from exc
        finally:
            output.unlink(missing_ok=True)
        if listing.errors:
            raise VersionError("; ".join(f"{Path(e.file).name}: {e.error}" for e in listing.errors))
        if not listing.experiments:
            raise VersionError(f"{MAIN_FILE} has no experiments.")

    def _copy_config(self, commit: str) -> Path | None:
        """Copies prod's settings file to where the version reads its own; the path copied to, if any.

        The copy goes when prod's file does. A version that declares no ``config`` keeps a file it has already.
        """
        checkout, declared = self._checkout(commit), self._declared(commit).config
        target = declared or DEFAULT_CONFIG
        record = read_record(self._folder(commit))
        copied = record is not None and record.config == target
        if declared is None and (checkout / target).exists() and not copied:
            return None
        source = self.repository / (self.project().config or DEFAULT_CONFIG)
        if not source.is_file():
            if copied:
                (checkout / target).unlink(missing_ok=True)
            return None
        if not _git.ignored(checkout, target):
            raise VersionError(f"{target.as_posix()} is not git-ignored in {self._label(commit)}: settings go there.")
        (checkout / target).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, checkout / target)
        return target

    def _delete(self, name: str) -> None:
        """Deletes the version folder called ``name``, keeping its session records; its lock is held here."""
        folder = self._root / name
        if not _NAME.fullmatch(name) or folder.resolve().parent != self._root:
            raise VersionError(f"{folder} is not a version folder.")
        if not folder.exists():
            return
        away = _files.move_away(folder)
        with contextlib.suppress(VersionError):
            _git.forget_worktree(self.repository, folder / self.repository.name)
        self._discard(away)

    def _discard(self, away: Path) -> None:
        """Deletes a folder that was moved away."""
        _files.discard(away, self.repository.name, self._root / "records")

    def _sweep(self) -> None:
        """Tries again to delete what an earlier deletion left."""
        for path in self._root.glob("*.deleted-*"):
            self._discard(path)

    def _prune(self, latest: str) -> None:
        """Deletes the least recently used ready versions beyond ``keep``; ``latest`` stays, and so does one in use."""
        ready = [f for f in self._folders() if (r := read_record(f)) is not None and r.state == "ready"]
        for folder in ready[self.settings.keep :]:
            if folder.name == latest[:12]:
                continue
            try:
                with self._lock(folder.name, f"{folder} is in use."):
                    self._delete(folder.name)
            except VersionError as exc:
                logger.info("Keeping an old version: %s", exc)

    def list(self, *, refresh: bool = False) -> list[VersionInfo]:
        """Prod, the tags the repository offers (newest first), then the other versions on this machine."""
        if refresh:
            self.refresh()
        tags, head = self._tags(), self.head()
        names = self._best(tags)
        offered = [commit for _, commit, is_offered in tags if is_offered]
        kept = [record.commit for folder in self._folders() if (record := read_record(folder)) is not None]
        return [
            self._info(c, *names.get(c, (None, None)), prod=c == head) for c in dict.fromkeys([head, *offered, *kept])
        ]


@contextlib.contextmanager
def _no_session() -> Generator[None, None, None]:
    """Keeps `clabe run --single-session` from starting during the block."""
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(single_session_lock())
        except SessionAlreadyRunningError as exc:
            raise VersionError("A clabe session is running on this machine: end it first.") from exc
        yield


def _linked(checkout: Path) -> bool:
    """Whether git still knows the worktree ``checkout``."""
    try:
        pointer = (checkout / ".git").read_text(encoding="utf-8").strip()
    except OSError:
        return False
    return Path(pointer.removeprefix("gitdir: ")).is_dir()


def version_at(checkout: Path) -> _Record | None:
    """The record of the version whose checkout is ``checkout``, if it is one."""
    record = read_record(Path(checkout).resolve().parent)
    return record if record is not None and record.repository.name == Path(checkout).resolve().name else None


def open_store(folder: Path) -> tuple[VersionStore, str | None]:
    """The versions of the repository ``folder`` is in, and the commit of the version it is in, unless it is prod."""
    root = _git.toplevel(folder)
    record = version_at(root)
    return VersionStore(record.repository if record else root), record.commit if record else None
