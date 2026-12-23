"""The agents surfaces never do transcript or snapshot work on the event loop.

A snapshot reads a week of CLI transcripts. On the event loop that stops every
other request until it finishes, so each entry point has to hand it to a
worker thread.
"""
from __future__ import annotations

import asyncio
import threading

import pytest

from api.routes import agents as agents_route
from api.services import agent_viz_summary, agent_viz_summary_prefetch as prefetch
from api.services.transcript_meta_cache import TranscriptMetaCache

pytestmark = pytest.mark.unit


@pytest.fixture
def ran_on(monkeypatch):
    """Replace each blocking call with a recorder of (name, thread id)."""
    calls: list[tuple[str, int]] = []

    def _record(name, result):
        def _fake(*_args, **_kwargs):
            calls.append((name, threading.get_ident()))
            return result
        return _fake

    row = {"session_id": "cc:syn", "status": "completed", "short_label": None, "last_activity_at": 1}
    monkeypatch.setattr(agents_route, "_build_snapshot", _record("snapshot", {"sessions": [row], "edges": []}))
    monkeypatch.setattr(agents_route, "_claude_code_snapshot", _record("cc_snapshot", ([row], [])))
    monkeypatch.setattr(agents_route, "_codex_snapshot", _record("cx_snapshot", ([{**row, "session_id": "cx:syn"}], [])))
    monkeypatch.setattr(agents_route, "_read_cli_transcript_events", _record("events", [{"kind": "user_message"}]))
    monkeypatch.setattr(agents_route, "_claude_code_enabled", lambda: True)
    monkeypatch.setattr(agents_route, "_codex_enabled", lambda: True)
    monkeypatch.setattr(prefetch, "_agent_worker_busy", _record("busy", False))

    async def _summarize(*_args, **_kwargs):
        return agent_viz_summary.SummaryResult(short_label="x", summary="x")

    monkeypatch.setattr(agent_viz_summary, "summarize_session", _summarize)
    return calls


def _assert_off_loop(calls, *expected):
    assert {name for name, _ in calls} == set(expected)
    assert threading.get_ident() not in {thread for _, thread in calls}


async def test_snapshot_route(ran_on):
    await agents_route.get_snapshot()
    _assert_off_loop(ran_on, "snapshot")


async def test_snapshot_stream(ran_on):
    body = (await agents_route.stream_snapshots()).body_iterator
    chunks = [await body.__anext__() for _ in range(2)]
    await body.aclose()
    assert "event: snapshot" in chunks[1]
    _assert_off_loop(ran_on, "snapshot")


@pytest.mark.parametrize("sid", ["cc:syn", "cx:syn"])
async def test_events_and_summary_routes(ran_on, sid):
    await agents_route.get_session_events(sid, limit=10)
    _assert_off_loop(ran_on, "events")
    await agents_route.get_session_summary(sid)
    _assert_off_loop(ran_on, "events", f"{sid[:2]}_snapshot")


@pytest.mark.parametrize("stream", ["_stream_claude_code_session", "_stream_codex_session"])
async def test_live_tail_backfill_and_poll(ran_on, monkeypatch, stream):
    real_sleep = asyncio.sleep
    polls = 0

    async def _sleep(_seconds):
        nonlocal polls
        polls += 1
        if polls > 2:
            raise asyncio.CancelledError
        await real_sleep(0)

    monkeypatch.setattr(agents_route.asyncio, "sleep", _sleep)
    with pytest.raises(asyncio.CancelledError):
        async for _chunk in getattr(agents_route, stream)("cc:syn", 50):
            pass
    assert len(ran_on) == 3  # the backfill and two polls
    _assert_off_loop(ran_on, "events")


async def test_prefetch_loop(ran_on, monkeypatch):
    async def _stop(_seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(prefetch.asyncio, "sleep", _stop)
    with pytest.raises(asyncio.CancelledError):
        await prefetch._prefetch_loop()
    _assert_off_loop(ran_on, "busy", "snapshot", "events")


def test_meta_cache_misses_on_changed_file_and_evicts_oldest():
    cache: TranscriptMetaCache[str] = TranscriptMetaCache(max_entries=2)
    cache.put("a", 1.0, 10, "a")
    cache.put("b", 1.0, 10, "b")
    assert cache.get("a", 1.0, 10) == "a"
    assert cache.get("a", 1.0, 11) is None
    assert cache.get("a", 2.0, 10) is None
    cache.put("c", 1.0, 10, "c")
    assert cache.get("b", 1.0, 10) is None
    assert cache.get("a", 1.0, 10) == "a"
