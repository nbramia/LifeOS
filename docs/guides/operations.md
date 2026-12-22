# Operations Reference

> **Status:** Complete
> **Owner:** Operations
> **Last Updated:** 2026-11-03
> **Audience:** Operators

Operational procedures that don't belong in the day-to-day coding reference: the Apple Data Agent, Monarch Money auth, and quick observability commands. Moved here from `AGENTS.md` to keep the agent-facing file lean.

---

## Apple Data Agent (optional, macOS only)

If you have a Mac with iMessage/phone data, it can export Apple ecosystem data and sync it to the Linux server nightly via `scripts/apple_data_agent.sh`.

### Before your first import: check Messages retention

Messages has its own history-retention setting (Messages → Settings → General → "Keep Messages"), and it silently prunes the same local database this system reads from. If it isn't set to keep history forever, older messages are already gone from the source by the time an import ever runs — no amount of re-syncing recovers them. Check this setting on your own device before the first import, and decide whether to change it: a shorter-than-expected import is very likely this setting, not a limitation of the export pipeline or of iMessage itself.

### macOS FDA (Full Disk Access)

`/Applications/LifeOS.app` is a bash-script-based .app bundle with **Full Disk Access**. macOS cron cannot access `~/Library/Messages/` without FDA, so the Apple Data Agent cron job routes through this wrapper. The grant must be added to `/Applications/LifeOS.app` itself in System Settings → Privacy & Security → Full Disk Access — never to `/bin/bash`, `/bin/zsh`, or the Python interpreter it eventually invokes. TCC grants are per-bundle, and neither a bare shell nor a venv's `python3` has a stable enough identity to hold a persistent grant on (recreating the venv would silently break the export).

**Use `LifeOS run`, not `LifeOS exec`, for anything that touches protected data.** macOS TCC attributes FDA to the *responsible* (parent) process, not to whichever binary happens to be running. `LifeOS.app`'s `run` subcommand runs the command as a real subprocess with the wrapper script staying alive as its parent, so the child inherits FDA. Its `exec` subcommand replaces the wrapper's own process image via shell `exec`, which breaks the parent chain and silently loses FDA — the child just reads empty or protected-looking data, with no error. `scripts/apple_data_agent.sh` (the working export path) has always used `run`; if adding new cron jobs or scripts on macOS that need to access protected directories, route them through `LifeOS run` the same way. See [ADR-022](../adr/022-macos-fda-inheritance-and-restart.md) for the full mechanism and why [ADR-010](../adr/010-apple-data-agent.md) originally described this backward.

**Restarting the API service (or anything routed through LifeOS.app) on macOS:** never force-restart with `launchctl kickstart` — it has wedged the service rather than cleanly restarting it. Use a clean stop-then-start instead: `./scripts/service.sh stop` then `./scripts/service.sh start` (or, for a harder reset, `./scripts/service.sh uninstall` then `./scripts/service.sh install` to fully tear down and rebootstrap the launchd job). If that bootstrap/load step fails with a bare `Input/output error`, that's a known-transient launchd/TCC hiccup — retry the identical command before assuming anything is actually misconfigured.

### Self-update

The Apple Data Agent Mac runs `apple_data_agent.sh` from its own separate checkout, which nothing else ever pulls — a fix to the export pipeline on `main` would otherwise silently never reach it. Step 0 of the agent script self-updates that checkout before exporting, using the same guards as `auto-deploy.sh`: only on the `main` branch, only with a clean working tree, and only via `git pull --ff-only` (never force, never reset). If any guard trips or the pull fails, the agent logs a warning (and, on an actual pull failure, sends a Telegram alert) and **continues with the existing checkout** — a slightly stale export is better than a skipped one, as long as the staleness is visible.

The before/after SHA is logged in the agent's own log, and the export's `manifest.json` records the SHA it ran from as `agent_sha`. On the Linux side, `apple_data_import.py`'s `check_manifest()` compares `agent_sha` against the host's own `main` SHA and logs a warning on mismatch — so a stuck self-update is diagnosable from the import log without SSHing to the Apple Data Agent Mac. A manifest that predates `agent_sha` simply lacks the field, which is treated as "nothing to compare" rather than a warning.

### Delivery retry

The nightly run (cron `50 2 * * *`) exports, then sends the export to the Linux host with `rsync` and triggers the import there. When the host can't be reached, the export stays on the Mac and the run leaves `data/apple-delivery-pending`. A second cron entry, `20 * * * * .../scripts/apple_data_agent.sh --retry-delivery`, checks for that marker every hour: with no marker it exits at once and writes no log; with one it skips the export, re-sends the saved export, triggers the import, and clears the marker once the send succeeds. Only the nightly run alerts on a failed send; the hourly retries log to `logs/apple_agent_*_retry.log`. A lock (`data/apple-agent.lock`) keeps a retry from running alongside the nightly run.

### Backfilling associated message types

