"""Tests for api/services/docket_mirror.py against an in-process fake Docket
and a real TaskManager on a temp vault. Synthetic data only."""
import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

from api.services import docket_mirror, human_queue
from api.services.task_manager import TaskManager

pytestmark = pytest.mark.unit

TOKEN = "synthetic-token"


class FakeDocket:
    def __init__(self):
        self.spaces = []
        self.actors = [
            {"id": "act-bot", "handle": "bot", "kind": "agent"},
            {"id": "act-guest", "handle": "guest", "kind": "human", "is_owner": False},
            {"id": "act-owner", "handle": "owner", "kind": "human", "is_owner": True},
        ]
        self.items = {}  # slug -> item
        self.calls = []  # (method, path, body)
        self.auth = set()
        self.page_size = 200
        self._n = 0
        self.fail_status = None

    def handle(self, method, path, body):
        url = urlparse(path)
        self.calls.append((method, url.path, body))
        p = url.path
        if method == "GET" and p == "/api/spaces":
            return self.spaces
        if method == "POST" and p == "/api/spaces":
            space = {"id": "sp-1", **body}
            self.spaces.append(space)
            return space
        if method == "GET" and p == "/api/actors":
            return {"data": self.actors, "next_cursor": None}
        if method == "PUT" and p.startswith("/api/items/by-slug/"):
            slug = p.rsplit("/", 1)[1]
            item = self.items.get(slug)
            if item is None:
                self._n += 1
                item = {"id": f"it-{self._n}", "slug": slug, "key": f"DKT-{self._n}",
                        "work": {"status": "open"}}
            item.update(title=body["title"], body=body["body"], space_id=body["space_id"],
                        assignee=body["work"]["assignee_id"])
            self.items[slug] = item
            return item
        if method == "GET" and p == "/api/items":
            q = parse_qs(url.query)
            assert q["kind"] == ["task"] and q["limit"] == ["200"]
            rows = list(self.items.values())
            start = int(q.get("cursor", ["0"])[0])
            chunk = rows[start:start + self.page_size]
            nxt = str(start + self.page_size) if start + self.page_size < len(rows) else None
            return {"data": chunk, "next_cursor": nxt}
        if method == "POST" and p.endswith("/complete"):
            item_id = p.split("/")[3]
            for it in self.items.values():
                if it["id"] == item_id:
                    it["work"]["status"] = "done"
            return {}
        raise AssertionError(f"unexpected {method} {path}")

    def puts(self):
        return [c for c in self.calls if c[0] == "PUT"]


