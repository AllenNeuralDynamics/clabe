"""The daemon's versions, over HTTP: listed, prepared, reset, repaired and launched."""

import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

from clabe.daemon import DaemonSettings, Host, RepositoryConfig, _app, _install, create_daemon
from clabe.launcher._session_lock import single_session_lock
from clabe.versions import VersionError

from .conftest import commit, git

REPO = "/api/daemon/repositories/Exp"
TASK = "/api/daemon/versions/task"


class _Daemon:
    """The daemon of the rig, and what the tests ask of it."""

    def __init__(self, rig) -> None:
        self.rig = rig
        self.settings = DaemonSettings(
            repository_roots=[],
            repositories=[RepositoryConfig(path=rig.repository)],
            command=list(rig.command),
            runs_directory=rig.tmp / "runs",
            sessions_directory=rig.tmp / "sessions",
            reports_directory=rig.tmp / "reports",
            file_transfer_dir=rig.tmp / "files",
        )
        self.hosts: list[Host] = []
        self.restart()

    def restart(self) -> None:
        """Another daemon of the same machine."""
        original = _app.Host

        def host(*args, **kwargs):
            self.hosts.append(original(*args, **kwargs))
            return self.hosts[-1]

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(_app, "Host", host)
            self.http = TestClient(create_daemon(self.settings))

    @property
    def host(self) -> Host:
        return self.hosts[-1]

    def versions(self, **params) -> dict[str, str]:
        listing = self.http.get(f"{REPO}/versions", params=params).json()
        assert listing["enabled"]
        return {version["label"]: version["state"] for version in listing["versions"]}

    def start(self, ref=None, action="prepare"):
        return self.http.post(f"{REPO}/versions", json={"ref": ref, "action": action})

    def launch(self, **body):
        return self.http.post("/api/daemon/runs", json={"repository": "Exp"} | body)

    def ended(self) -> dict:
        """The task, once it has ended."""
        return _until(lambda: (task := self.http.get(TASK).json()) and task["status"] != "running" and task)

    def prepared(self, ref: str) -> None:
        assert self.start(ref).status_code == 202
        assert self.ended()["status"] == "done", self.ended()


def _until(what, timeout: float = 60.0):
    deadline = time.monotonic() + timeout
    while not (value := what()):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    return value


@pytest.fixture
def daemon(rig, monkeypatch):
    monkeypatch.setenv("RAN", str(rig.tmp / "ran.json"))
    made = _Daemon(rig)
    yield made
    for host in made.hosts:
        if host.busy():
            host.current().kill()
        if host.versions.running():
            host.versions.cancel(wait=20)


@pytest.fixture
def slow(rig):
    """The tag of a version whose ``prepare`` waits until the file it gives exists."""
    go = rig.tmp / "go"
    script = f"import pathlib, time\nprint('waiting')\nwhile not pathlib.Path({str(go)!r}).exists(): time.sleep(0.05)"
    rig.release("slow", prepare__py=script)
    yield go
    go.touch()


def test_a_folder_that_is_not_a_git_repository_has_none(daemon):
    (daemon.rig.repository / ".git").rename(daemon.rig.tmp / "git")
    assert daemon.http.get(f"{REPO}/versions").json() == {"enabled": False, "versions": []}


def test_listed_with_their_states(daemon):
    daemon.rig.release("v1")
    states = daemon.versions(refresh=True)
    assert list(states.values()) == ["prod", "new"] and states["v1"] == "new"
    assert daemon.http.get("/api/daemon/repositories/nope/versions").status_code == 404


def test_prepared_then_listed_and_launched_in_its_folder(daemon):
    sha = daemon.rig.release("v1", main__py="old", **{"exit.txt": "3"})
    task = daemon.start("v1").json()
    assert (task["repository"], task["ref"], task["label"], task["action"]) == ("Exp", sha, "v1", "prepare")
    assert task["steps"][0].startswith("Check out") and len(task["steps"]) == 3
    task = daemon.ended()
    assert task["status"] == "done" and task["step"] == task["steps"][-1] and "preparing" in task["log_tail"]
    assert daemon.versions()["v1"] == "ready"

    names = [e["name"] for e in daemon.http.get(f"{REPO}/experiments", params={"ref": "v1"}).json()["experiments"]]
    assert names == ["old"]
    launched = daemon.launch(ref=sha, experiment="old")
    assert launched.status_code == 200 and launched.json()["version"] == "v1"
    run = _until(lambda: (r := daemon.http.get("/api/daemon/runs/current").json())["status"] == "exited" and r)
    assert run["exit_code"] == 3 and run["version"] == "v1"
    ran = json.loads((daemon.rig.tmp / "ran.json").read_text())
    assert ran["cwd"] == str(daemon.rig.store().path(sha)) and "--ref" not in ran["args"]
    assert daemon.launch(ref=daemon.rig.store().head()).json()["version"] is None


