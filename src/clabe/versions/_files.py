"""Deleting a version's folder: all of it or nothing, keeping its session records."""

import contextlib
import logging
import os
import shutil
import stat
import sys
import time
from pathlib import Path

from ..settings import TMP_DIR
from ._hooks import VersionError

logger = logging.getLogger(__name__)

#: Seconds to wait for a folder's files to be free.
FREE_TIMEOUT = 5.0


def move_away(folder: Path) -> Path:
    """Renames ``folder`` out of the way, to be deleted; its new path. The rename is one operation, which Windows
    refuses while a file in the folder is open.

    Raises:
        VersionError: Something uses the folder; it is untouched.
    """
    target = folder.with_name(f"{folder.name}.deleted-{time.time_ns():x}")
    deadline = time.monotonic() + FREE_TIMEOUT
    while True:
        programs = programs_in(folder)
        if not programs:
            try:
                folder.rename(target)
                return target
            except OSError as exc:
                logger.debug("%s is not free: %s", folder, exc)
        if time.monotonic() >= deadline:
            by = f" by {', '.join(programs)}" if programs else ""
            raise VersionError(f"{folder} is in use{by}. Nothing was deleted: close what uses it and try again.")
        time.sleep(0.2)


def discard(folder: Path, checkout: str, records: Path) -> None:
    """Deletes a folder `move_away` renamed, after moving its session records (``<checkout>/.cache``) to ``records``.

    What cannot be deleted yet stays, for another try.
    """
    cache = folder / checkout / TMP_DIR
    try:
        if cache.is_dir() and any(cache.iterdir()):
            records.mkdir(parents=True, exist_ok=True)
            cache.rename(records / folder.name.replace(".deleted", ""))
    except OSError as exc:
        logger.warning("Keeping %s: its session records could not be moved: %s", folder, exc)
        return
    path = f"\\\\?\\{folder}" if sys.platform == "win32" else str(folder)
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_force)
    else:
        shutil.rmtree(path, onerror=_force)
    if folder.exists():
        logger.warning("Some files of %s could not be deleted yet.", folder)


def _force(function, path, _error) -> None:
    """Deletes a read-only file; leaves one that cannot be deleted."""
    with contextlib.suppress(OSError):
        os.chmod(path, stat.S_IWRITE)
        function(path)


def programs_in(folder: Path) -> list[str]:
    """The programs in ``folder`` that are running (Windows; elsewhere none: a running program can be deleted)."""
    if sys.platform != "win32":
        return []
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    pids = (wintypes.DWORD * 65536)()
    used = wintypes.DWORD()
    if not kernel32.K32EnumProcesses(pids, ctypes.sizeof(pids), ctypes.byref(used)):
        return []
    inside = os.path.normcase(folder.resolve()) + os.sep
    found = set()
    name = ctypes.create_unicode_buffer(32768)
    for pid in pids[: used.value // ctypes.sizeof(wintypes.DWORD)]:
        process = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not process:
            continue
        size = wintypes.DWORD(len(name))
        known = kernel32.QueryFullProcessImageNameW(wintypes.HANDLE(process), 0, name, ctypes.byref(size))
        if known and os.path.normcase(name.value).startswith(inside):
            found.add(Path(name.value).name)
        kernel32.CloseHandle(wintypes.HANDLE(process))
    return sorted(found)
