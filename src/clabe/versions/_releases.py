"""What versions are called: the names of GitHub releases, kept on disk for when the rig is offline."""

import json
import logging
import re
from pathlib import Path

import httpx

from ._git import open_repository

logger = logging.getLogger(__name__)

_GITHUB = re.compile(
    r"(?:https?://(?:[^@/]+@)?|(?:ssh://)?git@)github\.com[/:]([\w.-]+)/([\w.-]+?)(?:\.git)?/?$", re.IGNORECASE
)
_PER_PAGE = 100
_PAGES = 10


def label(commit: str, tag: str | None, release: str | None) -> str:
    """What a version is called: its release's name as written, else its tag, else its short commit."""
    return release if release and release.strip() else tag or commit[:7]


def cached_names(cache: Path) -> dict[str, str]:
    """The release names last kept in ``cache``."""
    try:
        names = json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(tag): str(name) for tag, name in names.items()} if isinstance(names, dict) else {}


def release_names(repository: Path, cache: Path) -> dict[str, str]:
    """The names of the releases of ``repository``'s GitHub origin, by tag; the last ones kept in ``cache`` when
    GitHub does not answer, none for another origin."""
    origin = next((remote.url for remote in open_repository(repository).remotes if remote.name == "origin"), "")
    match = _GITHUB.match(origin.strip())
    if match is None:
        return {}
    try:
        names = _ask(f"https://api.github.com/repos/{match[1]}/{match[2]}/releases")
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        logger.info("Could not read the release names: %s", exc)
        return cached_names(cache)
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(names, indent=2), encoding="utf-8")
    except OSError as exc:
        logger.warning("Could not keep the release names: %s", exc)
    return names


def _ask(url: str) -> dict[str, str]:
    """The names of the releases listed at ``url``, by tag."""
    names: dict[str, str] = {}
    for page in range(1, _PAGES + 1):
        answer = httpx.get(url, params={"per_page": _PER_PAGE, "page": page}, timeout=5.0, follow_redirects=True)
        releases = answer.raise_for_status().json()
        if not isinstance(releases, list):
            raise TypeError("not a list of releases")
        names |= {str(r["tag_name"]): r["name"] for r in releases if r.get("name") and r["name"].strip()}
        if len(releases) < _PER_PAGE:
            break
    return names
