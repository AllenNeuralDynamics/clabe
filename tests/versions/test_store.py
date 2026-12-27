"""Versions on this machine: prepared, started, reset, repaired and deleted."""

import contextlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from clabe.daemon._host import pid_alive
from clabe.versions import VersionCancelled, VersionError, VersionState, _files, _hooks, open_store
from clabe.versions._store import read_record

from .conftest import commit, git, prod_files

READY, NEW, BROKEN, PROD = VersionState.READY, VersionState.NEW, VersionState.BROKEN, VersionState.PROD


def _states(store) -> dict[str, VersionState]:
    return {version.label: version.state for version in store.list()}


def _wait_for(path: Path, timeout: float = 20) -> str:
    deadline = time.monotonic() + timeout
    while not path.is_file() or not path.read_text():
        assert time.monotonic() < deadline, f"no {path}"
        time.sleep(0.05)
    return path.read_text()


def _settings(rig, text: str = "a: 1", name: str = "local/clabe.yml") -> Path:
    path = rig.repository / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
    return path


class TestList:
    def test_prod_then_the_offered_tags_then_what_is_here(self, rig):
        first, _ = rig.release("v1"), rig.release("v2")
        unlisted = rig.release("other")
        store = rig.store()
        assert _states(store) == {store.head()[:7]: PROD, "v2": NEW, "v1": NEW}
        rig.prepare(first)
        rig.prepare(unlisted)
        assert sorted(list(_states(store).items())[1:]) == [("other", READY), ("v1", READY), ("v2", NEW)]
        assert store.list()[-1].label == "other"

    def test_release_names_are_kept_for_a_rig_that_is_offline(self, rig):
        first = rig.release("v1")
        store = rig.store()
        store._root.mkdir(parents=True)
        store._names.write_text(json.dumps({"v1": "Spring"}), encoding="utf-8")
        rig.prepare(first)
        git(rig.repository, "remote", "set-url", "origin", str(rig.tmp / "gone"))
        assert _states(rig.store())["Spring"] is READY
        assert store.find("v1").state is READY and store.ready_to_start(first).is_dir()

    def test_a_tag_and_its_commit_are_one_version(self, rig):
        sha = rig.release("v1")
        git(rig.repository, "tag", "v1-again", sha)
        git(rig.repository, "push", "-q", "origin", "v1-again")
        store = rig.store()
        rig.prepare(store.find("v1").commit)
        assert store.find(sha[:7]).state is READY and store.find("v1-again").state is READY
        assert store.find("v1-again").label == "v1-again"
        assert len(store.list()) == 2

    def test_a_moved_tag_is_the_new_commit(self, rig):
        old = rig.release("v1")
        rig.prepare(old)
        new = rig.release("v1", main__py="gamma")
        git(rig.repository, "update-ref", "refs/tags/v1", old)  # moved on origin only
        store = rig.store()
        assert (store.find("v1").commit, store.find("v1").state) == (new, NEW)
        assert store.info(old).state is READY and store.path(old) != store.path(new)

    def test_find_asks_origin_for_what_is_not_here(self, rig):
        git(rig.tmp, "clone", "-q", str(rig.tmp / "origin.git"), "other")
        sha = commit(rig.tmp / "other", {"b.txt": "1"})
        git(rig.tmp / "other", "push", "-q", "origin", "HEAD:refs/heads/side")
        assert rig.store().find(sha[:9]).commit == sha


