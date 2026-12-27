"""The selection screen of ``clabe run`` in a repository with tags: which experiment, of which version."""

import contextlib
import logging
import sys
import threading
from collections.abc import Callable, Generator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

import httpx

from .. import ui
from ..ui import Action, Choice, ConsoleClient, MessageLevel, PickRequest, PromptCancelledError
from ..workflow import Workflow, select_workflow
from ..workflow._discovery import workflows_by_name
from ._git import toplevel
from ._hooks import VersionCancelled, VersionError
from ._store import Report, VersionInfo, VersionState, VersionStore, open_store
from ._switch import SwitchTo, follow

if TYPE_CHECKING:
    from ..launcher import Launcher

logger = logging.getLogger(__name__)

#: Seconds the list of versions waits for what `origin` says.
_REFRESH_WAIT = 5.0
#: The option of the list that asks for a tag or a commit.
_TYPE = ""

_Work = Callable[[str, Report, threading.Event], VersionInfo]


def select(launcher: "Launcher", path: Path, name: str | None = None) -> Workflow | SwitchTo:
    """The experiment of ``path`` to run, or the version to run instead.

    Asks as `select_workflow` does, unless the working directory is the root of a repository with tags and somebody at a
    terminal is to choose: they can then choose the version too.
    """
    picker = None if name is not None else _open(launcher)
    return picker.select(path) if picker else select_workflow(path, name=name)


def _open(launcher: "Launcher") -> "_Picker | None":
    """The picker, where there is a choice of version and somebody to make it."""
    if launcher.settings.repository_directory is not None or not _at_a_terminal(launcher.client):
        return None
    try:
        store, here = open_store(Path.cwd())
        at_root = toplevel(Path.cwd()).resolve() == Path.cwd().resolve()
        return _Picker(store, here) if at_root and store.tagged() else None
    except VersionError as exc:
        logger.warning("Other versions are not offered: %s", exc)
        return None


def _at_a_terminal(client: ui.Client) -> bool:
    """Whether somebody at ``client`` can answer."""
    if isinstance(client, ConsoleClient):
        from ..logging import clabe_console

        return clabe_console.is_terminal and sys.stdin is not None and sys.stdin.isatty()
    return getattr(client, "interactive", True)


