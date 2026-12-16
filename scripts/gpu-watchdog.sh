#!/bin/bash
# LifeOS GPU Memory Watchdog
# Runs every 5 minutes to detect impending GPU memory exhaustion before the
# next embedding-heavy operation (vault reindex, fact extraction) tries to
# allocate on top of an already-saturated GPU and freezes the machine.
#
# Guards against the issue #199 follow-up lockup (2026-05-28): llama-server +
# Ollama held most of the GPU's memory at sync start; the embedding model load
# pushed past the ceiling and the kernel locked up with "amdgpu_cs_ioctl ERROR
# Not enough memory for command submission!" until the operator force-shut the
# machine.
#
# Measurement: the memory the GPU can allocate, read from AMDGPU sysfs (works
# without rocm-smi). Dedicated VRAM (mem_info_vram_*) always counts. On a
# unified-memory APU (a KFD GPU node with CPU cores or local_mem_size 0, or
# LIFEOS_GPU_UNIFIED_MEMORY=1; see below) the GPU also draws from system RAM through GTT
# (mem_info_gtt_*): used = vram_used + gtt_used, and available = vram_free +
# min(gtt_free, MemAvailable), so CPU workloads eating RAM raise the percentage.
# PCT = used / (used + available). A discrete GPU, an undetectable topology, or
# a device without GTT counters is measured on VRAM alone. Unreadable or
# implausible counters (used > total, > 2^62) and a missing MemAvailable on an
# APU skip the tick. After a reclaim on an APU the LLM restarts only once the
# memory it held plus LIFEOS_VRAM_RESTORE_MARGIN_GB (default 8) is available.
#
# Behaviour:
#   - Alerts via Telegram when pool usage > THRESHOLD_PCT (default 80%)
#   - Rate-limits alerts to one per COOLDOWN_MIN (default 60 min)
#   - Includes the top per-PID consumers (from /proc/<pid>/fdinfo DRM
#     accounting, any API; rocm-smi, then ps RSS, as fallbacks) in the alert
#   - Posts a recovery message when usage drops back below the threshold
#   - ACTIVE RECLAIM: when usage stays >= RECLAIM_PCT (default 92%) for
#     RECLAIM_STRIKES consecutive ticks, stops the local LLM service to free
#     GPU memory + queues, then restarts it once usage drains below RESTART_PCT.
#     Degrades to alert-only where passwordless ``sudo -n systemctl`` is denied.
#
# SDMA-queue exhaustion detection (#521): the gfx1151 iGPU has only 8 SDMA
# queues. Concurrent GPU embedders (e.g. the API server and a manual reindex
# both loading/encoding on GPU at once) can exhaust them with VRAM still
# perfectly healthy — the kernel logs "No more SDMA queue to allocate", the
# same signature that preceded the 2026-07-10 host freeze. VRAM% alone can't
# see this, so each tick also scans the kernel log (via `journalctl -k`) for
# that signature since the previous tick and alerts on it, with its own
# cooldown so it can't spam independently of the VRAM alert.
#
# Linux: triggered by lifeos-gpu-watchdog.timer (installed by setup-systemd.sh).
# macOS: not applicable (Metal manages VRAM via OS-level limits).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
# State dir holds the log + stamp/strike/marker files. Overridable so tests
# can run against a scratch dir instead of the real logs/. The SDMA stamps
# (#521) route through it too — the default resolves to the same
# $PROJECT_DIR/logs path they used before, so production paths are unchanged.
STATE_DIR="${LIFEOS_VRAM_STATE_DIR:-$PROJECT_DIR/logs}"
LOG_FILE="$STATE_DIR/gpu-watchdog.log"
ALERT_STAMP_FILE="$STATE_DIR/gpu-watchdog-alert.stamp"
STRIKE_FILE="$STATE_DIR/gpu-watchdog-strikes.count"
RECLAIM_MARKER="$STATE_DIR/gpu-watchdog-reclaimed.marker"
SDMA_STAMP_FILE="$STATE_DIR/gpu-watchdog-sdma.stamp"
SDMA_ALERT_STAMP_FILE="$STATE_DIR/gpu-watchdog-sdma-alert.stamp"
HANG_STAMP_FILE="$STATE_DIR/gpu-watchdog-hang.stamp"
HANG_ALERT_STAMP_FILE="$STATE_DIR/gpu-watchdog-hang-alert.stamp"
# Overridable for testing; defaults to the project .env in production.
ENV_FILE="${ENV_FILE:-$PROJECT_DIR/.env}"
# Overridable for testing (a stub `journalctl` on $PATH, or a plain command
# name if journald isn't present).
JOURNALCTL_CMD="${JOURNALCTL_CMD:-journalctl}"
# KFD lists every process that holds a GPU compute context (one SDMA queue each).
KFD_PROC_DIR="${LIFEOS_KFD_PROC_DIR:-/sys/class/kfd/kfd/proc}"
PROC_ROOT="${LIFEOS_PROC_ROOT:-/proc}"

