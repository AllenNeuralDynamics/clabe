"""
The LIMS schedule (``GET /planned_events`` of https://github.com/AllenInstitute/powerlims-api).

[`find_event`][clabe.aind.schedule.find_event] chooses the event a session is running,
[`ScheduleStore`][clabe.aind.schedule.ScheduleStore] serves its trainer state, and
[`compare`][clabe.aind.schedule.compare] / [`confirm`][clabe.aind.schedule.confirm] show the session next to it.
It reads the ``powerlims_api`` settings, like every client of this API.
"""

import dataclasses
import datetime
import json
import logging
from collections.abc import Callable, Collection, Sequence
from typing import Any, Generic, Literal, TypeVar

import requests
from aind_behavior_curriculum import TrainerState
from pydantic import BaseModel, Field, ValidationError, field_validator

from .. import ui
from ..stores._base import Candidate, Kind, KindLike, Scope, StoreBase, as_kind
from .curriculum import CurriculumApiClient, CurriculumStore
from .powerlims import PowerLimsApiSettings
from .validators import get_active_directory_user, get_aind_rig_name

logger = logging.getLogger(__name__)

_T = TypeVar("_T")
_RowT = TypeVar("_RowT")

_TRAINER_STATE = "trainer_state"
_NEVER = datetime.datetime.max.replace(tzinfo=datetime.UTC)
#: How far outside its window an event may be and still count as on time.
_TIME_MARGIN = datetime.timedelta(hours=1)


class ScheduleError(RuntimeError):
    """The schedule could not be read: the API was unreachable or answered with an error."""


class BehaviorRow(BaseModel):
    """A behavior settings row."""

    id: str | None = None
    task_name: str | None = None
    stage_name: str | None = None
    has_trainer_state: bool = False
    trainer_state: TrainerState | None = None


class FipRow(BaseModel):
    """A FIP settings row."""

    id: str | None = None


class ResolvedSettings(BaseModel, Generic[_RowT]):
    """The settings row of one type that applies to an event, and whether it is ``pinned`` to it or the ``latest``."""

    source: str
    row: _RowT | None = None


class EventSettings(BaseModel):
    """An event's settings, by settings type."""

    behavior: ResolvedSettings[BehaviorRow] | None = None
    fip: ResolvedSettings[FipRow] | None = None

    @property
    def types(self) -> set[str]:
        """The settings types the event has, e.g. ``{"behavior", "fip"}``."""
        return {name for name in type(self).model_fields if getattr(self, name) is not None}


class PlannedEvent(BaseModel):
    """A mouse's planned event."""

    event_id: str | None = None
    event_name: str | None = None
    mouse_id: str | None = None
    instrument: str | None = None
    start: datetime.datetime | None = None
    end: datetime.datetime | None = None
    trainer: str | None = Field(default=None, description="The full name of the scheduled operator.")
    settings: EventSettings = Field(default_factory=EventSettings)

    @field_validator("start", "end")
    @classmethod
    def _utc_if_naive(cls, value: datetime.datetime | None) -> datetime.datetime | None:
        """Times without an offset are UTC, as the API documents."""
        return value.replace(tzinfo=datetime.UTC) if value is not None and value.tzinfo is None else value

    @property
    def behavior(self) -> BehaviorRow | None:
        """The event's behavior row."""
        return self.settings.behavior.row if self.settings.behavior is not None else None

    def offset(self, at: datetime.datetime) -> datetime.timedelta:
        """How far ``at`` is outside the event's window: zero inside it, negative before, positive after."""
        if self.start is None:
            return datetime.timedelta(0)
        if at < self.start:
            return at - self.start
        end = self.end or self.start
        return at - end if at > end else datetime.timedelta(0)


def _parse_event(item: dict[str, Any]) -> PlannedEvent | None:
    """Validates an event in JSON mode, which turns the curriculum graph's string keys back into ints. ``None``,
    logged, when it does not validate."""
    try:
        return PlannedEvent.model_validate_json(json.dumps(item))
    except ValidationError as e:
        logger.warning("Skipping LIMS event %s, which does not validate: %s", item.get("event_id"), e)
        return None