class TestPrepare:
    def test_a_checkout_that_runs(self, rig):
        sha = rig.release("v1", main__py="gamma")
        _settings(rig)
        info = rig.prepare(sha)
        checkout = rig.store().path(sha)
        assert info.state is READY and info.label == "v1"
        assert checkout.name == "Exp" and checkout.is_relative_to(rig.versions) and len(checkout.parent.name) == 12
        assert (checkout / "main.py").read_text() == "gamma" and (checkout / "prepared.txt").read_text() == "x"
        assert (checkout / "local" / "clabe.yml").read_text() == "a: 1"
        assert git(checkout, "status", "--porcelain") == "" and git(checkout, "rev-parse", "HEAD") == sha
        assert rig.steps == rig.store().steps(sha)
        assert "preparing" in rig.store().log(sha).read_text()
        rig.prepare(sha)
        assert (checkout / "prepared.txt").read_text() == "x"  # ready: not prepared again

    def test_submodules_are_checked_out(self, rig):
        module = rig.tmp / "module"
        module.mkdir()
        git(module, "init", "-q")
        commit(module, {"m.txt": "m"})
        git(rig.repository, "submodule", "--quiet", "add", str(module), "mod")
        sha = commit(rig.repository, {"b.txt": "1"})
        git(rig.repository, "push", "-q", "origin", "main")
        commit(rig.repository, {"b.txt": "2"})
        rig.prepare(sha)
        assert (rig.store().path(sha) / "mod" / "m.txt").is_file()
        rig.store().reset(sha, rig.steps.append, rig.cancelled)
        assert rig.store().clear() == 1
        assert len(git(rig.repository, "worktree", "list").splitlines()) == 1

    def test_the_hooks_do_not_see_this_environment_or_the_tokens(self, rig, monkeypatch):
        monkeypatch.setenv("VIRTUAL_ENV", str(rig.tmp / "venv"))
        monkeypatch.setenv("PATH", os.pathsep.join([str(rig.tmp / "venv" / "bin"), os.environ["PATH"]]))
        monkeypatch.setenv("CLABE_TOKEN", "secret")
        sha = rig.release("v1", prepare__py="import json, os\njson.dump(dict(os.environ), open('prepared.txt', 'w'))")
        rig.prepare(sha)
        env = json.loads((rig.store().path(sha) / "prepared.txt").read_text())
        assert "VIRTUAL_ENV" not in env and "CLABE_TOKEN" not in env
        assert str(rig.tmp / "venv") not in env["PATH"]

    @pytest.mark.parametrize(
        ("files", "reason"),
        [
            ({"prepare__py": "import sys\nprint('Bonsai packages failed')\nsys.exit(3)"}, "Bonsai packages failed"),
            ({"verify__py": "raise SystemExit('no camera driver')"}, "no camera driver"),
            ({"prepare__py": None}, "prepare.py is not in this version"),
            ({"main__py": " "}, "no experiments"),
            ({"listing__json": "oops"}, "could not be listed"),
            ({"listing__json": '{"experiments": [], "errors": [{"file": "main.py", "error": "boom"}]}'}, "boom"),
            ({"pyproject__toml": "not toml ["}, "pyproject.toml"),
            ({"__gitignore": "prepared.txt\n"}, "local/clabe.yml is not git-ignored"),
        ],
    )
    def test_a_failure_leaves_it_broken_with_the_reason(self, rig, files, reason):
        if "verify__py" in files:
            files = files | {"pyproject__toml": prod_files()["pyproject.toml"] + 'verify = "verify.py"\n'}
        sha = rig.release("v1", **files)
        _settings(rig)
        with pytest.raises(VersionError, match=reason):
            rig.prepare(sha)
        broken = rig.store().find("v1")
        assert broken.state is BROKEN and reason in broken.error
        with pytest.raises(VersionError, match="Reset it first"):
            rig.prepare(sha)
        with pytest.raises(VersionError, match="not ready"):
            rig.store().ready_to_start(sha)

    def test_the_scripts_a_version_does_not_declare_are_prod_s(self, rig):
        sha = rig.release("v1", pyproject__toml="[tool.clabe]\n")
        text = prod_files()["pyproject.toml"] + 'verify = "verify.py"\n'  # v1 does not have it
        commit(rig.repository, {"pyproject.toml": text, "verify.py": "raise SystemExit(1)"})
        rig.prepare(sha)
        assert (rig.store().path(sha) / "prepared.txt").is_file()
        assert not any("Verify" in step for step in rig.steps)

    def test_uv_sync_is_the_default(self, rig, monkeypatch):
        sha = rig.release("v1", pyproject__toml="[tool.clabe]\n")
        commit(rig.repository, {"pyproject.toml": "[tool.clabe]\n"})
        asked = []
        monkeypatch.setattr("clabe.versions._store.check", lambda what, args, **_: asked.append(args))
        rig.prepare(sha)
        assert asked == [["uv", "sync"]]

    @pytest.mark.parametrize(
        ("locked", "ok"), [("0.17.9", False), ("0.18.0", True), ("0.18.5+gabc", True), ("1.0", True)]
    )
    def test_a_version_with_an_old_clabe_is_refused_before_anything(self, rig, locked, ok):
        sha = rig.release("v1", uv__lock=f'[[package]]\nname = "aind-clabe"\nversion = "{locked}"\n')
        if ok:
            assert rig.prepare(sha).state is READY
            return
        for work in (rig.store().prepare, rig.store().reset):
            with pytest.raises(VersionError, match=locked):
                work(sha, rig.steps.append, rig.cancelled)
        assert rig.store().info(sha).state is NEW and rig.steps == []

    def test_cancelling_ends_every_process_and_leaves_nothing(self, rig):
        pids = rig.tmp / "pids.txt"
        child = f"import os, time; open({str(pids)!r}, 'a').write(str(os.getpid()) + ' '); time.sleep(60)"
        sha = rig.release(
            "v1", prepare__py=f"import subprocess, sys\nsubprocess.run([sys.executable, '-c', {child!r}])"
        )
        failure = []

        def prepare():
            try:
                rig.prepare(sha)
            except VersionCancelled as exc:
                failure.append(exc)

        thread = threading.Thread(target=prepare)
        thread.start()
        pid = int(_wait_for(pids).split()[0])
        assert rig.store().info(sha).state is VersionState.PREPARING
        with pytest.raises(VersionError, match="in use or being prepared"):
            rig.prepare(sha)
        rig.cancelled.set()
        thread.join(20)
        assert failure and not pid_alive(pid)
        assert rig.store().info(sha).state is NEW
        assert len(git(rig.repository, "worktree", "list").splitlines()) == 1

    def test_an_interrupted_one_is_broken_and_can_be_reset(self, rig):
        marker = rig.tmp / "again"
        hook = (
            f"import os, time\nopen('prepared.txt', 'w').write('x')\nos.path.exists({str(marker)!r}) or time.sleep(60)"
        )
        sha = rig.release("v1", prepare__py=hook)
        code = (
            "import sys, threading\nfrom clabe.versions import VersionStore, _store\n"
            "_store.script_command = lambda path: [sys.executable, str(path)]\n"
            f"VersionStore({str(rig.repository)!r}, command={rig.command!r})"
            f".prepare({sha!r}, print, threading.Event())"
        )
        process = subprocess.Popen([sys.executable, "-c", code])
        _wait_for(rig.store().path(sha) / "prepared.txt")
        assert rig.store().info(sha).state is VersionState.PREPARING
        process.kill()
        process.wait()
        broken = rig.store().info(sha)
        assert broken.state is BROKEN and "interrupted" in broken.error
        marker.touch()
        assert rig.store().reset(sha, rig.steps.append, rig.cancelled).state is READY