THRESHOLD_PCT="${LIFEOS_VRAM_ALERT_PCT:-80}"
COOLDOWN_MIN="${LIFEOS_VRAM_ALERT_COOLDOWN_MIN:-60}"
SDMA_COOLDOWN_MIN="${LIFEOS_SDMA_ALERT_COOLDOWN_MIN:-$COOLDOWN_MIN}"
HANG_COOLDOWN_MIN="${LIFEOS_GPU_HANG_ALERT_COOLDOWN_MIN:-$COOLDOWN_MIN}"
# A GPU hang: a ring that stopped completing work, or the firmware scheduler
# (MES) not answering, after which the driver resets the GPU.
HANG_PATTERN='ring [A-Za-z0-9_.]+ timeout|MES failed to respond'
SDMA_PATTERN="No more SDMA queue to allocate"

# Active reclaim (added 2026-07-09 after issue #199 recurred): alerting alone
# didn't stop a 97%-VRAM kernel lockup when a network wedge left GPU work hung
# and nothing reclaimed the memory. When VRAM stays at/above RECLAIM_PCT for
# RECLAIM_STRIKES consecutive ticks, stop the local LLM service to force-release
# its GPU memory + GPU queues, then restart it automatically once VRAM falls back
# below RESTART_PCT. Set LIFEOS_VRAM_RECLAIM_PCT=101 to disable (alert-only).
RECLAIM_PCT="${LIFEOS_VRAM_RECLAIM_PCT:-92}"
RECLAIM_STRIKES="${LIFEOS_VRAM_RECLAIM_STRIKES:-2}"
RESTART_PCT="${LIFEOS_VRAM_RESTART_PCT:-60}"
LLM_SERVICE="${LIFEOS_LLM_SERVICE:-lifeos-llm.service}"
# On an APU, the LLM restarts only when this many GiB beyond what it held are available.
RESTORE_MARGIN_GB="${LIFEOS_VRAM_RESTORE_MARGIN_GB:-8}"

mkdir -p "$STATE_DIR"

log() {
    echo "$(date '+%Y-%m-%d %H:%M:%S') - $1" >> "$LOG_FILE"
}

# Copy the notice to the bot-notices log (api/services/bot_notices.py). Best-effort.
record_bot_notice() {
    printf '%s' "$1" | python3 -I "$PROJECT_DIR/api/services/bot_notices.py" "LifeOS/gpu-watchdog" > /dev/null 2>&1 || true
}

send_telegram() {
    # Returns 0 on successful POST, non-zero otherwise. ``--data-urlencode``
    # protects against rocm-smi / ps output containing & or = which would
    # otherwise truncate the Telegram payload.
    local message="$1"
    if [ ! -f "$ENV_FILE" ]; then
        return 1
    fi
    local bot_token chat_id
    bot_token=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2-)
    chat_id=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2-)
    if [ -z "$bot_token" ] || [ -z "$chat_id" ]; then
        return 1
    fi
    # ``-f`` makes curl return non-zero on HTTP 4xx/5xx so an invalid bot
    # token / wrong chat_id reports as failure to the caller, not silent
    # success. Binary is overridable so tests can record POSTs without network.
    local rc=0
    "${LIFEOS_WATCHDOG_CURL:-/usr/bin/curl}" -s -f -X POST "https://api.telegram.org/bot${bot_token}/sendMessage" \
        --data-urlencode "chat_id=${chat_id}" \
        --data-urlencode "disable_web_page_preview=true" \
        --data-urlencode "text=${message}" \
        --data-urlencode "parse_mode=Markdown" > /dev/null 2>&1 || rc=$?
    record_bot_notice "$message"
    return $rc
}

