#!/usr/bin/env python3
"""
Run all CRM data source syncs with health monitoring.

This script should be run daily via launchd or cron. It:
1. Syncs all configured data sources
2. Records sync status and errors in sync_health.db
3. Logs all output for debugging
4. Sends Telegram notification with sync summary
5. Exits with non-zero status if any critical sync fails

Usage:
    python scripts/run_all_syncs.py [--source SOURCE] [--dry-run] [--force] [--trigger TYPE]

Options:
    --source SOURCE   Run only this specific source
    --dry-run         Don't actually sync, just report what would run
    --force           Run even if sync was run recently
    --trigger TYPE    How sync was triggered: scheduled (default), manual, startup
"""
# Load environment variables from .env FIRST, before any other imports
# This is critical for launchd/cron which don't have access to shell environment.
# override=True: the .env file deterministically wins over inherited env vars.
# A present-but-empty inherited var (e.g. SLACK_USER_TOKEN="") would otherwise
# shadow the file value here AND in config.settings (which merges os.environ
# over dotenv_values), silently disabling credential syncs.
from pathlib import Path
from dotenv import load_dotenv
load_dotenv(Path(__file__).parent.parent / ".env", override=True)

import argparse
import fcntl
import json
import logging
import os
import re
import signal
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Add project root to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from api.services.sync_health import (
    SYNC_SOURCES,
    SyncStatus,
    record_sync_start,
    record_sync_complete,
    record_sync_error,
    get_sync_health,
    get_sync_summary,
    get_typical_duration_seconds,
    get_typical_yield,
    get_yield_history,
    get_consecutive_zero_yield_runs,
    get_repeated_yield_streak,
    get_recent_errors,
    check_sync_health,
    reap_orphan_sync_runs,
    detect_silent_source_entity_drift,
)
from api.services import vault_index_lock
from api.services.gpu_memory import (
    EMBEDDING_MEMORY_THRESHOLD_MB as _EMBEDDING_MEMORY_THRESHOLD_MB,
    EMBEDDING_RAM_THRESHOLD_MB as _EMBEDDING_RAM_THRESHOLD_MB,
    get_available_gpu_memory_mb as _get_available_gpu_memory_mb,
    get_available_system_ram_mb as _get_available_system_ram_mb,
)
from api.services.summarizer import LLM_READY_WAIT_SECONDS
from api.services.log_redaction import (
    REDACTED_TOKEN,
    TELEGRAM_TOKEN_PATTERN,
    configure_telegram_log_redaction,
)
from config.settings import settings

# =============================================================================
# LLM Service Management (memory-gated stop/start for embedding phases)
# =============================================================================

# Embedding phases that need GPU memory — LLM may need to yield
EMBEDDING_SOURCES = {"vault_reindex", "crm_vectorstore"}

def _ollama_host() -> str:
    """Return the configured ollama host, falling back to the standard default."""
    return getattr(settings, "ollama_host", None) or "http://localhost:11434"


def _ollama_loaded_models() -> list[str]:
    """Return names of models currently loaded in ollama VRAM, or [] on error."""
    try:
        req = urllib.request.Request(f"{_ollama_host()}/api/ps")
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read())
        return [m["name"] for m in data.get("models", []) if m.get("size_vram", 0) > 0]
    except Exception:
        return []


def _ollama_unload_all() -> list[str]:
    """Unload all loaded ollama models from VRAM. Returns list of unloaded model names."""
    logger = logging.getLogger(__name__)
    unloaded: list[str] = []
    for model in _ollama_loaded_models():
        try:
            payload = json.dumps({"model": model, "keep_alive": 0}).encode()
            req = urllib.request.Request(
                f"{_ollama_host()}/api/generate",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=30):
                pass
            logger.info(f"Unloaded ollama model from VRAM: {model}")
            unloaded.append(model)
        except Exception as e:
            logger.warning(f"Failed to unload ollama model {model}: {e}")
    return unloaded


def _ollama_warm(model: str) -> bool:
    """Send a tiny request to reload `model` into VRAM. Returns True on success."""
    logger = logging.getLogger(__name__)
    try:
        payload = json.dumps({"model": model, "prompt": "", "keep_alive": -1}).encode()
        req = urllib.request.Request(
            f"{_ollama_host()}/api/generate",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=120):
            pass
        logger.info(f"Re-warmed ollama model: {model}")
        return True
    except Exception as e:
        logger.warning(f"Failed to warm ollama model {model}: {e}")
        return False


def _is_llm_running() -> bool:
    """Detect any GPU-resident process that would compete with embeddings.

    Source-agnostic: any process holding most of the VRAM counts — whether
    it's ollama, llama-server (lifeos-llm.service), or another model. If
    VRAM detection is unavailable, returns False (nothing we can free).

    ``_stop_llm_for_embeddings`` knows how to stop both ollama-pinned models
    and ``lifeos-llm.service``. If a third runtime is pinning VRAM that we
    can't stop, the post-stop check will still see VRAM is pinned and the
    embedding sources will fall back to CPU.
    """
    available = _get_available_gpu_memory_mb()
    if available is None:
        return False
    return available < _EMBEDDING_MEMORY_THRESHOLD_MB


# Track ollama models we unloaded so _start_llm can re-warm them
_ollama_models_unloaded: list[str] = []

# Track whether we stopped lifeos-llm.service so _start_llm can restart it.
# This is the main runtime LifeOS uses now (llama-server); the ollama path
# above only kicks in when an operator has Ollama running for other tools
# like Hermes.
_lifeos_llm_was_stopped: bool = False


def _stop_lifeos_llm_service() -> bool:
    """Stop ``lifeos-llm.service`` (llama-server) via the passwordless sudo
    allowlist installed by ``setup-systemd.sh``.

    Returns True if the service was running and we successfully stopped it,
    False if it wasn't running or we couldn't reach it.
    """
    logger = logging.getLogger(__name__)
    try:
        active = subprocess.run(
            ["systemctl", "is-active", "lifeos-llm.service"],
            capture_output=True, text=True, timeout=10,
        )
        if active.stdout.strip() != "active":
            return False
        result = subprocess.run(
            ["sudo", "-n", "systemctl", "stop", "lifeos-llm.service"],
            capture_output=True, text=True, timeout=30,
        )
        if result.returncode == 0:
            logger.info("Stopped lifeos-llm.service to free VRAM for embeddings")
            return True
        logger.warning(
            f"Could not stop lifeos-llm.service (rc={result.returncode}): {result.stderr.strip()}"
        )
        return False
    except Exception as e:
        logger.warning(f"lifeos-llm stop attempt failed: {e}")
        return False


def _start_lifeos_llm_service() -> bool:
    """Restart ``lifeos-llm.service`` after embedding phases complete."""
    logger = logging.getLogger(__name__)
    try:
        result = subprocess.run(
            ["sudo", "-n", "systemctl", "start", "lifeos-llm.service"],
            capture_output=True, text=True, timeout=60,
        )
        if result.returncode == 0:
            logger.info("Restarted lifeos-llm.service")
            return True
        logger.warning(
            f"Could not restart lifeos-llm.service (rc={result.returncode}): {result.stderr.strip()}"
        )
        return False
    except Exception as e:
        logger.warning(f"lifeos-llm restart attempt failed: {e}")
        return False


def _stop_llm_for_embeddings() -> bool:
    """Free GPU memory for embeddings.

    Handles both LLM runtimes that LifeOS may need to coordinate with:
    - llama-server via ``lifeos-llm.service`` (the main runtime — typically
      holds ~16 GB pinned with the Gemma 4 26B GGUF).
    - Ollama, when an operator is running it for other tools (e.g. Hermes).
      ``OLLAMA_KEEP_ALIVE=-1`` service-wide would otherwise leave its model
      pinned alongside llama-server's.

    Returns True if at least one runtime was stopped.
    """
    global _ollama_models_unloaded, _lifeos_llm_was_stopped
    logger = logging.getLogger(__name__)

    # Stop llama-server first — it's typically the bigger consumer.
    _lifeos_llm_was_stopped = _stop_lifeos_llm_service()

    # Then unload any ollama-pinned models (no-op when ollama isn't running).
    unloaded = _ollama_unload_all()
    if unloaded:
        _ollama_models_unloaded = unloaded

    if not _lifeos_llm_was_stopped and not unloaded:
        # Nothing to do — neither runtime was holding memory we could free.
        return False

    # Wait for VRAM to actually be freed
    for _ in range(10):
        time.sleep(2)
        available = _get_available_gpu_memory_mb()
        if available is not None and available >= _EMBEDDING_MEMORY_THRESHOLD_MB:
            logger.info(f"GPU memory freed: {available} MB available")
            return True
    logger.warning("LLM runtimes stopped but GPU memory not fully freed within timeout")
    return True


def _start_llm() -> None:
    """Restore LLM state after embedding phases — restart whatever we stopped."""
    global _ollama_models_unloaded, _lifeos_llm_was_stopped

    if _lifeos_llm_was_stopped:
        _start_lifeos_llm_service()
        _lifeos_llm_was_stopped = False

    # Re-warm exactly the ollama models we unloaded — we restore whatever
    # was actually pinned in VRAM before the sync, not whatever
    # settings.ollama_model currently points to.
    for model in _ollama_models_unloaded:
        _ollama_warm(model)
    _ollama_models_unloaded = []


# Pause between a vault index job's exit and reading free VRAM. The driver frees
# a finished process's memory a moment after the kernel drops its flock.
_VRAM_SETTLE_SECONDS = 5


def _wait_for_vault_index_job() -> None:
    """Wait for a running vault index job, so its model does not count as used.

    Otherwise the free-VRAM reading that follows could stop the LLM for memory
    the job is about to give back. The lock is not kept: the reindex subprocess
    takes its own, and a job starting in the gap finds the memory decision made.
    """
    logger = logging.getLogger(__name__)
    try:
        lock = vault_index_lock.try_flock(vault_index_lock.VAULT_INDEX_LOCK_PATH)
        if lock is None:
            lock = vault_index_lock.wait_for_vault_index_lock(settings.vault_index_lock_wait_seconds)
            if lock is None:
                logger.warning("Vault index lock still held; reading GPU memory anyway")
                return
            time.sleep(_VRAM_SETTLE_SECONDS)
        lock.close()
    except OSError as e:
        logger.warning(f"Could not check the vault index lock ({e}); reading GPU memory anyway")


# Track current sync run for SIGTERM cleanup
_active_run_id: int | None = None
_active_source: str | None = None

# Track LLM state across signal handlers (module-level for SIGTERM access)
_llm_stopped_for_sync: bool = False
_llm_was_running_before_sync: bool = False

# In-progress signal for scripts/auto-deploy.sh's sync_in_progress().
# Matching `run_all_syncs.py` in any process's command line to decide
# whether a sync is running is unreliable — it also matches an unrelated
# process that merely mentions the script's name/path as an argument, which
# would defer deploys for no reason. A pid-in-a-file marker (checked with
# `kill -0`) has three problems of its own: checking the
# marker once and then restarting later is TOCTOU (a sync can start in the
# gap); a marker's pid can be reused by an unrelated process after the sync
# that wrote it dies, reading as "still alive" forever; and one global marker
# can't represent two overlapping manual syncs — the second overwrites the
# first's marker and clears it out from under the still-running first sync on
# exit. A kernel-held advisory lock has none of these problems: multiple
# processes can each hold a shared lock concurrently (no single "the"
# marker), the kernel releases it the instant a process exits for ANY reason
# including SIGKILL (no stale state, no pid to reuse or misread), and there's
# no window between "check" and "act" because auto-deploy.sh holds its own
# (exclusive) lock across its entire restart section rather than checking
# once and proceeding. A module-level constant (not a function-local path) so
# tests can `patch("scripts.run_all_syncs.SYNC_LOCK_PATH", ...)` to point it
# at an isolated file, the same pattern test_run_all_syncs.py already uses
# for SYNC_SOURCES/SYNC_ORDER.
#
# Host-wide (under $HOME, not this file's own repo checkout) — found on
# review: this repo is routinely worked in multiple git worktrees, each with
# its own checkout-local data/ directory. A lock keyed to this file's own
# location would be invisible to auto-deploy.sh running from a DIFFERENT
# checkout, which would then restart services on top of a sync it can't see
# — exactly the OOM host-freeze this whole mechanism exists to prevent.
#
# Deliberately not overridable via an env var (found on re-review): this
# module loads .env with override=True, so a LIFEOS_SYNC_LOCK set there
# would apply here but NOT to auto-deploy.sh/auto-update-macos.sh, which
# only see process env and never source .env themselves — an operator
# setting it in .env (where every other flag these scripts read lives)
# would silently split the sync and the deploy gate onto two different
# lock files, recreating the exact split-brain this fixed host-wide path
# exists to prevent. Tests isolate this path by patching the constant
# directly (see the module docstring above), never via an env var.
SYNC_LOCK_PATH = Path.home() / ".lifeos" / "sync.lock"

# Kept open for the process's entire lifetime once acquired — the lock lives
# on this file descriptor, not in any content written to the file. Module
# level so it isn't garbage-collected (and the fd closed, releasing the lock)
# before the process actually exits.
_sync_lock_file = None

# How long _acquire_sync_lock() will retry a contended lock before giving up
# and proceeding without it (seconds). See that function's docstring for why
# a bound exists at all.
_SYNC_LOCK_ACQUIRE_TIMEOUT_S = 60


