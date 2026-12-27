"""``clabe versions``: list, prepare, reset, repair and clear the versions of an experiment repository."""

import contextlib
import sys
from collections.abc import Generator
from pathlib import Path

from pydantic import Field, TypeAdapter
from pydantic_settings import CliApp, CliImplicitFlag, CliPositionalArg, CliSubCommand

from .._cli_base import CliCommand
from ._hooks import VersionError
from ._store import VersionInfo, VersionStore, open_store
from ._switch import follow, print_step


@contextlib.contextmanager
def _one_line_errors() -> Generator[None, None, None]:
    """Ends the program with the error in one line."""
    try:
        yield
    except VersionError as exc:
        print(exc, file=sys.stderr)
        raise SystemExit(1) from exc


class _VersionsCommand(CliCommand):
    """A command about the versions of a repository."""

    repository: Path = Field(default=Path("."), description="The experiment repository")

    def store(self) -> VersionStore:
        """The repository's versions."""
        return open_store(self.repository)[0]


class _ListVersionsCli(_VersionsCommand):
    """List prod, the versions offered and those on this machine."""

    json_output: CliImplicitFlag[bool] = Field(default=False, alias="json", description="Print JSON")

    def cli_cmd(self):
        """Print the versions and their states."""
        with _one_line_errors():
            versions = self.store().list(refresh=True)
        if self.json_output:
            print(TypeAdapter(list[VersionInfo]).dump_json(versions, indent=2).decode())
            return
        for version in versions:
            print(f"{version.commit[:7]}  {version.state:<9}  {version.label}" + _reason(version))


class _PrepareVersionCli(_VersionsCommand):
    """Prepare a version, so that it starts at once."""

    ref: CliPositionalArg[str] = Field(description="A tag or a commit (short or full)")

    def cli_cmd(self):
        """Prepare it, unless it is ready."""
        with _one_line_errors():
            store = self.store()
            commit = store.find(self.ref).commit
            info = follow(lambda report, cancelled: store.prepare(commit, report, cancelled), print_step)
        print(f"{info.label} is {info.state}.")


class _ResetVersionCli(_VersionsCommand):
    """Delete a version, keeping its session records, and prepare it again."""

    ref: CliPositionalArg[str] = Field(description="A tag or a commit (short or full)")

    def cli_cmd(self):
        """Reset it, unless it is in use."""
        with _one_line_errors():
            store = self.store()
            commit = store.find(self.ref).commit
            info = follow(lambda report, cancelled: store.reset(commit, report, cancelled), print_step)
        print(f"{info.label} is {info.state}.")


class _RepairCli(_VersionsCommand):
    """Prepare prod again, at the commit it is on. Run it with a clabe outside the repository's environment."""

    def cli_cmd(self):
        """Repair it, unless a session is running."""
        from ..launcher._session_lock import SessionAlreadyRunningError, single_session_lock

        with _one_line_errors():
            store = self.store()
            try:
                with single_session_lock():
                    follow(store.repair, print_step)
            except SessionAlreadyRunningError as exc:
                raise VersionError("A clabe session is running on this machine: end it first.") from exc
        print(f"{store.repository} is repaired.")


class _ClearVersionsCli(_VersionsCommand):
    """Delete every version of the repository, keeping session records."""

    def cli_cmd(self):
        """Delete them; exit with status 1 if one is in use."""
        with _one_line_errors():
            deleted = self.store().clear()
        print(f"Deleted {deleted} version(s).")


class VersionsCli(CliCommand):
    """The versions of an experiment repository on this machine."""

    list: CliSubCommand[_ListVersionsCli]
    prepare: CliSubCommand[_PrepareVersionCli]
    reset: CliSubCommand[_ResetVersionCli]
    repair: CliSubCommand[_RepairCli]
    clear: CliSubCommand[_ClearVersionsCli]

    def cli_cmd(self):
        """Run the selected subcommand."""
        CliApp.run_subcommand(self)


def _reason(version: VersionInfo) -> str:
    """Why a version is broken, to print after it."""
    return f": {version.error}" if version.error else ""
