"""The LIMS schedule check against a mock schedule for ``DEMO-RIG``, built around the time it runs:

==========  ======================================================  =================================
Mouse       Planned                                                 Try
==========  ======================================================  =================================
``100001``  now, on this rig, VR foraging, Jane Doe                 everything matches
``100002``  now, on this rig, VR foraging with FIP, Jane Doe        "Behavior only": FIP is missing
``100003``  in 3 hours, on this rig                                 too early (> 1 h margin)
``100004``  now, on ``OTHER-RIG``                                   wrong rig
(any other) nothing                                                 not scheduled: curriculum fallback
==========  ======================================================  =================================

The scheduled experimenter is ``jane.doe`` (Jane Doe). Cancel goes back to the animal.

    uv run clabe run examples/schedule_check.py --allow-dirty --serve --frontend headless
"""

import datetime
from typing import Any

from aind_behavior_curriculum import Stage, Task, TaskParameters, TrainerState
from aind_behavior_services.session import Session

from clabe import ui
from clabe.aind import schedule
from clabe.aind.schedule import PlannedEvent, ScheduleError, ScheduleStore
from clabe.launcher import Launcher
from clabe.session import SessionBuilder
from clabe.stores import Candidate, Kind, Scope, StoreBase
from clabe.workflow import GoBack, Workflow

TASK = "AindVrForaging"
RIG = "DEMO-RIG"
TRAINER_STATE = Kind.from_trainer_state()
FULL_NAMES = {"jane.doe": "Jane Doe", "john.roe": "John Roe"}

wf = Workflow("schedule-check", description="Mock of the session vs. LIMS schedule check", exit_prompt_timeout=None)


class DemoTask(Task):
    name: str = TASK
    task_parameters: TaskParameters = TaskParameters()


def _trainer_state(stage: str) -> dict[str, Any]:
    state = TrainerState(curriculum=None, stage=Stage(name=stage, task=DemoTask()), is_on_curriculum=True)
    return state.model_dump(mode="json")


def _event(mouse: str, *, start_in_h: float = -0.25, instrument: str = RIG, fip: bool = False) -> dict[str, Any]:
    start = datetime.datetime.now().astimezone() + datetime.timedelta(hours=start_in_h)
    settings: dict[str, Any] = {
        "behavior": {
            "event_type": "VR Foraging",
            "source": "pinned",
            "row": {
                "id": f"row-{mouse}",
                "task_name": TASK,
                "stage_name": "foraging_stage_3",
                "has_trainer_state": True,
                "trainer_state": _trainer_state("foraging_stage_3"),
            },
        }
    }
    if fip:
        settings["fip"] = {"event_type": "FIP", "source": "latest", "row": {"id": "fip-1"}}
    return {
        "event_id": f"event-{mouse}",
        "mouse_id": mouse,
        "instrument": instrument,
        "start": start.isoformat(),
        "end": (start + datetime.timedelta(hours=1)).isoformat(),
        "trainer": "Jane Doe",
        "settings": settings,
    }


class FakeScheduleClient:
    """Today's schedule, or the API down."""

    base_url = "mock://lims/"

    def __init__(self, reachable: bool) -> None:
        self.reachable = reachable
        self.items = [
            _event("100001"),
            _event("100002", fip=True),
            _event("100003", start_in_h=3),
            _event("100004", instrument="OTHER-RIG"),
        ]

    def events_on(self, day: datetime.date, **filters: Any) -> list[PlannedEvent]:
        if not self.reachable:
            raise ScheduleError("Could not reach the LIMS schedule at mock://lims/: connection refused")
        found = [PlannedEvent.model_validate(item) for item in self.items]
        for key in ("mouse_id", "instrument"):
            if filters.get(key):
                found = [e for e in found if getattr(e, key) == filters[key]]
        return found


class FakeCurriculum(StoreBase):
    """The curriculum fallback: every mouse is on ``curriculum_stage_1``."""

    def _candidates(self, kind: Kind[Any], scope: Scope) -> list[Candidate[Any]]:
        state = TrainerState.model_validate(_trainer_state("curriculum_stage_1"))
        return [Candidate("curriculum_stage_1 (curriculum)", state)]

    def write(self, kind: Any, value: Any, *, scope: Scope | None = None) -> None:
        ui.notify("Would write the new trainer state to the curriculum API.")


@wf.step(title="Mock LIMS")
def lims() -> ScheduleStore:
    reachable = ui.pick(
        "Mock LIMS",
        [ui.Choice("up", "LIMS reachable"), ui.Choice("down", "LIMS unreachable")],
        default="up",
        allow_none=False,
    )
    return ScheduleStore(
        instrument=RIG,
        client=FakeScheduleClient(reachable == "up"),  # type: ignore[arg-type]
        fallback=FakeCurriculum(),
    )


@wf.step(title="Animal")
def session(launcher: Launcher, lims: ScheduleStore) -> Session:
    return SessionBuilder(launcher, experimenter_validator=None, subject_suggestions=lims.scheduled_subjects).build()


@wf.step
def modalities() -> list[str]:
    fip = ui.pick(
        "Physiology",
        [ui.Choice("behavior", "Behavior only"), ui.Choice("fip", "Behavior with FIP")],
        default="behavior",
        allow_none=False,
    )
    return ["behavior", "fip"] if fip == "fip" else ["behavior"]


@wf.step
def trainer_state(lims: ScheduleStore, session: Session) -> TrainerState:
    return lims.scoped(subject=session.subject, task_name=TASK).resolve(TRAINER_STATE)


@wf.step(title="Schedule check")
def check(lims: ScheduleStore, session: Session, modalities: list[str], trainer_state: TrainerState) -> None:
    checks = schedule.compare(
        lims.match(scope={"subject": session.subject, "task_name": TASK}),
        experimenter=session.experimenter,
        settings_types=modalities,
        stage=trainer_state.stage.name if trainer_state.stage else None,
        full_name=FULL_NAMES.get,
    )
    if not schedule.confirm(checks):
        raise GoBack("session")


@wf.step
def acquire(session: Session, trainer_state: TrainerState) -> None:
    stage = trainer_state.stage.name if trainer_state.stage else "?"
    ui.notify(f"Would now run {session.subject} on {stage}.", ui.MessageLevel.SUCCESS)
