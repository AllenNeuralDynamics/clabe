"""The daemon's settings: where it listens and which experiment repositories it offers (``daemon:`` in clabe.yml)."""

import logging
import os
import re
import tomllib
from pathlib import Path
from typing import Annotated, ClassVar

from pydantic import BaseModel, Field, SecretStr, field_validator
from pydantic_settings import NoDecode, SettingsConfigDict

from ..settings import EnvSettings, split_list
from ._install import default_working_directory

#: An optional file of ``DAEMON_CLABE_*`` settings, in the daemon's working directory; environment variables win.
ENV_FILE = default_working_directory() / "daemon.env"

logger = logging.getLogger(__name__)


#: The file of a repository that declares (or imports) its workflows.
MAIN_FILE = "main.py"


class RepositoryConfig(BaseModel):
    """An experiment repository the daemon can run experiments from: its workflows are those of its ``main.py``."""

    path: Path = Field(description="The repository's root (where its main.py, pyproject.toml and environment are)")
    name: str | None = Field(default=None, description="Shown in the UI; defaults to the folder's name")

    @property
    def display_name(self) -> str:
        """The repository's name in the UI and the API."""
        return self.name or self.path.name


def _default_roots() -> list[Path]:
    """Where experiment repositories are usually cloned: ``C:/git`` on Windows, ``~/git`` elsewhere."""
    return [Path("C:/git")] if os.name == "nt" else [Path.home() / "git"]


def is_experiment_repository(path: Path) -> bool:
    """Whether ``path`` is a clabe experiment repository: a ``main.py`` and a ``pyproject.toml`` depending on clabe."""
    pyproject = path / "pyproject.toml"
    if not (path / MAIN_FILE).is_file() or not pyproject.is_file():
        return False
    try:
        project = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return False
    groups = project.get("dependency-groups", {})
    requirements = [
        *project.get("project", {}).get("dependencies", []),
        *(r for group in groups.values() for r in group if isinstance(r, str)),
    ]
    return any(re.match(r"\s*aind-clabe(?![\w.-])", r, re.IGNORECASE) for r in requirements)


