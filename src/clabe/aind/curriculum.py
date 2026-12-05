"""Trainer-state suggestions served by the curriculum API (https://github.com/AllenInstitute/powerlims-api)."""

import json
import logging
from collections.abc import Sequence
from datetime import datetime
from typing import Any, ClassVar, TypeVar

import requests
from aind_behavior_curriculum import TrainerState
from pydantic import BaseModel, ValidationError, field_validator

from ..settings import ServiceSettings
from ..stores._base import Candidate, Kind, KindLike, Scope, StoreBase, as_kind

logger = logging.getLogger(__name__)

_DEFAULT_BASE_URL = "https://lpcf1d2778.execute-api.us-west-2.amazonaws.com/v1/"
_REQUEST_TIMEOUT = 10
_DEFAULT_HISTORY = 1

T = TypeVar("T")


class CurriculumApiSettings(ServiceSettings):
    """Settings for the curriculum API, read from the ``curriculum_api`` section of ``clabe.yml``."""

    __yml_section__: ClassVar[str | None] = "curriculum_api"

    base_url: str = _DEFAULT_BASE_URL
    timeout: float = _REQUEST_TIMEOUT


class CurriculumSuggestion(BaseModel):
    """One row of ``GET /behavior_settings``."""

    id: str | None = None
    mouse_id: str | None = None
    task_name: str | None = None
    stage_name: str | None = None
    curriculum_name: str | None = None
    created_on: datetime | None = None
    trainer_state: TrainerState | None = None

    @field_validator("trainer_state", mode="before")
    @classmethod
    def _parse_trainer_state(cls, value: Any) -> Any:
        """Parses the trainer state in JSON mode, where the graph's integer keys arrive as strings."""
        if isinstance(value, dict):
            return TrainerState.model_validate_json(json.dumps(value))
        if isinstance(value, str):
            return TrainerState.model_validate_json(value)
        return value


class CurriculumApiClient:
    """A minimal client for the ``/behavior_settings`` endpoints."""

    def __init__(self, settings: CurriculumApiSettings | None = None) -> None:
        self.settings = settings or CurriculumApiSettings()
        self._session = requests.Session()

    @property
    def base_url(self) -> str:
        """The configured base URL, normalized to end with a single slash."""
        return self.settings.base_url.rstrip("/") + "/"

    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        """Sends a request to ``path`` under the base URL and raises on an HTTP error status."""
        url = self.base_url + path
        response = self._session.request(method, url, timeout=self.settings.timeout, **kwargs)
        logger.debug("Curriculum API %s %s: %s", method, response.url, response.status_code)
        response.raise_for_status()
        return response

    def get_suggestions(
        self, mouse_id: str, task_name: str, limit: int = _DEFAULT_HISTORY
    ) -> list[CurriculumSuggestion]:
        """Returns the latest ``limit`` suggestions for the mouse and task, newest first."""
        params = {"mouse_id": mouse_id, "task_name": task_name, "expand_settings": "true", "limit": limit}
        items = self._request("GET", "behavior_settings", params=params).json().get("items", [])
        suggestions = []
        for item in items:
            try:
                suggestions.append(CurriculumSuggestion.model_validate(item))
            except ValidationError as e:
                logger.warning("Skipping unreadable suggestion %s for %s: %s", item.get("id"), mouse_id, e)
        return suggestions

    def add_suggestion(self, mouse_id: str, trainer_state: TrainerState) -> str:
        """Appends a suggestion for the mouse and returns the new row's id."""
        body = {"mouse_id": mouse_id, "trainer_state": trainer_state.model_dump(mode="json")}
        return self._request("POST", "behavior_settings", json=body).json()


class CurriculumStore(StoreBase):
    """
    A store over the curriculum API, serving trainer state only.

    Requires ``subject`` and ``task_name`` in scope.

    Example:
        ```python
        store = CompositeStore(
            default=LocalFileStore(root=VR_LIB),
            routes={"trainer_state": CurriculumStore()},
        )
        ```
    """

    def __init__(
        self,
        *,
        client: CurriculumApiClient | None = None,
        history: int = _DEFAULT_HISTORY,
        scope: Scope | None = None,
    ) -> None:
        """
        Args:
            client: The API client. Defaults to one built from ``CurriculumApiSettings``.
            history: How many recent suggestions to offer. At the default of 1 the
                latest suggestion is used without prompting.
            scope: Initial scope.
        """
        super().__init__(scope=scope)
        self._client = client or CurriculumApiClient()
        self._history = history

    def __str__(self) -> str:
        return f"{type(self).__name__}({self._client.base_url})"

    def _candidates(self, kind: Kind[T], scope: Scope) -> Sequence[Candidate[T]]:
        """Returns recent suggestions for the subject and task in scope, newest first."""
        self._require_supported(kind)
        subject, task_name = self._required_scope(scope)
        suggestions = self._client.get_suggestions(subject, task_name, self._history)
        return [
            Candidate(
                self._label(s),
                s.trainer_state,  # type: ignore[arg-type]
                revision=s.id,
            )
            for s in suggestions
            if s.trainer_state is not None and s.trainer_state.stage is not None
        ]

    def write(self, kind: KindLike[T], value: T, *, scope: Scope | None = None) -> None:
        """Appends a new suggestion for the subject in scope."""
        self._require_supported(as_kind(kind))
        subject, _ = self._required_scope(self._merge_scope(scope))
        if not isinstance(value, TrainerState):
            raise TypeError(f"Expected a TrainerState, got {type(value).__name__}.")
        if value.stage is None:
            raise ValueError("trainer_state.stage cannot be None")
        logger.info("Pushing new suggestion to the curriculum API for subject %s", subject)
        self._client.add_suggestion(subject, value)

    @staticmethod
    def _require_supported(kind: Kind[T]) -> None:
        """Raises unless the kind is trainer state, the only kind this backend serves."""
        if kind.name != "trainer_state":
            raise LookupError(f"CurriculumStore only serves 'trainer_state', not {kind.name!r}.")

    @staticmethod
    def _required_scope(scope: Scope) -> tuple[str, str]:
        """Returns the subject and task name, raising if either is missing from scope."""
        missing = [k for k in ("subject", "task_name") if not scope.get(k)]
        if missing:
            raise LookupError(f"CurriculumStore requires {', '.join(missing)} in scope.")
        return scope["subject"], scope["task_name"]

    @staticmethod
    def _label(suggestion: CurriculumSuggestion) -> str:
        """Labels a suggestion by creation date and stage, so a pick list sorts chronologically."""
        created = suggestion.created_on.isoformat(timespec="minutes") if suggestion.created_on else "unknown date"
        return f"{created} | {suggestion.stage_name}"
