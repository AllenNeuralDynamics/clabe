# Configuration and stores

Experiments read their settings from `clabe.yml`, and the records they run against (rigs, tasks, trainer state)
from stores.

## clabe.yml

Each service reads one section, through a [`ServiceSettings`][clabe.settings.ServiceSettings] subclass:

```python
class MyServiceSettings(ServiceSettings):
    __yml_section__: ClassVar[str] = "my_service"

    host: str = "localhost"
    port: int = 8080
```

```yaml
my_service:
  host: my-host
```

Fields merge across sources, the first one wins:

```mermaid
flowchart LR
  kw["keyword arguments"] --> cli["--clabe-yml file<br/><small>or $CLABE_YML</small>"] --> local["./local/clabe.yml<br/><small>this checkout</small>"] --> rig["%PROGRAMDATA%/clabe.yml<br/><small>this rig</small>"] --> env["CLABE_&lt;SECTION&gt;_&lt;FIELD&gt;"]
```

- Commit no `clabe.yml`: rig settings go in `%PROGRAMDATA%`, per-checkout ones in `local/`, or in the
  git-ignored file [`pyproject.toml`](#pyprojecttoml) declares.
- Settings are read when a settings object is built.
- From code: [`set_clabe_yml`][clabe.settings.set_clabe_yml] installs a document (e.g. fetched from a config server)
  before anything reads it; [`override_clabe_yml`][clabe.settings.override_clabe_yml] replaces it inside a `with`
  block, for tests.
- Only experiments read `clabe.yml`. The daemon reads `DAEMON_CLABE_*` variables, the hub its `.env`.

Every section clabe ships is in [Settings](../reference/settings.md).

## pyproject.toml

What is the same on every rig goes in the experiment repository's `pyproject.toml`:

```toml
[tool.clabe]
config = "settings/rig.yml"
versions = ["v*", "2026*"]
prepare = "scripts/deploy.ps1"
verify = "scripts/verify.py"
```

| Key | Default | Meaning |
|---|---|---|
| `config` | `local/clabe.yml` | This checkout's `clabe.yml` |
| `versions` | none | Patterns of the tags offered as [versions](../rigs/versions.md); without it, none is offered (`--ref` works) |
| `prepare` | `uv sync` | The script that makes a fresh checkout runnable (`.ps1`, `.py`, `.cmd`, `.bat`) |
| `verify` | none | A script run after `prepare`: it fails when the checkout does not work |

- Paths are relative to the repository's root and stay inside it.
- The root is the nearest folder, from the working directory upwards, whose `pyproject.toml` has a `[tool.clabe]` table;
  without one, the working directory.
- A declared `config` that does not exist is skipped with a warning; the default is optional.
- Scripts run in the checkout's root, without anyone to answer them: a non-zero exit code is a failure, and the end of
  their output is shown.
- A version that does not declare a script uses the path prod declares.

## Stores

A store reads and writes an experiment's records. A [`Kind`][clabe.stores.Kind] names a record and the model it
parses to.

```python
from clabe.stores import CompositeStore, Kind, LocalFileStore
from clabe.aind.dataverse import DataverseStore

RIG = Kind.from_rig(MyRigModel)
SUGGESTION = Kind.from_trainer_state()

store = CompositeStore(
    default=LocalFileStore(root=r"\\allen\aind\scratch\AindBehavior.db\MyProject"),
    routes={"trainer_state": DataverseStore()},
).scoped(subject=session.subject)

rig = store.resolve(RIG)  # asks the user when there is a choice
store.write(SUGGESTION, trainer_state)
```

```mermaid
flowchart LR
  step["step"] -->|"resolve(RIG)"| C["CompositeStore"]
  C -->|rig, task| L["LocalFileStore<br/><small>JSON files</small>"]
  C -->|trainer_state| D["DataverseStore"]
```

| Method | Does |
|---|---|
| `resolve(kind)` | The one record to use now; asks the user when there are several |
| `list(kind)` | Every record in scope, never asks |
| `write(kind, value)` | Saves a record |
| `scoped(**scope)` | A copy narrowed, e.g. to one animal |

Use the `Kind.from_rig` / `from_task` / `from_trainer_state` constructors for framework records: `Kind(MyRigModel)`
would be named `my_rig_model`. Each backend, its layout, and how to write your own are in
[Stores](../reference/stores.md).
