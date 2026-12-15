"""The sessions the hub has seen: what it saw while polling (a timeline of each run's states) and the archive each rig
sends once a run has ended (see `clabe.daemon._sessions`).

Everything is kept under ``<data_dir>/sessions/``: ``<run_id>.zip`` (the archive, as collected) and
``<run_id>.json`` (the session's row and timeline, rewritten as they change). The rows in ``hub.db`` are an index of
these files: a hub that finds files its database does not know (e.g. after its database was lost, or the files were
copied from another hub) ingests them again when it starts (`SessionStore.reindex`).
"""

import datetime
import itertools
import json
import logging
import re
import sqlite3
import threading
import zipfile
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from ..daemon._sessions import RUN_ID_PATTERN, ArchiveInfo, read_archive_info
from ..server._models import SessionInfo

logger = logging.getLogger(__name__)

#: Columns the sessions can be sorted by.
SessionSort = Literal[
    "last_seen_at",
    "started_at",
    "finished_at",
    "rig_id",
    "experiment",
    "subject",
    "session_id",
    "status",
    "size",
]

_TEXT = "TEXT"
_INT = "INTEGER"
#: The session table's columns (``run_id`` is its key).
_SCHEMA: dict[str, str] = {
    "rig_id": _TEXT,
    "hostname": _TEXT,
    "repository": _TEXT,
    "experiment": _TEXT,
    "subject": _TEXT,
    "session_id": _TEXT,
    "experimenter": _TEXT,
    "commit": _TEXT,
    "clabe_version": _TEXT,
    "status": _TEXT,
    "reason": _TEXT,
    "current_step": _TEXT,
    "steps_done": _INT,
    "steps_total": _INT,
    "started_at": _TEXT,
    "finished_at": _TEXT,
    "first_seen_at": _TEXT,
    "last_seen_at": _TEXT,
    "closed_by": _TEXT,
    "exit_code": _INT,
    "origin": _TEXT,
    "archived": _INT,
    "received_at": _TEXT,
    "size": _INT,
}
_SEARCHED = ["run_id", "rig_id", "hostname", "repository", "experiment", "subject", "session_id", "experimenter"]


class StoredSession(BaseModel):
    """A session the hub has seen: what it was about, how far it got, and how it ended."""

    run_id: str
    rig_id: str | None = None
    hostname: str | None = None
    repository: str | None = None
    experiment: str | None = None
    subject: str | None = None
    session_id: str | None = None
    experimenter: list[str] = Field(default_factory=list)
    commit: str | None = None
    clabe_version: str | None = None
    status: str = Field(
        default="running",
        description="running, completed, aborted or failed as the run reported it; stopped or crashed when it "
        "ended without an outcome; ended when its process is gone before the hub saw how it ended (and it did not "
        "exit with 0) and its archive has not arrived",
    )
    reason: str | None = Field(default=None, description="Why it ended, when it did not complete")
    current_step: str | None = Field(default=None, description="The step it was on when last seen")
    steps_done: int | None = None
    steps_total: int | None = None
    started_at: datetime.datetime | None = None
    finished_at: datetime.datetime | None = None
    first_seen_at: datetime.datetime | None = Field(default=None, description="When the hub first saw it")
    last_seen_at: datetime.datetime | None = Field(default=None, description="When the hub last saw it")
    closed_by: str | None = Field(default=None, description="Who closed its closing screen, when it was closed")
    exit_code: int | None = None
    origin: str | None = Field(default=None, description="daemon (launched by it) or terminal")
    archived: bool = Field(default=False, description="Whether its archive (the run's records) is stored")
    received_at: datetime.datetime | None = Field(default=None, description="When its archive was collected")
    size: int = Field(default=0, description="Size of its archive, in bytes")
    reports: int = Field(default=0, description="Issue reports filed about it")


