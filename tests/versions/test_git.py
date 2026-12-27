"""Tags, commits and worktrees with `GitRepository`."""

import itertools
import subprocess
import threading

import pytest
from git import GitCommandError

from clabe.repository import CommandCancelled, GitRepository

from .conftest import commit, git


class TestResolve:
    def test_a_tag_and_a_commit_full_or_short(self, repository):
        sha = git(repository, "rev-parse", "HEAD")
        git(repository, "tag", "light")
        git(repository, "tag", "-a", "annotated", "-m", "x")
        for ref in ("light", "annotated", sha, sha.upper(), sha[:7], f"  {sha[:7]} "):
            assert GitRepository(repository).resolve_commit(ref) == sha

    @pytest.mark.parametrize("ref", ["", "  ", "-h", "--all", "nope", "deadbee", "light~0", "light^{}", "HEAD", "a b"])
    def test_anything_else_is_refused(self, repository, ref):
        git(repository, "tag", "light")
        with pytest.raises(ValueError):
            GitRepository(repository).resolve_commit(ref)

    def test_a_branch_is_refused(self, repository):
        git(repository, "branch", "abcdef1")
        for ref in ("main", "origin/main", "abcdef1"):
            with pytest.raises(ValueError, match="tag or a commit"):
                GitRepository(repository).resolve_commit(ref)

    def test_a_short_commit_that_several_share_is_refused(self, repository):
        entries = "".join(
            f"commit refs/heads/many\ncommitter t <t@t> {n} +0000\ndata 1\nx\n" for n in range(1_000_000, 1_003_000)
        )
        subprocess.run(["git", "fast-import", "--quiet"], cwd=repository, input=entries.encode(), check=True)
        git(repository, "push", "-q", "origin", "many")
        commits = sorted(git(repository, "rev-list", "many").split())
        first, second = next(pair for pair in itertools.pairwise(commits) if pair[0][:4] == pair[1][:4])
        with pytest.raises(ValueError, match="several commits"):
            GitRepository(repository).resolve_commit(first[:4])
        assert GitRepository(repository).resolve_commit(second) == second

    def test_a_commit_that_origin_does_not_have_is_refused(self, repository):
        sha = commit(repository, {"a.txt": "2"})
        with pytest.raises(ValueError, match="origin"):
            GitRepository(repository).resolve_commit(sha)
        git(repository, "tag", "kept")
        assert GitRepository(repository).resolve_commit(sha) == sha


class TestTags:
    def test_the_newest_first(self, repository, monkeypatch):
        shas = []
        for n, name in enumerate(["20261201.1", "20261203.1", "20261202.1", "other"]):
            monkeypatch.setenv("GIT_COMMITTER_DATE", f"2026-12-0{n + 1}T00:00:00Z")
            shas.append(commit(repository, {"a.txt": name}))
            git(repository, "tag", *(["-a", "-m", "x"] if n % 2 else []), name)
        assert GitRepository(repository).list_tags() == [
            ("other", shas[3]),
            ("20261202.1", shas[2]),
            ("20261203.1", shas[1]),
            ("20261201.1", shas[0]),
        ]

    def test_fetch_brings_new_and_moved_tags_and_every_branch(self, repository, tmp_path):
        git(repository, "tag", "moving")
        git(repository, "push", "-q", "origin", "moving")
        git(tmp_path, "clone", "-q", str(tmp_path / "origin.git"), "other")
        other = tmp_path / "other"
        moved = commit(other, {"a.txt": "3"})
        git(other, "tag", "-f", "moving")
        git(other, "tag", "fresh")
        git(other, "push", "-q", "-f", "origin", "moving", "fresh", "HEAD:refs/heads/side")
        GitRepository(repository).fetch_origin()
        assert dict(GitRepository(repository).list_tags()) == {"moving": moved, "fresh": moved}
        assert (
            GitRepository(repository).resolve_commit("moving") == moved == git(repository, "rev-parse", "origin/side")
        )

    def test_a_fetch_that_fails_raises(self, repository):
        git(repository, "remote", "set-url", "origin", str(repository / "missing"))
        with pytest.raises(GitCommandError, match="missing"):
            GitRepository(repository).fetch_origin()

    def test_a_fetch_that_hangs_is_ended(self, repository):
        with pytest.raises(TimeoutError):
            GitRepository(repository).fetch_origin(timeout=0.0)


class TestWorktrees:
    def test_add_and_remove(self, repository, tmp_path):
        old = git(repository, "rev-parse", "HEAD")
        new = commit(repository, {"a.txt": "2"})
        repo, folder, log = GitRepository(repository), tmp_path / "old", tmp_path / "git.log"
        other = repo.add_worktree(folder, old, log=log)
        assert other.head.is_detached and git(folder, "rev-parse", "HEAD") == old
        assert git(repository, "rev-parse", "HEAD") == new
        assert "> git worktree add" in log.read_text(encoding="utf-8")
        repo.remove_worktree(folder)
        assert not folder.exists()
        with pytest.raises(GitCommandError):
            repo.remove_worktree(folder)

    def test_what_git_said_is_in_the_error(self, repository, tmp_path):
        with pytest.raises(GitCommandError, match="nope"):
            GitRepository(repository).add_worktree(tmp_path / "x", "nope")

    def test_cancelled(self, repository, tmp_path):
        cancelled = threading.Event()
        cancelled.set()
        with pytest.raises(CommandCancelled):
            GitRepository(repository).add_worktree(tmp_path / "x", "HEAD", cancelled=cancelled)
