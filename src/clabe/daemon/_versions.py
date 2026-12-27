"""Versions of the daemon's repositories (see `clabe.versions`): listed, and prepared, reset or repaired one at a time
in the background."""

import contextlib
import datetime
import logging
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ..versions import VersionCancelled, VersionError, VersionInfo, VersionState, VersionStore, open_store, version_at
from ..versions._hooks import tail
from ._settings import RepositoryConfig

logger = logging.getLogger(__name__)

VersionAction = Literal["prepare", "reset", "repair"]


class UnknownVersion(VersionError):
    """There is no such version, or the repository has none."""


class VersionListing(BaseModel):
    """The versions of a repository."""

    enabled: bool = Field(description="The repository offers versions (`[tool.clabe] versions`)")
    versions: list[VersionInfo] = Field(default=[], description="Prod first, then the others, the newest tag first")


class VersionBody(BaseModel):
    """What to do with which version."""

    ref: str | None = Field(default=None, description="A tag or a commit (short or full); not needed to repair prod")
    action: VersionAction = "prepare"


class VersionTask(BaseModel):
    """A version being prepared, reset or repaired, or the last one that was."""

    repository: str
    ref: str = Field(description="The version's commit")
    label: str
    action: VersionAction
    steps: list[str] = Field(description="Every step, in order")
    step: str | None = Field(default=None, description="The step going on, or the last one")
    status: Literal["running", "done", "failed", "cancelled"] = "running"
    error: str | None = None
    log_tail: list[str] = []
    started_at: datetime.datetime


class CheckedOut:
    """The version a run is launched in: nobody deletes or prepares it until `release`."""

    def __init__(self, store: VersionStore, commit: str) -> None:
        self._using = contextlib.ExitStack()
        self._using.enter_context(store.using(commit))
        try:
            self.folder = store.ready_to_start(commit)
        except BaseException:
            self.release()
            raise
        self.commit, self.label = commit, store.info(commit).label

    def release(self) -> None:
        """Lets others have the version again."""
        self._using.close()


