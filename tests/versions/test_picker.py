"""The selection screen of ``clabe run`` in a repository that offers versions."""

import types
from pathlib import Path

import pytest

from clabe import ui
from clabe.daemon._host import RepositoryInfo
from clabe.ui import Action, ClientSession, MessageLevel
from clabe.versions import VersionState, VersionStore, _picker
from clabe.versions._picker import select
from clabe.versions._switch import SwitchTo
from clabe.workflow import Workflow

from ..conftest import MockClient
from .conftest import git

_TWO = "from clabe.workflow import Workflow\na = Workflow('alpha')\nb = Workflow('beta')\n"
V, BACK = Action("v", "Version"), Action("escape", "Back")


class _Screen:
    """The selection screen of a rig whose repository is the working directory, with scripted answers."""

    def __init__(self, rig, monkeypatch) -> None:
        self.rig, self.client = rig, MockClient()
        self.main = rig.tmp / "main.py"
        self.main.write_text(_TWO)
        monkeypatch.setattr(_picker, "open_store", self._open)
        self.here = None

    def _open(self, folder):
        assert folder == Path.cwd()
        return self.rig.store(), self.here

    def choose(self, *picks, name=None, texts=(), confirms=(), **settings):
        self.client.answers = {"pick": list(picks), "text": list(texts), "confirm": list(confirms)}
        launcher = types.SimpleNamespace(
            client=self.client, settings=types.SimpleNamespace(**{"repository_directory": None} | settings)
        )
        with ui.bind(ClientSession(self.client)):
            return select(launcher, self.main, name)

    def picks(self) -> list[ui.PickRequest]:
        return [request for request in self.client.asked if request.prompt_kind == "pick"]

    def rows(self, index: int) -> list[str]:
        return [choice.display for choice in self.picks()[index].choices()]

    def said(self) -> str:
        return "\n".join(message for message, _ in self.client.notifications)


@pytest.fixture
def screen(rig, monkeypatch) -> _Screen:
    git(rig.repository, "tag", "prod")
    monkeypatch.chdir(rig.repository)
    return _Screen(rig, monkeypatch)


@pytest.fixture
def untagged(rig, monkeypatch) -> _Screen:
    monkeypatch.chdir(rig.repository)
    return _Screen(rig, monkeypatch)


def test_nothing_changes_without_tags(untagged):
    screen = untagged
    assert screen.choose("beta").name == "beta"
    assert not screen.picks()[0].actions and screen.picks()[0].note is None
    screen.main.write_text("from clabe.workflow import Workflow\na = Workflow('alpha')\n")
    assert screen.choose().name == "alpha"


@pytest.mark.parametrize("why", ["name", "repository", "nobody", "subfolder"])
def test_nobody_is_asked_for_a_version(screen, why, monkeypatch):
    if why == "subfolder":
        (screen.rig.repository / "examples").mkdir()
        monkeypatch.chdir("examples")
    screen.client.interactive = why != "nobody"
    extra = {"name": {"name": "beta"}, "repository": {"repository_directory": screen.rig.repository}}.get(why, {})
    assert screen.choose("beta", **extra).name == "beta"
    assert not any(request.actions for request in screen.picks())


def test_the_version_is_above_even_a_single_experiment(screen):
    screen.main.write_text("from clabe.workflow import Workflow\na = Workflow('alpha')\n")
    chosen = screen.choose("alpha")
    assert isinstance(chosen, Workflow) and chosen.name == "alpha"
    (asked,) = screen.picks()
    label = screen.rig.store().info(screen.rig.store().head()).label
    assert asked.note == (f"Version {label}  prod", MessageLevel.INFO)
    assert [a.label for a in asked.actions] == ["Version", "Repair prod"]


def test_on_a_version_it_says_so(screen):
    screen.here = screen.rig.release("v1")
    assert screen.choose(V, BACK, "alpha").name == "alpha"
    asked = screen.picks()[0]
    assert asked.note == ("Version v1  not prod", MessageLevel.WARNING) and [a.key for a in asked.actions] == ["v"]
    assert screen.picks()[1].default == screen.here
    assert screen.choose(V, screen.rig.store().head()).commit == screen.rig.store().head()


