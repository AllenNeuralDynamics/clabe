"""RemoteRepository.verify puts another computer on this one's commit: two clones of one origin, and a daemon for one."""

import asyncio
import socket
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import uvicorn

from clabe.apps import Command, identity_parser
from clabe.daemon import DaemonSettings, RepositoryConfig, _worker, create_daemon
from clabe.remote import RemoteRepository, RepositoryMismatchError, WorkerClient, WorkerClientSettings, WorkerError
from clabe.versions import VersionState

from .conftest import commit, git

_STAND_IN = """
import sys
from clabe.versions import _checkout, _store

_store.VersionStore.__init__.__kwdefaults__["command"] = (sys.executable, sys.argv[1], "{repository}")
_store.script_command = lambda path: [sys.executable, str(path)]
sys.exit(_checkout.main(*sys.argv[2:]))
"""
"""The daemon's checkout command, with the stand-in for clabe and hooks run by this Python."""

_SLOW = "import time, pathlib\npathlib.Path('../../started').touch()\nif not pathlib.Path('../../fast').exists():\n    time.sleep(60)\n"


class Pair:
    """This computer's clone (``here``) and the other's (``rig.repository``), served by a daemon."""

    def __init__(self, rig, here: Path, url: str) -> None:
        self.rig, self.here, self.url = rig, here, url
        self.remotes: list[RemoteRepository] = []

    def remote(self, **kwargs) -> RemoteRepository:
        settings = WorkerClientSettings(url=self.url, token="w0rker", poll_interval=0.05, repository="Exp")
        self.remotes.append(RemoteRepository(WorkerClient(settings), local_path=self.here, **kwargs))
        return self.remotes[-1]

    def move(self, tag: str = "v2", **files: str | None) -> str:
        """Puts this computer on a new release; the other stays where it is."""
        sha = self.rig.release(tag, **files)
        git(self.here, "fetch", "-q", "--tags", "origin")
        git(self.here, "checkout", "-q", tag)
        return sha

    def state(self, sha: str) -> VersionState:
        return self.rig.store().info(sha).state


@pytest.fixture
def pair(rig, tmp_path, monkeypatch):
    here = tmp_path / "here" / "Exp"
    here.parent.mkdir()
    git(here.parent, "clone", "-q", str(tmp_path / "origin.git"), "Exp")
    script = tmp_path / "daemon" / "stand_in.py"  # not beside the stand-in for clabe
    script.parent.mkdir()
    script.write_text(_STAND_IN, encoding="utf-8")
    monkeypatch.setattr(_worker, "CHECKOUT_COMMAND", (sys.executable, str(script), str(rig.clabe)))
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    settings = DaemonSettings(
        port=port,
        repository_roots=[],
        repositories=[RepositoryConfig(path=rig.repository)],
        file_transfer_dir=tmp_path / "transfer",
        runs_directory=tmp_path / "runs",
    )
    app = create_daemon(settings, token="w0rker")
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=settings.port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        assert thread.is_alive(), "the daemon did not start"
        time.sleep(0.02)
    pair = Pair(rig, here, f"http://127.0.0.1:{settings.port}")
    yield pair
    for remote in pair.remotes:
        remote.release(stop_jobs=True)
    server.should_exit = True
    thread.join(5)


def _where(remote: RemoteRepository) -> Path:
    """The folder commands run in on the other computer."""
    code = "import os; print(os.getcwd())"
    return Path(
        (remote.run(Command(cmd=[sys.executable, "-c", code], output_parser=identity_parser)).stdout or "").strip()
    )


def test_prod_is_used_when_it_is_on_the_commit(pair):
    remote = pair.remote()
    remote.verify()
    assert _where(remote) == pair.rig.repository and not list(pair.rig.versions.glob("*/*/version.json"))
    (pair.rig.repository / "a.txt").write_text("edited")
    with pytest.raises(RepositoryMismatchError, match="uncommitted"):
        remote.verify()
    remote.verify(allow_dirty=True)
    remote.release()


def test_another_commit_is_prepared_once_and_prod_stays(pair):
    prod = git(pair.rig.repository, "rev-parse", "HEAD")
    (pair.rig.repository / "local").mkdir()
    (pair.rig.repository / "local" / "clabe.yml").write_text("theirs: 1")
    sha = pair.move()
    for _ in range(2):
        remote = pair.remote()
        remote.verify()
        folder = _where(remote)
        assert folder == pair.rig.store().path(sha) != pair.rig.repository
        assert remote.path == str(folder)
        remote.release()
    assert (folder / "prepared.txt").read_text() == "x"  # prepared once
    assert (folder / "local" / "clabe.yml").read_text() == "theirs: 1"  # the other computer's own settings
    assert git(pair.rig.repository, "rev-parse", "HEAD") == prod


