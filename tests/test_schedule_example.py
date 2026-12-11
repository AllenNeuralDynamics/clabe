"""examples/schedule_check.py: the mock LIMS schedule check, driven with scripted answers."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

pytest.importorskip("requests")

from clabe import ui
from clabe.workflow import LocalClient, Run, RunStatus, check_path, select_workflow
from tests.conftest import MockClient

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "schedule_check.py"


def drive(tmp_path, client: MockClient) -> Run:
    workflow = select_workflow(EXAMPLE, name="schedule-check")
    launcher = MagicMock()
    launcher.session_directory = tmp_path
    launcher.repository.head.commit.hexsha = "0" * 40
    launcher.settings.debug_mode = launcher.settings.allow_dirty = launcher.settings.skip_hardware_validation = False
    run = Run(workflow, launcher=launcher)
    LocalClient(run, client).drive()
    return run


def tables(client: MockClient) -> list:
    return [r for r in client.asked if r.prompt_kind == "table"]


def test_the_example_passes_the_static_check():
    assert check_path(EXAMPLE, strict=True) == []


def test_a_matching_session_has_no_mismatch(tmp_path):
    client = MockClient({"pick": ["up", "behavior"], "autocomplete": ["jane.doe", "100001"]})
    run = drive(tmp_path, client)
    assert run.status is RunStatus.COMPLETED, run.reason
    (table,) = tables(client)
    assert ui.MessageLevel.ERROR not in table.row_levels and "matches" in table.prompt
    assert run.output("trainer_state").stage.name == "foraging_stage_3"


def test_cancel_on_a_mismatch_goes_back_to_the_animal(tmp_path):
    client = MockClient(
        {
            "pick": ["up", "behavior", "behavior"],
            "autocomplete": ["jane.doe", "100002", "jane.doe", "100001"],
            "table": [False, True],
        }
    )
    run = drive(tmp_path, client)
    assert run.status is RunStatus.COMPLETED, run.reason
    first, _ = tables(client)
    assert "Modalities" in first.prompt and ui.MessageLevel.ERROR in first.row_levels
    assert run.output("session").subject == "100001"


def test_unscheduled_mouse_falls_back_to_the_curriculum(tmp_path):
    client = MockClient({"pick": ["up", "behavior"], "autocomplete": ["jane.doe", "999999"]})
    run = drive(tmp_path, client)
    assert run.status is RunStatus.COMPLETED, run.reason
    assert run.output("trainer_state").stage.name == "curriculum_stage_1"
    (table,) = tables(client)
    assert "Mouse" in table.prompt
