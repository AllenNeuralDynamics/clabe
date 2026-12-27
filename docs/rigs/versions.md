# Versions

A rig keeps one copy of each experiment repository: **prod**. You can run another tag or commit from the
same screen. Each version gets a folder and an environment of its own, so prod does not change.

```mermaid
flowchart LR
  prod[("C:/git/My.Experiment<br/><small>prod</small>")] --> screen{"Version"}
  screen -->|default| prodrun(("Run prod"))
  screen -->|a tag or commit| kept[("%LOCALAPPDATA%/clabe/experiments<br/><small>one folder per version</small>")]
  kept --> other(("Run that version"))
```

Every tag of the repository is offered, the newest first; opening the screen or the page fetches new ones. A
repository that needs more than `uv sync` to run names its script in `pyproject.toml` (every key is in
[Configuration](../learn/configuration.md#pyprojecttoml)):

```toml
[tool.clabe]
setup = "scripts/deploy.ps1"   # makes a checkout runnable
```

## Choose a version

Every launch starts on prod. A version shows its tag, else its short commit.

- **In the terminal**: on the experiment screen (shown when the repository has tags), press ++v++, choose a version, and it opens in the same window.
- **On the rig's page or the hub**: use the **Version** list of the repository, then **Start**.
- **From a script**: `clabe run --ref <tag or commit>`.

| State | Means |
|---|---|
| prod | The repository itself |
| ready | Starts at once |
| needs preparing | Not on this machine yet: choosing it in the terminal prepares it, the page has a button |
| preparing | Being prepared now |
| broken | Preparing it failed: reset it |

Preparing checks out the code and its submodules, runs `setup`, and checks that the experiments load.
It happens once per version, and cancelling it leaves nothing behind. A version that is ready starts without a
network. The last 3 used are kept.

A version needs clabe 0.18 or later in its `uv.lock`.

A run that uses [a second PC](two-pcs.md#2-connect-to-pc-b) can put it on the same version.

## Settings of a version

A version gets a copy of prod's `clabe.yml` at every start:

- It is read from the `config` prod declares, else `local/clabe.yml`. Without that file, nothing is copied.
- It is written where the version reads its own: the `config` it declares, else `local/clabe.yml`. That path must be
  git-ignored in the version.
- A version that declares no `config` and already has a `local/clabe.yml` of its own keeps it.

Edit prod's file, not the copy.

## Reset and repair

- **Reset** (the hammer, or ++r++ in the terminal's list) deletes a version's folder and prepares it again. Nothing is
  deleted while a program uses the folder.
- **Repair prod** (the hammer with prod selected, or ++r++ on the experiment screen) runs `setup` again in
  prod, at the commit it is on. From the terminal, the window closes and the repair continues on the rig's page.

Session records are kept: those of a deleted version move to `records` in the repository's versions folder.

Neither starts during a session, and no run starts from the daemon while a version is being prepared.

## Commands

Run them in the repository, or add `--repository <path>`.

| Command | Does |
|---|---|
| `clabe run --ref <ref>` | Run that version, preparing it first if needed |
| `clabe versions list [--json]` | Prod, the tags and the other versions on this machine |
| `clabe versions prepare <ref>` | Prepare it ahead of time |
| `clabe versions reset <ref>` | Delete it and prepare it again |
| `clabe versions repair` | Repair prod; needs a clabe outside the repository's environment |
| `clabe versions clear` | Delete every version, e.g. when prod is deployed again |

`<ref>` is a tag or a commit, short (7 characters or more) or full.

```powershell
uvx --from aind-clabe clabe versions repair --repository C:/git/My.Experiment
```

!!! warning "Update prod in place"
    Versions share prod's git repository. If its folder is deleted and cloned again, every version is broken until it
    is reset. Fetch and check out in the folder instead.

## Settings

| Variable | Default | What it does |
|---|---|---|
| `CLABE_VERSIONS_DIRECTORY` | `%LOCALAPPDATA%\clabe\experiments` | Where versions are kept |
| `CLABE_VERSIONS_KEEP` | `3` | Ready versions kept per repository, the last used ones |
