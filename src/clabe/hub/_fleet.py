"""The fleet: rigs the hub follows, polled through their daemons' APIs."""

import asyncio
import datetime
import logging
import math
import re
import sqlite3
import time
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Literal
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, Field, SecretStr, field_validator
from pydantic_settings import SettingsConfigDict

from ..reports import REPORT_ID_PATTERN, read_report_info
from ..server._models import SessionInfo
from ..settings import EnvSettings
from ._computers import Directory
from ._registry import RIG_ID_PATTERN, Exclusion, Registry, RigConfig

if TYPE_CHECKING:
    from ._reports import ReportStore
    from ._sessions import SessionStore, Snapshot

logger = logging.getLogger(__name__)


class HubSettings(EnvSettings):
    """Settings of ``clabe hub run``, from environment variables without a prefix (the hub runs in its own container)
    or a ``.env`` file in the working directory (see ``docker/hub/.env.example``). Rigs are not listed here: each
    rig's daemon enrolls itself (its ``DAEMON_CLABE_HUBS``), and the hub keeps them in its database. A rig's daemon
    token is entered on the hub's page.

    ```bash
    TOKEN=...                             # the hub's own
    ```
    """

    __yml_section__: ClassVar[str | None] = "hub"
    __env_prefix__: ClassVar[str | None] = ""
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    host: str = Field(default="0.0.0.0", description="Interface to bind")
    port: int = Field(default=8080, description="Port of the hub")
    token: SecretStr | None = Field(default=None, description="Token required by the hub's API")
    poll_interval: float = Field(default=2.0, description="Seconds between polls of each rig")
    data_dir: Path = Field(
        default=Path("hub-data"), description="Where the hub keeps collected issue reports (hub.db and reports/)"
    )
    report_interval: float = Field(default=5.0, description="Seconds between collections of a rig's issue reports")
    report_retention_days: int | None = Field(
        default=None, description="Collected reports older than this many days are deleted; kept forever if unset"
    )
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = Field(default="INFO", description="What the hub logs")
    access_log: bool = Field(default=False, description="Also log every HTTP request")
    computers_url: str | None = Field(
        default="http://mpe-computers.corp.alleninstitute.org/v2.0",
        description="The computer directory naming each rig PC by its hostname (its comp_id and rig_id); empty: "
        "none, rigs are known by their hostnames",
    )
    computers_interval: float = Field(default=86400.0, description="Seconds between fetches of the computer directory")
    session_retention_days: float | None = Field(
        default=30, description="Sessions last seen more than this many days ago are deleted; kept forever if unset"
    )
    session_max_gb: float | None = Field(
        default=20, description="The oldest sessions are deleted once their archives take more (GB); no limit if unset"
    )


class EnrollBody(BaseModel):
    """What a rig's daemon sends to enroll: its name, and where the hub reaches it."""

    id: str = Field(description="The rig's name in the hub (its URLs: /rigs/<id>/)", pattern=RIG_ID_PATTERN)
    host: str = Field(description="Where the hub reaches the daemon: a hostname or an IP address", min_length=1)
    port: int = Field(description="The daemon's port", ge=1, le=65535)
    clabe_version: str | None = Field(default=None, description="The daemon's clabe")

    @field_validator("host")
    @classmethod
    def _plain_host(cls, value: str) -> str:
        """A host only: no scheme, port, path or credentials."""
        if not re.fullmatch(r"[A-Za-z0-9_.-]+|\[[0-9A-Fa-f:.]+\]", value):
            raise ValueError(f"Not a hostname or an IP address: {value!r}")
        return value


class Excluded(Exception):
    """A rig an exclusion keeps out."""

    def __init__(self, exclusion: Exclusion) -> None:
        super().__init__(
            f"Excluded by {exclusion.pattern!r}" + (f" ({exclusion.comment})" if exclusion.comment else "")
        )
        self.exclusion = exclusion


class Waiting(BaseModel):
    """A prompt a rig's run is waiting on."""

    prompt_id: str
    kind: str
    label: str
    step: str | None
    since: datetime.datetime


