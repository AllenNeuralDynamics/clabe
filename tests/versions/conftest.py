"""Temporary repositories with a local bare origin, for the versions tests."""

import subprocess
import sys
import threading
from pathlib import Path

import pytest

from clabe.launcher._session_lock import single_session_lock
from clabe.versions import VersionInfo, VersionsSettings, VersionStore, _hooks


def git(folder: Path, *args: str) -> str:
    """Runs git in ``folder``; its output."""
    done = subprocess.run(["git", *args], cwd=folder, capture_output=True, text=True, check=False)
    assert done.returncode == 0, f"git {args}: {done.stderr}"
    return done.stdout.strip()


def commit(repository: Path, files: dict[str, str], message: str = "x") -> str:
    """Commits ``files`` in ``repository``; the commit."""
    for name, text in files.items():
        path = repository / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    git(repository, "add", "-A")
    git(repository, "commit", "-q", "--allow-empty", "-m", message)
    return git(repository, "rev-parse", "HEAD")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """Git reads no settings of this machine; clabe keeps its files in the test's folder; nothing goes online."""
    config = tmp_path / "gitconfig"
    config.write_text(
        "[user]\n\tname = t\n\temail = t@t\n[core]\n\tautocrlf = false\n[init]\n\tdefaultBranch = main\n"
        '[protocol "file"]\n\tallow = always\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("CLABE_VERSIONS_DIRECTORY", str(tmp_path / "versions"))
    monkeypatch.setattr(single_session_lock.__wrapped__, "__defaults__", (tmp_path / "session.lock",))

    def offline(*_args, **_kwargs):
        raise AssertionError("a test went online")

    monkeypatch.setattr("httpx.get", offline)


@pytest.fixture
def repository(tmp_path) -> Path:
    """A clone of a local bare ``origin``, with one commit pushed to its ``main``."""
    origin = tmp_path / "origin.git"
    origin.mkdir()
    git(origin, "init", "-q", "--bare")
    root = tmp_path / "rig" / "Exp"
    root.parent.mkdir()
    git(root.parent, "clone", "-q", str(origin), "Exp")
    git(root, "checkout", "-q", "-B", "main")
    commit(root, {"a.txt": "1"})
    git(root, "push", "-q", "-u", "origin", "main")
    return root


_CLABE = """
import json, os, sys, time
from pathlib import Path

checkout, args = Path(sys.argv[1]), sys.argv[2:]
if args[:1] == ["list"]:
    print("listing", file=sys.stderr)
    listing = checkout / "listing.json"
    steps = [{"name": "s", "title": "S", "optional": None}]
    names = (checkout / "main.py").read_text().split()
    found = {"experiments": [{"file": "main.py", "name": n, "steps": steps} for n in names], "errors": []}
    print(listing.read_text() if listing.is_file() else json.dumps(found))
else:
    out = {"args": args, "cwd": os.getcwd(), "env": dict(os.environ)}
    Path(os.environ["RAN"]).write_text(json.dumps(out))
    print("the version ran", flush=True)
    while (checkout / "hold.txt").is_file():
        time.sleep(0.05)
    sys.exit(int((checkout / "exit.txt").read_text()) if (checkout / "exit.txt").is_file() else 0)
"""
"""Stands in for clabe in a checkout's environment: ``main.py`` holds the names of its experiments."""

_PROJECT = '[tool.clabe]\nconfig = "local/clabe.yml"\nprepare = "prepare.py"\nversions = ["v*"]\n'

_PREPARE = "import pathlib\nprint('preparing')\npathlib.Path('prepared.txt').open('a').write('x')\n"


def prod_files(**changes: str | None) -> dict[str, str]:
    """An experiment repository's files (``__`` stands for a dot in the names of ``changes``)."""
    files = {
        "pyproject.toml": _PROJECT,
        "prepare.py": _PREPARE,
        "main.py": "alpha beta",
        ".gitignore": "local/\n.cache/\nprepared.txt\n",
    }
    return {
        name: text for name, text in (files | {k.replace("__", "."): v for k, v in changes.items()}).items() if text
    }


class Rig:
    """An experiment repository and its versions, with a stand-in for clabe and hooks run by this Python."""

    def __init__(self, repository: Path, tmp_path: Path) -> None:
        self.repository, self.tmp = repository, tmp_path
        self.versions = tmp_path / "versions"
        self.clabe = tmp_path / "clabe.py"
        self.clabe.write_text(_CLABE, encoding="utf-8")
        self.command = (sys.executable, str(self.clabe), "{repository}")
        self.steps: list[str] = []
        self.cancelled = threading.Event()

    def store(self, **settings) -> VersionStore:
        return VersionStore(self.repository, settings=VersionsSettings(**settings), command=self.command)

    def release(self, tag: str, **files: str | None) -> str:
        """Commits the repository's files, changed, as ``tag`` on ``origin``; prod stays where it is."""
        before = git(self.repository, "rev-parse", "HEAD")
        for name in git(self.repository, "ls-files").splitlines():
            (self.repository / name).unlink()
        sha = commit(self.repository, prod_files(**files) | {"tag.txt": tag}, tag)
        git(self.repository, "tag", "-f", tag)
        git(self.repository, "push", "-q", "-f", "origin", tag)
        git(self.repository, "reset", "-q", "--hard", before)
        return sha

    def prepare(self, commit: str, **settings) -> VersionInfo:
        return self.store(**settings).prepare(commit, self.steps.append, self.cancelled)


@pytest.fixture
def rig(repository, tmp_path, monkeypatch) -> Rig:
    """`Rig`, with prod's files committed and pushed."""
    script_command = _hooks.script_command
    monkeypatch.setattr(
        "clabe.versions._store.script_command",
        lambda path: [sys.executable, str(path)] if path.suffix == ".py" else script_command(path),
    )
    monkeypatch.setattr("clabe.versions._files.FREE_TIMEOUT", 1.0)
    commit(repository, prod_files())
    git(repository, "push", "-q", "origin", "main")
    return Rig(repository, tmp_path)
