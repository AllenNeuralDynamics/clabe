"""How clabe starts processes, and how a run takes the processes it started with it when it ends.

On Windows a process outlives the process that started it, so a run that ends (stopped, crashed, killed from the
Task Manager) would leave Bonsai and the like running, holding the rig's hardware. A run therefore puts itself in a
job object (`contain_children`): Windows ends every process in it when the run's process ends. The few programs
meant to outlive a run are started with `start_detached`, outside the job and the run's console.

A command the run stops before its own end (cancelled, timed out) has the same problem: `Bonsai.exe` runs the workflow
in a second process, which ending the first leaves running. Each command is therefore in a job of its own too
(`exec_in_job`), inside the run's.
"""

import asyncio
import contextlib
import logging
import os
import signal
import subprocess
import sys
import threading
import time
import webbrowser
from collections.abc import Mapping, Sequence
from typing import Any, Self

logger = logging.getLogger(__name__)

#: The creation flag that keeps a console program's window from showing (0 off Windows).
NO_WINDOW: int = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

_CREATE_SUSPENDED = 0x4
_CREATE_BREAKAWAY_FROM_JOB = 0x01000000
_DETACHED_PROCESS = 0x8
_KILL_ON_JOB_CLOSE = 0x2000
_BREAKAWAY_OK = 0x800
_EXTENDED_LIMIT_INFORMATION = 9


class Job:
    """A Windows job object: processes added to it, and the processes they start, belong to it.

    Args:
        kill_on_close: End every process in the job when its last handle closes (when its owner's process ends).

    Processes started with `start_detached` may leave it.
    """

    def __init__(self, *, kill_on_close: bool) -> None:
        import ctypes
        from ctypes import wintypes

        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        self._kernel32.OpenProcess.restype = wintypes.HANDLE
        handle = self._kernel32.CreateJobObjectW(None, None)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        self._handle = handle
        info = _ExtendedLimits()
        info.basic.flags = _BREAKAWAY_OK | (_KILL_ON_JOB_CLOSE if kill_on_close else 0)
        if not self._kernel32.SetInformationJobObject(
            wintypes.HANDLE(handle), _EXTENDED_LIMIT_INFORMATION, ctypes.byref(info), ctypes.sizeof(info)
        ):
            raise ctypes.WinError(ctypes.get_last_error())

    def add(self, process: int) -> None:
        """Adds the process of handle ``process`` (``-1``: this one)."""
        import ctypes
        from ctypes import wintypes

        if not self._kernel32.AssignProcessToJobObject(wintypes.HANDLE(self._handle), wintypes.HANDLE(process)):
            raise ctypes.WinError(ctypes.get_last_error())

    def contains(self, pid: int) -> bool:
        """Whether process ``pid`` is in the job."""
        import ctypes
        from ctypes import wintypes

        process = self._kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not process:
            return False
        try:
            inside = wintypes.BOOL()
            self._kernel32.IsProcessInJob(wintypes.HANDLE(process), wintypes.HANDLE(self._handle), ctypes.byref(inside))
            return bool(inside.value)
        finally:
            self._kernel32.CloseHandle(wintypes.HANDLE(process))

    def terminate(self, exit_code: int = 1) -> None:
        """Ends every process in the job."""
        from ctypes import wintypes

        self._kernel32.TerminateJobObject(wintypes.HANDLE(self._handle), exit_code)

    def close(self) -> None:
        """Lets go of the job (a ``kill_on_close`` job then ends its processes)."""
        from ctypes import wintypes

        if self._handle:
            self._kernel32.CloseHandle(wintypes.HANDLE(self._handle))
            self._handle = None