# Scan the kernel log for SDMA-queue exhaustion since the previous tick, and
# alert if any occurred (#521).
#
# VRAM% (the check below) can't see this failure mode: the gfx1151 iGPU has
# only 8 SDMA queues, and concurrent GPU embedders can exhaust those queues
# — "No more SDMA queue to allocate" — with VRAM usage still low. That
# signature preceded the 2026-07-10 host freeze.
#
# Approach: track only a timestamp (not a running count) in $SDMA_STAMP_FILE,
# and re-query the kernel log each tick with `journalctl -k --since <that
# timestamp>`. This was chosen over diffing a persisted occurrence count
# because a count survives reboots awkwardly (dmesg's ring buffer resets, so
# a stored count would either have to be reset on every boot or drift out of
# sync with what's actually still in the buffer) and because `--since` lets
# journald do the filtering instead of this script re-parsing the entire log
# every tick. The timestamp is written *before* the query so a slow or
# failed journalctl call can't cause the same window to be re-scanned (and
# double-counted) on the next tick.
# A process's command line, shortened, or "(exited)" once it is gone.
process_command() {
    local cmd
    cmd=$(tr '\0\n' '  ' < "$PROC_ROOT/$1/cmdline" 2>/dev/null | tr -s ' ' | sed 's/ *$//' | cut -c1-90)
    cmd=${cmd//\`/}
    echo "${cmd:-(exited)}"
}

# From kernel log lines on stdin, one line per process the driver refused a
# queue ("process pid N DQM create queue ... failed").
sdma_failed_processes() {
    local pid
    grep -oE 'process pid [0-9]+ DQM create queue' | grep -oE '[0-9]+' | sort -u | while read -r pid; do
        echo "pid ${pid}: \`$(process_command "$pid")\`"
    done
}

# One line per process holding a GPU compute context.
gpu_context_holders() {
    local dir pid
    for dir in "$KFD_PROC_DIR"/*; do
        [ -d "$dir" ] || continue
        pid=$(basename "$dir")
        echo "pid ${pid}: \`$(process_command "$pid")\`"
    done
}

# Scan the kernel log for GPU hangs since the previous tick and alert once per
# cooldown, naming the process whose job hung and every GPU context holder.
# Same timestamp approach as check_sdma_exhaustion, with its own stamps so
# neither alert suppresses the other.
check_gpu_hang() {
    local since_arg
    if [ -f "$HANG_STAMP_FILE" ]; then
        since_arg=$(date -d "@$(cat "$HANG_STAMP_FILE")" '+%Y-%m-%d %H:%M:%S' 2>/dev/null || echo "10 minutes ago")
    else
        since_arg="10 minutes ago"
    fi
    # The stamp advances only once this window is dealt with, so a failed
    # send rescans the same window on the next tick.
    local tick_start
    tick_start=$(date +%s)

    command -v "$JOURNALCTL_CMD" > /dev/null 2>&1 || return 0

    local kernel_log hang_lines count
    kernel_log=$("$JOURNALCTL_CMD" -k --since "$since_arg" 2>/dev/null || true)
    hang_lines=$(printf '%s\n' "$kernel_log" | grep -E "$HANG_PATTERN" || true)
    if [ -z "$hang_lines" ]; then
        echo "$tick_start" > "$HANG_STAMP_FILE"
        return 0
    fi
    count=$(printf '%s\n' "$hang_lines" | wc -l)
    log "GPU hang detected: ${count} line(s) matching '${HANG_PATTERN}' since ${since_arg}"

    local now last
    now=$(date +%s)
    if [ -f "$HANG_ALERT_STAMP_FILE" ]; then
        last=$(cat "$HANG_ALERT_STAMP_FILE")
        if [[ "$last" =~ ^[0-9]+$ ]] && (( now - last < HANG_COOLDOWN_MIN * 60 )); then
            log "GPU hang alert suppressed (cooldown)"
            echo "$tick_start" > "$HANG_STAMP_FILE"
            return 0
        fi
    fi

    local first resets lost processes holders msg
    # Parameter expansion, not ``| head -1``: head closing the pipe early would
    # SIGPIPE the writer and, under pipefail, abort the script.
    first=""
    if [[ "${hang_lines%%$'\n'*}" =~ $HANG_PATTERN ]]; then
        first="${BASH_REMATCH[0]}"
    fi
    resets=$(printf '%s\n' "$kernel_log" | grep -c "GPU reset begin" || true)
    lost=""
    grep -q "VRAM is lost" <<< "$kernel_log" && lost=" VRAM was lost, so the desktop and GPU apps may have crashed."
    # A ring timeout names the hung job's process on the next line. An MES
    # hang names none, only the processes the driver failed to suspend.
    processes=$(printf '%s\n' "$kernel_log" | grep -oE 'Process [^ ]+ pid [0-9]+' | sort -u | head -5 || true)
    local pid
    for pid in $(printf '%s\n' "$kernel_log" | grep -oE 'Failed to suspend process pid [0-9]+' | grep -oE '[0-9]+$' | sort -u | head -5 || true); do
        processes+="${processes:+$'\n'}pid ${pid}: \`$(process_command "$pid")\`"
    done
    holders=$(gpu_context_holders)
    msg=$(printf '🧊 *LifeOS GPU Hang*\n\nThe kernel log shows "%s" (%d line(s)), and the driver reset the GPU %d time(s).%s\n\n*Hung or stuck processes:*\n%s\n\n*Holding GPU contexts now:*\n%s' \
        "$first" "$count" "${resets:-0}" "$lost" "${processes:-(not named)}" "${holders:-(none)}")
    if send_telegram "$msg"; then
        echo "$now" > "$HANG_ALERT_STAMP_FILE"
        echo "$tick_start" > "$HANG_STAMP_FILE"
    else
        log "Telegram POST failed for GPU hang alert; will retry on next tick"
    fi
}

check_sdma_exhaustion() {
    local since_arg
    if [ -f "$SDMA_STAMP_FILE" ]; then
        since_arg=$(date -d "@$(cat "$SDMA_STAMP_FILE")" '+%Y-%m-%d %H:%M:%S' 2>/dev/null || echo "10 minutes ago")
    else
        since_arg="10 minutes ago"
    fi

    date +%s > "$SDMA_STAMP_FILE"

    if ! command -v "$JOURNALCTL_CMD" > /dev/null 2>&1; then
        # No journald (e.g. non-systemd host) — nothing to scan.
        return 0
    fi

    local kernel_log count
    kernel_log=$("$JOURNALCTL_CMD" -k --since "$since_arg" 2>/dev/null || true)
    count=$(printf '%s\n' "$kernel_log" | grep -c "$SDMA_PATTERN" || true)
    [[ "$count" =~ ^[0-9]+$ ]] || count=0

    if [ "$count" -eq 0 ]; then
        return 0
    fi

    log "SDMA queue exhaustion detected: ${count} occurrence(s) of '${SDMA_PATTERN}' since ${since_arg}"

    # Separate cooldown/stamp from the VRAM alert so the two signals can't
    # suppress each other.
    local now last
    now=$(date +%s)
    if [ -f "$SDMA_ALERT_STAMP_FILE" ]; then
        last=$(cat "$SDMA_ALERT_STAMP_FILE")
        if [[ "$last" =~ ^[0-9]+$ ]] && (( now - last < SDMA_COOLDOWN_MIN * 60 )); then
            log "SDMA alert suppressed (cooldown)"
            return 0
        fi
    fi

    local msg failed holders
    failed=$(printf '%s\n' "$kernel_log" | sdma_failed_processes)
    holders=$(gpu_context_holders)
    msg=$(printf '🔥 *LifeOS GPU SDMA Queues Exhausted*\n\n%d occurrence(s) of "%s" in the kernel log — the same signature that preceded the 2026-07-10 host freeze. VRAM may look healthy; this is a different failure mode (too many processes holding GPU contexts, one SDMA queue each), not memory pressure.\n\n*Refused a queue:*\n%s\n\n*Holding GPU contexts now:*\n%s' \
        "$count" "$SDMA_PATTERN" "${failed:-(not named in the log)}" "${holders:-(none)}")
    if send_telegram "$msg"; then
        echo "$now" > "$SDMA_ALERT_STAMP_FILE"
    else
        log "Telegram POST failed for SDMA alert; will retry on next tick"
    fi
}

# Run the SDMA check every tick, independent of the VRAM logic below (which
# has several early exits) — this failure mode can occur regardless of VRAM
# level.
check_sdma_exhaustion
check_gpu_hang

# Locate the first AMDGPU card sysfs node that exposes VRAM stats. Multi-GPU
# systems are not in scope — this picks the first card with sysfs stats.
find_card_dir() {
    local d
    # Test hook: point directly at a scratch dir with fake mem_info_vram_* files.
    if [ -n "${LIFEOS_VRAM_CARD_DIR:-}" ]; then
        echo "$LIFEOS_VRAM_CARD_DIR"
        return 0
    fi
    for d in /sys/class/drm/card*/device; do
        if [ -f "$d/mem_info_vram_used" ] && [ -f "$d/mem_info_vram_total" ]; then
            echo "$d"
            return 0
        fi
    done
    return 1
}

# Consecutive-tick counter for the active-reclaim strike logic.
read_strikes() {
    local n
    n=$(cat "$STRIKE_FILE" 2>/dev/null || echo 0)
    [[ "$n" =~ ^[0-9]+$ ]] || n=0
    echo "$n"
}

# Stop the local LLM to force-release GPU memory + GPU queues. Uses the same
# passwordless sudo allowlist as run_all_syncs.py's embedding path. On a fresh
# clone without that allowlist, ``sudo -n`` is denied and we no-op with a log
# (degrading to the historical alert-only behaviour). Expects PCT to be set.
reclaim_gpu_memory() {
    if ! systemctl is-active --quiet "$LLM_SERVICE" 2>/dev/null; then
        return 1  # not running — nothing this service can free
    fi
    if sudo -n systemctl stop "$LLM_SERVICE" 2>/dev/null; then
        # On an APU, record the GiB in use so a restore waits for that much
        # to be available again (CPU pressure would otherwise loop).
        if [ "${UNIFIED:-0}" = 1 ]; then
            printf '%s\n' "$USED_GB" > "$RECLAIM_MARKER"
        else
            : > "$RECLAIM_MARKER"
        fi
        log "RECLAIM: stopped $LLM_SERVICE at ${PCT}% GPU memory to prevent a GPU lockup"
        return 0
    fi
    log "RECLAIM: wanted to stop $LLM_SERVICE but 'sudo -n' was denied"
    return 1
}

# Restart the LLM we previously stopped, once GPU memory has drained. Expects PCT set.
restore_llm() {
    if sudo -n systemctl start "$LLM_SERVICE" 2>/dev/null; then
        rm -f "$RECLAIM_MARKER"
        log "RECLAIM: restarted $LLM_SERVICE — GPU memory recovered to ${PCT}%"
        return 0
    fi
    log "RECLAIM: wanted to restart $LLM_SERVICE but 'sudo -n' was denied"
    return 1
}

CARD_DIR=""
if ! CARD_DIR=$(find_card_dir); then
    # No AMDGPU sysfs — silently exit. Not a watchdog problem (could be
    # macOS, a fresh boot before the module loaded, etc.).
    exit 0
fi

# Memory the GPU can still get. Dedicated VRAM always counts. On a
# unified-memory APU the GPU also draws from system RAM through GTT, so GTT
# used counts as used and GTT free, capped by MemAvailable (the pages come out
# of RAM), counts as available. PCT = used / (used + available), so CPU
# workloads eating RAM raise it too.
#
# An APU is a KFD GPU node (simd_count > 0) that also has CPU cores or reports
# local_mem_size 0 (the GPU and CPU are separate nodes on current kernels; a
# discrete card reports its VRAM size). LIFEOS_GPU_UNIFIED_MEMORY (1/true/yes/on or 0/false/no/off, from the environment
# or $ENV_FILE) overrides detection. A discrete card (which
# also exposes GTT files) or an undetectable topology is measured on VRAM alone.
KFD_TOPOLOGY_DIR="${LIFEOS_KFD_TOPOLOGY_DIR:-/sys/class/kfd/kfd/topology/nodes}"
MEMINFO_FILE="${LIFEOS_MEMINFO_FILE:-/proc/meminfo}"

# Print the file's value if it holds a plain integer no larger than 2^62 (a
# wrapped or garbage counter reads as 2^64-ish); fail otherwise.
read_bytes() {
    local v
    v=$(cat "$1" 2>/dev/null) || return 1
    [[ "$v" =~ ^[0-9]{1,19}$ ]] || return 1
    [ "${#v}" -lt 19 ] || [ "$v" -le 4611686018427387904 ] || return 1
    echo "$v"
}

# LIFEOS_GPU_UNIFIED_MEMORY from the process environment, else $ENV_FILE (the
# unit has no EnvironmentFile). Accepts 1/true/yes/on and 0/false/no/off, any case.
unified_override() {
    local v="${LIFEOS_GPU_UNIFIED_MEMORY:-}"
    if [ -z "$v" ] && [ -f "$ENV_FILE" ]; then
        v=$(grep '^LIFEOS_GPU_UNIFIED_MEMORY=' "$ENV_FILE" | tail -1 | cut -d= -f2- | tr -d '"'"'"' \r' || true)
    fi
    echo "${v,,}"
}

is_unified_memory() {
    case "$(unified_override)" in
        1|true|yes|on) return 0 ;;
        0|false|no|off) return 1 ;;
    esac
    local props simd cores lmem
    for props in "$KFD_TOPOLOGY_DIR"/*/properties; do
        [ -f "$props" ] || continue
        simd=$(awk '$1 == "simd_count" {print $2}' "$props")
        cores=$(awk '$1 == "cpu_cores_count" {print $2}' "$props")
        lmem=$(awk '$1 == "local_mem_size" {print $2}' "$props")
        if [[ "$simd" =~ ^[0-9]+$ && "$cores" =~ ^[0-9]+$ ]] && [ "$simd" -gt 0 ] \
            && { [ "$cores" -gt 0 ] || [ "${lmem:-}" = "0" ]; }; then
            return 0
        fi
    done
    return 1
}

if ! VRAM_USED=$(read_bytes "$CARD_DIR/mem_info_vram_used") || ! VRAM_TOTAL=$(read_bytes "$CARD_DIR/mem_info_vram_total"); then
    log "VRAM counters unreadable — skipping check"
    exit 0
fi
if [ "$VRAM_USED" -gt "$VRAM_TOTAL" ]; then
    log "VRAM used ($VRAM_USED) exceeds total ($VRAM_TOTAL) — skipping check"
    exit 0
fi
USED=$VRAM_USED
AVAIL=$(( VRAM_TOTAL - VRAM_USED ))
UNIFIED=0

if { [ -e "$CARD_DIR/mem_info_gtt_used" ] || [ -e "$CARD_DIR/mem_info_gtt_total" ]; } && is_unified_memory; then
    if ! GTT_USED=$(read_bytes "$CARD_DIR/mem_info_gtt_used") || ! GTT_TOTAL=$(read_bytes "$CARD_DIR/mem_info_gtt_total"); then
        log "GTT counters unreadable on a unified-memory GPU — skipping check"
        exit 0
    fi
    if [ "$GTT_USED" -gt "$GTT_TOTAL" ]; then
        log "GTT used ($GTT_USED) exceeds total ($GTT_TOTAL) — skipping check"
        exit 0
    fi
    GTT_FREE=$(( GTT_TOTAL - GTT_USED ))
    MEM_AVAIL_KB=$(awk '$1 == "MemAvailable:" {print $2}' "$MEMINFO_FILE" 2>/dev/null || true)
    if ! [[ "$MEM_AVAIL_KB" =~ ^[0-9]{1,15}$ ]]; then
        log "MemAvailable unreadable on a unified-memory GPU — skipping check"
        exit 0
    fi
    if [ $(( MEM_AVAIL_KB * 1024 )) -lt "$GTT_FREE" ]; then
        GTT_FREE=$(( MEM_AVAIL_KB * 1024 ))
    fi
    UNIFIED=1
    USED=$(( USED + GTT_USED ))
    AVAIL=$(( AVAIL + GTT_FREE ))
fi
TOTAL=$(( USED + AVAIL ))

if [ "$TOTAL" -le 0 ]; then
    log "Sysfs returned unexpected values (used=$USED total=$TOTAL) — skipping check"
    exit 0
fi

PCT=$(( USED * 100 / TOTAL ))
USED_GB=$(awk -v u="$USED" 'BEGIN {printf "%.1f", u/1024/1024/1024}')
TOTAL_GB=$(awk -v t="$TOTAL" 'BEGIN {printf "%.1f", t/1024/1024/1024}')

# --- Active reclaim restore: bring the LLM back once GPU memory has drained ---
# If a previous tick stopped the LLM and VRAM is now well below the ceiling,
# restart it so chat/agent surfaces recover without operator intervention.
# On an APU the marker holds the GiB the pool had in use when the LLM was
# stopped. What the LLM needs to reload is about what stopping it freed: that
# figure minus the GiB in use now. Restore only once that much plus
# RESTORE_MARGIN_GB is available, so CPU memory pressure does not loop
# stop/restart, while other GPU users that stay resident don't block the
# restore forever. An empty or non-numeric marker (a discrete card, or a
# manual guard) restores on PCT alone.
restore_ready() {
    local held avail_gb
    held=$(head -c 32 "$RECLAIM_MARKER" 2>/dev/null | tr -d ' \n' || true)
    [[ "$held" =~ ^[0-9]+(\.[0-9]+)?$ ]] || return 0
    [ "$UNIFIED" = 1 ] || return 0
    avail_gb=$(awk -v a="$AVAIL" 'BEGIN {printf "%.1f", a/1024/1024/1024}')
    awk -v a="$avail_gb" -v h="$held" -v u="$USED_GB" -v m="$RESTORE_MARGIN_GB" \
        'BEGIN {need = h - u; if (need < 0) need = 0; exit !(a >= need + m)}'
}

if [ -f "$RECLAIM_MARKER" ] && [ "$PCT" -lt "$RESTART_PCT" ] && restore_ready; then
    if restore_llm; then
        # ``|| true``: a failed Telegram POST must not abort the run under set -e
        # now that the LLM has already been restarted and the marker cleared.
        send_telegram "$(printf '♻️ *LifeOS LLM Restored*\n\nGPU memory drained to %d%% (%.1f / %.1f GB); restarted %s.' \
            "$PCT" "$USED_GB" "$TOTAL_GB" "$LLM_SERVICE")" || true
    fi
fi

# --- Healthy path: clean up alert state and emit recovery if needed ---
if [ "$PCT" -lt "$THRESHOLD_PCT" ]; then
    rm -f "$STRIKE_FILE"  # below the alert line — reset the consecutive-tick run
    if [ -f "$ALERT_STAMP_FILE" ]; then
        log "GPU memory recovered to ${PCT}% (${USED_GB}/${TOTAL_GB} GB) — clearing alert"
        send_telegram "$(printf '✅ *LifeOS GPU Memory Recovered*\n\nGPU memory back to %d%% (%.1f / %.1f GB).' \
            "$PCT" "$USED_GB" "$TOTAL_GB")"
        rm -f "$ALERT_STAMP_FILE"
    fi
    exit 0
fi

# --- Saturated path: reclaim, then cooldown-limited alert ---
NOW=$(date +%s)

# Active reclaim: count consecutive ticks at/above the hard ceiling. Once the
# run reaches RECLAIM_STRIKES, stop the LLM to release VRAM (unless a prior tick
# already did). This runs before the alert cooldown so a reclaim can never be
# suppressed by a recent warning.
if [ "$PCT" -ge "$RECLAIM_PCT" ]; then
    STRIKES=$(( $(read_strikes) + 1 ))
    echo "$STRIKES" > "$STRIKE_FILE"
    if [ "$STRIKES" -ge "$RECLAIM_STRIKES" ] && [ ! -f "$RECLAIM_MARKER" ]; then
        if reclaim_gpu_memory; then
            # ``|| true``: a failed Telegram POST must not abort before we stamp
            # the cooldown + exit (the LLM is already stopped, marker written).
            send_telegram "$(printf '🛑 *LifeOS GPU Memory Reclaim*\n\nGPU memory stuck at %d%% (%.1f / %.1f GB) for %d checks — stopped %s to prevent a GPU lockup. Will restart it once GPU memory drains.' \
                "$PCT" "$USED_GB" "$TOTAL_GB" "$STRIKES" "$LLM_SERVICE")" || true
            # Own the alert cooldown so we don't also fire the ⚠️ warning below.
            echo "$NOW" > "$ALERT_STAMP_FILE"
            exit 0
        fi
    fi
else
    # Above the alert line but below the hard ceiling — reset the strike run.
    rm -f "$STRIKE_FILE"
fi

if [ -f "$ALERT_STAMP_FILE" ]; then
    LAST=$(cat "$ALERT_STAMP_FILE")
    # Guard against a truncated / non-numeric stamp file tripping ``set -e``
    # inside the arithmetic. Fall back to "no prior alert" if unparseable.
    if [[ "$LAST" =~ ^[0-9]+$ ]] && (( NOW - LAST < COOLDOWN_MIN * 60 )); then
        # Already alerted recently; just log.
        log "GPU memory at ${PCT}% (${USED_GB}/${TOTAL_GB} GB) — alert suppressed (cooldown)"
        exit 0
    fi
fi

log "GPU memory SATURATED: ${PCT}% (${USED_GB}/${TOTAL_GB} GB)"

# Attribute usage from the kernel's per-process DRM accounting
# (/proc/<pid>/fdinfo/*), which covers every API (Vulkan, ROCm, OpenGL). Each
# drm-client-id counts once per process; vram + gtt are summed per process.
# rocm-smi only sees ROCm/KFD processes, so it is a fallback for when fdinfo
# yields nothing. Failures are fine: we still alert, just without the breakdown.
drm_consumers() {
    LIFEOS_PROC_ROOT="$PROC_ROOT" timeout "${LIFEOS_DRM_SCAN_TIMEOUT:-10}" python3 - <<'PYEOF'
import glob, os, re
root = os.environ.get("LIFEOS_PROC_ROOT", "/proc")
UNITS = {"": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3}

def read(path):
    with open(path, "rb") as fh:
        return fh.read().decode("utf-8", "replace")

def region_bytes(text, region):
    # Prefer drm-resident-<region>, fall back to drm-memory-<region>; drm-total-* is ignored.
    for key in ("drm-resident-", "drm-memory-"):
        m = re.search(r"^" + key + region + r":\s*(\d+)\s*(KiB|MiB|GiB)?", text, re.M)
        if m:
            return int(m.group(1)) * UNITS[m.group(2) or ""]
    return 0

rows = []
seen = set()  # (drm-pdev, drm-client-id) across the whole scan: lowest PID owns a shared client
for pid in sorted((p for p in os.listdir(root) if p.isdigit()), key=int):
    total = 0
    for f in glob.glob(f"{root}/{pid}/fdinfo/*"):
        try:
            t = read(f)
        except OSError:
            continue
        m = re.search(r"^drm-client-id:\s*(\d+)", t, re.M)
        if not m:
            continue
        pdev = re.search(r"^drm-pdev:\s*(\S+)", t, re.M)
        key = (pdev.group(1) if pdev else "", m.group(1))
        if key in seen:
            continue
        seen.add(key)
        total += region_bytes(t, "vram") + region_bytes(t, "gtt")
    if total > 0:
        try:
            comm = read(f"{root}/{pid}/comm").strip()
        except OSError:
            comm = "?"
        rows.append((total, pid, comm))
for total, pid, comm in sorted(rows, reverse=True)[:5]:
    print(f"  \u2022 PID {pid} ({comm}): {total / 1024**3:.1f} GB")
PYEOF
}

CONSUMERS=""
if command -v python3 > /dev/null 2>&1; then
    CONSUMERS=$(drm_consumers 2>/dev/null || true)
fi

if [ -z "$CONSUMERS" ] && command -v rocm-smi > /dev/null 2>&1; then
    CONSUMERS=$(rocm-smi --showpids 2>/dev/null \
        | awk '/^[0-9]+/ {gb=$4/1024/1024/1024; printf "  • PID %s (%s): %.1f GB\n", $1, $2, gb}' \
        | sort -t: -k2 -nr | head -5 || true)
fi

# Top RAM-resident Python-ish processes as a fallback hint.
if [ -z "$CONSUMERS" ]; then
    CONSUMERS=$(ps -eo pid,comm,rss --sort=-rss \
        | awk 'NR<=6 {printf "  • PID %s (%s): RSS %d MB\n", $1, $2, $3/1024}')
fi

MSG=$(printf '⚠️ *LifeOS GPU Memory Saturated*\n\nGPU memory at %d%% (%.1f / %.1f GB) — embedding loads may OOM and lock up the GPU.\n\n*Top consumers:*\n%s' \
    "$PCT" "$USED_GB" "$TOTAL_GB" "$CONSUMERS")
# Stamp written AFTER the Telegram POST so a transient curl failure doesn't
# silently suppress the next 5-min retry.
if send_telegram "$MSG"; then
    echo "$NOW" > "$ALERT_STAMP_FILE"
else
    log "Telegram POST failed; will retry on next tick"
fi

exit 0