def test_local_paths_are_mapped_to_the_version(pair):
    pair.move()
    remote = pair.remote()
    remote.verify()
    code = "import sys, pathlib; print(pathlib.Path(sys.argv[1]).read_text())"
    command = Command(cmd=[sys.executable, "-c", code, str(pair.here / "tag.txt")], output_parser=identity_parser)
    pair.here.joinpath("tag.txt").write_text("not this one")
    assert (remote.run(command).stdout or "").strip() == "v2"
    remote.release()


def test_only_compared_without_checkout_or_with_a_path(pair):
    sha = pair.move()
    for remote, options in (
        (pair.remote(), {"checkout": False}),
        (pair.remote(path=str(pair.rig.repository)), {}),
    ):
        with pytest.raises(RepositoryMismatchError, match=sha):
            remote.verify(**options)
        remote.release()
    assert pair.state(sha) is VersionState.NEW


def test_a_commit_that_was_not_pushed_is_refused(pair):
    commit(pair.here, {"a.txt": "2"})
    remote = pair.remote()
    with pytest.raises(RepositoryMismatchError, match="is not a tag or a commit of this repository"):
        remote.verify()
    remote.release()


def test_a_failure_says_why_and_is_tried_again(pair):
    sha = pair.move(prepare__py="import sys\nprint('no driver')\nsys.exit(3)\n")
    remote = pair.remote()
    for _ in range(2):
        with pytest.raises(RepositoryMismatchError, match=r"exit code 3\).*no driver"):
            remote.verify()
        assert pair.state(sha) is VersionState.BROKEN
    remote.release()


def test_a_timeout_stops_the_preparation_and_the_next_verify_starts_over(pair, monkeypatch):
    sha = pair.move(prepare__py=_SLOW)
    remote = pair.remote()
    started = pair.rig.store().path(sha).parent.parent / "started"
    clock = SimpleNamespace(monotonic=lambda: time.monotonic() + (1000 if started.exists() else 0), sleep=time.sleep)
    with monkeypatch.context() as patch:
        patch.setattr("clabe.remote._repository.time", clock)  # time is up once setup runs
        with pytest.raises(TimeoutError, match="600 seconds"):
            remote.verify()
    _wait_for(lambda: pair.state(sha) is VersionState.BROKEN)  # nobody holds it: its process has ended
    git(pair.here, "checkout", "-q", "main")  # another commit is not held up by it
    remote.verify()
    git(pair.here, "checkout", "-q", "v2")
    (pair.rig.store().path(sha).parent.parent / "fast").touch()
    remote.verify()
    assert _where(remote) == pair.rig.store().path(sha)


def test_cancelling_stops_the_preparation(pair):
    sha = pair.move(prepare__py=_SLOW)
    remote = pair.remote()

    async def main() -> None:
        task = asyncio.create_task(remote.verify_async())
        while not (pair.rig.store().path(sha).parent.parent / "started").exists():
            await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(asyncio.wait_for(main(), 40))
    _wait_for(lambda: pair.state(sha) is VersionState.BROKEN)
    remote.release()


def test_verify_async_checks_out_too(pair):
    sha = pair.move()
    remote = pair.remote()
    asyncio.run(remote.verify_async())
    assert Path(remote.path) == pair.rig.store().path(sha)
    remote.release()


def test_a_busy_computer_is_left_alone(pair):
    sha = pair.move()
    other = pair.remote()
    other.lease()
    with pytest.raises(WorkerError) as refused:
        pair.remote().verify()
    assert refused.value.status == 423 and pair.state(sha) is VersionState.NEW
    other.release()


def test_a_daemon_that_cannot_check_out_is_only_compared(pair, monkeypatch):
    remote = pair.remote()

    def missing(_commit):
        raise WorkerError("POST /checkouts: 404 Not Found", 404)

    monkeypatch.setattr(remote.client, "submit_checkout", missing)
    remote.verify()
    pair.move()
    with pytest.raises(RepositoryMismatchError, match="commit"):
        remote.verify()
    remote.release()


def test_it_works_from_a_version_on_this_computer(pair, tmp_path):
    sha = pair.move()
    version = tmp_path / "mine" / sha[:12] / "Exp"
    git(pair.here, "worktree", "add", "-q", "--detach", str(version), sha)
    git(pair.here, "checkout", "-q", "main")
    pair.here = version
    remote = pair.remote()
    remote.verify()
    assert _where(remote) == pair.rig.store().path(sha)
    remote.release()


def _wait_for(condition, timeout: float = 15.0) -> None:
    """Waits until ``condition`` holds."""
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.1)
