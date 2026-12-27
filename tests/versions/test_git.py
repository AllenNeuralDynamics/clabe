"""Finding tags and commits, and naming them."""

import itertools
import subprocess

import httpx
import pytest

from clabe.repository import GitRepository
from clabe.versions import _git, _releases
from clabe.versions._git import fetch
from clabe.versions._releases import label, release_names

from .conftest import commit, git

SHA = "c65ec6c0123456789012345678901234567890ab"


class TestLabel:
    def test_the_release_then_the_tag_then_the_short_commit(self):
        assert label(SHA, "v1", "Spring release") == "Spring release"
        assert label(SHA, "v1", None) == "v1"
        assert label(SHA, None, None) == "c65ec6c"

    def test_a_release_name_is_shown_as_written(self):
        assert label(SHA, "v1", " v1  big [beta] ") == " v1  big [beta] "
        assert label(SHA, "v1", "  ") == "v1"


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
        assert fetch(repository)
        assert dict(GitRepository(repository).list_tags()) == {"moving": moved, "fresh": moved}
        assert (
            GitRepository(repository).resolve_commit("moving") == moved == git(repository, "rev-parse", "origin/side")
        )

    def test_fetch_says_when_it_cannot(self, repository):
        git(repository, "remote", "set-url", "origin", str(repository / "missing"))
        assert not fetch(repository)
        git(repository, "remote", "remove", "origin")
        assert not fetch(repository)

    def test_a_git_that_hangs_is_ended(self, repository, monkeypatch):
        monkeypatch.setattr(_git, "FETCH_TIMEOUT", 0.0)
        assert not fetch(repository)


class TestReleaseNames:
    @pytest.fixture
    def github(self, repository, monkeypatch):
        """What the stubbed API answers, page by page; records the addresses asked."""
        git(repository, "remote", "set-url", "origin", "git@github.com:Org/Repo.git")
        pages, asked = [], []

        def get(url, **kwargs):
            asked.append((url, kwargs["params"]["page"]))
            page = pages[kwargs["params"]["page"] - 1]
            if isinstance(page, Exception):
                raise page
            return httpx.Response(200, json=page, request=httpx.Request("GET", url))

        monkeypatch.setattr(httpx, "get", get)
        return pages, asked

    def test_by_tag_a_blank_name_counts_as_none(self, repository, github, tmp_path):
        pages, asked = github
        pages.append(
            [{"tag_name": "1", "name": " One "}, {"tag_name": "2", "name": " "}, {"tag_name": "3", "name": None}]
        )
        assert release_names(repository, tmp_path / "c" / "releases.json") == {"1": " One "}
        assert asked == [("https://api.github.com/repos/Org/Repo/releases", 1)]

    def test_every_page_is_read(self, repository, github, tmp_path):
        pages, _ = github
        pages += [[{"tag_name": str(n), "name": f"R{n}"} for n in range(100)], [{"tag_name": "last", "name": "L"}]]
        assert len(release_names(repository, tmp_path / "releases.json")) == 101

    def test_offline_uses_the_last_answer(self, repository, github, tmp_path):
        pages, _ = github
        pages.append([{"tag_name": "1", "name": "One"}])
        cache = tmp_path / "releases.json"
        release_names(repository, cache)
        for failure in (httpx.ConnectError("offline"), {"message": "rate limit"}):
            pages[0] = failure
            assert release_names(repository, cache) == {"1": "One"} == _releases.cached_names(cache)
        cache.write_text("not json", encoding="utf-8")
        assert release_names(repository, cache) == {}

    @pytest.mark.parametrize(
        "url", ["https://gitlab.com/a/b.git", "C:/somewhere/repo.git", "https://github.com.evil/a/b"]
    )
    def test_another_origin_asks_nothing(self, repository, github, tmp_path, url):
        git(repository, "remote", "set-url", "origin", url)
        assert release_names(repository, tmp_path / "releases.json") == {}
        assert github[1] == []
