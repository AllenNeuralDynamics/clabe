"""What a step calls or raises to steer its run."""

from collections.abc import Callable
from typing import Any

from ._records import ACTIVE_STEP


def pass_barrier() -> None:
    """Marks the point of no return of the running step: from now on, neither it nor any step before it can run again.

    Call it right before the step does something that cannot be redone, e.g. starting an acquisition or registering
    the session. Before the call, the run can still go back from the step (on a failure, or from a prompt it
    asks); after it, the step can only be retried or the run aborted. A step declared with ``barrier=True`` passes
    its barrier as it starts, as if it called this first. Calling it again, or in a step after a passed barrier,
    does nothing.

    Only valid inside a running step (including code the step calls on the same thread, its tasks and its
    [`concurrently`][clabe.workflow.concurrently] branches). Code on a new ``threading.Thread`` does not see the
    step; ``asyncio.to_thread`` does.

    Raises:
        RuntimeError: Called outside a running step.

    Examples:
        ```python
        @wf.step
        def acquire(run, rig):
            rig.check()  # a failure here still offers "Go back"
            pass_barrier()
            rig.start_acquisition()
        ```
    """
    context = ACTIVE_STEP.get()
    if context is None:
        raise RuntimeError("pass_barrier() can only be called from inside a running step.")
    context.run._pass_barrier(context.step, context.attempt)


class GoBack(Exception):
    """Raised by a step to go back to an earlier step.

    Raising ``GoBack`` with the step's own name runs the step again; a step that does so without asking anything
    first will loop.

    Args:
        to: The step to go back to: its name, or its function (``GoBack(subject)``; found by identity, so it works
            for a step declared with ``name=``). ``None`` goes back to the nearest earlier step that has run and is
            not locked by a passed barrier.
    """

    def __init__(self, to: str | Callable[..., Any] | None = None) -> None:
        super().__init__(to)
        self.to = to


class GoBackRejected(RuntimeError):
    """Raised when a step's `GoBack` cannot be honoured (no earlier step, a passed barrier, or not run yet)."""


class Abort(Exception):
    """Raised by a step to end the run as aborted (not failed)."""

    def __init__(self, reason: str = "Aborted.") -> None:
        super().__init__(reason)
        self.reason = reason
