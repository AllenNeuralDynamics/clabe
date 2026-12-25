import asyncio
import os
import subprocess
from typing import TYPE_CHECKING, Any

from .._process import Job, command_job, exec_in_job, start_detached
from ..runnable import runnable
from ._base import AsyncExecutor, Command, CommandResult, Executor


class LocalExecutor(Executor):
    """
    Synchronous executor for running commands on the local system.

    Executes commands using subprocess.run with configurable working directory
    and environment variables. Captures both stdout and stderr, and enforces
    return code checking.

    Commands are executed directly without shell interpretation (shell=False),
    which avoids shell injection vulnerabilities and handles arguments with
    spaces correctly.

    Attributes:
        cwd: Working directory for command execution
        env: Environment variables for the subprocess
        timeout: Maximum execution time in seconds

    Example:
        ```python
        # Create executor with default settings
        executor = LocalExecutor()

        # Create executor with custom working directory
        executor = LocalExecutor(cwd="/path/to/workdir")

        # Create executor with custom environment
        executor = LocalExecutor(env={"KEY": "value"})

        # Execute a command
        cmd = Command(cmd=["echo", "hello"], output_parser=identity_parser)
        result = executor.run(cmd)
        ```
    """

    def __init__(
        self, cwd: os.PathLike | None = None, env: dict[str, str] | None = None, timeout: float | None = None
    ) -> None:
        """Initialize the local executor.

        Args:
            cwd: Working directory for command execution
            env: Environment variables for the subprocess
            timeout: Maximum execution time in seconds

        """
        self.cwd = cwd or os.getcwd()
        self.env = env
        self.timeout = timeout

    def run(self, command: Command[Any]) -> CommandResult:
        """Execute the command and return the result.

        Args:
            command: The command to execute (as a list of strings)

        Returns:
            CommandResult with stdout, stderr, and exit code

        Raises:
            CommandError: If the command exits with non-zero exit code

        Example:
            ```python
            executor = LocalExecutor()
            cmd = Command(cmd=["echo", "hello"], output_parser=identity_parser)
            result = executor.run(cmd)
            ```
        """
        proc = subprocess.run(
            command.cmd,
            cwd=self.cwd,
            env=self.env,
            text=True,
            stdin=subprocess.DEVNULL,  # apps read no input; an inherited console/pipe could block their start-up
            capture_output=True,
            check=False,
            timeout=self.timeout,
            shell=False,
        )
        result = CommandResult(stdout=proc.stdout, stderr=proc.stderr, exit_code=proc.returncode)
        result.check_returncode()
        return result


class AsyncLocalExecutor(AsyncExecutor):
    """
    Asynchronous executor for running commands on the local system.

    Executes commands asynchronously using asyncio subprocess functions with
    configurable working directory and environment variables. Ideal for long-running
    processes or when multiple commands need to run concurrently.

    Commands are executed directly without shell interpretation, which avoids
    shell injection vulnerabilities and handles arguments with spaces correctly.

    Attributes:
        cwd: Working directory for command execution
        env: Environment variables for the subprocess
        timeout: Maximum execution time in seconds

    Example:
        ```python
        # Create async executor
        executor = AsyncLocalExecutor()

        # Execute a command asynchronously
        cmd = Command(cmd=["echo", "hello"], output_parser=identity_parser)
        result = await executor.run_async(cmd)

        # Run multiple commands concurrently
        executor = AsyncLocalExecutor(cwd="/workdir")
        cmd1 = Command(cmd=["task1"], output_parser=identity_parser)
        cmd2 = Command(cmd=["task2"], output_parser=identity_parser)
        results = await asyncio.gather(
            executor.run_async(cmd1),
            executor.run_async(cmd2)
        )
        ```
    """

    def __init__(
        self, cwd: os.PathLike | None = None, env: dict[str, str] | None = None, timeout: float | None = None
    ) -> None:
        """Initialize the asynchronous local executor.

        Args:
            cwd: Working directory for command execution
            env: Environment variables for the subprocess
            timeout: Maximum execution time in seconds

        """
        self.cwd = cwd or os.getcwd()
        self.env = env
        self.timeout = timeout
        #: Seconds a cancelled command's process gets to exit after being asked to, before it is killed.
        self.stop_timeout = 10.0

    async def run_async(self, command: Command) -> CommandResult:
        """Execute the command asynchronously and return the result.

        Args:
            command: The command to execute (as a list of strings)

        Returns:
            CommandResult with stdout, stderr, and exit code

        Raises:
            CommandError: If the command exits with non-zero exit code
            TimeoutError: If the command exceeds the timeout

        Example:
            ```python
            executor = AsyncLocalExecutor()
            cmd = Command(cmd=["echo", "hello"], output_parser=identity_parser)
            result = await executor.run_async(cmd)
            ```
        """
        job = command_job()
        try:
            return await self._run_in_job(command, job)
        finally:
            if job is not None:
                job.close()

    async def _run_in_job(self, command: Command, job: Job | None) -> CommandResult:
        """Runs ``command`` in ``job``. Cancelled or timed out, it is stopped with every process it started."""
        proc = await exec_in_job(
            job,
            *command.cmd,
            cwd=self.cwd,
            env=self.env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=self.timeout)
        except TimeoutError as exc:
            if job is not None:
                job.terminate()
            proc.kill()
            await proc.wait()
            assert self.timeout is not None
            raise subprocess.TimeoutExpired(" ".join(command.cmd), self.timeout) from exc
        except asyncio.CancelledError:
            # e.g. the run was aborted: stop the process rather than leave it running
            await _stop_process(proc, job, self.stop_timeout)
            raise

        if proc.returncode is None:
            raise RuntimeError("Process did not complete successfully and returned no return code.")

        command_result = CommandResult(
            stdout=stdout.decode(),
            stderr=stderr.decode(),
            exit_code=proc.returncode,
        )

        command_result.check_returncode()
        return command_result


