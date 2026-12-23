"""Tests for the Claude Code CLI session ingest adapter.

All fixtures are synthetic — real Claude Code transcripts can contain
secrets, code, and PII, and are explicitly out of scope for the test
suite for privacy reasons.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from api.services.claude_code import session_ingest as cc


# ---------------------------------------------------------------------------
# Helpers — build a synthetic Claude Code projects dir on disk
# ---------------------------------------------------------------------------


def _write_jsonl(path: Path, lines: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for d in lines:
            f.write(json.dumps(d) + "\n")


def _now_iso(offset: float = 0.0) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(time.time() + offset, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _assistant_event(text: str = "ok", tool_uses: list[dict] | None = None,
                     usage: dict | None = None, ts_offset: float = 0.0,
                     model: str = "claude-sonnet-4-6") -> dict:
    content: list[dict] = [{"type": "text", "text": text}]
    for tu in tool_uses or []:
        content.append({"type": "tool_use", **tu})
    return {
        "type": "assistant",
        "timestamp": _now_iso(ts_offset),
        "message": {
            "role": "assistant",
            "model": model,
            "content": content,
            "usage": usage or {
                "input_tokens": 100,
                "output_tokens": 50,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
            },
        },
    }


def _user_event(text: str = "hi", tool_results: list[dict] | None = None, ts_offset: float = 0.0) -> dict:
    content: list[dict]
    if tool_results is not None:
        content = []
        for tr in tool_results:
            content.append({"type": "tool_result", **tr})
        msg_content: object = content
    else:
        msg_content = text
    return {
        "type": "user",
        "timestamp": _now_iso(ts_offset),
        "message": {"role": "user", "content": msg_content},
    }


def _noise_events() -> list[dict]:
    return [
        {"type": "mode", "mode": "normal"},
        {"type": "permission-mode", "permissionMode": "default"},
        {"type": "ai-title", "aiTitle": "test session"},
        {"type": "last-prompt", "lastPrompt": "x"},
        {"type": "worktree-state"},
        {"type": "file-history-snapshot", "snapshot": {}},
        {"type": "queue-operation", "operation": "x"},
        {"type": "attachment", "attachment": {}},
        {"type": "pr-link"},
    ]


# ---------------------------------------------------------------------------
# Path traversal protection
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_validate_session_id_rejects_traversal():
    for bad in ["", "..", "../etc", "a/b", "a\\b", "a..b", "../../etc/passwd"]:
        with pytest.raises(ValueError):
            cc.validate_session_id(bad)


@pytest.mark.unit
def test_validate_session_id_accepts_cc_prefix():
    raw = cc.validate_session_id("cc:abc-123-def")
    assert raw == "abc-123-def"


@pytest.mark.unit
def test_validate_session_id_accepts_subagent_synthetic():
    # Subagent ids look like cc:<parent>:agent:<tool_use_id>
    raw = cc.validate_session_id("cc:abc-123:agent:tu_456")
    assert raw == "abc-123:agent:tu_456"


# ---------------------------------------------------------------------------
# Project key decoding
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_decode_project_key():
    assert cc.decode_project_key("-home-user-Code-LifeOS") == "/home/user/Code/LifeOS"
    assert cc.decode_project_key("") == ""
    assert cc.basename_for("/home/user/Code/LifeOS") == "LifeOS"


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_discover_sessions_walks_projects(tmp_path: Path):
    proj_a = tmp_path / "-home-syn-Code-A"
    proj_b = tmp_path / "-home-syn-Code-B"
    _write_jsonl(proj_a / "session-a.jsonl", [_user_event("hello")])
    _write_jsonl(proj_b / "session-b.jsonl", [_user_event("hi")])

    metas = cc.discover_sessions(projects_dir=tmp_path)
    ids = sorted(m.raw_session_id for m in metas)
    assert ids == ["session-a", "session-b"]
    assert all(m.session_id.startswith("cc:") for m in metas)
    decoded = {m.raw_session_id: m.decoded_cwd for m in metas}
    assert decoded["session-a"] == "/home/syn/Code/A"


@pytest.mark.unit
def test_discover_respects_lookback_days(tmp_path: Path):
    proj = tmp_path / "-home-syn-Code-A"
    fresh = proj / "fresh.jsonl"
    stale = proj / "stale.jsonl"
    _write_jsonl(fresh, [_user_event("recent")])
    _write_jsonl(stale, [_user_event("old")])
    # Backdate the stale file's mtime by 30 days.
    old_ts = time.time() - 30 * 86_400
    os.utime(stale, (old_ts, old_ts))

    metas = cc.discover_sessions(projects_dir=tmp_path, lookback_days=7)
    raw_ids = [m.raw_session_id for m in metas]
    assert raw_ids == ["fresh"]


@pytest.mark.unit
def test_discover_skips_non_jsonl_and_state_subdirs(tmp_path: Path):
    proj = tmp_path / "-home-syn-Code-A"
    _write_jsonl(proj / "s1.jsonl", [_user_event("x")])
    # Same-named subdir holds working state, not transcript data.
    (proj / "s1").mkdir()
    (proj / "s1" / "task.json").write_text("{}")
    metas = cc.discover_sessions(projects_dir=tmp_path)
    assert [m.raw_session_id for m in metas] == ["s1"]


# ---------------------------------------------------------------------------
# Event normalization
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_normalize_filters_noise_event_types():
    for raw in _noise_events():
        assert cc.normalize_event(raw) is None


@pytest.mark.unit
def test_normalize_assistant_event_extracts_text_thinking_tool_uses():
    raw = {
        "type": "assistant",
        "timestamp": _now_iso(),
        "message": {
            "model": "claude-sonnet-4-6",
            "content": [
                {"type": "thinking", "thinking": "let me think"},
                {"type": "text", "text": "hello"},
                {"type": "tool_use", "id": "tu_1", "name": "Bash", "input": {"command": "ls"}},
            ],
            "usage": {"input_tokens": 200, "output_tokens": 80,
                      "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
        },
    }
    ev = cc.normalize_event(raw)
    assert ev is not None
    assert ev["kind"] == "assistant_message"
    payload = ev["payload"]
    assert payload["text"] == "hello"
    assert payload["thinking_chars"] == len("let me think")
    assert payload["tool_uses"] == [{"id": "tu_1", "name": "Bash", "input_keys": ["command"]}]
    assert payload["usage"]["input_tokens"] == 200


@pytest.mark.unit
def test_normalize_user_event_with_tool_results_becomes_tool_result_kind():
    raw = _user_event(tool_results=[
        {"tool_use_id": "tu_1", "is_error": False,
         "content": [{"type": "text", "text": "ok"}]},
    ])
    ev = cc.normalize_event(raw)
    assert ev is not None
    assert ev["kind"] == "tool_result"
    assert ev["payload"]["tool_results"][0]["tool_use_id"] == "tu_1"
    assert ev["payload"]["tool_results"][0]["is_error"] is False


@pytest.mark.unit
def test_normalize_user_plain_text_becomes_user_message():
    ev = cc.normalize_event(_user_event(text="hello"))
    assert ev is not None
    assert ev["kind"] == "user_message"
    assert ev["payload"]["text"] == "hello"


@pytest.mark.unit
def test_payload_truncation_at_240_chars():
    big = "x" * 1000
    ev = cc.normalize_event(_user_event(text=big))
    assert ev is not None
    assert len(ev["payload"]["text"]) <= 240
    assert ev["payload"]["text"].endswith("…")


# ---------------------------------------------------------------------------
# Cost rollup
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_parse_session_sums_tokens_and_cost(tmp_path: Path):
    proj = tmp_path / "-home-syn-Code-A"
    path = proj / "s-cost.jsonl"
    _write_jsonl(path, [
        _assistant_event(usage={"input_tokens": 100, "output_tokens": 50,
                                "cache_creation_input_tokens": 200,
                                "cache_read_input_tokens": 1000}),
        _assistant_event(usage={"input_tokens": 50, "output_tokens": 25,
                                "cache_creation_input_tokens": 0,
                                "cache_read_input_tokens": 500}),
    ])
    metas = cc.discover_sessions(projects_dir=tmp_path)
    meta, _ = cc.parse_session(metas[0])
    assert meta.total_input_tokens == 150
    assert meta.total_output_tokens == 75
    assert meta.total_cache_creation_tokens == 200
    assert meta.total_cache_read_tokens == 1500
    # Cost matches the agent worker's cache-aware pricing.
    # Sonnet rates: $3/M input, $15/M output. cache_creation
    # is 1.25× input ($3.75/M); cache_read is 0.10× input ($0.30/M).
    # Msg 1: 100*3e-6 + 50*15e-6 + 200*3.75e-6 + 1000*0.30e-6
    #      = 0.0003 + 0.00075 + 0.00075 + 0.0003 = 0.00210
    # Msg 2: 50*3e-6 + 25*15e-6 + 0 + 500*0.30e-6
    #      = 0.00015 + 0.000375 + 0.00015 = 0.000675
    # Total: 0.002775
    assert meta.total_dollars == pytest.approx(0.002775, rel=1e-3)
    assert meta.unpriced is False


@pytest.mark.unit
def test_parse_session_prices_each_message_at_its_long_prompt_tier(tmp_path: Path):
    """Each assistant message is one request: a Haiku 5.5 message over
    100K input tokens is billed at the long-prompt rate ($0.50/$2.50 per
    Mtok), and a short one in the same session at the standard rate."""
    proj = tmp_path / "-home-syn-Code-T"
    path = proj / "s-tier.jsonl"
    _write_jsonl(path, [
        _assistant_event(model="claude-haiku-5-5", usage={
            "input_tokens": 150_000, "output_tokens": 1_000,
            "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}),
        _assistant_event(model="claude-haiku-5-5", usage={
            "input_tokens": 10_000, "output_tokens": 1_000,
            "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}),
    ])
    metas = cc.discover_sessions(projects_dir=tmp_path)
    meta, _ = cc.parse_session(metas[0])
    long_msg = 150_000 * 0.50e-6 + 1_000 * 2.50e-6    # 0.0775
    short_msg = 10_000 * 0.10e-6 + 1_000 * 0.50e-6    # 0.0015
    assert meta.total_dollars == pytest.approx(long_msg + short_msg)
    assert meta.unpriced is False


@pytest.mark.unit
def test_parse_session_unknown_model_marks_unpriced_not_fallback_rate(tmp_path: Path):
    """This ingest path costs whatever model string Claude Code reports, so
    it's the call site most likely to meet a genuinely new/unrecognized
    model id first. A **record** path must not invent a number for it —
    it should cost $0.00 and flag the session `unpriced`, unlike a
    budget-estimate path which is allowed to fall back to the priciest
    known tier."""
    proj = tmp_path / "-home-syn-Code-B"
    path = proj / "s-unknown.jsonl"
    _write_jsonl(path, [
        _assistant_event(
            model="claude-opus-99-typo",
            usage={"input_tokens": 100, "output_tokens": 50,
                   "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
        ),
    ])
    metas = cc.discover_sessions(projects_dir=tmp_path)
    meta, _ = cc.parse_session(metas[0])
    assert meta.total_input_tokens == 100
    assert meta.total_output_tokens == 50
    assert meta.total_dollars == pytest.approx(0.0)
    assert meta.unpriced is True

    d = cc.to_session_dict(meta)
    assert d["unpriced"] is True
    assert d["total_dollars"] == pytest.approx(0.0)


@pytest.mark.unit
def test_parse_session_mixed_known_and_unknown_models_flags_unpriced(tmp_path: Path):
    """One unpriced turn is enough to flag the whole session, even when a
    later turn in the same session prices a known model — the reader needs
    to know the total is a lower bound, not just the last event."""
    proj = tmp_path / "-home-syn-Code-C"
    path = proj / "s-mixed.jsonl"
    _write_jsonl(path, [
        _assistant_event(
            model="claude-opus-99-typo",
            usage={"input_tokens": 100, "output_tokens": 50,
                   "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
        ),
        _assistant_event(
            model="claude-sonnet-4-6",
            usage={"input_tokens": 100, "output_tokens": 50,
                   "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
        ),
    ])
    metas = cc.discover_sessions(projects_dir=tmp_path)
    meta, _ = cc.parse_session(metas[0])
    # First turn priced $0.00 (unknown); second turn priced for real.
    assert meta.total_dollars == pytest.approx(100 * 3.0e-6 + 50 * 15.0e-6)
    assert meta.unpriced is True


@pytest.mark.unit
@pytest.mark.parametrize("model,input_rate,output_rate", [
    ("claude-opus-4-1", 15.0e-6, 75.0e-6),
    ("claude-opus-4", 15.0e-6, 75.0e-6),
    ("claude-haiku-3-5", 0.8e-6, 4.0e-6),
])
def test_retired_models_price_correctly_not_fallback(tmp_path: Path, model, input_rate, output_rate):
    """The three retired-but-still-served models must price
    at their real (higher) rate, not silently understate via the $10/$50
    fallback (which is cheaper than the Opus pair's real $15/$75)."""
    proj = tmp_path / "-home-syn-Code-D"
    path = proj / f"s-{model}.jsonl"
    _write_jsonl(path, [
        _assistant_event(
            model=model,
            usage={"input_tokens": 1000, "output_tokens": 1000,
                   "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
        ),
    ])
    metas = cc.discover_sessions(projects_dir=tmp_path)
    meta, _ = cc.parse_session(metas[0])
    assert meta.total_dollars == pytest.approx(1000 * input_rate + 1000 * output_rate)
    assert meta.unpriced is False


# ---------------------------------------------------------------------------
# Label precedence (session /rename → custom-title)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_label_prefers_custom_title_from_rename(tmp_path: Path):
    """A user `/rename` (custom-title record) wins over ai-title and prompt."""
    proj = tmp_path / "-home-syn-Code-A"
    path = proj / "s-rename.jsonl"
    _write_jsonl(path, [
        _user_event("debug the flaky payment webhook for a while"),
        {"type": "ai-title", "aiTitle": "Payment webhook debugging", "sessionId": "x"},
        {"type": "custom-title", "customTitle": "chat-integration", "sessionId": "x"},
    ])
    meta, _ = cc.parse_session(cc.discover_sessions(projects_dir=tmp_path)[0])
    assert meta.label == "chat-integration"


@pytest.mark.unit
def test_label_falls_back_to_ai_title(tmp_path: Path):
    """With no /rename, the CLI's ai-title beats the raw last prompt."""
    proj = tmp_path / "-home-syn-Code-A"
    path = proj / "s-aititle.jsonl"
    _write_jsonl(path, [
        _user_event("debug the flaky payment webhook for a while"),
        {"type": "ai-title", "aiTitle": "Payment webhook debugging", "sessionId": "x"},
    ])
    meta, _ = cc.parse_session(cc.discover_sessions(projects_dir=tmp_path)[0])
    assert meta.label == "Payment webhook debugging"


@pytest.mark.unit
def test_label_latest_custom_title_wins(tmp_path: Path):
    """A later /rename overrides an earlier one."""
    proj = tmp_path / "-home-syn-Code-A"
    path = proj / "s-rerename.jsonl"
    _write_jsonl(path, [
        {"type": "custom-title", "customTitle": "first name", "sessionId": "x"},
        _user_event("hello"),
        {"type": "custom-title", "customTitle": "second name", "sessionId": "x"},
    ])
    meta, _ = cc.parse_session(cc.discover_sessions(projects_dir=tmp_path)[0])
    assert meta.label == "second name"


@pytest.mark.unit
def test_label_falls_back_to_last_prompt_without_titles(tmp_path: Path):
    """Unchanged behavior when there are no title records."""
    proj = tmp_path / "-home-syn-Code-A"
    path = proj / "s-plain.jsonl"
    _write_jsonl(path, [_user_event("summarize my unread emails")])
    meta, _ = cc.parse_session(cc.discover_sessions(projects_dir=tmp_path)[0])
    assert meta.label == "summarize my unread emails"


# ---------------------------------------------------------------------------
# Status inference
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_status_inference_running_when_mtime_fresh(tmp_path: Path):
    proj = tmp_path / "-home-syn-Code-A"
    path = proj / "live.jsonl"
    _write_jsonl(path, [_user_event("hi"), _assistant_event("ok")])
    # mtime is fresh (just written).
    metas = cc.discover_sessions(projects_dir=tmp_path)
    meta, _ = cc.parse_session(metas[0])
    assert meta.status == "running"


@pytest.mark.unit
def test_status_inference_inactive_when_idle(tmp_path: Path):
    proj = tmp_path / "-home-syn-Code-A"
    path = proj / "idle.jsonl"
    _write_jsonl(path, [_user_event("hi"), _assistant_event("ok")])
    # Backdate to 2h ago — past 10-min running threshold but before 24h.
    two_hours = time.time() - 7200
    os.utime(path, (two_hours, two_hours))
    metas = cc.discover_sessions(projects_dir=tmp_path)
    meta, _ = cc.parse_session(metas[0])
    assert meta.status == "inactive"


@pytest.mark.unit
def test_status_inference_completed_old_clean_session(tmp_path: Path):
    proj = tmp_path / "-home-syn-Code-A"
    path = proj / "done.jsonl"
    _write_jsonl(path, [_user_event("hi"), _assistant_event("ok")])
    # 2 days ago, no pending tool, no errors.
    old = time.time() - 48 * 3600
    os.utime(path, (old, old))
    metas = cc.discover_sessions(projects_dir=tmp_path)
    meta, _ = cc.parse_session(metas[0])
    assert meta.status == "completed"


@pytest.mark.unit
def test_status_inference_failed_old_with_error_tail(tmp_path: Path):
    proj = tmp_path / "-home-syn-Code-A"
    path = proj / "bad.jsonl"
    _write_jsonl(path, [
        _user_event("hi"),
        _assistant_event(tool_uses=[{"id": "tu_1", "name": "Bash", "input": {"command": "x"}}]),
        _user_event(tool_results=[{"tool_use_id": "tu_1", "is_error": True,
                                    "content": [{"type": "text", "text": "boom"}]}]),
    ])
    old = time.time() - 48 * 3600
    os.utime(path, (old, old))
    metas = cc.discover_sessions(projects_dir=tmp_path)
    meta, _ = cc.parse_session(metas[0])
    assert meta.status == "failed"
    assert meta.error_count == 1


# ---------------------------------------------------------------------------
# Subagent correlation (Agent / Task tool)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_subagent_tool_uses_surface_as_nested_sessions(tmp_path: Path):
    proj = tmp_path / "-home-syn-Code-A"
    path = proj / "sub.jsonl"
    _write_jsonl(path, [
        _assistant_event(tool_uses=[
            {"id": "tu_1", "name": "Agent", "input": {"prompt": "do a thing"}},
        ]),
        _user_event(tool_results=[
            {"tool_use_id": "tu_1", "is_error": False,
             "content": [{"type": "text", "text": "done"}]},
        ]),
    ])
    metas = cc.discover_sessions(projects_dir=tmp_path)
    meta, _ = cc.parse_session(metas[0])
    assert len(meta.subagents) == 1
    sa = meta.subagents[0]
    assert sa["name"] == "Agent"
    assert sa["status"] == "completed"
    assert sa["tool_use_id"] == "tu_1"


# ---------------------------------------------------------------------------
# Snapshot builder (edges between parent and synthetic subagent nodes)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_build_snapshot_emits_subagent_edges(tmp_path: Path):
    proj = tmp_path / "-home-syn-Code-A"
    _write_jsonl(proj / "s1.jsonl", [
        _assistant_event(tool_uses=[
            {"id": "tu_1", "name": "Agent", "input": {"prompt": "child task"}},
        ]),
    ])
    # Force-invalidate the cache so this test doesn't depend on test ordering.
    cc.invalidate_cache()
    sessions, edges = cc.build_snapshot(projects_dir=tmp_path, cache_ttl=0)
    ids = [s["session_id"] for s in sessions]
    assert any(":agent:tu_1" in i for i in ids)
    assert any(e["type"] == "spawn" for e in edges)


@pytest.mark.unit
def test_build_snapshot_returns_empty_when_dir_missing(tmp_path: Path):
    missing = tmp_path / "no-such-dir"
    cc.invalidate_cache()
    sessions, edges = cc.build_snapshot(projects_dir=missing, cache_ttl=0)
    assert sessions == []
    assert edges == []


# ---------------------------------------------------------------------------
# Snapshot dict shape — must match the agent-worker contract
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_to_session_dict_includes_required_fields(tmp_path: Path):
    proj = tmp_path / "-home-syn-Code-A"
    _write_jsonl(proj / "shape.jsonl", [_assistant_event("hi")])
    metas = cc.discover_sessions(projects_dir=tmp_path)
    meta, _ = cc.parse_session(metas[0])
    d = cc.to_session_dict(meta)
    for key in (
        "session_id", "status", "routing", "parent_session_id", "root_session_id",
        "started_at", "last_activity_at", "total_input_tokens", "total_output_tokens",
        "total_dollars", "label", "model_label", "last_event_kind", "tool_call_count",
        "error_count", "source", "status_inferred", "project_key", "decoded_cwd",
    ):
        assert key in d, f"missing field: {key}"
    assert d["source"] == "claude_code"
    assert d["routing"] == "claude_code"


@pytest.mark.unit
def test_to_session_dict_task_id_is_none_for_locally_scanned_session(tmp_path: Path):
    """`task_id` must never be `raw_session_id` (the Claude Code UUID) —
    leaking it in would poison the board's `sessions_by_task` join, making
    every locally scanned session look like it had a real LifeOS task link.
    A hook-registered session still gets a real task_id overlaid afterwards
    by `_apply_cli_session_to_dict` in the agents route."""
    proj = tmp_path / "-home-syn-Code-A"
    _write_jsonl(proj / "notask.jsonl", [_assistant_event("hi")])
    metas = cc.discover_sessions(projects_dir=tmp_path)
    meta, _ = cc.parse_session(metas[0])
    d = cc.to_session_dict(meta)
    assert d["task_id"] is None
    assert meta.raw_session_id  # sanity: the UUID exists, it's just not leaked


@pytest.mark.unit
def test_subagent_session_dict_task_id_is_none(tmp_path: Path):
    """`subagent_session_dict`'s task_id must never be the tool_use_id — the
    same `sessions_by_task` poisoning risk `to_session_dict` guards against."""
    proj = tmp_path / "-home-syn-Code-A"
    _write_jsonl(proj / "sub2.jsonl", [
        _assistant_event(tool_uses=[
            {"id": "tu_9", "name": "Agent", "input": {"prompt": "child task"}},
        ]),
    ])
    metas = cc.discover_sessions(projects_dir=tmp_path)
    meta, _ = cc.parse_session(metas[0])
    assert len(meta.subagents) == 1
    d = cc.subagent_session_dict(meta, meta.subagents[0])
    assert d["task_id"] is None


@pytest.mark.unit
def test_model_label_normalizes_known_models():
    assert cc.model_label("claude-haiku-4-5") == "Haiku"
    assert cc.model_label("claude-sonnet-4-6") == "Sonnet"
    assert cc.model_label("claude-opus-4-7") == "Opus"
    assert cc.model_label("") == "Claude Code"


# ---------------------------------------------------------------------------
# Reading events back by session_id
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_read_normalized_events_finds_file_by_session_id(tmp_path: Path):
    proj = tmp_path / "-home-syn-Code-A"
    _write_jsonl(proj / "lookup.jsonl", [_user_event("hi"), _assistant_event("ok")])
    events = cc.read_normalized_events("cc:lookup", projects_dir=tmp_path)
    kinds = [e["kind"] for e in events]
    assert "user_message" in kinds
    assert "assistant_message" in kinds


@pytest.mark.unit
def test_read_normalized_events_for_subagent_falls_back_to_parent(tmp_path: Path):
    proj = tmp_path / "-home-syn-Code-A"
    _write_jsonl(proj / "parent.jsonl", [_assistant_event("hi", tool_uses=[
        {"id": "tu_99", "name": "Agent", "input": {"prompt": "sub"}},
    ])])
    events = cc.read_normalized_events("cc:parent:agent:tu_99", projects_dir=tmp_path)
    assert any(e["kind"] == "assistant_message" for e in events)


@pytest.mark.unit
def test_read_normalized_events_rejects_traversal():
    with pytest.raises(ValueError):
        cc.read_normalized_events("cc:../etc/passwd", projects_dir=Path("/"))


# ---------------------------------------------------------------------------
# Subagent transcript window filtering
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_subagent_window_returns_spawn_to_result_slice(tmp_path: Path):
    """Synthetic subagent id returns only events between the spawn assistant
    turn and its matching tool_result — not the full parent transcript."""
    proj = tmp_path / "-home-syn-Code-A"
    _write_jsonl(proj / "parent.jsonl", [
        _user_event("pre-spawn user turn"),
        _assistant_event("before spawn"),
        # The spawn: assistant turn with an Agent tool_use.
        _assistant_event("spawning", tool_uses=[
            {"id": "tu_42", "name": "Agent", "input": {"prompt": "do sub"}},
        ]),
        # Subagent inline activity.
        _user_event("intermediate"),
        # Closing tool_result.
        _user_event(tool_results=[
            {"tool_use_id": "tu_42", "is_error": False,
             "content": [{"type": "text", "text": "sub done"}]},
        ]),
        # Stuff after — must NOT appear in the slice.
        _user_event("post-spawn"),
        _assistant_event("after"),
    ])
    events = cc.read_normalized_events("cc:parent:agent:tu_42", projects_dir=tmp_path)
    kinds = [e["kind"] for e in events]
    assert kinds[0] == "assistant_message"
    assert kinds[-1] == "tool_result"
    # 'post-spawn' user turn should not appear.
    texts = [(e.get("payload") or {}).get("text", "") for e in events]
    assert "post-spawn" not in texts
    # Pre-spawn user turn also excluded.
    assert "pre-spawn user turn" not in texts


@pytest.mark.unit
def test_subagent_window_returns_tail_when_result_pending(tmp_path: Path):
    """A subagent that hasn't returned yet returns spawn → end-of-file."""
    proj = tmp_path / "-home-syn-Code-A"
    _write_jsonl(proj / "parent.jsonl", [
        _user_event("user"),
        _assistant_event("spawn", tool_uses=[
            {"id": "tu_inflight", "name": "Agent", "input": {"prompt": "running"}},
        ]),
        _user_event("intermediate-1"),
        _user_event("intermediate-2"),
        # No tool_result for tu_inflight — subagent still running.
    ])
    events = cc.read_normalized_events("cc:parent:agent:tu_inflight", projects_dir=tmp_path)
    kinds = [e["kind"] for e in events]
    assert kinds == ["assistant_message", "user_message", "user_message"]


@pytest.mark.unit
def test_subagent_window_empty_when_tool_use_id_missing(tmp_path: Path):
    """Unknown tool_use_id returns no events (slice never started)."""
    proj = tmp_path / "-home-syn-Code-A"
    _write_jsonl(proj / "parent.jsonl", [
        _user_event("hi"),
        _assistant_event("ok"),
    ])
    events = cc.read_normalized_events("cc:parent:agent:tu_nonexistent", projects_dir=tmp_path)
    assert events == []


# ---------------------------------------------------------------------------
# Live-process detection (psutil)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_live_process_detection_per_cwd_topN_promotes_recent_to_running(
    tmp_path: Path, monkeypatch
):
    """Live claude process in a cwd → top-N most-recent jsonls in that cwd
    are marked authoritative-running (N = process count). Older jsonls in
    the same cwd stay inferred from mtime — this is the regression guard
    for the bug where one live session inflated every historical sibling."""
    proj = tmp_path / "-home-syn-Code-A"
    _write_jsonl(proj / "active.jsonl", [_user_event("now")])
    _write_jsonl(proj / "old-1.jsonl", [_user_event("then")])
    _write_jsonl(proj / "old-2.jsonl", [_user_event("then")])
    # Backdate the old sessions past the mtime threshold so heuristic says completed.
    old = time.time() - 48 * 3600
    os.utime(proj / "old-1.jsonl", (old - 100, old - 100))
    os.utime(proj / "old-2.jsonl", (old - 200, old - 200))

    # 1 live `claude` process in this project — only the most-recent jsonl
    # should be promoted to running.
    monkeypatch.setattr(
        cc, "live_claude_cwd_counts",
        lambda now=None: {"/home/syn/Code/A": 1},
    )
    cc.invalidate_cache()
    cc.invalidate_process_cache()

    sessions, _ = cc.build_snapshot(projects_dir=tmp_path, cache_ttl=0)
    # Keyed by the raw filename stem embedded in `session_id` (`cc:<stem>`)
    # rather than `task_id` — a locally scanned session's `task_id` is
    # always None, so it's not a stand-in for the jsonl filename.
    by_stem = {
        s["session_id"].removeprefix("cc:"): s
        for s in sessions if s.get("source") == "claude_code"
    }
    assert by_stem["active"]["status"] == "running"
    assert by_stem["active"]["status_inferred"] is False
    # Critical: the sibling sessions in the same cwd are NOT promoted.
    assert by_stem["old-1"]["status"] == "completed"
    assert by_stem["old-1"]["status_inferred"] is True
    assert by_stem["old-2"]["status"] == "completed"


@pytest.mark.unit
def test_live_process_detection_multi_process_cwd(tmp_path: Path, monkeypatch):
    """N live processes in the same cwd → top-N most-recent jsonls all
    get authoritative-running."""
    proj = tmp_path / "-home-syn-Code-A"
    _write_jsonl(proj / "s1.jsonl", [_user_event("a")])
    _write_jsonl(proj / "s2.jsonl", [_user_event("b")])
    _write_jsonl(proj / "s3.jsonl", [_user_event("c")])
    # Make s3 the oldest so it's the one that DOESN'T get promoted.
    old = time.time() - 48 * 3600
    os.utime(proj / "s3.jsonl", (old, old))

    monkeypatch.setattr(
        cc, "live_claude_cwd_counts",
        lambda now=None: {"/home/syn/Code/A": 2},
    )
    cc.invalidate_cache()
    cc.invalidate_process_cache()

    sessions, _ = cc.build_snapshot(projects_dir=tmp_path, cache_ttl=0)
    # See test_live_process_detection_per_cwd_topN_promotes_recent_to_running
    # for why this keys by session_id's raw stem instead of task_id.
    by_stem = {
        s["session_id"].removeprefix("cc:"): s
        for s in sessions if s.get("source") == "claude_code"
    }
    # Top-2 most-recent are running (authoritative).
    assert by_stem["s1"]["status"] == "running"
    assert by_stem["s1"]["status_inferred"] is False
    assert by_stem["s2"]["status"] == "running"
    assert by_stem["s2"]["status_inferred"] is False
    # 3rd jsonl stays on heuristic.
    assert by_stem["s3"]["status"] == "completed"


@pytest.mark.unit
def test_live_process_detection_no_match_falls_back_to_heuristic(tmp_path: Path, monkeypatch):
    """No live process in this cwd → mtime heuristic applies, status_inferred=True."""
    proj = tmp_path / "-home-syn-Code-A"
    _write_jsonl(proj / "idle.jsonl", [_user_event("hi"), _assistant_event("ok")])
    old = time.time() - 7200
    os.utime(proj / "idle.jsonl", (old, old))
    monkeypatch.setattr(cc, "live_claude_cwd_counts", lambda now=None: {})
    cc.invalidate_cache()
    cc.invalidate_process_cache()

    sessions, _ = cc.build_snapshot(projects_dir=tmp_path, cache_ttl=0)
    # session_id's raw stem, not task_id — a locally scanned session's
    # task_id is always None.
    target = next(s for s in sessions if s["session_id"] == "cc:idle")
    assert target["status"] == "inactive"
    assert target["status_inferred"] is True


@pytest.mark.unit
def test_live_process_cache_avoids_repeated_scans(monkeypatch):
    """The cache serves repeat calls within the TTL without re-scanning /proc."""
    calls: list[int] = []

    class _FakeProc:
        def __init__(self, name: str, exe: str, cwd_val: str):
            self.info = {"name": name, "exe": exe}
            self._cwd = cwd_val

        def cwd(self):
            return self._cwd

    def _fake_iter(*_, **__):
        calls.append(1)
        return iter([_FakeProc("claude", "/usr/local/bin/claude", "/home/syn/Code/A")])

    import psutil as _psutil
    cc.invalidate_process_cache()
    monkeypatch.setattr(_psutil, "process_iter", _fake_iter)
    a = cc.live_claude_cwd_counts()
    b = cc.live_claude_cwd_counts()  # within TTL — should hit cache
    assert a == b == {"/home/syn/Code/A": 1}
    assert len(calls) == 1  # process_iter only ran once


@pytest.mark.unit
def test_live_process_detection_ignores_wrapper_binaries(monkeypatch):
    """`vt claude`, `vibetunnel fwd claude`, etc. all have `claude`
    somewhere in their argv but are NOT the CLI process. Their cwds
    must not be counted as live-claude cwds."""

    class _FakeProc:
        def __init__(self, name: str, exe: str, cwd_val: str):
            self.info = {"name": name, "exe": exe}
            self._cwd = cwd_val

        def cwd(self):
            return self._cwd

    fakes = [
        # vt wrapper — name() = "bash" (excluded by wrapper list)
        _FakeProc("bash", "/bin/bash", "/some/wrapper/cwd"),
        # vibetunnel fwd — name() = "node" (excluded by wrapper list)
        _FakeProc("node", "/home/syn/.nvm/.../bin/node", "/some/vibetunnel/cwd"),
        # The real claude — name=claude is the match
        _FakeProc("claude", "/usr/local/bin/claude", "/home/syn/Code/A"),
    ]

    def _fake_iter(*_, **__):
        return iter(fakes)

    import psutil as _psutil
    cc.invalidate_process_cache()
    monkeypatch.setattr(_psutil, "process_iter", _fake_iter)
    counts = cc.live_claude_cwd_counts()
    assert counts == {"/home/syn/Code/A": 1}


# ---------------------------------------------------------------------------
# Snapshot cache: liveness-keyed cache + per-row copies
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_build_snapshot_cache_keyed_by_live_counts(tmp_path, monkeypatch):
    """`live_counts` is part of the cache key, so a snapshot built under one
    liveness signal never collides with one built under another.

    A fresh mtime session reads `running` under `live_counts=None`
    (mtime-only `_infer_status` branch) unless the JSONL is forced old, so
    the fixture forces it old: this isolates the cache-key behavior from
    status inference and makes both liveness signals produce comparable
    session dicts.
    """
    proj = tmp_path / "-home-syn-Code-LiveKey"
    jsonl = proj / "live-key-sess.jsonl"
    jsonl.parent.mkdir(parents=True, exist_ok=True)
    jsonl.write_text(json.dumps(_assistant_event()) + "\n")
    # Force mtime old so neither liveness map promotes it — isolating the
    # cache-key behavior from status inference.
    old = time.time() - 2 * 3600
    os.utime(jsonl, (old, old))
    cc.invalidate_cache()

    calls = {"n": 0}
    real_discover = cc.discover_sessions

    def _spy(*args, **kwargs):
        calls["n"] += 1
        return real_discover(*args, **kwargs)

    monkeypatch.setattr(cc, "discover_sessions", _spy)

    a1, _ = cc.build_snapshot(projects_dir=tmp_path, cache_ttl=60, live_counts=None)
    a2, _ = cc.build_snapshot(projects_dir=tmp_path, cache_ttl=60, live_counts=None)
    # Same key: second call is a cache hit.
    assert calls["n"] == 1
    assert a1 == a2

    # Different key: a liveness-scoped caller misses the cache and rescans.
    b, _ = cc.build_snapshot(projects_dir=tmp_path, cache_ttl=60, live_counts={})
    assert calls["n"] == 2

    # And the `{}` variant hits ITS OWN cached entry, not the None one.
    b2, _ = cc.build_snapshot(projects_dir=tmp_path, cache_ttl=60, live_counts={})
    assert calls["n"] == 2  # still 2 — b2 served from the {} cache entry


@pytest.mark.unit
def test_snapshot_cache_returns_per_row_copies(tmp_path):
    """`build_snapshot()` returns shallow copies of each cached row dict, so
    a caller mutating a returned row can't write into the cache's own entry
    while it's warm — on both the cache-populate call and a subsequent
    cache-hit call."""
    proj = tmp_path / "-home-syn-Code-RowCopy"
    jsonl = proj / "row-copy-sess.jsonl"
    jsonl.parent.mkdir(parents=True, exist_ok=True)
    jsonl.write_text(json.dumps(_assistant_event()) + "\n")
    cc.invalidate_cache()

    # `live_counts={}` on every call so no local process scan can promote
    # the row to an authoritative `running`.
    s1, _ = cc.build_snapshot(projects_dir=tmp_path, cache_ttl=60, live_counts={})
    assert len(s1) == 1
    wid = s1[0]["session_id"]

    # Mutate a returned row (what the /agents route's label/hook overlay does).
    s1[0]["status"] = "mutated"
    s1[0]["status_inferred"] = False
    s1[0]["host"] = "x"

    s2, _ = cc.build_snapshot(projects_dir=tmp_path, cache_ttl=60, live_counts={})
    row2 = next(r for r in s2 if r["session_id"] == wid)
    assert row2 is not s1[0]
    assert row2["status"] != "mutated"
    assert row2["status_inferred"] is True
    assert "host" not in row2

    # Mutate the cache-hit result too, covering the cache-hit copy path.
    row2["status"] = "mutated2"
    s3, _ = cc.build_snapshot(projects_dir=tmp_path, cache_ttl=60, live_counts={})
    row3 = next(r for r in s3 if r["session_id"] == wid)
    assert row3 is not row2
    assert row3["status"] != "mutated2"


# ---------------------------------------------------------------------------
# Rebuilding an expired snapshot parses only the transcripts that changed
# ---------------------------------------------------------------------------


def _count_parses(monkeypatch) -> list[str]:
    parsed: list[str] = []
    real_parse = cc.parse_session

    def _spy(meta, *args, **kwargs):
        parsed.append(meta.raw_session_id)
        return real_parse(meta, *args, **kwargs)

    monkeypatch.setattr(cc, "parse_session", _spy)
    return parsed


@pytest.mark.unit
def test_expired_snapshot_reparses_only_changed_transcripts(tmp_path: Path, monkeypatch):
    proj = tmp_path / "-home-syn-Code-A"
    _write_jsonl(proj / "quiet.jsonl", [_user_event("quiet prompt"), _assistant_event(tool_uses=[
        {"id": "tu_1", "name": "Agent", "input": {"prompt": "child task"}},
    ])])
    _write_jsonl(proj / "busy.jsonl", [_user_event("first prompt")])
    cc.invalidate_cache()
    parsed = _count_parses(monkeypatch)
    now = time.time()

    def _build(at: float):
        rows, edges = cc.build_snapshot(tmp_path, cache_ttl=30, now=at, live_counts={})
        return {r["session_id"]: r for r in rows}, edges

    first, first_edges = _build(now)
    assert sorted(parsed) == ["busy", "quiet"]

    parsed.clear()
    with (proj / "busy.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(_user_event("second prompt")) + "\n")
    second, second_edges = _build(now + 31)

    assert parsed == ["busy"]
    assert second["cc:busy"]["label"] == "second prompt"
    assert second["cc:quiet"] == first["cc:quiet"]
    assert second["cc:quiet:agent:tu_1"] == first["cc:quiet:agent:tu_1"]
    assert second_edges == first_edges


@pytest.mark.unit
@pytest.mark.parametrize("is_error,pending,final", [
    (True, False, "failed"), (False, True, "inactive"), (False, False, "completed"),
])
def test_unchanged_transcript_status_still_ages(tmp_path: Path, monkeypatch, is_error, pending, final):
    lines = [_assistant_event(tool_uses=[{"id": "tu_1", "name": "Bash", "input": {}}])]
    if not pending:
        lines.append(_user_event(tool_results=[
            {"tool_use_id": "tu_1", "content": "x", "is_error": is_error},
        ]))
    _write_jsonl(tmp_path / "-home-syn-Code-A" / "s1.jsonl", lines)
    cc.invalidate_cache()
    parsed = _count_parses(monkeypatch)
    now = time.time()

    statuses = [
        cc.build_snapshot(tmp_path, cache_ttl=30, now=now + age, live_counts={})[0][0]["status"]
        for age in (0, 3600, 2 * 86_400)
    ]

    assert statuses == ["running", "inactive", final]
    assert parsed == ["s1"]


@pytest.mark.unit
def test_live_process_status_does_not_stick_to_an_unchanged_transcript(tmp_path: Path):
    _write_jsonl(tmp_path / "-home-syn" / "s1.jsonl", [_user_event("hi")])
    cc.invalidate_cache()
    later = time.time() + 3600
    cwd = cc.decode_project_key("-home-syn")

    live, _ = cc.build_snapshot(tmp_path, cache_ttl=30, now=later, live_counts={cwd: 1})
    gone, _ = cc.build_snapshot(tmp_path, cache_ttl=30, now=later, live_counts={})

    assert (live[0]["status"], live[0]["status_inferred"]) == ("running", False)
    assert (gone[0]["status"], gone[0]["status_inferred"]) == ("inactive", True)
