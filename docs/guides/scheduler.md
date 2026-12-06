# Scheduler Guide

> **Status:** Complete
> **Owner:** Scheduler
> **Last Updated:** 2026-11-07
> **Audience:** Operators

The Scheduler runs work on a timer. A **schedule** binds a **trigger**
(one-off, recurring, or manual) to an **action** (notify, prompt, endpoint, or
hand off to the agent worker). A **manual** schedule has no cron or one-off
trigger — it never fires on its own and is fired only by the operator's
Trigger-now button or an agent's `lifeos_schedule_trigger`/`manage_schedules`
call. Schedules are Obsidian-native: the markdown is the source of truth,
editable in your vault, and reindexed automatically when you change it.

> The Scheduler replaces the older "reminders" system. The old `/api/reminders`
> endpoints, `lifeos_reminder_*` MCP tools, and `manage_reminders` chat tool
> still work as deprecated aliases over the same store.

## Storage Format

Schedules live in `LifeOS/Scheduler/Inbox.md` as checkbox lines with stable
`<!-- id:xxxx -->` IDs and Dataview-style `[key:: value]` inline fields — the
same pattern as [Tasks](../specs/product/task-management.md). Markdown is the
source of truth; `data/scheduler_index.json` is a rebuildable cache.

```markdown
- [ ] Morning Briefing [cron:: 0 9 * * *] [tz:: America/New_York] [action:: prompt] [mtype:: prompt] <!-- id:a1b2c3 -->
- [ ] Weekly Review [cron:: 0 9 * * 6] [action:: agent] [mtype:: prompt] #cloud <!-- id:d4e5f6 -->
- [x] Pay rent [at:: 2026-06-01T09:00:00] [action:: notify] [mtype:: static] <!-- id:0a9b8c -->
- [ ] Deploy runbook [action:: agent] [mtype:: prompt] #cloud <!-- id:7f6e5d -->
```

