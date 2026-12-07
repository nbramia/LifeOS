"""
Scheduler Store and Scheduler for LifeOS.

A *schedule* binds a trigger to an **action**. The trigger is a one-off
``at``, a recurring ``cron``, or ``manual`` — no trigger at all, so it never
fires on its own and is fired only by ``POST /api/scheduler/{id}/trigger``
(the board's Trigger-now button, or an agent's ``lifeos_schedule_trigger``/
``manage_schedules`` call). When a schedule fires it can:

- ``notify``   — send a static message via Telegram (legacy ``static``)
- ``prompt``   — run a prompt through the full LifeOS chat pipeline and send the result
- ``endpoint`` — call a LifeOS API endpoint and send the formatted result
- ``agent``    — hand work off to the agent worker

Source of truth: ``LifeOS/Scheduler/Inbox.md`` in the vault. Schedules are
checkbox lines with stable ``<!-- id:xxxx -->`` IDs and Dataview-style
``[key:: value]`` inline fields, exactly like tasks — so they can be viewed
and edited in Obsidian and a watcher reindexes on change.

The markdown line carries the user-editable *definition* (enabled checkbox,
name, trigger, timezone, action, message type, executor tag), plus an
optional ``[snoozed_until:: …]`` wake-up time that holds off every fire
until it passes without touching the definition. The
human-editable instruction text (``message_content``) is written beneath the
line as an indented ``> `` blockquote body, so it can be read and edited in
Obsidian and round-trips back through reindexing. Indented blockquote lines
directly following a schedule line are reserved for this body — a standalone
note placed there will be absorbed into the schedule's ``message_content`` on
reindex. For ``endpoint`` schedules the route, method, and params also
round-trip through the line as ``[endpoint:: <METHOD> <path>]`` and
``[params:: <compact JSON>]`` — the vault line fully defines the call. The
computed ``next_trigger_at`` (plus run history) has no markdown representation
and lives only in a rebuildable index cache (``data/scheduler_index.json``),
merged back by ID when markdown is reindexed. The cache is never the source of
truth — it can be deleted and rebuilt from the vault. Store mutations other
than ``create`` edit only the tokens they change in the entry's current
on-disk block (see ``SchedulerStore._edit_entry``).
"""
import asyncio
import base64
import copy
import dataclasses
import json
import logging
import re
import threading
import time as _time_mod
import uuid
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import httpx
import yaml

from croniter import croniter
from zoneinfo import ZoneInfo

from config.settings import settings
from api.services.agent_board import SNOOZED_UNTIL_FIELD, is_snoozed, parse_snoozed_until
from api.services.atomic_write import atomic_write_text
from api.services.external_approval import SCHEDULED_FIRE_HEADER, is_approval_path
from api.services.markdown_lines import split_body_lines
from api.services.operation_lock import exclusive_operation_lock
from api.services.scheduler_validation import validate_entry_fields

logger = logging.getLogger(__name__)

DEFAULT_INDEX_PATH = Path(__file__).resolve().parent.parent.parent / "data" / "scheduler_index.json"

# The scheduler's first tick waits up to this long for the API to answer its
# own health check and for DNS to resolve (see SchedulerScheduler._wait_until_ready).
_STARTUP_READY_TIMEOUT_SECONDS = 300.0
_READINESS_POLL_SECONDS = 5.0
# A public name the notification path itself depends on.
_READINESS_DNS_NAME = "api.telegram.org"
# An endpoint call the API refuses (not listening yet, mid-restart) is retried
# this long before the schedule reports it did not run.
_ENDPOINT_CONNECT_RETRY_SECONDS = 120.0
_ENDPOINT_CONNECT_RETRY_POLL_SECONDS = 5.0

SCHEDULER_FOLDER = "LifeOS/Scheduler"
INBOX_FILE = "Inbox.md"
DASHBOARD_FILE = "Dashboard.md"
CONTROL_FILE = "Scheduler.md"

VALID_ACTIONS = ("notify", "prompt", "endpoint", "agent")
# `ScheduleEntry.prompt_source` when a caller other than the operator wrote
# the schedule's text: a Hermes call without an operator request for agent
# work, or an agent session.
PROMPT_SOURCE_HERMES = "hermes"
PROMPT_SOURCE_AGENT = "agent"
# Legacy message_type → action mapping (static notifications became "notify").
_LEGACY_TYPE_TO_ACTION = {"static": "notify", "prompt": "prompt", "endpoint": "endpoint"}


@dataclass
class ScheduleEntry:
    """A scheduled trigger bound to an action."""
    id: str
    name: str
    schedule_type: str  # "once", "cron", or "manual" (no trigger — fires only via the trigger endpoint)
    schedule_value: str  # ISO datetime (once) or cron expression (cron); unused for manual
    action: str = "notify"  # notify / prompt / endpoint / agent
    message_type: str = "static"  # legacy: static / prompt / endpoint
    message_content: str = ""  # static text or natural-language prompt
    endpoint_config: Optional[dict] = None  # {endpoint, method, params}
    executor: str = ""  # agent executor tag without '#': local / cloud / cloud-haiku ...
    bot: str = ""  # Telegram bot name for outbound sends (registry: config/telegram_bots.json); empty = primary
    enabled: bool = True
    created_at: str = ""
    last_triggered_at: Optional[str] = None
    next_trigger_at: Optional[str] = None
    timezone: str = ""  # resolved from settings.timezone when empty
    last_status: str = ""  # outcome of the most recent fire (sent/suppressed/handed-off/failed)
    last_result: str = ""  # short snippet of the most recent fire's result
    operation_key: str = ""  # durable external-source operation identity
    # Optional canonical execution context.  These are internal schedule
    # fields that round-trip through Markdown; omitted values preserve legacy
    # routing/defaults and bot remains delivery-only.
    persona_id: str = ""
    model_id: str = ""
    effort: str = ""
    host: str = ""
    working_dir: str = ""
    # Optional budget an `action:: agent` schedule hands its created task on
    # every fire, rendered into the task's title as the hint grammar the
    # agent worker's preflight parses (see `_hand_off_to_agent`). Round-trip
    # through Markdown as `[budget:: …]` / `[wall:: …]`; omitted means no
    # override — the task falls back to the worker's own defaults.
    budget_dollars: Optional[float] = None
    wall_seconds: Optional[int] = None
    # Optional wake-up time (ISO-8601 with a UTC offset). While it is in the
    # future the scheduler does not fire the entry: fires that fall inside
    # the snooze are skipped, and the next trigger is computed from the
    # snooze's end (see `compute_next_trigger`). Round-trips through
    # Markdown as `[snoozed_until:: …]`; the definition fields above are
    # untouched by a snooze.
    snoozed_until: Optional[str] = None
    # The agent sessions that created or last changed this `action:: agent`
    # schedule, comma-separated; empty for an operator schedule. Stamped by
    # the schedule API from `X-LifeOS-Agent-Session`, round-trips through
    # Markdown as `[agent_creator_session:: …]`, and is copied onto every task
    # the schedule writes so the worker gives that task's session no more
    # than those agents have (`agent_worker/session_capabilities.py`).
    agent_creator_session: str = ""
    # Who wrote this schedule's text when it was not the operator:
    # `PROMPT_SOURCE_HERMES` (a Hermes call the agent-work approval gate
    # judged without an operator request for agent work) or
    # `PROMPT_SOURCE_AGENT` (an agent session's write); empty when the
    # operator wrote it. Stamped only by the schedule API, on a create or a
    # write of `message_content`, never from a request body; only an
    # operator write of the text clears it. Round-trips through Markdown as
    # `[prompt_source:: …]`. A `prompt` schedule so stamped runs its text as
    # a turn that is not the operator's own words (`chat_via_api_with_log`
    # `operator_turn=False`), so agent work it asks for is parked.
    prompt_source: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "ScheduleEntry":
        return cls(**{k: data[k] for k in cls.__dataclass_fields__ if k in data})


def _once_trigger_utc(schedule_value: str, tz_name: str, *, label: str = "") -> Optional[datetime]:
    """A ``once`` schedule's fire time in UTC (a naive value is read in
    ``tz_name``), or None when it doesn't parse."""
    try:
        trigger_time = datetime.fromisoformat(schedule_value)
        if trigger_time.tzinfo is None:
            trigger_time = trigger_time.replace(tzinfo=ZoneInfo(tz_name))
        return trigger_time.astimezone(timezone.utc)
    except (ValueError, TypeError) as e:
        logger.warning(f"Invalid datetime for schedule {label}: {e}")
        return None


def compute_next_n_triggers(
    schedule_type: str, schedule_value: str, tz_name: str, count: int = 1, *, label: str = "",
    not_before: Optional[datetime] = None,
) -> list[str]:
    """
    Compute up to ``count`` upcoming UTC trigger times for a schedule_type/
    schedule_value/timezone, most-imminent first.

    For cron expressions, times are interpreted in ``tz_name`` and converted
    to UTC, so "daily at 6pm" means 6pm local, not 6pm UTC. For ``once``, at
    most one time comes back — ``schedule_value`` itself, converted to UTC,
    when it's still in the future, else an empty list. ``label`` names the
    schedule in log output only (e.g. its id); an entry with none yet (a
    preview request that hasn't been saved) passes an empty string.
    ``not_before`` (an aware datetime later than now, e.g. a snooze's end)
    moves the cron search start there, inclusive: a slot exactly at
    ``not_before`` is returned.
    """
    now_utc = datetime.now(timezone.utc)

    if schedule_type == "once":
        trigger_time_utc = _once_trigger_utc(schedule_value, tz_name, label=label)
        if trigger_time_utc is not None and trigger_time_utc > now_utc:
            return [trigger_time_utc.isoformat()]
        return []  # past or unparseable one-time schedule

    elif schedule_type == "cron":
        try:
            tz = ZoneInfo(tz_name)
            start = datetime.now(tz)
            if not_before is not None and not_before > now_utc:
                # croniter's get_next is exclusive of its start; backing off
                # one second makes a slot exactly at not_before eligible.
                # A sub-second not_before is rounded up first, so a slot
                # strictly before it is never chosen.
                if not_before.microsecond:
                    not_before = not_before.replace(microsecond=0) + timedelta(seconds=1)
                start = (not_before - timedelta(seconds=1)).astimezone(tz)
            cron = croniter(schedule_value, start)
            triggers = []
            for _ in range(max(count, 0)):
                next_time_local = cron.get_next(datetime)
                if next_time_local.tzinfo is None:
                    next_time_local = next_time_local.replace(tzinfo=tz)
                triggers.append(next_time_local.astimezone(timezone.utc).isoformat())
            return triggers
        except (ValueError, KeyError) as e:
            logger.error(
                f"Invalid cron expression for schedule {label}: "
                f"{schedule_value} - {e}"
            )
            return []

    return []