@pytest.fixture
def fake():
    state = FakeDocket()

    class Handler(BaseHTTPRequestHandler):
        def _do(self, method):
            state.auth.add(self.headers.get("Authorization"))
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n)) if n else None
            if state.fail_status:
                self.send_response(state.fail_status)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            out = json.dumps(state.handle(method, self.path, body)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def do_GET(self):
            self._do("GET")

        def do_PUT(self):
            self._do("PUT")

        def do_POST(self):
            self._do("POST")

        def log_message(self, *a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{server.server_address[1]}"
    yield state
    server.shutdown()
    server.server_close()


@pytest.fixture
def tm(tmp_path, monkeypatch):
    manager = TaskManager(vault_path=tmp_path / "vault", index_path=tmp_path / "task_index.json")
    monkeypatch.setattr(human_queue, "get_task_manager", lambda: manager)
    return manager


def make_mirror(fake):
    return docket_mirror.DocketMirror(
        docket_mirror.DocketClient(fake.url, TOKEN), area="Synthetic asks"
    )


def test_open_cards_create_items_in_area_with_owner(fake, tm):
    card = human_queue.add_card("Rotate example key", notes="Use the vault",
                                source_host="host-a", source_cwd="/srv/x", source_session="s1",
                                done_when={"type": "file_exists", "path": "/tmp/flag"})
    make_mirror(fake).reconcile()

    assert fake.spaces == [{"id": "sp-1", "name": "Synthetic asks", "agent_write_policy": "opt_in"}]
    assert fake.auth == {f"Bearer {TOKEN}"}
    item = fake.items[f"lifeos-hq-{card.id}"]
    assert item["title"] == "Rotate example key"
    assert item["space_id"] == "sp-1"
    assert item["assignee"] == "act-owner"
    for text in ("Use the vault", "host-a", "/srv/x", "s1", "file_exists",
                 "Mark this done here and LifeOS resolves the card."):
        assert text in item["body"]


def test_existing_space_is_reused(fake, tm):
    fake.spaces.append({"id": "sp-9", "name": "Synthetic asks"})
    human_queue.add_card("Task one")
    make_mirror(fake).reconcile()
    assert not [c for c in fake.calls if c[0] == "POST"]
    assert next(iter(fake.items.values()))["space_id"] == "sp-9"


def test_unchanged_cards_are_not_resent_but_changes_are(fake, tm):
    human_queue.add_card("Task one", key="k1", notes="first")
    mirror = make_mirror(fake)
    mirror.reconcile()
    mirror.reconcile()
    assert len(fake.puts()) == 1
    human_queue.add_card("Task one", key="k1", notes="second")
    mirror.reconcile()
    assert len(fake.puts()) == 2


def test_pagination_is_followed(fake, tm):
    fake.page_size = 1
    cards = [human_queue.add_card(f"Task {i}") for i in range(3)]
    mirror = make_mirror(fake)
    mirror.reconcile()
    # Close the last card's item in Docket: only found on the third page.
    fake.items[f"lifeos-hq-{cards[2].id}"]["work"]["status"] = "done"
    mirror.reconcile()
    assert tm.get(cards[2].id).status == "done"


def test_docket_done_resolves_card(fake, tm):
    card = human_queue.add_card("Task one")
    mirror = make_mirror(fake)
    mirror.reconcile()
    item = fake.items[f"lifeos-hq-{card.id}"]
    item["work"]["status"] = "done"
    mirror.reconcile()
    got = tm.get(card.id)
    assert got.status == "done"
    assert f"Resolved: Done in Docket ({item['key']})" in got.notes


def test_docket_canceled_resolves_card_with_canceled_note(fake, tm):
    card = human_queue.add_card("Task one")
    mirror = make_mirror(fake)
    mirror.reconcile()
    item = fake.items[f"lifeos-hq-{card.id}"]
    item["work"]["status"] = "canceled"
    mirror.reconcile()
    got = tm.get(card.id)
    assert got.status == "done"
    assert f"Canceled in Docket ({item['key']})" in got.notes


def test_lifeos_resolved_completes_docket_item(fake, tm):
    card = human_queue.add_card("Task one")
    mirror = make_mirror(fake)
    mirror.reconcile()
    human_queue.resolve_card(card.id, note="handled")
    mirror.reconcile()
    assert fake.items[f"lifeos-hq-{card.id}"]["work"]["status"] == "done"
    completes = [c for c in fake.calls if c[1].endswith("/complete")]
    assert len(completes) == 1 and completes[0][2] == {}
    mirror.reconcile()
    assert len([c for c in fake.calls if c[1].endswith("/complete")]) == 1


def test_foreign_slugs_are_ignored(fake, tm):
    fake.items["someone-elses"] = {"id": "it-x", "slug": "someone-elses", "key": "DKT-99",
                                   "work": {"status": "open"}}
    make_mirror(fake).reconcile()
    assert fake.items["someone-elses"]["work"]["status"] == "open"


def test_unreachable_docket_does_not_raise_and_logs_no_titles(tm, caplog):
    human_queue.add_card("Secret synthetic title", notes="secret synthetic notes")
    mirror = docket_mirror.DocketMirror(docket_mirror.DocketClient("http://127.0.0.1:9", TOKEN))
    with caplog.at_level(logging.DEBUG, logger="api.services.docket_mirror"):
        mirror.reconcile()
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings
    text = caplog.text
    assert "Secret synthetic" not in text and "secret synthetic" not in text


def test_http_error_does_not_raise_and_logs_status_only(fake, tm, caplog):
    human_queue.add_card("Secret synthetic title")
    fake.fail_status = 503
    with caplog.at_level(logging.WARNING, logger="api.services.docket_mirror"):
        make_mirror(fake).reconcile()
    assert "HTTP 503" in caplog.text
    assert "Secret synthetic" not in caplog.text


def test_add_and_resolve_work_when_mirror_is_down(tm, monkeypatch):
    def boom():
        raise RuntimeError("poke exploded")
    monkeypatch.setattr(docket_mirror, "poke", boom)
    card = human_queue.add_card("Task one")
    assert human_queue.resolve_card(card.id) is not None


def test_off_when_unconfigured(monkeypatch):
    monkeypatch.setattr(docket_mirror.settings, "docket_url", "")
    monkeypatch.setattr(docket_mirror.settings, "docket_token", "")
    monkeypatch.setattr(docket_mirror.settings, "docket_token_file", "")
    monkeypatch.setattr(docket_mirror, "_mirror", None)
    assert docket_mirror.start_mirror() is None
    assert docket_mirror._mirror is None
    docket_mirror.poke()  # no-op, no error


def test_off_when_only_url_set(monkeypatch):
    monkeypatch.setattr(docket_mirror.settings, "docket_url", "http://127.0.0.1:7300")
    monkeypatch.setattr(docket_mirror.settings, "docket_token", "")
    monkeypatch.setattr(docket_mirror.settings, "docket_token_file", "")
    assert docket_mirror.load_config() is None


def test_token_file_beats_env_token(monkeypatch, tmp_path):
    f = tmp_path / "tok"
    f.write_text("file-token\n")
    monkeypatch.setattr(docket_mirror.settings, "docket_url", "http://127.0.0.1:7300")
    monkeypatch.setattr(docket_mirror.settings, "docket_token", "env-token")
    monkeypatch.setattr(docket_mirror.settings, "docket_token_file", str(f))
    assert docket_mirror.load_config()["token"] == "file-token"
    monkeypatch.setattr(docket_mirror.settings, "docket_token_file", str(tmp_path / "missing"))
    assert docket_mirror.load_config()["token"] == "env-token"


def test_poke_triggers_a_prompt_pass(fake, tm, monkeypatch):
    monkeypatch.setattr(docket_mirror, "_POKE_DELAY", 0.05)
    mirror = docket_mirror.DocketMirror(docket_mirror.DocketClient(fake.url, TOKEN), interval=3600)
    passes = []
    original = mirror.reconcile

    def counted():
        original()
        passes.append(1)

    mirror.reconcile = counted
    monkeypatch.setattr(docket_mirror, "_mirror", mirror)
    mirror.start()
    try:
        _wait_for(lambda: len(passes) == 1)  # initial pass done; thread idle on a 1h interval
        assert not fake.items
        card = human_queue.add_card("Task one")  # pokes
        _wait_for(lambda: len(passes) == 2)
        assert f"lifeos-hq-{card.id}" in fake.items
    finally:
        mirror.stop()


def _wait_for(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.02)
    raise AssertionError("condition not met in time")


def test_empty_card_listing_does_not_complete_open_cards(fake, tm):
    card = human_queue.add_card("Task one")
    mirror = make_mirror(fake)
    mirror.reconcile()
    mirror._list_cards = lambda: []  # partial listing during a reindex
    mirror.reconcile()
    assert not [c for c in fake.calls if c[1].endswith("/complete")]
    assert fake.items[f"lifeos-hq-{card.id}"]["work"]["status"] == "open"
    assert tm.get(card.id).status == "blocked"


def test_card_missing_from_task_manager_is_left_alone(fake, tm):
    human_queue.add_card("Task one")
    mirror = make_mirror(fake)
    mirror.reconcile()
    mirror._list_cards = lambda: []
    mirror._lookup_card = lambda card_id: None
    mirror.reconcile()
    assert not [c for c in fake.calls if c[1].endswith("/complete")]


def test_deleted_docket_item_is_recreated(fake, tm):
    card = human_queue.add_card("Task one")
    mirror = make_mirror(fake)
    mirror.reconcile()
    del fake.items[f"lifeos-hq-{card.id}"]
    mirror.reconcile()
    assert f"lifeos-hq-{card.id}" in fake.items
    assert len(fake.puts()) == 2


def test_failed_resolve_is_not_counted_and_retries(fake, tm, caplog):
    card = human_queue.add_card("Secret synthetic title")
    mirror = make_mirror(fake)
    mirror.reconcile()
    fake.items[f"lifeos-hq-{card.id}"]["work"]["status"] = "done"
    real = human_queue.resolve_card
    calls = []
    mirror._resolve_card = lambda *a, **k: calls.append(a) or None
    with caplog.at_level(logging.INFO, logger="api.services.docket_mirror"):
        mirror.reconcile()
    assert "resolve failed for lifeos-hq-" in caplog.text
    assert "resolved=1" not in caplog.text
    assert "Secret synthetic" not in caplog.text
    mirror._resolve_card = real
    mirror.reconcile()
    assert len(calls) == 1
    assert tm.get(card.id).status == "done"


def test_stop_event_aborts_pass_between_calls(fake, tm):
    for i in range(3):
        human_queue.add_card(f"Task {i}")
    mirror = make_mirror(fake)
    mirror._stop_event.set()
    mirror.reconcile()
    assert not fake.puts()


def test_unexpected_pass_failure_log_has_no_exception_text(fake, tm, caplog, monkeypatch):
    def boom():
        raise RuntimeError("synthetic-secret-content")
    mirror = docket_mirror.DocketMirror(
        docket_mirror.DocketClient(fake.url, TOKEN), interval=3600, list_cards=boom
    )
    with caplog.at_level(logging.DEBUG):
        mirror.start()
        _wait_for(lambda: "unexpected pass failure" in caplog.text)
        mirror.stop()
    assert "RuntimeError" in caplog.text
    assert "synthetic-secret-content" not in caplog.text


def test_poke_wrapper_log_has_no_exception_text(tm, caplog, monkeypatch):
    def boom():
        raise RuntimeError("synthetic-secret-content")
    monkeypatch.setattr(docket_mirror, "poke", boom)
    with caplog.at_level(logging.DEBUG):
        human_queue.add_card("Task one")
    assert "poke failed (RuntimeError)" in caplog.text
    assert "synthetic-secret-content" not in caplog.text
