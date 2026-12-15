"""The hub's session routes: browse the sessions it has seen, their timelines, archives and the reports about them."""

import datetime
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi import Path as FastApiPath
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel, Field

from ..daemon._sessions import RUN_ID_PATTERN
from ._fleet import Fleet
from ._report_api import DeleteResult, _file_text
from ._reports import ZipEntry, zip_entries
from ._sessions import (
    Problems,
    SessionActivity,
    SessionDetail,
    SessionPage,
    SessionSort,
    SessionStore,
    StoredSession,
)

logger = logging.getLogger(__name__)

_RunId = Annotated[str, FastApiPath(pattern=RUN_ID_PATTERN, description="The run's id")]
_TEXT = {200: {"content": {"text/plain": {}}, "description": "The file's text (UTF-8)"}}
_ZIP = {200: {"content": {"application/zip": {}}, "description": "The session's archive"}}


class SessionUsage(BaseModel):
    """How much the stored sessions take, and the limits they are kept within."""

    sessions: int
    bytes: int
    retention_days: float | None = Field(description="Sessions last seen longer ago are deleted (unset: kept)")
    max_bytes: int | None = Field(description="Beyond this, the oldest sessions are deleted (unset: no limit)")


class SessionDeleteBody(BaseModel):
    """Sessions to delete."""

    ids: list[str] = Field(description="Their run ids")