def _missed_while_down(entry: ScheduleEntry, prior: Optional[ScheduleEntry]) -> bool:
    """Whether ``prior`` (the cached copy) holds a pending fire time that has
    passed, for an unchanged schedule that is not snoozed."""
    if prior is None or not prior.next_trigger_at:
        return False
    if (entry.schedule_type, entry.schedule_value) != (prior.schedule_type, prior.schedule_value):
        return False
    if is_entry_snoozed(entry):
        return False
    try:
        due = datetime.fromisoformat(prior.next_trigger_at)
    except (ValueError, TypeError):
        return False
    if due.tzinfo is None:
        due = due.replace(tzinfo=timezone.utc)
    return due <= datetime.now(timezone.utc)


def is_entry_snoozed(entry: ScheduleEntry, now: Optional[datetime] = None) -> bool:
    """True while the entry's ``snoozed_until`` is in the future. A past,
    missing, unparseable, or offset-less value is ignored."""
    return is_snoozed({SNOOZED_UNTIL_FIELD: entry.snoozed_until}, now)


def compute_next_trigger(entry: ScheduleEntry) -> Optional[str]:
    """
    Compute the next trigger time for a schedule.

    For cron expressions, times are interpreted in the schedule's timezone
    (defaults to settings.timezone) and converted to UTC for storage, so
    "daily at 6pm" means 6pm local, not 6pm UTC.

    Snooze: a cron schedule computes from the snooze's end while the snooze
    is in the future, so every slot inside the snooze is skipped and the
    first slot at or after its end is next. A ``once`` schedule whose fire
    time falls at or before the snooze's end fires once at the snooze's end
    instead — and still does when the snooze ended while the server was
    down, following the run-once catch-up policy in `get_due_reminders`. A
    snooze never changes a ``manual`` schedule's (absent) next fire.
    """
    tz_name = entry.timezone or settings.timezone
    snooze_end = parse_snoozed_until(entry.snoozed_until)
    if entry.schedule_type == "once" and snooze_end is not None:
        at_utc = _once_trigger_utc(entry.schedule_value, tz_name, label=entry.id)
        if at_utc is not None and at_utc <= snooze_end:
            return snooze_end.isoformat()
    triggers = compute_next_n_triggers(
        entry.schedule_type, entry.schedule_value, tz_name,
        count=1, label=entry.id, not_before=snooze_end,
    )
    return triggers[0] if triggers else None


def _format_cron_human(cron_expr: str, tz_name: str = "") -> str:
    """Convert a cron expression to a human-readable string with timezone."""
    tz_name = tz_name or settings.timezone
    parts = cron_expr.split()
    if len(parts) < 5:
        return cron_expr
    minute, hour, _, _, dow = parts

    tz_abbrev = "ET" if "New_York" in tz_name else tz_name.split("/")[-1]

    dow_map = {"*": "daily", "1-5": "weekdays", "0,6": "weekends",
               "0": "Sun", "1": "Mon", "2": "Tue", "3": "Wed",
               "4": "Thu", "5": "Fri", "6": "Sat"}
    day_str = dow_map.get(dow, dow)

    if minute.startswith("*/"):
        interval = minute[2:]
        if "-" in hour:
            h_start, h_end = hour.split("-", 1)
            try:
                hs = int(h_start)
                he = int(h_end)
                s_ampm = "AM" if hs < 12 else "PM"
                e_ampm = "AM" if he < 12 else "PM"
                hs12 = hs % 12 or 12
                he12 = he % 12 or 12
                return f"{day_str} every {interval}m, {hs12}{s_ampm}–{he12}{e_ampm} {tz_abbrev}"
            except ValueError:
                pass
        return f"{day_str} every {interval}m {tz_abbrev}"

    try:
        h = int(hour)
        m = int(minute)
        ampm = "AM" if h < 12 else "PM"
        h12 = h % 12 or 12
        time_str = f"{h12}:{m:02d} {ampm}"
    except ValueError:
        return cron_expr

    return f"{day_str} at {time_str} {tz_abbrev}"


def _format_dt_short(iso_str: str, tz_name: str = "") -> str:
    """Format an ISO datetime string to a short display in local timezone."""
    tz_name = tz_name or settings.timezone
    try:
        dt = datetime.fromisoformat(iso_str)
        tz = ZoneInfo(tz_name)
        if dt.tzinfo is not None:
            dt = dt.astimezone(tz)
        else:
            dt = dt.replace(tzinfo=tz)
        return dt.strftime("%b %d, %I:%M %p")
    except (ValueError, TypeError):
        return iso_str or "—"


# ======================================================================
# Markdown round-trip (mirrors task_manager._format/_parse)
# ======================================================================

_INLINE_FIELD_RE = re.compile(r'\[(\w+)::\s*([^\]]*)\]')
_TAG_RE = re.compile(r'#([\w-]+)')
_ID_RE = re.compile(r'<!--\s*id:(\w+)\s*-->')
_CHECKBOX_RE = re.compile(r'^- \[(.)\]\s+(.*)$')
# Instruction-text body: an indented blockquote line beneath a schedule line.
_BODY_LINE_RE = re.compile(r'^\s+>\s?(.*)$')
_BODY_INDENT = "    "
_PARAMS_B64_PREFIX = "b64:"

# `[budget:: …]` accepts "$2", "2", or "2.50"; `[wall:: …]` accepts "30m",
# "2h", "90 min", or "3600s". Both are written back in a single canonical
# spelling (see `_format_budget_dollars`/`_format_wall_seconds`) regardless
# of which accepted spelling was read, so a second parse → format round trip
# is always a no-op.
_BUDGET_DOLLARS_RE = re.compile(r'^\$?\s*(\d+(?:\.\d+)?)$')
_WALL_DURATION_RE = re.compile(
    r'^(\d+(?:\.\d+)?)\s*(h|hr|hrs|hour|hours|m|min|mins|minute|minutes|s|sec|secs|second|seconds)$',
    re.IGNORECASE,
)


def _parse_budget_dollars(raw: str) -> float:
    """Parse a `[budget:: …]` value ("$2", "2", "2.50") to dollars. Raises
    ValueError on anything else."""
    m = _BUDGET_DOLLARS_RE.match(raw.strip())
    if not m:
        raise ValueError(f"invalid budget amount: {raw!r}")
    return float(m.group(1))


def _format_budget_dollars(value: float) -> str:
    """Canonical `[budget:: …]` spelling: no trailing zeros (e.g. 2.0 -> "$2")."""
    text = f"{value:.2f}".rstrip("0").rstrip(".") or "0"
    return f"${text}"


def _parse_wall_seconds(raw: str) -> int:
    """Parse a `[wall:: …]` value ("30m", "2h", "90 min", "3600s") to whole
    seconds. Raises ValueError on anything else."""
    m = _WALL_DURATION_RE.match(raw.strip())
    if not m:
        raise ValueError(f"invalid wall duration: {raw!r}")
    amount = float(m.group(1))
    unit = m.group(2).lower()
    if unit.startswith("h"):
        seconds = amount * 3600
    elif unit.startswith("m"):
        seconds = amount * 60
    else:
        seconds = amount
    return int(round(seconds))


def _format_wall_seconds(seconds: int) -> str:
    """Canonical `[wall:: …]` spelling: the largest unit that divides evenly."""
    if seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    if seconds % 60 == 0:
        return f"{seconds // 60}m"
    return f"{seconds}s"


def _budget_hint_suffix(entry: ScheduleEntry) -> str:
    """Render an `action:: agent` schedule's own budget into the hint
    grammar the agent worker's preflight parses from a task title (see
    docs/specs/product/agent-worker.md § Budgets: "max $2.00" / "30 min"),
    so a created task inherits the schedule's budget. Empty when neither
    field is set.
    """
    hints = []
    if entry.budget_dollars is not None:
        hints.append(f"max ${entry.budget_dollars:.2f}")
    if entry.wall_seconds is not None:
        hints.append(f"{round(entry.wall_seconds / 60)} min")
    return f" ({', '.join(hints)})" if hints else ""


def _encode_params(params: dict) -> str:
    """Compact JSON for the ``[params:: …]`` inline field.

    The inline-field syntax cannot hold ``]`` or a newline, so when the
    compact JSON contains either, it is base64-encoded and marked with the
    ``b64:`` prefix instead.
    """
    compact = json.dumps(params, separators=(",", ":"), default=str)
    if "]" in compact or "\n" in compact:
        return _PARAMS_B64_PREFIX + base64.b64encode(compact.encode("utf-8")).decode("ascii")
    return compact


def _decode_params(raw: str) -> dict:
    """Inverse of ``_encode_params``. Raises ValueError/TypeError on malformed input."""
    if raw.startswith(_PARAMS_B64_PREFIX):
        decoded = base64.b64decode(
            raw[len(_PARAMS_B64_PREFIX):].encode("ascii"), validate=True
        ).decode("utf-8")
        parsed = json.loads(decoded)
    else:
        parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("params must be a JSON object")
    return parsed