class RigStatus(BaseModel):
    """What the hub last saw of a rig."""

    id: str
    url: str
    reachable: bool = False
    error: str | None = None
    hostname: str | None = None
    comp_id: str | None = Field(default=None, description="The PC's id in the computer directory, if it lists it")
    rig_id: str | None = Field(default=None, description="The rig the PC belongs to, if the computer directory says")
    ip: str | None = Field(default=None, description="The rig's IPv4 address, as it reports it")
    clabe_version: str | None = None
    status: Literal["offline", "idle", "busy", "leased"] = "offline"
    leased_by: str | None = None
    experiment: str | None = None
    repository: str | None = None
    run_status: str | None = None
    current_step: str | None = None
    current_step_title: str | None = None
    header: str | None = None
    waiting: Waiting | None = None
    session: SessionInfo | None = Field(
        default=None, description="The run's session so far (subject, experimenter, session id, progress), when it runs"
    )
    seen_at: datetime.datetime | None = None
    reports_waiting: int = Field(default=0, description="Issue reports on the rig, not collected yet")
    sessions_waiting: int = Field(default=0, description="Archives of ended sessions on the rig, not collected yet")
    run_id: str | None = Field(default=None, description="The id of the run going on, when it is served")
    reports_stored: int = Field(default=0, description="Issue reports from this rig stored in the hub")
    has_token: bool = Field(default=False, description="Whether this rig's token is entered in the hub")
    needs_token: bool = Field(default=False, description="Whether the rig answers but refuses the hub's token")
    frontend: Literal["none", "tui", "browser"] | None = Field(
        default=None, description="What the last run started from the hub showed on the rig (none, tui or browser)"
    )
    moved_from: str | None = Field(
        default=None,
        description="Where the rig was confirmed, when it enrolled from another address since: it is not polled, "
        "sent its token or reached through the hub until the move is confirmed",
    )


def log_change(previous: RigStatus | None, status: RigStatus) -> None:
    """Logs what changed on a rig since its last poll: reachable or not, its token, its clabe, its run."""
    rig = status.id
    first = previous is None or previous.seen_at is None
    if status.needs_token:
        if first or not previous.needs_token:
            logger.warning("%s refuses the hub's token: enter its DAEMON_CLABE_TOKEN on its card", rig)
        return
    if not status.reachable:
        if first or previous.reachable:
            logger.warning("%s is not reachable: %s", rig, status.error)
        return
    if first or not previous.reachable:
        logger.info("%s is reachable: clabe %s, %s", rig, status.clabe_version, status.status)
    elif previous.clabe_version != status.clabe_version:
        logger.info("%s runs clabe %s (was %s)", rig, status.clabe_version, previous.clabe_version)
    was_busy = not first and previous.reachable and previous.status == "busy"
    if status.status == "busy" and not was_busy:
        logger.info("%s started %s (%s)", rig, status.experiment, status.repository)
    elif was_busy and status.status != "busy":
        logger.info("%s finished %s", rig, previous.experiment)
    asked = status.waiting.label if status.waiting else None
    if asked and (first or not previous.waiting or previous.waiting.label != asked):
        logger.info("%s waits for an answer: %s", rig, asked)