def _local_day_in_utc(day: datetime.date) -> tuple[datetime.datetime, datetime.datetime]:
    """The first and last instant of ``day`` in this machine's time zone, in UTC. Each midnight takes its own offset,
    so a day with a daylight saving change spans 23 or 25 hours."""
    start = datetime.datetime.combine(day, datetime.time()).astimezone()
    next_start = datetime.datetime.combine(day + datetime.timedelta(days=1), datetime.time()).astimezone()
    return start.astimezone(datetime.UTC), (next_start - datetime.timedelta(microseconds=1)).astimezone(datetime.UTC)


class ScheduleClient:
    """A read-only client for ``GET /planned_events``."""

    def __init__(self, settings: PowerLimsApiSettings | None = None, *, http: requests.Session | None = None) -> None:
        """
        Args:
            settings: Which server to use. Read from clabe.yml when omitted.
            http: The HTTP session to use.
        """
        self.settings = settings or PowerLimsApiSettings()
        self._http = http or requests.Session()

    @property
    def base_url(self) -> str:
        """The configured base URL, ending with a single slash."""
        return self.settings.base_url.rstrip("/") + "/"

    def events(self, **filters: Any) -> tuple[list[PlannedEvent], list[str]]:
        """
        Returns every event matching the filters, in order of start time, and the ids of those that do not validate,
        which are left out.

        Args:
            **filters: The endpoint's query parameters, e.g. ``mouse_id``, ``instrument``,
                ``settings=["behavior:AindVrForaging"]`` or ``expand_settings=True``. ``None`` values are left out.

        Raises:
            ScheduleError: If the API could not be reached or answered with an error.
        """
        params = {k: ("true" if v is True else v) for k, v in filters.items() if v is not None}
        params["limit"] = 100
        events: list[PlannedEvent] = []
        invalid: list[str] = []
        while True:
            page = self._get("planned_events", params)
            for item in page.get("items", []):
                event = _parse_event(item)
                if event is None:
                    invalid.append(str(item.get("event_id")))
                else:
                    events.append(event)
            if not page.get("next_page_token"):
                return sorted(events, key=lambda e: e.start or _NEVER), invalid
            params["page_token"] = page["next_page_token"]

    def events_on(self, day: datetime.date, **filters: Any) -> tuple[list[PlannedEvent], list[str]]:
        """Returns the events starting on ``day``, midnight to midnight in this machine's time zone (see
        `ScheduleClient.events`)."""
        start_gte, start_lte = _local_day_in_utc(day)
        return self.events(start_gte=start_gte.isoformat(), start_lte=start_lte.isoformat(), **filters)

    def _get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        """Sends a GET and returns the decoded body, raising `ScheduleError` on any failure."""
        url = self.base_url + path
        try:
            response = self._http.request("GET", url, params=dict(params), timeout=self.settings.timeout)
        except requests.RequestException as e:
            raise ScheduleError(f"Could not reach the LIMS schedule at {url}: {e}") from e
        if not response.ok:
            raise ScheduleError(f"GET {path} failed with HTTP {response.status_code}: {response.text[:300]}")
        return response.json()


@dataclasses.dataclass(frozen=True)
class ScheduleMatch:
    """
    The event a session is running.

    Attributes:
        subject: The mouse.
        task_name: The task the session runs.
        instrument: This rig's instrument name, or ``None`` when unknown.
        at: When the match was made.
        event: The chosen event, or ``None`` when none applies.
        placement: ``here`` (this rig), ``elsewhere`` (the mouse is only scheduled on other rigs) or ``none``.
        error: Why the schedule could not be read, if it could not.
        invalid: The ids of the subject's events that do not validate, which were left out.
    """

    subject: str
    task_name: str
    instrument: str | None
    at: datetime.datetime
    event: PlannedEvent | None = None
    placement: Literal["here", "elsewhere", "none"] = "none"
    error: str | None = None
    invalid: tuple[str, ...] = ()

    @property
    def behavior(self) -> BehaviorRow | None:
        """The chosen event's behavior row."""
        return self.event.behavior if self.event is not None else None

    @property
    def trainer_state(self) -> TrainerState | None:
        """The chosen event's trainer state, or ``None`` when the schedule has none."""
        return self.behavior.trainer_state if self.behavior is not None else None


