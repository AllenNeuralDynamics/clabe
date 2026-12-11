import datetime
import time
from typing import Any, Literal
from unittest.mock import MagicMock

import pytest

pytest.importorskip("requests")

import requests
from aind_behavior_curriculum import Stage, Task, TaskParameters, TrainerState

from clabe import ui
from clabe.aind.powerlims import PowerLimsApiSettings
from clabe.aind.schedule import (
    PlannedEvent,
    ScheduleClient,
    ScheduleError,
    ScheduleMatch,
    ScheduleStore,
    _local_day_in_utc,
    compare,
    confirm,
    find_event,
)
from clabe.stores import Kind, MemoryStore
from tests.conftest import MockClient, use_client

TASK = "AindVrForaging"
RIG = "FRG.12-B"
MOUSE = "222222"
TRAINER_STATE = Kind.from_trainer_state()
NOW = datetime.datetime(2026, 12, 11, 10, 30, tzinfo=datetime.timezone(datetime.timedelta(hours=-8)))
OK, BAD, UNKNOWN = ui.MessageLevel.SUCCESS, ui.MessageLevel.ERROR, ui.MessageLevel.WARNING


class _VrTask(Task):
    name: Literal["AindVrForaging"] = TASK
    task_parameters: TaskParameters = TaskParameters()


def trainer_state(stage: str = "stage_a") -> TrainerState:
    return TrainerState(curriculum=None, stage=Stage(name=stage, task=_VrTask()), is_on_curriculum=True)


def event(
    event_id: str = "e1",
    *,
    instrument: str = RIG,
    start: str = "10:00",
    end: str = "11:00",
    task: str = TASK,
    stage: str = "stage_a",
    fip: bool = False,
    with_state: bool = True,
) -> dict[str, Any]:
    def at(hhmm: str) -> str:
        hours, minutes = map(int, hhmm.split(":"))
        return NOW.replace(hour=hours, minute=minutes).isoformat()

    row = {
        "id": f"row-{event_id}",
        "task_name": task,
        "stage_name": stage,
        "has_trainer_state": with_state,
        "trainer_state": trainer_state(stage).model_dump(mode="json") if with_state else None,
    }
    settings: dict[str, Any] = {"behavior": {"event_type": "VR Foraging", "source": "pinned", "row": row}}
    if fip:
        settings["fip"] = {"event_type": "FIP", "source": "latest", "row": {"id": "fip-1"}}
    return {
        "event_id": event_id,
        "mouse_id": MOUSE,
        "instrument": instrument,
        "start": at(start),
        "end": at(end),
        "trainer": "Jane Doe",
        "settings": settings,
    }


def http_returning(*pages: dict[str, Any]) -> MagicMock:
    http = MagicMock()
    http.request.side_effect = [MagicMock(ok=True, **{"json.return_value": page}) for page in pages]
    return http


class FakeClient:
    """Serves canned events, filtered as the API would."""

    base_url = "fake/"

    def __init__(self, items: list[dict[str, Any]] | Exception, invalid: list[str] | None = None) -> None:
        self.items = items
        self.invalid = invalid or []
        self.calls: list[dict[str, Any]] = []

    def events_on(self, day: datetime.date, **filters: Any) -> tuple[list[PlannedEvent], list[str]]:
        self.calls.append(filters)
        if isinstance(self.items, Exception):
            raise self.items
        found = [PlannedEvent.model_validate(item) for item in self.items]
        return [e for e in found if filters.get("instrument") in (None, e.instrument)], self.invalid


def make_store(items, *, instrument: str | None = RIG, fallback=None, invalid=None) -> ScheduleStore:
    return ScheduleStore(
        instrument=instrument,
        client=FakeClient(items, invalid),  # type: ignore[arg-type]
        fallback=fallback or MemoryStore(),
        clock=lambda: NOW,
    ).scoped(subject=MOUSE, task_name=TASK)


def choose(*items, instrument: str | None = RIG) -> ScheduleMatch:
    events = [PlannedEvent.model_validate(item) for item in items]
    return find_event(events, subject=MOUSE, task_name=TASK, instrument=instrument, at=NOW)


#: Active Directory, for the tests: a login or a full name gives the login.
USERS = {"jane.doe": "jane.doe", "jane doe": "jane.doe", "john.roe": "john.roe", "john roe": "john.roe"}


def username(name: str) -> str | None:
    return USERS.get(name.casefold())


def levels(match: ScheduleMatch, **kwargs) -> dict[str, ui.MessageLevel | None]:
    return {c.item: c.level for c in compare(match, now=NOW, username=username, **kwargs)}