def _limit_structures() -> tuple[type, type]:
    """JOBOBJECT_BASIC_LIMIT_INFORMATION and JOBOBJECT_EXTENDED_LIMIT_INFORMATION."""
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        """JOBOBJECT_BASIC_LIMIT_INFORMATION."""

        _fields_ = [
            ("process_time", ctypes.c_int64),
            ("job_time", ctypes.c_int64),
            ("flags", wintypes.DWORD),
            ("min_working_set", ctypes.c_size_t),
            ("max_working_set", ctypes.c_size_t),
            ("active_processes", wintypes.DWORD),
            ("affinity", ctypes.c_size_t),
            ("priority_class", wintypes.DWORD),
            ("scheduling_class", wintypes.DWORD),
        ]

    class Extended(ctypes.Structure):
        """JOBOBJECT_EXTENDED_LIMIT_INFORMATION."""

        _fields_ = [
            ("basic", Basic),
            ("io", ctypes.c_uint64 * 6),
            ("process_memory", ctypes.c_size_t),
            ("job_memory", ctypes.c_size_t),
            ("peak_process_memory", ctypes.c_size_t),
            ("peak_job_memory", ctypes.c_size_t),
        ]

    return Basic, Extended


if sys.platform == "win32":
    _, _ExtendedLimits = _limit_structures()

#: The job this process put itself in (`contain_children`); never closed, or it would end this process.
_own_job: Job | None = None


def contain_children() -> Job | None:
    """Puts this process in a job that ends, with it, every process it starts (Windows; elsewhere nothing).

    Called once, at the start of a run. Returns the job, or ``None`` off Windows or when Windows refused.
    """
    global _own_job
    if sys.platform != "win32":
        return None
    if _own_job is not None:
        return _own_job
    try:
        job = Job(kill_on_close=True)
        job.add(-1)
    except OSError as exc:
        logger.warning("The processes this run starts will not end with it: %s", exc)
        return None
    _own_job = job
    return job


def popen_in_job(job: Job | None, args: Sequence[str] | str, **kwargs: Any) -> subprocess.Popen:
    """Starts ``args`` (as `subprocess.Popen`) already in ``job``: nothing it starts can escape it by being early."""
    if job is None or sys.platform != "win32":
        return subprocess.Popen(args, **kwargs)
    kwargs["creationflags"] = kwargs.get("creationflags", 0) | _CREATE_SUSPENDED
    process = subprocess.Popen(args, **kwargs)
    _resume_in_job(job, process, args)
    return process


async def exec_in_job(job: Job | None, *args: str, **kwargs: Any) -> asyncio.subprocess.Process:
    """`popen_in_job` for asyncio: starts ``args`` (as `asyncio.create_subprocess_exec`) already in ``job``."""
    if job is None or sys.platform != "win32":
        return await asyncio.create_subprocess_exec(*args, **kwargs)
    kwargs["creationflags"] = kwargs.get("creationflags", 0) | _CREATE_SUSPENDED
    process = await asyncio.create_subprocess_exec(*args, **kwargs)
    _resume_in_job(job, process._transport.get_extra_info("subprocess"), args)  # type: ignore[attr-defined]
    return process


def _resume_in_job(job: Job, process: subprocess.Popen, args: Sequence[str] | str) -> None:
    """Adds ``process``, started suspended, to ``job`` and lets it run (outside the job if Windows refused)."""
    import ctypes

    handle = int(process._handle)  # type: ignore[attr-defined]  # the Windows process handle Popen keeps
    try:
        job.add(handle)
    except OSError as exc:
        logger.warning("%s is not in its job: %s", args, exc)
    finally:
        ctypes.WinDLL("ntdll").NtResumeProcess(ctypes.c_void_p(handle))


def command_job() -> Job | None:
    """A job for one command, to end it with everything it started. ``None`` off Windows or when Windows refused.

    Letting go of it ends nothing: what a command that finished left open stays, until the run ends.
    """
    if sys.platform != "win32":
        return None
    try:
        return Job(kill_on_close=False)
    except OSError as exc:
        logger.warning("Stopping this command may leave the processes it starts running: %s", exc)
        return None


class CommandCancelled(Exception):
    """A command was ended because its caller cancelled it."""


class Command:
    """A command and every process it starts; leaving the block ends those still going."""

    def __init__(self, args: Sequence[str], **kwargs: Any) -> None:
        self._job = _closing_job()
        try:
            self.process = popen_in_job(
                self._job,
                list(args),
                creationflags=NO_WINDOW,
                start_new_session=sys.platform != "win32",
                **({"stdin": subprocess.DEVNULL} | kwargs),
            )
        except OSError:
            if self._job is not None:
                self._job.close()
            raise

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        if self._job is not None:
            self._job.terminate()
            self._job.close()
        elif sys.platform != "win32":
            with contextlib.suppress(OSError):
                os.killpg(self.process.pid, signal.SIGKILL)
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait()


