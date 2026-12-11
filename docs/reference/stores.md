# Stores

Every store backend clabe ships, how to combine them, and how to write one. [Configuration and stores](../learn/configuration.md#stores) introduces them.

| Backend | Serves | Prompts | Extra |
| --- | --- | --- | --- |
| [`LocalFileStore`][clabe.stores.LocalFileStore] | any kind | Pick list over files | — |
| [`MemoryStore`][clabe.stores.MemoryStore] | any kind | Pick list over records | — |
| [`CurriculumStore`][clabe.aind.curriculum.CurriculumStore] | `trainer_state` only | Pick list over recent suggestions | `aind-services` |
| [`ScheduleStore`][clabe.aind.schedule.ScheduleStore] | `trainer_state` only | The scheduled event's, else the curriculum's | `aind-services` |
| [`ConfiergeStore`][clabe.aind.confierge.ConfiergeStore] | one ficus namespace | Never | `aind-services` |
| [`CompositeStore`][clabe.stores.CompositeStore] | whatever it routes | The routed backend's | — |

```mermaid
flowchart LR
    C[CompositeStore] -->|"rig, task (default)"| L[LocalFileStore]
    C -->|trainer_state| D[CurriculumStore]
```

## Kinds

| Constructor | Name | Validates |
| --- | --- | --- |
| `Kind.from_rig(model)` | `"rig"` | The rig's computer name (override with `validators=`) |
| `Kind.from_task(model)` | `"task"` | — |
| `Kind.from_session()` | `"session"` | — (always `Session`) |
| `Kind.from_trainer_state()` | `"trainer_state"` | The trainer state has a stage |
| `Kind(model)` | snake-cased class name | — |

!!! warning
    `Kind(MyRigModel)` is named `"my_rig_model"` instead of `"rig"`, and no error is raised. Use the `from_*` constructors for framework records.

Add your own checks with `validators=` (one callable or a list, applied to every record read):

```python
from clabe.aind.validators import validate_rig_computer_name

STRICT_RIG = Kind.from_rig(MyRigModel, validators=[validate_rig_computer_name, my_extra_check])
```

## Resolve, scope and write

- `resolve` with no match raises `LookupError`; with one, returns it; with several, asks through the active session
  (raises [`NoSessionError`][clabe.ui.NoSessionError] when nothing can ask). `pick_kwargs` overrides the prompt's
  label and the like.
- `scoped` returns a new store; repeated calls add to the scope. Keys (`subject`, `computer_name`, `task_name`) are
  plain strings each backend interprets.

What a write does:

| Backend | A write… |
| --- | --- |
| `LocalFileStore` | Overwrites the file |
| `MemoryStore`, `CurriculumStore` | Appends |
| `ConfiergeStore` | Goes to the ficus layer the scope names |

## CompositeStore: routing by kind

```python
from clabe.stores import CompositeStore, Kind, LocalFileStore
from clabe.aind.curriculum import CurriculumStore

RIG = Kind.from_rig(MyRigModel)
SUGGESTION = Kind.from_trainer_state()

store = CompositeStore(
    default=LocalFileStore(root=r"\\allen\aind\scratch\AindBehavior.db\MyProject"),
    routes={"trainer_state": CurriculumStore()},
)

rig = store.resolve(RIG)  # LocalFileStore (default)
trainer_state = store.resolve(SUGGESTION)  # CurriculumStore (routed by kind name)
store = store.scoped(subject="789012")  # narrows every backend
```

- Routes are keyed by kind name (`"rig"`, `"task"`, `"trainer_state"`, …).
- A kind with no route and no `default` raises `LookupError`.

## LocalFileStore

A directory of JSON files. Writes overwrite existing files and create missing folders.

```python
from clabe.stores import Kind, LocalFileStore

store = LocalFileStore(root=r"\\allen\aind\scratch\AindBehavior.db\MyProject")
rig = store.resolve(Kind.from_rig(MyRigModel))
store.scope  # {"computer_name": "RIG-01"}, filled in from this machine
```

Default layout ([`DefaultLayout`][clabe.stores.DefaultLayout]):

```text
<root>/
  Rig/<computer_name>/*.json
  Task/*.json
  Subjects/<subject>/task.json
  Subjects/<subject>/<kind>.json     # trainer_state and other per-animal records
```

- `task` reads `Subjects/<subject>/task.json` first, then `Task/*.json`.
- Other kinds with no subject in scope live at the root (`<kind>.json`).

### A custom layout

Implement a [`Layout`][clabe.stores.Layout]: `read` returns glob patterns (highest priority first), `write` returns one path.

```python
from collections.abc import Sequence
from clabe.stores import LocalFileStore, Scope


class FlatLayout:
    def read(self, kind_name: str, scope: Scope) -> Sequence[str]:
        return [f"{kind_name}.json"]

    def write(self, kind_name: str, scope: Scope) -> str:
        return f"{kind_name}.json"


store = LocalFileStore(root="./my_lib", layout=FlatLayout())
```

## MemoryStore

Records in memory, for tests and in-process use. Writes append.

```python
from clabe.stores import Kind, MemoryStore

MANIPULATOR = Kind(ManipulatorPosition)

store = MemoryStore()
store.write(MANIPULATOR, ManipulatorPosition(x=0, y=0, z=0), scope={"subject": "123"})

store.list(MANIPULATOR)  # [] (no subject in scope)
store.scoped(subject="123").list(MANIPULATOR)  # [ManipulatorPosition(x=0, y=0, z=0)]
```

- A record written under a scope is only visible to reads with that scope. An unscoped record is visible to every
  read.

## CurriculumStore

Trainer-state suggestions from the [curriculum API](https://github.com/AllenInstitute/powerlims-api) (`/behavior_settings`). Any other kind raises `LookupError`.

```bash
uv add "aind-clabe[aind-services]"
```

```python
from clabe.stores import Kind
from clabe.aind.curriculum import CurriculumStore

SUGGESTION = Kind.from_trainer_state()

store = CurriculumStore(history=5).scoped(subject="789012", task_name="MyTask")
trainer_state = store.resolve(SUGGESTION)
store.write(SUGGESTION, next_trainer_state)
```

- `subject` and `task_name` must be in scope.
- With `history=1` (the default), the store uses the latest suggestion without asking. A higher value offers a pick
  list.
- The endpoint needs no credentials, only access to the institute network.
- `base_url` and `timeout` come from the `powerlims_api` section of `clabe.yml`, shared by every PowerLIMS client:

```yaml
powerlims_api:
  base_url: "https://lpcf1d2778.execute-api.us-west-2.amazonaws.com/v1/"
  timeout: 10
```

## ScheduleStore

Trainer state from the LIMS schedule (`/planned_events` of the PowerLIMS API, configured by `powerlims_api`): the trainer state of the
event the session is running. Any other kind raises `LookupError`.

```python
from clabe import steps
from clabe.aind import schedule
from clabe.aind.schedule import ScheduleStore
from clabe.stores import Kind

lims = ScheduleStore()  # this rig is the aibs_comp_id environment variable; or ScheduleStore(instrument="FRG.12-B")
session_step = steps.session(subject_suggestions=lims.scheduled_subjects)  # this rig's mice today come first

store = lims.scoped(subject="789012", task_name="AindVrForaging")
trainer_state = store.resolve(Kind.from_trainer_state())

# Show the session next to what LIMS planned, mismatches highlighted; Continue or Cancel.
checks = schedule.compare(store.match(), experimenter=["j.doe"], settings_types={"behavior", "fip"})
if not schedule.confirm(checks):
    ...
```

- `subject` and `task_name` must be in scope.
- The event is chosen once per subject and task, and kept: the subject's events today (local midnight to midnight)
  with a behavior row for the task, this rig's first (else another rig's, flagged), then the one going on now, else
  the nearest.
- When the schedule has no trainer state for the session (no event, LIMS unreachable, or an event without a readable
  one), it comes from `fallback`, a `CurriculumStore` by default. Events that do not validate are left out and
  flagged. Writes go to `fallback`.
- `compare` flags a start more than `time_margin` (1 h) outside the event's window, measured when it runs, another
  rig, another experimenter, and other modalities.

## ConfiergeStore

Reads and writes [ficus](https://github.com/AllenNeuralDynamics/ficus), which merges per-computer and per-subject overrides server-side.

```python
from clabe.stores import Kind
from clabe.aind.confierge import ConfiergeSettings, ConfiergeStore

RIG = Kind.from_rig(AindVrForagingRig)

store = ConfiergeStore(ConfiergeSettings(namespace="aind-behavior-vr-foraging"))
rig = store.resolve(RIG)
rig = store.scoped(subject="789907").resolve(RIG)  # with the subject's overrides
store.scoped(subject="789907").write(RIG, rig)
```

- It never prompts, because ficus returns one merged document. When ficus is unreachable, confierge serves its
  cached copy.
- Each store serves one namespace for every kind. To use several namespaces, route them with `CompositeStore`.
- Records must serialize to a JSON object.

Settings (`confierge` section of `clabe.yml`):

| Field | Default | Meaning |
| --- | --- | --- |
| `namespace` | required | The ficus namespace |
| `base_url` | `None` | Ficus URL; else `$FICUS_BASE_URL`, else confierge's default |
| `mode` | `None` | Ficus mode |
| `overwrite_defaults` | `false` | Writes may overwrite the `defaults` layer |
| `create_if_missing` | `true` | Writes may create a missing layer |
| `append_new_fields_to_last_scope` | `true` | New fields go to the most specific scope |

Scope keys map to ficus scopes through [`DEFAULT_SCOPE_MAPPING`][clabe.aind.confierge.DEFAULT_SCOPE_MAPPING]:

| Store scope | Ficus scope |
| --- | --- |
| `computer_name` (this machine's name, filled in) | `hostname` |
| `subject` | `subject_id` |

- Other keys (e.g. `task_name`) are not sent.
- Add a scope: `ConfiergeStore(settings, scope_mapping={**DEFAULT_SCOPE_MAPPING, "rig": "rig_id"})`.

## Recipes

### Per-animal settings with ByAnimalModifier

[`ByAnimalModifier`][clabe.aind.modifiers.ByAnimalModifier] reads and writes per-animal state through any store.

```python
from clabe.aind.modifiers import ByAnimalModifier
from clabe.stores import Kind

MANIPULATOR = Kind(ManipulatorPosition)


class ManipulatorModifier(ByAnimalModifier[MyRig]):
    def __init__(self, subject, store):
        super().__init__(subject, store, MANIPULATOR, "manipulator.position")

    def _process_before_update(self):
        return read_position_from_hardware()


modifier = ManipulatorModifier(session.subject, store)
rig = modifier.inject(rig)  # a copy, with the stored position; the rig passed in is never modified
...
modifier.update()
```

### Load a past session

```python
from clabe.stores import Kind, LocalFileStore

session = LocalFileStore(root=session_directory).resolve(Kind.from_session())
```

### Test against a store

```python
from clabe.stores import Kind, MemoryStore

MANIPULATOR = Kind(ManipulatorPosition)


def test_inject_uses_the_stored_record():
    store = MemoryStore()
    store.write(MANIPULATOR, ManipulatorPosition(x=1, y=2, z=3), scope={"subject": "123"})

    rig = ManipulatorModifier("123", store).inject(MyRig())

    assert rig.manipulator.position == ManipulatorPosition(x=1, y=2, z=3)
```

To test `resolve` with several candidates, bind a session that can answer:

```python
from clabe import ui

with ui.bind(ui.ClientSession(fake_client)):
    rig = store.resolve(RIG)
```

## Writing your own store

Subclass [`StoreBase`][clabe.stores.StoreBase] and implement two methods. `StoreBase` provides `resolve`, `list` and
`scoped`.

```python
from collections.abc import Sequence
from clabe.stores import Candidate, Kind, KindLike, Scope, StoreBase, as_kind


class MyStore(StoreBase):
    def _candidates(self, kind: Kind, scope: Scope) -> Sequence[Candidate]:
        """Every record of this kind in scope, each with a display label."""
        return [Candidate(label="...", value=...)]

    def write(self, kind: KindLike, value, *, scope: Scope | None = None) -> None:
        _kind = as_kind(kind)
        ...
```

Override `resolve` only when the backend can show something better than a pick list.