def _format_entry_line(entry: ScheduleEntry) -> str:
    """ScheduleEntry → Dataview-style markdown line (lossless for definition fields)."""
    symbol = " " if entry.enabled else "x"
    parts = [f"- [{symbol}] {entry.name}"]

    if entry.schedule_type == "cron":
        parts.append(f"[cron:: {entry.schedule_value}]")
    elif entry.schedule_type == "once":
        parts.append(f"[at:: {entry.schedule_value}]")
    # manual: no trigger field — it fires only via the trigger endpoint.
    if entry.timezone:
        parts.append(f"[tz:: {entry.timezone}]")
    parts.append(f"[action:: {entry.action}]")
    parts.append(f"[mtype:: {entry.message_type}]")
    if entry.action == "endpoint" and entry.endpoint_config:
        method = (entry.endpoint_config.get("method") or "GET").upper()
        path = entry.endpoint_config.get("endpoint", "")
        parts.append(f"[endpoint:: {method} {path}]")
        params = entry.endpoint_config.get("params") or {}
        if params:
            parts.append(f"[params:: {_encode_params(params)}]")
    if entry.bot:
        parts.append(f"[bot:: {entry.bot}]")
    if entry.executor:
        parts.append(f"#{entry.executor}")
    if entry.created_at:
        parts.append(f"[created:: {entry.created_at}]")
    if entry.last_triggered_at:
        parts.append(f"[last:: {entry.last_triggered_at}]")
    if entry.operation_key:
        parts.append(f"[operation_key:: {entry.operation_key}]")
    if entry.budget_dollars is not None:
        parts.append(f"[budget:: {_format_budget_dollars(entry.budget_dollars)}]")
    if entry.wall_seconds is not None:
        parts.append(f"[wall:: {_format_wall_seconds(entry.wall_seconds)}]")
    if entry.snoozed_until:
        parts.append(f"[{SNOOZED_UNTIL_FIELD}:: {entry.snoozed_until}]")
    for key in ("persona_id", "model_id", "effort", "host", "working_dir", "agent_creator_session",
                "prompt_source"):
        value = getattr(entry, key, "")
        if value:
            parts.append(f"[{key}:: {value}]")
    parts.append(f"<!-- id:{entry.id} -->")
    return " ".join(parts)


def _parse_entry_line(line: str) -> Optional[ScheduleEntry]:
    """Parse one checkbox line into a ScheduleEntry, or None if not a schedule line."""
    m = _CHECKBOX_RE.match(line)
    if not m:
        return None
    symbol, rest = m.group(1), m.group(2)

    fields = {fm.group(1): fm.group(2).strip() for fm in _INLINE_FIELD_RE.finditer(rest)}

    # A schedule line must carry a trigger field, or — for a manual
    # schedule, which has none — an action field; a bare checkbox line with
    # neither is not a schedule at all.
    if "cron" in fields:
        schedule_type, schedule_value = "cron", fields["cron"]
    elif "at" in fields:
        schedule_type, schedule_value = "once", fields["at"]
    elif "action" in fields:
        schedule_type, schedule_value = "manual", ""
    else:
        return None

    id_match = _ID_RE.search(rest)
    entry_id = id_match.group(1) if id_match else uuid.uuid4().hex[:8]

    # Strip the id comment and inline fields before scanning for tags, so a
    # `#` inside a field value (e.g. endpoint params or path) is never
    # mistaken for an executor tag.
    stripped = _ID_RE.sub("", rest)
    stripped = _INLINE_FIELD_RE.sub("", stripped)
    tags = _TAG_RE.findall(stripped)
    executor = tags[0] if tags else ""

    # Name = leading text with inline fields, tags and id comment removed.
    name = re.sub(r'#[\w-]+', "", stripped).strip()

    action = fields.get("action") or "notify"
    message_type = fields.get("mtype") or "static"

    endpoint_config = None
    params_malformed = False
    if "endpoint" in fields:
        method, _, path = fields["endpoint"].partition(" ")
        params: dict = {}
        if "params" in fields:
            try:
                params = _decode_params(fields["params"])
            except (ValueError, TypeError):
                params_malformed = True
                params = {}
        endpoint_config = {"endpoint": path, "method": method.upper(), "params": params}

    budget_dollars = None
    if "budget" in fields:
        try:
            budget_dollars = _parse_budget_dollars(fields["budget"])
        except ValueError:
            logger.warning("Malformed budget field for schedule %s: %r", entry_id, fields["budget"])

    wall_seconds = None
    if "wall" in fields:
        try:
            wall_seconds = _parse_wall_seconds(fields["wall"])
        except ValueError:
            logger.warning("Malformed wall field for schedule %s: %r", entry_id, fields["wall"])

    entry = ScheduleEntry(
        id=entry_id,
        name=name,
        schedule_type=schedule_type,
        schedule_value=schedule_value,
        action=action,
        message_type=message_type,
        endpoint_config=endpoint_config,
        executor=executor,
        bot=fields.get("bot", ""),
        enabled=(symbol == " "),
        created_at=fields.get("created", ""),
        last_triggered_at=fields.get("last") or None,
        timezone=fields.get("tz", ""),
        operation_key=fields.get("operation_key", ""),
        budget_dollars=budget_dollars,
        wall_seconds=wall_seconds,
        snoozed_until=fields.get(SNOOZED_UNTIL_FIELD) or None,
        persona_id=fields.get("persona_id", ""),
        model_id=fields.get("model_id", ""),
        effort=fields.get("effort", ""),
        host=fields.get("host", ""),
        working_dir=fields.get("working_dir", ""),
        agent_creator_session=fields.get("agent_creator_session", ""),
        prompt_source=fields.get("prompt_source", ""),
    )
    if params_malformed:
        logger.warning(f"Malformed params field for schedule {entry_id}; falling back to cache")
        entry._params_malformed = True
    return entry


def _format_entry_block(entry: ScheduleEntry) -> list[str]:
    """ScheduleEntry → its markdown checkbox line plus an indented ``> ``
    blockquote body carrying the human-editable ``message_content`` (one line
    per content line, split at every boundary ``str.splitlines()`` reads, so
    each body line keeps its prefix). Empty content emits no body lines.
    """
    lines = [_format_entry_line(entry)]
    if entry.message_content:
        for content_line in split_body_lines(entry.message_content):
            lines.append(f"{_BODY_INDENT}> {content_line}" if content_line else f"{_BODY_INDENT}>")
    return lines


def _iter_entry_blocks(lines: list[str]):
    """Yield ``(start, end, entry)`` for each schedule block in ``lines``.

    ``end`` is exclusive and includes any indented blockquote body lines that
    immediately follow the checkbox line; the body is attached to the entry's
    ``message_content``.
    """
    i, n = 0, len(lines)
    while i < n:
        entry = _parse_entry_line(lines[i])
        if entry is None:
            i += 1
            continue
        start, j, body = i, i + 1, []
        while j < n:
            m = _BODY_LINE_RE.match(lines[j])
            if not m:
                break
            body.append(m.group(1))
            j += 1
        if body:
            entry.message_content = "\n".join(body)
        yield start, j, entry
        i = j


def _find_block_span(lines: list[str], entry_id: str) -> Optional[tuple[int, int]]:
    """Return the ``(start, end)`` line span of the block for ``entry_id``."""
    for start, end, entry in _iter_entry_blocks(lines):
        if entry.id == entry_id:
            return start, end
    return None


# A run of name text in a line whose fields, tags and id are masked with NULs.
_NAME_PIECE_RE = re.compile(r"[^\0\s](?:[^\0]*[^\0\s])?")

# Attributes that determine a schedule's next fire.
_TRIGGER_ATTRS = ("schedule_type", "schedule_value", "enabled", "timezone", "snoozed_until")

# ScheduleEntry attribute → the inline-field keys that carry it on the line.
# `enabled` (checkbox), `name` (leading text), `executor` (tag) and
# `message_content` (body) are edited by their own helpers; attributes absent
# from both (run history, next_trigger_at) have no markdown representation.
_ATTR_FIELD_KEYS = {
    "schedule_type": ("cron", "at"),
    "schedule_value": ("cron", "at"),
    "timezone": ("tz",),
    "action": ("action", "endpoint", "params"),
    "message_type": ("mtype",),
    "endpoint_config": ("endpoint", "params"),
    "bot": ("bot",),
    "created_at": ("created",),
    "last_triggered_at": ("last",),
    "operation_key": ("operation_key",),
    "budget_dollars": ("budget",),
    "wall_seconds": ("wall",),
    "snoozed_until": (SNOOZED_UNTIL_FIELD,),
    **{key: (key,) for key in (
        "persona_id", "model_id", "effort", "host", "working_dir", "agent_creator_session",
        "prompt_source",
    )},
}


def _cut_token(line: str, start: int, end: int) -> str:
    """Remove ``line[start:end]`` plus one adjoining space."""
    if start > 0 and line[start - 1] == " ":
        start -= 1
    elif end < len(line) and line[end] == " ":
        end += 1
    return line[:start] + line[end:]


def _insert_before_id(line: str, token: str) -> str:
    """Insert ``token`` just before the line's ``<!-- id:… -->`` comment."""
    pos = _ID_RE.search(line).start()
    return line[:pos] + token + " " + line[pos:]


def _set_inline_field(line: str, key: str, token: Optional[str]) -> str:
    """Set inline field ``key`` to the full ``[key:: value]`` ``token``, or
    remove it when ``token`` is None.

    Setting replaces the last occurrence in place (the one the parser reads)
    or, when the key is absent, inserts the token before the id comment.
    Removing drops every occurrence. The rest of the line is untouched.
    """
    matches = [m for m in _INLINE_FIELD_RE.finditer(line) if m.group(1) == key]
    if token is None:
        for m in reversed(matches):
            line = _cut_token(line, m.start(), m.end())
        return line
    if not matches:
        return _insert_before_id(line, token)
    last = matches[-1]
    return line[:last.start()] + token + line[last.end():]


def _executor_tag_span(line: str) -> Optional[tuple[int, int]]:
    """Span of the tag the parser reads as the executor: the first ``#tag``
    outside inline fields and the id comment."""
    masked = line
    for regex in (_INLINE_FIELD_RE, _ID_RE):
        masked = regex.sub(lambda m: " " * len(m.group(0)), masked)
    m = _TAG_RE.search(masked)
    return (m.start(), m.end()) if m else None


