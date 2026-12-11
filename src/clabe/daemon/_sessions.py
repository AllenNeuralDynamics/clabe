"""Session archives: every run that ends on this machine is zipped (its records, not its artifacts) and kept until
the hub collects it (and then deletes it here), like an issue report.

The daemon archives a run once its process is gone, however it ended (completed, aborted, failed, stopped, or
crashed), so the hub keeps a record of every session. ``archive.json`` in the zip says how the process ended;
``session.json`` (written by the run when it stops being served) says what the session was about.
"""

import datetime
import json
import logging
import os
import re
import socket
import zipfile
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from ..reports import make_bundle

logger = logging.getLogger(__name__)

#: The summary inside every session archive.
ARCHIVE_FILE = "archive.json"
#: What a run id may look like (`Run.id` is 12 hex digits; a caller may pick its own): no path can escape its folder.
RUN_ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
#: How much the archives waiting on this machine may take before the oldest are deleted (the hub may be away).
DEFAULT_MAX_BYTES = 2 * 1024**3

#: How the run's process ended, as far as this machine can tell.
Ending = Literal["completed", "aborted", "failed", "stopped", "crashed"]


class ArchiveInfo(BaseModel):
    """How a session ended on this machine. Stored as ``archive.json`` in its zip."""

    run_id: str = Field(description="The run's id (its run.json)")
    archived_at: datetime.datetime
    hostname: str
    clabe_version: str
    repository: str | None = Field(default=None, description="The experiment repository's name")
    experiment: str | None = None
    origin: Literal["daemon", "terminal"] = Field(
        default="daemon", description="Launched by the daemon, or started from a terminal and announced"
    )
    started_at: datetime.datetime | None = None
    ended_at: datetime.datetime | None = Field(default=None, description="When the run recorded its outcome")
    status: Ending = Field(description="How it ended: the run's outcome, or stopped/crashed if it recorded none")
    reason: str | None = None
    exit_code: int | None = Field(default=None, description="The process' exit code, when known")


def sessions_dir() -> Path:
    """Where this machine keeps session archives until the hub collects them (``%LOCALAPPDATA%\\clabe\\sessions``)."""
    base = os.environ.get("LOCALAPPDATA")
    return (Path(base) / "clabe" if base else Path.home() / ".clabe") / "sessions"