class TimelineEntry(BaseModel):
    """A change the hub saw in a session (or in its rig) while polling."""

    ts: datetime.datetime
    state: str = Field(
        description="running, waiting, closing, closed, completed, aborted, failed (the run); ended (its process is "
        "gone), offline or online (its rig); archived"
    )
    step: str | None = None
    detail: str | None = None


class SessionPage(BaseModel):
    """A page of sessions, and how many match in all."""

    total: int
    items: list[StoredSession]
    counts: dict[str, int] = Field(
        default_factory=dict, description="How many match every filter but the status, by status"
    )


#: The statuses of a session that did not go well (or whose end the hub could not tell).
PROBLEM_STATUSES = ("failed", "aborted", "crashed", "stopped", "ended")
#: The timeline states that last until the next entry (the others mark a moment).
_SPANS = ("running", "waiting", "closing", "closed", "offline")


class ActivitySegment(BaseModel):
    """A stretch of a session in one state, as the hub saw it."""

    state: str = Field(description="running, waiting, closing, closed or offline")
    start: datetime.datetime
    end: datetime.datetime
    step: str | None = None
    detail: str | None = None


class SessionActivity(BaseModel):
    """A session laid out in time: when it started and stopped, and the stretches it spent in each state."""

    run_id: str
    rig_id: str | None = None
    experiment: str | None = None
    subject: str | None = None
    status: str
    start: datetime.datetime
    end: datetime.datetime = Field(description="When it finished, else when the hub last saw it")
    live: bool = Field(description="Still running: seen in the last minute")
    segments: list[ActivitySegment] = Field(default_factory=list)


class ProblemGroup(BaseModel):
    """Sessions that did not go well on one rig, in one experiment, stopped at one step."""

    rig_id: str | None = None
    experiment: str | None = None
    step: str | None = None
    count: int
    statuses: dict[str, int] = Field(description="How many ended each way")
    reasons: list[str] = Field(default_factory=list, description="Why they ended, when known (distinct, latest first)")
    last_seen_at: datetime.datetime | None = None
    run_ids: list[str] = Field(description="Their run ids, latest first (at most 20)")


class RigStreak(BaseModel):
    """A rig whose latest sessions all went wrong."""

    rig_id: str
    in_a_row: int = Field(description="How many of its latest sessions did not complete, one after the other")
    last_completed_at: datetime.datetime | None = Field(description="When its last completed session was last seen")


class Problems(BaseModel):
    """What went wrong since a moment: grouped where it repeats, and the rigs whose latest sessions all failed."""

    since: datetime.datetime
    groups: list[ProblemGroup]
    streaks: list[RigStreak]


class SessionDetail(StoredSession):
    """A session with its timeline."""

    timeline: list[TimelineEntry] = Field(default_factory=list)


class Snapshot(BaseModel):
    """What one poll saw of a rig's run."""

    run_id: str
    state: str
    step: str | None = None
    detail: str | None = None
    closed_by: str | None = None
    session: SessionInfo | None = None
    repository: str | None = None
    experiment: str | None = None


def _quote(column: str) -> str:
    """``column`` as an SQL identifier (``commit`` is a keyword)."""
    return f'"{column}"'