def _set_name(line: str, name: str) -> str:
    """Replace the name text: the first run of text outside the checkbox,
    inline fields, tags and the id comment becomes ``name``, and any later
    runs (which the parser joins into the name) are removed."""
    rest_start = _CHECKBOX_RE.match(line).start(2)
    masked = line
    for regex in (_INLINE_FIELD_RE, _ID_RE, _TAG_RE):
        masked = regex.sub(lambda m: "\0" * len(m.group(0)), masked)
    pieces = [m.span() for m in _NAME_PIECE_RE.finditer(masked, rest_start)]
    if not pieces:
        return line[:rest_start] + name + " " + line[rest_start:]
    for start, end in reversed(pieces[1:]):
        line = _cut_token(line, start, end)
    start, end = pieces[0]
    return line[:start] + name + line[end:]


def _edit_block_lines(block: list[str], target: ScheduleEntry, attrs: list[str]) -> list[str]:
    """Apply ``target``'s values for ``attrs`` to an on-disk ``block``.

    Only the tokens those attributes own change; every other field (known
    or not), field order, and the body stay byte-for-byte. Values are
    serialized by ``_format_entry_line`` so an edited line parses exactly
    like a freshly formatted one.
    """
    line = block[0]
    body = block[1:]
    formatted = {m.group(1): m.group(0) for m in _INLINE_FIELD_RE.finditer(_format_entry_line(target))}
    for attr in attrs:
        if attr == "enabled":
            symbol = line[3]
            if target.enabled and symbol != " ":
                line = line[:3] + " " + line[4:]
            elif not target.enabled and symbol == " ":
                line = line[:3] + "x" + line[4:]
        elif attr == "name":
            line = _set_name(line, target.name)
        elif attr == "executor":
            span = _executor_tag_span(line)
            if span and target.executor:
                line = line[:span[0]] + f"#{target.executor}" + line[span[1]:]
            elif span:
                line = _cut_token(line, *span)
            elif target.executor:
                line = _insert_before_id(line, f"#{target.executor}")
        elif attr == "message_content":
            body = _format_entry_block(target)[1:]
        for key in _ATTR_FIELD_KEYS.get(attr, ()):
            current = {m.group(1): m.group(2).strip() for m in _INLINE_FIELD_RE.finditer(line)}
            token = formatted.get(key)
            if token is None and key in current:
                line = _set_inline_field(line, key, None)
            elif token is not None and current.get(key) != _INLINE_FIELD_RE.match(token).group(2).strip():
                line = _set_inline_field(line, key, token)
    return [line] + body