class Fleet:
    """Polls every enrolled rig's daemon (and, when it runs an experiment, the run) and keeps what it saw.

    Rigs enroll themselves (`enroll`); the registry keeps them, and the exclusions that keep rigs out, across
    restarts. A rig that enrolls again from another address is held (not polled, sent its token or reached) until
    its move is confirmed (`confirm`), so a machine cannot take over a rig's name and collect its token. With a report store, the fleet also collects each rig's issue reports (every ``report_interval``
    seconds, when the rig has some): downloads each, stores it, and only then deletes it on the rig.
    """

    def __init__(
        self,
        settings: HubSettings,
        client: httpx.AsyncClient | None = None,
        reports: "ReportStore | None" = None,
        registry: Registry | None = None,
        directory: Directory | None = None,
        sessions: "SessionStore | None" = None,
    ) -> None:
        self.settings = settings
        self.registry = registry if registry is not None else Registry()
        self.rigs = {rig.id: rig for rig in self.registry.rigs()}
        self.status = {rig.id: RigStatus(id=rig.id, url=rig.url) for rig in self.rigs.values()}
        self._tokens = self.registry.tokens()
        self._frontends = self.registry.frontends()
        self.directory = (
            directory if directory is not None else Directory(settings.computers_url, settings.computers_interval)
        )
        self.reports = reports
        self.sessions = sessions
        self._sessions_purged_at: float | None = None
        self._sessions_collected_at: dict[str, float] = {}
        self._client = client or httpx.AsyncClient(timeout=5.0)
        self._task: asyncio.Task | None = None
        self._collected_at: dict[str, float] = {}
        self._purged_at: float | None = None
        self._refused: set[str] = set()

    def rig(self, rig_id: str) -> RigConfig | None:
        """The rig called ``rig_id``."""
        return self.rigs.get(rig_id)

    def rig_token(self, rig_id: str) -> str | None:
        """The token the hub presents to a rig's daemon: the one entered for it; none while its move is unconfirmed."""
        rig = self.rigs.get(rig_id)
        if rig is None or rig.moved_from is not None:
            return None
        return self._tokens.get(rig_id)

    def set_token(self, rig_id: str, token: str | None) -> bool:
        """Enters a rig's daemon token (its DAEMON_CLABE_TOKEN), or deletes it (None); whether the rig is enrolled."""
        if not self.registry.set_token(rig_id, token):
            return False
        if token is None:
            self._tokens.pop(rig_id, None)
        else:
            self._tokens[rig_id] = token
        logger.info("%s: token %s", rig_id, "cleared" if token is None else "set")
        return True

    def set_frontend(self, rig_id: str, frontend: str) -> bool:
        """Remembers what the last run started on a rig from the hub showed there; whether the rig is enrolled."""
        if not self.registry.set_frontend(rig_id, frontend):
            return False
        self._frontends[rig_id] = frontend
        return True

    def enroll(self, body: EnrollBody) -> RigConfig:
        """Adds a rig, or updates where it is (a rig enrolls again every few minutes, and after it moves).

        A new rig is followed at once. A known rig that enrolls from another address is held until the move is
        confirmed; one that comes back to its confirmed address is followed again.

        Raises:
            Excluded: An exclusion matches the rig's name or host.
        """
        exclusion = self.registry.excluded_by(body.id, body.host)
        if exclusion is not None:
            raise Excluded(exclusion)
        now = datetime.datetime.now(datetime.UTC)
        known = self.rigs.get(body.id)
        url = f"http://{body.host}:{body.port}"
        confirmed = (known.moved_from or known.url) if known is not None else url
        rig = RigConfig(
            id=body.id,
            url=url,
            clabe_version=body.clabe_version,
            enrolled_at=known.enrolled_at if known is not None else now,
            last_enrolled_at=now,
            moved_from=None if url == confirmed else confirmed,
        )
        self.registry.save(rig)
        if known is None:
            logger.info("%s enrolled at %s", rig.id, rig.url)
        elif known.url != rig.url and rig.moved_from is not None:
            logger.warning("%s enrolled from %s (was %s): held until the move is confirmed", rig.id, url, confirmed)
        elif known.url != rig.url:
            logger.info("%s is back at %s", rig.id, rig.url)
        self.rigs[rig.id] = rig
        if known is None or known.url != rig.url:
            self.status[rig.id] = RigStatus(id=rig.id, url=rig.url)
        return rig

    def confirm(self, rig_id: str) -> bool:
        """Confirms a rig's move: the hub follows it at its new address (and sends it its token); whether the rig is
        enrolled."""
        rig = self.rigs.get(rig_id)
        if rig is None:
            return False
        if rig.moved_from is not None:
            confirmed = rig.model_copy(update={"moved_from": None})
            self.registry.save(confirmed)
            self.rigs[rig_id] = confirmed
            self.status[rig_id] = RigStatus(id=rig_id, url=rig.url)
            logger.info("%s confirmed at %s", rig_id, rig.url)
        return True

    def remove(self, rig_id: str) -> bool:
        """Removes a rig and its token (it is followed again if its daemon enrolls again); whether it was followed."""
        self.rigs.pop(rig_id, None)
        self.status.pop(rig_id, None)
        self._tokens.pop(rig_id, None)
        self._frontends.pop(rig_id, None)
        removed = self.registry.remove(rig_id)
        if removed:
            logger.info("%s removed", rig_id)
        return removed

    def exclude(self, pattern: str, comment: str | None = None) -> tuple[Exclusion, list[str]]:
        """Keeps out the rigs matching ``pattern`` (now and when they enroll); the exclusion, and the rigs removed."""
        exclusion = self.registry.exclude(pattern, comment)
        excluded = self.registry.excluded_by
        removed = [r.id for r in list(self.rigs.values()) if excluded(r.id, httpx.URL(r.url).host) is not None]
        for rig_id in removed:
            self.remove(rig_id)
        logger.info("Excluded %s%s", pattern, f": removed {', '.join(removed)}" if removed else "")
        return exclusion, removed

    def statuses(self, statuses: list[RigStatus] | None = None) -> list[RigStatus]:
        """Every rig as last polled (or those given), with how many of its reports the hub stores, whether its token
        is entered, and where it moved from (until confirmed)."""
        statuses = list(self.status.values()) if statuses is None else statuses
        counts = self.reports.counts_by_rig() if self.reports is not None else {}
        return [
            s.model_copy(
                update={
                    "reports_stored": counts.get(s.id, 0),
                    "has_token": s.id in self._tokens,
                    "frontend": self._frontends.get(s.id),
                    "moved_from": rig.moved_from if (rig := self.rigs.get(s.id)) is not None else None,
                    **self._names(s),
                }
            )
            for s in statuses
        ]

    def _names(self, status: RigStatus) -> dict[str, str | None]:
        """A rig's comp_id and rig_id in the computer directory, looked up by its hostname (or its address's host)."""
        computer = self.directory.lookup(status.hostname or urlparse(status.url).hostname)
        return {"comp_id": computer.comp_id, "rig_id": computer.rig_id} if computer else {}

    def inbox(self) -> list[RigStatus]:
        """The rigs waiting for an answer, longest-waiting first."""
        waiting = [s for s in self.status.values() if s.waiting is not None]
        return sorted(waiting, key=lambda s: s.waiting.since)  # type: ignore[union-attr]

    async def poll_once(self, *, collect: bool = False) -> None:
        """Refreshes every rig's status, and collects reports where due (or everywhere, with ``collect``). A rig whose
        move is unconfirmed is not polled."""
        await self._purge()
        held = [rig for rig in self.rigs.values() if rig.moved_from is not None]
        for rig in held:
            self.status[rig.id] = RigStatus(
                id=rig.id, url=rig.url, error=f"Enrolled from {rig.url}, was {rig.moved_from}: confirm the move"
            )
        followed = [rig for rig in self.rigs.values() if rig.moved_from is None]
        await asyncio.gather(*(self._poll(rig, collect) for rig in followed))

    async def _purge(self) -> None:
        """Deletes the reports older than ``report_retention_days``, and the sessions beyond their retention (their
        age and their total size), at most once an hour each. A session with a report stored is kept."""
        await self._purge_sessions()
        days = self.settings.report_retention_days
        now = time.monotonic()
        if self.reports is None or days is None or (self._purged_at is not None and now - self._purged_at < 3600):
            return
        self._purged_at = now
        try:
            await asyncio.to_thread(self.reports.purge, days)
        except Exception:
            logger.exception("Could not delete old reports")

    async def _purge_sessions(self) -> None:
        """Deletes the sessions beyond ``session_retention_days`` and ``session_max_gb``, at most once an hour."""
        days, gb = self.settings.session_retention_days, self.settings.session_max_gb
        now = time.monotonic()
        if self.sessions is None or (days is None and gb is None):
            return
        if self._sessions_purged_at is not None and now - self._sessions_purged_at < 3600:
            return
        self._sessions_purged_at = now
        keep = await asyncio.to_thread(self.reports.run_ids) if self.reports is not None else set()
        max_bytes = int(gb * 1024**3) if gb is not None else None
        try:
            await asyncio.to_thread(self.sessions.purge, days, max_bytes, keep)
        except Exception:
            logger.exception("Could not delete old sessions")

    async def run(self) -> None:
        """Polls forever; fetches the computer directory when due, without holding up the polls."""
        refreshing: asyncio.Task | None = None
        while True:
            if refreshing is None or refreshing.done():
                refreshing = asyncio.ensure_future(self.directory.refresh_if_due())
            await self.poll_once()
            await asyncio.sleep(self.settings.poll_interval)

    def start(self) -> None:
        """Starts polling in the background (on the running loop)."""
        if self._task is None:
            self._task = asyncio.ensure_future(self.run())

    async def stop(self) -> None:
        """Stops polling."""
        if self._task is not None:
            self._task.cancel()
            self._task = None

    async def _get(self, rig: RigConfig, path: str, timeout: float | None = None) -> httpx.Response:
        """GETs ``path`` of a rig's daemon, with its token; raises on an error status."""
        return await self._request(rig, "GET", path, timeout)

    async def _request(self, rig: RigConfig, method: str, path: str, timeout: float | None = None) -> httpx.Response:
        """Sends ``method path`` to a rig's daemon, with its token; raises on an error status."""
        token = self.rig_token(rig.id)
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        extra = {"timeout": timeout} if timeout is not None else {}
        response = await self._client.request(method, f"{rig.url.rstrip('/')}{path}", headers=headers, **extra)
        response.raise_for_status()
        return response

    async def _poll(self, rig: RigConfig, collect: bool = False) -> None:
        """Refreshes one rig's status (an unreachable rig is marked offline), records its run's session, then
        collects its reports and session archives if due."""
        status = RigStatus(id=rig.id, url=rig.url, seen_at=datetime.datetime.now(datetime.UTC))
        snapshot: Snapshot | None = None
        exit_code: int | None = None  # of the run the daemon launched last, once its process is gone
        try:
            info = (await self._get(rig, "/api/daemon/info")).json()
            status.reachable = True
            status.hostname, status.clabe_version = info["hostname"], info["clabe_version"]
            status.ip = info.get("ip")  # older daemons do not send it
            status.status, status.leased_by = info["status"], info.get("leased_by")
            status.reports_waiting = int(info.get("reports_waiting") or 0)
            status.sessions_waiting = int(info.get("sessions_waiting") or 0)
            run = info.get("run") or {}
            if run.get("status") == "exited" and isinstance(run.get("exit_code"), int):
                exit_code = run["exit_code"]
            if status.status == "busy":
                status.experiment, status.repository = run.get("experiment") or run.get("file"), run.get("repository")
                if run.get("status") == "running":
                    state = await self._poll_run(rig, status)
                    status.session = await self._session(rig)
                    snapshot = _snapshot(state, status)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 401:
                status.needs_token = True
                status.error = "It refuses the hub's token: set this rig's token (its DAEMON_CLABE_TOKEN)"
            else:
                status.error = str(exc) or type(exc).__name__
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            status.error = str(exc) or type(exc).__name__
        if self.rigs.get(rig.id) is not rig:
            return  # removed, excluded or moved while it was polled: what was seen is not this rig's any more
        previous = self.status.get(rig.id)
        log_change(previous, status)
        status.run_id = snapshot.run_id if snapshot is not None else None
        if status.run_id is None and status.reachable and status.status == "busy" and previous is not None:
            status.run_id = previous.run_id  # served again in a moment (starting, or a poll that failed)
        self.status[rig.id] = status
        await self._record(rig, previous, status, snapshot, exit_code)
        now = time.monotonic()
        due = collect or now - self._collected_at.get(rig.id, -math.inf) >= self.settings.report_interval
        if self.reports is not None and status.reachable and status.reports_waiting and due:
            self._collected_at[rig.id] = now
            await self.collect(rig)
        due = collect or now - self._sessions_collected_at.get(rig.id, -math.inf) >= self.settings.report_interval
        if self.sessions is not None and status.reachable and status.sessions_waiting and due:
            self._sessions_collected_at[rig.id] = now
            await self.collect_sessions(rig)

    async def _record(
        self,
        rig: RigConfig,
        previous: RigStatus | None,
        status: RigStatus,
        snapshot: "Snapshot | None",
        exit_code: int | None = None,
    ) -> None:
        """Records in the sessions what this poll saw: the run's state; a run gone (its process ended, with
        ``exit_code`` when the daemon knows it, or another run started); a rig that went offline during a run, or
        came back."""
        if self.sessions is None:
            return
        before = previous.run_id if previous is not None else None
        try:
            if snapshot is not None:
                await asyncio.to_thread(self.sessions.observe, rig.id, snapshot)
            if before is None:
                return
            if not status.reachable and (previous is None or previous.reachable):
                await asyncio.to_thread(self.sessions.mark, before, "offline", status.error)
            elif status.reachable and previous is not None and not previous.reachable and status.run_id == before:
                await asyncio.to_thread(self.sessions.mark, before, "online")
            elif status.reachable and status.run_id != before:
                gone = status.status != "busy"  # not another run started: the daemon's last run is this one
                code = exit_code if gone else None
                detail = "its process is gone" + (f" (exit code {code})" if code is not None else "")
                await asyncio.to_thread(self.sessions.mark, before, "ended", detail, exit_code=code)
        except sqlite3.Error:
            logger.exception("Could not record the session of %s", rig.id)
        if not status.reachable:
            status.run_id = before  # still that run's, until the rig says otherwise

    async def collect_sessions(self, rig: RigConfig) -> int:
        """Collects a rig's session archives: downloads each one not stored yet, stores it, then deletes it on the
        rig (one already stored is just deleted there). Failures are logged and retried next time.

        Returns:
            How many archives were stored.
        """
        if self.sessions is None:
            return 0
        from ..daemon._sessions import RUN_ID_PATTERN, read_archive_info

        try:
            listed = (await self._get(rig, "/api/daemon/sessions")).json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Could not list the session archives of %s: %s", rig.id, exc)
            return 0
        stored = 0
        for item in listed:
            run_id = str(item.get("run_id", "")) if isinstance(item, dict) else ""
            if not re.fullmatch(RUN_ID_PATTERN, run_id) or f"session:{run_id}" in self._refused:
                continue
            try:
                added = None
                if not await asyncio.to_thread(self.sessions.has_archive, run_id):
                    response = await self._get(rig, f"/api/daemon/sessions/{run_id}", timeout=120.0)
                    try:
                        if read_archive_info(response.content).run_id != run_id:
                            raise ValueError("its archive.json is of another run")
                    except ValueError as exc:
                        self._refused.add(f"session:{run_id}")
                        logger.warning("Archive %s of %s is not valid (%s); left on the rig.", run_id, rig.id, exc)
                        continue
                    added = await asyncio.to_thread(self.sessions.add_archive, rig.id, response.content)
                    if added is not None:
                        logger.info("Collected session %s from %s (%s)", run_id, rig.id, added.status)
                await self._request(rig, "DELETE", f"/api/daemon/sessions/{run_id}")
                stored += added is not None
            except (httpx.HTTPError, OSError, sqlite3.Error, ValueError) as exc:  # retried next time
                logger.warning("Could not collect session %s of %s: %s", run_id, rig.id, exc)
        return stored

    async def collect(self, rig: RigConfig) -> int:
        """Collects a rig's issue reports: downloads each one not stored yet, stores it, then deletes it on the rig
        (one already stored is just deleted there). Failures are logged and retried next time.

        Returns:
            How many reports were stored.
        """
        if self.reports is None:
            return 0
        try:
            listed = (await self._get(rig, "/api/daemon/reports")).json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Could not list the reports of %s: %s", rig.id, exc)
            return 0
        stored = 0
        for item in listed:
            report_id = str(item.get("report_id", "")) if isinstance(item, dict) else ""
            if not re.fullmatch(REPORT_ID_PATTERN, report_id) or report_id in self._refused:
                continue
            try:
                stored += await self._collect_one(rig, report_id)
            except (httpx.HTTPError, OSError, sqlite3.Error, ValueError) as exc:  # retried next time
                logger.warning("Could not collect report %s of %s: %s", report_id, rig.id, exc)
        return stored

    async def _collect_one(self, rig: RigConfig, report_id: str) -> bool:
        """Stores report ``report_id`` of a rig (unless stored already), then deletes it there."""
        assert self.reports is not None
        added = None
        if not await asyncio.to_thread(self.reports.has, report_id):
            response = await self._get(rig, f"/api/daemon/reports/{report_id}", timeout=120.0)
            try:
                info = read_report_info(response.content)
                if info.report_id != report_id:
                    raise ValueError(f"its report.json is report {info.report_id}")
            except ValueError as exc:
                self._refused.add(report_id)
                logger.warning("Report %s of %s is not a valid report (%s); left on the rig.", report_id, rig.id, exc)
                return False
            added = await asyncio.to_thread(self.reports.add, rig.id, response.content)
            if added is not None:
                logger.info("Collected report %s from %s", report_id, rig.id)
        await self._request(rig, "DELETE", f"/api/daemon/reports/{report_id}")
        return added is not None

    async def _session(self, rig: RigConfig) -> SessionInfo | None:
        """The rig's run as a session (its ``/run/api/session``); None if it cannot tell (e.g. an older clabe)."""
        try:
            return SessionInfo.model_validate((await self._get(rig, "/run/api/session")).json())
        except (httpx.HTTPError, ValueError) as exc:
            logger.debug("No session from %s: %s", rig.id, exc)
            return None

    async def _poll_run(self, rig: RigConfig, status: RigStatus) -> dict:
        """Adds the run's step, header and open prompt; returns the run's state (its ``/run/api/state``)."""
        state = (await self._get(rig, "/run/api/state")).json()
        status.run_status = state["status"]
        status.experiment = state.get("workflow") or status.experiment
        status.current_step = state.get("current_step")
        titles = {s["name"]: s["title"] for s in state.get("steps", [])}
        status.current_step_title = titles.get(status.current_step or "")
        prompt = state.get("prompt")
        if prompt is not None:
            spec = prompt.get("spec") or {}
            status.waiting = Waiting(
                prompt_id=prompt["prompt_id"],
                kind=prompt["kind"],
                label=str(spec.get("label") or spec.get("title") or spec.get("message") or prompt["kind"]),
                step=prompt.get("step"),
                since=prompt["ts"],
            )
        return state


def _snapshot(state: dict, status: RigStatus) -> "Snapshot | None":
    """What a poll saw of a rig's run, for its session's timeline: running, waiting (on a prompt), closing (its
    closing screen) or closed, or how it finished."""
    from ._sessions import Snapshot

    run_id = state.get("run_id")
    if not isinstance(run_id, str):
        return None
    closing = state.get("closing") or {}
    detail = None
    closed_by = closing.get("closed_by") if closing.get("closed") else None
    if closed_by:
        label = "closed"
        detail = f"by {closed_by}"
    elif closing:
        label = "closing"
        deadline = closing.get("deadline")
        detail = f"{state['status']}; closes at {deadline}" if deadline else f"{state['status']}; waits to be closed"
    elif status.waiting is not None:
        label, detail = "waiting", status.waiting.label
    else:
        label = str(state.get("status") or "running")
    return Snapshot(
        run_id=run_id,
        state=label,
        step=status.current_step,
        detail=detail,
        closed_by=closed_by,
        session=status.session,
        repository=status.repository,
        experiment=status.experiment,
    )