def find_event(
    events: Sequence[PlannedEvent], *, subject: str, task_name: str, instrument: str | None, at: datetime.datetime
) -> ScheduleMatch:
    """
    Chooses the event a session is running among the subject's events: those with a behavior row for
    ``task_name``, on this rig if any are (else on others), then the one going on at ``at``, else the nearest,
    else the earliest.
    """
    for_task = [e for e in events if e.mouse_id in (None, subject) and e.behavior and e.behavior.task_name == task_name]
    here = [e for e in for_task if instrument is not None and e.instrument == instrument]
    if not for_task:
        return ScheduleMatch(subject, task_name, instrument, at)
    chosen = min(here or for_task, key=lambda e: (abs(e.offset(at)), e.start or _NEVER))
    return ScheduleMatch(subject, task_name, instrument, at, chosen, "here" if here else "elsewhere")


def _now() -> datetime.datetime:
    """The current local time."""
    return datetime.datetime.now().astimezone()


class ScheduleStore(StoreBase):
    """
    Serves the trainer state of the event a session is running (see `find_event`).

    The event is chosen once per subject and task and kept. When the schedule has no trainer state for the
    session (no event, the API unreachable, or an event without one), it comes from ``fallback``, which also takes
    writes. Requires ``subject`` and ``task_name`` in scope.

    Example:
        ```python
        schedule = ScheduleStore()
        store = schedule.scoped(subject=session.subject, task_name="AindVrForaging")
        trainer_state = store.resolve(Kind.from_trainer_state())
        checks = compare(store.match(), experimenter=session.experimenter, settings_types={"behavior"})
        ```
    """

    def __init__(
        self,
        *,
        instrument: str | None = None,
        settings: PowerLimsApiSettings | None = None,
        client: ScheduleClient | None = None,
        fallback: StoreBase | None = None,
        clock: Callable[[], datetime.datetime] = _now,
        scope: Scope | None = None,
    ) -> None:
        """
        Args:
            instrument: This rig's instrument name in LIMS. Defaults to the ``aibs_comp_id`` environment variable.
            settings: Which server to use. Read from clabe.yml when omitted.
            client: The schedule client. Built from ``settings`` when omitted.
            fallback: Serves trainer state the schedule does not have, and takes writes. Defaults to a
                `CurriculumStore`.
            clock: Returns the current time.
            scope: Initial scope.
        """
        super().__init__(scope=scope)
        self.instrument = instrument if instrument is not None else get_aind_rig_name()
        self._client = client or ScheduleClient(settings)
        self._fallback = fallback or CurriculumStore(client=CurriculumApiClient(settings))
        self._clock = clock
        self._matches: dict[tuple[str, str], ScheduleMatch] = {}  # shared with scoped views

    def __str__(self) -> str:
        return f"{type(self).__name__}({self._client.base_url}, instrument={self.instrument})"

    def match(self, *, scope: Scope | None = None) -> ScheduleMatch:
        """
        Returns the event the session in scope is running, reading the schedule on first use. Neither an
        unreachable API nor events that do not validate are raised: the match records them.

        Raises:
            LookupError: If ``subject`` or ``task_name`` is missing from scope.
        """
        merged = self._merge_scope(scope)
        subject, task_name = merged.get("subject"), merged.get("task_name")
        if not subject or not task_name:
            raise LookupError("ScheduleStore requires 'subject' and 'task_name' in scope.")
        key = (subject, task_name)
        if key not in self._matches:
            at = self._clock()
            try:
                with ui.activity(f"Reading the LIMS schedule for {subject}..."):
                    events, invalid = self._client.events_on(
                        at.astimezone().date(),
                        mouse_id=subject,
                        settings=[f"behavior:{task_name}"],
                        expand_settings=True,
                    )
            except ScheduleError as e:
                logger.warning("Could not read the LIMS schedule for %s: %s", subject, e)
                self._matches[key] = ScheduleMatch(subject, task_name, self.instrument, at, error=str(e))
            else:
                match = find_event(events, subject=subject, task_name=task_name, instrument=self.instrument, at=at)
                self._matches[key] = dataclasses.replace(match, invalid=tuple(invalid))
        return self._matches[key]

    def scheduled_subjects(self) -> list[str]:
        """
        The mice with an event on this rig today, by start time. For ``steps.session(subject_suggestions=...)``.

        Raises:
            ScheduleError: If the API could not be reached or answered with an error.
        """
        if self.instrument is None:
            return []
        events, _ = self._client.events_on(self._clock().astimezone().date(), instrument=self.instrument)
        return list(dict.fromkeys(e.mouse_id for e in events if e.mouse_id))

    def _candidates(self, kind: Kind[_T], scope: Scope) -> Sequence[Candidate[_T]]:
        """The chosen event's trainer state, or the fallback's when the schedule has none."""
        self._require_trainer_state(kind)
        match = self.match(scope=scope)
        row = match.behavior
        if row is None or row.trainer_state is None:
            if row is not None and row.has_trainer_state:
                logger.warning("LIMS behavior row %s has a trainer state the server could not read.", row.id)
            logger.info("The LIMS schedule has no trainer state for %s; using %s.", match.subject, self._fallback)
            states = self._fallback.list(kind, scope=scope)
            return [Candidate(f"{_stage_name(state)} (curriculum)", state) for state in states]
        label = f"{row.stage_name} (LIMS event on {match.event.instrument if match.event else '?'})"
        return [Candidate(label, row.trainer_state, revision=row.id)]  # type: ignore[list-item]

    def write(self, kind: KindLike[_T], value: _T, *, scope: Scope | None = None) -> None:
        """Writes to ``fallback``: the schedule is read-only."""
        self._require_trainer_state(as_kind(kind))
        self._fallback.write(kind, value, scope=self._merge_scope(scope))

    @staticmethod
    def _require_trainer_state(kind: Kind[Any]) -> None:
        """Raises unless the kind is trainer state, the only kind this store serves."""
        if kind.name != _TRAINER_STATE:
            raise LookupError(f"ScheduleStore only serves {_TRAINER_STATE!r}, not {kind.name!r}.")


