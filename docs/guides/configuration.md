# Configuration Guide

**Status:** Complete
**Last Updated:** 2026-11-25
**Audience:** Operators

**This is the single authoritative reference for every `LIFEOS_*` environment variable and the third-party service variables (`ANTHROPIC_API_KEY`, `OLLAMA_*`, `SLACK_*`, `TELEGRAM_*`, `MONARCH_*`) that LifeOS reads.** Other guides reference this file rather than restating defaults — when documentation conflicts, this file wins (and `config/settings.py` wins over both, since the code is the source of truth).

Each section corresponds roughly to a section in [`config/settings.py`](../../config/settings.py). Pydantic Settings reads these from `.env` at startup; changes require a server restart (`./scripts/server.sh restart` or `sudo systemctl restart lifeos-api`).

## Required

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_VAULT_PATH` | path | — | Absolute or `~`-prefixed path to your Obsidian vault. Every sync, every search, and every chat reads from here. |

## Server

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_HOST` | str | `0.0.0.0` | API server bind address. Keep `0.0.0.0` for Tailscale access; `127.0.0.1` to restrict to localhost only. |
| `LIFEOS_PORT` | int | `8000` | API server port. |
| `LIFEOS_SLOW_REQUEST_MS` | int | `500` | Threshold (ms) above which `RouteTimingMiddleware` logs one WARNING for a request and counts it toward `slow_count` in `GET /api/perf/routes`. See [Observability](../specs/technical/observability.md#route-timing). |
| `LIFEOS_SERVER_HOSTNAME` | str | — | Hostname of the one machine designated to run the LifeOS API server (e.g. `<your-host>`, matching `hostname`/`socket.gethostname()` there). Empty (default) disables the guard so a fresh clone is never blocked. When set, `api/main.py` and `scripts/server.sh` refuse to start on any other machine — other machines should point at the designated host via `LIFEOS_API_URL` instead of running their own server. |
| `LIFEOS_CHROMA_URL` | str | `http://localhost:8001` | ChromaDB server endpoint the API connects to. |
| `LIFEOS_CHROMA_PATH` | path | `./data/chromadb` | Where ChromaDB persists its data. |
| `LIFEOS_CODE_DIR` | path | `~/Code` | Parent directory containing LifeOS and (optionally) other projects. Used by `/claude` orchestrator path resolution. |
| `LIFEOS_BACKUP_PATH` | path | `./data/backups` | Where backup archives are written. |
| `LIFEOS_BACKUP_KEEP` | int | `2` | Nightly snapshots retained per database. Older ones are pruned only after a fully successful sync whose newest snapshot passes an integrity check, so repeated failures cannot rotate away the last good copy. |
| `TAILNET_HTTPS_URL` | str | — | Your machine's Tailscale HTTPS URL (no port), e.g. `https://<your-machine>.<tailnet>.ts.net`. Used by `scripts/setup-tailscale.sh` status output, and returned as `secure_url` by `GET /api/chat/config` so `/chat` can offer a one-tap link here when the mic is blocked by an insecure context. **Open `/chat` on this URL for voice** — the mic requires HTTPS. |
| `LIFEOS_API_TRUSTED_ORIGINS` | str | — | Comma-separated browser origins (`scheme://host[:port]`) allowed to make state-changing API requests, beyond loopback, the `TAILNET_HTTPS_URL` host (any port) and the CORS origins. A browser request the browser marks cross-site, or whose `Origin` is not one of these, is refused with `403`. Clients that are not browsers are unaffected. Add an origin here only for a page served elsewhere that calls this API. |
| `LIFEOS_VOICE_GATEWAY_URL` | str | `http://127.0.0.1:9788` | whisper-relay base URL; LifeOS reverse-proxies `/api/voice/*` here (ADR-016). |
| `LIFEOS_VOICE_ENDPOINT_SILENCE_MS` | int | `1600` | Trailing silence (ms) after speech in auto-mode voice recording before a candidate turn-endpoint check runs. Client-side timing only, read via `GET /api/chat/config`. |
| `LIFEOS_VOICE_ENDPOINT_HARD_CAP_MS` | int | `3000` | Continuous silence (ms) in auto-mode voice recording that finalizes the turn regardless of the completeness check. Client-side timing only. |
| `LIFEOS_VOICE_IDLE_TIMEOUT_MS` | int | `10000` | Silence (ms) with no speech detected at all in auto-mode voice recording before the dock stops listening. Client-side timing only. |
| `LIFEOS_VOICE_ENDPOINT_SEMANTIC` | bool | `false` | Reserved for an optional LLM completeness classifier for ambiguous turn endings. The heuristic governs every completeness decision, so this flag has no effect. |
| `LIFEOS_CHAT_DEFAULT_VOICE` | bool | `false` | Make voice the default `/chat` input mode. A `?mode=` URL parameter or a stored preference takes precedence. |
| `LIFEOS_AGENT_BACKEND_URL` | str | *(empty)* | Agent text backend base URL. LifeOS proxies it at `/api/agent/ask/stream`, adding a bearer server-side. Empty disables the `/chat` Agent option entirely. Deliberately absent from `.env.example` — see [voice-setup.md](voice-setup.md#optional-agent-and-hermes-text-backends). |
| `LIFEOS_AGENT_BACKEND_TOKEN` | str | *(empty)* | Optional bearer token for the Agent text backend, added server-side (never exposed to the browser). |
| `LIFEOS_HERMES_BACKEND_URL` | str | *(empty)* | Hermes text backend base URL, proxied the same way at `/api/hermes/ask/stream`. Empty disables the `/chat` Hermes option; with no stored backend preference, `/chat` defaults to Hermes when it's configured and reachable, else LifeOS. Deliberately absent from `.env.example`. |
| `LIFEOS_HERMES_BACKEND_TOKEN` | str | *(empty)* | Optional bearer token for the Hermes text backend, added server-side. |
| `LIFEOS_HERMES_TASK_QUESTIONS` | bool | `false` | Delivers a Hermes-assigned task's clarification questions to the Hermes Telegram DM instead of the primary bot. Depends on Hermes's own Telegram plugin forwarding a threaded reply to `POST /api/hermes/deposit-answer`; without that return path a question sent there has no way back. Progress and terminal notices use the Hermes channel regardless of this flag. |
| `LIFEOS_DETACHED_TURN_TIMEOUT_SECONDS` | float | `300.0` | How long a chat turn (native or Hermes-relayed) may keep running after its client disconnects before it's cancelled. The clock starts at disconnect, not at turn start, so a turn that stays watched is never affected by it. Matches the proxy's own upstream read timeout (`api/routes/_proxy.py`'s `TIMEOUT`), so a detached turn isn't cut off any earlier than a connected one already tolerates. |

**Tailscale Serve (phone /chat + voice):** run once after install, then enable the user unit so it survives reboot:

```bash
./scripts/install-systemd-tailscale.sh
systemctl --user enable --now lifeos-tailscale.service
# Disable whisper-relay claiming :443 if you still have it:
systemctl --user disable --now whisper-relay-tailscale.service
```

This binds Tailscale **HTTPS :443 → LifeOS :8000**. whisper-relay stays on localhost; voice calls go through LifeOS same-origin.

## Auto-Deploy

Optional pull-based deploy loop: `lifeos-autodeploy.timer` polls `origin/main` every 10 minutes and, when it advances, fast-forward pulls and restarts the code services that changed. Guarded — it only acts on the `main` branch, with a clean working tree, and only `--ff-only`. Off by default so a fresh clone never silently pulls and restarts. Run `sudo ./scripts/setup-systemd.sh` after changing these. Read by `scripts/auto-deploy.sh` and `setup-systemd.sh` (not Pydantic Settings).

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_AUTODEPLOY_ENABLED` | bool | `false` | Enable the `lifeos-autodeploy.timer`. |
| `LIFEOS_AUTODEPLOY_NOTIFY` | str | `failure` | Telegram notifications from auto-deploy: `failure` (default), `always`, or `never`. |

## LLM Backend — Synthesis and Orchestration

Governs chat synthesis, intent classification, and agentic orchestration. The toggle decision is recorded in [ADR-009](../adr/009-llm-backend-toggle.md), extended to a third value by [ADR-024](../adr/024-remote-llm-backend.md).

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_LLM_BACKEND` | str | `anthropic` | `anthropic` (Claude API), `local` (llama-server on `LIFEOS_LOCAL_LLM_URL`), or `remote` (the configured paid provider below, as the standing default rather than a per-turn pick — see ADR-024). `anthropic` with no `ANTHROPIC_API_KEY`, or `remote` without the provider fully configured, fails fast with a named error rather than silently falling back. |
| `LIFEOS_ANTHROPIC_MODEL` | str | `haiku` | **Base** Claude model for chat orchestration when `LIFEOS_LLM_BACKEND=anthropic` — a family name or a pinned model id (see [Claude model names](#claude-model-names)). Per-query escalation can override it for a turn (see below). |
| `LIFEOS_ANTHROPIC_SPECIALIST_MODEL` | str | `sonnet` | Model for specialist calls (relationship insights, fact extraction, tone analysis) — independent of the orchestrator model above. A family name or a pinned model id. |
| `LIFEOS_ANTHROPIC_MODELS_TTL_SECONDS` | int | `86400` | How long the Anthropic models list behind family-name resolution is cached before it is fetched again. |
| `LIFEOS_AGENT_ESCALATION_MODEL` | str | — (off) | Switches per-query escalation **on**; empty disables it. Anthropic backend only. Despite the name, it does not name the rung an automatic escalation climbs to — that is limited to non-API engines (see below). A model named here is still what "escalate to opus"-style *user-directed* escalation resolves against. |
| `LIFEOS_AGENT_ESCALATION_LADDER` | str | `claude_code,codex` | Comma-separated rungs climbed on each successive refusal+pushback. Rungs must cost nothing per token: `claude_code`, `codex` (subscription CLIs) or `local` (on-box Gemma). Anthropic model ids are accepted but **dropped from the climb** with a log line — LifeOS never puts a turn on the API unless you ask. Override e.g. `local,claude_code,codex`. |
| `ANTHROPIC_API_KEY` | str | — | Required when `LIFEOS_LLM_BACKEND=anthropic`. Also the preferred client for specialized calls (relationship insights, fact extraction, tone analysis — [ADR-025](../adr/025-specialist-call-fallback.md)) regardless of `LIFEOS_LLM_BACKEND`; when unset, those calls fall back to the local llama-server if reachable, else the remote provider below, instead of silently producing nothing. Web search has no local equivalent and is unaffected — see below. |
| `LIFEOS_LOCAL_LLM_URL` | str | `http://localhost:8080` | Local llama-server endpoint. |
| `LIFEOS_LOCAL_LLM_TIMEOUT` | int | `90` | Local LLM HTTP request timeout, seconds. |
| `LIFEOS_LLM_MODEL` | str | — | Optional override for the GGUF model the `lifeos-llm` systemd unit loads. When unset, the unit uses its bundled `-hf` default; when set, the setup script substitutes a `-m`/`--mmproj` form. |
| `LIFEOS_LOCAL_LLM_AUTOSTART` | bool | `false` | When `true`, the API service brings up `lifeos-llm` on its `Wants=` chain. Default `false` so a missing local model doesn't break the API. |
| `LIFEOS_LLM_CONTEXT_SIZE` | int | `32768` | llama-server context size in tokens (`-c`), written into `lifeos-llm.service` by `setup-systemd.sh`. Raise it for agents that need a longer window (Hermes asks for at least 65536 for tool use); each doubling grows the KV cache, so check VRAM headroom first. Rerun `sudo ./scripts/setup-systemd.sh` from the repo root, then restart `lifeos-llm`, to apply. |
| `LIFEOS_LLM_CACHE_RAM_MIB` | int | `1024` | Cap in MiB on llama-server's prompt cache (`--cache-ram`), which lives in system RAM. Each cached prompt also holds its context checkpoint, a few hundred MiB for a typical prompt, and a cache hit only saves re-reading part of a prompt, so a small cap costs speed on a miss, not answer quality. `0` disables it. Applied by `setup-systemd.sh` like the context size. |
| `LIFEOS_LLM_CTX_CHECKPOINTS` | int | `4` | Context checkpoints llama-server keeps per slot (`--ctx-checkpoints`), in system RAM. A checkpoint's size grows with its prompt's length, so a long agent session can hold several GB per checkpoint; checkpoints only spare re-processing when a prompt diverges from what the slot holds. Applied by `setup-systemd.sh` like the context size. |

### Claude model names

Every Claude model setting (`LIFEOS_ANTHROPIC_MODEL`, `LIFEOS_ANTHROPIC_SPECIALIST_MODEL`, `LIFEOS_AGENT_PREFLIGHT_MODEL`, `LIFEOS_AGENT_MANAGED_MODEL`, `LIFEOS_AGENT_ESCALATION_MODEL`) takes either a **family name** — `haiku`, `sonnet` or `opus` — or a **full model id**. The `#cloud-haiku` / `#cloud-sonnet` task tags and the "escalate to opus"-style tier words name families too.

- A family name resolves, at request time, to the newest model in that family on Anthropic's models list (an undated alias such as `claude-sonnet-5-5` is preferred over a dated snapshot of the same version). A new Haiku, Sonnet or Opus release is picked up with no configuration change. Fable, Mythos and other models are never chosen by family resolution.
- The models list is cached on disk (`data/claude_models.json`, shared by every LifeOS process) for `LIFEOS_ANTHROPIC_MODELS_TTL_SECONDS`. A request never waits on the list: when it is stale, one background refresh runs and requests keep using the cached list until it lands. If a refresh fails, the last good list keeps serving; with no list at all (no `ANTHROPIC_API_KEY`, or no successful fetch yet), families resolve to a built-in table of the latest known model per family.
- A full model id (e.g. `claude-sonnet-4-6`) pins that exact model, so an operator can hold a version back. Pin undated ids, never dated snapshots (`claude-*-20YYMMDD`): snapshots retire and return 404.
- Usage and cost records carry the resolved model id. A model id missing from the price table but in the Haiku, Sonnet or Opus family is priced at that family's newest known rate.

**When to change `LIFEOS_LLM_BACKEND`:** the default (`anthropic`) is right for operators without a high-VRAM GPU. Switch to `local` if you have a workstation that can run `llama-server` and want zero marginal cost / no data transit to Anthropic.

### OpenAI-compatible Remote Provider

A paid OpenAI-compatible endpoint — e.g. Fireworks running DeepSeek or Qwen. Reachable two ways: an explicit per-turn model pick from the chat model picker (`model_override="remote"`), or as the process-wide default via `LIFEOS_LLM_BACKEND=remote` above. Never a rung the escalation ladder can reach on its own (ADR-018), regardless of which of those two ways selects it — it only ever runs when named explicitly, by an operator or by a user's per-turn pick. Also what the agent worker's local route can fall back to when the local llama-server is unreachable — see [agent-worker.md § Local executor](../specs/technical/agent-worker.md#local-executor-gemma-path).

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_REMOTE_LLM_URL` | str | *(empty)* | Base URL of the provider (e.g. `https://api.fireworks.ai/inference/v1`). Empty disables the provider entirely — hidden from the chat model picker, and `model_override="remote"` is ignored. |
| `LIFEOS_REMOTE_LLM_MODEL` | str | *(empty)* | Model id to send in the request body. |
| `LIFEOS_REMOTE_LLM_API_KEY` | str | *(empty)* | Bearer token for the provider. |
| `LIFEOS_REMOTE_LLM_LABEL` | str | `Remote` | Display label for the chat model picker option. |
| `LIFEOS_REMOTE_LLM_TIMEOUT` | int | `90` | Request timeout, seconds. |
| `LIFEOS_REMOTE_LLM_INPUT_PRICE_PER_MTOK` | float | — (unset) | USD per million input tokens. Unset (distinct from `0.0`) means the rate isn't known — a turn on this provider records as unpriced rather than a guessed cost. |
| `LIFEOS_REMOTE_LLM_OUTPUT_PRICE_PER_MTOK` | float | — (unset) | USD per million output tokens. Same unset/`0.0` distinction as the input rate. |
| `LIFEOS_REMOTE_LLM_MODEL_OPTIONS` | str (comma-separated) | *(empty)* | Additional model ids the provider can serve, beyond `LIFEOS_REMOTE_LLM_MODEL`. Offered as choices on the board's `cloud` assignee's model picker (`GET /api/agents/models`'s `remote` engine list). |
| `LIFEOS_MODEL_PROBE_SOURCES` | str (comma-separated) | *(empty)* | Extra files the hourly remote-model probe scans for provider model ids (Fireworks `accounts/<account>/models/<name>` form): a local path, or `host:path` read over ssh. `LIFEOS_REMOTE_LLM_MODEL` and `LIFEOS_REMOTE_LLM_MODEL_OPTIONS` are always probed. See [Operations — Remote model availability](operations.md#remote-model-availability). |
| `LIFEOS_MODEL_WATCH` | str (comma-separated) | *(empty)* | Regexes the hourly remote-model probe matches against the provider's model list. The first run records the matching ids; each id that appears later is alerted once on Telegram, so a new release is noticed. Empty disables the watch. See [Operations — Remote model availability](operations.md#remote-model-availability). |

All three of URL, model, and API key must be set for the provider to be considered configured; pricing is independent and can be added later without affecting whether turns run.

### Routing Target and Reasoning Control

Query routing, conversation titling, agent-activity summaries, and person-fact filtering never use the Claude API, regardless of `LIFEOS_LLM_BACKEND` — these are cheap, auxiliary, non-user-facing calls that shouldn't carry API cost. The local llama-server (`_get_local_routing_client`) is the preferred target; when it's unreachable, these calls fall back to the configured remote provider (below) instead of silently doing nothing, still never to Anthropic. These settings let the local routing target — and whether it's asked to reason — be configured independently of the main local LLM used for chat synthesis.

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_LOCAL_ROUTING_LLM_URL` | str | — (falls back to `LIFEOS_LOCAL_LLM_URL`) | Dedicated llama-server endpoint for routing/validation calls. `llama-server` serves one model per process and ignores the request's `model` field, so this URL — pointing at a second `llama-server` with a different model loaded — is the actual mechanism for giving routing a distinct model from chat synthesis. Set only once that second server is actually running. |
| `LIFEOS_ROUTER_ENABLE_THINKING` | bool | `true` | Whether `query_router`'s LLM routing call requests reasoning from the local model. Measured on the live host: 23-32s/call with thinking on vs. 2-9s with it off, with substantively identical routing decisions. Left `true` (unchanged behaviour) pending a broader correctness A/B — flipping to `false` is a one-line default change once confirmed. |

`LocalLLMClient.create`/`acreate`/`astream` (and the `generate_text`/`generate_json` routing helpers) also accept per-request `enable_thinking` (bool) and `reasoning_effort` (str) keyword arguments, sent as `chat_template_kwargs: {"enable_thinking": ...}` and `reasoning_effort` on the request body. Leaving both unset adds no new keys to the request — existing callers are unaffected.

### Document Summarization Target

The indexer's document-summary generation (`api/services/summarizer.py`) talks to an OpenAI-compatible endpoint directly, independent of `LIFEOS_LLM_BACKEND` and the routing target above. `llama-server` ignores the request's `model` field (one model per process); Ollama does not and rejects a request naming a model it isn't serving — this pair exists so an Ollama-only host (no `llama-server`) can still get document summaries.

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_SUMMARIZER_LLM_URL` | str | — (falls back to `LIFEOS_LOCAL_LLM_URL`) | Dedicated endpoint for summarization requests. Point it at an Ollama server (e.g. `http://localhost:11434`) on a host with no `llama-server`. |
| `LIFEOS_SUMMARIZER_MODEL` | str | `local` | Model name sent in the summarization request body. The default is a placeholder `llama-server` ignores; an Ollama endpoint requires a real tag (e.g. `qwen2.5:3b-instruct`). Also backs the chat-answer synthesizer's usage-event `model` label (`api/services/synthesizer.py`) — a cosmetic reuse for consistency, not a second wire-protocol call site. |

## Embedding & Search

Encoder model selection and search-pipeline knobs. Decision recorded in [ADR-012](../adr/012-embedding-pipeline.md).

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_EMBEDDING_MODEL` | str | `mixedbread-ai/mxbai-embed-large-v1` | Sentence-transformers encoder (1024-dim, ~335M params — the fresh-clone default). Changing this requires reindexing the ChromaDB collection (dimension changes). |
| `LIFEOS_EMBEDDING_CACHE` | path | — | Embedding cache directory (empty = HuggingFace default `~/.cache/huggingface`). |
| `LIFEOS_RERANKER_MODEL` | str | `cross-encoder/ms-marco-MiniLM-L-6-v2` | Cross-encoder for the rerank stage. |
| `LIFEOS_RERANKER_ENABLED` | bool | `true` | Disable to skip the rerank pass (faster, lower precision). |
| `LIFEOS_SEARCH_FACET_BOOST` | float | `1.2` | Score multiplier applied to search results that match the facets a request passes with `boost=True`. Raise it to favor facet matches more strongly; `1.0` leaves scores unchanged. |
| `LIFEOS_EMBEDDING_MEMORY_THRESHOLD_MB` | int | `28000` | Minimum free GPU memory for embedding work. Below it the nightly sync stops the LLM before its embedding sources, and the vault index job exits without indexing. Read directly from the environment by `api/services/gpu_memory.py` (not a Pydantic Setting). |
| `LIFEOS_VAULT_INDEX_MAX_FILES` | int | `200` | Most changed notes one run of the vault index job indexes. The rest wait for later runs: ordinary notes first, each newest first. |
| `LIFEOS_VAULT_INDEX_MAX_DELETIONS` | int | `300` | Most deleted notes one run of the vault index job removes from the indexes. The rest wait for later runs. |
| `LIFEOS_VAULT_INDEX_TIME_BUDGET_SECONDS` | int | `900` | How long one run of the vault index job may take. It stops between notes once this has passed and exits normally; the rest wait for the next run. Keep it well below `TimeoutStartSec` in `lifeos-vault-index.service`, leaving room for the note in progress. `0` turns it off. |
| `LIFEOS_VAULT_INDEX_MAX_NOTE_BYTES` | int | `500000` | Largest note, in bytes, the vault index job will start. Larger changed notes are left for the nightly reindex and logged by count. `0` turns the limit off. |
| `LIFEOS_VAULT_INDEX_LOCK_WAIT_SECONDS` | int | `1800` | How long the nightly vault reindex and a queued API reindex wait for the vault index lock before giving up without indexing. Keep it above `TimeoutStartSec` in `lifeos-vault-index.service`. |
| `LIFEOS_SUMMARY_RETRY_BUDGET_SECONDS` | int | `3600` | Time limit on one run of the `vault_summaries` sync source. Entries not reached stay queued for the next night. |
| `LIFEOS_EMBEDDING_BATCH_SIZE` | int | `8` | Max texts per `model.encode()` batch. Bounds peak VRAM per embedding call so one large document's chunks can't spike GPU memory and exhaust a unified-memory iGPU's SDMA queues, freezing the host. Semantically neutral — only affects peak memory. |
| `LIFEOS_EMBEDDING_SDMA_WAIT_SECONDS` | int | `600` | How long loading the embedding model waits when other processes hold every GPU SDMA queue the KFD topology reports (each process with a GPU context holds one; a context that finds none left can freeze an iGPU host). When the wait runs out, that process embeds on the CPU. A search query never waits: it encodes on a CPU copy and leaves the GPU load to a later call. Hosts without KFD are not affected. |
| `LIFEOS_SYNC_BOOT_SETTLE_SECONDS` | int | `900` | `run_sync_wrapper.sh` waits until the host has been up this long before starting a sync, so a nightly run that systemd catches up at boot does not start alongside every service warming up. `0` turns it off. Read from `/proc/uptime`, so a no-op on macOS. |
| `LIFEOS_EMBEDDING_MAX_SEQ_LENGTH` | int | `2048` | Hard ceiling on tokens per text the embedding model encodes (minimum 384); a model with a lower limit keeps it. One long text pads its whole batch to its length, so peak memory grows steeply with it. The chunker keeps every chunk 256 tokens below this, leaving room for the contextual prefix, so only text that bypassed the chunker is ever trimmed, and that is logged. See [search-indexing.md](../specs/technical/search-indexing.md). |
| `LIFEOS_EMBEDDING_GPU_LOCK_ENABLED` | bool | `true` | Serializes GPU embedding across processes (API server, agent worker, nightly sync, ad-hoc scripts) via a cross-process file lock, so they can't all grab GPU compute queues at once. |
| `LIFEOS_EMBEDDING_GPU_LOCK_PATH` | str | `./data/gpu_embed.lock` | `flock()` path for the cross-process GPU embedding lock. Relative paths resolve against the project root. Set to empty to disable the lock. |
| `LIFEOS_EMBEDDING_GPU_LOCK_TIMEOUT` | float | `300.0` | Max seconds an indexing or batch embedding call waits for the GPU embedding lock. On timeout that process embeds on CPU until it restarts. |
| `LIFEOS_EMBEDDING_QUERY_GPU_LOCK_TIMEOUT` | float | `5.0` | Max seconds a search query's embedding waits for the GPU embedding lock. On timeout that one query is embedded on a CPU copy of the model and the process stays on the GPU; the copy is freed by the first embedding call after it has sat unused for 10 minutes. A batch job holding the lock therefore delays a search by seconds, not minutes. |
| `HF_HUB_OFFLINE` | bool | `1` | Standard HuggingFace flag. `1` forces the embedding loader to use the local model cache only, skipping the huggingface.co etag round-trip on every model load. Set in `.env.example` to avoid DNS-failure retry storms during the nightly sync window (model files are pinned by `requirements.txt`). Honored directly by the HuggingFace libraries, not a Pydantic Setting. |
| `TRANSFORMERS_OFFLINE` | bool | `1` | Companion to `HF_HUB_OFFLINE` for the `transformers` library. Same rationale. |

**When to change `LIFEOS_EMBEDDING_MODEL`:** the default `mxbai-embed-large-v1` (1024-dim) is a stable, well-tested encoder that fits modest hardware. On a high-VRAM machine, `Alibaba-NLP/gte-Qwen2-1.5B-instruct` (1536-dim) is a recommended quality upgrade (larger transient footprint, ~15-22 GB). On constrained hardware, drop to `sentence-transformers/all-MiniLM-L6-v2` (384-dim, ~80 MB). Any change requires a full reindex.

## Ollama — Legacy Timeout Aliases

**These `OLLAMA_*` variables are legacy aliases.** LifeOS does not run Ollama — routing and summarization go through the unified LLM client (the Anthropic API or a local `llama-server`, per `LIFEOS_LLM_BACKEND`). The variable names are retained only so existing operator `.env` files don't break. Of the four, only the two timeout vars still have any effect (read as generic request timeouts); `OLLAMA_HOST` and `OLLAMA_MODEL` are vestigial and read by nothing. Historical decision: [ADR-006](../adr/006-ollama-query-routing.md).

| Variable | Type | Default | Sets |
|---|---|---|---|
| `OLLAMA_TIMEOUT` | int | `45` | Per-request timeout, seconds (still read). |
| `OLLAMA_RETRY_TIMEOUT` | int | `60` | Retry timeout, seconds (still read). |
| `OLLAMA_HOST` | str | `http://localhost:11434` | Vestigial — read by nothing. |
| `OLLAMA_MODEL` | str | `gemma4:26b` | Vestigial — read by nothing. |

## MCP HTTP Transport

The HTTP MCP transport exposes LifeOS tools to remote agents (primarily Anthropic Managed Agents — see [ADR-008](../adr/008-managed-agents-cloud-routing.md)). Bearer-token gated; with the `LIFEOS_OAUTH_*` settings it also issues OAuth tokens for connected apps, limited to a restricted tool tier ([mcp-oauth.md](../specs/technical/mcp-oauth.md)). See [agent-worker-setup.md](agent-worker-setup.md#mcp-http-transport) for the operator setup.

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_MCP_HTTP_HOST` | str | `127.0.0.1` | Bind address. Keep `127.0.0.1` and front with Cloudflare Tunnel / Tailscale Funnel. |
| `LIFEOS_MCP_HTTP_PORT` | int | `8765` | Port. |
| `LIFEOS_MCP_SPEC_WAIT_SECONDS` | float | `90` | How long the HTTP transport keeps retrying the API's OpenAPI spec at startup while the API refuses connections, before falling back to the curated tool schemas. `0` tries once. Stdio always tries once. |
| `LIFEOS_MCP_BEARER_TOKEN` | str | — | Full-access token. Required at startup; accepted from the host and the tailnet (and on public edges only with `LIFEOS_MCP_ALLOW_PUBLIC_BEARER`). OAuth requests on public edges authenticate with their own tokens instead. Generate with `openssl rand -hex 32`. Treat as a secret. |
| `LIFEOS_MCP_HTTP_URL` | str | — | Public URL Managed Agents uses to reach the MCP server. |
| `LIFEOS_OAUTH_OPERATOR_LOGINS` | str (comma-separated) | — | Tailscale logins (e.g. `operator@example.com`) allowed to approve an app on the MCP OAuth consent page. Empty disables every OAuth endpoint, so a fresh install stays bearer-only. See [mcp-oauth.md](../specs/technical/mcp-oauth.md). |
| `LIFEOS_OAUTH_ISSUER_URL` | str | — | Public `https://` base URL of the MCP HTTP transport. Advertised as the OAuth issuer; the protected resource is `<issuer>/mcp`. OAuth stays disabled unless this is an `https` URL. |
| `LIFEOS_OAUTH_ALLOWED_REDIRECT_HOSTS` | str (comma-separated) | `claude.ai,claude.com,chatgpt.com` | Hosts an `https` redirect URI may name at OAuth dynamic client registration (exact host match). Loopback redirects (`localhost`, `127.0.0.1`, `[::1]`, any port) are always allowed, and are the only `http` redirects accepted. Add a host to connect another OAuth app. |
| `LIFEOS_OAUTH_AUTHORIZE_URL` | str | `<issuer>/oauth/authorize` | Consent-page URL advertised as the authorization endpoint. Set it when the consent page is served on a tailnet-only origin different from the public issuer. |
| `LIFEOS_MCP_ALLOW_PUBLIC_BEARER` | bool | `false` | Accept `LIFEOS_MCP_BEARER_TOKEN` on requests that came through a public edge (the public unix-socket listener, Tailscale Funnel, or Cloudflare Tunnel). Off, those requests need an OAuth token, so the full-access token works only from the host and the tailnet. Turn on only for a Managed Agents deployment reached through Cloudflare Tunnel. The consent page and connected-apps endpoints refuse public edges regardless. |
| `LIFEOS_MCP_HTTP_UDS` | str | — | Path of the public unix-socket listener. When set, the transport also listens there, serving only the MCP and OAuth paths an app needs; a socket request never counts as a loopback peer. The public MCP node publishes this socket. |
| `LIFEOS_MCP_FUNNEL_NODE` | bool | `false` | Keep the public MCP node running: a Tailscale node in its own Docker container whose port 443 is published with Funnel to `LIFEOS_MCP_HTTP_UDS`. The infra watchdog brings it up and keeps it publishing exactly that socket. See [Connected Apps](mcp-connected-apps.md). |
| `LIFEOS_MCP_FUNNEL_HOSTNAME` | str | `lifeos-mcp` | Tailnet hostname the public MCP node logs in with. |
| `LIFEOS_MCP_FUNNEL_CONTAINER` | str | `lifeos-mcp-funnel` | Docker container name of the public MCP node. |
| `LIFEOS_MCP_FUNNEL_IMAGE` | str | `tailscale/tailscale:v1.102.4` | Image the public MCP node runs. |
| `LIFEOS_MCP_FUNNEL_STATE_DIR` | str | `~/.local/share/lifeos-mcp-ts` | Host directory holding the public MCP node's Tailscale state (its login). |
| `LIFEOS_MCP_CALLER` | str | — | Set to `hermes` in the `env` of the stdio `lifeos` MCP server that Hermes starts (`mcp_servers.lifeos.env` in each Hermes home's `config.yaml`). The task and schedule writes that can start agent work then carry the Hermes turn (`X-LifeOS-Hermes-Turn`) and go through the agent-work approval gate, judged on LifeOS's own record of the operator's question for that turn ([agent-worker.md](../specs/product/agent-worker.md#agent-work-a-hermes-turn-creates)). Read from the MCP server's own environment, not `.env`. Leave unset for every other MCP client. |

## Host Tools

Scoped file, command and log access over MCP (`lifeos_fs_list`, `lifeos_fs_read`, `lifeos_fs_write`, `lifeos_shell`, `lifeos_logs`). The roots, denylist and command allowlist are defined in `api/services/host_tools.py`. Setup, including the low-privilege account: [host-tools.md](host-tools.md).

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_HOST_TOOLS_ENABLED` | bool | `false` | Register the host tools on the MCP server. |
| `LIFEOS_HOST_TOOLS_RUN_AS` | str | — | Low-privilege account `lifeos_shell` runs commands as (`sudo -n -u`). Empty disables `lifeos_shell`; root and the LifeOS account itself are refused. |
| `LIFEOS_HOST_TOOLS_SCRATCH_DIR` | path | `scratch/` in the checkout | Writable scratch root, created on first use. |
| `LIFEOS_HOST_TOOLS_OAUTH_CLIENTS` | str (comma-separated) | — | OAuth client ids that get the host tools in addition to the connected-app tier. Empty: no connected app gets them. |
| `LIFEOS_HOST_TOOLS_VAULT_WRITE_DIRS` | str (comma-separated) | — | Vault folders or single files, relative to the vault root, that host-tool writes may touch. A folder allows everything inside it; a file allows only that file. Empty: the whole vault. Task files and the scheduler inbox are content-checked either way ([Host Tools](host-tools.md#task-and-schedule-files)). |
| `LIFEOS_TASK_AGENT_OAUTH_CLIENTS` | str (comma-separated `agent=client_id`) | — | Lets a connected app edit tasks with `lifeos_task_update` as a named external agent (`duet` or `muse`), under the agent assignee rules ([Task Management](../specs/product/task-management.md#external-agents)). Example: `duet=<client_id>`. Unknown agent names are ignored; a client id listed twice is ignored. Empty: no connected app edits tasks. |
| `LIFEOS_MCP_OAUTH_TOOL_GRANTS` | str (comma-separated `client_id:tool_name`) | — | Adds named curated catalog tools to one OAuth client's tool view, one tool per pair. Example: `<client_id>:lifeos_schedule_create,<client_id>:lifeos_task_complete`. Host tools, `lifeos_agent_*`, `lifeos_task_update`, unknown names and malformed pairs grant nothing; agent tokens never receive grants. Empty: no extra tools. |
| `LIFEOS_MCP_PUBLIC_CALLERS` | str | `off` | Caller filter on the public MCP listener: `off`, `report` (log each caller's provider, admit all) or `enforce` (refuse callers outside the Claude and ChatGPT apps' address ranges). Any other value behaves as `off`. See [Connected Apps](mcp-connected-apps.md#limit-public-callers-to-claude-and-chatgpt). |
| `LIFEOS_MCP_PUBLIC_CALLER_EXTRA_RANGES` | str (comma-separated CIDRs) | — | Ranges the public caller filter also admits. Invalid entries are skipped with a warning. |
| `LIFEOS_MCP_PUBLIC_CALLER_OPENAI_URL` | str | `https://openai.com/chatgpt-connectors.json` | Where the public caller filter fetches the ChatGPT connector address list. |
| `LIFEOS_MCP_AGENT_TOKENS` | str (comma-separated `agent=sha256`) | — | Bearer tokens for external agents (`duet` or `muse`), stored as SHA-256 hex digests. A matching token gets the connected-app tier and `lifeos_task_update` as that agent, never the full catalog, and only from the host and the tailnet. An agent may have several entries, for rotation. Mint one with `scripts/mcp_agent_token.py new <agent>` ([Connected Apps](mcp-connected-apps.md#a-scoped-token-for-an-agent)). |
| `LIFEOS_HOST_TOOLS_VAULT_AUTOCOMMIT` | bool | `true` | Commit each host-tools vault write (that path only) when the vault is a git repo. |
| `LIFEOS_HOST_TOOLS_SHELL_APPROVAL` | bool | `false` | Send commands outside the allowlist to `TELEGRAM_CHAT_ID` through the primary bot; a reply of `APPROVE` lets the caller run that exact command once. Off: they are refused. See [Host Tools](host-tools.md#approval-for-other-commands). |
| `LIFEOS_HOST_TOOLS_APPROVAL_TIMEOUT_SECONDS` | int | `86400` | How long a request, and an approval not yet used, stays open before it expires unused (minimum 60). `0` turns expiry off. |

## Agent Worker — Defaults and Budgets

Engine-assigned task worker. Product spec: [agent-worker.md](../specs/product/agent-worker.md). Operator setup: [agent-worker-setup.md](agent-worker-setup.md).

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_AGENT_WORKER_AUTOSTART` | bool | `false` | When `true`, the worker starts on boot. Default off to require explicit opt-in. |
| `LIFEOS_AGENT_WORKER_POLL_SECONDS` | float | `60` | Poll interval for new engine-assigned tasks. |
| `LIFEOS_HUMAN_QUEUE_POLL_SECONDS` | float | `300` | Poll interval for Human-queue `done_when` checks. See [human-queue.md](human-queue.md). |
| `LIFEOS_DOCKET_URL` | string | unset | Docket base URL. With a token, mirrors the human queue into Docket. See [human-queue.md](human-queue.md#docket-mirror-optional). |
| `LIFEOS_DOCKET_TOKEN` | string | unset | Docket bearer token. |
| `LIFEOS_DOCKET_TOKEN_FILE` | path | unset | File holding the Docket token; wins over `LIFEOS_DOCKET_TOKEN` when it exists. |
| `LIFEOS_DOCKET_AREA` | string | `LifeOS asks` | Docket area the mirrored tasks live in (created if missing). |
| `LIFEOS_DOCKET_SYNC_SECONDS` | float | `60` | Seconds between Docket mirror passes. |
| `LIFEOS_AGENT_DEFAULT_BUDGET_DOLLARS` | float | `10.00` | Per-task $-cap when the task title doesn't specify one — a backstop, not a quota ordinary tasks are expected to approach. |
| `LIFEOS_AGENT_DEFAULT_WALL_SECONDS` | int | `14400` (4 h) | Per-task wall-time cap when title doesn't specify. |
| `LIFEOS_AGENT_DEFAULT_MAX_TOKENS` | int \| None | `None` | Per-task token cap. Unset (default) means no token cap applies; set only when a title doesn't already name one explicitly (e.g. "50k tokens"). |
| `LIFEOS_AGENT_DAILY_CAP_DOLLARS` | float | `100.00` | Global daily $-cap. When crossed, the worker stops claiming new tasks and sends one Telegram notice; reply `raise to $150` to raise today's cap and resume claiming (reverts to this configured value the next local day). Set to `0` to pause new claims entirely. |
| `LIFEOS_AGENT_CLARIFICATION_TIMEOUT_HOURS` | int | `72` | How long to wait for a Telegram clarification before abandoning the task. |
| `LIFEOS_AGENT_STUCK_SESSION_TIMEOUT_MINUTES` | int | `15` | How long a top-level `claude_code`/`codex` session may sit at `status=claimed` with an undelivered queued message before the stuck-session sweep alerts the operator by name. |
| `LIFEOS_AGENT_COST_CONFIRM_THRESHOLD_DOLLARS` | float | varies | Threshold above which preflight requires Telegram confirmation before running a task. |
| `LIFEOS_AGENT_OUTPUT_DIR` | path | `LifeOS/Tasks/Agent Output` | Vault-relative folder where the worker writes an Agent Output note on every successful task completion (one note per one-off task; one shared, prepended note per recurring cron schedule). |
| `LIFEOS_AGENT_PREFLIGHT_MODEL` | str | `haiku` | Anthropic model (family name or pinned id — see [Claude model names](#claude-model-names)) used for preflight (budget parsing, routing, ambiguity, sanity) when the preflight call runs on the Anthropic branch. |
| `LIFEOS_AGENT_PREFLIGHT_ENGINE` | str | `auto` | Which LLM client preflight's classifier call runs on. `auto` (default) is the pre-existing fallback order — Anthropic-if-key → local llama → [remote provider](#openai-compatible-remote-provider), byte-identical to every install today. `remote` runs preflight on the remote provider first (unprobed), when it's fully configured; if not configured, raises rather than silently falling back to another engine (never to the Anthropic API); `run_preflight()` degrades that to `routing=ask`. `anthropic` forces the Anthropic branch (raises the same way if no key is set). `local` forces the local llama-server client (still probed for reachability; raises if unreachable — nothing to fall back to for a forced value). An unrecognized value is treated as `auto` with a logged warning, never a crash. This only changes which client classifies a task, not which engine the task itself dispatches to. |
| `LIFEOS_AGENT_MANAGED_MODEL` | str | `sonnet` | Informational — actual model lives in the Anthropic Console preset; this one (family name or pinned id) prices the session's tokens. |
| `LIFEOS_AGENT_MANAGED_MODEL_FOR_TESTS` | str | — | Override for test runs. |
| `LIFEOS_AGENT_MAX_SPAWN_DEPTH` | int | varies | Hard cap on nested spawn depth (parent → child → grandchild). |
| `LIFEOS_AGENT_MAX_DESCENDANTS_PER_ROOT` | int | varies | Total descendants per root session. |
| `LIFEOS_AGENT_MAX_CONCURRENT_LOCAL` | int | varies | Concurrent local-executor sessions. |
| `LIFEOS_AGENT_MAX_CONCURRENT_MANAGED` | int | varies | Concurrent Managed-Agents sessions. |
| `LIFEOS_AGENT_REMOTE_EXECUTOR` | bool | `false` | Opt-in: when the [OpenAI-compatible remote provider](#openai-compatible-remote-provider) is fully configured and the local llama-server is unreachable at session start, the local route runs the session on the remote provider instead of failing. No-op unless the remote provider is fully configured. |
| `LIFEOS_AGENT_DEFAULT_ROUTE` | str | *(empty)* | Route preflight dispatches to instead of `ask` when a task has no routing cues at all — for a single-executor install there's nothing useful to ask about. Applies only when lack of cues, not a sanity failure, is why preflight would otherwise ask. Tag overrides (`#local`, `#cloud`, etc.) always win. When set to a valid route, also demotes any preflight `ambiguity` to advisory (logged, not blocking) instead of parking the task on the question — see [agent-worker.md](../specs/technical/agent-worker.md#preflight) for the full precedence. |
| `LIFEOS_LOCAL_AGENT_ENABLE_THINKING` | bool | `false` | Whether `run_agent_loop`'s tool-round and synthesis calls request reasoning/thinking from a **local** model (Anthropic backend ignores this). Default `false`: measured on the real orchestrator with Gemma 4 26B-A4B across 6 multi-step questions — thinking on averaged 233.0s/1032 chars, off 72.6s, with no answer-quality regression. |
| `LIFEOS_GITHUB_OWNER` | str | *(empty)* | GitHub login whose repositories `directory_resolver._github_repos()` offers as working-directory candidates for task dispatch. Empty (default) resolves it from `gh api user -q .login` instead, caching the result on disk. |

## Agent Worker — Managed Agents (Cloud)

Anthropic Console artifacts the cloud path needs. See [agent-worker-setup.md](agent-worker-setup.md#anthropic-console-setup) for provisioning.

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_AGENT_VAULT_ID` | str | — | Anthropic Vault holding cloud-connector OAuth credentials (Gmail, Calendar, Drive, Slack…). |
| `LIFEOS_AGENT_PRESET_ID` | str | — | Anthropic Console agent preset id (bundles Vault, model, system prompt). |
| `LIFEOS_AGENT_ENVIRONMENT_ID` | str | — | Anthropic Console environment id binding the preset to settings. |
| `LIFEOS_AGENT_CONNECTORS` | str | — | Comma-separated connector list pulled from the Vault. |
| `LIFEOS_AGENT_EXTRA_MCP_SERVERS` | str | — | Additional MCP server URLs to attach to Managed Agents sessions (advanced). |

## Typed Judgments (Jev)

TypeSafe's Jev API (https://docs.typesafe.ai) answers calibrated choice/score/noul questions about a piece of state in one call, for surfaces that independently opt into it — see [agent-worker-setup.md § Typed judgments (Jev)](agent-worker-setup.md#typed-judgments-jev). `TYPESAFE_API_KEY` is the single on/off switch: empty disables every judgment below and none of them makes a network call, regardless of its own setting.

| Variable | Type | Default | Sets |
|---|---|---|---|
| `TYPESAFE_API_KEY` | str | *(empty)* | Bearer token for TypeSafe's Jev API. Empty (default) disables every Jev-backed judgment below; each surface falls back to its existing, non-Jev behavior. |
| `LIFEOS_JEV_ORCHESTRATOR` | str | `off` | Chat orchestrator's Jev shadow instrumentation (`api/services/jev_orchestrator_shadow.py`). `off` (default) — no call. `shadow` — a pre-turn judgment runs alongside the first round and an in-loop judgment runs after each round from the second on, both recorded as perf-trace spans; neither changes the tool catalog, round cap, or model choice for the turn. Effectively `off` without a key regardless of this setting. An unrecognized value falls back to `off` with a logged warning. In `shadow` mode, the current message, the last two conversation turns, and (for in-loop calls) each round's tool names, argument summaries, and 300-char result previews leave the box to TypeSafe — none of it reaches a log line or a perf-trace span. |
| `LIFEOS_PEBBLE_CLASSIFIER` | str | `llm` | Which classifier files a Pebble capture: `llm` (default — the configured remote provider, else the local llama-server) or `jev` (TypeSafe's typed-judgment API; requires `TYPESAFE_API_KEY`, falls back to `llm` with a warning if the key is absent). See [pebble-capture.md](pebble-capture.md#configuration) for the disposition/privacy details — selecting `jev` sends the capture's transcript to TypeSafe. |
| `LIFEOS_AGENT_JEV_DESTRUCTIVE_GATE` | str | `shadow` | Controls the Jev destructiveness judgment that runs alongside preflight's regex-based sanity gate — see [agent-worker.md § Preflight](../specs/technical/agent-worker.md#preflight). `off` — no call. `shadow` (default once a key is set) — the harm score and irreversible probability are recorded on the preflight result and logged, but never change whether the task runs. `block` — a harm score >= 2.5 or an irreversible probability >= 0.85 parks the task for operator approval (non-fatal; never cancels it outright). Effectively `off` without a key regardless of this setting; an unrecognized value falls back to `shadow` with a logged warning. Sends the task title to TypeSafe whenever it runs (`shadow` or `block`). |
| `LIFEOS_JEV_VAULT_TAGGING` | str | `off` | Jev-backed vault tagging (`api/services/vault_tagger.py`). `off` (default), `shadow`, or `on`; `shadow` and `on` tag identically and differ only for the consumers of the tag store. Effectively `off` without `TYPESAFE_API_KEY`. An unrecognized value is treated as `off`. |
| `LIFEOS_JEV_VAULT_TAG_PATHS` | str | *(empty)* | Comma-separated vault-relative folder prefixes whose notes may be sent to Jev for tagging. Empty (default) sends nothing; `*` allows every folder. |
| `LIFEOS_JEV_VAULT_RESTRICTED_PATHS` | str | `Lifelogs,Omi,Therapy,Relationship,Finance` | Comma-separated folder names (any folder of that name) or vault-relative prefixes (containing `/`) whose notes are classed restricted and never sent to Jev, even when allowlisted. Entries are normalized (whitespace and quotes stripped, `./` and repeated or edge slashes removed, case-insensitive) and matched by whole path segments. Only a value that is empty after stripping removes the path-based restriction, so those folders are sent off-box whenever they are allowlisted; a non-empty value with no valid entry (such as `/` or `,,`) logs a warning and uses the default list. Tag-based restriction is set separately by `LIFEOS_JEV_VAULT_RESTRICTED_TAGS`. |
| `LIFEOS_JEV_VAULT_RESTRICTED_TAGS` | str | `therapy,private,finance,confidential` | Comma-separated note tags (frontmatter or inline `#tag`, case-insensitive) whose notes are classed restricted and never sent to Jev, including nested children such as `private/session`. Entries are normalized like the restricted-paths list. Only a value that is empty after stripping removes tag-based restriction; a non-empty value with no valid entry logs a warning and uses the default list. A note withheld only by a tag absent from the list is tagged on the next run. |

Vault tagging privacy: when tagging is `shadow` or `on`, a key is set, and a note lies under an allowlisted folder, TypeSafe receives that note's path, title, a frontmatter subset (date, type, tags), its headings, and up to 8,000 tokens of body. Nothing from the note reaches a log line. A note the on-box sensitivity rule classes `restricted` is never sent, even inside an allowlisted folder: the rule is code only (a folder listed in `LIFEOS_JEV_VAULT_RESTRICTED_PATHS`, by default `Lifelogs`, `Omi`, `Therapy`, `Relationship`, and `Finance`, or a frontmatter or inline `#tag` listed in `LIFEOS_JEV_VAULT_RESTRICTED_TAGS`, by default `therapy`, `private`, `finance`, and `confidential`, including nested children such as `private/session`), because Jev would have to receive a note to classify it. A note is sent only when both its path as written and its symlink-resolved path are allowlisted; a path containing `..` is never sent. A note whose frontmatter fails to parse or opens a `---` fence without closing it, a symlink that resolves outside the vault, and a path that is restricted either as written or after resolving a symlink are all treated as restricted. Tags live in `data/vault_tags.db` and are never written back to note frontmatter.

## Claude Code Viz (`/agents` ingest of Claude Code sessions)

Read-only ingest of Claude Code's per-session JSONL transcripts. Decision: [ADR-011](../adr/011-external-agent-ingest.md).

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_AGENT_VIZ_PREFETCH_ENABLED` | bool | `true` | When true, a background loop walks the `/agents` snapshot between user actions and pre-computes Gemma summaries for any session without one cached, yielding to the agent worker when it's running. `false` makes summaries strictly click-on-demand. Applies to every session type shown on `/agents`, not just Claude Code. |
| `LIFEOS_CLAUDE_CODE_VIZ_ENABLED` | bool | `true` | Master switch. `false` disables the entire Claude Code ingest path. |
| `LIFEOS_CLAUDE_CODE_PROJECTS_DIR` | path | `~/.claude/projects` | Where to read Claude Code JSONLs from. |
| `LIFEOS_CLAUDE_CODE_LOOKBACK_DAYS` | int | varies | How far back to scan transcripts. |

## Claude Code Resume (`/agents` operator-controlled re-launch)

Operator-side controls for re-opening a Claude Code session from the `/agents` UI. Used in [agent-viz product spec § Operator controls — resume and Go To](../specs/product/agent-viz.md#graph-tab--operator-controls--resume-and-go-to).

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_CC_RESUME_ENABLED` | bool | varies | Gates the resume UI and the `POST /api/agents/sessions/{id}/resume` route. |
| `LIFEOS_CC_RESUME_CMD` | str | — | Outer command template the server runs to relaunch a terminal (e.g., a `warp-terminal` launcher). |
| `LIFEOS_CC_RESUME_INNER_CMD` | str | — | Inner command run inside the relaunched terminal (the `claude --resume <id>` invocation). |
| `LIFEOS_CC_RESUME_ENV_FILE` | path | — | Optional `key=value` env file pinning `DISPLAY` / `XAUTHORITY` / `WAYLAND_DISPLAY` / `DBUS_SESSION_BUS_ADDRESS` for the spawned terminal. |

## Codex Viz (`/agents` ingest of Codex sessions)

Read-only ingest of the Codex CLI's per-session JSONL rollouts. Same model as the Claude Code adapter above, but rooted at `~/.codex/sessions/<y>/<m>/<d>/rollout-*.jsonl`. Sessions appear in `/agents` with `cx:`-prefixed ids.

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_CODEX_VIZ_ENABLED` | bool | `true` | Master switch. `false` disables the entire Codex ingest path. |
| `LIFEOS_CODEX_SESSIONS_DIR` | path | `~/.codex/sessions` | Where to read Codex rollout JSONLs from. |
| `LIFEOS_CODEX_LOOKBACK_DAYS` | int | `7` | How far back to scan rollouts. |

## Codex Resume (`/agents` operator-controlled re-launch)

Mirror of the Claude Code resume controls for Codex sessions. Drives `POST /api/agents/sessions/cx:<id>/resume` (which spawns `codex resume <id>` in a wezterm pane by default).

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_CODEX_RESUME_ENABLED` | bool | `false` | Gates the resume UI and route for `cx:` sessions. |
| `LIFEOS_CODEX_RESUME_CMD` | str | `wezterm cli spawn --cwd {cwd} -- {inner_command}` | Outer launcher template. Same substitution surface as `LIFEOS_CC_RESUME_CMD`. |
| `LIFEOS_CODEX_RESUME_INNER_CMD` | str | `codex resume {session_id}` | Inner command run inside the spawned terminal. |

## Cross-Machine CLI Session Registration (`/agents` from any host)

Lets a Claude Code or Codex session running on any machine — not just the one hosting the API — register itself with `/agents`. See [agent-viz technical spec § Cross-machine CLI session registration](../specs/technical/agent-viz.md#cross-machine-cli-session-registration) and [guides/agents-go-to.md § 4](agents-go-to.md#4-cross-machine-session-registration) for setup.

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_AGENT_HOOK_TOKEN` | str | *(empty)* | Bearer token required from `scripts/lifeos-agent-hook.sh` on `POST /api/agents/cli-sessions/events`. Empty disables the endpoint (503). |

The token above is set on the machine hosting the API. Each machine *posting* session events (the API host included, if you want its own sessions to carry a `host`) additionally needs a local env file the hook script reads — not a LifeOS setting, since it's per-machine and lives outside `.env`:

| File | Purpose |
|---|---|
| `~/.config/lifeos/agent-hook.env` (override path via `$LIFEOS_AGENT_HOOK_ENV`) | Contains `LIFEOS_API_URL` and `LIFEOS_AGENT_HOOK_TOKEN` (the same token as above). Values already set in the environment take precedence over this file. Absent → the hook exits silently without posting. |

## Card Assignment (host / model / effort routing)

See [guides/agent-worker-setup.md § Card assignment](agent-worker-setup.md#card-assignment-running-a-card-on-another-machine) for the ssh-prerequisites walkthrough and [specs/technical/agent-worker.md § Card assignment](../specs/technical/agent-worker.md#card-assignment) for the mechanism.

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_AGENT_HOSTS` | JSON object | `{}` | `{name: ssh_target}` — maps a board-facing host name to the ssh target the worker/API connects to for it. Empty disables every remote host: a task naming a host not in this map lands at `#agent-failed`. Invalid JSON logs a warning and is treated as `{}`. Operator configuration — never committed with real values. |
| `LIFEOS_AGENT_SSH_CONNECT_TIMEOUT` | int (seconds) | `10` | How long ssh may spend establishing a connection to a remote host before giving up. Applies to remote spawn, remote kill, and remote resume/focus alike. |
| `LIFEOS_AGENT_MODEL_CATALOG_TTL_SECONDS` | int (seconds) | `86400` | How long `GET /api/agents/models` caches each engine's model list before re-querying providers. |
| `LIFEOS_AGENT_DEFAULT_MODEL_FAMILY_CLAUDE` | str | `opus` | Family segment `GET /api/agents/models`' `defaults.claude` picks: the newest id in the live claude list whose family matches (`claude-<family>-<version...>`). A `claude_code` dispatch that names no model runs on this default. |
| `LIFEOS_AGENT_DEFAULT_MODEL_FAMILY_CODEX` | str | `sol` | Same, for `defaults.codex` (`gpt-<version...>-<family>`); a `codex` dispatch that names no model runs on this default. |
| `LIFEOS_CODEX_MODELS_CACHE_PATH` | str | `~/.codex/models_cache.json` | Path to the Codex CLI's own model-catalog cache, read by the model catalog endpoint for the codex engine's picker list. |
| `LIFEOS_OPENAI_API_KEY` | str | *(empty)* | Optional OpenAI API key, used only as the model-catalog fallback when `LIFEOS_CODEX_MODELS_CACHE_PATH` is missing/unreadable. It never runs turns — Codex sessions are subscription-billed through the CLI itself, never the API. |

## Remote Session Parity (transcript mirror)

Pulls each `LIFEOS_AGENT_HOSTS` entry's Claude Code and Codex transcripts onto this box over ssh+rsync so a remote session shows tokens, cost, and a transcript feed on `/agents` exactly like a local one. See [guides/agent-worker-setup.md § Remote session parity: transcript mirror](agent-worker-setup.md#remote-session-parity-transcript-mirror) for the operator walkthrough and [specs/technical/agent-viz.md § Remote transcript mirror](../specs/technical/agent-viz.md#remote-transcript-mirror) for the mechanism.

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_AGENT_TRANSCRIPT_MIRROR_ENABLED` | bool | `true` | Whether the background loop pulls transcripts from every `LIFEOS_AGENT_HOSTS` entry. Safe to leave on: with no hosts registered the mirror has nothing to pull. |
| `LIFEOS_AGENT_TRANSCRIPT_MIRROR_DIR` | str | `data/agent-transcript-mirror` | Root directory the mirror writes into, one subdirectory per registered host. A relative path resolves against the repo root, not the process's working directory. Read-only mirror of remote data — nothing else writes here. |
| `LIFEOS_AGENT_TRANSCRIPT_MIRROR_INTERVAL_SECONDS` | int (seconds) | `120` | How often the mirror loop re-pulls each registered host. Each pull is an incremental rsync, so a short interval costs little when nothing changed. |

## Claude Code Orchestration (`/claude` Telegram command)

Subprocess orchestration triggered from Telegram. See [claude-code-orchestration.md](claude-code-orchestration.md) for the operator flow.

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_CLAUDE_BINARY` | str | `claude` | Path to the Claude CLI binary. |
| `LIFEOS_CODEX_BINARY` | str | `codex` | Path to the Codex CLI binary. Read by `codex_executor.py` (spawn) and `model_catalog.py` (readiness probe). |
| `LIFEOS_CLAUDE_TIMEOUT` | int | `3600` | Safety-net wall-time per session, seconds. Heartbeats keep you informed; this is a backstop. |
| `LIFEOS_CLAUDE_MAX_TURNS` | int | `50` | Max turns per session. |
| `LIFEOS_CLAUDE_MAX_COST` | float | `2.0` | Max cost per session, USD. |

Both binary settings resolve the same way (`api/services/agent_worker/binary_resolver.py`): an absolute path is an explicit operator override, honoured exactly and never repaired by falling through to a search, so a wrong override is visible rather than silently worked around. A bare name resolves against `$PATH`, then `~/.local/bin`, `/usr/local/bin`, `~/.npm/bin`, `/opt/homebrew/bin`, then `~/.nvm/versions/node/v*/bin` newest-first.

## User Identity

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_USER_NAME` | str | — | Your first name. Appears in AI prompts. |
| `LIFEOS_MY_PERSON_ID` | str | — | Your CRM PersonEntity UUID. Set after first sync — find it via `curl "localhost:8000/api/crm/people?q=<your-name>" \| jq '.people[0].id'`. |
| `LIFEOS_WORK_DOMAIN` | str | — | Your primary work email domain. |
| `LIFEOS_WORK_DOMAIN_2` | str | — | Second work email domain if you have one. |
| `LIFEOS_WORK_DOMAINS_EXTRA` | str | — | Comma-separated list of any further work email domains beyond the first two (e.g. `thirdco.com,fourthco.com`). |
| `LIFEOS_TIMEZONE` | str | — | IANA timezone (e.g., `America/New_York`). |

## Relationships

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_PARTNER_NAME` | str | — | Partner's first name. |
| `LIFEOS_THERAPIST_PATTERNS` | str | — | Therapist name patterns, pipe-separated (e.g., `Dr. Example\|Example Therapist`). |
| `LIFEOS_PERSONAL_RELATIONSHIP_PATTERNS` | str | — | Pipe-separated patterns identifying personal meetings. |
| `LIFEOS_CONTACT_PERSON_MIN_MESSAGES` | int | `5` | Minimum iMessage count on a contact's phone/email handle before `scripts/create_contact_persons.py` creates a PersonEntity for an otherwise person-less Apple Contacts record — filters out one-off wrong-number contacts. |

## Vault Structure

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_CURRENT_WORK_PATH` | str | `Work/` | Work folder prefix in the vault. |
| `LIFEOS_PERSONAL_ARCHIVE_PATH` | str | `Personal/zArchive/` | Personal archive folder prefix. |
| `LIFEOS_RELATIONSHIP_FOLDER` | str | `Relationship` | Relationship folder name. |
| `LIFEOS_VAULT_NO_PEOPLE_PATHS` | str | — | Comma-separated vault-relative folders of bulk content, such as a generated knowledge base. Notes under them stay searchable but create no people, links, interactions, or source entities, and rank below ordinary notes ([Bulk Content](../specs/technical/search-indexing.md#7-bulk-content)). A single note can opt out with an explicit frontmatter `people: false` or a `generated:` key. After adding a folder, `scripts/repair_bare_person_mentions.py` removes what its notes already created. |
| `LIFEOS_VAULT_SEARCH_ORDINARY_GLOBS` | str | — | Comma-separated vault-relative globs (same syntax as `LIFEOS_VAULT_INDEX_EXCLUDE_GLOBS`, including `!` entries). A note under a `LIFEOS_VAULT_NO_PEOPLE_PATHS` folder that matches ranks as an ordinary search result instead of bulk content. It still creates no people, links, interactions, or source entities. Takes effect without reindexing. |
| `LIFEOS_VAULT_VECTOR_EXCLUDE_GLOBS` | str | — | Comma-separated vault-relative globs (`!` entries remove matches) of notes found by keyword only. They are chunked into the BM25 index but not embedded, and the next index run (the 15-minute job or `scripts/sync_vault_reindex.py --execute`; no `--force` needed) deletes their existing Chroma chunks, changed or not. Removing a glob embeds those notes again on the next run. BM25 then holds more chunks than Chroma by design. |
| `LIFEOS_VAULT_INDEX_EXCLUDE_GLOBS` | str | `Work/ML/Personas/**,Personal/Personas/**,**/_system/**` | Comma-separated vault-relative globs (`*`, `**`, `?`; case-insensitive; an entry starting with `!` removes matches, so `Work/**,!Work/Keep/**` leaves out `Work` except `Work/Keep`, and a list of only `!` entries matches nothing) kept out of the index and out of vault search, `read_vault_file` and `list_vault`. Files already indexed under them are removed at the next index run, and search drops their chunks before then. Empty excludes nothing; `_`-prefixed folders stay excluded regardless. |
| `LIFEOS_VAULT_INDEX_BUDGET_MINUTES` | int | `30` | Time budget for the nightly vault reindex. When it runs out the run saves its place and ends normally, and the remaining files wait for the next run. `0` turns it off. A manual `sync_vault_reindex.py` is unbudgeted unless given `--budget-minutes`. |
| `LIFEOS_VAULT_MTIME_TRUSTED_AFTER` | date | — | For undated notes, trust the file's mtime as the interaction date only when the mtime is strictly later than this `YYYY-MM-DD` cutoff; otherwise the note falls back to the 1970 "undated" sentinel. Set to a date after your last bulk migration (clone/restore/mass-rename) so migration-era mtimes don't show up as recent activity. Leave unset to keep all undated notes on the sentinel. Read directly from the environment by `api/services/indexer.py` (not a Pydantic Setting). |

## Vault Taxonomy

`config/vault_taxonomy.yaml` is the committed, generic controlled vocabulary for vault tagging: `doc_types`, `domains`, `topics` (each `parent/child` with a one-line description, the parent being a declared domain), and `project_sources` (kinds of live lists project names come from). It carries a `version` string.

Two more maps turn the operator's own labels into evidence. `type_doc_types` maps a frontmatter `type:` value to a document type (`meeting`, `journal`, `transcript`, ...). `tag_topics` maps a human tag to a topic (`1-1`, `hiring`, `recipes`, ...). Keys are case-insensitive and ignore a leading `#`; every target must be a declared document type or topic, otherwise loading raises `TaxonomyError`. A committed mapping whose target the local override removed is dropped with a warning instead; a mapping the override itself declares must resolve. Both maps are part of `vocab_version`, so editing one re-tags the notes on the next tagging run.

`config/vault_taxonomy.local.yaml` is an optional operator override that version control ignores (see `config/vault_taxonomy.local.yaml.example`). It is merged over the committed file at load: list entries are added, topics are replaced by name, `type_doc_types` and `tag_topics` entries are added or replaced by key, and a `remove:` mapping (facet to values, or map keys) deletes entries.

`api.services.vault_taxonomy.load_taxonomy()` returns the merged facets and `vocab_version`, the first 12 hex characters of the SHA-256 of the merged content in canonical form (sorted keys and lists). Formatting and ordering changes keep the version; any vocabulary change alters it. Loading raises `TaxonomyError` for duplicate values within a facet, a topic that is not `parent/child`, or a topic whose parent is not a declared domain. `scripts/taxonomy_bootstrap.py` proposes topics for the operator to edit into the override file.

## Gmail Send Safety

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_GMAIL_DRAFT_SEND_COOLDOWN_SECONDS` | int | `300` | Cooling-off window for LifeOS-created Gmail drafts when the caller does not provide an exact different `X-LifeOS-Turn-ID` on send. During this window, `POST /api/gmail/send` refuses the send with HTTP 409 and asks the caller to obtain user confirmation. |
| `LIFEOS_GMAIL_DRAFT_LEDGER_MAX_TURN_TAGGED_ROWS` | int | `10000` | Cap on turn-tagged rows kept in the Gmail draft send-gate ledger (`data/gmail_draft_ledger.db`). A same-turn-id send is refused regardless of age, so these rows are never pruned by time — only the oldest are evicted once this count is exceeded, bounding the ledger's size without letting the guarantee expire on a timer. |

The ledger also keeps a sibling marker file, `data/gmail_draft_ledger.db.initialized`, next to the database. If the `.db` file goes missing while the marker survives (e.g. it was deleted or a partial backup restored it without the ledger), LifeOS treats that as lost safety-gate data and refuses every Gmail send with HTTP 409 for one `LIFEOS_GMAIL_DRAFT_SEND_COOLDOWN_SECONDS` window, then resumes normal behavior automatically. Deleting both files together (or neither existing yet, e.g. a fresh install) is read as "nothing to distrust" and is not restricted.

## Multi-Account Sync

All work toggles default to `false` — work data is not indexed unless explicitly enabled.

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_SYNC_WORK_GMAIL` | bool | `false` | Enable work Gmail sync. |
| `LIFEOS_SYNC_WORK_CALENDAR` | bool | `false` | Enable work Calendar sync. |
| `LIFEOS_SYNC_WORK2_GMAIL` | bool | `false` | Enable second work Gmail. |
| `LIFEOS_SYNC_WORK2_CALENDAR` | bool | `false` | Enable second work Calendar. |
| `LIFEOS_SYNC_SLACK` | bool | `false` | Enable Slack sync. |

## Photos

Thumbnails need no setting: the Apple Data Agent export stages them under `data/apple-imports/photos_thumbnails/` and the API serves them from there. See [operations.md](operations.md#photo-thumbnails-and-on-demand-originals).

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_PHOTOS_PATH` | path | `~/Pictures/Photos Library.photoslibrary` | Apple Photos library path. Read by the Apple Data Agent on macOS (see [ADR-010](../adr/010-apple-data-agent.md)). |
| `LIFEOS_PHOTOS_ORIGIN_SSH_HOST` | str | *(empty: off)* | SSH target (`host` or `user@host`, a name from `~/.ssh/config` works) of the Mac that holds the Photos library. When set, the CRM photo viewer can show larger previews and download originals on demand by running `scripts/photos_origin_helper.py` there over SSH. The API's user needs non-interactive key access to that host (`BatchMode`). A value starting with `-` or containing whitespace is rejected. |
| `LIFEOS_PHOTOS_ORIGIN_REPO_PATH` | path | `~/Code/LifeOS` | Path of the LifeOS checkout on that Mac (the helper script is run from there); a leading `~` is expanded by the Mac's shell. |
| `LIFEOS_APPLE_EXPORT_AGENT_LABEL` | str | `the export agent` | Name for the Apple Data Agent machine used in staleness/failure alerts from `scripts/apple_data_import.py` (e.g. `Mac Mini`, `my MacBook`). Generic default since the export agent's hardware is installer-specific. |

## Fitness & Health

Apple Health/Fitness ingestion. See [apple-health.md](apple-health.md) for the end-to-end flow.

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_HEALTH_EXPORT_PATH` | path | `data/apple-imports/health.json` | Path to the Apple Health export JSON written by the iOS Shortcut. Imported nightly. Point at a synced location (e.g. `~/Code/Sync/health/health.json`) for automation. |
| `LIFEOS_HEALTH_INGEST_TOKEN` | str | — | Bearer token for `POST /api/fitness/health/ingest` (the HealthBridge app's POST delivery mode). Empty disables the endpoint (503). Generate with `openssl rand -hex 32`. |
| `LIFEOS_FITNESS_SHEET_ID` | str | — | Google Sheet ID to mirror the workout log into (optional; mirror is off if unset). Requires the read-write Sheets OAuth scope — re-run the Google auth flow after enabling. |

## Home — eero

Pause/resume household internet access. See [home-eero.md](home-eero.md) for the end-to-end flow.

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_EERO_SESSION_TOKEN` | str | — | eero session token, used when the gitignored `data/home/eero_session.json` state file is absent or empty. The state file takes precedence and is what a refreshed token is persisted back to (`scripts/eero_login.py` seeds it). Every `/api/home/eero/*` route returns 503 until a token is available from either source. |

## Journal Ring Ingest

A capture device (e.g. the Pebble Index ring) posts transcriptions here. See [journal-ring-ingest.md](journal-ring-ingest.md) for the endpoint contract.

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_JOURNAL_INGEST_TOKEN` | str | — | Bearer token for `POST /api/journal/ingest` (a capture device's transcription webhook). Empty disables the endpoint (503). Generate with `openssl rand -hex 32`. |
| `LIFEOS_PEBBLE_CAPTURE_ENABLED` | bool | `false` | Start the local-only consumer for validated Pebble v1 archive frames. |
| `LIFEOS_PEBBLE_CAPTURE_APPLY` | bool | `false` | Permit Pebble filing effects after classification-only validation; false records plans without creating tasks or schedules. |
| `LIFEOS_PEBBLE_CAPTURE_DIR` | str | `LifeOS/Log/Pebble` | Producer-owned Pebble archive directory under the vault. |
| `LIFEOS_PEBBLE_CAPTURE_SCAN_SECONDS` | int | `60` | Startup/periodic recovery scan interval, seconds (minimum `10`). |
| `LIFEOS_PEBBLE_FRAME_KEY_FILE` | str | — | Path to the shared HMAC key the Pebble receiver signs capture frames with (`PEBBLE_FRAME_KEY_FILE` on the receiver). Must be readable only by the service user. Unset: frames are read without signature checks. See [pebble-capture.md](pebble-capture.md). |
| `LIFEOS_PEBBLE_REQUIRE_FRAME_SIGNATURE` | bool | `false` | Act only on frames whose signature verifies against `LIFEOS_PEBBLE_FRAME_KEY_FILE`, or on unsigned frames whose capture the ledger has already planned. |
| `LIFEOS_PEBBLE_HANDOFF_PHRASE` | str | — | A capture opening with this phrase is piped to the hand-off command instead of filed. Empty disables. See [pebble-capture.md](pebble-capture.md#addressed-captures-hand-off). |
| `LIFEOS_PEBBLE_HANDOFF_COMMAND` | str | — | Command that receives an addressed capture's message on stdin (shell-style words, no shell). Empty disables. |

## Host Routes and Dependencies

Read directly from the environment by `scripts/setup-tailscale.sh` and `scripts/infra-watchdog.sh` (not `config/settings.py` fields). See [operations.md](operations.md#host-routes-and-dependencies).

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_TAILSCALE_ROUTES_FILE` | path | `config/tailscale-routes.local` | Operator-local file declaring extra tailnet routes, one `https=<port> path=<path> target=<url>` per line. Absent means only the LifeOS route is applied. |
| `LIFEOS_TAILSCALE_ALLOW_FUNNEL` | bool | `false` | Permit `funnel=on` route lines (publishes that route to the public internet). Without it such a line is applied privately and reported. Never honoured on the LifeOS port (443). |
| `LIFEOS_PEBBLE_HEALTH_URL` | str | — | Health endpoint of the Pebble receiver. Unset skips the check; 3 consecutive failures alert. |
| `LIFEOS_EXPECT_OBSIDIAN_SYNC` | bool | `false` | When `true`, the infra watchdog relaunches Obsidian if it is not running and alerts if it stays down. |
| `LIFEOS_OBSIDIAN_LAUNCH_CMD` | str | `systemd-run --user --collect --unit=obsidian-session-$(date +%s) snap run obsidian` | Command (run through `bash -c`) that launches Obsidian in the user session. |
| `LIFEOS_INFRA_ALERT_COOLDOWN_MIN` | int | `360` | Minutes between repeat Telegram alerts of the same kind from the infra watchdog. |

## Notifications

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_ALERT_EMAIL` | str | — | Destination for CRITICAL alerts (immediate) and the nightly health digest. |

## Third-party Services

### Slack

| Variable | Type | Default | Sets |
|---|---|---|---|
| `SLACK_CLIENT_ID` | str | — | Slack OAuth app client ID (full OAuth flow). |
| `SLACK_CLIENT_SECRET` | str | — | Slack OAuth app client secret. |
| `SLACK_REDIRECT_URI` | str | — | Slack OAuth redirect URL (e.g., `http://localhost:8000/api/crm/slack/callback`). |
| `SLACK_USER_TOKEN` | str | — | Direct user OAuth token (`xoxp-...`) — alternative to the full OAuth flow. |
| `SLACK_TEAM_ID` | str | — | Workspace ID. |

### Telegram

| Variable | Type | Default | Sets |
|---|---|---|---|
| `TELEGRAM_BOT_TOKEN` | str | — | Bot token from `@BotFather`. |
| `TELEGRAM_CHAT_ID` | str | — | Your chat ID (find via `/getUpdates`). |
| `TELEGRAM_PRIMARY_LISTENER_ENABLED` | bool | `true` | `false` stops LifeOS polling this bot's updates (send-only) while the scheduler and alerting keep delivering into it — for when another process already owns the one `getUpdates` poller this token allows. See [telegram-setup.md](telegram-setup.md#create-the-primary-bot). |

When both are set, Telegram becomes a conversational client (full chat pipeline), the scheduled-reminder delivery channel, and the alerting destination.

**Telegram bot commands** (`@your-bot`):

| Command | Description |
|---|---|
| `/new` | Start a new conversation (clears context). |
| `/status` | Check LifeOS server health. |
| `/claude <task>` (alias `/claude`) | Run a task with Claude Code orchestrator (see [claude-code-orchestration.md](claude-code-orchestration.md)). |
| `/claude_status` | Check active Claude Code session. |
| `/claude_cancel` | Cancel active Claude Code session. |
| `/codex <task>` | Run a task with the Codex CLI (sibling surface, ChatGPT-plan billed). |
| `/codex_status` | Check active Codex session. |
| `/codex_cancel` | Cancel active Codex session. |
| `/help` | Show available commands. |

Natural-language messages run through the chat pipeline (search, synthesis, tools).

**Specialized bots** (optional) are separate `@BotFather` bots registered in [`config/telegram_bots.json`](../../config/telegram_bots.json), each with a persona in `config/personas/`. Leave a bot's token unset to not run it. `*_CHAT_ID` is optional and defaults to `TELEGRAM_CHAT_ID`.

| Variable | Bot | Kind |
|---|---|---|
| `TELEGRAM_FITNESS_BOT_TOKEN` / `TELEGRAM_FITNESS_CHAT_ID` | `fitness` | Pure chat — clinical training/nutrition logging surface. |
| `TELEGRAM_THERAPIST_BOT_TOKEN` / `TELEGRAM_THERAPIST_CHAT_ID` | `therapist` | Pure chat — advice-oriented surface grounded in therapy notes. |
| `TELEGRAM_DOCTOR_BOT_TOKEN` / `TELEGRAM_DOCTOR_CHAT_ID` | `doctor` | **Orchestration** — self-repair surface that files an issue and ships a fix. See [doctor-bot.md](doctor-bot.md). |
| `TELEGRAM_FINANCE_BOT_TOKEN` / `TELEGRAM_FINANCE_CHAT_ID` | `finance` | Pure chat — financial-planning surface grounded in the investments snapshot + Monarch. |
| `TELEGRAM_JOURNAL_BOT_TOKEN` / `TELEGRAM_JOURNAL_CHAT_ID` | `journal` | Pure chat — captures disjointed fragments into `LifeOS/Log/Journal/`, never `Personal/Journal/`. |

### Dailies Journal Source

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_DAILIES_DATABASE_URL` | str (secret) | — | Postgres connection string for Home's read-only `home_dailies_reader` role, read when `config/gsheet_sync.yaml` sets `dailies_db: {enabled: true}`. Keep it in `.env` only, never in git. Use TLS with certificate checks and an explicit CA bundle path, e.g. `sslmode=verify-full&sslrootcert=/etc/ssl/certs/ca-certificates.crt` on Debian/Ubuntu (macOS needs its own bundle path); psycopg's bundled libpq can't find the system store with `sslrootcert=system`. Unset means the source is skipped and no journal note is touched. See [journal-analytics.md](../specs/product/journal-analytics.md#data-source). |

### Day Context (Dailies suggestions)

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_DAY_CONTEXT_DATABASE_URL` | str (secret) | — | Postgres connection string for Home's `home_day_context_writer` role, which the day-context job writes `home_day_context` with. Keep it in `.env` only. Use the same TLS options as `LIFEOS_DAILIES_DATABASE_URL`. Unset disables the job. The job also needs `LIFEOS_DAILIES_DATABASE_URL` (for the subject). See [day-context.md](day-context.md). |
| `LIFEOS_PENDANT_FEED_URL` | str | `http://127.0.0.1:9796/pendant/feed` | Base URL of the pendant-direct feed the job reads day signals from. |
| `LIFEOS_PENDANT_FEED_TOKEN` | str (secret) | — | Bearer token for that feed. Empty reads `LIFEOS_PENDANT_FEED_TOKEN_FILE`. |
| `LIFEOS_PENDANT_FEED_TOKEN_FILE` | str | `~/.config/pendant-direct/token` | File holding the feed token. |

### Pendant In-Person Interactions

The `pendant_interactions` sync reads the same feed (`LIFEOS_PENDANT_FEED_URL` and its token). With no token and no token file it is skipped. See [data-and-sync.md § In-Person Source Type](../specs/technical/data-and-sync.md#in-person-source-type).

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_PENDANT_INTERACTIONS_WINDOW_DAYS` | int | `14` | Days, ending today, that each run recomputes. Rows for those days that the feed does not support are removed. |
| `LIFEOS_PENDANT_MATCH_SCORE_MARGIN` | float | `0.05` | Added to the feed's `match_threshold` to form the score a voiceprint-matched speaker must reach to count. |
| `LIFEOS_PENDANT_MATCH_MIN_SPEECH_SECONDS` | float | `60` | Seconds a voiceprint-matched person must speak across a day's counted conversations for them to count. |
| `LIFEOS_PENDANT_NOTE_PATH` | str | `Pendant/Raw/{day}.md` | Vault-relative path of a day's Pendant note, which each row links to. `{day}` is `YYYY-MM-DD`. |

### Likely-Present Message Reading

`GET /api/crm/people/likely-present` ranks who the wearer was probably with from interaction metadata, and answers from metadata alone by default. Message reading is opt in.

**Enabling `LIFEOS_LIKELY_PRESENT_READ_MESSAGES` sends text to the remote provider.** For up to five top candidates per request, the iMessage and WhatsApp messages exchanged with the candidate from six hours before the window through its end go to the provider set in [OpenAI-compatible Remote Provider](#openai-compatible-remote-provider) (`LIFEOS_REMOTE_LLM_*`), and only a yes/maybe/no judgment comes back. The endpoint never uses the Anthropic API for this, never logs message text and never returns it. It does nothing unless a remote provider is also configured.

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_LIKELY_PRESENT_READ_MESSAGES` | bool | `false` | Turns on the message judgment described above. |
| `LIFEOS_LIKELY_PRESENT_TITLE_NAMES` | bool | `true` | Counts people named in nearby calendar event titles (events with no invitees included) toward the ranking, only for events that say the wearer was there (created by the wearer, or a person's invite the wearer accepted). |
| `LIFEOS_LIKELY_PRESENT_LLM_TIMEOUT` | float | `8` | Seconds the endpoint waits for the provider's judgments before answering from metadata alone. |

### Monarch Money

| Variable | Type | Default | Sets |
|---|---|---|---|
| `MONARCH_EMAIL` | str | — | Monarch Money login email. |
| `MONARCH_PASSWORD` | str | — | Monarch Money password. |
| `MONARCH_MFA_SECRET_KEY` | str | — | Base32 TOTP setup key for the account's two-factor login. When set, an expired session re-logs in unattended; when unset, re-auth needs a code (see [operations.md](operations.md)). |
| `LIFEOS_MONARCH_VAULT_DIR` | path | `Personal/Finance/Monarch` | Vault-relative folder where the monthly Monarch summary (`YYYY-MM.md`) lands. |

Auth tokens are cached at `data/monarch_session.pickle` after first login. Re-authenticate when the token expires (401/525) per the steps in the root [AGENTS.md § Monarch Money](../../AGENTS.md#monarch-money-financial-data).

Both `MONARCH_EMAIL`/`MONARCH_PASSWORD` unset AND no cached session at `data/monarch_session.pickle` means Monarch isn't configured — the nightly sync records it as skipped rather than failed. Any other failure (bad session, wrong password, network) still fails the run.

### Investments Snapshot

| Variable | Type | Default | Sets |
|---|---|---|---|
| `LIFEOS_INVESTMENTS_SYNC_DIR` | path | `~/Code/Sync/investments` | Directory `summary.json`/`portfolio.json` are read from by the investments API route and the `search_finances` "investments" chat tool action. |
| `LIFEOS_INVESTMENTS_DIR` | path | `~/Code/Personal/investments` | Checkout of nbramia/investments on this host; `/api/investments/today` and `/movers` run its `day_digest.py` and `movers.py` with its venv. |

This directory is populated by a separate Schwab export pipeline outside this repo, not by LifeOS itself. Without that pipeline (or with this unset and the default directory absent), the API route and chat tool both report a clean "not synced yet" — there is no error and nothing else to configure.

## Configuration Files

A handful of operator-tunable files live alongside the env vars. All are gitignored.

| File | Purpose |
|---|---|
| `config/people_dictionary.json` | Nickname/alias lookup (e.g., `"Al": "Alex"`). Restart server after edits. Template at `config/people_dictionary.example.json`. |
| `config/relationship_overrides.json` | Force relationship strength/circle for specific person UUIDs. Template at `config/relationship_overrides.example.json`. |
| `config/employment_history.json` | Your employers: name, email domains, start and end dates, vault folders. Reading a first-name mention, a work note's employer comes from its folder or date. Without the file that signal stays silent and everything else still works. Template at `config/employment_history.example.json`. |
| `config/family_members.json` | Family member person UUIDs for special handling. Template at `config/family_members.example.json`. |
| `config/crm_settings.yaml` | CRM-side tunables (filters, dashboards). |
| `config/gdoc_sync.example.yaml`, `config/gsheet_sync.example.yaml` | Templates for Google Docs/Sheets sync configs. |
| `config/telegram_bots.local.json` | Optional per-install override of the tracked `config/telegram_bots.json` template — when present, it *replaces* the template entirely (not a merge), so this install's persona-bot selection is a local choice, not a change to a shared repo file. See [telegram-setup.md](telegram-setup.md#specialized-persona-bots). |

## Data Directory

Default: `data/` (gitignored). Holds personal data — back it up regularly, never commit. See [data-and-sync.md](../specs/technical/data-and-sync.md#data-stores) for the full store layout.

## Person ID Durability

When configuring overrides by person (strength, circle, tags), use **PersonEntity UUIDs**, not names — names change (renames, typos, merges); UUIDs are immutable. Find a UUID via:

```bash
curl "http://localhost:8000/api/crm/people?q=PersonName" | jq '.people[0].id'
```

## Example `.env`

A minimal `.env` that boots LifeOS in its `anthropic`-backend default mode:

```bash
# Required
LIFEOS_VAULT_PATH=~/Notes

# LLM Backend (default is `anthropic` — switch to `local` once you have llama-server running)
# LIFEOS_LLM_BACKEND=local
# ANTHROPIC_API_KEY=sk-ant-your-key-here       # required for anthropic backend

# Identity
LIFEOS_USER_NAME=YourName
LIFEOS_WORK_DOMAIN=yourcompany.com
LIFEOS_TIMEZONE=America/New_York

# Notifications
LIFEOS_ALERT_EMAIL=you@example.com

# Slack (optional)
# SLACK_USER_TOKEN=xoxp-your-token
# SLACK_TEAM_ID=T02XXXXX

# Telegram (optional, enables conversational client)
# TELEGRAM_BOT_TOKEN=your-bot-token
# TELEGRAM_CHAT_ID=your-chat-id

# Monarch Money (optional)
# MONARCH_EMAIL=you@example.com
# MONARCH_PASSWORD=your-password
```

## Related Documents

- [Installation](installation.md) — Initial setup; points back here for env-var reference.
- [First Run](first-run.md) — Post-install verification.
- [Voice Setup](voice-setup.md) — The `/chat` Agent/Hermes text-backend toggle and voice dock that the vars above configure.
- [Agent Worker Setup](agent-worker-setup.md) — Operator setup for the agent worker; references many of the `LIFEOS_AGENT_*` vars above in operator-flow context.
- [Claude Code Orchestration](claude-code-orchestration.md) — `/claude` setup; references the `LIFEOS_CLAUDE_*` vars in operator-flow context.
- [Journal Ring Ingest](journal-ring-ingest.md) — `LIFEOS_JOURNAL_INGEST_TOKEN` in operator-flow context.
- [Pebble Capture Filing](pebble-capture.md) — Framed archive recovery and safe activation procedure.
- [Doctor Bot](doctor-bot.md) — The self-repair orchestration bot; setup of its `TELEGRAM_DOCTOR_*` vars and the repair flow.
- [ADR-009: LIFEOS_LLM_BACKEND toggle](../adr/009-llm-backend-toggle.md) — Why the synthesis backend is operator-configurable.
- [ADR-024: Remote provider as a third backend value](../adr/024-remote-llm-backend.md) — Why `remote` can be the standing default, not just a per-turn pick.
- [ADR-019: A Turn's Lifetime Is Owned by the Server](../adr/019-turn-owned-by-server.md) — Why `LIFEOS_DETACHED_TURN_TIMEOUT_SECONDS` exists.
- [ADR-012: Embedding Pipeline](../adr/012-embedding-pipeline.md) — Why `LIFEOS_EMBEDDING_MODEL` is overridable; the OOM-protection knobs.
- [API Reference](../specs/product/api-reference.md) — Gmail send endpoint behavior controlled by the draft send cooldown.
- [Observability](../specs/technical/observability.md) — Perf tracing, route timing, and alerting behavior controlled by the vars documented above
- [`config/settings.py`](../../config/settings.py) — The source of truth; this guide should track it.