def _utc(value: datetime.datetime | None) -> str | None:
    """``value`` as sortable ISO text in UTC (a naive time is taken as UTC)."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=datetime.UTC)
    return value.astimezone(datetime.UTC).isoformat()


def _now() -> datetime.datetime:
    """The current time, in UTC."""
    return datetime.datetime.now(datetime.UTC)


class SessionStore:
    """The hub's sessions: rows and timelines in SQLite, archives and their sidecars on disk. Thread-safe."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.files = self.data_dir / "sessions"
        self.files.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.data_dir / "hub.db", check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._last: dict[str, tuple[str, str | None, str | None]] = {}  # run → its latest timeline entry
        columns = ", ".join(f"{_quote(c)} {t}" for c, t in _SCHEMA.items())
        with self._lock, self._db:
            self._db.execute(f"CREATE TABLE IF NOT EXISTS sessions (run_id TEXT PRIMARY KEY, {columns})")
            for column in ("rig_id", "experiment", "subject", "status", "last_seen_at", "started_at"):
                self._db.execute(f"CREATE INDEX IF NOT EXISTS sessions_{column} ON sessions ({_quote(column)})")
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS session_timeline (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT "
                "NULL, ts TEXT NOT NULL, state TEXT NOT NULL, step TEXT, detail TEXT)"
            )
            self._db.execute("CREATE INDEX IF NOT EXISTS session_timeline_run ON session_timeline (run_id, id)")

    def close(self) -> None:
        """Closes the database."""
        with self._lock:
            self._db.close()

    # --- what the hub sees while polling -------------------------------------------------------------------------

    def observe(self, rig_id: str, snapshot: Snapshot) -> None:
        """Records what a poll saw of a rig's run: its row is created or updated, and its timeline grows when its
        state, step or detail changed."""
        if not re.fullmatch(RUN_ID_PATTERN, snapshot.run_id):
            return
        now = _now()
        values: dict[str, Any] = {"rig_id": rig_id, "last_seen_at": _utc(now)}
        info = snapshot.session
        if info is not None:
            values |= {
                "hostname": info.hostname,
                "repository": info.repository,
                "experiment": info.experiment,
                "subject": info.subject,
                "session_id": info.session_id,
                "experimenter": json.dumps(info.experimenter) if info.experimenter else None,
                "commit": info.commit,
                "clabe_version": info.clabe_version,
                "reason": info.reason,
                "steps_done": info.steps_done,
                "steps_total": info.steps_total,
                "started_at": _utc(info.started_at),
                "finished_at": _utc(info.finished_at),
                "status": info.status,
            }
        values |= {"repository": values.get("repository") or snapshot.repository}
        values |= {"experiment": values.get("experiment") or snapshot.experiment}
        values["current_step"] = snapshot.step
        if snapshot.closed_by:
            values["closed_by"] = snapshot.closed_by
        with self._lock:
            row = self._row(snapshot.run_id)
            if row is not None and row["archived"]:
                values.pop("status", None)  # the archive says how it ended
            self._upsert(snapshot.run_id, values, first_seen=_utc(now))
            changed = self._add_entry(snapshot.run_id, now, snapshot.state, snapshot.step, snapshot.detail)
        if changed or row is None:
            self._write_sidecar(snapshot.run_id)

    def mark(self, run_id: str, state: str, detail: str | None = None, *, exit_code: int | None = None) -> None:
        """Adds an entry to a known session's timeline (its process ended, its rig went offline or came back).

        A session whose process ended before a poll saw its outcome is ``completed`` when it exited with 0 (the
        launcher's code for a completed run), else ``ended``, until its archive arrives and says how it ended.
        """
        with self._lock:
            row = self._row(run_id)
            if row is None:
                return
            now = _now()
            if not self._add_entry(run_id, now, state, row["current_step"], detail):
                return
            if state == "ended" and not row["archived"]:
                values: dict[str, Any] = {"exit_code": exit_code}
                if row["status"] == "running":
                    values["status"] = "completed" if exit_code == 0 else "ended"
                self._upsert(run_id, values)
        self._write_sidecar(run_id)

    def _add_entry(self, run_id: str, ts: datetime.datetime, state: str, step: str | None, detail: str | None) -> bool:
        """Appends a timeline entry unless it repeats the latest one; whether it did."""
        key = (state, step, detail)
        if run_id not in self._last:
            latest = self._db.execute(
                "SELECT state, step, detail FROM session_timeline WHERE run_id = ? ORDER BY id DESC LIMIT 1", (run_id,)
            ).fetchone()
            if latest is not None:
                self._last[run_id] = (latest["state"], latest["step"], latest["detail"])
        if self._last.get(run_id) == key:
            return False
        with self._db:
            self._db.execute(
                "INSERT INTO session_timeline (run_id, ts, state, step, detail) VALUES (?, ?, ?, ?, ?)",
                (run_id, _utc(ts), state, step, detail),
            )
        self._last[run_id] = key
        return True

    def _upsert(self, run_id: str, values: dict[str, Any], *, first_seen: str | None = None) -> None:
        """Creates the session's row (with ``first_seen``), or updates the columns given (a ``None`` leaves a column
        as it is)."""
        values = {k: v for k, v in values.items() if v is not None}
        exists = self._db.execute("SELECT 1 FROM sessions WHERE run_id = ?", (run_id,)).fetchone() is not None
        with self._db:
            if not exists:
                row = {"first_seen_at": first_seen or _utc(_now()), "status": "running", "archived": 0, "size": 0}
                row |= values
                names = ", ".join(map(_quote, ["run_id", *row]))
                self._db.execute(
                    f"INSERT INTO sessions ({names}) VALUES ({', '.join('?' * (len(row) + 1))})",
                    [run_id, *row.values()],
                )
            elif values:
                assignments = ", ".join(f"{_quote(c)} = ?" for c in values)
                self._db.execute(f"UPDATE sessions SET {assignments} WHERE run_id = ?", [*values.values(), run_id])

    # --- archives ------------------------------------------------------------------------------------------------

    def has_archive(self, run_id: str) -> bool:
        """Whether the archive of run ``run_id`` is stored."""
        with self._lock:
            row = self._row(run_id)
        return row is not None and bool(row["archived"])

    def add_archive(self, rig_id: str, data: bytes) -> StoredSession | None:
        """Stores a session's archive (its run id is that of its ``archive.json``); None if it was stored already.

        Raises:
            ValueError: Not a session archive.
        """
        info = read_archive_info(data)
        if not re.fullmatch(RUN_ID_PATTERN, info.run_id):
            raise ValueError(f"Not a run id: {info.run_id!r}")
        if self.has_archive(info.run_id):
            return None
        path = self.zip_path(info.run_id)
        partial = path.with_suffix(".zip.partial")
        partial.write_bytes(data)
        partial.replace(path)
        with self._lock:
            self._ingest_archive(
                info.run_id,
                rig_id,
                info,
                _session_of(path),
                size=len(data),
                received_at=_now(),
                closed_by=_closed_by(path),
            )
            self._add_entry(info.run_id, _now(), "archived", None, f"{info.status} ({len(data)} bytes)")
        self._write_sidecar(info.run_id)
        return self.get(info.run_id)

    def _ingest_archive(
        self,
        run_id: str,
        rig_id: str | None,
        info: ArchiveInfo,
        session: SessionInfo | None,
        *,
        size: int,
        received_at: datetime.datetime,
        closed_by: str | None = None,
    ) -> None:
        """Fills the session's row from its archive (what the archive says wins over what polls saw)."""
        values: dict[str, Any] = {
            "rig_id": rig_id,
            "hostname": info.hostname,
            "repository": info.repository,
            "experiment": info.experiment,
            "status": info.status,
            "reason": info.reason,
            "started_at": _utc(info.started_at),
            "finished_at": _utc(info.ended_at),
            "exit_code": info.exit_code,
            "origin": info.origin,
            "archived": 1,
            "received_at": _utc(received_at),
            "size": size,
            "closed_by": closed_by,
        }
        if session is not None:
            values |= {
                "experiment": session.experiment or info.experiment,
                "subject": session.subject,
                "session_id": session.session_id,
                "experimenter": json.dumps(session.experimenter) if session.experimenter else None,
                "commit": session.commit,
                "clabe_version": session.clabe_version,
                "steps_done": session.steps_done,
                "steps_total": session.steps_total,
                "current_step": session.current_step,
                "started_at": _utc(session.started_at) or values["started_at"],
                "finished_at": _utc(session.finished_at) or values["finished_at"],
            }
        self._upsert(run_id, values, first_seen=_utc(info.started_at) or _utc(received_at))
        if self._row(run_id)["last_seen_at"] is None:
            self._upsert(run_id, {"last_seen_at": _utc(info.ended_at or info.archived_at)})

    def zip_path(self, run_id: str) -> Path:
        """Where the archive of run ``run_id`` is (or would be)."""
        return self.files / f"{run_id}.zip"

    def _sidecar(self, run_id: str) -> Path:
        """Where the sidecar of run ``run_id`` (its row and timeline, as JSON) is (or would be)."""
        return self.files / f"{run_id}.json"

    def _write_sidecar(self, run_id: str) -> None:
        """Rewrites the session's sidecar (its row and timeline), from which it can be ingested again."""
        detail = self.detail(run_id)
        if detail is None:
            return
        path = self._sidecar(run_id)
        partial = path.with_suffix(".json.partial")
        try:
            partial.write_text(detail.model_dump_json(exclude={"reports"}), encoding="utf-8")
            partial.replace(path)
        except OSError:
            logger.warning("Could not write the sidecar of session %s", run_id, exc_info=True)

    def reindex(self) -> int:
        """Ingests the sessions whose files are in ``sessions/`` but not in the database (from their sidecar, else
        their archive); returns how many."""
        with self._lock:
            known = {r["run_id"] for r in self._db.execute("SELECT run_id FROM sessions").fetchall()}
        ingested = 0
        candidates = {p.stem for p in self.files.glob("*.json")} | {p.stem for p in self.files.glob("*.zip")}
        for run_id in sorted(candidates - known):
            if not re.fullmatch(RUN_ID_PATTERN, run_id):
                continue
            try:
                ingested += self._reingest(run_id)
            except (OSError, ValueError, ValidationError, sqlite3.Error) as exc:
                logger.warning("Could not ingest session %s again: %s", run_id, exc)
        if ingested:
            logger.info("Ingested %s session(s) from %s", ingested, self.files)
        return ingested

    def _reingest(self, run_id: str) -> bool:
        """Ingests one session from its files; whether it could."""
        sidecar, archive = self._sidecar(run_id), self.zip_path(run_id)
        detail = SessionDetail.model_validate_json(sidecar.read_text(encoding="utf-8")) if sidecar.is_file() else None
        with self._lock:
            if detail is not None:
                values = detail.model_dump(mode="json", exclude={"run_id", "timeline", "reports"})
                values["experimenter"] = json.dumps(detail.experimenter) if detail.experimenter else None
                values["archived"] = int(archive.is_file())
                values["size"] = archive.stat().st_size if archive.is_file() else 0
                self._upsert(run_id, values)
                with self._db:
                    self._db.executemany(
                        "INSERT INTO session_timeline (run_id, ts, state, step, detail) VALUES (?, ?, ?, ?, ?)",
                        [(run_id, _utc(e.ts), e.state, e.step, e.detail) for e in detail.timeline],
                    )
                return True
            if not archive.is_file():
                return False
            info = read_archive_info(archive)
            received = datetime.datetime.fromtimestamp(archive.stat().st_mtime, datetime.UTC)
            self._ingest_archive(run_id, None, info, _session_of(archive), size=archive.stat().st_size,
                                 received_at=received, closed_by=_closed_by(archive))  # fmt: skip
        self._write_sidecar(run_id)
        return True

    # --- reading -------------------------------------------------------------------------------------------------

    def _row(self, run_id: str) -> sqlite3.Row | None:
        """The table row of session ``run_id``, if known (the caller holds the lock)."""
        return self._db.execute("SELECT * FROM sessions WHERE run_id = ?", (run_id,)).fetchone()

    def get(self, run_id: str) -> StoredSession | None:
        """Session ``run_id``, if known."""
        with self._lock:
            row = self._row(run_id)
        return _session(row) if row is not None else None

    def timeline(self, run_id: str) -> list[TimelineEntry]:
        """What the hub saw of session ``run_id``, oldest first."""
        with self._lock:
            rows = self._db.execute(
                "SELECT ts, state, step, detail FROM session_timeline WHERE run_id = ? ORDER BY id", (run_id,)
            ).fetchall()
        return [TimelineEntry.model_validate(dict(r)) for r in rows]

    def detail(self, run_id: str) -> SessionDetail | None:
        """Session ``run_id`` with its timeline, if known."""
        found = self.get(run_id)
        if found is None:
            return None
        return SessionDetail(**found.model_dump(), timeline=self.timeline(run_id))

    def query(
        self,
        *,
        rig: str | None = None,
        experiment: str | None = None,
        subject: str | None = None,
        status: str | None = None,
        step: str | None = None,
        problems: bool = False,
        since: datetime.datetime | None = None,
        until: datetime.datetime | None = None,
        q: str | None = None,
        sort: SessionSort = "last_seen_at",
        order: Literal["asc", "desc"] = "desc",
        limit: int = 100,
        offset: int = 0,
    ) -> SessionPage:
        """The sessions matching every filter given (``since``/``until`` bound when they were last seen; ``step`` is
        the step it was at last; an empty ``experiment`` or ``step`` matches those without one; ``problems`` keeps
        those that did not complete), sorted, a page at a time."""
        where, args = [], []
        if problems:
            where.append(f"status IN ({', '.join('?' * len(PROBLEM_STATUSES))})")
            args += PROBLEM_STATUSES
        for column, value in (
            ("rig_id", rig),
            ("experiment", experiment),
            ("subject", subject),
            ("current_step", step),
        ):
            if value is None:
                continue
            if value == "" and column in ("experiment", "current_step"):  # not known, as in a problem group
                where.append(f"{_quote(column)} IS NULL")
            else:
                where.append(f"{_quote(column)} = ?")
                args.append(value)
        if since is not None:
            where.append("last_seen_at >= ?")
            args.append(_utc(since))
        if until is not None:
            where.append("last_seen_at < ?")
            args.append(_utc(until))
        if q:
            pattern = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            where.append("(" + " OR ".join(f"{_quote(c)} LIKE ? ESCAPE '\\'" for c in _SEARCHED) + ")")
            args += [pattern] * len(_SEARCHED)
        unfiltered = f" WHERE {' AND '.join(where)}" if where else ""  # but by status: the counts by status
        unfiltered_args = list(args)
        if status is not None:
            where.append("status = ?")
            args.append(status)
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        if sort not in SessionSort.__args__:  # type: ignore[attr-defined]
            raise ValueError(f"Cannot sort by {sort!r}")
        direction = "ASC" if order == "asc" else "DESC"
        with self._lock:
            total = self._db.execute(f"SELECT COUNT(*) FROM sessions{clause}", args).fetchone()[0]
            counts = {
                r[0]: r[1]
                for r in self._db.execute(
                    f"SELECT status, COUNT(*) FROM sessions{unfiltered} GROUP BY status", unfiltered_args
                )
            }
            rows = self._db.execute(
                f"SELECT * FROM sessions{clause} ORDER BY {_quote(sort)} {direction}, run_id {direction} "
                "LIMIT ? OFFSET ?",
                [*args, limit, offset],
            ).fetchall()
        return SessionPage(total=total, items=[_session(r) for r in rows], counts=counts)

    def activity(self, since: datetime.datetime, until: datetime.datetime) -> list[SessionActivity]:
        """The sessions that went on between ``since`` and ``until``, with the stretches each spent in each state,
        by rig then start."""
        start = "COALESCE(started_at, first_seen_at)"
        end = "COALESCE(finished_at, last_seen_at, first_seen_at)"
        with self._lock:
            rows = self._db.execute(
                f"SELECT run_id, rig_id, experiment, subject, status, {start} AS s, {end} AS e FROM sessions "
                f"WHERE {start} < ? AND {end} >= ? ORDER BY rig_id, s",
                (_utc(until), _utc(since)),
            ).fetchall()
            ids = [r["run_id"] for r in rows]
            entries: dict[str, list[sqlite3.Row]] = {i: [] for i in ids}
            for chunk in (ids[i : i + 500] for i in range(0, len(ids), 500)):
                marks = ", ".join("?" * len(chunk))
                for e in self._db.execute(
                    f"SELECT run_id, ts, state, step, detail FROM session_timeline WHERE run_id IN ({marks}) "
                    "ORDER BY id",
                    chunk,
                ):
                    entries[e["run_id"]].append(e)
        recent = _now() - datetime.timedelta(minutes=1)
        found = []
        for r in rows:
            began, ended = _parse(r["s"]), _parse(r["e"])
            if began is None or ended is None:
                continue
            live = r["status"] == "running" and ended >= recent
            if live:
                ended = _now()
            found.append(
                SessionActivity(
                    run_id=r["run_id"],
                    rig_id=r["rig_id"],
                    experiment=r["experiment"],
                    subject=r["subject"],
                    status=r["status"],
                    start=began,
                    end=max(began, ended),
                    live=live,
                    segments=_segments(entries[r["run_id"]], max(began, ended)),
                )
            )
        return found

    def problems(self, since: datetime.datetime) -> Problems:
        """The sessions last seen since ``since`` that did not complete, grouped by rig, experiment and the step they
        stopped at (most first), and the rigs whose latest two or more sessions all did not complete."""
        statuses = ", ".join("?" * len(PROBLEM_STATUSES))
        with self._lock:
            rows = self._db.execute(
                "SELECT run_id, rig_id, experiment, current_step, status, reason, last_seen_at FROM sessions "
                f"WHERE last_seen_at >= ? AND status IN ({statuses}) ORDER BY last_seen_at DESC",
                (_utc(since), *PROBLEM_STATUSES),
            ).fetchall()
            ended = self._db.execute(
                "SELECT rig_id, status, last_seen_at FROM sessions WHERE rig_id IS NOT NULL AND status != 'running' "
                "ORDER BY rig_id, last_seen_at DESC"
            ).fetchall()
        groups: dict[tuple, ProblemGroup] = {}
        for r in rows:
            key = (r["rig_id"], r["experiment"], r["current_step"])
            group = groups.get(key)
            if group is None:
                group = groups[key] = ProblemGroup(
                    rig_id=r["rig_id"], experiment=r["experiment"], step=r["current_step"], count=0, statuses={},
                    last_seen_at=_parse(r["last_seen_at"]), run_ids=[],
                )  # fmt: skip
            group.count += 1
            group.statuses[r["status"]] = group.statuses.get(r["status"], 0) + 1
            if r["reason"] and r["reason"] not in group.reasons and len(group.reasons) < 3:
                group.reasons.append(r["reason"])
            if len(group.run_ids) < 20:
                group.run_ids.append(r["run_id"])
        streaks: list[RigStreak] = []
        for rig_id, sessions in itertools.groupby(ended, key=lambda r: r["rig_id"]):
            in_a_row, last_completed = 0, None
            for r in sessions:
                if r["status"] not in PROBLEM_STATUSES:
                    last_completed = _parse(r["last_seen_at"]) if r["status"] == "completed" else None
                    break
                in_a_row += 1
            if in_a_row >= 2:
                streaks.append(RigStreak(rig_id=rig_id, in_a_row=in_a_row, last_completed_at=last_completed))
        return Problems(
            since=since,
            groups=sorted(groups.values(), key=lambda g: (-g.count, -(g.last_seen_at or since).timestamp())),
            streaks=sorted(streaks, key=lambda s: -s.in_a_row),
        )

    def total_bytes(self) -> int:
        """How much the stored archives take."""
        with self._lock:
            return int(self._db.execute("SELECT COALESCE(SUM(size), 0) FROM sessions").fetchone()[0])

    # --- deleting ------------------------------------------------------------------------------------------------

    def delete(self, run_ids: list[str]) -> int:
        """Deletes sessions (rows, timelines, archives and sidecars); returns how many there were."""
        deleted = 0
        for run_id in run_ids:
            if not re.fullmatch(RUN_ID_PATTERN, run_id):
                continue
            with self._lock, self._db:
                deleted += self._db.execute("DELETE FROM sessions WHERE run_id = ?", (run_id,)).rowcount
                self._db.execute("DELETE FROM session_timeline WHERE run_id = ?", (run_id,))
                self._last.pop(run_id, None)
            self.zip_path(run_id).unlink(missing_ok=True)
            self._sidecar(run_id).unlink(missing_ok=True)
        return deleted

    def purge(self, days: float | None, max_bytes: int | None, keep: set[str] | frozenset[str] = frozenset()) -> int:
        """Deletes the sessions last seen more than ``days`` days ago, then the oldest until the archives take at
        most ``max_bytes`` (sparing those still running); those in ``keep`` (e.g. reported on) are kept. Returns how
        many were deleted."""
        doomed: list[str] = []
        with self._lock:
            rows = self._db.execute(
                "SELECT run_id, last_seen_at, size, status FROM sessions ORDER BY last_seen_at ASC"
            ).fetchall()
        cutoff = _utc(_now() - datetime.timedelta(days=days)) if days is not None else None
        total = sum(r["size"] or 0 for r in rows)
        for r in rows:
            if r["run_id"] in keep:
                continue
            old = cutoff is not None and (r["last_seen_at"] or "") < cutoff
            over = max_bytes is not None and total > max_bytes and r["status"] != "running"
            if not (old or over):
                continue
            doomed.append(r["run_id"])
            total -= r["size"] or 0
        deleted = self.delete(doomed)
        if deleted:
            logger.info("Deleted %s old session(s) (kept %s days, at most %s bytes)", deleted, days, max_bytes)
        return deleted


