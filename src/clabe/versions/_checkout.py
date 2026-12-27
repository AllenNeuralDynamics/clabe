"""``python -m clabe.versions._checkout <repository> <commit>``: a checkout of a commit, for a run on another machine.

Prints a `Checkout` (JSON); the steps, and the error of a failure, go to stderr.
"""

import sys
import threading
import time
from pathlib import Path

from ..daemon._worker import environment_python
from ..remote._models import Checkout
from ._hooks import VersionError
from ._store import Report, VersionState, VersionStore


def checkout(store: VersionStore, commit: str, report: Report) -> Checkout:
    """The repository when it is on ``commit``, else that version of it: prepared if it is new, again if it is broken.

    Raises:
        VersionError: It cannot be prepared.
    """
    prod = commit == store.head()
    if not prod:
        info = store.find(commit)
        while info.state is VersionState.PREPARING:  # by someone at that machine
            time.sleep(0.5)
            info = store.info(commit)
        make = store.reset if info.state is VersionState.BROKEN else store.prepare
        make(commit, report, threading.Event())
    path = store.ready_to_start(commit)
    python = environment_python(path)
    return Checkout(path=str(path), python_executable=str(python if python.exists() else sys.executable), prod=prod)


def main(repository: str, commit: str) -> int:
    """Prints the checkout; the exit code."""
    try:
        found = checkout(VersionStore(Path(repository)), commit, lambda step: print(step, file=sys.stderr, flush=True))
    except VersionError as exc:
        print(" ".join(str(exc).split()), file=sys.stderr)
        return 1
    print(found.model_dump_json())
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
