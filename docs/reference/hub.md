# Hub reference

Settings, enrollment and API of the hub. [The hub](../rigs/hub.md) explains what it does.

## Configure

Settings go in `docker/hub/.env` (copy `docker/hub/.env.example`). The names have no prefix because only the hub's
container sees them:

```bash
TOKEN=...                                                # the hub's own token
```

| Variable | Default | What it does |
|---|---|---|
| `TOKEN` | none | The hub's page and API require it. Set it: the hub can drive every rig it follows |
| `PORT` | `8080` | The hub's port |
| `POLL_INTERVAL` | `2` | Seconds between polls of each rig |
| `DATA_DIR` | `./hub-data` (`/data` in Docker) | Where enrolled rigs, exclusions, collected issue reports and sessions are kept |
| `REPORT_INTERVAL` | `5` | Seconds between collections of a rig's reports |
| `REPORT_RETENTION_DAYS` | none | Optional: delete reports collected longer ago; kept forever if unset |
| `SESSION_RETENTION_DAYS` | `30` | Delete sessions last seen longer ago (see [Session history](#session-history)); unset: kept |
| `SESSION_MAX_GB` | `20` | Delete the oldest sessions once their archives take more; unset: no limit |
| `HUB_DATA` | `hub-data` | Docker only: the volume (or a folder of the host) mounted at `/data` |
| `LOG_LEVEL` | `INFO` | What the hub logs to stdout: rigs enrolling, reachable or lost, runs starting and finishing, prompts waiting, reports collected |
| `ACCESS_LOG` | `false` | Also log every HTTP request |
| `COMPUTERS_URL` | `http://mpe-computers.corp.alleninstitute.org/v2.0` | The computer directory that names rigs (see [Rig names](#rig-names)); empty: none |
| `COMPUTERS_INTERVAL` | `86400` | Seconds between fetches of the computer directory |

Without Docker, run `clabe hub run` in a folder that has that `.env` (or with those variables set).

## Rigs enroll themselves

The hub has no list of rigs. Each rig's [daemon](daemon.md#hubs) enrolls itself: when it starts, and every 5 minutes
after that, it sends the hub its name and where to reach it. Adding a rig is deploying its daemon with the hub's
address:

```bash
DAEMON_CLABE_HUBS=https://hub-vm/clabe;https://other-hub          # one or more hubs
```

- The hub follows the rig at `http://<host>:<port>` from then on, polling it like any client. The rig never sends
  its status, only that it exists.
- A rig's name and host default to its computer's name, and the port is the daemon's own. Set
  `DAEMON_CLABE_ENROLL_NAME` for another name, and `DAEMON_CLABE_ENROLL_HOST` when the hub cannot reach the rig by
  its computer's name (e.g. a hub in Docker on the same PC: `host.docker.internal`).
- Enrolling needs no secret, so a rig can enroll with any number of hubs. A hub that restarted, moved or lost its
  data fills up again within minutes, without touching the rigs.
- **Moves are confirmed.** A known rig that enrolls from another address shows **moved**, with both addresses. Until
  someone clicks **Confirm move** on its card (or `POST /api/hub/rigs/<id>/confirm`), the hub does not poll it, send
  it its token or forward requests to it. A machine cannot take over a rig's name and collect its token or answers.
  A rig that comes back to its confirmed address is followed again without a click.
- **Remove** a rig with the bin on its card (or `DELETE /api/hub/rigs/<id>`). A rig whose daemon still enrolls with
  this hub comes back within minutes; **Remove and exclude** keeps it out.
- **Exclude** rigs with glob patterns (`BEH.*`, `rig-3`, `wxvs-*`), matched without case against a rig's name and its
  host. Excluding removes the matching rigs and refuses them when they enroll, until the exclusion is removed.
  Manage exclusions under **Rigs ▸ Excluded** on the page, or with the API below.
- Enrolled rigs and exclusions are kept in `<DATA_DIR>/hub.db`, with the issue reports.

### Rig names

The hub names each rig PC from a computer directory, looked up by the hostname the daemon reports. The directory
answers `{"comp_ids": {"<comp_id>": {"hostname": ..., "rig_id": ...}}}`.

- A card's title is the PC's `comp_id`. Cards are grouped by `rig_id`, four to a row.
- The directory is fetched when the hub starts, then once a day. **Settings ▸ Rig names ▸ Fetch now** (or
  `POST /api/hub/computers/refresh`) fetches it at once.
- It is optional. A PC the directory does not list, or every PC when it is unset or unreachable, is titled by its
  hostname and grouped under **Other**. A failed fetch keeps the names fetched before and is retried after 10
  minutes.
- **Jump to** (`Ctrl+K`) finds a rig by its `comp_id`, `rig_id`, hostname, name in the hub or IP.

### Rig tokens

A rig with a `DAEMON_CLABE_TOKEN` requires it from every client, the hub included. Enter it in the hub with **Enter token…**
in the rig card's **⋯** menu (or `PUT /api/hub/rigs/<id>/token`). People using the hub only need the hub's `TOKEN`: the hub
presents each rig's token for them.

- A rig that refuses the hub's token shows **needs token**.
- The page and the API never show a token back, only whether one is entered (**Change token…**).
- Tokens are kept in `hub.db` as plain text: the hub must send them to the rigs. Protect the data volume like the
  `.env` file.
- Enrolling again keeps a rig's token. Removing a rig deletes it.

## The page

| Tab | Shows |
|---|---|
| **Rigs** | The runs waiting for an answer, the clabe each rig runs, and a card per rig |
| **Sessions** | The sessions running now, and every session the hub has seen, as a table or as a day's **Timeline** |
| **Needs a look** | What did not complete lately: repeated failures and rigs failing in a row |
| **Reports** | The issue reports, opening on the **New** ones (to triage) |
| **Settings** | Theme, times, notifications, and about the hub |

- **Runs waiting.** On every tab but Rigs, a bar lists the runs waiting for an answer, with a link to answer each.
- **clabe on the rigs.** The daemons' clabe by version. Rigs on an older clabe than the hub are flagged, with the
  command that updates one (`clabe daemon deploy --version <hub's>`) and a filter on them.
- **A rig's card** shows its clabe (flagged ↑ when older than the hub's), what it runs and the step, links to its page
  and its sessions, stops its run (after a confirmation), and says when its latest two or more sessions did not
  complete. Its **⋯** menu enters its token, restarts its daemon and removes it.
- **Needs a look** groups the sessions of the last day, 7 or 30 days that did not complete by rig, experiment and
  the step they stopped at, where it happened twice or more, and lists the rigs whose latest sessions all did not
  complete. A group's **Sessions** lists those sessions only.
- **Timeline.** One row per rig, each session a bar from its start to its end, coloured by how it ended; the
  stretches it waited on a prompt and its rig was offline are marked on it. A bar opens the session.
- **Filters.** A rig or a subject in the sessions table filters on it. Counts by status sit above the table; a count
  filters on its status. Addresses keep the filters (`/?tab=sessions&rig=<id>&subject=<id>&view=timeline`).
- Clicking the tab already shown takes it back to its start.
- **Notifications** (**Settings**, kept in the browser) tell this browser, while the hub's page is open, when a run
  waits for an answer longer than a chosen time, a run fails or is aborted, or a rig goes offline during a run.

## Issue reports

The hub collects the reports filed on each rig ("Report an issue"). It downloads each report, stores it, and only then
deletes it on the rig. If a report with the same id is already stored, the hub deletes it on the rig without storing
it again. A failed collection is retried at the next poll.

| Kept in | What |
|---|---|
| `<DATA_DIR>/hub.db` | SQLite: one row per report (its `report.json`, rig id, received time, status, size) |
| `<DATA_DIR>/reports/<id>.zip` | The report's zip, as collected |

- In Docker, `DATA_DIR` is `/data`, the volume `hub_hub-data` (or the folder `HUB_DATA`). It survives
  `docker compose down`, `up` and rebuilds.
- `docker compose down -v` deletes the volume: every report, enrolled rig and exclusion in it.
- Delete reports from the page or the API. `REPORT_RETENTION_DAYS` deletes old reports at start and then every hour.
- Each report has its own address (`/?tab=reports&report=<id>`): **Copy link** on the report copies it to share.
  Whoever opens it signs in if the hub has a token, then sees the report.

## Session history

The hub keeps a record of every session its rigs run, whether it went well or not, so a past session can be looked
into: what ran, how far it got, how it ended, and who closed it. Open **Sessions** on the hub's page.

Each session is put together from two sources, joined by the run's id:

- **What the hub saw.** At every poll, the hub notes the state of each rig's run. A new entry goes in the session's
  timeline when it changes: running, waiting (on a prompt, with its question), closing (its closing screen, with its
  deadline), closed (and by whom: `local`, `window`, `timeout`, `daemon`, a browser), ended (its process is gone), and
  the rig going offline or coming back. This is how a session that never ended properly (a rig that died, a run left
  at its closing screen) still shows where it stopped.
- **The rig's archive.** When a run's process is gone, however it ended, the rig's daemon zips its records
  (`run.json`, `events.jsonl`, `outputs.jsonl`, `launcher.log`, `repository-state.json`, `session.json`, the end of
  the daemon's log, `rig.json` and `archive.json`; not its artifacts). The hub collects it like a report: it
  downloads it, stores it, then deletes it on the rig. The archive says how the session ended: `completed`,
  `aborted`, `failed`, or, when the run recorded no outcome, `stopped` (by the daemon) or `crashed`. Until it arrives,
  a session whose process is gone shows the outcome a poll saw; if none did, `completed` when the daemon reports exit
  code 0, else `ended`. Runs on clabe before 0.18.3 send no archive.

Runs launched by the daemon and runs started from a terminal that announce themselves to it are archived. A rig keeps
its archives under `%LOCALAPPDATA%\clabe\sessions` (`DAEMON_CLABE_SESSIONS_DIRECTORY`) until the hub collects them;
beyond `DAEMON_CLABE_SESSIONS_MAX_BYTES` (2 GB) the oldest are deleted there.

| Kept in | What |
|---|---|
| `<DATA_DIR>/hub.db` | SQLite: one row per session (rig, experiment, subject, status, times, size) and its timeline |
| `<DATA_DIR>/sessions/<run_id>.zip` | The session's archive, as collected |
| `<DATA_DIR>/sessions/<run_id>.json` | The session's row and timeline, rewritten as they change |

- Sessions last seen more than `SESSION_RETENTION_DAYS` (30) days ago are deleted, then the oldest while their
  archives take more than `SESSION_MAX_GB` (20 GB), at start and every hour. A session with an issue report stored
  is kept as long as the report. A running session is never deleted for its size.
- **Reingesting.** `hub.db` is an index of the files in `sessions/`: when the hub starts, it ingests again the
  sessions whose files it does not know, from their `.json` (row and timeline), else their archive. To rebuild the
  history, or move it to another hub, copy `sessions/` into its `DATA_DIR` and restart it.
- The data survives `docker compose down`, `up` and rebuilds (the volume `hub_hub-data`). Set `HUB_DATA` to a folder of
  the host to keep it outside Docker's volumes, where `docker compose down -v` does not delete it.
- A report about a session links to it, and the session lists its reports (`run_id`).

## API

Interactive docs at `/docs`.

| Endpoint | Does |
|---|---|
| `GET /api/hub/rigs` | Every rig, as last polled (with its live `session`) |
| `GET /api/hub/inbox` | Rigs waiting for an answer |
| `POST /api/hub/refresh` | Poll now (and collect reports) |
| `GET /api/hub/computers` | The computer directory: `{url, computers, fetched_at, error}` |
| `POST /api/hub/computers/refresh` | Fetch the computer directory now |
| `POST /api/hub/enroll` | A rig enrolls: `{"id", "host", "port", "clabe_version"}` (no token); 403 if excluded |
| `DELETE /api/hub/rigs/{id}` | Remove a rig and its token (it comes back if it enrolls again) |
| `POST /api/hub/rigs/{id}/confirm` | Confirm a rig's move to the address it enrolled from |
| `PUT /api/hub/rigs/{id}/token` | `{"token": "..."}`: the rig's `DAEMON_CLABE_TOKEN`; `null` deletes it |
| `PUT /api/hub/rigs/{id}/frontend` | `{"frontend": "none" \| "tui" \| "browser"}`: what the rig's page offers next |
| `POST /api/hub/rigs/{id}/revive` | `{"username", "password"}`: restart its daemon over SSH |
| `GET /api/hub/exclusions` | The exclusions: `[{pattern, comment, added_at}]` |
| `POST /api/hub/exclusions` | `{"pattern", "comment"}`: exclude → `{exclusion, removed}` (the rigs removed) |
| `DELETE /api/hub/exclusions?pattern=...` | Remove an exclusion |
| `GET /api/hub/reports` | Reports: `rig`, `experiment`, `status`, `run_id`, `q` (text anywhere), `sort`, `order`, `limit`, `offset` → `{total, items}` |
| `GET /api/hub/reports/{id}` | One report |
| `PATCH /api/hub/reports/{id}` | `{"status": "new" \| "looking" \| "closed"}` |
| `DELETE /api/hub/reports/{id}` | Delete one |
| `POST /api/hub/reports/delete` | `{"ids": [...]}`: delete several → `{deleted}` |
| `GET /api/hub/reports/{id}/zip` | Its zip |
| `GET /api/hub/reports/{id}/files` | Its files: `[{path, size}]` |
| `GET /api/hub/reports/{id}/files/{path}` | A file's text (up to 20 MB) |
| `GET /api/hub/sessions` | Sessions: `rig`, `experiment`, `subject`, `status`, `step` (where it was last), `problems=true` (did not complete), `since`, `until` (last seen), `q`, `sort`, `order`, `limit`, `offset` → `{total, items, counts}` (`counts`: by status, every filter but `status`) |
| `GET /api/hub/sessions/activity?since=&until=` | The sessions in a window (31 days at most), with the stretches each spent running, waiting, closing or offline |
| `GET /api/hub/sessions/problems?since=` | What did not complete (default: the last 7 days), by rig, experiment and step, and the rigs failing in a row |
| `GET /api/hub/sessions/usage` | How many sessions are kept, their size, and the limits |
| `GET /api/hub/sessions/{run_id}` | One session, with its `timeline` |
| `DELETE /api/hub/sessions/{run_id}` | Delete one |
| `POST /api/hub/sessions/delete` | `{"ids": [...]}`: delete several → `{deleted}` |
| `GET /api/hub/sessions/{run_id}/zip` | Its archive |
| `GET /api/hub/sessions/{run_id}/files` | Its archive's files: `[{path, size}]` |
| `GET /api/hub/sessions/{run_id}/files/{path}` | A file's text (up to 20 MB) |
| `POST /api/hub/inspect` | Open an export without storing it (zip as body or form `file`) → `{inspect_id, files, report}` |
| `GET /api/hub/inspect/{inspect_id}/files/{path}` | A file of it (kept 1 h after last use) |
| `POST /api/login`, `POST /api/logout` | Sign a browser in (`{"token"}`: sets a cookie) or out |
| `/mcp` | MCP (streamable HTTP), with the hub's token |
| `/rigs/<id>/...` | That rig's daemon, e.g. `/rigs/rig-3/run/api/events` |
