"""Session history in the hub: a timeline from its polls, the archives rigs send, retention, reindexing, the API."""

import asyncio
import datetime
import json
import shutil
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from clabe.daemon._sessions import archive_session
from clabe.hub import EnrollBody, Fleet, HubSettings, ReportStore, SessionStore, create_hub_app
from clabe.hub._sessions import Snapshot
from clabe.reports import save_report
from clabe.server._models import SessionInfo


def _archive(
    tmp_path: Path, run_id: str, status: str = "completed", subject: str = "mouse-7", events: str = ""
) -> bytes:
    """A session archive, as a rig makes it."""
    records = tmp_path / f"rec-{run_id}"
    records.mkdir(parents=True)
    outcome = {"status": status, "reason": None if status == "completed" else "boom", "exit_code": 0,
               "finished_at": "2026-12-01T11:00:00+00:00"}  # fmt: skip
    manifest = {"run_id": run_id, "started_at": "2026-12-01T10:00:00+00:00", "outcome": outcome}
    (records / "run.json").write_text(json.dumps(manifest), encoding="utf-8")
    (records / "events.jsonl").write_text('{"type": "run_started"}\n' + events, encoding="utf-8")
    session = {"run_id": run_id, "experiment": "vr-foraging", "status": status, "hostname": "RIG-3",
               "clabe_version": "0", "subject": subject, "experimenter": ["ana"]}  # fmt: skip
    (records / "session.json").write_text(json.dumps(session), encoding="utf-8")
    out = tmp_path / "out"
    archive_session(records, repository="Demo", experiment="vr-foraging", exit_code=0, directory=out, max_bytes=None)
    return (out / f"{run_id}.zip").read_bytes()


def _snapshot(run_id: str, state: str = "running", step: str | None = "a", detail: str | None = None) -> Snapshot:
    info = SessionInfo(run_id=run_id, experiment="vr-foraging", status="running", hostname="RIG-3",
                       clabe_version="0", subject="mouse-7")  # fmt: skip
    return Snapshot(run_id=run_id, state=state, step=step, detail=detail, session=info)


@pytest.fixture
def store(tmp_path: Path):
    store = SessionStore(tmp_path / "hub-data")
    yield store
    store.close()


def test_polls_make_a_timeline_of_changes_only(store: SessionStore):
    store.observe("rig-3", _snapshot("r1"))
    store.observe("rig-3", _snapshot("r1"))  # nothing changed
    store.observe("rig-3", _snapshot("r1", "waiting", "a", "Subject?"))
    store.observe("rig-3", _snapshot("r1", "closing", "b", "completed; waits to be closed"))
    store.mark("r1", "ended", "its process is gone")
    states = [e.state for e in store.timeline("r1")]
    assert states == ["running", "waiting", "closing", "ended"]
    found = store.get("r1")
    assert found is not None and (found.rig_id, found.subject, found.status) == ("rig-3", "mouse-7", "ended")
    assert not found.archived


def test_the_archive_says_how_it_ended(store: SessionStore, tmp_path: Path):
    store.observe("rig-3", _snapshot("r1"))
    added = store.add_archive("rig-3", _archive(tmp_path, "r1", "failed"))
    assert added is not None and added.archived and added.status == "failed" and added.experimenter == ["ana"]
    assert store.add_archive("rig-3", _archive(tmp_path / "again", "r1")) is None  # stored already
    assert [e.state for e in store.timeline("r1")][-1] == "archived"
    store.observe("rig-3", _snapshot("r1"))  # a late poll does not undo how it ended
    assert store.get("r1").status == "failed"
    assert (store.files / "r1.zip").is_file() and (store.files / "r1.json").is_file()


def test_the_archive_says_who_closed_the_session(store: SessionStore, tmp_path: Path):
    store.observe("rig-3", _snapshot("r1", "closing", "b", "completed; waits to be closed"))  # closed between polls
    closed = '{"type": "run_closing"}\n{"type": "run_closed", "closed_by": "web-pc-2"}\n'
    added = store.add_archive("rig-3", _archive(tmp_path, "r1", events=closed))
    assert added is not None and added.closed_by == "web-pc-2"
    assert store.add_archive("rig-3", _archive(tmp_path / "open", "r2")).closed_by is None


def test_an_archive_without_polls_is_a_session_too(store: SessionStore, tmp_path: Path):
    added = store.add_archive("rig-3", _archive(tmp_path, "r2"))
    assert added is not None and added.first_seen_at is not None and added.last_seen_at is not None