def test_a_ready_version_is_chosen_from_the_list(screen):
    sha = screen.rig.release("v1")
    screen.rig.release("v22")
    screen.rig.prepare(sha)
    chosen = screen.choose(V, BACK, V, KeyboardInterrupt, V, sha)
    assert isinstance(chosen, SwitchTo) and chosen.commit == sha
    rows = screen.rows(1)
    assert rows[0].endswith("  prod") and rows[-1] == "Type a tag or commit..."
    assert sorted(" ".join(row.split()) for row in rows[1:-1]) == ["v1 ready", "v22 needs preparing"]


def test_a_new_one_is_prepared_with_its_steps_shown(screen):
    sha = screen.rig.release("other", **{"exit.txt": "0"})
    assert screen.choose(V, "", "", texts=["nope", "other"]).commit == sha
    assert "nope" in screen.said() and "Preparing other" in screen.said() and "Done: Prepare" in screen.said()
    assert screen.rig.store().info(sha).state is VersionState.READY


def test_a_broken_one_says_why_and_can_be_reset(screen):
    sha = screen.rig.release("v1", prepare__py="import os, sys\nsys.exit(not os.path.exists('../../../../fixed'))")
    fixed = Path(screen.rig.tmp / "fixed")
    assert screen.choose(V, sha, "back", BACK, "alpha").name == "alpha"
    broken = screen.picks()[2]
    assert "could not be prepared: prepare.py failed" in broken.note[0] and broken.note[1] is MessageLevel.ERROR
    fixed.touch()
    assert screen.choose(V, sha, "reset").commit == sha


def test_ctrl_c_while_preparing_goes_back_to_the_experiments(screen, monkeypatch):
    sha = screen.rig.release("v1")

    def prepare(self, commit, report, cancelled):
        import _thread

        report("Check out the code")
        _thread.interrupt_main()
        assert cancelled.wait(10)
        raise _picker.VersionCancelled("Cancelled.")

    monkeypatch.setattr(VersionStore, "prepare", prepare)
    assert screen.choose(V, sha, "beta").name == "beta"
    assert screen.said().endswith("Cancelled.")


def test_r_in_the_list_resets_once_confirmed(screen):
    sha = screen.rig.release("v1")
    screen.rig.prepare(sha)
    marker = screen.rig.store().path(sha) / "marker"
    marker.touch()
    reset = Action("r", "Reset or repair", sha)
    screen.choose(V, reset, BACK, "alpha", confirms=[False])
    assert marker.exists()
    screen.choose(V, reset, BACK, "alpha", confirms=[True])
    assert not marker.exists() and screen.rig.store().info(sha).state is VersionState.READY
    with screen.rig.store().using(sha):
        screen.choose(V, reset, BACK, "alpha", confirms=[True])
    assert "in use" in screen.said()


@pytest.mark.parametrize("where", ["screen", "list"])
def test_repairing_prod_goes_to_the_rig_s_page(screen, monkeypatch, where):
    opened = []
    daemon = types.SimpleNamespace(
        repositories=lambda: [RepositoryInfo(name="My rig", path=str(screen.rig.repository), exists=True)]
    )
    monkeypatch.setattr("clabe.daemon._local.reach", lambda start: daemon)
    monkeypatch.setattr("clabe._process.open_in_browser", opened.append)
    repair = (
        [Action("r", "Repair prod")]
        if where == "screen"
        else [V, Action("r", "Reset or repair", screen.rig.store().head())]
    )
    assert screen.choose(*repair, *([BACK] if where == "list" else []), "alpha", confirms=[False]).name == "alpha"
    assert opened == []
    with pytest.raises(SystemExit) as ended:
        screen.choose(*repair, confirms=[True])
    assert ended.value.code == 0 and opened[0].endswith("?repair=My%20rig")


def test_without_a_daemon_the_repair_is_a_command(screen, monkeypatch):
    monkeypatch.setattr("clabe.daemon._local.reach", lambda start: None)
    assert screen.choose(Action("r", "Repair prod"), "alpha").name == "alpha"
    shown = screen.client.asked[1]
    assert shown.prompt_kind == "acknowledge" and "clabe versions repair --repository" in shown.message