async def _stop_process(proc: asyncio.subprocess.Process, job: Job | None, timeout: float) -> None:
    """Ends every process in ``job``, asks ``proc`` to exit, then kills it if it has not within ``timeout`` seconds."""
    if job is not None:  # Windows only, where `Process.terminate` kills as well: nothing gets less time to exit
        job.terminate()
    if proc.returncode is not None:
        return
    try:
        proc.terminate()
        await asyncio.wait_for(proc.wait(), timeout)
    except ProcessLookupError:
        return
    except TimeoutError:
        proc.kill()
        await proc.wait()


class LocalDetachedExecutor(Executor):
    """
    Fire-and-forget executor that spawns a subprocess and returns immediately.

    The process outlives the run: it is started outside the run's job and console, so it stays open when the
    run ends, however it ends. Every other process a run starts ends with it. Its standard streams are not
    inherited. The returned ``CommandResult`` is a placeholder with ``exit_code=0`` and no captured output;
    callers must not rely on it to reflect the actual process outcome.

    Attributes:
        cwd: Working directory for command execution
        env: Environment variables for the subprocess

    Example:
        ```python
        executor = LocalDetachedExecutor()
        cmd = Command(cmd=["bonsai", "workflow.bonsai"], output_parser=identity_parser)
        _ = executor.run(cmd)  # returns immediately; Bonsai keeps running
        ```
    """

    def __init__(self, cwd: os.PathLike | None = None, env: dict[str, str] | None = None) -> None:
        """Initialize the detached executor.

        Args:
            cwd: Working directory for command execution
            env: Environment variables for the subprocess
        """
        self.cwd = cwd or os.getcwd()
        self.env = env

    def run(self, command: Command[Any]) -> CommandResult:
        """Spawn the command and return immediately without waiting.

        Args:
            command: The command to execute (as a list of strings)

        Returns:
            A placeholder ``CommandResult`` with ``exit_code=0`` and no output.
            The actual process exit code is never captured.

        Example:
            ```python
            executor = LocalDetachedExecutor()
            cmd = Command(cmd=["bonsai", "workflow.bonsai"], output_parser=identity_parser)
            result = executor.run(cmd)  # fire-and-forget
            ```
        """
        start_detached(command.cmd, cwd=self.cwd, env=self.env, shell=False)
        return CommandResult(stdout=None, stderr=None, exit_code=0)


class _DefaultExecutorMixin:
    """
    Mixin providing default executor implementations for ExecutableApp classes.

    Provides convenience methods for running commands with local executors,
    eliminating the need for applications to manually instantiate executors.
    Supports both synchronous and asynchronous execution patterns.

    ``run`` and ``run_async`` are runnables, so each execution shows a live
    activity spinner (labelled with the app's class name) and participates in
    the shared reporting/notification lifecycle.

    Example:
        ```python
        class MyApp(ExecutableApp, _DefaultExecutorMixin):
            @property
            def command(self) -> Command:
                return Command(cmd=["echo", "hello"], output_parser=identity_parser)

        app = MyApp()
        result = app.run()
        result = await app.run_async()
        result = app.run(executor_kwargs={"cwd": "/custom/path"})
        ```
    """

    if TYPE_CHECKING:
        # ``command`` is supplied by the ``ExecutableApp`` this mixin is combined
        # with. Declaring it here lets the type checker resolve ``self.command``
        # without typing ``self`` as the protocol.
        @property
        def command(self) -> Command:
            """The command to execute, provided by the ExecutableApp."""
            ...

    @runnable
    def run(self, executor_kwargs: dict[str, Any] | None = None, *, executor: Executor | None = None) -> CommandResult:
        """Execute the command and return the result.

        Args:
            executor_kwargs: Keyword arguments forwarded to the local executor.
            executor: Executor to run the command with, e.g. a ``RemoteRepository`` to run it on
                another machine. Defaults to a local executor built from ``executor_kwargs``.
        """
        if executor is not None and executor_kwargs is not None:
            raise ValueError("Pass either executor or executor_kwargs, not both.")
        return self.command.execute(executor or LocalExecutor(**(executor_kwargs or {})))

    @runnable
    async def run_async(
        self, executor_kwargs: dict[str, Any] | None = None, *, executor: AsyncExecutor | None = None
    ) -> CommandResult:
        """Execute the command asynchronously and return the result.

        Args:
            executor_kwargs: Keyword arguments forwarded to the local executor.
            executor: Executor to run the command with, e.g. a ``RemoteRepository`` to run it on
                another machine. Defaults to a local executor built from ``executor_kwargs``.
        """
        if executor is not None and executor_kwargs is not None:
            raise ValueError("Pass either executor or executor_kwargs, not both.")
        return await self.command.execute_async(executor or AsyncLocalExecutor(**(executor_kwargs or {})))