def _acquire_sync_lock() -> None:
    """Acquire a SHARED advisory lock on data/sync.lock, then hold it until
    process exit. Shared, not exclusive: any number of sync runs may
    legitimately overlap and each holds its own shared lock concurrently.
    auto-deploy.sh takes an EXCLUSIVE lock on the same file around its whole
    restart section, so this normally only contends for the brief window a
    restart is actually in flight.

    Bounded, non-blocking retry — found on review: a plain blocking
    `fcntl.flock(LOCK_SH)` has no timeout, so if the exclusive holder's
    section runs unusually long (macOS: up to two restart_cycles, each with
    up to a 600s health-check timeout — roughly 21 minutes worst case), a
    3 AM sync could hang silently before it ever logs anything or registers
    a row in sync_health.db, while whatever launched it (a wrapper's own
    watchdog) counts down against a process that hasn't even started its
    real work yet. Retries LOCK_SH|LOCK_NB once a second for up to
    _SYNC_LOCK_ACQUIRE_TIMEOUT_S, logging once on the first contended
    attempt, then gives up and proceeds WITHOUT the lock — best-effort, same
    as the plain "could not open the file" case below: a failure to acquire
    it just means auto-deploy falls back to the systemd-unit check, not a
    reason to abort the sync itself. This only protects against a
    normal-length restart, not one that's actually stuck; proceeding
    unprotected after a bounded wait is safer than hanging the whole
    nightly sync indefinitely.
    """
    global _sync_lock_file
    try:
        SYNC_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        _sync_lock_file = open(SYNC_LOCK_PATH, "w")
    except OSError as e:
        # A buried `logger.warning` would not be enough here — given
        # the consequence (auto-deploy can't see this sync and may restart a
        # service on top of it, the exact OOM host-freeze this mechanism
        # exists to prevent), it goes through the same Telegram path a real
        # sync failure does, not just the log file.
        msg = (
            f"Could not open sync lock file {SYNC_LOCK_PATH}: {e} — this "
            "sync will run WITHOUT the lock, so auto-deploy cannot tell "
            "it's in progress."
        )
        logger.warning(msg)
        try:
            from api.services.telegram import send_message
            send_message(f"🚨 *LifeOS Sync*\n{msg}")
        except Exception:
            pass  # best-effort — a notification failure must not abort the sync
        return

    deadline = time.monotonic() + _SYNC_LOCK_ACQUIRE_TIMEOUT_S
    logged_contention = False
    while True:
        try:
            fcntl.flock(_sync_lock_file.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            return
        except OSError:
            if not logged_contention:
                logger.info(
                    f"Sync lock ({SYNC_LOCK_PATH}) is held — likely a deploy "
                    f"restart in progress; waiting up to {_SYNC_LOCK_ACQUIRE_TIMEOUT_S}s"
                )
                logged_contention = True
            if time.monotonic() >= deadline:
                logger.warning(
                    f"Could not acquire sync lock within {_SYNC_LOCK_ACQUIRE_TIMEOUT_S}s "
                    "— proceeding without it"
                )
                return
            time.sleep(1)


def _handle_sigterm(signum, frame):
    """Clean up sync_health.db on SIGTERM so we don't leave stale RUNNING rows."""
    if _active_run_id is not None:
        try:
            record_sync_complete(
                _active_run_id,
                SyncStatus.FAILED,
                error_message=f"Process killed by signal {signum} during {_active_source}",
            )
        except Exception:
            pass  # Best-effort — DB may be locked
    # Restore LLM if we stopped it
    if _llm_stopped_for_sync and _llm_was_running_before_sync:
        _start_llm()
    # No lock cleanup needed here (unlike the old marker file): the kernel
    # releases the flock the moment this process exits below, including for
    # signals that skip this handler entirely (e.g. SIGKILL).
    sys.exit(128 + signum)


signal.signal(signal.SIGTERM, _handle_sigterm)

# Markdown error log in Notes directory (for visibility)
NOTES_ERROR_LOG = settings.vault_path / "LifeOS" / "sync_errors.md"


def log_error_to_markdown(source: str, error_msg: str, error_type: str = "error"):
    """
    Log an error to the markdown file in Notes for visibility.

    Errors are prepended so the most recent appear at the top.
    """
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    entry = f"""
## {timestamp} - {source.upper()} - {error_type}

```
{error_msg[:2000]}
```

---
"""

    _write_to_markdown_log(entry)


def log_sync_summary_to_markdown(result: dict, trigger: str = "unknown"):
    """
    Log a sync run summary to the markdown file.

    Always logs to provide visibility into sync history.
    """
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # Format duration
    duration_secs = result.get("duration_seconds", 0)
    if duration_secs:
        mins, secs = divmod(int(duration_secs), 60)
        duration_str = f"{mins}m {secs}s"
    else:
        duration_str = "N/A"

    lines = [
        f"## {timestamp} - SYNC SUMMARY ({trigger})",
        "",
        f"**Status:** {result['succeeded']}/{result['sources_run']} succeeded, {result['failed']} failed",
        f"**Duration:** {duration_str}",
    ]

    # Failed sources
    if result["failed"] > 0:
        lines.append("")
        lines.append("**Failed:**")
        for src in result.get("failed_sources", []):
            error = result.get("results", {}).get(src, {}).get("error", "unknown error")
            # Truncate error for readability
            error_short = error[:80] + "..." if len(error) > 80 else error
            lines.append(f"- {src}: {error_short}")

    # Dependency-skipped sources
    dep_skipped_sources = result.get("dep_skipped_sources", [])
    if dep_skipped_sources:
        lines.append("")
        lines.append(f"**Skipped — dependency failed ({len(dep_skipped_sources)}):**")
        for src in dep_skipped_sources:
            failed_deps = result.get("results", {}).get(src, {}).get("failed_dependencies", [])
            lines.append(f"- {src} (needs: {', '.join(failed_deps)})")

    # New records summary
    people_created = result.get("people_created", 0)
    interactions_created = result.get("interactions_created", 0)

    if people_created > 0 or interactions_created > 0:
        lines.append("")
        lines.append("**New Records:**")
        if people_created > 0:
            people_by_src = result.get("people_by_source", {})
            src_details = ", ".join(f"{s}: {c}" for s, c in people_by_src.items() if c > 0)
            lines.append(f"- People: {people_created}" + (f" ({src_details})" if src_details else ""))
        if interactions_created > 0:
            interactions_by_src = result.get("interactions_by_source", {})
            src_details = ", ".join(f"{s}: {c}" for s, c in interactions_by_src.items() if c > 0)
            lines.append(f"- Interactions: {interactions_created}" + (f" ({src_details})" if src_details else ""))

    # Repeated-identical-yield sources — excluded from "New Records"
    # above because a constant non-zero count across consecutive runs is
    # evidence of re-importing unchanged upstream data, not real new
    # records. Called out here so the run isn't just silently under-counted.
    repeated_yield_sources = result.get("repeated_yield_sources", [])
    if repeated_yield_sources:
        lines.append("")
        lines.append(f"**Possible stale re-import ({len(repeated_yield_sources)}, not counted as new):**")
        for src in repeated_yield_sources:
            info = result.get("results", {}).get(src, {}).get("repeated_yield", {})
            value = info.get("repeated_value")
            runs = info.get("consecutive_runs")
            if value is not None and runs is not None:
                lines.append(f"- {src}: {value:.0f} records, {runs} runs in a row")
            else:
                lines.append(f"- {src}")

    # Sources that produced nothing — one line each, only when non-empty.
    yield_collapsed_sources = result.get("yield_collapsed_sources", [])
    if yield_collapsed_sources:
        lines.append("")
        lines.append(f"**Produced no records (normally do):** {', '.join(yield_collapsed_sources)}")
    never_yielded_sources = result.get("never_yielded_sources", [])
    if never_yielded_sources:
        lines.append("")
        lines.append(f"**Never produced records:** {', '.join(never_yielded_sources)}")

    # Apple Data Agent SHA drift — a silently-broken self-update on
    # the (installer-configurable) export agent, surfaced here instead of a
    # log line no batched report reads.
    apple_agent_sha_drift = result.get("apple_agent_sha_drift")
    if apple_agent_sha_drift:
        lines.append("")
        lines.append("**Apple Data Agent SHA drift:**")
        lines.append(f"- {apple_agent_sha_drift}")

    lines.append("")
    lines.append("---")

    entry = "\n" + "\n".join(lines) + "\n"
    _write_to_markdown_log(entry)


# ---------------------------------------------------------------------------
# Human queue integration — files/resolves operator-only-failure
# cards through the local HTTP API, never the in-process TaskManager (this
# script runs as a separate process from the API server — the same rule the
# maintenance-mode toggle above follows). Every entry point below is wrapped
# so a filing failure never raises into the sync run itself.
# ---------------------------------------------------------------------------

_HUMAN_QUEUE_API_BASE = "http://localhost:8000"


def _human_queue_request(method: str, path: str, payload: dict | None = None) -> dict | None:
    """Call a human-queue endpoint. Returns the parsed JSON body, or None on
    any failure (network, non-2xx, bad JSON) — logged, never raised."""
    logger = logging.getLogger(__name__)
    try:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(
            f"{_HUMAN_QUEUE_API_BASE}{path}",
            data=data,
            headers={"Content-Type": "application/json"} if data is not None else {},
            method=method,
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read()
            return json.loads(body) if body else {}
    except Exception as e:
        logger.warning(f"human-queue: {method} {path} failed: {e}")
        return None


def _human_queue_file_card(
    title: str, notes: str = "", key: str | None = None, done_when: dict | None = None
) -> None:
    payload: dict = {"title": title, "notes": notes}
    if key:
        payload["key"] = key
    if done_when:
        payload["done_when"] = done_when
    _human_queue_request("POST", "/api/tasks/human-queue", payload)


def _human_queue_resolve_key(key: str, note: str = "") -> None:
    _human_queue_request("PUT", f"/api/tasks/human-queue/{key}/resolve", {"note": note})


def _human_queue_open_keys() -> set[str]:
    body = _human_queue_request("GET", "/api/tasks/human-queue")
    if not body:
        return set()
    return {c.get("key") for c in body.get("cards", []) if c.get("key")}


def _sanitize_human_queue_error_text(error_text: str) -> str:
    """Sanitize raw sync error text before it's filed as a Human-queue
    card's notes body.

    A literal `\\r` desyncs from the task store's `\\n`-joined notes body,
    which silently drops the whole card (`task_manager._validate_text_
    fields`) rather than raising anything this script would see; a literal
    `<!--` could forge a new `<!-- id:.. -->` comment on the next reindex,
    hijacking another task's id. Also redact any Telegram bot token that
    leaked into the error text (the same pattern `api/services/
    log_redaction` scrubs from httpx logs) before it's ever written to the
    vault. Truncated to the same 2000 chars as before.
    """
    text = error_text.replace("\r\n", "\n").replace("\r", " ")
    text = text.replace("<!--", "<! --")
    text = TELEGRAM_TOKEN_PATTERN.sub(REDACTED_TOKEN, text)
    return text[:2000]


def file_human_queue_cards_for_sync(result: dict) -> None:
    """File a keyed Human-queue card for each source this run's summary
    classifies as a real failure (`result['failed_sources']` — a source
    that's disabled/unconfigured, or skipped because a dependency failed,
    never enters that list), and resolve any already-filed `sync:<source>`
    card for a source that succeeded this run.

    Hooked from the summary path (called once after the full run, alongside
    `send_sync_summary_telegram`) rather than instrumented into
    `sync_health.record_sync_complete`/`record_sync_error` at each of
    `run_sync`'s many internal call sites (retries, duration-collapse,
    yield-collapse, ...) — a single, easily-testable seam, and
    `failed_sources` is already exactly the right classification
    (the same list the Telegram/markdown summaries report). Never raises
    into the sync run.
    """
    logger = logging.getLogger(__name__)
    try:
        open_keys = _human_queue_open_keys()
        failed_sources = set(result.get("failed_sources", []))

        for source in failed_sources:
            stats = result.get("results", {}).get(source) or {}
            error_text = stats.get("error") or "sync failed"
            _human_queue_file_card(
                title=f"Sync source '{source}' needs attention",
                notes=_sanitize_human_queue_error_text(error_text),
                key=f"sync:{source}",
            )

        # Resolve only a source that actually ran and succeeded this run —
        # a source that's skipped (disabled, not due, dependency-skipped,
        # or a mid-run skip like missing credentials) never ran, so its
        # open card (if any) must stay open, not get marked "sync
        # succeeded". Also skip sources without an open card at all —
        # avoids a resolve HTTP call (and its inevitable 404) for every
        # healthy source on every run.
        for source, stats in result.get("results", {}).items():
            if source in failed_sources:
                continue
            if not stats or not stats.get("success") or stats.get("skipped") or stats.get("dry_run"):
                continue
            key = f"sync:{source}"
            if key in open_keys:
                _human_queue_resolve_key(key, note="sync succeeded")
    except Exception as e:
        logger.warning(f"human-queue: sync integration failed: {e}")


def file_human_queue_card_for_monarch(mstatus: dict) -> None:
    """File the `monarch-reauth` card when the Monarch session is expired or
    missing, with a `done_when` endpoint check the worker's poll tick
    resolves automatically once re-auth succeeds. A no-op for any
    other status. Never raises."""
    logger = logging.getLogger(__name__)
    try:
        if mstatus.get("status") not in ("expired", "missing"):
            return
        _human_queue_file_card(
            title="Monarch session needs re-authentication",
            notes=mstatus.get("message", ""),
            key="monarch-reauth",
            done_when={
                "type": "endpoint",
                "path": "/api/monarch/session_status",
                "pointer": "/status",
                "equals": "ok",
            },
        )
    except Exception as e:
        logger.warning(f"human-queue: Monarch re-auth filing failed: {e}")


def _mark_summary_reached() -> None:
    """Touch ``$LIFEOS_SYNC_SUMMARY_MARKER`` (set by run_sync_wrapper.sh), if set."""
    marker = os.environ.get("LIFEOS_SYNC_SUMMARY_MARKER")
    if not marker:
        return
    try:
        Path(marker).touch()
    except OSError as e:
        logger.warning(f"Could not write sync summary marker {marker}: {e}")


def send_sync_summary_telegram(result: dict, trigger: str = "unknown"):
    """
    Send formatted sync summary to Telegram after sync completes.

    Sends for all sync runs (manual and scheduled) with categorized stats.
    """
    from api.services.telegram import send_message

    # Format duration
    duration_secs = result.get("duration_seconds", 0)
    if duration_secs:
        mins, secs = divmod(int(duration_secs), 60)
        duration_str = f"{mins}m {secs}s"
    else:
        duration_str = "N/A"

    # Build message
    collapsed_sources = result.get("duration_collapsed_sources", [])
    status_emoji = (
        "✅"
        if result["failed"] == 0
        and not collapsed_sources
        and not result.get("investments_stale")
        and not result.get("repeated_yield_sources")
        and not result.get("apple_agent_sha_drift")
        and not result.get("results", {}).get("crm_vectorstore", {}).get("removal_skipped")
        and not result.get("results", {}).get("strengths", {}).get("service_senders_held_back")
        and not result.get("results", {}).get("consistency_verify", {}).get("auto_fix_skipped")
        else "⚠️"
    )
    lines = [
        f"{status_emoji} *LifeOS Sync Complete*",
        f"Trigger: {trigger}",
        f"Status: {result['succeeded']}/{result['sources_run']} succeeded",
        f"Duration: {duration_str}",
    ]

    # Failed sources
    if result["failed"] > 0:
        lines.append("")
        lines.append(f"*Failed ({result['failed']}):*")
        for src in result.get("failed_sources", []):
            lines.append(f"  • {src}")

    # Suspiciously fast completions (possible silent no-ops)
    if collapsed_sources:
        lines.append("")
        lines.append(f"*Suspiciously fast ({len(collapsed_sources)}):*")
        for src in collapsed_sources:
            info = result.get("results", {}).get(src, {}).get("duration_collapse", {})
            elapsed = info.get("elapsed_seconds")
            typical = info.get("typical_seconds")
            if elapsed is not None and typical is not None:
                lines.append(f"  • {src}: {elapsed:.1f}s vs typical {typical:.0f}s — possible silent no-op")
            else:
                lines.append(f"  • {src}: possible silent no-op")

    # Dependency-skipped sources
    dep_skipped_sources = result.get("dep_skipped_sources", [])
    if dep_skipped_sources:
        lines.append("")
        lines.append(f"*Skipped — dependency failed ({len(dep_skipped_sources)}):*")
        for src in dep_skipped_sources:
            failed_deps = result.get("results", {}).get(src, {}).get("failed_dependencies", [])
            lines.append(f"  • {src} (needs: {', '.join(failed_deps)})")

    # New records summary
    people_created = result.get("people_created", 0)
    interactions_created = result.get("interactions_created", 0)

    if people_created > 0 or interactions_created > 0:
        lines.append("")
        if people_created > 0:
            people_by_src = result.get("people_by_source", {})
            lines.append(f"*New People:* {people_created}")
            for src, count in people_by_src.items():
                if count > 0:
                    lines.append(f"  • {src}: {count}")

        if interactions_created > 0:
            interactions_by_src = result.get("interactions_by_source", {})
            lines.append(f"*New Interactions:* {interactions_created}")
            for src, count in interactions_by_src.items():
                if count > 0:
                    lines.append(f"  • {src}: {count}")

    # Consistency verification results
    consistency = result.get("results", {}).get("consistency_verify", {})
    if consistency.get("success") and not consistency.get("dry_run"):
        total_issues = consistency.get("total_issues", 0)
        total_fixed = consistency.get("total_fixed", 0)
        if total_issues > 0:
            lines.append("")
            if consistency.get("auto_fix_skipped"):
                lines.append(f"⚠️ *Data Issues:* {total_issues} found, {total_fixed} auto-fixed")
                lines.append("  Manual review needed:")
                for item in consistency.get("review") or []:
                    lines.append(f"  • {item}")
            else:
                lines.append(f"🔧 *Data Issues:* {total_issues} found, {total_fixed} auto-fixed")

    # People index removal held back by its safety limit: the index keeps stale
    # people until an operator looks, so this has to reach them.
    people_index = result.get("results", {}).get("crm_vectorstore", {})
    if people_index.get("removal_skipped"):
        lines.append("")
        lines.append(f"⚠️ *People index not pruned:* {people_index.get('people_stale', 0)} stale entries kept")
        lines.append("  Safety limit hit — manual review needed")

    # New services stay visible and keep taking circle slots until someone runs the
    # reviewed repair, so a hold-back has to reach an operator.
    held_back = result.get("results", {}).get("strengths", {}).get("service_senders_held_back")
    if held_back:
        lines.append("")
        lines.append(f"⚠️ *Service filter held back:* {held_back} rows waiting")
        lines.append("  Review and run repair_service_senders.py")

    # Investments-snapshot freshness — surface the stale WARNING here so
    # it reaches the operator (the bare log line does not feed any batched report).
    investments_stale = result.get("investments_stale")
    if investments_stale:
        lines.append("")
        lines.append("⚠️ *Investments snapshot stale:*")
        lines.append(f"  {investments_stale}")

    # Apple Data Agent SHA drift — surface here so a silently-broken
    # export agent's self-update reaches the operator (the bare log line
    # does not feed any batched report).
    apple_agent_sha_drift = result.get("apple_agent_sha_drift")
    if apple_agent_sha_drift:
        lines.append("")
        lines.append("⚠️ *Apple Data Agent SHA drift:*")
        lines.append(f"  {apple_agent_sha_drift}")

    # Repeated-identical-yield sources — a constant non-zero count
    # across consecutive runs is evidence of re-importing unchanged upstream
    # data, not real new records. Called out explicitly since these counts
    # are excluded from "New People"/"New Interactions" above.
    repeated_yield_sources = result.get("repeated_yield_sources", [])
    if repeated_yield_sources:
        lines.append("")
        lines.append(f"*Possible stale re-import ({len(repeated_yield_sources)}, not counted as new):*")
        for src in repeated_yield_sources:
            info = result.get("results", {}).get(src, {}).get("repeated_yield", {})
            value = info.get("repeated_value")
            runs = info.get("consecutive_runs")
            if value is not None and runs is not None:
                lines.append(f"  • {src}: {value:.0f} records, {runs} runs in a row")
            else:
                lines.append(f"  • {src}")

    # Sources that produced nothing — one line each, only when non-empty.
    yield_collapsed_sources = result.get("yield_collapsed_sources", [])
    if yield_collapsed_sources:
        lines.append("")
        lines.append(f"*Produced no records (normally do):* {', '.join(yield_collapsed_sources)}")
    never_yielded_sources = result.get("never_yielded_sources", [])
    if never_yielded_sources:
        lines.append("")
        lines.append(f"*Never produced records:* {', '.join(never_yielded_sources)}")

    try:
        success = send_message("\n".join(lines))
        if success:
            logger.info("Sync summary sent to Telegram")
        else:
            logger.warning("Failed to send sync summary to Telegram")
    except Exception as e:
        logger.warning(f"Error sending sync summary to Telegram: {e}")


def _write_to_markdown_log(entry: str):
    """Write an entry to the markdown log file, prepending after the header."""
    try:
        # Ensure directory exists
        NOTES_ERROR_LOG.parent.mkdir(parents=True, exist_ok=True)

        if NOTES_ERROR_LOG.exists():
            existing = NOTES_ERROR_LOG.read_text()
        else:
            existing = """# LifeOS Sync Errors

This file tracks errors from the nightly sync process. Most recent errors appear first.

---
"""

        # Prepend new entry after the header
        header_end = existing.find("---\n")
        if header_end != -1:
            header = existing[:header_end + 4]
            body = existing[header_end + 4:]
            new_content = header + entry + body
        else:
            new_content = existing + entry

        NOTES_ERROR_LOG.write_text(new_content)
        logger.info(f"Entry logged to {NOTES_ERROR_LOG}")

    except Exception as e:
        logger.warning(f"Failed to write to markdown error log: {e}")

logger = logging.getLogger(__name__)
LOG_DIR = Path(__file__).parent.parent / "logs"
log_file: Path | None = None
_sync_log_handler: logging.FileHandler | None = None


def configure_sync_logging() -> Path:
    """Attach the timestamped, redacted file log when a sync actually runs.

    Importing this module is part of test collection and must be read-only.
    The handler is process-scoped so repeated callable invocations keep the
    existing single-run log rather than adding duplicate file handlers.
    """
    global log_file, _sync_log_handler
    if _sync_log_handler is not None and log_file is not None:
        return log_file

    LOG_DIR.mkdir(exist_ok=True)
    log_file = LOG_DIR / f"sync_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
    root = logging.getLogger()
    root.setLevel(min(root.level, logging.INFO))
    formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(message)s')
    if not root.handlers:
        stream_handler = logging.StreamHandler(sys.stdout)
        stream_handler.setFormatter(formatter)
        root.addHandler(stream_handler)
    _sync_log_handler = logging.FileHandler(log_file)
    _sync_log_handler.setFormatter(formatter)
    root.addHandler(_sync_log_handler)
    configure_telegram_log_redaction()
    return log_file

# =============================================================================
# UNIFIED SYNC ORDER - Organized by Phase
# =============================================================================
#
# Phase 1: Data Collection - Pull fresh data from all external sources
# Phase 2: Entity Processing - Link source entities to canonical people
# Phase 3: Relationship Building - Build relationships and compute metrics
# Phase 4: Vector Store Indexing - Index content with fresh people data
# Phase 5: Content Sync - Pull external content into vault
#
# This order ensures downstream processes have access to fresh upstream data.
# =============================================================================

SYNC_ORDER = [
    # === Phase 1: Data Collection ===
    # Pull fresh data from all external sources (no dependencies on each other)
    "gmail_personal",            # Personal Gmail sent + received + CC
    "gmail_work",               # Work Gmail sent + received + CC
    "gmail_work2",              # Second work Gmail sent + received + CC
    "calendar_personal",        # Personal Google Calendar events
    "calendar_work",            # Work Google Calendar events
    "calendar_work2",           # Second work Google Calendar events
    "linkedin",                 # LinkedIn connections CSV
    "contacts",                 # Apple Contacts (native via pyobjc, or imported from the export agent)
    # NOTE: phone and imessage are NOT in this list on macOS - they require Full Disk Access
    # which launchd doesn't have. They run via cron at 2:50 AM through Terminal.app:
    #   - scripts/run_sync_with_fda.sh (cron entry, opens Terminal)
    #   - scripts/run_fda_syncs.py (actual sync runner with health tracking)
    # Cron schedule: 50 2 * * * /path/to/run_sync_with_fda.sh
    #
    # On Linux, Apple data is imported from the (installer-configurable)
    # export agent's exports. WhatsApp is also bundled into the apple_import
    # step (the export agent runs wacli and rsyncs whatsapp.json alongside
    # the other exports).
    "apple_import",             # Import Apple data + WhatsApp from the export agent (Linux only)
    "slack",                    # Slack users + DM messages

    # === Phase 2: Entity Processing ===
    # Link source entities to canonical PersonEntity records
    "link_slack",               # Link Slack users to people by email
    "imessage",                 # Create interactions from iMessage data (links its own unlinked messages internally)
    "link_imessage",            # Retroactive: backfill phone-based links against latest CRM data (runs after imessage — see depends_on)
    "create_contact_persons",   # Create people for contacts with iMessage evidence but no person yet
    "link_source_entities",     # Retroactive linking for all unlinked entities
    "photos",                   # Sync Photos face data to people
    "pendant_interactions",     # In-person rows from the Pendant feed (after calendar and phone rows exist, which it dedups against)

    # === Phase 2b: Stale ID Cleanup ===
    # Re-point interactions with stale merged person IDs BEFORE relationship building
    "repoint_stale_ids",        # Fix interactions pointing to old merged person IDs

    # === Phase 3: Relationship Building ===
    # Build relationships using all collected interaction data
    # Each sync script refreshes its own affected stats, but we do a full
    # refresh here to catch anything missed (photos, edge cases, timestamps)
    "person_stats_full",        # Full refresh of all PersonEntity counts + timestamps
    "relationship_discovery",   # Discover relationships, populate edge weights
    "push_birthdays",           # Push LifeOS birthdays to Apple Contacts

    # === Phase 4: Vector Store Indexing ===
    # Index content with fresh people data available for entity resolution
    "vault_tag",                # Incremental Jev tagging of changed notes (no GPU, not an embedding source); before the reindex so chunk context carries fresh tag phrases
    "vault_reindex",            # Full reindex with LLM summaries (no timeout)
    # `strengths` runs AFTER vault_reindex, not with the other Phase 3
    # relationship work, because vault_reindex *creates people* from vault
    # mentions. Ranked before it, those people are never scored: they get a
    # NULL relationship_strength and NULL dunbar_circle until the following
    # night. Observed on a real install as 243 circle-less people, all of them
    # created by that night's own vault_reindex (7354 people in the store vs
    # 7084 seen by strengths). sync_strengths.py's own docstring already says
    # it "should run after all other syncs"; this makes the ordering match.
    # It stays ahead of crm_vectorstore so indexed people carry fresh scores.
    "strengths",                # Calculate relationship strength scores
    "crm_vectorstore",          # Index CRM people for semantic search

    # === Phase 5: Content Sync ===
    # Pull external content into vault (will be indexed on next run)
    "google_docs",              # Sync Google Docs to vault as markdown
    "google_sheets",            # Sync Google Sheets to vault as markdown
    "monarch_money",            # Monthly financial summary (runs on 1st only)

    # === Phase 6: Post-Sync Cleanup ===
    # Clean up entity data quality issues after all other syncs
    "entity_cleanup",           # Auto-hide obvious non-human entities (noreply@, newsletters)

    # === Phase 7: Consistency Verification ===
    # Verify cross-store data consistency after all syncs complete
    "consistency_verify",       # Check orphans, stale merged IDs, cached counts

    # === Summary Queue ===
    # Last, so its budget delays no other source, and after any LLM restart.
    # Nothing later reads summaries. The vault map pages read them during
    # vault_reindex, so they pick up tonight's summaries tomorrow.
    "vault_summaries",          # Generate queued LLM summaries into BM25
]

# Scripts that can be run directly
SYNC_SCRIPTS = {
    # Phase 1: Data Collection
    "gmail_personal": ("scripts/sync_gmail_calendar_interactions.py", ["--execute", "--gmail-only", "--account", "personal", "--days", "30"]),
    "gmail_work": ("scripts/sync_gmail_calendar_interactions.py", ["--execute", "--gmail-only", "--account", "work", "--days", "30"]),
    "gmail_work2": ("scripts/sync_gmail_calendar_interactions.py", ["--execute", "--gmail-only", "--account", "work2", "--days", "30"]),
    "calendar_personal": ("scripts/sync_gmail_calendar_interactions.py", ["--execute", "--calendar-only", "--account", "personal", "--days", "30"]),
    "calendar_work": ("scripts/sync_gmail_calendar_interactions.py", ["--execute", "--calendar-only", "--account", "work", "--days", "30"]),
    "calendar_work2": ("scripts/sync_gmail_calendar_interactions.py", ["--execute", "--calendar-only", "--account", "work2", "--days", "30"]),
    "linkedin": ("scripts/sync_linkedin.py", ["--execute"]),
    "contacts": ("scripts/sync_apple_contacts.py", ["--execute"]),
    "apple_import": ("scripts/apple_data_import.py", ["--execute"]),
    "phone": ("scripts/sync_phone_calls.py", ["--execute"]),
    "imessage": ("scripts/sync_imessage_interactions.py", ["--execute"]),
    "slack": ("scripts/sync_slack.py", ["--execute"]),

    # Phase 2: Entity Processing
    "link_slack": ("scripts/link_slack_entities.py", ["--execute"]),
    "link_imessage": ("scripts/link_imessage_entities.py", ["--execute"]),
    "create_contact_persons": ("scripts/create_contact_persons.py", ["--execute"]),
    "link_source_entities": ("scripts/link_source_entities.py", ["--execute"]),
    "photos": ("scripts/sync_photos.py", ["--execute"]),
    "pendant_interactions": ("scripts/sync_pendant_interactions.py", []),

    # Phase 2b: Stale ID Cleanup
    "repoint_stale_ids": ("scripts/sync_repoint_stale_ids.py", ["--execute"]),

    # Phase 3: Relationship Building
    "person_stats_full": ("scripts/sync_person_stats.py", ["--full", "--execute"]),
    "relationship_discovery": ("scripts/sync_relationship_discovery.py", ["--execute"]),
    "strengths": ("scripts/sync_strengths.py", ["--execute"]),
    "push_birthdays": ("scripts/push_birthdays_to_contacts.py", ["--execute"]),

    # Phase 4: Vector Store Indexing
    "vault_reindex": ("scripts/sync_vault_reindex.py", ["--execute", "--budget-minutes"]),
    "vault_tag": ("scripts/sync_vault_tag.py", ["--execute"]),
    "crm_vectorstore": ("scripts/sync_crm_to_vectorstore.py", ["--execute"]),
    "vault_summaries": ("scripts/sync_vault_summaries.py", ["--execute"]),

    # Phase 5: Content Sync
    "google_docs": ("scripts/sync_google_docs.py", ["--execute"]),
    "google_sheets": ("scripts/sync_google_sheets.py", ["--execute"]),
    "monarch_money": ("scripts/sync_monarch_money.py", ["--execute"]),

    # Phase 6: Post-Sync Cleanup
    "entity_cleanup": ("scripts/sync_entity_cleanup.py", ["--execute"]),

    # Phase 7: Consistency Verification
    "consistency_verify": ("scripts/sync_consistency_verify.py", ["--execute"]),
}

# Per-source timeout overrides (seconds)
# Default is 60 minutes (3600).
DEFAULT_SYNC_TIMEOUT = 3600  # 60 minutes

SYNC_TIMEOUTS = {
    "vault_reindex": 14400,          # 4 hours - incremental is typically 10-30min, but a
                                     #            `--force` full reindex of a ~6K-file vault
                                     #            plus per-file summary calls fits in ~3-4h
    # The wait for a restarting LLM, its own budget, the longest single LLM call,
    # and a margin.
    "vault_summaries": (
        LLM_READY_WAIT_SECONDS + settings.summary_retry_budget_seconds + settings.ollama_retry_timeout + 300
    ),
    "vault_tag": 3600,               # 1 hour - nightly delta is ~tens of notes; a full backfill is ~8 min
    "slack": 7200,                   # 2 hours - ~100 linked DMs + group DMs, rate-limited
    "google_docs": 300,              # 5 minutes - normally takes ~9s, hangs on expired OAuth
    "google_sheets": 300,            # 5 minutes - normally takes ~1s, hangs on expired OAuth
}


# Personal Google account sources — unlike work/work2 (explicit opt-in
# booleans below) there's no separate on/off toggle for personal, since it's
# the default account most installs set up first. "Configured" for personal
# means its OAuth credentials file exists — same signal
# get_configured_accounts() uses for work/work2 in api/services/google_auth.py.
# Kept as a plain path check here (not imported from google_auth) to avoid
# pulling google-auth-oauthlib into this module for a one-line check.
PERSONAL_GOOGLE_SOURCES = {"gmail_personal", "calendar_personal"}


def _personal_google_credentials_exist() -> bool:
    return (Path(__file__).parent.parent / "config" / "credentials-personal.json").exists()


def _pendant_feed_configured() -> bool:
    from api.services.pendant_feed import feed_token
    return bool(feed_token())


def get_disabled_work_sources() -> set[str]:
    """
    Return set of sources that should be skipped because they aren't configured.

    Work integrations are disabled by default for safety - work data will only be
    synced if explicitly enabled via environment variables. Personal Google has
    no such toggle, but is gated the same way once its credentials are absent —
    without the gate, absence would reach sync_gmail_calendar_interactions.py
    unguarded and raise FileNotFoundError, recorded as SyncStatus.FAILED every
    night on any install that never set up personal Gmail/Calendar.
    """
    disabled = set()

    has_work_domain = bool(settings.work_email_domain)

    if not settings.sync_work_gmail or not has_work_domain:
        disabled.add("gmail_work")

    if not settings.sync_work_calendar or not has_work_domain:
        disabled.add("calendar_work")

    has_work2_domain = bool(settings.work_email_domain_2)

    if not settings.sync_work2_gmail or not has_work2_domain:
        disabled.add("gmail_work2")

    if not settings.sync_work2_calendar or not has_work2_domain:
        disabled.add("calendar_work2")

    # Slack requires explicit opt-in
    if not settings.sync_slack:
        disabled.add("slack")
        disabled.add("link_slack")

    if not _personal_google_credentials_exist():
        disabled.update(PERSONAL_GOOGLE_SOURCES)

    if not _pendant_feed_configured():
        disabled.add("pendant_interactions")

    return disabled


# Duration-collapse detection: a source that typically takes
# minutes completing in a fraction of a second is the signature of a silent
# no-op (e.g. credentials missing from the child env). Exit-code hardening in
# the sync scripts catches the known skip paths; this catches unknown ones.
DURATION_COLLAPSE_MIN_TYPICAL_SECONDS = 60.0
# Floor of the relative elapsed threshold: a run is "collapsed" when it
# finishes under max(this floor, 5% of typical), shrinking the blind spot
# for slow sources (e.g. a 450s-typical sync no-oping in 10s).
DURATION_COLLAPSE_MAX_ELAPSED_SECONDS = 2.0


def _detect_duration_collapse(source: str, elapsed_seconds: float) -> dict | None:
    """Return collapse info if this run finished suspiciously fast, else None.

    A source whose SYNC_SOURCES entry sets ``duration_varies`` is exempt: a short
    run is ordinary for it, so its typical duration says nothing.

    Never raises — a sync_health DB hiccup must not fail the sync itself.
    """
    if SYNC_SOURCES.get(source, {}).get("duration_varies"):
        return None
    try:
        typical = get_typical_duration_seconds(source)
    except Exception as e:
        logger.warning(f"Duration-collapse check failed for {source}: {e}")
        return None

    if typical is None:
        return None
    elapsed_threshold = max(DURATION_COLLAPSE_MAX_ELAPSED_SECONDS, 0.05 * typical)
    if typical > DURATION_COLLAPSE_MIN_TYPICAL_SECONDS and elapsed_seconds < elapsed_threshold:
        return {
            "elapsed_seconds": elapsed_seconds,
            "typical_seconds": typical,
        }
    return None


# Yield-collapse detection: duration collapse only catches sources
# that *used* to be slow. A source that always finishes instantly and always
# produces nothing is invisible to it — `entity_cleanup` silently stopped
# producing records in Feb 2026 and nobody noticed for months. Yield measures
# the thing we actually care about: did this run do anything.
YIELD_COLLAPSE_MIN_TYPICAL = 1.0
# A single empty run is normal (a quiet night with no new mail). Only a streak
# from a source that normally produces records indicates a silent failure.
YIELD_COLLAPSE_MIN_CONSECUTIVE = 3
# A source must have completed at least this many runs, all with zero output,
# before we call it dead — enough history that "nothing to do" is implausible.
NEVER_YIELDED_MIN_RUNS = 20
# Phases that legitimately do heavy work without reporting stats (entity
# resolution, relationship discovery) must not be flagged. Their runtime proves
# they are working; only near-instant sources are suspicious.
NEVER_YIELDED_MAX_AVG_SECONDS = 5.0


def _run_yield(stats: dict) -> int:
    """Records this run produced. Mirrors sync_health._row_yield (max, not sum —
    the stats keys overlap, so summing would double-count)."""
    return max(
        stats.get("created", 0) or 0,
        stats.get("updated", 0) or 0,
        stats.get("interactions_created", 0) or 0,
        stats.get("processed", 0) or 0,
    )


def _run_created(stats: dict) -> int:
    """Records this run reported as newly created. Updated and merely-processed
    records are excluded: re-checking or re-indexing existing data is steady
    work, not new upstream data. Mirrors sync_health._row_created (max, not
    sum — ``created`` already absorbs the categorized created counters)."""
    return max(
        stats.get("created", 0) or 0,
        stats.get("people_created", 0) or 0,
        stats.get("interactions_created", 0) or 0,
        stats.get("source_entities_created", 0) or 0,
    )


def _detect_yield_collapse(source: str, stats: dict) -> dict | None:
    """Return info if a source that normally produces records produced none.
    A source whose SYNC_SOURCES entry sets ``idle_is_normal`` is exempt.

    Never raises — a sync_health DB hiccup must not fail the sync itself.
    """
    if _run_yield(stats) > 0:
        return None
    if SYNC_SOURCES.get(source, {}).get("idle_is_normal"):
        return None  # declared in SYNC_SOURCES: zero yield is its normal state
    try:
        typical = get_typical_yield(source)
        # +1 for the run in flight: it isn't recorded yet, so the stored
        # history is one short of the true streak.
        streak = get_consecutive_zero_yield_runs(source) + 1
    except Exception as e:
        logger.warning(f"Yield-collapse check failed for {source}: {e}")
        return None

    if typical is None or typical < YIELD_COLLAPSE_MIN_TYPICAL:
        return None
    if streak < YIELD_COLLAPSE_MIN_CONSECUTIVE:
        return None
    return {"typical_yield": typical, "consecutive_zero_runs": streak}


def _detect_never_yielded(source: str, stats: dict) -> dict | None:
    """Return info if a source has never produced anything across many runs.

    This is the blind spot duration-collapse cannot cover: every run looks
    identical, so nothing stands out per-run. Long-running phases are exempt —
    their runtime shows they are working even when they report no stats — and
    so is any source whose SYNC_SOURCES entry sets ``idle_is_normal``.
    """
    if _run_yield(stats) > 0:
        return None
    if SYNC_SOURCES.get(source, {}).get("idle_is_normal"):
        return None  # declared in SYNC_SOURCES: zero yield is its normal state
    try:
        history = get_yield_history(source)
    except Exception as e:
        logger.warning(f"Never-yielded check failed for {source}: {e}")
        return None

    if history["runs"] < NEVER_YIELDED_MIN_RUNS or history["best_yield"] > 0:
        return None
    if history["avg_duration_seconds"] > NEVER_YIELDED_MAX_AVG_SECONDS:
        return None  # doing real work, just not reporting it
    return {
        "runs": history["runs"],
        "avg_duration_seconds": history["avg_duration_seconds"],
    }


# Repeated-yield detection: a dead export agent that leaves the
# same stale upstream file in place every night is invisible to yield
# collapse (yield collapse only fires on *zero* output) — the re-import
# re-processes byte-identical data and reports an identical non-zero count,
# night after night. Nathan's post-incident analysis found exactly this: a
# 10-night streak of "1294 created" / "3302 created" while five Apple
# sources were frozen, read by the nightly summary as thousands of healthy
# new records.
REPEATED_YIELD_MIN_CONSECUTIVE = 3
# Below this many created records an identical count proves nothing: a quiet
# source such as a personal calendar adds one or two genuinely new events a
# night, so the same small number recurs by chance. A stale re-import of a
# real upstream file produces hundreds or thousands.
REPEATED_YIELD_MIN_VALUE = 10


def _detect_repeated_yield(source: str, stats: dict) -> dict | None:
    """Return info if this run created the exact same non-zero number of new
    records as each of the last few runs — evidence of re-importing an
    unchanged upstream file and reporting it as new, rather than genuine
    repetition. Counts below ``REPEATED_YIELD_MIN_VALUE`` are never flagged,
    since small counts repeat by chance. Only created counts are compared; a source that re-checks the
    same population every night reports a constant updated/processed count
    legitimately.

    Never raises — a sync_health DB hiccup must not fail the sync itself.
    """
    this_yield = _run_created(stats)
    if this_yield < REPEATED_YIELD_MIN_VALUE:
        return None
    try:
        # +1 for the run in flight: it isn't recorded yet, so the stored
        # history is one short of the true streak (mirrors _detect_yield_collapse).
        streak = get_repeated_yield_streak(source, this_yield) + 1
    except Exception as e:
        logger.warning(f"Repeated-yield check failed for {source}: {e}")
        return None

    if streak < REPEATED_YIELD_MIN_CONSECUTIVE:
        return None
    return {"repeated_value": this_yield, "consecutive_runs": streak}


# A chronic never-yielded source (link_slack, repoint_stale_ids, google_sheets,
# etc.) is a fixed, known-benign condition every night — the goal is to
# report once, not nightly, not to warn every night
# forever. Re-warn periodically so a genuinely-fixed source's silence isn't
# permanent, but damp the common case.
NEVER_YIELDED_REWARN_DAYS = 7


def _recently_warned_never_yielded(source: str, within_days: int = NEVER_YIELDED_REWARN_DAYS) -> bool:
    """True if a ``never_yielded`` warning was already recorded for ``source``
    within the last ``within_days`` days.

    Never raises — a sync_health DB hiccup must not fail the sync. On error we
    fall through to "not recently warned", since a duplicate warning is
    harmless while a silently-dropped one defeats the point of the check.
    """
    try:
        cutoff = datetime.now(timezone.utc) - timedelta(days=within_days)
        for err in get_recent_errors(source=source, limit=20):
            if err.get("error_type") != "never_yielded":
                continue
            ts = err.get("timestamp")
            if not ts:
                continue
            err_dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            if err_dt.tzinfo is None:
                err_dt = err_dt.replace(tzinfo=timezone.utc)
            if err_dt >= cutoff:
                return True
    except Exception as e:
        logger.warning(f"Never-yielded rewarn check failed for {source}: {e}")
        return False
    return False


# =============================================================================
# Transient-failure retry
# =============================================================================
#
# Mechanism chosen: a retry loop inside this orchestrator, around each
# per-source subprocess invocation. Rejected alternatives:
#
#   - systemd Restart=/OnFailure on lifeos-sync.service: restarts the WHOLE
#     run_all_syncs.py invocation, which would re-run sources that already
#     succeeded tonight (explicitly out of scope per the issue: "Retrying the
#     whole pipeline. A source that succeeded must not be re-run") and loses
#     the in-memory `failed`/`dep_skipped` sets that the depends_on skip logic
#     relies on, so a partial restart would have to re-derive that state from
#     the DB — more moving parts for less precision.
#   - A follow-up systemd timer some minutes later: same "whole pipeline"
#     problem unless it's taught to run only the sources that failed, which
#     means persisting failure state across a process boundary and adding a
#     second scheduled unit — more infrastructure than a loop that already
#     has that state in memory for free.
#
# A loop here keeps everything in one process, reuses the existing
# depends_on skip logic untouched (that skip happens in run_all_syncs before
# run_sync is ever called, so a dependency-skipped source is never retried as
# though it had failed), and lets one attempt campaign share a single
# sync_runs row — so the retry doesn't skew the duration/yield history that
# other detectors rely on by counting one logical run twice.
#
# Idempotence: a retry re-runs a source's script from scratch, so a script
# that fails partway through (after writing some data) and then retries must
# not duplicate what it already wrote. This is not a new risk introduced
# here — the nightly sync already re-runs every script over overlapping
# windows every night, so a genuinely non-idempotent source would already be
# duplicating data on every ordinary night. A retry just does the same thing
# sooner. Verified per write path (not assumed):
#   - Sources writing through InteractionStore (most Phase 1/2 sources):
#     `UNIQUE INDEX idx_interactions_source_unique ON interactions(source_type,
#     source_id)` plus `INSERT OR IGNORE`/`ON CONFLICT ... DO UPDATE` in
#     interaction_store.py make a repeat write a no-op or a plain overwrite,
#     never a duplicate row.
#   - photos (sync_photos.py -> ApplePhotosSync): explicitly checks
#     `source_store.get_by_source(...)` before creating a SourceEntity, on
#     top of the InteractionStore guarantee above.
#   - monarch_money: `write_monthly_report` does a single `file_path
#     .write_text(content, ...)` — a full overwrite of a fixed-name file, not
#     an append. Re-running regenerates and overwrites the same file.
#   - google_docs / google_sheets: same full-overwrite `write_text` pattern
#     (gdoc_sync.py) as monarch_money.
#   - vault_reindex (IndexerService.index_all): explicitly designed to
#     survive a crash mid-run — progress is saved to a state file every 10
#     files, and both writes it makes per file are delete-then-add, not
#     append: `VectorStore.update_document` deletes existing chunks for that
#     file_path before adding new ones, and `BM25Index.delete_by_path` runs
#     before re-adding. Re-indexing the same file twice (which already
#     happens on ordinary incremental runs) is a no-op in effect.
#   - crm_vectorstore (person_indexer.index_person_to_vectorstore): same
#     delete-then-add pattern, keyed by `person:{person.id}`. Removing people
#     who left the eligible set deletes by the same key, so a repeat finds
#     nothing left to remove.
#   - push_birthdays_to_contacts: sets a single Apple Contacts field
#     (`setBirthday_`) to an exact value — setting it twice is the same as
#     setting it once, not an append.
# No source examined writes by unconditional append or by an external side
# effect (e.g. sending a message, charging something) that would make a
# repeat attempt unsafe. Per-source retry-eligibility metadata is therefore
# not needed — if a genuinely non-idempotent source turns up later, exclude
# it explicitly rather than adding a configuration surface for a
# hypothetical.
MAX_SYNC_RETRIES = 2  # up to 3 attempts total per source
RETRY_BACKOFF_SECONDS = [30, 120]  # wait before attempt 2, then before attempt 3

# Conservative allowlist: only failures that plausibly clear on their own get
# retried. Matched against the captured output (stdout+stderr, or whatever
# partial output was flushed before a timeout kill) — not against a specific
# library's error *wording*, since what Gmail's current "expired/revoked"
# message actually means is subject to change independently.
# These patterns key on the underlying signature instead: the DNS-resolution
# errno/exception names, generic connection-level failures, and rate-limit
# responses, which are stable across that kind of wording churn. Anything
# that doesn't match — bad config, auth/permission errors, unexpected
# exceptions, a bare timeout with no matching signature in its partial
# output — is treated as non-transient and is not retried; per the issue,
# the default when unsure must be "don't retry" (retrying a failure that
# reproduces identically burns the retry budget for nothing).
_TRANSIENT_ERROR_PATTERNS = [
    r"\[Errno -3\]",                        # getaddrinfo failure (glibc EAI_AGAIN)
    r"Temporary failure in name resolution",
    r"Name or service not known",
    r"nodename nor servname provided",
    r"NameResolutionError",
    r"gaierror",
    # Requires the quote urllib3 always emits immediately following this phrase
    # ("Failed to resolve 'host.name' (...)") — bare "Failed to resolve"
    # would also match this codebase's *entity*-resolution vocabulary
    # (e.g. "Failed to resolve duplicate entity for source_id=..."), which
    # is a real bug, not a network blip.
    r"Failed to resolve ['\"]",
    r"Failed to establish a new connection",
    r"Connection refused",
    r"Connection reset by peer",
    r"ConnectionResetError",
    r"RemoteDisconnected",
    r"Network is unreachable",
    r"\bETIMEDOUT\b",
    r"\bEHOSTUNREACH\b",
    r"\bECONNRESET\b",
    r"ConnectTimeout",
    r"ReadTimeout",
    # Negative lookahead excludes "RateLimiter" (a class name several HTTP
    # clients use) so an unrelated bug like "'RateLimiter' object has no
    # attribute 'foo'" doesn't get misread as an actual rate-limit response.
    r"rate.?limit(?!er)",
    r"ratelimited",
    r"Too Many Requests",
    # Bare "429" collides with line numbers, byte counts, and message ids in
    # an unrelated traceback — require status-code context on one side.
    r"(?:HTTP|status|response|code)[^\n]{0,40}\b429\b",
    r"\b429\b[^\n]{0,40}(?:Too Many Requests|rate.?limit)",
    r"503 Service Unavailable",
]
_TRANSIENT_ERROR_RE = re.compile("|".join(_TRANSIENT_ERROR_PATTERNS), re.IGNORECASE)


def _is_transient_failure(error_text: str | None) -> bool:
    """True only when ``error_text`` carries a recognizable connectivity or
    rate-limit signature. Conservative by construction: no match means "not
    transient", which is the safe default whenever the cause is unclear.
    """
    if not error_text:
        return False
    return bool(_TRANSIENT_ERROR_RE.search(error_text))


# Counter fields that get merged across a retry campaign (see
# `_merge_campaign_stats` and its call sites in run_sync). If attempt 1 does
# real work and then fails partway with a transient error, the sources are
# idempotent (see the idempotence note above MAX_SYNC_RETRIES) so attempt 2
# legitimately re-processes the same window and reports near-zero new
# counters for rows attempt 1 already wrote. Recording only the final
# attempt's numbers would under-report — or even zero out — a run that
# actually did work, and `_detect_yield_collapse`/the consecutive-zero-run
# streak read exactly these fields. Taking the max observed for each field
# across every attempt in the campaign guarantees a success-after-retry
# never reports less than the most any single attempt already achieved.
# (Mirrors `_run_yield`'s own reasoning: these fields overlap by
# construction, so max is the right merge — summing would double-count.)
_MERGEABLE_STAT_FIELDS = (
    "processed", "created", "updated", "errors",
    "people_created", "people_updated",
    "interactions_created", "source_entities_created",
)


def _merge_campaign_stats(campaign_stats: dict, attempt_stats: dict) -> None:
    """Update ``campaign_stats`` in place with the elementwise max of each
    mergeable field against ``attempt_stats``. Non-numeric/attempt-specific
    keys (e.g. ``skipped_reason``, ``duration_collapse``) are untouched —
    those describe the attempt that produced the final outcome, not the
    campaign as a whole.
    """
    for field in _MERGEABLE_STAT_FIELDS:
        if field in attempt_stats:
            campaign_stats[field] = max(campaign_stats.get(field, 0), attempt_stats.get(field, 0) or 0)


def _execute_sync_once(source: str, script_path: str, args: list, full_path: Path) -> dict:
    """Run exactly one subprocess attempt for ``source``.

    Deliberately does none of the sync_health/markdown recording — the
    retry loop in ``run_sync`` decides whether an attempt's failure is
    terminal (and thus worth persisting) or retryable, so persistence has to
    happen after that decision, not here.

    Returns a dict with:
        success: bool
        stats: dict — parsed SYNC_STATS/regex-fallback stats (partial on failure)
        error_type: str | None — "subprocess_error" | "timeout" | exception class name
        health_message: str | None — goes to sync_runs.error_message (short)
        log_message: str | None — goes to sync_errors.error_message
        markdown_message: str | None — goes to the human-readable markdown log
        classify_message: str | None — text the transient-failure classifier reads
        stack_trace: str | None
        context: str | None
    """
    cmd = [sys.executable, str(full_path)] + args
    timeout_seconds = SYNC_TIMEOUTS.get(source, DEFAULT_SYNC_TIMEOUT)

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            cwd=str(Path(__file__).parent.parent),
            env={
                **dict(__import__('os').environ),
                "PYTHONPATH": str(Path(__file__).parent.parent),
            }
        )

        # Parse output for stats (check both stdout and stderr — many scripts
        # log stats via Python's logging module which defaults to stderr)
        combined_output = (result.stdout or "") + "\n" + (result.stderr or "")
        stats = _parse_sync_output(combined_output)

        if result.returncode != 0:
            error_msg = result.stderr or result.stdout or "Unknown error"
            logger.error(f"Sync failed for {source}: {error_msg}")
            return {
                "success": False,
                "stats": stats,
                "error_type": "subprocess_error",
                "health_message": error_msg[:500],
                "log_message": error_msg[:1000],
                "markdown_message": error_msg,
                "classify_message": error_msg,
                "stack_trace": None,
                "context": f"Command: {' '.join(cmd)}",
            }

        logger.info(f"Sync completed for {source}: {stats}")
        if stats.get("errors", 0) > 0:
            # A clean exit hides the script's own failure lines; keep them.
            error_lines = [ln for ln in combined_output.splitlines() if "ERROR" in ln]
            if error_lines:
                logger.error(f"{source} reported {stats['errors']} errors:\n" + "\n".join(error_lines[-50:]))
        return {"success": True, "stats": stats}

    except subprocess.TimeoutExpired as e:
        timeout_minutes = timeout_seconds // 60

        # Capture partial output from the killed process.
        # NOTE: TimeoutExpired.stdout/.stderr are bytes even when subprocess.run
        # was called with text=True (CPython quirk), so decode defensively.
        def _decode(buf):
            if buf is None:
                return ""
            if isinstance(buf, bytes):
                return buf.decode("utf-8", errors="replace")
            return buf

        partial_stdout = _decode(e.stdout)
        partial_stderr = _decode(e.stderr)
        combined_partial = partial_stdout + "\n" + partial_stderr

        # Parse what was accomplished before timeout
        stats = _parse_sync_output(combined_partial)

        # Build error message with partial progress info
        error_msg = f"Sync timed out after {timeout_minutes} minutes"
        if stats.get("processed", 0) > 0 or stats.get("created", 0) > 0:
            error_msg += f" (partial progress: {stats.get('processed', 0)} processed, {stats.get('created', 0)} created)"

        logger.error(f"Sync timeout for {source}")
        if combined_partial.strip():
            # Log last 50 lines of output to see progress (most scripts use
            # Python logging which goes to stderr, so check both streams)
            last_lines = "\n".join(combined_partial.strip().split("\n")[-50:])
            logger.info(f"Partial output before timeout:\n{last_lines}")

        full_error_msg = error_msg
        if combined_partial.strip():
            full_error_msg += f"\n\nLast output before timeout:\n{combined_partial[-2000:]}"

        return {
            "success": False,
            "stats": stats,
            "error_type": "timeout",
            "health_message": error_msg,
            "log_message": full_error_msg[:1000],
            "markdown_message": full_error_msg,
            "classify_message": full_error_msg,
            "stack_trace": None,
            "context": None,
        }

    except Exception as e:
        error_msg = str(e)
        tb = traceback.format_exc()
        logger.error(f"Sync exception for {source}: {error_msg}")
        logger.error(tb)
        full_error = f"{error_msg}\n\n{tb}"

        return {
            "success": False,
            "stats": {},
            "error_type": type(e).__name__,
            "health_message": error_msg[:500],
            "log_message": error_msg,
            "markdown_message": full_error,
            "classify_message": full_error,
            "stack_trace": tb,
            "context": None,
        }


def run_sync(source: str, dry_run: bool = False) -> tuple[bool, dict]:
    """
    Run a single sync operation, retrying a transient (connectivity or
    rate-limit) failure up to MAX_SYNC_RETRIES times with backoff before
    giving up. See the "Transient-failure retry" block above for the
    rationale and the failure classification this relies on.

    Returns:
        Tuple of (success, stats_dict)
    """
    if source not in SYNC_SCRIPTS:
        logger.warning(f"No script configured for source: {source}")
        return False, {"error": f"No script for {source}"}

    script_path, args = SYNC_SCRIPTS[source]
    full_path = Path(__file__).parent.parent / script_path

    if not full_path.exists():
        logger.error(f"Script not found: {full_path}")
        return False, {"error": f"Script not found: {script_path}"}

    if dry_run:
        logger.info(f"[DRY RUN] Would run: python {script_path} {' '.join(args)}")
        return True, {"dry_run": True}

    # Record sync start — track globally for SIGTERM cleanup.
    # Mask SIGTERM briefly so a signal can't arrive between the DB insert
    # and the global assignment, which would leave a stale RUNNING row.
    global _active_run_id, _active_source
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    run_id = record_sync_start(source)
    _active_run_id = run_id
    _active_source = source
    signal.signal(signal.SIGTERM, _handle_sigterm)

    max_attempts = MAX_SYNC_RETRIES + 1
    # Running max of each counter field across every attempt in this
    # campaign — see `_merge_campaign_stats` for why this can't just be the
    # last attempt's numbers.
    campaign_stats: dict = {}

    try:
        logger.info(f"Starting sync for {source}...")

        for attempt in range(1, max_attempts + 1):
            # Per-attempt clock, not per-campaign: `duration_seconds` passed
            # to record_sync_complete below must reflect only the attempt
            # that produced the final outcome. If it instead spanned from
            # the very first attempt (started_at), a retried run would record
            # failed-attempt time + backoff on top of the real execution
            # time — inflating get_typical_duration_seconds's baseline and
            # making _detect_duration_collapse progressively less sensitive
            # every time a retry fires.
            attempt_started_monotonic = time.monotonic()
            outcome = _execute_sync_once(source, script_path, args, full_path)
            attempt_elapsed_seconds = time.monotonic() - attempt_started_monotonic

            _merge_campaign_stats(campaign_stats, outcome["stats"])

            if outcome["success"]:
                stats = outcome["stats"]
                # Counter fields reflect the whole campaign's max, not just
                # this attempt — see _merge_campaign_stats.
                stats.update(campaign_stats)

                # Check for duration collapse BEFORE recording completion, so
                # the current run (still status=running) can't contaminate
                # the history.
                elapsed_seconds = attempt_elapsed_seconds
                collapse = _detect_duration_collapse(source, elapsed_seconds)
                if collapse:
                    stats["duration_collapse"] = collapse
                    msg = (
                        f"Duration collapse for {source}: completed in "
                        f"{collapse['elapsed_seconds']:.1f}s but typically takes "
                        f"{collapse['typical_seconds']:.0f}s — possible silent no-op "
                        f"(e.g. missing credentials)"
                    )
                    logger.error(msg)
                    record_sync_error(source, msg, error_type="duration_collapse")

                # A source that exits early because it isn't configured must not
                # count as a healthy success — that inflates the nightly "N/N
                # green" summary.
                skipped_reason = stats.pop("skipped_reason", None)

                # Yield-based no-op detection. Only meaningful when
                # the source actually ran; a skipped source is expected to
                # produce nothing.
                if not skipped_reason:
                    yield_collapse = _detect_yield_collapse(source, stats)
                    if yield_collapse:
                        stats["yield_collapse"] = yield_collapse
                        msg = (
                            f"Yield collapse for {source}: produced 0 records but "
                            f"typically produces ~{yield_collapse['typical_yield']:.0f} "
                            f"— possible silent no-op"
                        )
                        logger.error(msg)
                        record_sync_error(source, msg, error_type="yield_collapse")

                    never_yielded = _detect_never_yielded(source, stats)
                    if never_yielded:
                        stats["never_yielded"] = never_yielded
                        # Damped: only warn when the condition
                        # is newly true, or periodically — not every night for
                        # the same chronic sources.
                        if not _recently_warned_never_yielded(source):
                            msg = (
                                f"{source} has never produced records in "
                                f"{never_yielded['runs']} runs (avg "
                                f"{never_yielded['avg_duration_seconds']:.1f}s) — "
                                f"likely dead or misconfigured"
                            )
                            logger.warning(msg)
                            record_sync_error(source, msg, error_type="never_yielded")
                            stats["never_yielded_warned"] = True

                    repeated_yield = _detect_repeated_yield(source, stats)
                    if repeated_yield:
                        stats["repeated_yield"] = repeated_yield
                        msg = (
                            f"{source} created the same "
                            f"{repeated_yield['repeated_value']:.0f} new records for "
                            f"{repeated_yield['consecutive_runs']} runs in a row — "
                            f"possible re-import of unchanged upstream data reported as new"
                        )
                        logger.error(msg)
                        record_sync_error(source, msg, error_type="repeated_yield")

                if skipped_reason:
                    stats["skipped"] = True
                    stats["skipped_reason"] = skipped_reason
                    logger.info(f"Sync skipped for {source}: {skipped_reason}")
                    record_sync_complete(
                        run_id,
                        SyncStatus.SKIPPED,
                        attempt_count=attempt,
                        duration_seconds=attempt_elapsed_seconds,
                    )
                    _active_run_id = None
                    return True, stats

                if attempt > 1:
                    logger.info(f"{source} succeeded on attempt {attempt}/{max_attempts} after retry")

                record_sync_complete(
                    run_id,
                    SyncStatus.SUCCESS,
                    records_processed=stats.get("processed", 0),
                    records_created=stats.get("created", 0),
                    records_updated=stats.get("updated", 0),
                    errors=stats.get("errors", 0),
                    people_created=stats.get("people_created", 0),
                    people_updated=stats.get("people_updated", 0),
                    interactions_created=stats.get("interactions_created", 0),
                    source_entities_created=stats.get("source_entities_created", 0),
                    attempt_count=attempt,
                    duration_seconds=attempt_elapsed_seconds,
                )
                _active_run_id = None
                return True, stats

            # This attempt failed. Decide whether it's worth retrying.
            retriable = attempt < max_attempts and _is_transient_failure(outcome["classify_message"])

            if retriable:
                backoff = RETRY_BACKOFF_SECONDS[min(attempt - 1, len(RETRY_BACKOFF_SECONDS) - 1)]
                logger.warning(
                    f"{source}: transient failure on attempt {attempt}/{max_attempts} "
                    f"({outcome['error_type']}) — retrying in {backoff}s"
                )
                # Record the attempt for visibility/debugging without touching
                # the sync_runs row — that row stays RUNNING until a terminal
                # outcome, so history-based detectors see one row per logical
                # run rather than one per attempt.
                record_sync_error(
                    source,
                    outcome["log_message"],
                    error_type=outcome["error_type"],
                    stack_trace=outcome["stack_trace"],
                    context=outcome["context"],
                )
                time.sleep(backoff)
                continue

            # Non-transient, or retries exhausted: terminal failure.
            if attempt > 1:
                logger.error(f"{source}: giving up after {attempt} attempts")

            stats = outcome["stats"]
            # Even on a terminal failure, an earlier attempt may have done
            # real (idempotent) work ahead of the attempt that ultimately
            # failed — don't let the last attempt's numbers erase that from
            # the record.
            stats.update(campaign_stats)
            record_sync_complete(
                run_id,
                SyncStatus.FAILED,
                records_processed=stats.get("processed", 0),
                records_created=stats.get("created", 0),
                records_updated=stats.get("updated", 0),
                errors=1,
                error_message=outcome["health_message"],
                people_created=stats.get("people_created", 0),
                people_updated=stats.get("people_updated", 0),
                interactions_created=stats.get("interactions_created", 0),
                source_entities_created=stats.get("source_entities_created", 0),
                attempt_count=attempt,
                duration_seconds=attempt_elapsed_seconds,
            )
            _active_run_id = None

            record_sync_error(
                source,
                outcome["log_message"],
                error_type=outcome["error_type"],
                stack_trace=outcome["stack_trace"],
                context=outcome["context"],
            )
            log_error_to_markdown(source, outcome["markdown_message"], outcome["error_type"])

            return False, {"error": outcome["health_message"], **stats}

    except Exception as e:
        # `_execute_sync_once` already catches everything the subprocess
        # attempt itself can raise — that
        # helper's own try/except covers TimeoutExpired and Exception. This
        # guards the orchestration *around* it instead — duration/yield
        # detection, and the record_sync_error/record_sync_complete calls —
        # since a locked sync_health.db (this host runs many agents against
        # it concurrently) is a realistic way for one of those to raise.
        # Before the retry refactor, `run_sync` had exactly this guard
        # around its single subprocess call; losing it here would mean one
        # source's DB hiccup takes down the entire nightly pipeline instead
        # of just that source, since run_all_syncs has no exception guard of
        # its own around each run_sync call.
        error_msg = str(e)
        tb = traceback.format_exc()
        logger.error(f"Sync orchestration exception for {source}: {error_msg}")
        logger.error(tb)

        # Best-effort — the DB write is exactly what may be failing right
        # now (mirrors the same pattern already used in _handle_sigterm).
        try:
            record_sync_complete(
                run_id,
                SyncStatus.FAILED,
                errors=1,
                error_message=error_msg[:500],
            )
        except Exception:
            pass
        _active_run_id = None
        try:
            record_sync_error(
                source,
                error_msg,
                error_type=type(e).__name__,
                stack_trace=tb,
            )
        except Exception:
            pass
        try:
            log_error_to_markdown(source, f"{error_msg}\n\n{tb}", type(e).__name__)
        except Exception:
            pass

        return False, {"error": error_msg}

    finally:
        _active_run_id = None
        _active_source = None


def _parse_sync_output(output: str) -> dict:
    """Parse sync script output for statistics.

    Scripts can emit a single canonical line ``SYNC_STATS:{json}`` with their
    final tallies, which takes precedence over the regex fallbacks below. The
    regex fallback exists for scripts that haven't been migrated yet and for
    backwards compatibility with older log captures.
    """
    import re

    stats = {
        "processed": 0,
        "created": 0,
        "updated": 0,
        "errors": 0,
        # Categorized stats
        "people_created": 0,
        "people_updated": 0,
        "interactions_created": 0,
        "source_entities_created": 0,
    }

    # A script that cannot run because it isn't configured emits
    # ``SYNC_SKIPPED:<reason>``. It still exits 0 — nothing is broken — but
    # recording it as a healthy success inflates the nightly "N/N green"
    # summary and hides dead sources.
    skipped_match = re.search(r"SYNC_SKIPPED:\s*([^\n]+)", output)
    if skipped_match:
        stats["skipped_reason"] = skipped_match.group(1).strip()

    # Authoritative path: a single SYNC_STATS:{json} line emitted by the
    # script. If present, treat it as ground truth and skip regex inference.
    # Last occurrence wins, so a top-level wrapper script (e.g.
    # apple_data_import.py aggregating across sub-imports) can override
    # earlier emissions.
    sync_stats_matches = re.findall(r"SYNC_STATS:(\{[^\n]*\})", output)
    if sync_stats_matches:
        try:
            parsed = json.loads(sync_stats_matches[-1])
            if isinstance(parsed, dict):
                for key, value in parsed.items():
                    if isinstance(value, (int, float)):
                        stats[key] = int(value)
                # Aggregate generic counters from categorized ones for
                # backwards compatibility with downstream consumers.
                stats["created"] = max(
                    stats["created"],
                    stats["people_created"]
                    + stats["interactions_created"]
                    + stats["source_entities_created"],
                )
                stats["updated"] = max(stats["updated"], stats["people_updated"])
                # Still parse CONSISTENCY_SUMMARY below — it's orthogonal.
                consistency_match = re.search(r"CONSISTENCY_SUMMARY:(\{.*\})", output)
                if consistency_match:
                    try:
                        consistency_data = json.loads(consistency_match.group(1))
                        stats.update(consistency_data)
                    except (json.JSONDecodeError, ValueError):
                        pass
                return stats
        except (json.JSONDecodeError, ValueError):
            pass  # Fall through to regex parsing

    # Generic patterns (for backwards compatibility)
    generic_patterns = [
        (r"(\d+)\s*(?:records?|items?|entities?)\s*(?:read|processed|found)", "processed"),
        (r"(?:errors?)\s*[:\s]*(\d+)", "errors"),
    ]

    # Categorized patterns - people
    people_patterns = [
        (r"persons?[_\s]?created\s*[:\s]*(\d+)", "people_created"),
        (r"people[_\s]?created\s*[:\s]*(\d+)", "people_created"),
        (r"new\s+(?:people|persons?)\s*[:\s]*(\d+)", "people_created"),
        (r"created\s+(\d+)\s+(?:people|persons?)", "people_created"),
        (r"persons?[_\s]?updated\s*[:\s]*(\d+)", "people_updated"),
        (r"persons?[_\s]?linked\s*[:\s]*(\d+)", "people_updated"),
        (r"linked\s+(\d+)\s+(?:people|persons?)", "people_updated"),
    ]

    # Categorized patterns - interactions
    interaction_patterns = [
        (r"interactions?[_\s]?created\s*[:\s]*(\d+)", "interactions_created"),
        (r"inserted\s*[:\s]*(\d+)", "interactions_created"),
        (r"new\s+interactions?\s*[:\s]*(\d+)", "interactions_created"),
        (r"created\s+(\d+)\s+interactions?", "interactions_created"),
    ]

    # Categorized patterns - source entities
    source_entity_patterns = [
        (r"source[_\s]?entities?[_\s]?created\s*[:\s]*(\d+)", "source_entities_created"),
        (r"new\s+source[_\s]?entities?\s*[:\s]*(\d+)", "source_entities_created"),
    ]

    all_patterns = generic_patterns + people_patterns + interaction_patterns + source_entity_patterns

    for pattern, key in all_patterns:
        match = re.search(pattern, output, re.IGNORECASE)
        if match:
            stats[key] = max(stats[key], int(match.group(1)))

    # Aggregate into generic created/updated for backwards compatibility
    stats["created"] = max(
        stats["created"],
        stats["people_created"] + stats["interactions_created"] + stats["source_entities_created"]
    )
    stats["updated"] = max(stats["updated"], stats["people_updated"])

    # Parse consistency verification summary (Phase 7)
    consistency_match = re.search(r"CONSISTENCY_SUMMARY:(\{.*\})", output)
    if consistency_match:
        try:
            consistency_data = json.loads(consistency_match.group(1))
            stats.update(consistency_data)
        except (json.JSONDecodeError, ValueError):
            pass

    return stats


def _retention_policy():
    """Retention for nightly snapshots: keep N, no long tail."""
    from api.services.backup_retention import RetentionPolicy
    from config.settings import settings
    return RetentionPolicy(daily_keep=max(1, settings.backup_keep), tiered=False)


#: Databases snapshotted before the nightly sync. interactions.db holds the
#: per-person interaction history; crm.db holds people, source entities and
#: relationships. Both are rewritten destructively by nightly phases.
def _backup_targets():
    from api.services.interaction_store import get_interaction_db_path
    from api.utils.db_paths import get_crm_db_path
    return [
        ("interactions.db", get_interaction_db_path()),
        ("crm.db", get_crm_db_path()),
    ]


def backup_databases():
    """Snapshot interactions.db and crm.db before sync operations.

    Pruning is deliberately deferred to ``prune_backups_after_success``. A
    snapshot only becomes a *usable* rollback point once the
    run it protects has finished cleanly, so nothing older is discarded until
    then — a string of failing nights must not rotate away the last good copy.

    A failure here is reported but never aborts the sync: losing a backup is
    bad, losing the night's data is worse.
    """
    from pathlib import Path as _Path

    from api.services import backup_retention
    from config.settings import settings

    paths = []
    for basename, db_path in _backup_targets():
        logger.info(f"Creating pre-sync {basename} backup...")
        try:
            backup_path = backup_retention.create_snapshot(
                _Path(db_path),
                _Path(settings.backup_path),
                basename,
                policy=_retention_policy(),
                prune_after=False,
            )
            if backup_path:
                logger.info(f"{basename} backup: {backup_path}")
                paths.append(backup_path)
            else:
                from api.services.notifications import record_failure
                record_failure(
                    "backup_storage",
                    f"{basename} backup missing or failed verification",
                    severity="warning",
                )
        except Exception as e:
            logger.error(f"Failed to create {basename} backup: {e}")
            from api.services.notifications import record_failure
            record_failure("backup_storage", f"{basename} backup failed: {e}", severity="warning")
    return paths


def prune_backups_after_success():
    """Apply retention once the run has completed without failures.

    Two conditions must hold before an old snapshot is discarded: the sync
    succeeded, and the newest snapshot passes an integrity check. Either one
    failing leaves every existing backup in place.
    """
    from pathlib import Path as _Path

    from api.services import backup_retention
    from config.settings import settings

    for basename, _ in _backup_targets():
        try:
            backup_retention.prune_verified(
                _Path(settings.backup_path), basename, policy=_retention_policy(),
            )
        except Exception as e:
            logger.warning(f"Retention for {basename} failed: {e}")


def run_all_syncs(
    sources: list[str] = None,
    dry_run: bool = False,
    force: bool = False,
    trigger: str = "scheduled",
) -> dict:
    """
    Run all syncs in order.

    Args:
        sources: List of sources to sync (default: all in SYNC_ORDER)
        dry_run: If True, don't actually run syncs
        force: If True, run even if recently synced
        trigger: How sync was triggered: scheduled, manual, or startup

    Returns:
        Summary dict with results
    """
    configured_log_file = configure_sync_logging()
    sources = sources or SYNC_ORDER
    results = {}
    failed = []
    dep_skipped = set()  # Sources skipped because a dependency failed
    duration_collapsed = []  # Sources that "succeeded" suspiciously fast
    yield_collapsed = []  # Normally produce records, produced none this run
    never_yielded_sources = []  # Never produced anything across many runs
    repeated_yield_sources = []  # Same non-zero created count for several runs in a row
    skipped_sources = []  # Exited early because they aren't configured
    start_time = datetime.now()

    # Check for disabled/unconfigured sources (work integrations + personal
    # Google without credentials)
    disabled_sources = get_disabled_work_sources()
    if disabled_sources:
        logger.info(f"Disabled/unconfigured sources: {', '.join(sorted(disabled_sources))}")
        logger.info("Enable via LIFEOS_SYNC_SLACK=true, etc. in .env")

    logger.info(f"Sync triggered: {trigger}")
    logger.info(f"Starting sync run for {len(sources)} sources...")
    logger.info(f"Log file: {configured_log_file}")

    # Clean up sync_runs rows left in status='running' by killed/crashed
    # processes. Otherwise they pin the dashboard's "last completed" timestamp
    # and make recently-failed sources look healthy.
    if not dry_run:
        try:
            reap_orphan_sync_runs()
        except Exception as e:
            logger.warning(f"Failed to reap orphan sync_runs: {e}")

        # Monarch session expiry check.
        # Surfaces re-auth need in the nightly log *before* the monthly
        # sync hits a 401/525. Cheap — just stats the pickle's mtime.
        try:
            from api.services.monarch import get_session_status
            mstatus = get_session_status()
            if mstatus["status"] in ("expiring_soon", "expired", "missing"):
                logger.warning(f"Monarch session: {mstatus['message']}")
            # File a Human-queue card for expired/missing (not expiring_soon
            # — that's an early warning, not yet operator-actionable).
            file_human_queue_card_for_monarch(mstatus)
        except Exception as e:
            logger.warning(f"Monarch session-status check failed: {e}")

    # Trigger Photos.app to open and start iCloud sync in background (macOS only)
    # This runs at the beginning so Photos can sync throughout the entire process
    if not dry_run and sys.platform == "darwin":
        try:
            logger.info("Opening Photos.app to trigger iCloud sync in background...")
            subprocess.run(
                ["osascript", "-e", 'tell application "Photos" to activate'],
                capture_output=True,
                text=True,
                timeout=10,
            )
            logger.info("Photos.app opened - will sync in background during data collection")
        except Exception as e:
            logger.warning(f"Could not open Photos.app: {e}")

    # Snapshot interactions.db and crm.db before any syncs. Retention runs at
    # the end, and only if this run succeeds.
    if not dry_run:
        backup_databases()

    # Suppress CRITICAL alerts during sync (ChromaDB may have transient SQLite issues
    # during heavy indexing). 4 hours covers even the longest full reindex.
    # Uses HTTP API since sync runs as a separate process from the API server.
    if not dry_run:
        try:
            import urllib.request
            req = urllib.request.Request(
                "http://localhost:8000/api/admin/maintenance?duration_seconds=14400",
                method="POST",
            )
            urllib.request.urlopen(req, timeout=5)
            logger.info("Entered maintenance mode — CRITICAL alerts suppressed")
        except Exception as e:
            logger.warning(f"Could not enter maintenance mode (server may not be running): {e}")

    global _llm_stopped_for_sync, _llm_was_running_before_sync
    _llm_stopped_for_sync = False
    _llm_was_running_before_sync = False
    # One-shot: only check GPU memory once for the first embedding source,
    # since conditions won't change mid-sync (LLM is either stopped or not).
    llm_memory_checked = False
    _skip_embedding_phases = False
    available_ram = None

    try:
        for source_idx, source in enumerate(sources):
            if source not in SYNC_SOURCES:
                logger.warning(f"Unknown source: {source}, skipping")
                continue

            # Skip sources disabled by work integration settings (or, for
            # personal Google, missing OAuth credentials)
            if source in disabled_sources:
                if source in PERSONAL_GOOGLE_SOURCES:
                    logger.info(f"Skipping {source}: personal Google account not configured")
                    results[source] = {"skipped": True, "reason": "google_account_not_configured"}
                elif source == "pendant_interactions":
                    logger.info(f"Skipping {source}: Pendant feed not configured")
                    results[source] = {"skipped": True, "reason": "pendant_feed_not_configured"}
                else:
                    logger.info(f"Skipping {source}: work integration disabled")
                    results[source] = {"skipped": True, "reason": "work_integration_disabled"}
                continue

            # Skip monthly sources unless it's the 1st of the month (or forced)
            source_info = SYNC_SOURCES.get(source, {})
            if source_info.get("frequency") == "monthly" and not force and not dry_run:
                if datetime.now().day != 1:
                    logger.info(f"Skipping {source}: monthly sync, not the 1st (use --force to override)")
                    results[source] = {"skipped": True, "reason": "monthly_not_due"}
                    continue

            # Check if recently synced (unless forced)
            if not force and not dry_run:
                health = get_sync_health(source)
                if health.hours_since_sync is not None and health.hours_since_sync < 1:
                    if health.last_status == SyncStatus.SUCCESS:
                        logger.info(f"Skipping {source}: recently synced ({health.hours_since_sync*60:.0f}m ago)")
                        results[source] = {"skipped": True, "reason": "recently_synced"}
                        continue

            # Check if any dependency failed or was dependency-skipped
            deps = source_info.get("depends_on", [])
            if deps:
                failed_deps = [d for d in deps if d in failed or d in dep_skipped]
                if failed_deps:
                    logger.warning(f"Skipping {source}: dependency failed ({', '.join(failed_deps)})")
                    results[source] = {
                        "skipped": True,
                        "reason": "dependency_failed",
                        "failed_dependencies": failed_deps,
                    }
                    dep_skipped.add(source)
                    continue

            # Memory-gated LLM management for embedding phases (after skip guards)
            if source in EMBEDDING_SOURCES and not dry_run and not llm_memory_checked:
                llm_memory_checked = True

                _wait_for_vault_index_job()

                # Check system RAM first — insufficient RAM causes kernel OOM kills
                available_ram = _get_available_system_ram_mb()
                if available_ram is not None and available_ram < _EMBEDDING_RAM_THRESHOLD_MB:
                    logger.warning(
                        f"Insufficient system RAM ({available_ram} MB free, need {_EMBEDDING_RAM_THRESHOLD_MB} MB) "
                        f"— skipping embedding phases to avoid OOM"
                    )
                    _skip_embedding_phases = True
                else:
                    _skip_embedding_phases = False
                    if available_ram is not None:
                        logger.info(f"System RAM check passed: {available_ram} MB available")

                _llm_was_running_before_sync = _is_llm_running()
                if _llm_was_running_before_sync and not _skip_embedding_phases:
                    available = _get_available_gpu_memory_mb()
                    if available is None or available < _EMBEDDING_MEMORY_THRESHOLD_MB:
                        logger.info(f"Insufficient GPU memory ({available or 'unknown'} MB) for embeddings — stopping LLM")
                        if _stop_llm_for_embeddings():
                            _llm_stopped_for_sync = True
                    else:
                        logger.info(f"Sufficient GPU memory ({available} MB) — LLM stays running")

            if source in EMBEDDING_SOURCES and not dry_run and _skip_embedding_phases:
                logger.warning(f"Skipping {source}: insufficient system RAM")
                results[source] = {
                    "skipped": True,
                    "reason": "insufficient_ram",
                    "available_ram_mb": available_ram,
                    "error": f"Insufficient system RAM ({available_ram} MB free, need {_EMBEDDING_RAM_THRESHOLD_MB} MB)",
                }
                failed.append(source)
                continue

            success, stats = run_sync(source, dry_run=dry_run)
            results[source] = {"success": success, **stats}

            if not success:
                failed.append(source)
            elif stats.get("skipped"):
                skipped_sources.append(source)
            else:
                if stats.get("duration_collapse"):
                    duration_collapsed.append(source)
                if stats.get("yield_collapse"):
                    yield_collapsed.append(source)
                if stats.get("never_yielded_warned"):
                    never_yielded_sources.append(source)
                if stats.get("repeated_yield"):
                    repeated_yield_sources.append(source)

            # Restart LLM after last embedding phase completes (if we stopped it)
            if source in EMBEDDING_SOURCES and _llm_stopped_for_sync:
                next_is_embedding = (
                    source_idx + 1 < len(sources)
                    and sources[source_idx + 1] in EMBEDDING_SOURCES
                )
                if not next_is_embedding:
                    _start_llm()
                    _llm_stopped_for_sync = False
    finally:
        # Safety net: restart LLM if we stopped it and it's still down
        if _llm_stopped_for_sync and _llm_was_running_before_sync:
            logger.warning("LLM was stopped for embeddings but not restarted — restarting now")
            _start_llm()
            _llm_stopped_for_sync = False

    # Log summary
    logger.info("=" * 60)
    logger.info("SYNC RUN COMPLETE")
    logger.info(f"Total sources: {len(sources)}")
    # Skipped sources aren't successes — counting them green is what let an
    # unconfigured source sit in the "all healthy" total for months.
    logger.info(f"Succeeded: {len(sources) - len(failed) - len(skipped_sources)}")
    logger.info(f"Failed: {len(failed)}")
    if skipped_sources:
        logger.info(f"Skipped (not configured): {', '.join(sorted(skipped_sources))}")
    if failed:
        logger.error(f"Failed sources: {', '.join(failed)}")
    if dep_skipped:
        logger.warning(f"Dependency-skipped sources: {', '.join(sorted(dep_skipped))}")
    if yield_collapsed:
        logger.error(f"Yield collapse (produced nothing, normally do): {', '.join(yield_collapsed)}")
    if never_yielded_sources:
        logger.warning(f"Never produced records: {', '.join(never_yielded_sources)}")
    if repeated_yield_sources:
        logger.error(
            f"Repeated identical yield (possible stale re-import reported as new): "
            f"{', '.join(repeated_yield_sources)}"
        )
    logger.info("=" * 60)

    # Apply backup retention only now, and only if nothing failed. Tonight's
    # snapshot is only worth keeping *instead of* an older one once the run it
    # protects has finished cleanly; otherwise the older copies are the more
    # trustworthy ones and all of them stay.
    if not dry_run:
        if failed:
            logger.warning(
                f"Skipping backup retention — {len(failed)} source(s) failed, "
                "so existing backups are preserved"
            )
        else:
            prune_backups_after_success()

    # Check overall health
    is_healthy, health_msg = check_sync_health()
    logger.info(f"Overall health: {health_msg}")

    # Silent-regression check: warn if a source keeps creating interactions
    # but stopped persisting source_entities. Run after the
    # sync so the data we look at is post-tonight, not pre-tonight.
    try:
        drift = detect_silent_source_entity_drift()
        for w in drift:
            logger.warning(
                f"source_entity drift: {w['source']} interactions through {w['last_interaction']} "
                f"but last source_entity={w['last_source_entity']} (gap={w['gap_days']}d)"
            )
    except Exception as e:
        logger.warning(f"Source-entity drift detector failed: {e}")

    # Investments-snapshot freshness: the Schwab pipeline delivers
    # summary.json via Syncthing (weekday ~18:30 refresh); warn if it has gone
    # stale. Non-fatal and skipped silently when absent. Surfaced in the nightly
    # Telegram summary (via result["investments_stale"]) so it reaches the operator.
    investments_stale = None
    try:
        from api.routes.investments import check_investments_freshness
        investments_stale = check_investments_freshness()
        if investments_stale:
            logger.warning(investments_stale)
    except Exception as e:
        logger.warning(f"Investments freshness check failed: {e}")

    # Apple Data Agent SHA-drift warning: the Mac Mini export
    # agent's self-update can silently stop working, leaving it
    # running stale code indefinitely with no per-run signal — apple_import's
    # own CRITICAL log line never reaches this summary (it's a subprocess;
    # only its SYNC_STATS line is parsed). Checked directly against
    # manifest.json here, independent of the subprocess, the same way
    # investments freshness is checked above. Non-fatal — a warning, not a
    # run failure — and silent when not set up (missing manifest/agent_sha).
    apple_agent_sha_drift = None
    try:
        from scripts.apple_data_import import check_manifest as _check_apple_manifest
        _apple_manifest = _check_apple_manifest()
        if _apple_manifest:
            apple_agent_sha_drift = _apple_manifest.get("_agent_sha_drift_message")
    except Exception as e:
        logger.warning(f"Apple agent SHA-drift check failed: {e}")

    # Calculate duration
    end_time = datetime.now()
    duration_seconds = (end_time - start_time).total_seconds()

    # Aggregate categorized stats across all sources
    people_created = 0
    people_updated = 0
    interactions_created = 0
    source_entities_created = 0
    people_by_source = {}
    interactions_by_source = {}

    for source, stats in results.items():
        if stats.get("skipped") or stats.get("dry_run"):
            continue
        # A source flagged repeated_yield reported the exact same
        # non-zero count it reported on the last several runs — the
        # signature of re-importing an unchanged upstream file, not real new
        # records. Excluded here so the "New Records" summary doesn't repeat
        # the same phantom total night after night; repeated_yield_sources
        # (added to `result` below) is where this run's numbers actually go.
        if stats.get("repeated_yield"):
            continue
        pc = stats.get("people_created", 0)
        pu = stats.get("people_updated", 0)
        ic = stats.get("interactions_created", 0)
        sec = stats.get("source_entities_created", 0)

        people_created += pc
        people_updated += pu
        interactions_created += ic
        source_entities_created += sec

        if pc > 0:
            people_by_source[source] = pc
        if ic > 0:
            interactions_by_source[source] = ic

    result = {
        "sources_run": len(sources),
        "succeeded": len(sources) - len(failed),
        "failed": len(failed),
        "failed_sources": failed,
        "results": results,
        "is_healthy": is_healthy,
        "health_message": health_msg,
        "duration_seconds": duration_seconds,
        "trigger": trigger,
        # Categorized stats
        "people_created": people_created,
        "people_updated": people_updated,
        "interactions_created": interactions_created,
        "source_entities_created": source_entities_created,
        "people_by_source": people_by_source,
        "interactions_by_source": interactions_by_source,
        "dep_skipped_sources": sorted(dep_skipped),
        "duration_collapsed_sources": duration_collapsed,
        "repeated_yield_sources": repeated_yield_sources,
        "yield_collapsed_sources": yield_collapsed,
        "never_yielded_sources": never_yielded_sources,
        "investments_stale": investments_stale,
        "apple_agent_sha_drift": apple_agent_sha_drift,
    }

    # Exit maintenance mode once sync completes
    if not dry_run:
        try:
            import urllib.request
            req = urllib.request.Request(
                "http://localhost:8000/api/admin/maintenance",
                method="DELETE",
            )
            urllib.request.urlopen(req, timeout=5)
            logger.info("Exited maintenance mode — alerts re-enabled")
        except Exception as e:
            logger.warning(f"Could not exit maintenance mode (server may not be running): {e}")

    # Log summary to markdown (always, not just on failure)
    log_sync_summary_to_markdown(result, trigger=trigger)

    # The wrapper alerts when the run exits non-zero without reaching this
    # point; the marker tells it the summary step was reached.
    _mark_summary_reached()

    # Send Telegram notification (skip for dry run)
    if not dry_run:
        send_sync_summary_telegram(result, trigger=trigger)

    # File/resolve Human-queue cards for sources needing operator action.
    if not dry_run:
        file_human_queue_cards_for_sync(result)

    # Restart server to pick up any changes and clear stale state
    if not dry_run:
        try:
            restart_result = subprocess.run(
                [str(Path(__file__).parent / "server.sh"), "restart"],
                capture_output=True, text=True, timeout=300,
                cwd=str(Path(__file__).parent.parent),
            )
            if restart_result.returncode == 0:
                logger.info("Server restarted successfully after sync")
            else:
                logger.warning(f"Server restart failed: {restart_result.stderr[:200]}")
        except subprocess.TimeoutExpired:
            logger.warning("Server restart timed out (300s)")
        except Exception as e:
            logger.warning(f"Could not restart server post-sync: {e}")

    return result


def main():
    parser = argparse.ArgumentParser(description="Run CRM data source syncs")
    parser.add_argument("--source", help="Run only this specific source")
    parser.add_argument("--dry-run", action="store_true", help="Don't actually sync")
    parser.add_argument("--execute", action="store_true", help="Actually run syncs (required for non-dry-run)")
    parser.add_argument("--force", action="store_true", help="Run even if recently synced")
    parser.add_argument("--status", action="store_true", help="Just show sync status")
    parser.add_argument("--trigger", choices=["scheduled", "manual", "startup"], default="scheduled",
                        help="How sync was triggered (default: scheduled)")
    args = parser.parse_args()

    if args.status:
        summary = get_sync_summary()
        print("\nSync Health Summary:")
        print(f"  Total sources: {summary['total_sources']} ({summary.get('enabled_sources', summary['total_sources'])} enabled)")
        print(f"  Healthy: {summary['healthy']}")
        print(f"  Stale: {summary['stale']} {summary['stale_sources']}")
        print(f"  Failed: {summary['failed']} {summary['failed_sources']}")
        print(f"  Never run: {summary['never_run']} {summary['never_run_sources']}")
        if summary.get('disabled', 0):
            print(f"  Disabled (expected): {summary['disabled']} {summary.get('disabled_sources', [])}")
        print(f"  All healthy: {summary['all_healthy']}")
        return 0 if summary['all_healthy'] else 1

    configure_sync_logging()
    sources = [args.source] if args.source else None

    # Require --execute for actual syncs (safety measure)
    dry_run = args.dry_run or not args.execute
    if not args.execute and not args.dry_run:
        logger.info("Note: Running in dry-run mode. Use --execute to actually run syncs.")

    # Shared lock for auto-deploy.sh's sync_in_progress() — acquired
    # before the run starts, released automatically by the kernel whenever
    # this process exits (normal return, the SIGTERM handler above, or a
    # hard kill), so there's no cleanup call needed here. Held for the whole
    # run, dry-run included: the lock means "this script is executing", not
    # "data is being written".
    _acquire_sync_lock()
    result = run_all_syncs(sources=sources, dry_run=dry_run, force=args.force, trigger=args.trigger)

    # Exit with error if any sync failed
    if result["failed"] > 0:
        sys.exit(1)

    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