New exports carry `associated_message_type` by themselves. Rows exported without it stay unknown until `scripts/refresh_imessage_message_types.py` fills them from chat.db (rules in [data-and-sync.md](../specs/technical/data-and-sync.md#imessage-associated-message-type)). Nothing schedules it. Run it from the checkout the Apple Data Agent exports from (`LIFEOS_DIR` in `apple_data_agent.sh`): the store is that checkout's `data/imessage.db`, and `--imessage-db` names it from anywhere else. Run it under Full Disk Access through `LifeOS run`, while no export is running:

1. Back up the store: `sqlite3 data/imessage.db ".backup 'data/imessage.pre-refresh.db'"`.
2. Record a baseline, and repeat it after step 4. Every value must match: `sqlite3 data/imessage.db "SELECT COUNT(*), COUNT(person_entity_id), SUM(LENGTH(text)), (SELECT value FROM sync_state WHERE key = 'last_rowid') FROM messages"`.
3. Preview: `python scripts/refresh_imessage_message_types.py`. In a dry run `updated` is the number of rows that would be filled. The dry run opens the store read-only and leaves its schema and contents alone, including on a store without the column. SQLite may create empty `-wal` and `-shm` files beside a WAL-mode store. A large `source_mismatch` or `source_missing` means chat.db was rebuilt or pruned since the export; those rows stay unknown.
4. Fill: add `--execute`, which first adds the nullable column if it is missing. While `complete` is false, run again with `--after-rowid` set to the printed `next_after_rowid`. After an error, repeat the same command.
5. Check the result: `sqlite3 data/imessage.db "SELECT associated_message_type, COUNT(*) FROM messages GROUP BY 1"`. A second full pass from the start reports `updated: 0`.
6. Send it to the server with the next nightly export, or run the agent script by hand. Where the export and import share one checkout, export before the next import: the import replaces `data/imessage.db` with the last exported copy, which would undo the fill until it is run again. After the import, `GET /api/imessage/search` returns the integers for filled rows and `null` for the rest.

The server and the Mac can be updated in either order: a server reading a store without the column returns `null`, and an exporter that does not know the column leaves it NULL.

### Photo thumbnails and on-demand originals

**Thumbnails.** The photos export step (`scripts/apple_data_export.py`, which runs under Full Disk Access through `LifeOS.app`) copies one small thumbnail per exported face-linked asset into `data/apple-imports/photos_thumbnails/<FIRST_CHAR>/<ASSET_UUID>.jpeg`, preferring the library's `masters/` derivative (`_4_5005_c.jpeg`) and falling back to `_1_105_c.jpeg` then `_1_102_o.jpeg`. The files ride the existing `rsync` of `data/apple-imports/` (no `--delete`, so staged files are never removed), and the API serves them with no Photos library on the Linux host. Staging is incremental (a file with the same size and mtime is skipped) and best-effort: one unreadable file is counted, not fatal, and a staging failure never aborts the faces export. The photos entry in `manifest.json` reports `thumbnails: {copied, skipped, missing, failed}`. `apple_data_import.py` reads only named files and ignores the subdirectory.

**Avatar selection.** Each exported face appearance also carries facts about the photo: `visible_faces` (unhidden, visible human faces with a measured size on the asset; rows Photos tagged without a measured face, such as a body with no detected face, do not count; `0` when the person's own face is hidden or not visible), `asset_hidden` (the asset is trashed or hidden), `asset_video`, `face_size` (the face box side as a fraction of the image's longer side), `face_x`/`face_y` (the face box centre as fractions of width and height, origin top-left; Photos stores Y from the bottom, and the export flips it), `frame_width`/`frame_height` (the pixel size of the frame the face was measured on), `face_quality`, `eyes_closed`, and `key_face` (Apple's key face for the person). Photos measures faces on the photo as it displays it, orientation applied, so the coordinates need no per-orientation mapping. A library without these columns exports without them and the export logs a warning naming the error. `apple_data_import.py` (and the local Photos sync, from the same facts) ranks each person's photos with `api/services/profile_photo.py` (a face at least `MIN_USABLE_FACE_SIZE` large so the crop is sharp, unless no photo has one; then fewest faces, a face at least `MIN_AVATAR_FACE_SIZE` large, eyes open, Apple's key face, quality, recency; a trashed or hidden asset and a video are never picked) and writes the best few assets that have a thumbnail, with their face geometry and frame, to `data/photos_profile_picks.json` (`{person_id: [{asset, x, y, size, fw, fh}, ...]}`). A run with no usable facts (an export from a Mac that could not read them, a host without a library) leaves the existing file alone; a run with picks also removes staged sources and cached crops that no pick uses.

**Avatar crops.** `GET /api/photos/profile/{person_id}` serves the first pick with a thumbnail, cropped to a square headshot around the face (`api/services/profile_crop.py`: `FACE_CROP_SCALE` face boxes wide, clamped inside the image) and cached as a JPEG under `data/photos_profile_crops/<person>/`. The cache file name covers the face, the frame, the thumbnail and source files, and the crop settings, so a changed pick or image maps to a new file and a person's directory holds only the current one. The crop comes from the staged source in `data/apple-imports/photos_profile_sources/<FIRST_CHAR>/<ASSET_UUID>.jpeg` when there is one, otherwise from the thumbnail; either is read upright (EXIF orientation applied) and must have the aspect ratio of the frame the face was measured on, or it is not cropped. The export stages that source (the library's largest derivative, up to 2048 px) for each person's top ranked candidates, using the same ranking, and removes staged files no ranking reaches; the import removes the ones no stored pick uses. Without face geometry, without Pillow, with no matching image, or if the crop fails, the thumbnail is served uncropped.

**Originals on demand.** With `LIFEOS_PHOTOS_ORIGIN_SSH_HOST` set (see [configuration.md](configuration.md#photos)), the API runs `/usr/bin/python3 <repo>/scripts/photos_origin_helper.py` on the Mac over SSH for each preview or download. The helper is stdlib-only (the system Python on macOS is 3.9), opens `Photos.sqlite` read-only, and reads the library from an SSH session. Requirements: the API's user has non-interactive SSH key access to the Mac, the Mac's LifeOS checkout is current (the nightly agent self-update keeps it at `main`), and the Mac is awake. What can be served depends on what is on that Mac's disk: with iCloud "Optimize Mac Storage" most originals are not local, so those show a preview and a disabled download button; enabling Photos → Settings → iCloud → "Download Originals to this Mac" makes every original available. Nothing pulls a missing original from iCloud. At most four SSH sessions run at once; each is killed when the transfer ends or the browser disconnects.

## Monarch Money (Financial Data)

Auth uses a cached session token at `data/monarch_session.pickle`. Monthly sync runs on the 1st via `run_all_syncs.py` (phase 5). Live queries at `/api/monarch/*`.

Re-authenticate when the token expires (401/525), or when the nightly sync warns
that the session is old. Run from the project root — the session path is relative.

An expired or missing session also files a [Human queue](human-queue.md)
card keyed `monarch-reauth`; the worker's next poll resolves it
automatically once re-auth succeeds.

**Automatic:** with `MONARCH_MFA_SECRET_KEY` set in `.env`, an expired session
re-logs in on the next Monarch call with no manual step. Without it, that call
fails with an error naming the manual re-auth below.

**Manual (works in any shell, including agent/non-TTY sessions):** reads
`MONARCH_EMAIL` / `MONARCH_PASSWORD` from `.env` and takes the MFA code as an
argument. TOTP codes expire in ~30s, so read the code and run promptly.

```bash
~/.venvs/lifeos/bin/python scripts/monarch_reauth.py <6-digit-code>
```

It verifies the new session with a live authenticated call before reporting
success — a saved pickle alone does not prove the session works. On success it
prints how many accounts are reachable.

**Interactive alternative (requires a real TTY):** prompts for email, password,
and MFA code. This fails with `EOFError: EOF when reading a line` in any
non-interactive shell, including Claude Code's `!` prefix.

```bash
~/.venvs/lifeos/bin/python -c "
import asyncio
from monarchmoney import MonarchMoney
mm = MonarchMoney()
asyncio.run(mm.interactive_login())
mm.save_session('data/monarch_session.pickle')
print('Session saved!')
"
```

The running API server picks up the refreshed session without a restart; verify
with `curl -s localhost:8000/api/monarch/accounts | head -c 200`.

## Performance Tracing — Quick Commands

Every chat request is traced with per-stage timing (SQLite, `data/perf_traces.db`). Full design in [Observability](../specs/technical/observability.md).

```bash
curl http://localhost:8000/api/perf/stats | jq                    # Aggregate stats
curl "http://localhost:8000/api/perf/traces?limit=10" | jq        # Recent traces
curl http://localhost:8000/api/perf/traces/{trace_id} | jq        # Single trace
```

### What's slow right now

Every HTTP request (not just chat turns) is timed by `RouteTimingMiddleware`. Sorted by p95 descending, so the slowest routes are at the top:

```bash
curl http://localhost:8000/api/perf/routes | jq
```

A request slower than `LIFEOS_SLOW_REQUEST_MS` (default 500ms) also logs one WARNING with its route template, status, duration, and response size — `grep "slow request" logs/server.log` (Linux systemd, which appends stdout+stderr there; on macOS launchd it's `logs/lifeos-api-error.log`). Full design in [Observability](../specs/technical/observability.md).

The uvicorn access log itself has its query string stripped before it ever reaches disk (`api/services/log_redaction.py`), so grepping `logs/server.log` for a raw path never turns up whatever a user typed into a search box — see [Observability § Log Redaction](../specs/technical/observability.md#log-redaction).

## GPU Watchdog

`scripts/gpu-watchdog.sh` runs every 5 minutes (`lifeos-gpu-watchdog.timer`, Linux only) and watches for two independent GPU failure signals on the gfx1151 iGPU:

- **GPU memory saturation** — reads AMDGPU sysfs and alerts above `LIFEOS_VRAM_ALERT_PCT` (default 80%). Dedicated VRAM (`mem_info_vram_*`) always counts. On a unified-memory APU (a KFD GPU node (`simd_count` above 0) that has CPU cores or `local_mem_size` 0; `LIFEOS_GPU_UNIFIED_MEMORY` overrides: 1/true/yes/on or 0/false/no/off, read from the environment, else from `.env`) the GPU also draws from system RAM through GTT (`mem_info_gtt_*`): used = VRAM used + GTT used, available = VRAM free + min(GTT free, `MemAvailable`), and the percentage is used / (used + available), so CPU workloads eating RAM raise it. A discrete GPU, or a device without GTT counters, is measured on VRAM alone; unreadable or implausible counters (used above total, above 2^62) and a missing `MemAvailable` on an APU skip the tick. After an APU reclaim the marker records the GiB in use, and the LLM restarts only once usage is below `LIFEOS_VRAM_RESTART_PCT` and that much plus `LIFEOS_VRAM_RESTORE_MARGIN_GB` (default 8) is available; an empty marker restores on the percentage alone. Guards against the 2026-05-28 incident where GPU memory exhaustion during model load locked up the GPU. `api/services/gpu_memory.py` applies the same rule to the embedding-phase check, capping the free GTT part by `MemAvailable` less the host RAM reserve (`EMBEDDING_RAM_THRESHOLD_MB`).
- **SDMA-queue exhaustion** — the iGPU has only 8 SDMA queues. Concurrent GPU embedders (e.g. the API server and a manual reindex both loading/encoding on GPU at once) can exhaust them with VRAM still healthy — VRAM% alone can't see this. Each tick scans the kernel log (`journalctl -k --since <last tick>`) for `No more SDMA queue to allocate`, the signature that preceded the 2026-07-10 host freeze, and alerts on it with its own cooldown (`LIFEOS_SDMA_ALERT_COOLDOWN_MIN`, defaults to the VRAM cooldown) so it can't spam independently of the VRAM alert.

- **GPU hang** — a ring that stops completing work (`ring gfx_0.0.0 timeout`) or a firmware scheduler that stops answering (`MES failed to respond`) makes the driver reset the GPU, which can lose VRAM and crash the desktop session. The alert gives the first hang line, how many resets followed, whether VRAM was lost, the process whose job hung, and every process holding a GPU context.

All three signals alert via Telegram and log to `logs/gpu-watchdog.log`. The SDMA alert names each process the driver refused a queue (its command line, or `(exited)` once it is gone) and lists every process holding a GPU context when the alert is sent (from `/sys/class/kfd/kfd/proc`), since each holds one queue for its whole life. See `api/services/embeddings.py`'s cross-process `flock` (settings `embedding_gpu_lock_*`) for the mitigation that serializes GPU embedding across processes to prevent SDMA exhaustion in the first place.

### GPU embedding lock

Every LifeOS process takes a cross-process `flock` on `data/gpu_embed.lock` (`api/services/embeddings.py`) around each GPU embedding call, so only one process uses the GPU queues at a time. Indexing and batch jobs (the nightly sync, `scripts/sync_vault_reindex.py`) wait up to `LIFEOS_EMBEDDING_GPU_LOCK_TIMEOUT` (300 s), then embed on CPU for the rest of that run. A search query's embedding waits only `LIFEOS_EMBEDDING_QUERY_GPU_LOCK_TIMEOUT` (5 s), then embeds that one query on CPU, so chat and search keep working while a reindex holds the lock. Every async request path runs searches in a worker thread, so a wait never blocks the API's event loop. `Encoding this query on CPU because the GPU embedding lock was not acquired in time` in `logs/server.log` means a batch job held the lock during a query; it is expected during the nightly sync and reindexes.

## Host routes and dependencies

Other devices reach this host through tailnet routes and depend on a few host processes. LifeOS declares them, applies them, verifies them, and repairs them, so a reboot cannot silently drop one.

**Declared routes.** LifeOS publishes itself on `https=443 path=/` (to `http://127.0.0.1:${LIFEOS_PORT:-8000}`). Any additional route lives in `config/tailscale-routes.local` (untracked; copy `config/tailscale-routes.example`). One route per line:

```
https=8443 path=/webhooks/example target=http://127.0.0.1:9000/webhooks/example
```

`scripts/setup-tailscale.sh` (run at boot by `lifeos-tailscale.service`, generated by `scripts/install-systemd-tailscale.sh`) applies each route with `tailscale serve --bg --https=<port> --set-path <path> <target>`, then checks `tailscale serve status --json` for every declared route. It never resets the serve config, so re-running is idempotent and routes it does not declare are left alone. A missing route after the apply makes it exit non-zero and name the route, which fails the unit visibly. An invalid line fails the run before anything is applied.

**Funnel is opt-in.** A route line may carry `funnel=on` to publish it to the public internet. Without `LIFEOS_TAILSCALE_ALLOW_FUNNEL=true` the line is applied privately and reported (removing the opt-in closes any existing exposure). `funnel=on` is never accepted on the LifeOS port (443), because Funnel is port-wide and would publish the LifeOS API. For the same reason a port is either all public or all private: a port declaring both is reported and none of its routes are applied.

**Infra watchdog.** `scripts/infra-watchdog.sh` runs every 5 minutes as the user unit `lifeos-infra-watchdog.timer` and appends one line per check to `logs/infra-watchdog.log`:

- Declared routes: re-applies any that are missing and alerts on Telegram if one is still missing.
- `LIFEOS_PEBBLE_HEALTH_URL` (unset skips the check): alerts after 3 consecutive failed health checks.
- `LIFEOS_EXPECT_OBSIDIAN_SYNC=true`: if no Obsidian process is running, relaunches it in the user session (`LIFEOS_OBSIDIAN_LAUNCH_CMD`, default `systemd-run --user --collect --unit=obsidian-session-<epoch> snap run obsidian`) and alerts only if it is still absent on the next run.
- Remote-provider model ids, hourly (`LIFEOS_MODEL_PROBE_INTERVAL_MIN`): see [Remote model availability](#remote-model-availability).
- `LIFEOS_MCP_FUNNEL_NODE=true`: brings the public MCP node's container up if it is missing or stopped, makes it publish exactly the public socket, and alerts if the node is logged out or cannot be restored. See [Connected Apps](mcp-connected-apps.md).

Each alert kind has its own cooldown (`LIFEOS_INFRA_ALERT_COOLDOWN_MIN`, default 360); stamps and counters live under `logs/`. The watchdog is a user unit because re-applying routes and relaunching Obsidian need the login user's session manager; `setup-systemd.sh` installs it into `~/.config/systemd/user/` and enables it through that user's manager.

**Lingering.** User timers only run at boot with nobody logged in if the user has lingering enabled. `setup-systemd.sh` runs `loginctl enable-linger <user>` and verifies `Linger=yes`; if it cannot, it prints a warning, leaves the timer disabled, and exits non-zero.

**Exposure is verified too.** Besides the proxy target, the check compares Funnel exposure with the declaration. A port found public that is declared private has Funnel turned off (`tailscale funnel --https=<port> off`, which also removes that port's handlers) and every declared route on the port re-applied privately and re-verified, and an alert is sent; a declared-public port found private is re-applied. A malformed route line is skipped and reported while LifeOS's own route and the valid lines are still applied.

**Add a route.** Add a line to `config/tailscale-routes.local`, then run `./scripts/setup-tailscale.sh` (or wait up to 5 minutes for the watchdog to apply it). Settings are in [Configuration — Host Routes and Dependencies](configuration.md#host-routes-and-dependencies).

## Remote model availability

A remote provider can retire a model id at any time, after which every call configured with it fails. `scripts/check_remote_models.py` sends each configured id one tiny completion on the remote provider (`LIFEOS_REMOTE_LLM_URL`, with `LIFEOS_REMOTE_LLM_API_KEY`). It probes:

- `LIFEOS_REMOTE_LLM_MODEL` and every `LIFEOS_REMOTE_LLM_MODEL_OPTIONS` entry;
- every `accounts/<account>/models/<name>` id found in the files named by `LIFEOS_MODEL_PROBE_SOURCES` — a local path, or `host:path` read over ssh — so agents outside LifeOS that use the same provider (a Hermes config, another machine's `.env`) are covered without listing their models twice.

The infra watchdog runs it hourly and forwards each problem to Telegram under its own cooldown. A retired model (404) or a rejected key (401/403) alerts on the first run, naming where the id is configured; a timeout or other error, and a source that cannot be read, alert after 3 runs in a row. Run it by hand with `--verbose` to see every id's result:

```bash
~/.venvs/lifeos/bin/python scripts/check_remote_models.py --verbose
```

When a model is retired, change every place the alert names to a served id, then rerun the script.

**Watching for new releases.** Set `LIFEOS_MODEL_WATCH` to comma-separated regexes (for example `deepseek`) and the same run also lists the provider's models (`GET <base>/v1/models`). The first run with a pattern records the ids it already matches without alerting; an id that appears after that is alerted once, naming the pattern. Nothing switches to the new id by itself. The known ids live under `watch` in `model-probe.json`; removing a pattern drops them, and adding it back starts a fresh baseline. A model list that cannot be fetched alerts after 3 runs in a row.

## Alerting Severities

| Severity | When Sent | Examples |
|----------|-----------|----------|
| **CRITICAL** | Immediately (rate-limited) | ChromaDB down, embedding model failed, vault inaccessible |
| **WARNING** | Batched nightly (7 AM ET) | LLM API errors, backup failed, >5 degradation events |
| **INFO** | Log only | Telegram retry, config defaults used |

Set `LIFEOS_ALERT_EMAIL` in `.env` for alerts. Telegram backup via `telegram_bot_token` + `telegram_chat_id`.

Services are tracked on-use, not by polling. Degradation events (fallback usage) are collected and reported in the nightly health check if there are 5+ in 24 hours.

### Bot-notices log

Every notice the primary Telegram bot sends on its own is also appended to a local log, so a watcher outside LifeOS can act on what the bot told the operator. The log is JSON Lines at `~/.local/state/bot-notices/notices.jsonl` (`BOT_NOTICE_LOG` overrides the path; the directory is created on first write), one object per message:

```json
{"ts": "2026-01-01T09:00:00Z", "bot": "lifeos", "source": "LifeOS/server-watchdog", "text": "⚠️ LifeOS API not responding"}
```

- **What counts:** sends through `send_message`, `send_message_async` and `send_message_capture_ids` in `api/services/telegram.py` from the primary bot (agent worker, scheduler and reminders, alerts, sync reports), and the Telegram sends in `network-watchdog.sh`, `server-watchdog.sh`, `infra-watchdog.sh`, `gpu-watchdog.sh`, `auto-deploy.sh`, `run_sync_wrapper.sh`, `apple_data_agent.sh` and `auto-update-macos.sh`. Shell senders URL-encode the message, so Telegram receives it whole. `source` is `LifeOS/<module>` for Python senders (the module that asked for the send, past relays like `send_alert`) and `LifeOS/<script>` for shell senders.
- **What doesn't:** replies sent while a listener handles an incoming message, and anything from the persona bots.
- **Mac senders:** `apple_data_agent.sh` and `auto-update-macos.sh` run on a Mac, while the log is read on the Linux host. Set `BOT_NOTICE_REMOTE_HOST` in that Mac's `.env` to the Linux host's ssh name, and the line is appended there over ssh with `flock(1)`, bounded at 15 seconds; when the host is unreachable, that notice isn't logged. `BOT_NOTICE_LOG`, when set, wins over the remote host.
- **Writing:** `api/services/bot_notices.py` appends one whole line under an exclusive `flock` (waited on for at most a second), after the send, whether or not it succeeded. It is stdlib-only; shell senders pipe the text to it with the system `python3`. A failed write never fails the send. The root network watchdog runs it as the checkout's owner through `runuser`, never as root. Tokens and chat ids are never written.

---

## Auto-Deploy (self-hosted redeploy on push to main)

When you push to `main` from another machine, the self-hosted host can pull and redeploy itself instead of you doing it by hand. This is the `lifeos-autodeploy.timer` — a polling systemd timer, off by default.

**How it works:** every 10 minutes `scripts/auto-deploy.sh` runs `git fetch`; if `origin/main` advanced, it fast-forward pulls and restarts the currently-active code services (`lifeos-api`, and if running, `lifeos-agent-worker` / `lifeos-mcp-http`). Docs/tests/frontend-only changes pull without a restart. If `requirements.txt` changed it `pip install`s first. It runs as the repo owner (git pull uses the user's SSH key; restarts use the passwordless sudoers rule). A failed `git fetch` is retried after 15 and 45 seconds within the run (`LIFEOS_AUTODEPLOY_FETCH_RETRY_DELAYS`), since a WiFi or DNS blip usually clears that fast. A run whose retries all fail is counted in `~/.lifeos/autodeploy-fetch-failures`, and only the third failing run in a row (about half an hour) alerts, once; the next successful fetch clears the count.

Pull-based on purpose: it needs no inbound network, so it works on a WiFi-only host and just catches up on the next tick after any outage. Latency is up to the poll interval (~10 min).

**Guards** (any tripped → the run changes nothing): must be on `main`, working tree must be clean (never clobbers local edits on the host), and the pull is `--ff-only` (a diverged `main` alerts instead of resetting).

**Enable it:**

```bash
# in .env
LIFEOS_AUTODEPLOY_ENABLED=true
LIFEOS_AUTODEPLOY_NOTIFY=failure   # failure (default) | always | never

sudo ./scripts/setup-systemd.sh    # installs + enables the timer
systemctl list-timers lifeos-autodeploy.timer
```

**Watch it:** `tail -f logs/auto-deploy.log`. Failures (fetch, diverged pull, pip, restart, or `/health` not recovering post-deploy) send a Telegram alert. `lifeos-api` restarts first, and the other stale units (MCP HTTP, agent worker) restart only after it is healthy, so they start against a listening API; if it never becomes healthy they still restart, then the alarm fires. After restarting `lifeos-api` the deploy polls `/health` until it answers, for up to 300 s (`LIFEOS_DEPLOY_HEALTH_TIMEOUT_S`), so a slow start under heavy load does not alert. It gives up early, and says why, if the unit enters `failed` or systemd restarts it (restart count or main PID changes). The alert and the success message both include the seconds waited.

For a deployment result that must be consumed as running-process evidence, use
`./scripts/server.sh verify-runtime-evidence` after the restart wrapper has
written its machine-produced record. The result binds the expected full commit
to the API's startup identity and, when selected, the worker's startup and
heartbeat identity; it also requires healthy scoped checks, distinct before and
after process identities, and a rollback reference from the recorded prior
running revision. `restart-worker-detached` writes
`restart-lifeos-agent-worker.json` only after it observes a new worker identity
and an active unit. The watcher is submitted independently before the restart
request: systemd uses its own transient unit, while macOS uses an independent
`launchctl submit` job and clean `unload`/`load` of the worker plist (never
`systemctl` or `launchctl kickstart`). Identity records and restart records are
private local files under `~/.cache/lifeos/runtime-identities/`.
`verify-runtime-evidence` binds source root and expected revision to the
wrapper's checkout HEAD; duplicate attempts to override either binding are
rejected. `verify-deployed` checks checkout HEAD only and does not establish
what a running process loaded.

**Caveat:** it deploys whatever lands on `main` *without* re-running the test suite — safe only because merged `main` is expected to be green. It does not gate on tests by design (running the suite would take the API down and thrash the shared server).

**Drift detection:** on every tick (pull or no pull), each active service's start time is compared against two independent signals: the newest mtime among tracked source files, and `.env`'s own mtime (a config-only edit — a rotated token, a new backend flag — needs a restart too, even with no code change). A unit whose start time predates either signal is restarted. Per-unit, per-signal "applied" markers under `data/` remember the exact `.env` mtime value each unit was last restarted for, so a **future-dated** mtime (clock skew, `rsync -t`, a bad manual `touch`) can only trigger one restart, never an infinite loop — and a manual `sudo systemctl restart <unit>` after an operator edits `.env` directly is still correctly recognized as "already current" on the next tick, since the check requires both signals (start time *and* marker mismatch), not the marker alone.

**Sync-in-progress lock:** the vault index job holds the same lock shared, so a restart also waits for a running job. A deploy that finds the lock held (or `lifeos-sync.service` active) logs what holds it, the vault index job or a sync, and touches `~/.lifeos/deploy-pending` only if a deploy is due (a clean `main` with `origin/main` ahead, or a stale active service), removing it otherwise; the job starts no run while that file is under 30 minutes old and ends a running one between notes, so the deploy's next tick gets the lock. The deploy also removes the file once it holds the lock. Never restarts a service while the nightly sync is running (a mid-sync restart can OOM-freeze the host). A systemd-launched sync is detected via `lifeos-sync.service`'s own `ActiveState`; a manually-launched one via a kernel-held advisory lock (`flock`) that `scripts/run_all_syncs.py` holds (shared mode) for its entire run and `auto-deploy.sh` takes exclusively around its whole restart section — not just a point-in-time check, closing the race where a sync could start in the gap between checking and restarting. The lock path is **host-wide** (`$HOME/.lifeos/sync.lock`, fixed — not configurable via `.env`, since `run_all_syncs.py` and the deploy scripts would otherwise resolve an override differently and silently lock two different files), not tied to any one git checkout: this repo is routinely worked in multiple worktrees, each with its own `data/` directory, so a sync launched from one worktree must still be visible to a deploy running from a different one.

---

## Auto-Deploy on macOS (self-hosted redeploy)

The macOS analog of the section above, for a launchd-managed API service: `scripts/auto-update-macos.sh`, same opt-in flag (`LIFEOS_AUTODEPLOY_ENABLED`), same drift signals (code mtime, `.env` mtime with the same future-mtime-safe applied-marker logic), and the same host-wide sync lock (shared with the Linux side and with `run_all_syncs.py` — a sync launched on either platform is visible to a deploy check on either). It is **not** installed as a timer by any script in this repo; an operator who wants it to run periodically adds their own cron entry.

**Why this exists as a separate script, not a shared one:** launchd has no equivalent of systemd's `ActiveEnterTimestamp`, so drift detection reads the running API process's actual start time from the OS (`ps -o lstart=`) instead of a self-tracked marker — accurate from the very first run, with no bootstrap gap. The restart sequence itself is the one a real field deployment converged on after taking the API down twice in one night:

1. **Unload, then poll for the previous process to actually be gone** before loading the next one — `launchctl unload` returns once it has *asked* the process to exit, not once it has; starting immediately after let the new process's `bind()` collide with the old one still tearing down. The pid polled is the one captured *before* `unload` runs, not re-derived from `launchctl list` afterward (which can report empty the instant `unload` is called, well before the process is actually gone).
2. **Retry the start once** on a transient-looking `launchctl load` failure (a bare I/O-type error has been observed to be transient here).
3. **Poll `/health` with a timeout scaled to the on-disk vault size**, not a fixed short window — a larger vault takes longer to embed/reindex on boot.
4. **One more full restart cycle** if `/health` still isn't up, then alert a human (Telegram) and stop — never restart indefinitely, never silently stay down.

Never uses `launchctl kickstart` — see the kickstart-avoidance guidance under Apple Data Agent above; the same wedging risk applies here.

---

## Shared Credentials Across Tools

LifeOS sometimes shares a paid provider account with another tool running on the
same box (e.g. `LIFEOS_REMOTE_LLM_API_KEY` in `config/settings.py` — a vendor-neutral
credential for whichever OpenAI-compatible remote provider is configured).
When another local tool authenticates to that *same* provider account, the two
tools end up with two independent copies of one secret: two rotation targets,
and two places that silently drift when only one gets updated.

**This is never solved with a config-sharing mechanism between the two codebases** —
LifeOS reading the other tool's config file (or vice versa) creates exactly the
kind of cross-repo coupling and stale-snapshot risk this section exists to avoid
(see the model readout below for what that failure mode looks like in practice).
Instead: store the literal secret in exactly **one** file, outside either tool's
own config tree (e.g. `~/.credentials/<provider>.env`, mode 600), and have each
tool's own config *reference* that file rather than embed the value:

- If a tool's env-loading already supports `${VAR}` expansion against the
  process environment (LifeOS's own `.env` does, via `python-dotenv`/
  `pydantic-settings` — confirmed: `dotenv_values()` resolves `${OTHER_VAR}`
  against anything already in `os.environ` when it parses a file), export the
  one shared variable into the environment ahead of that tool's own env-file
  load (e.g. a systemd `EnvironmentFile=` pointed at the shared file), then
  have each tool's own `.env` set its own variable name to `${THE_SHARED_VAR}`.
- If a tool's env-loading is a plain line-by-line reader with no expansion
  support, this trick doesn't work for it — check before relying on it. The
  fallback for such a tool is whatever file-reference mechanism its own config
  format supports (an `api_key_file`-style setting, systemd's own
  `EnvironmentFile=`, etc.); embedding the literal value is what this section
  is trying to eliminate.

Either way, each tool keeps its own variable name — there's no requirement (or
benefit) to renaming across tools, only to stop duplicating the value.

## Model Readout

`GET /health/full` includes a `models` key reporting, per chat surface, which
model is **actually serving it right now** — `api/services/model_readout.py`.
This exists because a configured value and a live value can silently diverge
(a local LLM server restarted against a different model than its own config
still names; an external tool's config snapshot going stale relative to its
running process). The readout never re-reads a config file to answer "what's
live" — each surface uses whichever live signal actually exists for it:

- **LifeOS native picker:** in-memory settings for the Anthropic backend
  (that setting IS the live value — nothing else can run a different
  Anthropic model out from under it), or a live `/v1/models` probe against
  the local backend's llama-server.
- **Hermes chat:** observed from the last real turn's own `usage` event,
  not probed. `LIFEOS_HERMES_BACKEND_URL` points at LifeOS's own adapter in
  front of the Hermes gateway, which has no capability endpoint to probe —
  and even a live probe against the gateway itself would answer "what
  could serve a turn," not "what did," since the adapter can pick a
  different model per turn. Reports `"unknown"` until this process has
  relayed at least one Hermes chat turn.
- **Hermes Telegram:** Hermes's Telegram bot talks to the gateway directly,
  bypassing LifeOS by design (its independence from LifeOS uptime is a
  property worth keeping — see client-surfaces.md), so LifeOS has no
  channel to observe or probe it at all. Reports `"not_observable"` — a
  status distinct from `"unknown"` (an attempt that failed) — and is never
  assumed to match Hermes chat's observed value, since the two can
  genuinely be answered by different models per turn.

A surface that can't be confirmed reports `"status": "unknown"` (or
`"not_observable"` where there's no attempt to make) — never the configured
value dressed up as confirmed-live.

---

## Related Documents

- [AGENTS.md](../../AGENTS.md) — Agent-facing project reference (points here for operational detail)
- [ADR-022: macOS FDA Inheritance and Safe Service Restart](../adr/022-macos-fda-inheritance-and-restart.md) — Design rationale for the `run`-not-`exec` and restart guidance in the FDA section above
- [ADR-010: Apple Data Agent](../adr/010-apple-data-agent.md) — The `.app` wrapper design; amended by ADR-022
- [Apple Health Import](apple-health.md) — Health/Fitness data import specifics
- [Observability — Technical](../specs/technical/observability.md) — Perf tracing and monitoring design
- [Data & Sync](../specs/technical/data-and-sync.md) — Nightly sync pipeline phases
- [Troubleshooting](troubleshooting.md) — General operational troubleshooting
- [Scripts Reference](scripts.md) — `auto-deploy.sh` / `auto-update-macos.sh` / `setup-launchd.sh` usage and flags
- [Human Queue](human-queue.md) — Auto-filed `monarch-reauth` card on an expired/missing session
- [Agent Worker Setup](agent-worker-setup.md#card-assignment-running-a-card-on-another-machine) — Remote-host card assignment over ssh, and why it can't reach Apple-data tasks (the FDA limitation this doc's section above documents)