class TestClient:
    def test_follows_page_tokens_and_sorts_by_start(self):
        http = http_returning(
            {"items": [event("late", start="14:00", end="15:00")], "next_page_token": "abc"},
            {"items": [event("early")]},
        )
        client = ScheduleClient(PowerLimsApiSettings(base_url="http://api.test/v1"), http=http)

        found, invalid = client.events(mouse_id=MOUSE, expand_settings=True)

        assert invalid == []
        assert [e.event_id for e in found] == ["early", "late"]
        first, second = (c.kwargs["params"] for c in http.request.call_args_list)
        assert http.request.call_args_list[0].args == ("GET", "http://api.test/v1/planned_events")
        assert first["expand_settings"] == "true" and "page_token" not in first
        assert second["page_token"] == "abc"
        assert found[0].behavior.trainer_state == trainer_state()

    def test_failures_raise_schedule_error(self):
        http = MagicMock()
        http.request.side_effect = requests.ConnectionError("down")
        with pytest.raises(ScheduleError, match="Could not reach"):
            ScheduleClient(http=http).events()
        http.request.side_effect = None
        http.request.return_value = MagicMock(ok=False, status_code=500, text="boom")
        with pytest.raises(ScheduleError, match="HTTP 500"):
            ScheduleClient(http=http).events()

    def test_invalid_events_are_left_out_and_reported(self):
        bad = event("bad")
        bad["settings"]["behavior"]["row"]["trainer_state"] = {"stage": "not a stage"}
        found, invalid = ScheduleClient(http=http_returning({"items": [bad, event()]})).events()
        assert [e.event_id for e in found] == ["e1"] and invalid == ["bad"]

    @pytest.mark.parametrize(
        "day", [datetime.date(2026, 3, 8), datetime.date(2026, 11, 1), datetime.date(2026, 12, 11)]
    )
    def test_day_is_local_midnight_to_midnight(self, day):
        start, end = _local_day_in_utc(day)
        assert start.tzinfo is datetime.UTC and end.tzinfo is datetime.UTC
        assert start.astimezone().replace(tzinfo=None) == datetime.datetime.combine(day, datetime.time())
        next_midnight = (end + datetime.timedelta(microseconds=1)).astimezone().replace(tzinfo=None)
        assert next_midnight == datetime.datetime.combine(day + datetime.timedelta(days=1), datetime.time())

    @pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs time.tzset")
    def test_a_daylight_saving_day_spans_23_hours(self, monkeypatch):
        monkeypatch.setenv("TZ", "America/Los_Angeles")
        time.tzset()
        try:
            start, end = _local_day_in_utc(datetime.date(2026, 3, 8))
            assert start.isoformat() == "2026-03-08T08:00:00+00:00"
            assert end - start == datetime.timedelta(hours=23, microseconds=-1)
        finally:
            monkeypatch.undo()
            time.tzset()


class TestFindEvent:
    def test_ongoing_event_here(self):
        match = choose(event())
        assert match.placement == "here" and match.event.event_id == "e1"

    def test_nearest_window_wins(self):
        match = choose(event("morning", start="08:00", end="09:00"), event("noon", start="11:30", end="12:30"))
        assert match.event.event_id == "noon"

    def test_tie_goes_to_the_earliest(self):
        match = choose(event("a", start="09:00", end="10:00"), event("b", start="11:00", end="12:00"))
        assert match.event.event_id == "a"

    def test_this_rig_beats_an_ongoing_event_elsewhere(self):
        match = choose(event("there", instrument="FRG.1-A"), event("here", start="15:00", end="16:00"))
        assert match.event.event_id == "here"

    def test_falls_back_to_events_elsewhere(self):
        assert choose(event(instrument="FRG.1-A")).placement == "elsewhere"
        assert choose(event(), instrument=None).placement == "elsewhere"

    def test_events_for_other_tasks_do_not_count(self):
        assert choose(event(task="AindDynamicForaging")).event is None