def session_routes(api: APIRouter, fleet: Fleet) -> None:
    """Adds the session routes to the hub's API (they answer 503 when the hub keeps no sessions)."""

    def store() -> SessionStore:
        """The hub's session store; 503 without one."""
        if fleet.sessions is None:
            raise HTTPException(status_code=503, detail="This hub does not keep sessions.")
        return fleet.sessions

    def with_reports(sessions: list[StoredSession]) -> list[StoredSession]:
        """``sessions`` with how many reports are stored about each."""
        if fleet.reports is None:
            return sessions
        counts = fleet.reports.counts_by_run([s.run_id for s in sessions])
        return [s.model_copy(update={"reports": counts.get(s.run_id, 0)}) for s in sessions]

    def archive(run_id: str) -> Path:
        """The archive of a stored session; 404 if it has none."""
        found = store().get(run_id)
        path = store().zip_path(run_id)
        if found is None or not found.archived or not path.is_file():
            raise HTTPException(status_code=404, detail=f"No archive of session {run_id}.")
        return path

    @api.get("/sessions", response_model=SessionPage)
    def sessions(
        rig: Annotated[str | None, Query(description="Only on this rig")] = None,
        experiment: Annotated[str | None, Query(description="Only of this experiment (empty: without one)")] = None,
        subject: Annotated[str | None, Query(description="Only of this subject")] = None,
        status: Annotated[str | None, Query(description="Only with this status")] = None,
        step: Annotated[str | None, Query(description="Only those last at this step (empty: without one)")] = None,
        problems: Annotated[
            bool, Query(description="Only those that did not complete (as in /sessions/problems)")
        ] = False,
        since: Annotated[datetime.datetime | None, Query(description="Only last seen at or after")] = None,
        until: Annotated[datetime.datetime | None, Query(description="Only last seen before")] = None,
        q: Annotated[str | None, Query(description="Text found (any case) in its run id, rig, names")] = None,
        sort: SessionSort = "last_seen_at",
        order: Literal["asc", "desc"] = "desc",
        limit: Annotated[int, Query(ge=1, le=1000)] = 100,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> SessionPage:
        """The sessions the hub has seen matching the filters, sorted, a page at a time (``total`` counts every
        match)."""
        page = store().query(
            rig=rig,
            experiment=experiment,
            subject=subject,
            status=status,
            step=step,
            problems=problems,
            since=since,
            until=until,
            q=q,
            sort=sort,
            order=order,
            limit=limit,
            offset=offset,
        )
        return page.model_copy(update={"items": with_reports(page.items)})

    @api.get("/sessions/usage", response_model=SessionUsage)
    def usage() -> SessionUsage:
        """How much the stored sessions take, and the limits they are kept within."""
        gb = fleet.settings.session_max_gb
        return SessionUsage(
            sessions=store().query(limit=1).total,
            bytes=store().total_bytes(),
            retention_days=fleet.settings.session_retention_days,
            max_bytes=int(gb * 1024**3) if gb is not None else None,
        )

    _insight_routes(api, store)

    @api.get("/sessions/{run_id}", response_model=SessionDetail)
    def session(run_id: _RunId) -> SessionDetail:
        """One session, with what the hub saw of it (its timeline)."""
        found = store().detail(run_id)
        if found is None:
            raise HTTPException(status_code=404, detail=f"No session {run_id}.")
        return found.model_copy(update={"reports": with_reports([found])[0].reports})

    @api.delete("/sessions/{run_id}", status_code=204)
    def delete(run_id: _RunId) -> None:
        """Deletes a session (its row, timeline and archive)."""
        if not store().delete([run_id]):
            raise HTTPException(status_code=404, detail=f"No session {run_id}.")
        logger.info("Deleted session %s", run_id)

    @api.post("/sessions/delete", response_model=DeleteResult)
    def delete_many(body: SessionDeleteBody) -> DeleteResult:
        """Deletes several sessions; unknown ids are skipped."""
        deleted = store().delete(body.ids)
        logger.info("Deleted %s session(s)", deleted)
        return DeleteResult(deleted=deleted)

    _archive_routes(api, store, archive)


def _archive_routes(api: APIRouter, store: Callable[[], SessionStore], archive: Callable[[str], Path]) -> None:
    """The routes downloading a stored session's archive and reading its files."""

    @api.get("/sessions/{run_id}/zip", response_class=FileResponse, responses=_ZIP)
    def download(run_id: _RunId) -> FileResponse:
        """A session's archive, as collected."""
        found = store().get(run_id)
        name = f"session-{found.rig_id}-{run_id}.zip" if found and found.rig_id else f"session-{run_id}.zip"
        return FileResponse(archive(run_id), media_type="application/zip", filename=name)

    @api.get("/sessions/{run_id}/files", response_model=list[ZipEntry])
    def files(run_id: _RunId) -> list[ZipEntry]:
        """The files of a session's archive."""
        return zip_entries(archive(run_id))

    @api.get("/sessions/{run_id}/files/{path:path}", response_class=PlainTextResponse, responses=_TEXT)
    def file(run_id: _RunId, path: str) -> PlainTextResponse:
        """A file of a session's archive, as text; 413 beyond 20 MB."""
        return _file_text(archive(run_id), path)


def _aware(value: datetime.datetime) -> datetime.datetime:
    """``value`` in UTC (a time without an offset is taken as UTC)."""
    return (value if value.tzinfo else value.replace(tzinfo=datetime.UTC)).astimezone(datetime.UTC)


def _insight_routes(api: APIRouter, store: Callable[[], SessionStore]) -> None:
    """The routes looking across sessions: the fleet's activity in time, and what went wrong."""

    @api.get("/sessions/activity", response_model=list[SessionActivity])
    def activity(
        since: Annotated[datetime.datetime, Query(description="From when")],
        until: Annotated[datetime.datetime | None, Query(description="Until when (now when omitted)")] = None,
    ) -> list[SessionActivity]:
        """The sessions that went on in a window, by rig: when each started and stopped, and the stretches it spent
        running, waiting on a prompt, closing or offline (for a timeline of the fleet)."""
        since, end = _aware(since), _aware(until or datetime.datetime.now(datetime.UTC))
        if end - since > datetime.timedelta(days=31):
            raise HTTPException(status_code=422, detail="Ask for at most 31 days at a time.")
        return store().activity(since, end)

    @api.get("/sessions/problems", response_model=Problems)
    def problems(
        since: Annotated[datetime.datetime | None, Query(description="From when (a week ago when omitted)")] = None,
    ) -> Problems:
        """The sessions that did not complete, grouped by rig, experiment and the step they stopped at (where it
        repeats shows first), and the rigs whose latest sessions all did not complete."""
        return store().problems(since or datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=7))