class TestSettings:
    """The settings file a version gets from prod."""

    def _start(self, rig, sha) -> Path:
        if rig.store().info(sha).state is NEW:
            rig.prepare(sha)
        return rig.store().ready_to_start(sha)

    def test_copied_to_where_the_version_declares_it_at_every_start(self, rig):
        source = _settings(rig)
        sha = rig.release("v1", pyproject__toml=prod_files()["pyproject.toml"].replace("local/clabe", "local/rig"))
        copy = self._start(rig, sha) / "local" / "rig.yml"
        assert copy.read_text() == "a: 1"
        source.write_text("a: 2")
        self._start(rig, sha)
        assert copy.read_text() == "a: 2"
        source.unlink()
        self._start(rig, sha)
        assert not copy.exists()

    def test_each_side_may_declare_another_place(self, rig):
        project = prod_files()["pyproject.toml"]
        sha = rig.release(
            "v1",
            pyproject__toml=project.replace("local/clabe.yml", "./device.yml"),
            __gitignore="/device.yml\nprepared.txt\n",
        )
        commit(rig.repository, {"pyproject.toml": project.replace("local/clabe.yml", "local/device.yml")})
        _settings(rig, "a: 1", "local/device.yml")
        checkout = self._start(rig, sha)
        assert (checkout / "device.yml").read_text() == "a: 1"
        assert not (checkout / "local").exists()

    @pytest.mark.parametrize("ignore", ["prepared.txt\n", "/device.yml\nprepared.txt\n"])
    def test_a_tracked_file_is_not_overwritten(self, rig, ignore):
        project = prod_files()["pyproject.toml"].replace("local/clabe.yml", "device.yml")
        sha = rig.release("v1", pyproject__toml=project, device__yml="own")
        git(rig.repository, "checkout", "-q", "--detach", sha)
        sha = commit(rig.repository, {".gitignore": ignore})
        git(rig.repository, "checkout", "-q", "main")
        _settings(rig)
        with pytest.raises(VersionError, match="device.yml is not git-ignored"):
            rig.prepare(sha)
        checkout = rig.store().path(sha)
        assert (checkout / "device.yml").read_text() == "own"
        assert not git(checkout, "status", "--porcelain")

    @pytest.mark.parametrize("declared", ["", 'config = "local/other.yml"\n'])
    def test_a_version_that_declares_none_gets_it_as_the_default_file(self, rig, declared):
        sha = rig.release("v1", pyproject__toml='[tool.clabe]\nprepare = "prepare.py"\n')
        commit(rig.repository, {"pyproject.toml": f"[tool.clabe]\n{declared}"})
        _settings(rig, "a: 1", "local/other.yml" if declared else "local/clabe.yml")
        assert (self._start(rig, sha) / "local" / "clabe.yml").read_text() == "a: 1"

    def test_no_file_anywhere_is_fine(self, rig):
        sha = rig.release("v1", pyproject__toml='[tool.clabe]\nprepare = "prepare.py"\n')
        commit(rig.repository, {"pyproject.toml": "[tool.clabe]\n"})
        assert not (self._start(rig, sha) / "local").exists()

    @pytest.mark.parametrize("tracked", [True, False])
    def test_a_version_that_has_its_own_default_file_keeps_it(self, rig, tracked):
        files = {"pyproject__toml": '[tool.clabe]\nprepare = "prepare.py"\n'}
        if tracked:
            files |= {"local/clabe.yml": "own", "__gitignore": "prepared.txt\n"}
        else:
            files["prepare__py"] = "import os\nos.mkdir('local')\nopen('local/clabe.yml', 'w').write('own')"
        sha = rig.release("v1", **files)
        assert (self._start(rig, sha) / "local" / "clabe.yml").read_text() == "own"
        _settings(rig)
        assert (self._start(rig, sha) / "local" / "clabe.yml").read_text() == "own"


