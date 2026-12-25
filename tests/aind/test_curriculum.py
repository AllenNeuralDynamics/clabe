from unittest.mock import MagicMock

import pytest

pytest.importorskip("requests")

from aind_behavior_curriculum import TrainerState

from clabe.aind.curriculum import CurriculumApiClient, CurriculumStore
from clabe.aind.powerlims import PowerLimsApiSettings
from clabe.stores import Kind

SUGGESTION = Kind.from_trainer_state()


def _client(json_payload):
    client = CurriculumApiClient(PowerLimsApiSettings(base_url="http://api.test/v1"))
    response = MagicMock()
    response.json.return_value = json_payload
    client._session = MagicMock()
    client._session.request.return_value = response
    return client


def test_get_sends_task_filter_and_skips_rows_without_state():
    client = _client(
        {
            "items": [
                {"id": "a", "task_name": "T", "stage_name": "s", "created_on": "2026-12-04T23:18:43Z"},
            ]
        }
    )
    store = CurriculumStore(client=client, history=3).scoped(subject="123", task_name="T")
    assert store.list(SUGGESTION) == []
    method, url = client._session.request.call_args.args
    params = client._session.request.call_args.kwargs["params"]
    assert (method, url) == ("GET", "http://api.test/v1/behavior_settings")
    assert params == {"mouse_id": "123", "task_name": "T", "expand_settings": "true", "limit": 3}


def test_requires_subject_and_task():
    store = CurriculumStore(client=_client({})).scoped(subject="123")
    with pytest.raises(LookupError, match="task_name"):
        store.list(SUGGESTION)


def test_rejects_other_kinds():
    store = CurriculumStore(client=_client({})).scoped(subject="1", task_name="T")
    with pytest.raises(LookupError):
        store.write(Kind(dict, name="rig"), {})


def test_write_rejects_stageless_state():
    store = CurriculumStore(client=_client("id")).scoped(subject="1", task_name="T")
    with pytest.raises(ValueError):
        store.write(SUGGESTION, TrainerState(stage=None, curriculum=None, is_on_curriculum=False))