def test_sessions_are_ingested_again_from_their_files(tmp_path: Path):
    data = tmp_path / "hub-data"
    store = SessionStore(data)
    store.observe("rig-3", _snapshot("r1"))
    store.mark("r1", "ended")
    store.add_archive("rig-3", _archive(tmp_path, "r1"))
    store.observe("rig-4", _snapshot("r2"))  # never archived: its sidecar alone
    store.close()
    zip_only = _archive(tmp_path, "r3")
    (data / "hub.db").unlink()  # e.g. a database lost, or files copied from another hub
    (data / "sessions" / "r3.zip").write_bytes(zip_only)

    again = SessionStore(data)
    try:
        assert again.reindex() == 3
        assert again.reindex() == 0
        assert [e.state for e in again.timeline("r1")] == ["running", "ended", "archived"]
        assert again.get("r1").archived and again.get("r1").rig_id == "rig-3"
        assert again.get("r2").rig_id == "rig-4" and not again.get("r2").archived
        assert again.get("r3").archived and again.get("r3").subject == "mouse-7"
    finally:
        again.close()


def test_retention_by_age_and_size_spares_reported_and_running_sessions(store: SessionStore, tmp_path: Path):
    for run_id in ("old", "reported", "big1", "big2"):
        store.add_archive("rig-3", _archive(tmp_path / run_id, run_id))
    store.observe("rig-3", _snapshot("live"))
    long_ago = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=40)).isoformat()
    with store._db:
        store._db.execute("UPDATE sessions SET last_seen_at = ? WHERE run_id IN ('old', 'reported')", (long_ago,))
    assert store.purge(30, None, keep={"reported"}) == 1
    assert store.get("old") is None and not (store.files / "old.zip").exists()
    size = store.get("big1").size
    assert store.purge(None, size * 2 + 500, keep={"reported"}) == 1  # the oldest unreported one goes
    assert {s.run_id for s in store.query().items} == {"reported", "big2", "live"}