class DaemonSettings(EnvSettings):
    """Settings of ``clabe daemon run``, from environment variables (``DAEMON_CLABE_<FIELD>``, e.g.
    ``DAEMON_CLABE_TOKEN``), else the same lines in ``%LOCALAPPDATA%\\clabe\\daemon.env``; never clabe.yml. Every
    setting has a default; a rig usually needs none.

    Repositories are found under ``repository_roots``: every folder right under a root with a ``main.py`` and a
    ``pyproject.toml`` depending on ``aind-clabe``. List others (any layout) in ``repositories``. Lists are written
    ``a;b`` or as JSON:

    ```bat
    setx DAEMON_CLABE_REPOSITORY_ROOTS "C:/git;D:/experiments"
    setx DAEMON_CLABE_REPOSITORIES "C:/somewhere/else/Aind.Experiment.Special"
    setx DAEMON_CLABE_HUBS "https://hub-vm/clabe"
    ```
    """

    __yml_section__: ClassVar[str | None] = "daemon"
    __env_prefix__: ClassVar[str | None] = "DAEMON_CLABE_"
    model_config = SettingsConfigDict(env_file=ENV_FILE, env_file_encoding="utf-8")

    host: str = Field(default="0.0.0.0", description="Interface to bind (the network; 127.0.0.1 for this PC only)")
    port: int = Field(default=24070, description="Port of the daemon (runs are proxied under /run/)")
    token: SecretStr | None = Field(default=None, description="Shared token required by every API call")
    otel_endpoint: str | None = Field(
        default=None, description="An OTLP endpoint: when set, the daemon's logs go there (service clabe-daemon)"
    )
    repository_roots: Annotated[list[Path], NoDecode] = Field(
        default_factory=_default_roots, description="Folders whose experiment repositories are found automatically"
    )
    repositories: Annotated[list[RepositoryConfig], NoDecode] = Field(
        default_factory=list, description="More repositories, by path (or path and name), found or not under a root"
    )
    command: Annotated[list[str], NoDecode] = Field(
        default=["uv", "run", "--directory", "{repository}", "clabe"],
        description="How to call clabe in a repository's own environment; {repository} is its path",
    )
    run_arguments: Annotated[list[str], NoDecode] = Field(
        default_factory=list, description="Extra arguments for every `clabe run`, e.g. --skip-hardware-validation"
    )
    stop_grace: float = Field(
        default=30.0,
        description="Seconds a stopped run has to abort and close before it is killed (with all it started)",
    )
    lease_grace: float = Field(
        default=300.0,
        description="Worker role: seconds after a lease expires during which only the same run may take it back "
        "(a restarted launcher reattaching to its jobs)",
    )
    max_jobs: int = Field(default=4, description="Worker role: jobs run at the same time for a remote run")
    max_file_size: int = Field(default=50 * 1024 * 1024, description="Worker role: largest file transferred (bytes)")
    file_transfer_dir: Path | None = Field(
        default=None, description="Worker role: where transferred files go; defaults to a temporary directory"
    )
    runs_directory: Path | None = Field(
        default=None,
        description="Where launched runs' output, records and terminal addresses are kept (30 days); defaults to "
        "%LOCALAPPDATA%\\clabe\\runs",
    )
    reports_directory: Path | None = Field(
        default=None,
        description="Where issue reports wait for the hub to collect them; defaults to %LOCALAPPDATA%\\clabe\\reports",
    )
    sessions_directory: Path | None = Field(
        default=None,
        description="Where ended runs' session archives wait for the hub to collect them; defaults to "
        "%LOCALAPPDATA%\\clabe\\sessions",
    )
    sessions_max_bytes: int | None = Field(
        default=2 * 1024**3,
        description="The oldest session archives waiting for the hub are deleted beyond this many bytes (unset: no "
        "limit)",
    )

    hubs: Annotated[list[str], NoDecode] = Field(
        default_factory=list, description="Hubs this rig enrolls with, e.g. https://hub-vm/clabe (none: no hub)"
    )
    enroll_name: str | None = Field(
        default=None,
        description="This rig's name in the hubs; defaults to this computer's name",
        pattern=r"^[A-Za-z0-9_.-]+$",
    )
    enroll_host: str | None = Field(
        default=None,
        description="Where the hubs reach this daemon (a hostname or an IP); defaults to this computer's name",
    )
    enroll_interval: float = Field(
        default=300.0, description="Seconds between enrollments (a hub that restarted or moved learns of the rig again)"
    )

    def reports_path(self) -> Path:
        """Where this machine's issue reports wait for the hub (``reports_directory``, else `reports_dir`)."""
        from ..reports import reports_dir

        return self.reports_directory or reports_dir()

    def sessions_path(self) -> Path:
        """Where this machine's session archives wait for the hub (``sessions_directory``, else `sessions_dir`)."""
        from ._sessions import sessions_dir

        return self.sessions_directory or sessions_dir()

    @field_validator("repository_roots", "command", "run_arguments", "hubs", mode="before")
    @classmethod
    def _lists(cls, value: object) -> object:
        """Lists from the environment: ``a;b`` or JSON."""
        return split_list(value)

    @field_validator("repositories", mode="before")
    @classmethod
    def _paths_are_repositories(cls, value: object) -> object:
        """Accepts plain paths: ``C:/git/Aind.Experiment.Special;D:/other``, or a JSON list (of paths or objects)."""
        value = split_list(value)
        if isinstance(value, list):
            return [{"path": item} if isinstance(item, str | os.PathLike) else item for item in value]
        return value

    def find_repositories(self) -> list[RepositoryConfig]:
        """The listed repositories, then those found under the roots (sorted); a name is used once."""
        found: dict[str, RepositoryConfig] = {}
        for repository in self.repositories:
            found.setdefault(repository.display_name, repository)
        for root in self.repository_roots:
            try:
                candidates = sorted(p for p in root.iterdir() if p.is_dir())
            except OSError:
                continue
            for path in candidates:
                if not is_experiment_repository(path):
                    continue
                if path.name in found:
                    if found[path.name].path.resolve() != path.resolve():
                        logger.warning("Ignoring %s: a repository named %s is already offered.", path, path.name)
                    continue
                found[path.name] = RepositoryConfig(path=path)
        return list(found.values())
