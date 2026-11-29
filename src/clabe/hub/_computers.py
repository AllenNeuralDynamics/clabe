"""Rig names from a computer directory: each rig PC's computer id and rig id, looked up by its hostname.

The directory is the Allen Institute's ``mpe-computers`` service (``GET /v2.0``), whose ``comp_ids`` map each
computer id to its ``hostname`` and ``rig_id``. It is optional: unset, or unreachable, rigs have no names and are
known by their hostnames.
"""

import asyncio
import datetime
import logging
import time

import httpx
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

#: Seconds before fetching the directory again after a failed fetch (at most its interval).
RETRY = 600.0


class Computer(BaseModel):
    """A rig PC's names in the directory."""

    comp_id: str = Field(description="The computer's id (e.g. FRG.12-B)")
    rig_id: str | None = Field(default=None, description="The rig it belongs to (e.g. FRG.12)")


class DirectoryStatus(BaseModel):
    """The computer directory as last fetched."""

    url: str | None = Field(description="Where the names come from; null when no directory is set")
    computers: int = Field(description="How many computers it lists")
    fetched_at: datetime.datetime | None = Field(description="When it was last fetched")
    error: str | None = Field(default=None, description="Why the last fetch failed, if it did")


def parse_directory(payload: object) -> dict[str, Computer]:
    """The computers of a directory's answer, by hostname in lower case. Entries without a hostname are skipped."""
    comp_ids = payload.get("comp_ids") if isinstance(payload, dict) else None
    if not isinstance(comp_ids, dict):
        raise TypeError("The directory's answer has no comp_ids")
    computers: dict[str, Computer] = {}
    for comp_id, entry in comp_ids.items():
        hostname = entry.get("hostname") if isinstance(entry, dict) else None
        if isinstance(hostname, str) and hostname.strip():
            rig_id = entry.get("rig_id")
            computers[hostname.strip().lower()] = Computer(
                comp_id=str(comp_id), rig_id=rig_id if isinstance(rig_id, str) and rig_id else None
            )
    return computers


class Directory:
    """The computer directory, fetched every ``interval`` seconds (or on `refresh`) and kept in memory."""

    def __init__(self, url: str | None, interval: float, client: httpx.AsyncClient | None = None) -> None:
        self.url = url or None
        self.interval = interval
        self._client = client or httpx.AsyncClient(timeout=20.0)
        self._computers: dict[str, Computer] = {}
        self._fetched_at: datetime.datetime | None = None
        self._refreshed: float | None = None
        self._error: str | None = None
        self._lock = asyncio.Lock()

    def lookup(self, hostname: str | None) -> Computer | None:
        """The names of the PC called ``hostname`` (any case), or ``None`` when the directory does not list it."""
        return self._computers.get(hostname.strip().lower()) if hostname else None

    def status(self) -> DirectoryStatus:
        """What was last fetched, and when."""
        return DirectoryStatus(
            url=self.url, computers=len(self._computers), fetched_at=self._fetched_at, error=self._error
        )

    async def refresh(self) -> DirectoryStatus:
        """Fetches the directory now. A failed fetch keeps the names fetched before."""
        if self.url is None:
            return self.status()
        async with self._lock:
            self._refreshed = time.monotonic()
            try:
                response = await self._client.get(self.url)
                response.raise_for_status()
                self._computers = parse_directory(response.json())
            except (httpx.HTTPError, ValueError, TypeError) as exc:
                if self._error is None:
                    logger.warning("Could not fetch the computer directory %s: %s", self.url, exc)
                self._error = str(exc) or type(exc).__name__
            else:
                self._fetched_at, self._error = datetime.datetime.now(datetime.UTC), None
                logger.info("Fetched %d computers from %s", len(self._computers), self.url)
        return self.status()

    async def refresh_if_due(self) -> None:
        """Fetches the directory if it never was, ``interval`` seconds ago, or (after a failure) `RETRY` seconds ago."""
        wait = min(self.interval, RETRY) if self._error is not None else self.interval
        if self.url is not None and (self._refreshed is None or time.monotonic() - self._refreshed >= wait):
            await self.refresh()
