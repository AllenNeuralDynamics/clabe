"""Where the daemon keeps its runs' files: out of the temporary folder (a cleanup there loses a going run), pruned."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from clabe.daemon import DaemonSettings, Host
from clabe.daemon._host import default_runs_directory


def test_the_runs_are_kept_next_to_the_daemon_s_log(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert default_runs_directory() == tmp_path / "clabe" / "runs"


def _record(folder: Path, stamp: str, pid: int) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    record = {"body": {"repository": "Demo"}, "pid": pid, "log": str(folder / f"{stamp}-Demo.log"),
              "announce": str(folder / f"{stamp}-Demo.json"), "token": "t",
              "started_at": "2026-12-01T10:00:00+00:00"}  # fmt: skip
    path = folder / f"{stamp}-Demo.run.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def test_files_of_old_runs_are_pruned_but_not_the_going_run_s(tmp_path):
    runs = tmp_path / "runs"
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        going = _record(runs, "20261101T100000Z", sleeper.pid)
        (runs / "20261101T100000Z-Demo.log").write_text("going", encoding="utf-8")
        old = runs / "20261001T100000Z-Demo.log"
        old.write_text("old", encoding="utf-8")
        recent = runs / "20261210T100000Z-Demo.log"
        recent.write_text("recent", encoding="utf-8")
        long_ago = time.time() - 40 * 86400
        for path in (going, runs / "20261101T100000Z-Demo.log", old):
            os.utime(path, (long_ago, long_ago))

        host = Host(DaemonSettings(repository_roots=[], runs_directory=runs))
        assert host.current() is not None and host.current().pid == sleeper.pid
        assert not old.exists() and recent.exists()
        assert going.exists() and (runs / "20261101T100000Z-Demo.log").exists()
    finally:
        sleeper.kill()
        sleeper.wait()


def test_a_run_an_older_daemon_kept_in_the_temporary_folder_is_found_again(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path / "temp"))
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        _record(tmp_path / "temp" / "clabe-daemon", "20261201T100000Z", sleeper.pid)
        host = Host(DaemonSettings(repository_roots=[]))
        assert host.current() is not None and host.current().pid == sleeper.pid
    finally:
        sleeper.kill()
        sleeper.wait()
