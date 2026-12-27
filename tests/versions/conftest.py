"""Temporary repositories with a local bare origin, for the versions tests."""

import subprocess
from pathlib import Path

import pytest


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