def _session_of(path: Path) -> SessionInfo | None:
    """The ``session.json`` of an archive, if it has a valid one."""
    try:
        with zipfile.ZipFile(path) as archive:
            return SessionInfo.model_validate_json(archive.read("session.json"))
    except (KeyError, OSError, zipfile.BadZipFile, ValidationError):
        return None


def _closed_by(path: Path) -> str | None:
    """Who closed the session of an archive (its ``run_closed`` event), if it was closed."""
    closed_by = None
    try:
        with zipfile.ZipFile(path) as archive:
            lines = archive.read("events.jsonl").decode("utf-8", errors="replace").splitlines()
    except (KeyError, OSError, zipfile.BadZipFile):
        return None
    for line in lines:
        if '"run_closed"' not in line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "run_closed" and isinstance(event.get("closed_by"), str):
            closed_by = event["closed_by"]
    return closed_by


def _parse(value: str | None) -> datetime.datetime | None:
    """A time stored as ISO text, in UTC (None if missing or not a time)."""
    if not value:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=datetime.UTC)


def _segments(entries: list[sqlite3.Row], end: datetime.datetime) -> list[ActivitySegment]:
    """A session's timeline as stretches: each lasting state runs until the next entry, the last one until ``end``."""
    segments = []
    for entry, following in itertools.zip_longest(entries, entries[1:]):
        began = _parse(entry["ts"])
        if began is None or entry["state"] not in _SPANS:
            continue
        stop = _parse(following["ts"]) if following is not None else end
        if stop is None or stop <= began:
            continue
        segments.append(
            ActivitySegment(state=entry["state"], start=began, end=stop, step=entry["step"], detail=entry["detail"])
        )
    return segments


def _session(row: sqlite3.Row) -> StoredSession:
    """A table row as a session."""
    values = {k: row[k] for k in row.keys() if row[k] is not None}  # noqa: SIM118 -- sqlite3.Row
    values["experimenter"] = json.loads(values.get("experimenter") or "[]")
    values["archived"] = bool(values.get("archived"))
    return StoredSession.model_validate(values)