def test_a_broken_prod_does_not_stop_a_version(daemon):
    sha = daemon.rig.release("v1")
    daemon.prepared("v1")
    (daemon.rig.repository / "main.py").unlink()
    assert daemon.http.get(f"{REPO}/experiments").status_code == 502
    assert daemon.http.get(f"{REPO}/experiments", params={"ref": sha}).json()["experiments"]
    assert daemon.launch(ref=sha).status_code == 200


def test_what_is_refused(daemon):
    daemon.rig.release("v1")
    assert daemon.start("nope").status_code == 404 and daemon.start().status_code == 404
    assert daemon.launch(ref="nope").status_code == 404
    not_ready = daemon.launch(ref="v1")
    assert not_ready.status_code == 409 and "not ready" in not_ready.json()["detail"]
    assert daemon.http.get(f"{REPO}/experiments", params={"ref": "v1"}).status_code == 409
    assert daemon.start(daemon.rig.store().head(), "reset").status_code == 409
    assert daemon.http.delete(TASK).status_code == 409
    assert daemon.http.get(TASK).json() is None


def test_nothing_starts_while_a_version_is_prepared(daemon, slow, monkeypatch):
    assert daemon.start("slow").status_code == 202
    assert daemon.http.get("/api/daemon/info").json()["preparing"] == "slow"
    for refused in (
        daemon.start("slow"),
        daemon.launch(),
        daemon.http.post("/api/daemon/restart"),
        daemon.http.post("/api/worker/lease", json={"owner": "rig-2", "ttl": 60}),
        daemon.http.post("/api/daemon/runs/attached", json={"port": 1, "pid": 1, "repository": "Exp"}),
    ):
        assert refused.status_code == 409, refused.text
    monkeypatch.setattr(_install, "probe", lambda *_: daemon.http.get("/api/daemon/info").json())
    with pytest.raises(OSError, match="prepares slow"):
        _install._refuse_if_busy(1, None, "stopping it")
    _until(lambda: "waiting" in daemon.http.get(TASK).json()["log_tail"])
    assert daemon.http.delete(TASK).status_code == 200
    assert daemon.ended()["status"] == "cancelled" and daemon.rig.store().find("slow").state == "new"
    assert daemon.launch().status_code == 200


def test_a_forced_restart_cancels_it_first(daemon, slow, monkeypatch):
    order = []
    monkeypatch.setattr(_install, "restart_later", lambda pid: order.append(daemon.host.versions.running()))
    monkeypatch.setattr(_app._watchdog, "end_process", order.append)
    daemon.start("slow")
    assert daemon.http.post("/api/daemon/restart", params={"force": True}).status_code == 202
    assert order == [None, 0]


def test_no_version_is_prepared_during_a_run_or_a_lease(daemon):
    sha = daemon.rig.release("v1", **{"hold.txt": "x"})
    daemon.prepared("v1")
    lease = daemon.http.post("/api/worker/lease", json={"owner": "rig-2", "ttl": 60}).json()
    assert daemon.start("v1", "reset").status_code == 423
    daemon.http.delete(f"/api/worker/lease/{lease['lease_id']}")
    assert daemon.http.get(TASK).json()["action"] == "prepare"  # the last one is still told
    assert daemon.launch(ref="v1").status_code == 200
    assert daemon.start("v1", "reset").status_code == 409

    # another daemon finds the run in its version again, which nobody can delete
    launched = daemon.host.current()
    launched.checked_out.release()
    daemon.restart()
    assert daemon.host.busy() and daemon.http.get("/api/daemon/runs/current").json()["version"] == "v1"
    with pytest.raises(VersionError, match="in use"):
        daemon.rig.store().reset(sha, print, threading.Event())
    (daemon.rig.store().path(sha) / "hold.txt").unlink()
    _until(lambda: launched.process.poll() is not None)  # its parent is still this process, which has to reap it
    _until(lambda: not daemon.host.busy())
    assert daemon.start("v1", "reset").status_code == 202
    assert daemon.ended()["status"] == "done"


def test_a_failure_is_told_and_can_be_reset(daemon):
    sha = daemon.rig.release("v1", prepare__py="raise SystemExit('no packages')")
    daemon.start("v1")
    task = daemon.ended()
    assert task["status"] == "failed" and "no packages" in task["error"]
    assert daemon.versions()["v1"] == "broken"
    assert daemon.start(sha, "reset").status_code == 202
    assert daemon.ended()["status"] == "failed"


def test_prod_is_repaired_in_place(daemon):
    go = daemon.rig.tmp / "go"
    commit(
        daemon.rig.repository,
        {"prepare.py": f"import pathlib, time\nwhile not pathlib.Path({str(go)!r}).exists(): time.sleep(0.05)"},
    )
    head = git(daemon.rig.repository, "rev-parse", "HEAD")
    task = daemon.start(action="repair").json()
    assert task["action"] == "repair" and task["ref"] == head
    assert daemon.http.get(f"{REPO}/experiments").status_code == 409
    go.touch()
    assert daemon.ended()["status"] == "done"
    assert git(daemon.rig.repository, "rev-parse", "HEAD") == head
    with single_session_lock():
        daemon.start(action="repair")
        assert "session is running" in daemon.ended()["error"]