def _stage_name(trainer_state: Any) -> str:
    """The trainer state's stage name, or ``?``."""
    stage = getattr(trainer_state, "stage", None)
    return stage.name if stage is not None else "?"


@dataclasses.dataclass(frozen=True)
class Check:
    """
    One row of the comparison between a session and its scheduled event.

    Attributes:
        item: What is compared.
        session: What the session has.
        scheduled: What LIMS planned.
        level: ``SUCCESS`` they agree, ``ERROR`` they differ, ``WARNING`` it could not be checked, ``None`` shown
            for information.
    """

    item: str
    session: str
    scheduled: str
    level: ui.MessageLevel | None = None


_OK, _BAD, _UNKNOWN = ui.MessageLevel.SUCCESS, ui.MessageLevel.ERROR, ui.MessageLevel.WARNING
_MARKS = {_OK: "✓", _BAD: "✗", _UNKNOWN: "?"}
_NONE = "—"


def _full_name(username: str) -> str | None:
    """The user's full name from Active Directory, or ``None`` when it cannot be looked up."""
    try:
        return get_active_directory_user(username).full_name
    except Exception as e:  # noqa: BLE001 -- a failed lookup only makes the check inconclusive
        logger.debug("Could not look up %s in Active Directory: %s", username, e)
        return None


def _duration(delta: datetime.timedelta) -> str:
    """Formats a duration as ``2 h 05 min`` or ``45 min``."""
    hours, minutes = divmod(round(abs(delta).total_seconds() / 60), 60)
    return f"{hours} h {minutes:02d} min" if hours else f"{minutes} min"


def _clock_time(value: datetime.datetime | None) -> str:
    """Formats a time as local ``HH:MM``."""
    return value.astimezone().strftime("%H:%M") if value is not None else "?"


