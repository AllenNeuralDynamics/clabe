"""Session archives on a rig: every run that ends is zipped for the hub, however it ended."""

import json
import subprocess
import sys
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

from clabe.daemon import DaemonSettings, Host, create_daemon_app
from clabe.daemon._host import AttachBody
from clabe.daemon._sessions import (
    ARCHIVE_FILE,
    archive_session,
    count_sessions,
    list_sessions,
    read_archive_info,
    trim,
)
from clabe.server import free_port


def _records(directory: Path, run_id: str = "abc123def456", outcome: dict | None = None) -> Path:
    """A run's record directory: its manifest, events, a session.json and an artifact."""
    directory.mkdir(parents=True, exist_ok=True)
    manifest = {"run_id": run_id, "started_at": "2026-12-01T10:00:00+00:00", "outcome": outcome}
    (directory / "run.json").write_text(json.dumps(manifest), encoding="utf-8")
    (directory / "events.jsonl").write_text('{"type": "run_started"}\n', encoding="utf-8")
    session = {"run_id": run_id, "experiment": "demo", "status": "completed", "hostname": "RIG-3",
               "clabe_version": "0", "subject": "mouse-7"}  # fmt: skip
    (directory / "session.json").write_text(json.dumps(session), encoding="utf-8")
    (directory / "artifacts" / "a" / "0").mkdir(parents=True)
    (directory / "artifacts" / "a" / "0" / "big.bin").write_bytes(b"x" * 1000)
    return directory


def _dead_pid() -> int:
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


def test_a_completed_run_is_archived_with_its_records_but_not_its_artifacts(tmp_path: Path):
    outcome = {"status": "completed", "reason": None, "exit_code": 0, "finished_at": "2026-12-01T11:00:00+00:00"}
    records = _records(tmp_path / "rec", outcome=outcome)
    info = archive_session(records, repository="Demo", experiment="demo", exit_code=0, directory=tmp_path / "out")
    assert info is not None and (info.run_id, info.status, info.exit_code) == ("abc123def456", "completed", 0)
    with zipfile.ZipFile(tmp_path / "out" / "abc123def456.zip") as archive:
        names = set(archive.namelist())
    assert {"run.json", "events.jsonl", "session.json", ARCHIVE_FILE, "rig.json"} <= names
    assert not any(n.startswith("artifacts") for n in names)
    assert read_archive_info(tmp_path / "out" / "abc123def456.zip").repository == "Demo"
    assert [a.run_id for a in list_sessions(tmp_path / "out")] == ["abc123def456"]


def test_a_run_without_an_outcome_was_stopped_or_crashed(tmp_path: Path):
    records = _records(tmp_path / "rec")
    stopped = archive_session(records, repository=None, experiment=None, exit_code=1, stopped=True,
                              directory=tmp_path / "out")  # fmt: skip
    assert stopped is not None and stopped.status == "stopped"
    crashed = archive_session(records, repository=None, experiment=None, exit_code=None, directory=tmp_path / "out")
    assert crashed is not None and crashed.status == "crashed"


def test_a_run_that_never_started_is_not_archived(tmp_path: Path):
    (tmp_path / "rec").mkdir()
    assert archive_session(tmp_path / "rec", repository=None, experiment=None, exit_code=1) is None


def test_the_oldest_archives_go_beyond_the_rigs_limit(tmp_path: Path):
    out = tmp_path / "out"
    for index in range(3):
        archive_session(_records(tmp_path / f"rec{index}", run_id=f"run{index}"), repository=None, experiment=None,
                        exit_code=0, directory=out, max_bytes=None)  # fmt: skip
    size = (out / "run0.zip").stat().st_size
    assert trim(size * 2 + size // 2, out) == 1
    assert count_sessions(out) == 2


def test_the_daemon_archives_an_ended_run_and_the_hub_collects_it(tmp_path: Path):
    settings = DaemonSettings(port=free_port("127.0.0.1", 18470), repository_roots=[], runs_directory=tmp_path / "runs",
                              sessions_directory=tmp_path / "sessions")  # fmt: skip
    host = Host(settings)
    records = _records(tmp_path / "rec", outcome={"status": "failed", "reason": "boom", "exit_code": -1,
                                                  "finished_at": "2026-12-01T11:00:00+00:00"})  # fmt: skip
    host.attach(AttachBody(port=1, pid=_dead_pid(), repository="Demo", record_dir=str(records)))
    assert host.archive_ended() == 1
    assert host.archive_ended() == 0  # once only

    client = TestClient(create_daemon_app(host, static_dir=None))
    assert client.get("/api/daemon/info").json()["sessions_waiting"] == 1
    listed = client.get("/api/daemon/sessions").json()
    assert [(s["run_id"], s["status"], s["origin"]) for s in listed] == [("abc123def456", "failed", "terminal")]
    assert client.get("/api/daemon/sessions/abc123def456").content[:2] == b"PK"
    assert client.get("/api/daemon/sessions/..%2Fx").status_code in (404, 422)
    assert client.delete("/api/daemon/sessions/abc123def456").status_code == 204
    assert client.delete("/api/daemon/sessions/abc123def456").status_code == 404


def test_a_restarted_daemon_archives_the_runs_that_ended_meanwhile(tmp_path: Path):
    runs = tmp_path / "runs"
    runs.mkdir()
    records = _records(tmp_path / "rec")
    announce = runs / "20261201T100000Z-Demo.json"
    announce.write_text(json.dumps({"port": 1, "pid": 1, "record_dir": str(records)}), encoding="utf-8")
    record = {"body": {"repository": "Demo"}, "pid": _dead_pid(), "log": str(runs / "x.log"),
              "announce": str(announce), "token": "t", "started_at": "2026-12-01T10:00:00+00:00"}  # fmt: skip
    (runs / "20261201T100000Z-Demo.run.json").write_text(json.dumps(record), encoding="utf-8")
    settings = DaemonSettings(repository_roots=[], runs_directory=runs, sessions_directory=tmp_path / "sessions")
    assert Host(settings).archive_ended() == 1
    assert announce.with_suffix(".archived").exists()
    assert Host(settings).archive_ended() == 0  # not twice