class SchedulerStore:
    """
    CRUD store for schedules backed by ``LifeOS/Scheduler/Inbox.md``.

    Markdown is the source of truth; ``data/scheduler_index.json`` is a
    rebuildable query cache holding the full entry (including payload fields
    and computed ``next_trigger_at``). Thread-safe.

    Concurrency invariant — ``self._entries`` is **never mutated in place**.
    Writers hold ``self._lock``, build a new dict, and rebind the attribute;
    the rebind is atomic, so a lock-free reader (``get``, ``list_all``,
    ``get_due_reminders``) always sees a complete map — either wholly before or
    wholly after the write. Readers therefore take no lock: the scheduler tick
    and the API read this on hot paths, and a reader-side lock would only add
    contention. Mutating in place instead would let a reader observe a
    half-rebuilt index (a schedule that momentarily doesn't exist, so a due
    notification is silently skipped) or raise "dictionary changed size during
    iteration" mid-scan.

    For compatibility, a ``file_path=`` argument (a JSON index path)
    is accepted: it becomes the index path and its parent directory becomes an
    isolated vault root, so existing callers and tests keep working.
    """

    def __init__(
        self,
        vault_path: Optional[Path] = None,
        index_path: Optional[Path] = None,
        file_path: Optional[str] = None,
    ):
        if file_path is not None:
            # Back-compat: file_path was the JSON store; treat it as the index
            # cache and isolate the vault alongside it.
            self.index_path = Path(file_path)
            base = self.index_path.parent
        else:
            self.index_path = Path(index_path) if index_path else DEFAULT_INDEX_PATH
            base = Path(vault_path) if vault_path else Path(settings.vault_path)

        self.scheduler_dir = base / SCHEDULER_FOLDER
        self.inbox_path = self.scheduler_dir / INBOX_FILE
        self._entries: dict[str, ScheduleEntry] = {}
        # Reentrant because create_or_find_by_operation keeps the same write
        # guard while delegating its new-object branch to create().
        self._lock = threading.RLock()

        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        self.scheduler_dir.mkdir(parents=True, exist_ok=True)

        self._load()

    # ------------------------------------------------------------------
    # Load / persist
    # ------------------------------------------------------------------

    def _load(self):
        """Load the index cache; rebuild from markdown if missing/stale."""
        if self.index_path.exists():
            try:
                data = json.loads(self.index_path.read_text(encoding="utf-8"))
                loaded: dict[str, ScheduleEntry] = {}
                for item in data.get("schedules", data.get("reminders", [])):
                    entry = ScheduleEntry.from_dict(item)
                    loaded[entry.id] = entry
                self._entries = loaded
                logger.info(f"Loaded {len(self._entries)} schedules from index")
                return
            except (json.JSONDecodeError, KeyError, TypeError) as e:
                logger.warning(f"Error loading scheduler index: {e}. Rebuilding from vault.")
        self.rebuild_index()

    def _save(self):
        """Persist the index cache and regenerate the dashboard."""
        data = {
            "description": "LifeOS Scheduler Index (cache — regenerated from vault markdown)",
            "last_updated": datetime.now(timezone.utc).isoformat(),
            "schedules": [e.to_dict() for e in self._entries.values()],
        }
        atomic_write_text(self.index_path, json.dumps(data, indent=2, default=str))
        self._write_dashboard()

    # ------------------------------------------------------------------
    # Markdown helpers (operate by ID on the single Inbox.md)
    # ------------------------------------------------------------------

    def _read_inbox_lines(self) -> list[str]:
        if self.inbox_path.exists():
            return self.inbox_path.read_text(encoding="utf-8").splitlines()
        return []

    def _write_inbox_lines(self, lines: list[str]):
        atomic_write_text(self.inbox_path, "\n".join(lines) + "\n")

    def _ensure_inbox(self):
        if not self.inbox_path.exists():
            atomic_write_text(
                self.inbox_path, "---\ntype: scheduler\n---\n# Scheduler Inbox\n\n"
            )

    def _insert_block_at_top(self, block: list[str]):
        """Insert a schedule block above the first existing schedule line."""
        self._ensure_inbox()
        lines = self._read_inbox_lines()
        first_idx = next(
            (i for i, ln in enumerate(lines) if _parse_entry_line(ln) is not None),
            None,
        )
        if first_idx is None:
            lines.extend(block)
        else:
            lines = lines[:first_idx] + block + lines[first_idx:]
        self._write_inbox_lines(lines)

    def _edit_entry(self, cached: ScheduleEntry, changes_for) -> Optional[ScheduleEntry]:
        """Apply targeted edits to ``cached``'s block in Inbox.md and return
        the entry as it reads on disk afterwards. Must be called with the lock held.

        The block is re-read from the file at write time, so a hand edit made
        since the last reindex is both kept and picked up. ``changes_for`` is
        called with that current entry (disk fields, plus cached payload and
        history merged forward) and returns ``{attribute: new value}``; only
        the tokens owned by attributes whose value differs from disk change.
        The returned entry is the edited block re-parsed, with the changed
        entry's non-markdown fields merged forward; ``next_trigger_at`` is the
        caller's to set.

        When several blocks share the id, the last one is edited, matching
        the block a reindex keeps. When no block carries the id (deleted or
        re-id'd by hand), nothing is written: the entry is dropped from the
        cache and None is returned, so callers treat it as an unknown id.

        Every value a change writes into the entry line is a single-line
        value (``validate_entry_fields``); one that isn't raises
        ``ScheduleActionValidationError`` before anything is written.
        """
        lines = self._read_inbox_lines()
        found = None
        for start, end, entry in _iter_entry_blocks(lines):
            if entry.id == cached.id:
                found = (start, end, entry)
        if found is None:
            logger.info("Schedule block missing from the inbox; dropping it from the cache")
            self._entries = {k: v for k, v in self._entries.items() if k != cached.id}
            return None
        start, end, disk = found
        current = copy.copy(disk)
        self._merge_prior(current, cached)
        changes = changes_for(current)
        target = dataclasses.replace(current, **changes)
        attrs = [attr for attr in changes if getattr(disk, attr) != getattr(target, attr)]
        validate_entry_fields({attr: getattr(target, attr) for attr in attrs})
        block = _edit_block_lines(lines[start:end], target, attrs)
        if block != lines[start:end]:
            self._write_inbox_lines(lines[:start] + block + lines[end:])
        _s, _e, refreshed = next(_iter_entry_blocks(block))
        self._merge_prior(refreshed, target)
        return refreshed

    def _commit(self, entry: ScheduleEntry):
        """Swap ``entry`` into the cache and persist it. Lock held."""
        self._entries = {**self._entries, entry.id: entry}
        self._save()

    def _remove_block(self, entry_id: str):
        lines = self._read_inbox_lines()
        span = _find_block_span(lines, entry_id)
        if span is None:
            return
        start, end = span
        self._write_inbox_lines(lines[:start] + lines[end:])

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------

    def create(self, action: Optional[str] = None, _log_content: bool = True, **kwargs) -> ScheduleEntry:
        """Create a schedule at the top of Inbox.md. Raises
        ``ScheduleActionValidationError`` when a value written into the entry
        line isn't a single-line value (``validate_entry_fields``)."""
        with self._lock:
            # Default action from legacy message_type when not given explicitly.
            if action is None:
                action = _LEGACY_TYPE_TO_ACTION.get(kwargs.get("message_type", "static"), "notify")
            validate_entry_fields({**kwargs, "action": action})
            entry = ScheduleEntry(
                id=uuid.uuid4().hex[:8],
                created_at=datetime.now(timezone.utc).isoformat(),
                action=action,
                **kwargs,
            )
            # The cached entry reads exactly as its body will be re-read.
            entry.message_content = "\n".join(split_body_lines(entry.message_content or ""))
            # Same rule as update() and rebuild_index(): a disabled entry has
            # no next fire, so the create reply never shows one.
            entry.next_trigger_at = compute_next_trigger(entry) if entry.enabled else None
            self._insert_block_at_top(_format_entry_block(entry))
            self._entries = {**self._entries, entry.id: entry}
            self._save()
            if _log_content:
                logger.info(f"Created schedule: {entry.id} - {entry.name}")
            else:
                logger.info("Created schedule %s for an external operation", entry.id)
            return entry

    def create_or_find_by_operation(
        self, operation_key: str, *, action: Optional[str] = None, **kwargs
    ) -> tuple[ScheduleEntry, bool]:
        """Atomically find or create a schedule identified in Markdown.

        ``operation_key`` is deliberately an inline field so a cache rebuild
        can recover a post-write/pre-ledger crash without producing a second
        schedule.  It is an internal primitive; callers retain authority over
        whether a deleted acknowledged entry may ever be recreated.
        """
        if not operation_key:
            raise ValueError("operation_key must not be empty")
        with self._lock, exclusive_operation_lock(self.index_path.parent / ".scheduler-operation.lock"):
            # Re-read the authoritative Inbox.md before deciding a cache miss
            # is a new operation (a process may have died after its rename).
            self.rebuild_index()
            for entry in self._entries.values():
                if entry.operation_key == operation_key:
                    return entry, False
            supplied = kwargs.pop("operation_key", operation_key)
            if supplied != operation_key:
                raise ValueError("operation_key must match supplied operation key")
            return self.create(
                action=action, operation_key=operation_key, _log_content=False, **kwargs
            ), True

    def find_by_operation(self, operation_key: str) -> Optional[ScheduleEntry]:
        """Find an operation in authoritative Markdown without creating it."""
        if not operation_key:
            raise ValueError("operation_key must not be empty")
        with self._lock, exclusive_operation_lock(self.index_path.parent / ".scheduler-operation.lock"):
            self.rebuild_index()
            return next(
                (entry for entry in self._entries.values()
                 if entry.operation_key == operation_key),
                None,
            )

    def get(self, entry_id: str) -> Optional[ScheduleEntry]:
        return self._entries.get(entry_id)

    def list_all(self) -> list[ScheduleEntry]:
        return sorted(
            self._entries.values(),
            key=lambda e: e.created_at or "",
            reverse=True,
        )

    def update(self, entry_id: str, **kwargs) -> Optional[ScheduleEntry]:
        with self._lock:
            cached = self._entries.get(entry_id)
            if not cached:
                return None
            changes = {
                key: value for key, value in kwargs.items()
                if key in ScheduleEntry.__dataclass_fields__ and value is not None
            }
            entry = self._edit_entry(cached, lambda _current: changes)
            if entry is None:
                self._save()
                return None
            if any(k in changes for k in _TRIGGER_ATTRS) or any(
                getattr(entry, k) != getattr(cached, k) for k in _TRIGGER_ATTRS
            ):
                entry.next_trigger_at = compute_next_trigger(entry) if entry.enabled else None
            else:
                entry.next_trigger_at = cached.next_trigger_at
            self._commit(entry)
            return entry

    def delete(self, entry_id: str) -> bool:
        with self._lock:
            if entry_id in self._entries:
                self._entries = {k: v for k, v in self._entries.items() if k != entry_id}
                self._remove_block(entry_id)
                self._save()
                return True
            return False

    def mark_triggered(self, entry_id: str) -> Optional[ScheduleEntry]:
        """Mark a schedule as triggered and advance/disable it.

        A ``once`` schedule is consumed (disabled, no next fire). ``cron``
        advances to its next slot. ``manual`` has no trigger of its own —
        ``compute_next_trigger`` returns ``None`` for it — so it stays
        enabled with no next fire and is re-triggerable indefinitely.

        A consumed ``once`` schedule, or any schedule whose snooze has
        ended, drops its ``snoozed_until``; a manual trigger during a cron
        schedule's snooze keeps it, so the next scheduled fire still waits
        for the snooze's end.

        Returns the updated entry, or None when the schedule is unknown or
        its block is gone from the inbox.
        """
        with self._lock:
            cached = self._entries.get(entry_id)
            if not cached:
                return None

            def fire_changes(current: ScheduleEntry) -> dict:
                changes: dict = {"last_triggered_at": datetime.now(timezone.utc).isoformat()}
                if current.schedule_type == "once" or not is_entry_snoozed(current):
                    changes["snoozed_until"] = None
                if current.schedule_type == "once":
                    changes["enabled"] = False
                return changes

            entry = self._edit_entry(cached, fire_changes)
            if entry is None:
                self._save()
                return None
            entry.next_trigger_at = None if entry.schedule_type == "once" else compute_next_trigger(entry)
            self._commit(entry)
            return entry

    def set_snooze(self, entry_id: str, snoozed_until: Optional[str]) -> Optional[ScheduleEntry]:
        """Snooze a schedule until ``snoozed_until`` (an ISO-8601 string with
        a UTC offset), or unsnooze it with ``None``. Returns the updated
        entry, or None when ``entry_id`` doesn't exist.

        Only ``snoozed_until`` and the derived ``next_trigger_at`` change —
        the definition (trigger, timezone, enabled checkbox) is untouched.
        Unsnoozing a not-yet-fired ``once`` schedule whose fire time already
        passed ends the snooze now instead of dropping it — whether or not
        the wake time itself has passed yet — so the one-off fires on the
        next tick rather than being lost.
        """
        with self._lock:
            cached = self._entries.get(entry_id)
            if not cached:
                return None

            def snooze_changes(current: ScheduleEntry) -> dict:
                if (
                    snoozed_until is None and current.schedule_type == "once" and current.enabled
                    and parse_snoozed_until(current.snoozed_until) is not None
                ):
                    now = datetime.now(timezone.utc)
                    at_utc = _once_trigger_utc(
                        current.schedule_value, current.timezone or settings.timezone,
                        label=current.id,
                    )
                    if at_utc is not None and at_utc <= now:
                        return {"snoozed_until": now.isoformat()}
                return {"snoozed_until": snoozed_until}

            entry = self._edit_entry(cached, snooze_changes)
            if entry is None:
                self._save()
                return None
            entry.next_trigger_at = compute_next_trigger(entry) if entry.enabled else None
            self._commit(entry)
            return entry

    def record_run(self, entry_id: str, status: str, result: str = ""):
        """Record the outcome of the most recent fire for the dashboard.

        ``last_status``/``last_result`` live only in the index cache (not the
        markdown definition), so this just refreshes the cache and dashboard.
        """
        with self._lock:
            entry = self._entries.get(entry_id)
            if not entry:
                return
            entry.last_status = status
            entry.last_result = (result or "")[:200]
            self._save()

    def get_due_reminders(self) -> list[ScheduleEntry]:
        """Return enabled schedules due to fire (90s cooldown to dedupe restarts).

        Missed-fire policy — **run-once catch-up**: a schedule whose trigger
        elapsed while the server was down is past-due on the next tick after
        startup, so it fires exactly once (the 90s cooldown dedupes overlapping
        restarts). Cron schedules then advance to their next future slot; a
        missed one-off fires once and disables. We deliberately do not replay
        every window missed during an outage — at most one catch-up per
        schedule.

        A snoozed schedule (``snoozed_until`` in the future) is never due;
        its ``next_trigger_at`` already sits at or after the snooze's end.
        """
        now = datetime.now(timezone.utc)
        due = []
        for entry in self._entries.values():
            if not entry.enabled or not entry.next_trigger_at:
                continue
            if is_entry_snoozed(entry, now):
                continue
            try:
                next_time = datetime.fromisoformat(entry.next_trigger_at)
                if next_time.tzinfo is None:
                    next_time = next_time.replace(tzinfo=timezone.utc)
                if next_time > now:
                    continue
                if entry.last_triggered_at:
                    last = datetime.fromisoformat(entry.last_triggered_at)
                    if last.tzinfo is None:
                        last = last.replace(tzinfo=timezone.utc)
                    if (now - last).total_seconds() < 90:
                        continue
                due.append(entry)
            except (ValueError, TypeError):
                continue
        return due

    # Alias under the new name (clearer; old name kept for the scheduler tick).
    get_due_schedules = get_due_reminders

    # ------------------------------------------------------------------
    # Reindex (markdown → cache), merging preserved payload by ID
    # ------------------------------------------------------------------

    def reindex_file(self, file_path: str):
        """Re-parse a scheduler markdown file and refresh the index for it."""
        path = Path(file_path)
        if path.name in (DASHBOARD_FILE, CONTROL_FILE):
            return  # generated/control files are never schedule sources

        if not path.exists():
            with self._lock:
                if self._entries:
                    self._entries = {}
                    self._save()
            return

        with self._lock:
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except Exception as e:
                logger.warning(f"Could not read {file_path}: {e}")
                return
            self._entries = self._parse_into_index(lines)
            self._save()

    def rebuild_index(self):
        """Full re-parse of Inbox.md into the cache."""
        with self._lock:
            self._entries = self._parse_into_index(self._read_inbox_lines())
            self._save()
        logger.info(f"Rebuilt scheduler index: {len(self._entries)} schedules")

    def _parse_into_index(self, lines: list[str]) -> dict[str, ScheduleEntry]:
        """Parse markdown ``lines`` into a fresh index dict.

        Returns a new dict rather than filling ``self._entries``, so the caller
        can swap it in atomically (see the class docstring's concurrency
        invariant). Payload + history are merged forward from the current cache
        by ID. Must be called with ``self._lock`` held.
        """
        prior = self._entries
        entries: dict[str, ScheduleEntry] = {}
        for _start, _end, entry in _iter_entry_blocks(lines):
            had_endpoint_field = entry.endpoint_config is not None
            prior_entry = prior.get(entry.id)
            self._merge_prior(entry, prior_entry)
            entry.next_trigger_at = compute_next_trigger(entry) if entry.enabled else None
            if entry.enabled and _missed_while_down(entry, prior_entry):
                # A fire that came due while the server was down recomputes to
                # the next future slot (a cron) or to nothing (a one-off), and
                # the catch-up would be lost. Keep its due time so the next
                # tick fires it once (run-once catch-up).
                entry.next_trigger_at = prior_entry.next_trigger_at
            entries[entry.id] = entry
            # One-time migration: a pre-existing endpoint schedule whose line
            # predates this field carries no endpoint field, so the cache
            # supplied endpoint_config above. Persist it into the vault line
            # now; the next parse finds it directly, so this runs at most once.
            if entry.action == "endpoint" and not had_endpoint_field and entry.endpoint_config:
                config = entry.endpoint_config
                self._edit_entry(entry, lambda _current: {"endpoint_config": config})
        return entries

    @staticmethod
    def _merge_prior(entry: ScheduleEntry, prior: Optional[ScheduleEntry]):
        """Carry cached fields forward by ID when markdown doesn't supply them.

        ``message_content`` lives in the markdown body, so markdown wins when
        a body is present; the cache fallback only fills entries written before
        bodies existed (lazy migration). ``endpoint_config`` is similar: a vault
        line carrying endpoint fields wins outright (including over a params
        value that failed to parse, where only the cached ``params`` is used as
        a fallback); a line with no endpoint fields at all still falls back to
        the cache. Run history has no markdown representation and is always
        carried from the cache.
        """
        if not prior:
            return
        if not entry.message_content:
            entry.message_content = prior.message_content
        if entry.endpoint_config is None:
            entry.endpoint_config = prior.endpoint_config
        elif getattr(entry, "_params_malformed", False) and prior.endpoint_config:
            entry.endpoint_config["params"] = prior.endpoint_config.get("params") or {}
        if not entry.created_at:
            entry.created_at = prior.created_at
        if not entry.last_triggered_at:
            entry.last_triggered_at = prior.last_triggered_at
        if not entry.last_status:
            entry.last_status = prior.last_status
        if not entry.last_result:
            entry.last_result = prior.last_result

    # ------------------------------------------------------------------
    # Dashboard
    # ------------------------------------------------------------------

    def _write_dashboard(self):
        """Regenerate Dashboard.md with Recurring / Upcoming / Recently-fired sections."""
        try:
            content = self._build_dashboard_content()
        except Exception as e:
            logger.debug(f"Failed to build scheduler dashboard: {e}")
            return
        dashboard = self.scheduler_dir / DASHBOARD_FILE
        try:
            if dashboard.exists() and dashboard.read_text(encoding="utf-8") == content:
                return  # no-op write avoids triggering the watcher
        except Exception:
            pass
        atomic_write_text(dashboard, content)

    def _build_dashboard_content(self) -> str:
        now = datetime.now(timezone.utc)
        entries = list(self._entries.values())

        recurring = [e for e in entries if e.enabled and e.schedule_type == "cron"]
        upcoming = [e for e in entries if e.enabled and e.schedule_type == "once" and e.next_trigger_at]
        fired = [e for e in entries if e.last_triggered_at]

        upcoming.sort(key=lambda e: e.next_trigger_at or "")
        fired.sort(key=lambda e: e.last_triggered_at or "", reverse=True)

        lines = [
            "---",
            "type: dashboard",
            "---",
            "<!-- AUTO-GENERATED by LifeOS scheduler. Manual edits are overwritten on the next change. -->",
            "# Scheduler Dashboard",
            "",
            f"> Auto-generated by LifeOS — {now.strftime('%Y-%m-%d %H:%M UTC')}",
            "",
            "## Recurring",
        ]
        if recurring:
            lines += [
                "",
                "| Name | Schedule | Action | Next Fire | Last Fired |",
                "|------|----------|--------|-----------|------------|",
            ]
            for e in recurring:
                tz = e.timezone or settings.timezone
                sched = _format_cron_human(e.schedule_value, tz)
                nxt = _format_dt_short(e.next_trigger_at, tz) if e.next_trigger_at else "—"
                last = _format_dt_short(e.last_triggered_at, tz) if e.last_triggered_at else "—"
                lines.append(f"| {e.name} | {sched} | {self._action_label(e)} | {nxt} | {last} |")
        else:
            lines.append("\n_No recurring schedules._")
        lines += ["", "## Upcoming"]
        if upcoming:
            lines += [
                "",
                "| Name | Scheduled For | Action |",
                "|------|---------------|--------|",
            ]
            for e in upcoming:
                tz = e.timezone or settings.timezone
                when = _format_dt_short(e.next_trigger_at, tz) if e.next_trigger_at else "—"
                lines.append(f"| {e.name} | {when} | {self._action_label(e)} |")
        else:
            lines.append("\n_No upcoming schedules._")
        lines += ["", "## Recently Fired"]
        if fired:
            lines += [
                "",
                "| Name | Fired | Action | Outcome | Result |",
                "|------|-------|--------|---------|--------|",
            ]
            for e in fired[:20]:
                tz = e.timezone or settings.timezone
                when = _format_dt_short(e.last_triggered_at, tz) if e.last_triggered_at else "never"
                outcome = e.last_status or "—"
                result = (e.last_result or "").replace("|", "\\|").replace("\n", " ")[:80] or "—"
                lines.append(f"| {e.name} | {when} | {self._action_label(e)} | {outcome} | {result} |")
        else:
            lines.append("\n_Nothing fired yet._")
        lines.append("")
        return "\n".join(lines)

    @staticmethod
    def _action_label(entry: ScheduleEntry) -> str:
        if entry.action == "agent" and entry.executor:
            return f"agent (#{entry.executor})"
        return entry.action