class TestStart:
    @pytest.fixture
    def ready(self, rig):
        sha = rig.release("v1")
        rig.prepare(sha)
        return sha

    def test_prod_starts_in_the_repository(self, rig):
        assert rig.store().ready_to_start(rig.store().head()) == rig.repository.resolve()

    def test_a_folder_of_a_repository_cloned_again_is_broken_and_can_be_reset(self, rig, ready):
        rig.repository.rename(rig.tmp / "old clone")
        shutil.move(rig.tmp / "old clone" / ".git" / "worktrees", rig.tmp / "gone")
        git(rig.repository.parent, "clone", "-q", str(rig.tmp / "origin.git"), "Exp")
        assert "cloned again" in rig.store().info(ready).error
        assert rig.store().reset(ready, rig.steps.append, rig.cancelled).state is READY

    def test_a_version_knows_its_repository(self, rig, ready):
        store, sha = open_store(rig.store().path(ready))
        assert (store.repository, sha) == (rig.repository.resolve(), ready)
        store, sha = open_store(rig.repository)
        assert (store.repository, sha) == (rig.repository.resolve(), None)


class TestDelete:
    @pytest.fixture
    def ready(self, rig):
        sha = rig.release("v1")
        rig.prepare(sha)
        return sha

    def _records(self, rig) -> list[str]:
        return [path.read_text() for path in rig.versions.glob("*/records/*/session.txt")]

    def _add_record(self, rig, sha, text="kept"):
        folder = rig.store().path(sha) / ".cache"
        folder.mkdir(exist_ok=True)
        (folder / "session.txt").write_text(text)

    def test_a_reset_starts_over_and_keeps_the_records(self, rig, ready):
        self._add_record(rig, ready)
        (rig.store().path(ready) / "main.py").write_text("broken by hand")
        readonly = rig.store().path(ready) / "readonly.txt"
        readonly.write_text("x")
        readonly.chmod(0o400)
        assert rig.store().reset(ready, rig.steps.append, rig.cancelled).state is READY
        checkout = rig.store().path(ready)
        assert (checkout / "main.py").read_text() == "alpha beta" and not (checkout / "readonly.txt").exists()
        assert self._records(rig) == ["kept"] and not list(rig.versions.glob("*/*.deleted-*"))

    def test_one_in_use_is_left_alone(self, rig, ready):
        store = rig.store()
        with store.using(ready):
            for work in (lambda: store.reset(ready, rig.steps.append, rig.cancelled), store.clear):
                with pytest.raises(VersionError, match="in use"):
                    work()
        assert store.info(ready).state is READY

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows keeps open files from being deleted")
    @pytest.mark.parametrize("held", ["file", "program", "working directory"])
    def test_a_held_file_leaves_everything_in_place(self, rig, ready, held):
        self._add_record(rig, ready)
        checkout = rig.store().path(ready)
        sleep = ["-n", "30", "127.0.0.1"]
        ping = Path(os.environ["SYSTEMROOT"]) / "System32" / "PING.EXE"
        process, block = None, contextlib.nullcontext()
        if held == "file":
            block = (checkout / "main.py").open()
        elif held == "program":
            shutil.copy(ping, checkout / "Bonsai.exe")
            process = subprocess.Popen([checkout / "Bonsai.exe", *sleep], stdout=subprocess.DEVNULL, cwd=rig.tmp)
        else:
            process = subprocess.Popen([ping, *sleep], stdout=subprocess.DEVNULL, cwd=checkout)
        before = sorted(str(p) for p in checkout.rglob("*"))
        try:
            with block, pytest.raises(VersionError, match="Nothing was deleted") as refused:
                rig.store().reset(ready, rig.steps.append, rig.cancelled)
            assert held != "program" or "Bonsai.exe" in str(refused.value)
            assert sorted(str(p) for p in checkout.rglob("*")) == before
            assert rig.store().info(ready).state is READY and self._records(rig) == []
        finally:
            if process is not None:
                process.kill()
                process.wait()
        assert rig.store().reset(ready, rig.steps.append, rig.cancelled).state is READY

    def test_what_could_not_be_deleted_is_deleted_later(self, rig, ready, monkeypatch):
        self._add_record(rig, ready)
        with monkeypatch.context() as patch:
            patch.setattr(_files.shutil, "rmtree", lambda *_, **__: None)
            assert rig.store().clear() == 1
        (leftover,) = rig.versions.glob("*/*.deleted-*")
        assert rig.store().clear() == 0
        assert not leftover.exists() and self._records(rig) == ["kept"]

    def test_worktrees_of_others_survive_everything(self, rig, ready):
        mine, lost = rig.tmp / "mine", rig.tmp / "lost"
        git(rig.repository, "worktree", "add", "-q", "-b", "work", str(mine))
        git(rig.repository, "worktree", "add", "-q", "-b", "away", str(lost))
        lost.rename(rig.tmp / "on another disk")  # git calls it prunable
        beside = rig.store()._root / "notes"
        beside.mkdir()
        rig.store().reset(ready, rig.steps.append, rig.cancelled)
        rig.prepare(rig.release("v2"), keep=1)
        assert rig.store().info(ready).state is NEW  # deleted: beyond `keep`
        assert rig.store().clear() == 1
        listing = git(rig.repository, "worktree", "list").splitlines()
        assert len(listing) == 3 and mine.is_dir() and beside.is_dir()

    def test_the_least_recently_used_go_first(self, rig):
        store = rig.store()
        shas = [rig.release(f"v{n}") for n in range(4)]
        for sha in shas[:3]:
            rig.prepare(sha)
        store.ready_to_start(shas[0])
        rig.prepare(shas[3])
        assert [store.info(sha).state for sha in shas] == [READY, NEW, READY, READY]
        with store.using(shas[2]):
            rig.prepare(shas[1])
        assert [store.info(sha).state for sha in shas] == [READY, READY, READY, READY]

    def test_nothing_outside_the_versions_folder_is_deleted(self, rig):
        with pytest.raises(VersionError, match="not a version folder"):
            rig.store()._delete("../../rig")
        assert rig.repository.is_dir()