def _outcome(record_dir: Path) -> tuple[str | None, dict]:
    """The run id and the manifest (``run.json``) of a record directory; ``(None, {})`` without one."""
    try:
        manifest = json.loads((record_dir / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, {}
    run_id = manifest.get("run_id")
    return (run_id if isinstance(run_id, str) else None), manifest


def archive_session(
    record_dir: Path,
    *,
    repository: str | None,
    experiment: str | None,
    exit_code: int | None,
    stopped: bool = False,
    origin: Literal["daemon", "terminal"] = "daemon",
    directory: Path | None = None,
    max_bytes: int | None = DEFAULT_MAX_BYTES,
) -> ArchiveInfo | None:
    """Zips a finished run's record directory as a session archive for the hub; None if it has no run to archive
    (no ``run.json``: the run ended before it started).

    Args:
        record_dir: The run's record directory.
        repository: The experiment repository's name.
        experiment: The experiment, as it was launched.
        exit_code: The process' exit code, when known.
        stopped: The daemon stopped the run (a run that recorded no outcome was then stopped, not crashed).
        origin: Launched by the daemon, or started from a terminal.
        directory: Where to keep it; by default `sessions_dir`.
        max_bytes: The oldest archives are deleted beyond this total (``None``: no limit).
    """
    from .. import __version__

    record_dir = Path(record_dir)
    run_id, manifest = _outcome(record_dir)
    if run_id is None or not re.fullmatch(RUN_ID_PATTERN, run_id):
        logger.info("No session to archive in %s (no run.json)", record_dir)
        return None
    outcome = manifest.get("outcome") or {}
    status = outcome.get("status")
    if status not in ("completed", "aborted", "failed"):
        status = "stopped" if stopped else "crashed"
    info = ArchiveInfo(
        run_id=run_id,
        archived_at=datetime.datetime.now(datetime.UTC),
        hostname=socket.gethostname(),
        clabe_version=__version__,
        repository=repository,
        experiment=experiment,
        origin=origin,
        started_at=manifest.get("started_at"),
        ended_at=outcome.get("finished_at"),
        status=status,
        reason=outcome.get("reason"),
        exit_code=exit_code if exit_code is not None else outcome.get("exit_code"),
    )
    target = directory or sessions_dir()
    target.mkdir(parents=True, exist_ok=True)
    extra: dict[str, bytes | str] = {ARCHIVE_FILE: info.model_dump_json(indent=2)}
    session = record_dir / "session.json"
    if session.is_file():
        extra["session.json"] = session.read_bytes()
    data = make_bundle(record_dir, extra=extra)
    partial = target / f"{run_id}.zip.partial"
    partial.write_bytes(data)
    partial.replace(target / f"{run_id}.zip")  # the hub never sees a half-written archive
    logger.info("Archived session %s (%s, %s bytes)", run_id, status, len(data))
    if max_bytes is not None:
        trim(max_bytes, target)
    return info


def trim(max_bytes: int, directory: Path | None = None) -> int:
    """Deletes the oldest archives until they take at most ``max_bytes``; returns how many were deleted."""
    target = directory or sessions_dir()
    zips = sorted(target.glob("*.zip"), key=lambda p: p.stat().st_mtime) if target.is_dir() else []
    total = sum(p.stat().st_size for p in zips)
    deleted = 0
    for path in zips:
        if total <= max_bytes:
            break
        size = path.stat().st_size
        path.unlink(missing_ok=True)
        total -= size
        deleted += 1
    if deleted:
        logger.warning("Deleted %s session archive(s) the hub had not collected: over %s bytes", deleted, max_bytes)
    return deleted


def list_sessions(directory: Path | None = None) -> list[ArchiveInfo]:
    """The archives waiting on this machine for the hub, oldest first."""
    target = directory or sessions_dir()
    found = []
    for path in sorted(target.glob("*.zip")) if target.is_dir() else []:
        try:
            found.append(read_archive_info(path))
        except ValueError:
            continue
    return sorted(found, key=lambda a: a.archived_at)


def count_sessions(directory: Path | None = None) -> int:
    """How many archives wait on this machine (their zips, without opening them)."""
    target = directory or sessions_dir()
    return sum(1 for _ in target.glob("*.zip")) if target.is_dir() else 0


def session_path(run_id: str, directory: Path | None = None) -> Path:
    """The archive of run ``run_id`` on this machine (it may not exist).

    Raises:
        ValueError: ``run_id`` is not a run id.
    """
    if not re.fullmatch(RUN_ID_PATTERN, run_id):
        raise ValueError(f"Not a run id: {run_id!r}")
    return (directory or sessions_dir()) / f"{run_id}.zip"


def delete_session(run_id: str, directory: Path | None = None) -> bool:
    """Deletes the archive of run ``run_id`` from this machine; False if there was none."""
    try:
        session_path(run_id, directory).unlink()
    except FileNotFoundError:
        return False
    return True


def read_archive_info(data: bytes | Path) -> ArchiveInfo:
    """The `ArchiveInfo` of a session archive (its bytes or its path).

    Raises:
        ValueError: Not a zip, or no valid ``archive.json`` in it.
    """
    import io

    try:
        with zipfile.ZipFile(io.BytesIO(data) if isinstance(data, bytes) else data) as archive:
            return ArchiveInfo.model_validate_json(archive.read(ARCHIVE_FILE))
    except (KeyError, OSError, zipfile.BadZipFile) as exc:
        raise ValueError(f"Not a session archive: {exc}") from exc
