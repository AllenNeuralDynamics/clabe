"""A run takes the processes it started with it; the few started to outlive it stay (Windows job objects)."""

import asyncio
import json
import subprocess
import sys
import textwrap
import time

import pytest

from clabe import _process
from clabe.daemon._host import pid_alive

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="job objects are Windows'")

_SLEEP = [sys.executable, "-c", "import time; time.sleep(60)"]


def _wait_dead(pid: int, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while pid_alive(pid):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.1)
    return True


def _written(path, timeout: float = 20.0) -> str:
    """What a script wrote to ``path``, once it is there (scripts write a temporary file, then rename it). A file
    just renamed can be locked for a moment on Windows (antivirus, indexing): reading is retried."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            if text := path.read_text():
                return text
        except OSError:  # not there yet, or locked
            pass
        if time.monotonic() > deadline:
            raise TimeoutError(f"Nothing written to {path}")
        time.sleep(0.1)


def _write(path) -> str:
    """Code for a script: ``write(text)`` puts ``text`` in ``path`` whole (a reader never sees it half written)."""
    return f"""
import os
def write(text):
    with open({str(path) + ".tmp"!r}, "w") as f:
        f.write(text)
    os.replace({str(path) + ".tmp"!r}, {str(path)!r})
"""


def _kill(*pids: int) -> None:
    for pid in pids:
        subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, check=False)


def test_what_a_run_starts_ends_with_it_but_what_it_detaches(tmp_path):
    """The run (here a script calling `contain_children`) is killed: its child goes, its detached child stays."""
    out = tmp_path / "pids.json"
    script = _write(out) + textwrap.dedent(
        f"""
        import json, subprocess, sys, time
        from clabe._process import contain_children, start_detached
        assert contain_children() is not None
        child = subprocess.Popen({_SLEEP!r})
        detached = start_detached({_SLEEP!r})
        write(json.dumps([child.pid, detached.pid]))
        time.sleep(60)
        """
    )
    run = subprocess.Popen([sys.executable, "-c", script])
    pids: list[int] = []
    try:
        pids = json.loads(_written(out))
        child, detached = pids
        run.kill()  # as the Task Manager or a crash would
        assert _wait_dead(child), "the run's child outlived it"
        assert pid_alive(detached), "the detached process ended with the run"
    finally:
        run.kill()
        _kill(*pids)


def test_a_detached_process_is_outside_every_job_and_has_no_secrets(tmp_path, monkeypatch):
    """Started from a run in a job (as under the daemon), the detached process leaves the run's job and the daemon's,
    without the tokens. (It may stay in a job above both, such as the CI runner's.)"""
    out = tmp_path / "result.json"
    script = _write(out) + textwrap.dedent(
        f"""
        import json, sys
        from clabe._process import contain_children, start_detached
        own = contain_children()
        assert own is not None
        child = [sys.executable, "-c", "import json, os; print(json.dumps(sorted(os.environ)))"]
        detached = start_detached({_SLEEP!r})
        env_out = {str(tmp_path / "env.json")!r}
        with open(env_out, "w") as f:
            start_detached(child, stdout=f).wait()
        write(json.dumps([detached.pid, own.contains(detached.pid)]))
        """
    )
    monkeypatch.setenv("CLABE_TOKEN", "secret")
    monkeypatch.setenv("DAEMON_CLABE_TOKEN", "secret")
    job = _process.Job(kill_on_close=False)
    run = _process.popen_in_job(job, [sys.executable, "-c", script])
    pid = None
    try:
        pid, in_run_job = json.loads(_written(out))
        assert in_run_job is False
        assert not job.contains(pid)
        names = json.loads((tmp_path / "env.json").read_text())
        assert "CLABE_TOKEN" not in names and "DAEMON_CLABE_TOKEN" not in names
        assert "PATH" in {n.upper() for n in names}
    finally:
        run.kill()
        if pid:
            _kill(pid)
        job.close()


def test_start_detached_warns_when_it_cannot_leave_the_job(monkeypatch, caplog):
    started: list[int] = []

    class _Popen:
        _handle = 0
        pid = 1

        def __init__(self, args, *, creationflags, **kwargs):
            if creationflags & _process._CREATE_BREAKAWAY_FROM_JOB:
                raise PermissionError("access denied")
            started.append(creationflags)

    monkeypatch.setattr(_process.subprocess, "Popen", _Popen)
    monkeypatch.setattr(_process, "_own_job", type("_Job", (), {"contains": lambda self, pid: True})())
    with caplog.at_level("WARNING", logger=_process.__name__):
        _process.start_detached(["waterlog.exe"])
    assert started and not started[0] & _process._CREATE_BREAKAWAY_FROM_JOB
    assert "could not leave this run's job" in caplog.text
    assert "is still in this run's job" in caplog.text


def test_a_process_started_in_a_job_cannot_start_children_outside_it(tmp_path):
    """`popen_in_job` starts it suspended, in the job, before it runs: ending the job ends its children too."""
    out = tmp_path / "child.txt"
    script = (
        _write(out) + f"import subprocess, time; p = subprocess.Popen({_SLEEP!r}); write(str(p.pid)); time.sleep(60)"
    )
    job = _process.Job(kill_on_close=False)
    parent = _process.popen_in_job(job, [sys.executable, "-c", script])
    try:
        child = int(_written(out))
        assert job.contains(parent.pid) and job.contains(child)
        job.terminate()
        assert parent.wait(10) is not None and _wait_dead(child)
    finally:
        parent.kill()
        job.close()


@pytest.mark.parametrize("ended_by", ["cancel", "timeout"])
def test_a_stopped_command_takes_the_processes_it_started_with_it(tmp_path, ended_by):
    """As Bonsai.exe, which runs the workflow in a second process."""
    from clabe.apps import AsyncLocalExecutor
    from clabe.apps._base import Command, identity_parser

    out = tmp_path / "child.txt"
    script = (
        _write(out) + f"import subprocess, time; p = subprocess.Popen({_SLEEP!r}); write(str(p.pid)); time.sleep(60)"
    )
    executor = AsyncLocalExecutor(timeout=5 if ended_by == "timeout" else None)

    async def run() -> int:
        command = Command(cmd=[sys.executable, "-c", script], output_parser=identity_parser)
        task = asyncio.ensure_future(executor.run_async(command))
        child = int(await asyncio.to_thread(_written, out))
        assert pid_alive(child)
        started = time.monotonic()
        if ended_by == "cancel":
            task.cancel()
        with pytest.raises(asyncio.CancelledError if ended_by == "cancel" else subprocess.TimeoutExpired):
            await task
        assert time.monotonic() - started < 30, "it waited for the child, which holds its output, to end by itself"
        return child

    child = asyncio.run(run())
    try:
        assert _wait_dead(child), "the command's child outlived it"
    finally:
        _kill(child)


def test_a_job_that_does_not_end_with_its_owner_leaves_its_processes_when_let_go():
    job = _process.Job(kill_on_close=False)
    process = _process.popen_in_job(job, _SLEEP)
    try:
        job.close()  # the daemon restarting: its runs go on
        time.sleep(0.5)
        assert process.poll() is None
    finally:
        process.kill()


def test_detached_apps_use_start_detached(monkeypatch):
    from clabe.apps import LocalDetachedExecutor
    from clabe.apps._base import Command, identity_parser

    started = []
    monkeypatch.setattr("clabe.apps._executors.start_detached", lambda cmd, **kw: started.append((cmd, kw)))
    LocalDetachedExecutor(cwd="C:/somewhere").run(Command(cmd=["waterlog.exe"], output_parser=identity_parser))
    assert started == [(["waterlog.exe"], {"cwd": "C:/somewhere", "env": None, "shell": False})]


def test_open_in_browser_hands_the_url_to_the_shell_through_rundll32(monkeypatch):
    started, opened = [], []
    monkeypatch.setattr(_process.sys, "platform", "win32")
    monkeypatch.setattr(_process, "start_detached", lambda args, **kw: started.append(args))
    monkeypatch.setattr(_process.webbrowser, "open", opened.append)

    _process.open_in_browser("http://localhost:8000/?token=a-b_c")

    assert started == [["rundll32.exe", "url.dll,FileProtocolHandler", "http://localhost:8000/?token=a-b_c"]]
    assert opened == []


def test_open_in_browser_falls_back_to_webbrowser_when_rundll32_cannot_start(monkeypatch):
    opened = []

    def fail(args, **kw):
        raise OSError("no rundll32")

    monkeypatch.setattr(_process.sys, "platform", "win32")
    monkeypatch.setattr(_process, "start_detached", fail)
    monkeypatch.setattr(_process.webbrowser, "open", opened.append)

    _process.open_in_browser("http://localhost:8000/")

    assert opened == ["http://localhost:8000/"]
