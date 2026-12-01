#!/bin/bash
# LifeOS Server Watchdog
# Runs every 5 minutes to detect and fix server issues:
#   - Duplicate uvicorn processes (causes Telegram 409 errors and ghost-server confusion)
#   - Unresponsive server (a wedged event loop)
#
# /health does no I/O, so a slow answer means a busy or blocked event loop,
# not a dead process (systemd restarts a dead one). A restart throws away
# in-flight work and cold-starts under the same load, so the watchdog only
# restarts a server that stays unresponsive:
#   - A failed probe is retried once with a longer timeout before it counts.
#   - A server that started less than LIFEOS_WATCHDOG_BOOT_GRACE_S ago is
#     still warming up; its failures are not counted.
#   - It restarts after LIFEOS_WATCHDOG_RESTART_AFTER consecutive failed
#     checks, or LIFEOS_WATCHDOG_PRESSURE_RESTART_AFTER while the host is
#     under CPU, IO or memory pressure (Linux PSI), alerting meanwhile.
#
# Linux: triggered by lifeos-server-watchdog.timer (installed by setup-systemd.sh).
# macOS cron entry:
#   */5 * * * * /Applications/LifeOS.app/Contents/MacOS/LifeOS server-watchdog

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
HEALTH_URL="${LIFEOS_WATCHDOG_HEALTH_URL:-http://localhost:8000/health}"
STATE_DIR="${LIFEOS_WATCHDOG_STATE_DIR:-$PROJECT_DIR/logs}"
LOG_FILE="$STATE_DIR/server-watchdog.log"
FAILURE_COUNT_FILE="$STATE_DIR/server-watchdog-failures.count"
ENV_FILE="${ENV_FILE:-$PROJECT_DIR/.env}"
SERVER_SH="${LIFEOS_WATCHDOG_SERVER_SH:-$SCRIPT_DIR/server.sh}"
PRESSURE_DIR="${LIFEOS_WATCHDOG_PRESSURE_DIR:-/proc/pressure}"
UPTIME_FILE="${LIFEOS_WATCHDOG_UPTIME_FILE:-/proc/uptime}"
PROBE_TIMEOUT_S="${LIFEOS_WATCHDOG_PROBE_TIMEOUT_S:-10}"
RETRY_DELAY_S="${LIFEOS_WATCHDOG_RETRY_DELAY_S:-20}"
RETRY_TIMEOUT_S="${LIFEOS_WATCHDOG_RETRY_TIMEOUT_S:-30}"
BOOT_GRACE_S="${LIFEOS_WATCHDOG_BOOT_GRACE_S:-600}"
RESTART_AFTER="${LIFEOS_WATCHDOG_RESTART_AFTER:-2}"
PRESSURE_RESTART_AFTER="${LIFEOS_WATCHDOG_PRESSURE_RESTART_AFTER:-6}"
# PSI "some avg60" percentages at or above which the host counts as under pressure.
CPU_PRESSURE_PCT="${LIFEOS_WATCHDOG_CPU_PRESSURE_PCT:-40}"
IO_PRESSURE_PCT="${LIFEOS_WATCHDOG_IO_PRESSURE_PCT:-40}"
MEMORY_PRESSURE_PCT="${LIFEOS_WATCHDOG_MEMORY_PRESSURE_PCT:-10}"
ALERT_THRESHOLD=2
ALERT_INTERVAL=6  # every 6th check = every 30 min at 5-min cron

mkdir -p "$STATE_DIR"

log() {
    echo "$(date '+%Y-%m-%d %H:%M:%S') - $1" >> "$LOG_FILE"
}

get_failure_count() {
    if [ -f "$FAILURE_COUNT_FILE" ]; then
        cat "$FAILURE_COUNT_FILE"
    else
        echo "0"
    fi
}

set_failure_count() {
    echo "$1" > "$FAILURE_COUNT_FILE"
}