- **Checkbox** — `[ ]` enabled, `[x]` disabled (toggle it in Obsidian to pause).
- **Trigger** — `[cron:: <expr>]` for recurring, `[at:: <ISO datetime>]` for one-off, or neither for **manual** (no self-fire — trigger it explicitly).
- **`[tz:: <IANA zone>]`** — interprets the trigger in that timezone (defaults to the configured timezone).
- **`[action:: …]`** — what fires (see below).
- **`#executor` tag** — for `action:: agent`, the executor: `#local`, `#cloud`, `#cloud-haiku`, or `#cloud-sonnet`.
- **`[bot:: <name>]`** — which Telegram bot delivers the notification (see below); omitted means the primary bot.
- **`[snoozed_until:: <ISO datetime with offset>]`** — holds off every fire until then (see [Snoozing a schedule](#snoozing-a-schedule)); omitted means not snoozed.

`endpoint` schedules carry the call itself in the line, so it is fully defined
by the vault: `[endpoint:: <METHOD> <path>]` (e.g.
`[endpoint:: POST /api/home/eero/Kid-iPad/pause]`) and, when params are
non-empty, `[params:: <compact JSON>]`. When the params JSON contains a
character the inline-field syntax can't hold (`]` or a newline), the field
instead carries a `b64:`-prefixed base64 form; parsing decodes it back to the
identical dict. Editing either field in Obsidian changes what the schedule
calls — no other configuration is needed, and a rebuilt index cache recovers
the call from these fields alone.

Agent schedules may also carry optional execution fields such as
`[persona_id:: journal]`, `[model_id:: synthetic-model]`, `[effort:: high]`,
`[host:: workstation]`, and `[working_dir:: /srv/project]`. They are explicit
handoff context and round-trip through Markdown; omitted fields retain the
worker's legacy defaults. `bot` remains delivery-only and does not select an
execution persona or provider.

An agent schedule that an agent created or edited through the API carries
`[agent_creator_session:: …]`, naming those agent sessions. Every task it
writes carries the same list, so the session that runs the task gets no more
tools than those agents have (see
[agent-worker.md § Capability inheritance](../specs/technical/agent-worker.md#capability-inheritance)).
Schedules you write yourself never carry it.

An `action:: agent` schedule may also carry its own budget: `[budget:: $2]`
(dollars — `$2`, `2`, and `2.50` are all accepted) and `[wall:: 30m]`
(wall-clock time — `30m`, `2h`, `90 min`, and `3600s` are all accepted).
Both are optional and rejected on any other action. On every fire, they're
rendered into the created task's title in the budget hint grammar the agent
worker's preflight parses (see [agent-worker.md § Budgets](../specs/product/agent-worker.md#budgets)),
so a recurring task gets a right-sized cap once instead of relying on the
worker's own defaults every time.

Editing a line in Obsidian (changing the cron, toggling the checkbox) is picked
up within ~2s by the file watcher. Markdown edits are **not** validated — a
`[bot:: <name>]` typed here is accepted as-is, and the fire-time routing warning
below is the only safety net.

Board and API changes edit the line in place: toggling a schedule changes only
its checkbox, a snooze only its `[snoozed_until:: …]` field, a fire only its
`[last:: …]` field, and so on. Fields LifeOS doesn't know, field order, and the
instruction body stay exactly as you wrote them, and a hand edit saved just
before a board change is kept rather than overwritten. If you delete a
schedule's line by hand and a board change or a fire reaches it before the
watcher reindexes, nothing is written: the schedule is dropped, the board
change answers "not found", and the fire is not delivered. When two lines
share an id, the last one is the schedule, and it is the one a board change
edits.

## Triggers

| Type | Field | Example | Fires |
|------|-------|---------|-------|
| Recurring | `[cron:: …]` | `0 9 * * 1-5` | Every weekday at 9am |
| One-off | `[at:: …]` | `2026-06-03T15:05:00` | Once, then auto-disables |
| Manual | *(neither field)* | — | Never on its own — only via Trigger now / `lifeos_schedule_trigger` / `manage_schedules` action='trigger'; stays enabled and repeatable |

Cron expressions are interpreted in the schedule's timezone and converted to UTC
internally, so "daily at 6pm" means 6pm local.

## Actions

| Action | What happens |
|--------|--------------|
| `notify` | Sends the static `message_content` via Telegram |
| `prompt` | Runs `message_content` through the full chat pipeline (with retry) and sends the result |
| `endpoint` | Calls a LifeOS API endpoint and sends the formatted result. The operator approval routes (`/api/approvals/*`) are refused when the schedule is saved and when it fires |
| `agent` | Writes an engine-assigned task into `LifeOS/Tasks/Inbox.md` so the agent worker runs it autonomously |

For `notify` and `prompt`, the Telegram message is **suppressed** when the
result is empty or a sentinel (`NO_MEETING`, `NOTHING_TO_REPORT`, …) — so
high-frequency schedules like pre-meeting prep stay quiet when there's nothing
to say.

### Notification bot

Any schedule except `action:: agent` can name the Telegram bot that delivers it,
so finance, health, or therapy content lands in its own channel instead of the
general feed. The valid names are `primary` plus whatever is *configured* —
`config/telegram_bots.json` is the registry, but an entry there counts only once
the env var named by its `token_env` is set, so a listed bot with no token is not
an accepted name. `GET /api/scheduler/bots` lists exactly those accepted names.
Both `POST /api/scheduler` and `PUT /api/scheduler/{id}` reject any other name
with a 422 that lists the accepted ones. Leaving the field unset means the
primary bot, which is what an installation with no specialized bots configured
gets.

If a stored schedule names a bot missing from the registry — usually because
the bot was renamed after the schedule was written — the notification is still
delivered from the primary bot rather than dropped, but the message carries a
routing warning naming the unresolvable bot so the misroute is visible in the
channel it lands in.

### Agent hand-off

An `action:: agent` schedule spawns autonomous work without any new executor:
when it fires it writes a task carrying the prompt as the description and the
executor tag (`#local` / `#cloud` / `#cloud-haiku` / `#cloud-sonnet` / …).
When no executor is set, the schedule retains the legacy `#agent` handoff and
uses the worker's configured default route.
The existing [agent worker](../specs/product/agent-worker.md) discovers the
task and routes it via preflight. Progress is reported through the worker's own
channel, not the scheduler.

**Tag the executor on scheduled agent work.** A schedule that fires unattended
should not stop to ask which engine to use — and since
[ADR-018](../adr/018-api-spend-requires-consent.md) an untagged task whose title
implies cloud connectors does exactly that, parking at `#agent-blocked` with a
Telegram question on every fire. Setting `#local`, `#cloud`, `#cloud-haiku`, or
`#cloud-sonnet` makes the choice explicit up front, so the run proceeds
unattended.

For **cron** (recurring) schedules the hand-off also stamps a `#sched-<id>` tag
on the task. The worker reads it on completion and appends every fire's output
to **one shared Agent Output note per schedule** (`LifeOS/Tasks/Agent Output/<schedule-slug>-<id>.md`),
newest run on top under a dated heading — rather than a new note per fire. A
one-time (`once`) agent schedule gets no such tag and produces its own one-off
note like any other engine-assigned task.

```markdown
- [ ] Weekly Review [cron:: 0 9 * * 6] [action:: agent] #cloud <!-- id:d4e5f6 -->
```

Each agent fire has a deterministic occurrence key `(schedule_id,
scheduled_for)` persisted in the shared SessionStore before the scheduler
advances the trigger. The task stores that key in its existing inline fields,
so a crash after the Markdown write or a stale scheduler lease finds the same
task and run linkage. A manual trigger uses a distinct request key; this
guards handoff creation only and does not claim exactly-once external effects.

## Creating Schedules

### Via Chat or Telegram

Just ask naturally — the orchestrator calls `manage_schedules`:

```
"every weekday at 9am, brief me on my calendar"
"every Saturday at 9am, have the cloud agent draft my weekly review"
"remind me to pay rent on the 1st at 9am"
```

### Via API

```bash
curl -X POST http://localhost:8000/api/scheduler \
  -H "Content-Type: application/json" \
  -d '{"name": "Weekly Review", "schedule_type": "cron", "schedule_value": "0 9 * * 6",
       "action": "agent", "executor": "cloud", "message_content": "Draft my weekly review"}'
```

### Via MCP Tools

`lifeos_schedule_create` / `lifeos_schedule_list` / `lifeos_schedule_update` /
`lifeos_schedule_delete` / `lifeos_schedule_trigger` — create/update each
accept the `action` and (for agent schedules) `executor` parameters, plus
`schedule_type: "manual"` to create or convert to a trigger-only schedule.
`lifeos_schedule_trigger` fires a schedule immediately — the same effect as
the operator's Trigger-now button — and is a manual schedule's only way to
ever fire.

## Managing Schedules

`POST /api/scheduler` and `PUT /api/scheduler/{id}` validate every field
they're given: an unrecognised `schedule_type` or `action` rejects the write
with a 400, and an unparsable cron expression or ISO datetime, or an
unresolvable IANA `timezone`, rejects it with a 422. Either way nothing is
saved.

Nothing is saved when a check fails. A request that changes `schedule_type`
without also sending a matching `schedule_value` is checked against the
value already stored, so a `cron` entry can't be flipped to `once` (or back)
and left pointing at a value that doesn't parse under its own type — send
the type and the new value together to convert a schedule.

- **List:** `GET /api/scheduler`, `lifeos_schedule_list`, or "list my schedules"
- **Update:** `PUT /api/scheduler/{id}`, or edit the line in Obsidian
- **Delete:** `DELETE /api/scheduler/{id}`, or "delete the … schedule"
- **Trigger now:** `POST /api/scheduler/{id}/trigger` (also `lifeos_schedule_trigger` and `manage_schedules` action='trigger') — fires immediately; for a `once` schedule this consumes it (disables it and clears its next fire), the same as if it had fired on its own. A `manual` schedule stays enabled and can be triggered again.
- **Snooze:** the `/agents` board's **Snooze** / **Unsnooze** on a Scheduled card, or `PUT` / `DELETE /api/agents/board/cards/{id}/snooze` — see below
- **Pause all:** set `enabled: false` in `LifeOS/Scheduler/Scheduler.md`

### Snoozing a schedule

A snooze sets a wake-up time on one enabled schedule, stored in its line as
`[snoozed_until:: …]`. Until then the scheduler doesn't fire it at all, and
the card sits in the board's Snoozed lane. The schedule's definition — trigger,
timezone, and enabled checkbox — is untouched, and a rebuilt index cache keeps
the snooze because it lives in the vault line.

- **Recurring:** fires that fall inside the snooze are skipped, not caught up.
  The next fire is the first slot at or after the snooze's end: a daily 9am
  schedule snoozed for two days fires at 9am on day three, then carries on as
  before.
- **One-off:** if its time falls inside the snooze, it fires once when the
  snooze ends (also after a restart, under the run-once catch-up below), then
  disables as usual. A time after the snooze's end is unaffected.
- **Manual:** has no fires to skip; the snooze only parks the card in Snoozed.
  Trigger now still fires it.
- **Unsnooze** brings the schedule back at once: its next fire is recomputed
  from now. A one-off whose time already passed during the snooze fires on the
  next tick.
- Trigger now during a recurring schedule's snooze fires once and keeps the
  snooze, so the next scheduled fire still waits for the snooze's end.
- A snooze that has passed is ignored, and the field is dropped the next time
  the schedule fires. Deleting the field in Obsidian unsnoozes it.

## Obsidian Dashboard

An auto-generated, read-only dashboard tracks every schedule.

**Location:** `LifeOS/Scheduler/Dashboard.md`

Sections:
- **Recurring** — active cron schedules with action, next fire, and last fired
- **Upcoming** — one-off schedules not yet fired
- **Recently Fired** — the last N fires with their **outcome** (sent / suppressed / handed-off / failed) and a short result snippet

The dashboard regenerates whenever a schedule is created, updated, fired, or
deleted, and is never reindexed as a source.

## Missed-fire Policy

If the server is down through a fire window, the schedule is past-due on the
next tick after startup and fires **once** (run-once catch-up; the 90s cooldown
dedupes overlapping restarts). Cron schedules then advance to their next future
slot; a missed one-off fires once and disables. Windows missed during a longer
outage are **not** replayed — at most one catch-up per schedule.

After a start the first tick waits, up to five minutes, until the API answers
its own health check and DNS resolves, so a catch-up at boot does not fire into
a server that is not listening yet or a network that is not up.

## Migration

Existing `~/.lifeos/reminders.json` entries migrate into `Scheduler/Inbox.md`
(message types map `static→notify`, `prompt→prompt`, `endpoint→endpoint`):

```bash
~/.venvs/lifeos/bin/python scripts/migrate_reminders_to_scheduler.py
```

The migration is idempotent (a `reminders.json.migrated` marker guards re-runs)
and keeps `reminders.json` as a backup.

## API Reference

See [API Reference § Scheduler & Telegram Endpoints](../specs/product/api-reference.md#scheduler--telegram-endpoints).

## Technical Details

- Schedules are defined in `LifeOS/Scheduler/Inbox.md` (source of truth); `data/scheduler_index.json` is a rebuildable cache.
- The scheduler checks for due schedules every 60 seconds.
- A watchdog watcher reindexes the Scheduler directory on external edits (~2s debounce).
- Times default to the configured timezone (`America/New_York`).
- One-off schedules auto-disable after firing.
- Implementation: `api/services/scheduler_store.py`, `api/services/scheduler_watcher.py`.

## Related Documents

- [Scheduler — Technical](../specs/technical/scheduler.md) — Engineering view: store, cache, watcher, firing internals
- [Task Management](../specs/product/task-management.md) — Tasks system (the `agent` action writes engine-assigned tasks)
- [Agent Worker](../specs/product/agent-worker.md) — Runs `action:: agent` schedules
- [API Reference](../specs/product/api-reference.md) — Scheduler API endpoint contracts
- [MCP Tools](../specs/product/mcp-tools.md) — `lifeos_schedule_*` tool contracts
- [Agent Viz](../specs/product/agent-viz.md) — The `/agents` board's Scheduled column shows entries edited here