class TestRepair:
    def test_the_hook_runs_again_in_place(self, rig):
        (rig.repository / "main.py").write_text("edited")
        cache = rig.repository / ".cache"
        cache.mkdir()
        head = rig.store().head()
        rig.store().repair(rig.steps.append, rig.cancelled)
        assert (rig.repository / "prepared.txt").read_text() == "x"
        assert (rig.repository / "main.py").read_text() == "edited" and cache.is_dir()
        assert rig.store().head() == head and rig.steps == rig.store().steps(head)
        assert "preparing" in rig.store().log(head).read_text()

    def test_a_failure_says_why(self, rig):
        (rig.repository / "prepare.py").write_text("raise SystemExit('no network')")
        with pytest.raises(VersionError, match="no network"):
            rig.store().repair(rig.steps.append, rig.cancelled)

    def test_not_from_its_own_environment(self, rig, monkeypatch):
        monkeypatch.setattr(sys, "prefix", str(rig.repository / ".venv"))
        with pytest.raises(VersionError, match="another one"):
            rig.store().repair(rig.steps.append, rig.cancelled)
        assert rig.steps == []


def test_scripts_run_by_their_suffix():
    names = {name: _hooks.script_command(Path(name))[:-1] for name in ("a.ps1", "a.py", "a.CMD", "a.bat", "a.exe")}
    assert names == {
        "a.ps1": ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File"],
        "a.py": ["uv", "run"],
        "a.CMD": ["cmd", "/c"],
        "a.bat": ["cmd", "/c"],
        "a.exe": [],
    }


def test_a_record_that_cannot_be_read_is_broken(rig):
    sha = rig.release("v1")
    folder = rig.store().path(sha).parent
    folder.mkdir(parents=True)
    (folder / "version.json").write_text("{")
    assert read_record(folder) is None and rig.store().info(sha).state is BROKEN
    assert rig.store().reset(sha, rig.steps.append, rig.cancelled).state is READY
