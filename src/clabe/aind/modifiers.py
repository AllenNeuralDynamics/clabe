import abc
import functools
import logging
from typing import Any, Generic, TypeVar

from aind_behavior_services import Rig

from ..stores import Kind, KindLike, Store, as_kind

logger = logging.getLogger(__name__)

T = TypeVar("T")
TRig = TypeVar("TRig", bound=Rig)


class ByAnimalModifier(abc.ABC, Generic[TRig]):
    """
    Injects per-animal state into a rig, and saves it back, through a [`Store`][clabe.stores.Store].

    The store decides where per-animal state lives, so the same modifier works against the config
    library, the curriculum API or an in-memory fake. The store is narrowed to ``subject`` on construction.

    Example:
        ```python
        class ManipulatorModifier(ByAnimalModifier[MyRig]):
            def __init__(self, subject: str, store: Store):
                super().__init__(subject, store, Kind(ManipulatorPosition), "manipulator.position")

            def _process_before_update(self) -> ManipulatorPosition:
                return read_position_from_hardware()

        modifier = ManipulatorModifier(session.subject, store)
        rig = modifier.inject(rig)
        ...
        modifier.update()
        ```
    """

    def __init__(self, subject: str, store: Store, kind: KindLike[Any], model_path: str) -> None:
        """
        Args:
            subject: The animal this modifier reads and writes state for.
            store: The store holding this record. Narrowed to ``subject`` here.
            kind: The record kind to read and write.
            model_path: Dot-separated path to the target attribute in the rig model.

        Raises:
            ValueError: If ``subject`` is empty.
        """
        if not subject:
            raise ValueError("ByAnimalModifier requires a subject.")
        self._subject = subject
        self._store = store.scoped(subject=subject)
        self._kind: Kind[Any] = as_kind(kind)
        self._model_path = model_path

    def _process_before_inject(self, deserialized: T) -> T:
        """
        Hook called after reading but before injection.

        Args:
            deserialized: The record read from the store.

        Returns:
            The object to inject into the rig.
        """
        return deserialized

    @abc.abstractmethod
    def _process_before_update(self) -> Any:
        """Returns the object to persist. Subclasses must implement this."""

    def inject(self, rig: TRig) -> TRig:
        """
        Returns a copy of the rig with the stored record injected; the given rig is never modified.

        Args:
            rig: The rig model.

        Returns:
            A copy of the rig, with the record injected (an unchanged copy if there is none).
        """
        rig = rig.model_copy(deep=True)
        records = self._store.list(self._kind)
        if not records:
            logger.warning(
                "No %s found for subject %s in %s. Using default.", self._kind.name, self._subject, self._store
            )
            return rig
        logger.info("Loading %s for subject %s. Deserialized: %s", self._kind.name, self._subject, records[0])
        recursive_setattr(rig, self._model_path, self._process_before_inject(records[0]))
        return rig

    def update(self) -> None:
        """
        Persists the record produced by `_process_before_update`.

        Raises:
            Exception: Whatever `_process_before_update` or the store raises.
        """
        try:
            to_update = self._process_before_update()
            logger.info("Saving %s for subject %s. Serialized: %s", self._kind.name, self._subject, to_update)
            self._store.write(self._kind, to_update)
        except Exception as e:
            logger.error("Failed to update modifier: %s", e)
            raise


def recursive_setattr(obj: Any, attr: str, val: Any) -> None:
    """
    Sets an attribute value using a dot-separated path.

    Args:
        obj: The object to modify
        attr: Dot-separated attribute path (e.g., "nested.field.value")
        val: The value to set

    Example:
        ```python
        class Inner:
            value = 1

        class Outer:
            inner = Inner()

        obj = Outer()
        recursive_setattr(obj, "inner.value", 42)
        assert obj.inner.value == 42
        ```
    """
    pre, _, post = attr.rpartition(".")
    return setattr(rgetattr(obj, pre) if pre else obj, post, val)


def rgetattr(obj: Any, attr: str, *args: Any) -> Any:
    """
    Gets an attribute value using a dot-separated path.

    Args:
        obj: The object to query
        attr: Dot-separated attribute path (e.g., "nested.field.value")
        *args: Optional default value if attribute doesn't exist

    Returns:
        The attribute value at the specified path

    Example:
        ```python
        class Inner:
            value = 42

        class Outer:
            inner = Inner()

        obj = Outer()
        result = rgetattr(obj, "inner.value")
        assert result == 42

        default = rgetattr(obj, "nonexistent.path", "default")
        assert default == "default"
        ```
    """

    def _getattr(obj, attr):
        """Helper function to get attribute with optional default."""
        return getattr(obj, attr, *args)

    return functools.reduce(_getattr, [obj] + attr.split("."))