# Copy the notice to the bot-notices log (api/services/bot_notices.py). Best-effort.
record_bot_notice() {
    printf '%s' "$1" | python3 -I "$PROJECT_DIR/api/services/bot_notices.py" "LifeOS/server-watchdog" > /dev/null 2>&1 || true
}

send_telegram() {
    local message="$1"
    if [ -f "$ENV_FILE" ]; then
        local bot_token chat_id
        bot_token=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2 || true)
        chat_id=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2 || true)
        if [ -n "$bot_token" ] && [ -n "$chat_id" ]; then
            /usr/bin/curl -s -X POST "https://api.telegram.org/bot${bot_token}/sendMessage" \
                --data-urlencode "chat_id=${chat_id}" \
                --data-urlencode "disable_web_page_preview=true" \
                --data-urlencode "text=${message}" \
                --data-urlencode "parse_mode=Markdown" > /dev/null 2>&1 || true
            record_bot_notice "$message"
        fi
    fi
    return 0
}

restart_server() {
    log "Restarting server via server.sh..."
    if "$SERVER_SH" restart >> "$LOG_FILE" 2>&1; then
        log "Server restarted successfully"
        return 0
    else
        log "ERROR: Server restart failed"
        return 1
    fi
}

# --- Check 1: Duplicate processes ---
# Count distinct PIDs *listening* on port 8000. The -sTCP:LISTEN filter is
# load-bearing: a bare `lsof -ti :8000` also matches client processes with
# an established connection to the API (browser SSE tabs, MCP/agent HTTP
# clients, the agent worker's poller), which made this fire a destructive
# restart every 5 minutes. Normal state: 1 listening PID. >1 means a genuine
# duplicate server (e.g. a stray `uvicorn` bound alongside the systemd one).
# lsof exits 1 when nothing listens; that is a count of 0, not an error.
LISTENER_COUNT=$({ lsof -ti :8000 -sTCP:LISTEN 2>/dev/null || true; } | sort -u | wc -l | tr -d ' ')

if [ "$LISTENER_COUNT" -gt 1 ]; then
    log "DUPLICATE DETECTED: $LISTENER_COUNT processes listening on :8000 — restarting"
    restart_server
    # Count this as a failure for alerting purposes
    FAILURES=$(get_failure_count)
    FAILURES=$((FAILURES + 1))
    set_failure_count "$FAILURES"

    if [ "$FAILURES" -eq "$ALERT_THRESHOLD" ] || { [ "$FAILURES" -gt "$ALERT_THRESHOLD" ] && [ $(( (FAILURES - ALERT_THRESHOLD) % ALERT_INTERVAL )) -eq 0 ]; }; then
        send_telegram "$(printf '⚠️ *LifeOS Server Watchdog*\n\nDuplicate uvicorn processes detected and killed.\nConsecutive issues: %d\nServer has been restarted.' "$FAILURES")"
    fi
    exit 0
fi

should_alert() {
    local failures="$1"
    [ "$failures" -eq "$ALERT_THRESHOLD" ] || { [ "$failures" -gt "$ALERT_THRESHOLD" ] && [ $(( (failures - ALERT_THRESHOLD) % ALERT_INTERVAL )) -eq 0 ]; }
}

# One probe, then one retry with a longer timeout before it counts as a failure.
probe_health() {
    curl -s -f --max-time "$PROBE_TIMEOUT_S" "$HEALTH_URL" > /dev/null 2>&1 && return 0
    sleep "$RETRY_DELAY_S"
    curl -s -f --max-time "$RETRY_TIMEOUT_S" "$HEALTH_URL" > /dev/null 2>&1
}

# Seconds since lifeos-api last became active, or nothing where systemd or its
# timestamps are unavailable (macOS, no unit).
api_uptime_s() {
    command -v systemctl > /dev/null 2>&1 || return 0
    local entered now
    entered=$(systemctl show lifeos-api.service -p ActiveEnterTimestampMonotonic --value 2>/dev/null || true)
    [[ "$entered" =~ ^[0-9]+$ ]] && [ "$entered" -gt 0 ] || return 0
    now=$(awk '{printf "%d", $1 * 1000000}' "$UPTIME_FILE" 2>/dev/null || true)
    [[ "$now" =~ ^[0-9]+$ ]] || return 0
    echo $(( (now - entered) / 1000000 ))
}