class TestStore:
    def test_serves_the_scheduled_trainer_state_reading_once(self):
        store = make_store([event(stage="stage_b")])
        assert store.resolve(TRAINER_STATE).stage.name == "stage_b"
        store.match()
        assert store._client.calls == [{"mouse_id": MOUSE, "settings": [f"behavior:{TASK}"], "expand_settings": True}]

    @pytest.mark.parametrize(
        "items",
        [[], ScheduleError("down"), [event(with_state=False)]],
        ids=["not scheduled", "unreachable", "no trainer state"],
    )
    def test_falls_back_when_the_schedule_has_no_trainer_state(self, items):
        fallback = MemoryStore()
        fallback.write(TRAINER_STATE, trainer_state("from_curriculum"), scope={"subject": MOUSE, "task_name": TASK})
        assert make_store(items, fallback=fallback).resolve(TRAINER_STATE).stage.name == "from_curriculum"

    def test_unreadable_trainer_state_falls_back_and_is_flagged(self):
        bad = event()
        bad["settings"]["behavior"]["row"]["trainer_state"] = None  # has_trainer_state stays True
        fallback = MemoryStore()
        fallback.write(TRAINER_STATE, trainer_state("from_curriculum"), scope={"subject": MOUSE, "task_name": TASK})
        store = make_store([bad], fallback=fallback)
        assert store.resolve(TRAINER_STATE).stage.name == "from_curriculum"
        (stage,) = [c for c in compare(store.match(), now=NOW, username=username) if c.item == "Stage"]
        assert stage.level is UNKNOWN and stage.scheduled == "trainer state unreadable"

    def test_unreadable_events_are_flagged(self):
        assert levels(make_store([event()], invalid=["bad"]).match())["Event"] is UNKNOWN
        assert levels(make_store([], invalid=["bad"]).match())["Event"] is UNKNOWN

    def test_writes_go_to_the_fallback(self):
        fallback = MemoryStore()
        make_store([event()], fallback=fallback).write(TRAINER_STATE, trainer_state("next"))
        assert fallback.scoped(subject=MOUSE, task_name=TASK).resolve(TRAINER_STATE).stage.name == "next"

    def test_rejects_other_kinds(self):
        with pytest.raises(LookupError):
            make_store([event()]).list(Kind(dict, name="rig"))

    def test_instrument_defaults_to_aibs_comp_id(self, monkeypatch):
        monkeypatch.setenv("aibs_comp_id", "FRG.9-Z")
        assert ScheduleStore(client=FakeClient([]), fallback=MemoryStore()).instrument == "FRG.9-Z"  # type: ignore[arg-type]

    def test_scheduled_subjects_are_this_rigs(self):
        assert make_store([event(), event("e2", instrument="FRG.1-A")]).scheduled_subjects() == [MOUSE]
        assert make_store([event()], instrument=None).scheduled_subjects() == []


class TestCompare:
    def test_everything_matches(self):
        assert levels(choose(event()), experimenter=["Jane Doe"], stage="stage_a") == {
            "Event": OK,
            "Rig": OK,
            "Time": OK,
            "Experimenter": OK,
            "Modalities": OK,
            "Stage": None,
        }

    def test_experimenter_is_compared_by_username(self):
        assert levels(choose(event()), experimenter=["jane.doe"])["Experimenter"] is OK
        assert levels(choose(event()), experimenter=["Jane Doe"])["Experimenter"] is OK
        assert levels(choose(event()), experimenter=["john.roe"])["Experimenter"] is BAD

    def test_unresolvable_trainer_needs_an_exact_match(self):
        unknown = lambda _: None
        exact = compare(choose(event()), experimenter=["Jane Doe"], now=NOW, username=unknown)
        other = compare(choose(event()), experimenter=["jane.doe"], now=NOW, username=unknown)
        assert exact[3].level is OK and other[3].level is UNKNOWN

    def test_time_margin(self):
        assert levels(choose(event(start="11:15", end="12:00")))["Time"] is OK
        (late,) = [
            c
            for c in compare(choose(event(start="14:00", end="15:00")), now=NOW, username=username)
            if c.item == "Time"
        ]
        assert late.level is BAD and "3 h 30 min early" in late.session

    def test_time_is_checked_at_compare_not_when_matched(self):
        match = choose(event(start="14:00", end="15:00"))
        assert levels(match)["Time"] is BAD
        (time_check,) = [
            c for c in compare(match, now=NOW.replace(hour=14, minute=30), username=username) if c.item == "Time"
        ]
        assert time_check.level is OK

    def test_mismatches(self):
        assert levels(choose(event(fip=True)))["Modalities"] is BAD
        assert levels(choose(event(instrument="FRG.1-A")))["Rig"] is BAD

    def test_not_scheduled_or_unreachable(self):
        not_scheduled = levels(choose())
        assert not_scheduled["Event"] is BAD and not_scheduled["Stage"] is UNKNOWN and not_scheduled["Time"] is None
        assert levels(ScheduleMatch(MOUSE, TASK, RIG, NOW, error="down"))["Event"] is UNKNOWN


def test_confirm_highlights_rows_and_names_the_mismatches():
    client = use_client(MockClient({"table": False}))
    checks = compare(choose(event()), experimenter=["john.roe"], now=NOW, username=username)

    assert confirm(checks) is False
    (request,) = client.asked
    assert (request.confirm_label, request.cancel_label) == ("Continue", "Cancel")
    assert list(request.row_levels) == [c.level for c in checks]
    assert "Experimenter" in request.prompt and request.rows[3][0] == "✗"
