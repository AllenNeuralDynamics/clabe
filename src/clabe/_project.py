"""The ``[tool.clabe]`` table of an experiment repository's ``pyproject.toml``: what is the same on every rig."""

import logging
import tomllib
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

logger = logging.getLogger(__name__)


class ProjectError(ValueError):
    """The ``[tool.clabe]`` table cannot be used."""


def _inside(value: Any) -> Any:
    """Refuses a path that is empty, absolute or leaves the repository."""
    if value is None:
        return value
    text = str(value)
    windows, posix = PureWindowsPath(text), PurePosixPath(text)
    if not text.strip() or windows.drive or windows.root or posix.is_absolute() or ".." in windows.parts:
        raise ValueError(f"{text!r} must be a path inside the repository, relative to its root")
    return windows.as_posix()


class ProjectConfig(BaseModel):
    """The ``[tool.clabe]`` table. Its paths are relative to the repository's root."""

    model_config = ConfigDict(extra="ignore")

    config: Path | None = Field(
        default=None, description="This checkout's clabe.yml (git-ignored); local/clabe.yml when unset"
    )
    prepare: Path | None = Field(
        default=None, description="The script that makes a checkout runnable; `uv sync` when unset"
    )
    verify: Path | None = Field(
        default=None, description="A script run after ``prepare``; it fails when the checkout does not work"
    )
    versions: list[str] | None = Field(
        default=None, description="The tags offered as versions, as patterns (``2026*``); no version picker when unset"
    )

    _paths = field_validator("config", "prepare", "verify", mode="before")(_inside)


def _table(root: Path) -> dict[str, Any] | None:
    """The ``[tool.clabe]`` table of ``root``'s ``pyproject.toml``, if there is one."""
    path = root / "pyproject.toml"
    if not path.is_file():
        return None
    try:
        return _parse(path.read_text(encoding="utf-8"), str(path))
    except (OSError, UnicodeDecodeError) as exc:
        raise ProjectError(f"Cannot read {path}: {exc}") from exc


def _parse(text: str, source: str) -> dict[str, Any] | None:
    """The ``[tool.clabe]`` table in the ``pyproject.toml`` text of ``source``, if there is one."""
    try:
        document = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ProjectError(f"Cannot read {source}: {exc}") from exc
    table = document.get("tool", {}).get("clabe")
    if table is not None and not isinstance(table, dict):
        raise ProjectError(f"tool.clabe in {source} must be a table.")
    return table


def read_project(root: Path) -> ProjectConfig:
    """The ``[tool.clabe]`` table of the repository at ``root``; the defaults when there is none.

    Raises:
        ProjectError: The file cannot be read, or a value cannot be used.
    """
    return _validated(_table(root), str(root / "pyproject.toml"))


def parse_project(text: str, source: str) -> ProjectConfig:
    """`read_project`, from the text of a ``pyproject.toml``; ``source`` names it in errors."""
    return _validated(_parse(text, source), source)


def _validated(table: dict[str, Any] | None, source: str) -> ProjectConfig:
    """The table of ``source`` as a `ProjectConfig`."""
    table = table or {}
    if unknown := sorted(set(table) - set(ProjectConfig.model_fields)):
        logger.warning("Unknown tool.clabe keys in %s: %s", source, ", ".join(unknown))
    try:
        return ProjectConfig.model_validate(table)
    except ValidationError as exc:
        problems = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
        raise ProjectError(f"[tool.clabe] in {source}: {problems}") from exc


def find_root(start: Path | None = None) -> Path | None:
    """The nearest folder, from ``start`` (the working directory) upwards, whose ``pyproject.toml`` has a
    ``[tool.clabe]`` table; ``None`` when there is none."""
    folder = (start or Path.cwd()).resolve()
    return next((path for path in (folder, *folder.parents) if _table(path) is not None), None)
