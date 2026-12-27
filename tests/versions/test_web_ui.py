"""The rig's page: another version is picked, prepared, started, reset, and prod is repaired, in a real browser.

Skipped unless the UI is built and Playwright has a browser (see ``tests/server/test_web_ui.py``).
"""

import json
import re
import threading
import time

import pytest
import uvicorn

from clabe.daemon import DaemonSettings, RepositoryConfig, create_daemon
from clabe.server import free_port
from clabe.server._app import STATIC_DIR

from ..server.test_web_ui import page  # noqa: F401 -- a fixture
from .conftest import commit

#: The button that opens the list of versions.
VERSION = re.compile("^Version ")
pytestmark = pytest.mark.skipif(not (STATIC_DIR / "index.html").is_file(), reason="the web UI is not built")


@pytest.fixture
def url(rig, monkeypatch):
    """The page of the rig's daemon; its versions wait in ``prepare`` until ``go`` exists."""
    monkeypatch.setenv("RAN", str(rig.tmp / "ran.json"))
    settings = DaemonSettings(
        port=free_port("127.0.0.1", 18670),
        repository_roots=[],
        repositories=[RepositoryConfig(path=rig.repository)],
        command=list(rig.command),
        runs_directory=rig.tmp / "runs",
        sessions_directory=rig.tmp / "sessions",
        reports_directory=rig.tmp / "reports",
        file_transfer_dir=rig.tmp / "files",
    )
    server = uvicorn.Server(
        uvicorn.Config(create_daemon(settings), host="127.0.0.1", port=settings.port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    yield f"http://127.0.0.1:{settings.port}/"
    (rig.tmp / "go").touch()
    server.should_exit = True
    thread.join(10)


def _waiting(rig, fails: bool = False) -> str:
    """A ``prepare`` that waits for the test, then works, or fails while ``bad`` exists."""
    go, bad = str(rig.tmp / "go"), str(rig.tmp / "bad")
    return (
        "import pathlib, sys, time\n"
        "print('Installing the Bonsai packages')\n"
        f"while not pathlib.Path({go!r}).exists(): time.sleep(0.05)\n"
        + (f"sys.exit('Bonsai packages failed' if pathlib.Path({bad!r}).exists() else 0)\n" if fails else "")
    )


def _pick(page, name: str) -> None:  # noqa: F811
    page.get_by_role("button", name=VERSION).click()
    page.get_by_role("group", name="Versions").get_by_role("button", name=name).click()


def test_nothing_is_shown_without_versions(page, rig, url):  # noqa: F811
    commit(rig.repository, {"pyproject.toml": "[tool.clabe]\n"})
    page.goto(url)
    page.get_by_role("button", name="Start alpha").wait_for()
    assert not page.get_by_role("button", name=VERSION).count()


def test_a_version_is_prepared_and_started(page, rig, url):  # noqa: F811
    go = rig.tmp / "go"
    sha = rig.release("v1", main__py="old", prepare__py=_waiting(rig))
    other = rig.release("w2", main__py="odd")
    page.goto(url)
    page.get_by_role("button", name="Start alpha").wait_for()

    _pick(page, "v1")
    page.get_by_text("Not prod. The next visit starts on prod again.").wait_for()
    page.get_by_text("Now: Prepare (prepare.py)").wait_for()
    assert page.get_by_role("button", name="Version v1").is_disabled()
    page.get_by_role("button", name="Cancel").click()
    page.get_by_role("button", name="Start alpha").wait_for()  # back on prod
    assert not page.get_by_text("Not prod").count()

    go.touch()
    _pick(page, "v1")
    page.get_by_role("button", name="Start old").click()
    ran = rig.tmp / "ran.json"
    deadline = time.monotonic() + 20
    while not (ran.is_file() and ran.read_text()):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    assert json.loads(ran.read_text())["cwd"] == str(rig.store().path(sha))
    page.get_by_text("version v1", exact=True).wait_for()

    page.reload()
    page.get_by_role("button", name="Start alpha").wait_for()
    page.get_by_role("button", name=VERSION).click()
    page.get_by_label("Tag or commit").fill(other[:8])
    page.keyboard.press("Enter")
    page.get_by_role("button", name="Start odd").wait_for()
    page.get_by_role("button", name="Version w2").click()
    page.get_by_label("Tag or commit").fill("nope")
    page.get_by_role("button", name="Use").click()
    page.get_by_role("alert").get_by_text("nope").wait_for()
    page.get_by_role("button", name="Back to prod").click()
    page.get_by_role("button", name="Start alpha").wait_for()


def test_a_broken_version_is_reset(page, rig, url):  # noqa: F811
    rig.release("v1", main__py="old", prepare__py=_waiting(rig, fails=True))
    (rig.tmp / "go").touch()
    (rig.tmp / "bad").touch()
    page.goto(url)
    _pick(page, "v1")
    page.get_by_text("This version could not be prepared: ").wait_for()
    page.get_by_role("button", name="Back to prod").click()
    page.get_by_role("button", name="Start alpha").wait_for()

    (rig.tmp / "bad").unlink()
    _pick(page, "v1")
    page.get_by_role("button", name="Reset this version").first.click()
    dialog = page.get_by_role("alertdialog", name="Reset v1?")
    dialog.get_by_role("button", name="Cancel").click()
    page.get_by_role("button", name="Reset this version").last.click()
    dialog.get_by_role("button", name="Reset").click()
    page.get_by_role("button", name="Start old").wait_for()


def test_prod_is_repaired(page, rig, url):  # noqa: F811
    commit(rig.repository, {"prepare.py": _waiting(rig)})
    page.goto(f"{url}?repair=Exp")
    dialog = page.get_by_role("alertdialog", name="Repair prod?")
    dialog.get_by_role("button", name="Repair prod").click()
    page.get_by_text("Repairing prod,").wait_for()
    (rig.tmp / "go").touch()
    page.get_by_role("button", name="Start alpha").wait_for()
    page.get_by_role("button", name="Repair prod").click()
    dialog.wait_for()
    page.keyboard.press("Escape")
    dialog.wait_for(state="detached")