class _Picker:
    """Asks for an experiment of the checkout this process runs, or for another version.

    Args:
        store: The repository's versions.
        here: The version this process runs, unless it is prod.
    """

    def __init__(self, store: VersionStore, here: str | None) -> None:
        self._store = store
        self._prod = store.head()
        self._here = here or self._prod
        self._refresh = threading.Thread(target=self._ask_origin, name="clabe-versions-refresh", daemon=True)

    def select(self, path: Path) -> Workflow | SwitchTo:
        """Asks until an experiment or a version is chosen."""
        workflows = workflows_by_name(path)
        self._refresh.start()
        on_prod = self._here == self._prod
        version = f"Version {self._store.info(self._here).label}  {'prod' if on_prod else 'not prod'}"
        request = PickRequest(
            label="Select experiment to run",
            options=list(workflows),
            allow_none=False,
            field="experiment",
            actions=[Action("v", "Version"), *([Action("r", "Repair prod")] if on_prod else [])],
            note=(version, MessageLevel.INFO if on_prod else MessageLevel.WARNING),
        )
        while True:
            answer = ui.ask(request)
            if not isinstance(answer, Action):
                logger.info("Selected experiment: %s", answer)
                return workflows[answer]
            if answer.key == "r":
                self._repair()
            elif (switch := self._other_version()) is not None:
                return switch

    def _ask_origin(self) -> None:
        """Asks ``origin`` for its versions while the user looks at the experiments."""
        try:
            self._store.refresh()
        except VersionError as exc:
            logger.warning("Could not look for new versions: %s", exc)

    # --- versions ---------------------------------------------------------------------------------------

    def _other_version(self) -> SwitchTo | None:
        """The version chosen, ready to start; ``None`` to go back to the experiments."""
        if self._refresh.is_alive():
            with ui.activity("Looking for versions"):
                self._refresh.join(_REFRESH_WAIT)
        highlighted = self._here
        try:
            while True:
                answer = ui.ask(self._list(highlighted))
                back = isinstance(answer, Action) and answer.key == "escape"
                if back or answer == self._here:
                    return None
                highlighted = (answer.option if isinstance(answer, Action) else answer) or _TYPE
                if isinstance(answer, Action):
                    self._reset(highlighted)
                elif (switch := self._use(self._typed() if highlighted == _TYPE else highlighted)) is not None:
                    return switch
        except (KeyboardInterrupt, PromptCancelledError):
            return None
        except VersionCancelled:
            ui.notify("Cancelled.", MessageLevel.WARNING)
            return None

    def _list(self, highlighted: str) -> PickRequest:
        """The question for a version."""
        versions = self._store.list()
        width = max(len(version.label) for version in versions)
        rows = [Choice(v.commit, f"{v.label:<{width}}  {_describe(v.state)}") for v in versions]
        return PickRequest(
            label="Version for this launch",
            options=[*rows, Choice(_TYPE, "Type a tag or commit...")],
            default=highlighted,
            allow_none=False,
            field="version",
            actions=[Action("r", "Reset or repair"), Action("escape", "Back")],
        )

    def _typed(self) -> str | None:
        """The commit of a tag or commit the user types; ``None`` when there is none."""
        ref = ui.text("Tag or commit").strip()
        if not ref:
            return None
        try:
            with ui.activity(f"Looking for {ref}"):
                return self._store.find(ref).commit
        except VersionError as exc:
            ui.notify(str(exc), MessageLevel.ERROR)
            return None

    def _use(self, commit: str | None) -> SwitchTo | None:
        """Prepares a version if needed, offering to reset a broken one; ``None`` when it cannot be used."""
        if commit is None:
            return None
        if commit == self._here:
            ui.notify("This window runs that version already.")
            return None
        work: _Work = self._store.prepare
        while True:
            info = self._store.info(commit)
            if info.state in (VersionState.READY, VersionState.PROD):
                return SwitchTo(self._store, commit)
            if info.state is VersionState.BROKEN:
                if not self._wants_reset(info):
                    return None
                work = self._store.reset
            if not self._do(work, info) and self._store.info(commit).state is not VersionState.BROKEN:
                return None

    def _wants_reset(self, info: VersionInfo) -> bool:
        """Says why a version is broken, and asks whether to reset it."""
        answer = ui.ask(
            PickRequest(
                label=info.label,
                options=[Choice("reset", "Reset this version"), Choice("back", "Back")],
                allow_none=False,
                field="broken version",
                note=(f"This version could not be prepared: {info.error}", MessageLevel.ERROR),
            )
        )
        return answer == "reset"

    def _reset(self, commit: str) -> None:
        """Resets a version of the list (repairs prod), once confirmed."""
        if commit == _TYPE:
            return
        if commit == self._prod:
            self._repair()
            return
        info = self._store.info(commit)
        if commit == self._here:
            ui.notify("This window runs that version: reset it from prod.", MessageLevel.WARNING)
        elif info.state is VersionState.NEW:
            ui.notify(f"{info.label} is not on this machine: there is nothing to reset.")
        elif ui.confirm(
            f"Reset {info.label}? Its folder is deleted and prepared again (several minutes). Session records are kept.",
            default=True,
        ):
            self._do(self._store.reset, info)

    def _do(self, work: _Work, info: VersionInfo) -> bool:
        """Prepares or resets a version, showing its steps; whether it worked."""
        ui.notify(f"Preparing {info.label}. This happens once per version. Ctrl+C cancels.")
        try:
            with _progress() as show:
                follow(lambda report, cancelled: work(info.commit, report, cancelled), show)
        except VersionCancelled:
            raise
        except VersionError as exc:
            ui.notify(str(exc), MessageLevel.ERROR)
            return False
        return True

    # --- prod -------------------------------------------------------------------------------------------

    def _repair(self) -> None:
        """Hands the repair of prod to the rig's page and ends this process; without a daemon, says how to do it."""
        page = _repair_page(self._store.repository)
        if page is None:
            ui.acknowledge(
                "This window runs from prod, which has to be closed to be repaired. Close it, then run:\n\n"
                f'uvx --from aind-clabe clabe versions repair --repository "{self._store.repository}"',
                title="Repair prod",
            )
            return
        if ui.confirm(
            "Repair prod? This window runs from it, so it closes and the repair continues on the rig's page. "
            "Settings and session records are kept.",
            default=True,
        ):
            from .._process import open_in_browser

            open_in_browser(page)
            raise SystemExit(0)


def _describe(state: VersionState) -> str:
    """What a list says about a version."""
    return "needs preparing" if state is VersionState.NEW else state.value


@contextlib.contextmanager
def _progress() -> Generator[Report, None, None]:
    """Shows the step reported last as live work, and those before it as done."""
    current = contextlib.ExitStack()
    done: list[str] = []

    def show(step: str) -> None:
        current.close()
        if done:
            ui.notify(f"Done: {done[-1]}", MessageLevel.SUCCESS)
        done.append(step)
        current.enter_context(ui.activity(step))

    with current:
        yield show


def _repair_page(repository: Path) -> str | None:
    """The page of this machine's daemon that offers to repair ``repository``, if it has one."""
    from ..daemon._cli import open_url
    from ..daemon._handoff import locate
    from ..daemon._local import DaemonRefused, reach
    from ..daemon._settings import DaemonSettings

    daemon = reach(start=False)
    if daemon is None:
        return None
    try:
        offered: Sequence[tuple[str, str]] = [(r.name, r.path) for r in daemon.repositories()]
    except (httpx.HTTPError, DaemonRefused):
        return None
    found = locate(list(offered), repository)
    if found is None:
        return None
    url = open_url(DaemonSettings())
    return f"{url}{'&' if '?' in url else '?'}repair={quote(found[0], safe='')}"