def _misroute_notice(bot: str) -> str:
    """Banner for a schedule whose configured bot can't be resolved.

    Delivery stays fail-open — an orphaned bot name (typically the residue of a
    bot rename) must never cost a notification, so the send still goes out from
    the primary bot. This makes that substitution visible in the channel the
    message lands in instead of only in a log line nobody reads. Generic text:
    it names the unresolvable bot and nothing else.
    """
    from api.services.telegram import is_known_bot

    try:
        known = is_known_bot(bot)
    except Exception:
        # Reading the registry must never be what loses a notification: this
        # runs inside the message the send is about to deliver.
        return ""
    if known:
        return ""
    return (f"⚠️ *Routing warning:* this schedule's bot '{bot}' is not configured "
            f"— delivered from the primary bot instead.\n\n")


# Final-response sentinels that mean "nothing to report"; shared by the
# scheduler's prompt delivery and the agent worker's completion notice.
SUPPRESS_SENTINELS = ("NO_MEETING", "NO_MEETINGS", "NOTHING_TO_REPORT", "NO_ACTION")


class SchedulerScheduler:
    """
    Background thread that fires due schedules every 60 seconds.

    Firing dispatches on ``entry.action`` (see ``_fire_entry``):
    - notify   → send message_content via Telegram
    - prompt   → run message_content through chat_via_api, send result
    - endpoint → call LifeOS API endpoint, send formatted result
    - agent    → write an #agent task for the agent worker to run

    Crash recovery:
    - Auto-restarts with exponential backoff (5s → 60s cap)
    - Sends Telegram alert on each crash
    - After 5 consecutive crashes, stops retrying and sends a final alert
    - Crash counter resets after 10 minutes of healthy operation

    Vault toggle:
    - Reads {vault}/LifeOS/Scheduler/Scheduler.md frontmatter each iteration
    - If `enabled: false`, skips firing but keeps the thread alive
    """

    MAX_CONSECUTIVE_CRASHES = 5
    BACKOFF_BASE = 5  # seconds
    BACKOFF_CAP = 60  # seconds
    HEALTHY_RESET_SECONDS = 600  # 10 minutes

    def __init__(self, store: SchedulerStore, session_store=None):
        self.store = store
        # Kept injectable so scheduler tests can use an isolated SQLite file;
        # production shares the worker's SessionStore database.
        if session_store is None:
            from api.services.agent_worker.session_store import SessionStore
            session_store = SessionStore()
        self.session_store = session_store
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._crash_count = 0
        self._last_crash_time: Optional[float] = None

    def start(self):
        if not settings.telegram_enabled:
            logger.info("Telegram not configured, scheduler not started")
            return

        self._stop_event.clear()
        self._crash_count = 0
        self._last_crash_time = None
        self._thread = threading.Thread(
            target=self._run,
            daemon=True,
            name="SchedulerScheduler",
        )
        self._thread.start()
        logger.info("Scheduler started")

    def stop(self):
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)
        logger.info("Scheduler stopped")

    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _run(self):
        """Main scheduler loop with crash recovery."""
        while not self._stop_event.is_set():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                loop.run_until_complete(self._schedule_loop())
                break  # clean exit (stop_event was set)
            except Exception as e:
                loop.close()
                if self._stop_event.is_set():
                    break

                now = _time_mod.monotonic()
                if (self._last_crash_time is not None
                        and now - self._last_crash_time > self.HEALTHY_RESET_SECONDS):
                    self._crash_count = 0

                self._crash_count += 1
                self._last_crash_time = now
                logger.error(f"Scheduler crashed (attempt {self._crash_count}): {e}")

                try:
                    from api.services.telegram import send_message
                    if self._crash_count >= self.MAX_CONSECUTIVE_CRASHES:
                        send_message(
                            f"*Scheduler DOWN*\n\n"
                            f"Crashed {self._crash_count} times consecutively. "
                            f"Giving up. Last error: {str(e)[:200]}\n\n"
                            f"Restart the server to recover."
                        )
                    else:
                        send_message(
                            f"*Scheduler Crashed*\n\n"
                            f"Error: {str(e)[:200]}\n"
                            f"Restarting (attempt {self._crash_count}/{self.MAX_CONSECUTIVE_CRASHES})..."
                        )
                except Exception:
                    logger.error("Failed to send scheduler crash alert")

                if self._crash_count >= self.MAX_CONSECUTIVE_CRASHES:
                    logger.error("Scheduler permanently down after max crashes")
                    break

                backoff = min(
                    self.BACKOFF_BASE * (2 ** (self._crash_count - 1)),
                    self.BACKOFF_CAP,
                )
                self._stop_event.wait(timeout=backoff)
            finally:
                if not loop.is_closed():
                    loop.close()

    def _read_control_file(self) -> bool:
        """Read the vault control file; return whether the scheduler is enabled."""
        try:
            control_dir = self.store.scheduler_dir
            control_file = control_dir / CONTROL_FILE

            enabled = True
            if control_file.exists():
                content = control_file.read_text(encoding="utf-8")
                if content.startswith("---"):
                    parts = content.split("---", 2)
                    if len(parts) >= 3:
                        try:
                            frontmatter = yaml.safe_load(parts[1])
                            if isinstance(frontmatter, dict):
                                enabled = frontmatter.get("enabled", True)
                        except yaml.YAMLError:
                            pass
            else:
                control_dir.mkdir(parents=True, exist_ok=True)

            status = "running" if enabled else "paused"
            now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            new_content = (
                f"---\nenabled: {'true' if enabled else 'false'}\n---\n"
                f"# Scheduler\n\n"
                f"Toggle the scheduler by changing `enabled` to `false`.\n"
                f"Status updates below are auto-generated.\n\n"
                f"**Status:** {status}\n"
                f"**Last check:** {now_str}\n"
                f"**Crashes:** {self._crash_count}\n"
            )
            control_file.write_text(new_content, encoding="utf-8")
            return enabled
        except Exception as e:
            logger.debug(f"Failed to read scheduler control file: {e}")
            return True

    async def _host_ready(self) -> bool:
        """Whether this API answers its own health check and DNS resolves.

        An endpoint schedule calls this server over HTTP, and most actions
        reach the internet, so a schedule fired before both are true fails
        and, for a one-off, is not fired again.
        """
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(f"http://localhost:{settings.port}/health")
            if resp.status_code != 200:
                return False
            loop = asyncio.get_running_loop()
            await loop.getaddrinfo(_READINESS_DNS_NAME, 443)
            return True
        except Exception:
            return False

    async def _wait_until_ready(self, timeout: float) -> None:
        """Hold the first tick until the host can serve and reach the internet.

        At boot the scheduler starts before the server listens and often
        before the network is up, which is exactly when missed schedules
        come due for their catch-up. After ``timeout`` it runs anyway.
        """
        deadline = _time_mod.monotonic() + timeout
        waited = False
        while not self._stop_event.is_set():
            if await self._host_ready():
                if waited:
                    logger.info("Scheduler: host ready, running the first tick")
                return
            if _time_mod.monotonic() >= deadline:
                logger.warning(
                    f"Scheduler: host not ready after {timeout:.0f}s "
                    "(no health answer or no DNS); running the first tick anyway"
                )
                return
            if not waited:
                logger.info("Scheduler: waiting for the API and the network before the first tick")
                waited = True
            await asyncio.sleep(_READINESS_POLL_SECONDS)

    async def _schedule_loop(self):
        """Check for due schedules every 60 seconds, once the host is ready."""
        await self._wait_until_ready(_STARTUP_READY_TIMEOUT_SECONDS)
        while not self._stop_event.is_set():
            try:
                if self._read_control_file():
                    for entry in self.store.get_due_reminders():
                        # An earlier fire in this batch may have awaited long
                        # enough for the operator to snooze this entry.
                        current = self.store.get(entry.id)
                        if current is None or is_entry_snoozed(current):
                            continue
                        await self._fire_entry(entry)
                else:
                    logger.debug("Scheduler paused via control file")
            except Exception as e:
                logger.error(f"Scheduler error: {e}")

            for _ in range(60):
                if self._stop_event.is_set():
                    return
                await asyncio.sleep(1)

    def _should_skip_pre_meeting(self, entry: ScheduleEntry) -> bool:
        """Skip a pre-meeting prep schedule when no meeting is upcoming."""
        if "pre-meeting" not in entry.name.lower():
            return False
        try:
            from api.services.calendar import get_calendar_service
            from api.services.google_auth import get_configured_accounts
            for account in get_configured_accounts():
                try:
                    cal = get_calendar_service(account)
                    if cal.has_upcoming_meeting(20):
                        return False
                except Exception:
                    continue
            logger.info(f"Schedule {entry.name}: no upcoming meeting, skipping pipeline")
            return True
        except Exception as e:
            logger.debug(f"Pre-meeting check failed, running pipeline: {e}")
            return False

    async def _fire_entry(
        self, entry: ScheduleEntry, *, manual: bool = False,
        request_key: str | None = None,
    ):
        """Execute a single schedule, dispatching on ``entry.action``.

        Actions:
        - ``notify``   — send the static ``message_content`` via Telegram
        - ``prompt``   — run ``message_content`` through the chat pipeline (with
          retry) and send the result via Telegram
        - ``endpoint`` — call a LifeOS API endpoint and send the formatted result
        - ``agent``    — write an engine-assigned task (carrying the executor
          tag) into ``LifeOS/Tasks/Inbox.md`` so the agent worker runs it

        For ``notify``/``prompt`` the Telegram message is suppressed when the
        result is empty or a suppression sentinel (e.g. ``NO_MEETING``). Every
        fire records ``last_status``/``last_result`` for the dashboard's
        Recently-Fired section.
        """
        import time as _time
        label = entry.id if entry.operation_key else entry.name
        logger.info(f"Firing schedule: {label} ({entry.id}, action={entry.action})")

        # Agent handoffs have a durable occurrence boundary.  Persist/claim it
        # before advancing the schedule so a crash at any point can reconcile
        # the same task by key instead of creating a second one.
        if entry.action == "agent":
            import uuid as _uuid
            if manual:
                # Retries carrying the same HTTP Idempotency-Key resolve to
                # one durable occurrence; direct/internal calls without a
                # key intentionally represent a fresh manual request.
                scheduled_for = f"manual:{request_key or _uuid.uuid4().hex}"
            else:
                scheduled_for = entry.next_trigger_at or entry.schedule_value
            occurrence_key = self.session_store.occurrence_key_for(entry.id, scheduled_for)
            existing = self.session_store.ensure_occurrence(
                entry.id, scheduled_for, occurrence_key=occurrence_key,
            )
            # A crash can happen after the occurrence is durably linked but
            # before the schedule definition was advanced. Recovery must
            # reconcile that handoff and advance the schedule; returning here
            # would leave a once schedule firing forever.
            if existing.state == "dispatched" and existing.task_id:
                self.store.mark_triggered(entry.id)
                self.store.record_run(
                    entry.id, "handed-off",
                    f"task {existing.task_id} (reconciled occurrence)",
                )
                return
            owner = f"scheduler:{_uuid.uuid4().hex}"
            occurrence = self.session_store.claim_occurrence(occurrence_key, owner)
            if occurrence is None:
                # Another scheduler owns this request (or already dispatched
                # it). It must not create a second task or advance the entry.
                logger.info("Schedule occurrence %s already claimed; no-op", occurrence_key)
                return
            if occurrence.state == "dispatched" and occurrence.task_id:
                handoff = f"task {occurrence.task_id} (reconciled occurrence)"
            else:
                handoff = self._hand_off_to_agent(
                    entry, occurrence_key=occurrence_key,
                )
                task_id = handoff.split("task ", 1)[-1].split(" ", 1)[0]
                if not self.session_store.link_occurrence(
                    occurrence_key, task_id=task_id, owner=owner,
                    lease_generation=occurrence.lease_generation, session_id=None,
                ):
                    # This claimant lost its durable fence after task
                    # creation. A recovery claimant owns the occurrence now;
                    # it will find the same operation-key task and reconcile
                    # it without advancing the schedule twice.
                    logger.info("Schedule occurrence %s claim expired before link", occurrence_key)
                    return
            self.store.mark_triggered(entry.id)
            if entry.operation_key:
                logger.info("Schedule %s: handed off to agent worker", entry.id)
            else:
                logger.info(f"Schedule {entry.name}: handed off to agent worker — {handoff}")
            self.store.record_run(entry.id, "handed-off", handoff)
            return

        # Non-agent actions retain the historical advance-before-delivery
        # behavior; occurrence idempotency is specifically for task handoff.
        # A schedule whose block is gone from the inbox is not delivered.
        if self.store.mark_triggered(entry.id) is None:
            return

        if entry.action == "prompt" and self._should_skip_pre_meeting(entry):
            self.store.record_run(entry.id, "skipped", "no upcoming meeting")
            return

        start = _time.monotonic()
        try:
            message, exec_log = await self._generate_message(entry)
            elapsed = _time.monotonic() - start

            if exec_log:
                exec_log["elapsed_seconds"] = round(elapsed, 1)
                logger.info(
                    f"Schedule {entry.name} executed: "
                    f"{exec_log.get('tool_calls', 0)} tools, "
                    f"{exec_log.get('cost_usd', 0):.4f} USD, "
                    f"{elapsed:.1f}s"
                )

            # Generalised suppression: notify/prompt with empty or sentinel
            # results produce no notification.
            if entry.action in ("notify", "prompt") and (
                not message or self._should_suppress(message)
            ):
                logger.info(f"Schedule {label}: suppressed (no actionable content)")
                self.store.record_run(entry.id, "suppressed", "")
                return

            if message:
                from api.services.telegram import send_message_async
                await send_message_async(
                    f"{_misroute_notice(entry.bot)}*{entry.name}*\n\n{message}",
                    bot=entry.bot or None,
                )
                self.store.record_run(
                    entry.id, "sent", "" if entry.operation_key else message[:200]
                )
            else:
                self.store.record_run(entry.id, "empty", "")
        except Exception as e:
            elapsed = _time.monotonic() - start
            if entry.operation_key:
                logger.error(
                    "Failed to fire schedule %s after %.1fs (%s)",
                    entry.id, elapsed, type(e).__name__,
                )
                self.store.record_run(entry.id, "failed", type(e).__name__)
            else:
                logger.error(f"Failed to fire schedule {entry.id} after {elapsed:.1f}s: {e}")
                self.store.record_run(entry.id, "failed", str(e)[:200])
            try:
                from api.services.telegram import send_message_async
                await send_message_async(
                    f"{_misroute_notice(entry.bot)}*{entry.name}* (failed)\n\n"
                    f"Schedule could not execute: {str(e)[:200]}",
                    bot=entry.bot or None,
                )
            except Exception:
                logger.error(f"Failed to send error notification for schedule {entry.id}")

    # Back-compat alias: the HTTP trigger route and older tests call _fire_reminder.
    _fire_reminder = _fire_entry

    def _hand_off_to_agent(self, entry: ScheduleEntry, *, occurrence_key: str | None = None) -> str:
        """Write an engine-assigned task so the agent worker runs the prompt.

        The schedule's executor tag (``local`` / ``cloud`` / ``cloud-haiku`` /
        ``cloud-sonnet`` / ``hermes`` / …) is the claim handoff — the worker
        picks up todo tasks carrying an engine assignee and preflight routes
        on that tag. Schedules without an executor retain the legacy
        ``agent`` handoff and use the worker's configured default route.

        For ``cron`` (recurring) schedules we also stamp a ``sched-<id>`` tag.
        The worker reads it on completion to recognise the task as a recurring
        fire and append its output to one shared note per schedule, rather than
        a new note per fire. One-time (``once``) schedules get no such tag — each
        is a stand-alone task that produces its own note.

        When the schedule carries its own ``budget_dollars``/``wall_seconds``,
        they're rendered into the created task's description via
        ``_budget_hint_suffix`` so preflight parses the same budget on every
        fire.
        """
        from api.services.task_manager import get_task_manager
        executor = (entry.executor or "").lstrip("#").strip()
        tags: list[str] = [executor] if executor else ["agent"]
        if entry.schedule_type == "cron":
            tags.append(f"sched-{entry.id}")
        description = (entry.message_content or entry.name) + _budget_hint_suffix(entry)
        manager = get_task_manager()
        # An agent-made schedule hands its creators to every task it writes;
        # an operator schedule passes nothing, leaving the task top-level.
        creator_kwargs = (
            {"_agent_creator_session": entry.agent_creator_session}
            if entry.agent_creator_session else {}
        )
        # Reconcile a crash after the Markdown rename but before the SQLite
        # link by searching the authoritative task files for the key.
        if occurrence_key:
            operation_fields = {"occurrence_key": occurrence_key, **{
                key: getattr(entry, key) for key in
                ("persona_id", "model_id", "effort", "host", "working_dir")
                if getattr(entry, key, "")
            }}
            operation_result = None
            operation_creator = getattr(manager, "create_or_find_by_operation", None)
            if callable(operation_creator):
                operation_result = operation_creator(
                    occurrence_key,
                    description=description,
                    tags=tags,
                    fields=operation_fields,
                    **creator_kwargs,
                )
            if isinstance(operation_result, tuple) and len(operation_result) == 2:
                task, _created = operation_result
            else:
                # Keep compatibility with narrow test/injected task-manager
                # doubles that predate the durable operation primitive.
                task = manager.create(
                    description=description,
                    tags=tags,
                    fields=operation_fields,
                    _log_content=False,
                    **creator_kwargs,
                )
            return f"task {task.id} (reconciled occurrence)"
        fields = {"occurrence_key": occurrence_key} if occurrence_key else {}
        if entry.persona_id:
            fields["persona_id"] = entry.persona_id
        if entry.model_id:
            fields["model"] = entry.model_id
        if entry.effort:
            fields["effort"] = entry.effort
        if entry.host:
            fields["host"] = entry.host
        if entry.working_dir:
            fields["working_dir"] = entry.working_dir
        task = manager.create(
            description=description,
            tags=tags,
            fields=fields,
            _log_content=not bool(entry.operation_key),
            **creator_kwargs,
        )
        return f"task {task.id} (tags: {', '.join('#' + t for t in tags)})"

    async def _generate_message(self, entry: ScheduleEntry) -> tuple[Optional[str], Optional[dict]]:
        """Generate the message content for a schedule, dispatching on action."""
        if entry.action == "notify":
            return entry.message_content, None
        elif entry.action == "prompt":
            return await self._execute_prompt_reminder(entry)
        elif entry.action == "endpoint":
            return await self._call_endpoint(entry.endpoint_config), None
        else:
            logger.warning(f"Unsupported action for message generation: {entry.action}")
            return None, None

    async def _execute_prompt_reminder(
        self, entry: ScheduleEntry, max_retries: int = 2
    ) -> tuple[Optional[str], Optional[dict]]:
        """Execute a prompt-type schedule with retry and execution logging."""
        from api.services.telegram import chat_via_api_with_log

        last_error = None
        for attempt in range(1, max_retries + 1):
            try:
                result = await chat_via_api_with_log(
                    entry.message_content,
                    operator_turn=not entry.prompt_source,
                )
                answer = result.get("answer", "").strip()
                exec_log = {
                    "tool_calls": len(result.get("tool_statuses", [])),
                    "tools_used": result.get("tool_statuses", []),
                    "cost_usd": result.get("cost_usd", 0),
                    "model": result.get("model", ""),
                    "input_tokens": result.get("input_tokens", 0),
                    "output_tokens": result.get("output_tokens", 0),
                    "attempt": attempt,
                }
                if answer:
                    return answer, exec_log
                last_error = "Empty response from chat pipeline"
                logger.warning(f"Schedule {entry.name} attempt {attempt}: empty response, retrying")
            except Exception as e:
                last_error = str(e)
                logger.warning(f"Schedule {entry.name} attempt {attempt} failed: {e}")

        logger.error(f"Schedule {entry.name}: all {max_retries} attempts failed: {last_error}")
        return f"(Reminder execution failed after {max_retries} attempts: {last_error})", {
            "tool_calls": 0,
            "error": last_error,
            "attempt": max_retries,
        }

    _SUPPRESS_SENTINELS = SUPPRESS_SENTINELS

    @staticmethod
    def _should_suppress(message: str) -> bool:
        """Return True when a prompt response signals nothing to report.

        Matches sentinels exactly or followed by punctuation/separator chars
        (period, dash, em-dash, comma, colon, newline) to handle variants like
        "NO_MEETING." and "NO_MEETING — nothing scheduled" while not matching
        "NO_MEETING but here's something useful".
        """
        stripped = message.strip().upper()
        _SEP = set(".,;:!?\n\r-—–")
        for sentinel in SchedulerScheduler._SUPPRESS_SENTINELS:
            if stripped == sentinel:
                return True
            if stripped.startswith(sentinel) and len(stripped) > len(sentinel):
                if stripped[len(sentinel)] in _SEP:
                    return True
        return False

    async def _call_endpoint(self, config: Optional[dict]) -> Optional[str]:
        """Call a LifeOS API endpoint and format the result.

        The operator approval routes are never called: a schedule cannot
        open or read an approval request. Every call is marked with the
        scheduled-fire header, which those routes also refuse."""
        if not config:
            return "No endpoint configuration provided."

        endpoint = config.get("endpoint", "")
        method = config.get("method", "GET").upper()
        params = config.get("params", {})
        port = settings.port
        if is_approval_path(endpoint):
            return "Schedules cannot call the approval routes."
        headers = {SCHEDULED_FIRE_HEADER: "1"}

        url = f"http://localhost:{port}{endpoint}"
        deadline = _time_mod.monotonic() + _ENDPOINT_CONNECT_RETRY_SECONDS
        while True:
            try:
                async with httpx.AsyncClient(timeout=30.0) as client:
                    if method == "GET":
                        resp = await client.get(url, params=params, headers=headers)
                    else:
                        resp = await client.post(url, json=params, headers=headers)

                    if resp.status_code != 200:
                        return f"API call failed: {resp.status_code}"

                    data = resp.json()
                    return _format_endpoint_result(data)
            except httpx.ConnectError as e:
                # The server refused or was not listening, so the request
                # never reached it and trying again cannot repeat its effect.
                if _time_mod.monotonic() >= deadline:
                    return f"The scheduled call {method} {endpoint} did not run: the API was unreachable ({e})."
                await asyncio.sleep(_ENDPOINT_CONNECT_RETRY_POLL_SECONDS)
            except Exception as e:
                return f"Error calling endpoint: {e}"


def _format_endpoint_result(data) -> str:
    """Turn an endpoint's JSON response into the message to send.

    An endpoint may return a ready-to-send ``{"scheduler_message": "..."}`` —
    it's used verbatim (an empty value then suppresses the notification via the
    fire loop's ``if message:`` guard). The key is deliberately specific so it
    doesn't collide with routes that return a generic ``message`` field among
    others. Otherwise fall back to a pretty JSON dump.
    """
    if isinstance(data, dict) and "scheduler_message" in data:
        return str(data["scheduler_message"])[:3500]
    return json.dumps(data, indent=2, default=str)[:3500]


# ---------------------------------------------------------------------------
# Singletons
# ---------------------------------------------------------------------------

_scheduler_store: Optional[SchedulerStore] = None
_scheduler: Optional[SchedulerScheduler] = None


def get_scheduler_store() -> SchedulerStore:
    global _scheduler_store
    if _scheduler_store is None:
        _scheduler_store = SchedulerStore()
    return _scheduler_store


def get_scheduler() -> SchedulerScheduler:
    global _scheduler
    if _scheduler is None:
        _scheduler = SchedulerScheduler(get_scheduler_store())
    return _scheduler