class Versions:
    """The versions of repositories, and the one background task that changes them.

    Args:
        find: The repository of a name.
        command: How to call clabe in a repository's environment.
        starting: Called before a task starts, e.g. to let go of runs that ended.
        refuse: Raises when a task cannot start now.
        lock: Held while a task or a run starts, so that only one of them does.
    """

    def __init__(
        self,
        find: Callable[[str], RepositoryConfig],
        command: list[str],
        *,
        starting: Callable[[], object],
        refuse: Callable[[], None],
        lock: threading.Lock,
    ) -> None:
        self._find = find
        self._command = command
        self._starting = starting
        self._refuse = refuse
        self._lock = lock
        self._stores: dict[Path, VersionStore] = {}
        self._task: VersionTask | None = None
        self._log: Path | None = None
        self._cancelled = threading.Event()
        self._thread: threading.Thread | None = None

    def store(self, name: str) -> VersionStore:
        """The versions of the repository called ``name``.

        Raises:
            VersionError: It is not a git repository, or only a part of one.
        """
        path = self._find(name).path.resolve()
        if path not in self._stores:
            root = open_store(path)[0].repository
            if root != path:
                raise UnknownVersion(f"{name} is in the repository {root}: it has no versions of its own.")
            self._stores[path] = VersionStore(path, command=self._command)
        return self._stores[path]

    def find(self, name: str, ref: str) -> tuple[VersionStore, VersionInfo]:
        """A version of the repository called ``name``, by tag or commit."""
        store = self.store(name)
        try:
            return store, store.find(ref)
        except VersionError as exc:
            raise UnknownVersion(str(exc)) from exc

    def list(self, name: str, *, refresh: bool = False) -> VersionListing:
        """The versions of the repository called ``name``."""
        try:
            store = self.store(name)
            if store.project().versions is None:
                return VersionListing(enabled=False)
        except VersionError as exc:
            logger.debug("No versions of %s: %s", name, exc)
            return VersionListing(enabled=False)
        return VersionListing(enabled=True, versions=store.list(refresh=refresh))

    def folder(self, name: str, ref: str | None) -> Path:
        """Where to list the experiments of a version (of prod without ``ref``)."""
        task = self._task
        if ref is None or (found := self.find(name, ref))[1].state is VersionState.PROD:
            if task is not None and task.status == "running" and (task.repository, task.action) == (name, "repair"):
                raise VersionError(f"{name} is being repaired.")
            return self._find(name).path
        store, info = found
        if info.state is not VersionState.READY:
            raise VersionError(f"{info.label} is not ready: {info.error or info.state.value}")
        return store.path(info.commit)

    def check_out(self, name: str, commit: str | None) -> CheckedOut | None:
        """The version to launch a run in; ``None`` for prod."""
        if commit is None:
            return None
        store = self.store(name)
        return None if commit == store.head() else CheckedOut(store, commit)

    # --- the task ---------------------------------------------------------------------------------------

    def running(self) -> VersionTask | None:
        """The task going on, if any."""
        task = self._task
        return task if task is not None and task.status == "running" else None

    def task(self) -> VersionTask | None:
        """The task going on or the last one, with the end of its output."""
        if self._task is None:
            return None
        return self._task.model_copy(update={"log_tail": tail(self._log) if self._log else []})

    def start(self, name: str, body: VersionBody) -> VersionTask:
        """Starts a task.

        Raises:
            UnknownVersion: There is no such version.
            VersionError: It cannot start now: the machine is busy, or another task is going on.
        """
        store = self.store(name)
        if body.action != "repair":
            if body.ref is None:
                raise UnknownVersion("Which version? Give a tag or a commit.")
            info = self.find(name, body.ref)[1]
            if body.action == "reset" and info.state is VersionState.PROD:
                raise VersionError("This is prod: repair it instead.")
        else:
            info = store.info(store.head())
        task = VersionTask(
            repository=name,
            ref=info.commit,
            label=info.label,
            action=body.action,
            steps=store.steps(info.commit),
            started_at=datetime.datetime.now(datetime.UTC),
        )
        self._starting()
        with self._lock:
            if (going := self.running()) is not None:
                raise VersionError(f"{going.label} of {going.repository} is being prepared.")
            before, self._task = self._task, task  # first: whoever takes the machine from here on sees it
            try:
                self._refuse()
            except BaseException:
                self._task = before
                raise
            self._cancelled, self._log = threading.Event(), store.log(info.commit)
            self._thread = threading.Thread(
                target=self._work, args=(store, task, self._cancelled), name="clabe-version-task", daemon=True
            )
            self._thread.start()
        return task

    def cancel(self, *, wait: float = 0.0) -> VersionTask:
        """Cancels the task going on, waiting up to ``wait`` seconds for all it started to end.

        Raises:
            VersionError: There is none.
        """
        if (task := self.running()) is None:
            raise VersionError("No version is being prepared.")
        self._cancelled.set()
        if self._thread is not None:
            self._thread.join(wait)
        return task

    def _work(self, store: VersionStore, task: VersionTask, cancelled: threading.Event) -> None:
        """Does ``task``."""
        logger.info("Version %s of %s: %s", task.label, task.repository, task.action)

        def report(step: str) -> None:
            task.step = step

        try:
            if task.action == "repair":
                store.repair(report, cancelled)
            else:
                (store.reset if task.action == "reset" else store.prepare)(task.ref, report, cancelled)
            task.status = "done"
        except VersionCancelled:
            task.status = "cancelled"
        except VersionError as exc:
            task.error, task.status = str(exc), "failed"
        except Exception as exc:  # the task ends, whatever happens
            logger.exception("Version task failed")
            task.error, task.status = f"{type(exc).__name__}: {exc}", "failed"
        logger.info("Version %s of %s: %s %s", task.label, task.repository, task.status, task.error or "")


def version_of(folder: Path | None) -> str | None:
    """The label of the version ``folder`` is in, if any."""
    record = next(filter(None, map(version_at, folder.parents)), None) if folder else None
    return record.label if record else None


def version_errors(call):
    """Calls ``call``, answering a `VersionError` with its HTTP status."""
    try:
        return call()
    except VersionError as exc:
        raise HTTPException(status_code=404 if isinstance(exc, UnknownVersion) else 409, detail=str(exc)) from exc


def version_routes(api: APIRouter, versions: Versions, guarded: Callable) -> None:
    """The routes about versions; ``guarded`` calls a function, answering its errors with their HTTP status."""

    @api.get("/repositories/{name}/versions", response_model=VersionListing)
    def listing(name: str, refresh: bool = False) -> VersionListing:
        """The versions of a repository on this machine and those it offers; ``refresh`` asks its origin first."""
        return guarded(lambda: versions.list(name, refresh=refresh))

    @api.post(
        "/repositories/{name}/versions",
        status_code=202,
        response_model=VersionTask,
        responses={404: {"description": "No such version"}, 409: {"description": "The machine is busy"}},
    )
    def start(name: str, body: VersionBody) -> VersionTask:
        """Prepares or resets a version, or repairs prod, in the background: one at a time, while no run goes on and
        nobody has leased the machine. Follow it at ``/versions/task``."""
        return guarded(lambda: versions.start(name, body))

    @api.get("/versions/task", response_model=VersionTask | None)
    def task() -> VersionTask | None:
        """The version being prepared, reset or repaired, or the last one that was."""
        return versions.task()

    @api.delete("/versions/task", response_model=VersionTask, responses={409: {"description": "There is none"}})
    def cancel() -> VersionTask:
        """Cancels it: all it started ends, and a version being prepared is deleted."""
        return guarded(versions.cancel)