# "<resource> <avg60>%" for the first PSI resource at or over its threshold, or
# nothing when the host is not under pressure or PSI is unavailable.
host_pressure() {
    local resource limit value
    for resource in cpu io memory; do
        case "$resource" in
            cpu) limit="$CPU_PRESSURE_PCT" ;;
            io) limit="$IO_PRESSURE_PCT" ;;
            memory) limit="$MEMORY_PRESSURE_PCT" ;;
        esac
        [ -r "$PRESSURE_DIR/$resource" ] || continue
        value=$(awk '/^some/ {for (i = 1; i <= NF; i++) if ($i ~ /^avg60=/) {sub("avg60=", "", $i); print $i}}' "$PRESSURE_DIR/$resource")
        [ -n "$value" ] || continue
        if awk -v v="$value" -v l="$limit" 'BEGIN {exit !(v >= l)}'; then
            echo "$resource ${value}%"
            return 0
        fi
    done
    return 0
}

# --- Check 2: Health check ---
if probe_health; then
    # Healthy — reset failure counter and notify recovery if we were alerting
    PREV_FAILURES=$(get_failure_count)
    if [ "$PREV_FAILURES" -ge "$ALERT_THRESHOLD" ]; then
        log "Server recovered after $PREV_FAILURES consecutive failures"
        send_telegram "$(printf '✅ *LifeOS Server Recovered*\n\nServer is healthy again after %d consecutive failures.' "$PREV_FAILURES")"
    fi
    set_failure_count 0
    exit 0
fi

# --- Server unhealthy ---
UPTIME_S=$(api_uptime_s)
if [ -n "$UPTIME_S" ] && [ "$UPTIME_S" -lt "$BOOT_GRACE_S" ]; then
    log "Health check failed while lifeos-api is starting up (${UPTIME_S}s since start); not counted"
    exit 0
fi

FAILURES=$(get_failure_count)
FAILURES=$((FAILURES + 1))
set_failure_count "$FAILURES"

PRESSURE=$(host_pressure)
NEEDED="$RESTART_AFTER"
[ -n "$PRESSURE" ] && NEEDED="$PRESSURE_RESTART_AFTER"

if [ "$FAILURES" -lt "$NEEDED" ]; then
    if [ -n "$PRESSURE" ]; then
        log "Health check failed (consecutive: $FAILURES of $NEEDED); host under pressure ($PRESSURE), holding off restart"
        if should_alert "$FAILURES"; then
            send_telegram "$(printf '⚠️ *LifeOS Server Watchdog*\n\nServer is unresponsive while the host is under heavy load (%s pressure). Not restarting yet: a restart would cold-start under the same load.\nConsecutive failures: %d (restart at %d)' "$PRESSURE" "$FAILURES" "$NEEDED")"
        fi
    else
        log "Health check failed (consecutive: $FAILURES of $NEEDED); not restarting yet"
    fi
    exit 0
fi

log "Health check failed (consecutive: $FAILURES)${PRESSURE:+; host under pressure ($PRESSURE)}"

# Try to restart
if restart_server; then
    # Restart succeeded but still counts as a failure event
    if should_alert "$FAILURES"; then
        send_telegram "$(printf '⚠️ *LifeOS Server Watchdog*\n\nServer was unresponsive and has been restarted.\nConsecutive failures: %d' "$FAILURES")"
    fi
else
    # Restart failed
    if should_alert "$FAILURES"; then
        send_telegram "$(printf '🚨 *LifeOS Server Down*\n\nServer is unresponsive and restart FAILED.\nConsecutive failures: %d\nManual intervention required.' "$FAILURES")"
    fi
fi