def test_the_fleet_records_a_run_and_collects_its_archive(tmp_path: Path):
    archive = _archive(tmp_path, "r1")
    rig = {"busy": True, "waiting": 0, "closing": None}
    deleted: list[str] = []

    def daemon(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/daemon/info":
            body = {"hostname": "RIG-3", "clabe_version": "0", "status": "busy" if rig["busy"] else "idle",
                    "run": {"status": "running", "experiment": "vr-foraging"} if rig["busy"] else None,
                    "sessions_waiting": rig["waiting"]}  # fmt: skip
            return httpx.Response(200, json=body)
        if path == "/run/api/state":
            state = {"run_id": "r1", "status": "running", "workflow": "vr-foraging", "current_step": "a",
                     "steps": [{"name": "a", "title": "A"}], "prompt": None, "closing": rig["closing"]}  # fmt: skip
            return httpx.Response(200, json=state)
        if path == "/run/api/session":
            return httpx.Response(200, json=_snapshot("r1").session.model_dump(mode="json"))
        if path == "/api/daemon/sessions":
            return httpx.Response(200, json=[{"run_id": "r1"}] if rig["waiting"] else [])
        if path == "/api/daemon/sessions/r1" and request.method == "GET":
            return httpx.Response(200, content=archive)
        if path == "/api/daemon/sessions/r1" and request.method == "DELETE":
            deleted.append("r1")
            rig["waiting"] = 0
            return httpx.Response(204)
        return httpx.Response(404)

    store = SessionStore(tmp_path / "hub-data")
    fleet = Fleet(HubSettings(data_dir=tmp_path), client=httpx.AsyncClient(transport=httpx.MockTransport(daemon)),
                  sessions=store)  # fmt: skip
    fleet.enroll(EnrollBody(id="rig-3", host="rig-3", port=24070))
    asyncio.run(fleet.poll_once())
    rig["closing"] = {"since": "2026-12-01T11:00:00+00:00", "deadline": None}
    asyncio.run(fleet.poll_once())
    rig["busy"], rig["waiting"] = False, 1
    asyncio.run(fleet.poll_once(collect=True))
    assert deleted == ["r1"]
    assert [e.state for e in store.timeline("r1")] == ["running", "closing", "ended", "archived"]
    found = store.get("r1")
    assert found.archived and found.status == "completed" and found.rig_id == "rig-3"
    store.close()


@pytest.mark.parametrize(("code", "status"), [(0, "completed"), (-1, "ended"), (None, "ended")])
def test_a_run_gone_before_its_outcome_was_seen_takes_its_exit_code(tmp_path: Path, code, status):
    rig = {"busy": True}

    def daemon(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/daemon/info":
            run = {"status": "running"} if rig["busy"] else {"status": "exited", "exit_code": code}
            body = {"hostname": "RIG-3", "clabe_version": "0", "status": "busy" if rig["busy"] else "idle", "run": run}
            return httpx.Response(200, json=body)
        if path == "/run/api/state":
            state = {"run_id": "r1", "status": "running", "current_step": "a", "steps": [], "prompt": None}
            return httpx.Response(200, json=state)
        if path == "/run/api/session":
            return httpx.Response(200, json=_snapshot("r1").session.model_dump(mode="json"))
        return httpx.Response(404)

    store = SessionStore(tmp_path / "hub-data")
    fleet = Fleet(HubSettings(data_dir=tmp_path), client=httpx.AsyncClient(transport=httpx.MockTransport(daemon)),
                  sessions=store)  # fmt: skip
    fleet.enroll(EnrollBody(id="rig-3", host="rig-3", port=24070))
    asyncio.run(fleet.poll_once())
    rig["busy"] = False  # it completed and exited between two polls
    asyncio.run(fleet.poll_once())
    found = store.get("r1")
    assert (found.status, found.exit_code, found.archived) == (status, code, False)
    assert store.timeline("r1")[-1].state == "ended"
    store.close()


def test_the_hub_api_lists_sessions_with_their_timeline_files_and_reports(tmp_path: Path):
    store = SessionStore(tmp_path / "hub-data")
    reports = ReportStore(tmp_path / "hub-data")
    store.observe("rig-3", _snapshot("r1"))
    store.add_archive("rig-3", _archive(tmp_path, "r1", "failed"))
    store.add_archive("rig-4", _archive(tmp_path, "r2", subject="mouse-9"))
    report = save_report(None, {"run_id": "r1", "comment": "stuck"}, directory=tmp_path / "rep")
    reports.add("rig-3", (tmp_path / "rep" / f"{report.report_id}.zip").read_bytes())
    fleet = Fleet(HubSettings(data_dir=tmp_path), sessions=store, reports=reports)
    hub = TestClient(create_hub_app(fleet, static_dir=None, poll=False))

    page = hub.get("/api/hub/sessions", params={"status": "failed"}).json()
    assert page["total"] == 1 and page["items"][0]["run_id"] == "r1" and page["items"][0]["reports"] == 1
    assert hub.get("/api/hub/sessions", params={"q": "mouse-9"}).json()["items"][0]["run_id"] == "r2"
    detail = hub.get("/api/hub/sessions/r1").json()
    assert [e["state"] for e in detail["timeline"]] == ["running", "archived"]
    files = {f["path"] for f in hub.get("/api/hub/sessions/r1/files").json()}
    assert {"run.json", "events.jsonl", "archive.json"} <= files
    assert "run_started" in hub.get("/api/hub/sessions/r1/files/events.jsonl").text
    assert hub.get("/api/hub/sessions/r1/zip").content[:2] == b"PK"
    assert hub.get("/api/hub/reports", params={"run_id": "r1"}).json()["total"] == 1
    usage = hub.get("/api/hub/sessions/usage").json()
    assert usage["sessions"] == 2 and usage["retention_days"] == 30 and usage["max_bytes"] == 20 * 1024**3
    assert hub.delete("/api/hub/sessions/r2").status_code == 204
    assert hub.get("/api/hub/sessions/r2").status_code == 404
    store.close()
    reports.close()


def test_a_session_kept_by_a_report_survives_its_retention(tmp_path: Path):
    store = SessionStore(tmp_path / "hub-data")
    reports = ReportStore(tmp_path / "hub-data")
    store.add_archive("rig-3", _archive(tmp_path, "r1"))
    report = save_report(None, {"run_id": "r1"}, directory=tmp_path / "rep")
    reports.add("rig-3", (tmp_path / "rep" / f"{report.report_id}.zip").read_bytes())
    fleet = Fleet(HubSettings(data_dir=tmp_path, session_max_gb=0), sessions=store, reports=reports)
    asyncio.run(fleet.poll_once())
    assert store.get("r1") is not None
    shutil.rmtree(tmp_path / "rep")
    store.close()
    reports.close()