def compare(
    match: ScheduleMatch,
    *,
    experimenter: Sequence[str] = (),
    settings_types: Collection[str] = ("behavior",),
    stage: str | None = None,
    time_margin: datetime.timedelta = _TIME_MARGIN,
    now: datetime.datetime | None = None,
    full_name: Callable[[str], str | None] = _full_name,
) -> list[Check]:
    """
    Compares a session with its scheduled event.

    Args:
        match: The session's event (see `ScheduleStore.match`).
        experimenter: The session's experimenters, as usernames or full names.
        settings_types: What the session records, as LIMS settings types, e.g. ``{"behavior", "fip"}``.
        stage: The stage the session runs.
        time_margin: How far outside the event's window the session may start and still be on time.
        now: When the session starts, for the time check. Defaults to now.
        full_name: Looks up an experimenter's full name, which is what LIMS has. Defaults to Active Directory.
    """
    event = match.event
    rig = match.instrument or "unknown (aibs_comp_id not set)"
    at = now or _now()
    started = _clock_time(at)
    who = ", ".join(experimenter) or _NONE
    recorded = ", ".join(sorted(settings_types)) or _NONE

    unreadable = f"{len(match.invalid)} unreadable LIMS event(s)" if match.invalid else None
    if event is None:
        if match.error is not None:
            found = Check("Event", match.subject, "LIMS unreachable", _UNKNOWN)
        elif unreadable:
            found = Check("Event", match.subject, unreadable, _UNKNOWN)
        else:
            found = Check("Event", match.subject, f"No {match.task_name} event today", _BAD)
        checks = [
            found,
            Check("Rig", rig, _NONE),
            Check("Time", started, _NONE),
            Check("Experimenter", who, _NONE),
            Check("Modalities", recorded, _NONE),
        ]
    else:
        name = event.event_name or event.event_id or "scheduled"
        if unreadable:
            checks = [Check("Event", match.subject, f"{name} ({unreadable})", _UNKNOWN)]
        else:
            checks = [Check("Event", match.subject, name, _OK)]

        if match.instrument is None:
            checks.append(Check("Rig", rig, event.instrument or "?", _UNKNOWN))
        else:
            checks.append(Check("Rig", rig, event.instrument or "?", _OK if match.placement == "here" else _BAD))

        window = f"{_clock_time(event.start)}–{_clock_time(event.end)}" if event.end else _clock_time(event.start)
        offset = event.offset(at)
        if abs(offset) <= time_margin:
            checks.append(Check("Time", started, window, _OK))
        else:
            when = "early" if offset < datetime.timedelta(0) else "late"
            checks.append(Check("Time", f"{started} ({_duration(offset)} {when})", window, _BAD))

        if not event.trainer:
            checks.append(Check("Experimenter", who, "not assigned", _UNKNOWN))
        else:
            names = {n.casefold() for name in experimenter for n in (name, full_name(name)) if n}
            checks.append(Check("Experimenter", who, event.trainer, _OK if event.trainer.casefold() in names else _BAD))

        planned = event.settings.types
        modalities_level = _OK if planned == set(settings_types) else _BAD
        checks.append(Check("Modalities", recorded, ", ".join(sorted(planned)) or _NONE, modalities_level))

    behavior = event.settings.behavior if event is not None else None
    row = behavior.row if behavior is not None else None
    if behavior is not None and row is not None and row.trainer_state is not None:
        checks.append(Check("Stage", stage or _NONE, f"{row.stage_name} ({behavior.source})"))
    else:
        reason = "trainer state unreadable" if row is not None and row.has_trainer_state else _NONE
        checks.append(Check("Stage", f"{stage or _NONE} (curriculum fallback)", reason, _UNKNOWN))
    return checks


def confirm(checks: Sequence[Check], *, title: str = "Session vs. LIMS schedule") -> bool:
    """Shows the checks, highlighting what differs, and returns whether the user continues."""
    mismatches = ", ".join(c.item for c in checks if c.level is _BAD)
    unknown = ", ".join(c.item for c in checks if c.level is _UNKNOWN)
    if mismatches:
        prompt = f"This session does not match the LIMS schedule ({mismatches}). Continue anyway?"
    elif unknown:
        prompt = f"Some of this session could not be checked against LIMS ({unknown}). Continue?"
    else:
        prompt = "This session matches the LIMS schedule. Continue?"
    return ui.table(
        ["", "Item", "This session", "LIMS schedule"],
        [[_MARKS.get(c.level, "") if c.level else "", c.item, c.session, c.scheduled] for c in checks],
        title=title,
        prompt=prompt,
        confirm_label="Continue",
        cancel_label="Cancel",
        row_levels=[c.level for c in checks],
    )


__all__ = [
    "BehaviorRow",
    "Check",
    "EventSettings",
    "FipRow",
    "PlannedEvent",
    "ResolvedSettings",
    "ScheduleClient",
    "ScheduleError",
    "ScheduleMatch",
    "ScheduleStore",
    "compare",
    "confirm",
    "find_event",
]