def _closing_job() -> Job | None:
    """A job that also ends with this process; ``None`` off Windows or when Windows refuses."""
    if sys.platform != "win32":
        return None
    try:
        return Job(kill_on_close=True)
    except OSError as exc:
        logger.warning("Cancelling may leave processes running: %s", exc)
        return None


def run_command(
    args: Sequence[str], *, timeout: float | None = None, cancelled: threading.Event | None = None, **kwargs: Any
) -> subprocess.CompletedProcess:
    """Runs a command to its end (``kwargs`` as in `subprocess.Popen`); nothing it started is left.

    Raises:
        CommandCancelled: ``cancelled`` was set.
        TimeoutError: It took longer than ``timeout`` seconds.
        OSError: It cannot be started.
    """
    deadline = None if timeout is None else time.monotonic() + timeout
    with Command(args, **kwargs) as command:
        while True:
            if cancelled is not None and cancelled.is_set():
                raise CommandCancelled("Cancelled.")
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError(f"`{' '.join(args)}` took longer than {timeout:g} s.")
            with contextlib.suppress(subprocess.TimeoutExpired):
                out, err = command.process.communicate(timeout=0.1)
                return subprocess.CompletedProcess(list(args), command.process.returncode, out, err)


def start_detached(args: Sequence[str], **kwargs: Any) -> subprocess.Popen:
    """Starts ``args`` so that it outlives this process: outside its job and its console, in a session of its own.

    For programs meant to stay open after the run that started them (Waterlog, a browser). Standard streams and
    other handles are not inherited, nor are the run's secret tokens (`DETACHED_HIDDEN_ENV`). On Windows, a
    warning is logged when the program could not leave the run's job: it then ends with the run.
    """
    kwargs = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL} | kwargs
    kwargs["close_fds"] = True
    kwargs["env"] = _without_secrets(kwargs.get("env"))
    if sys.platform != "win32":
        return subprocess.Popen(args, start_new_session=True, **kwargs)
    flags = (
        kwargs.pop("creationflags", 0)
        | _DETACHED_PROCESS
        | subprocess.CREATE_NEW_PROCESS_GROUP
        | subprocess.CREATE_DEFAULT_ERROR_MODE
    )
    try:
        process = subprocess.Popen(args, creationflags=flags | _CREATE_BREAKAWAY_FROM_JOB, **kwargs)
    except PermissionError:  # in a job that does not allow leaving it (not one of clabe's): start it inside
        logger.warning(
            "%s could not leave this run's job (a job above it forbids it): it will end when the run ends", args[0]
        )
        process = subprocess.Popen(args, creationflags=flags, **kwargs)
    if _own_job is not None:
        if _own_job.contains(process.pid):
            logger.warning("%s (pid %s) is still in this run's job: it will end with the run", args[0], process.pid)
        else:
            logger.debug("%s (pid %s) started detached, outside this run's job", args[0], process.pid)
    return process


#: Environment variables a detached program does not get: credentials of the run and of the daemon.
DETACHED_HIDDEN_ENV: tuple[str, ...] = ("CLABE_TOKEN", "DAEMON_CLABE_TOKEN")


def _without_secrets(env: Mapping[str, str] | None) -> dict[str, str]:
    """``env`` (this process's environment when ``None``) without `DETACHED_HIDDEN_ENV`."""
    source = os.environ if env is None else env
    return {k: v for k, v in source.items() if k.upper() not in DETACHED_HIDDEN_ENV}


def open_in_browser(url: str) -> None:
    """Opens ``url`` in the default browser, which stays open when this process ends."""
    if sys.platform != "win32":
        webbrowser.open(url)
        return
    # rundll32 leaves the run's job and asks the shell to open the URL, so the browser is not a child of the run.
    # Not explorer.exe: when it cannot hand the URL to the desktop's shell (e.g. started by an elevated process),
    # it drops it and opens the Documents folder.
    try:
        start_detached(["rundll32.exe", "url.dll,FileProtocolHandler", url])
    except OSError as exc:
        logger.debug("Could not open %s through the shell (%s); using webbrowser", url, exc)
        webbrowser.open(url)
