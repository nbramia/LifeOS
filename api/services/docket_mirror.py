"""Optional mirror of the human queue into a Docket task app.

When `LIFEOS_DOCKET_URL` and a token are set, each open human-queue card is
upserted as a Docket task (slug `lifeos-hq-<card id>`) in a dedicated area,
and closing either side closes the other. Without both settings nothing
starts and `poke()` is a no-op.

Logs carry counts, slugs and status codes only, never card titles or notes.
A Docket outage ends the pass and is retried on the next one; it never
touches `human_queue.add_card`/`resolve_card`.
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

from api.services import human_queue
from api.services.task_manager import get_task_manager
from config.settings import settings

logger = logging.getLogger(__name__)

SLUG_PREFIX = "lifeos-hq-"
HTTP_TIMEOUT = 5.0
_POKE_DELAY = 1.0  # lets a burst of card writes coalesce into one pass
_DONE_STATUSES = ("done", "canceled")
_CLOSING_LINE = "Mark this done here and LifeOS resolves the card."


class DocketError(Exception):
    """A Docket call failed (unreachable, non-2xx, or unparseable)."""


def resolve_token(token: str = "", token_file: str = "") -> str:
    """The token file wins over the plain token when the file exists."""
    if token_file:
        try:
            path = Path(token_file).expanduser()
            if path.is_file():
                return path.read_text(encoding="utf-8").strip()
        except OSError:
            logger.warning("docket_mirror: token file unreadable")
    return (token or "").strip()


def load_config() -> Optional[dict]:
    """Mirror settings, or None when the URL or token is missing."""
    url = (settings.docket_url or "").strip().rstrip("/")
    token = resolve_token(settings.docket_token, settings.docket_token_file)
    if not url or not token:
        return None
    return {
        "url": url,
        "token": token,
        "area": settings.docket_area or "LifeOS asks",
        "interval": max(float(settings.docket_sync_seconds), 1.0),
    }


class DocketClient:
    """Minimal JSON client over urllib."""

    def __init__(self, base_url: str, token: str, timeout: float = HTTP_TIMEOUT) -> None:
        self._base = base_url.rstrip("/")
        self._token = token
        self._timeout = timeout

    def request(self, method: str, path: str, body: Any = None) -> Any:
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            self._base + path,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            raise DocketError(f"{method} {path.split('?')[0]} -> HTTP {e.code}") from None
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            raise DocketError(f"{method} {path.split('?')[0]} unreachable ({type(e).__name__})") from None
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            raise DocketError(f"{method} {path.split('?')[0]} returned invalid JSON") from None


def _rows(response: Any) -> list[dict]:
    """A Docket list response: a bare JSON list, or a page `{"data": [...]}`."""
    if isinstance(response, dict):
        response = response.get("data")
    return [r for r in (response or []) if isinstance(r, dict)]


def _card_body(card: dict) -> str:
    parts: list[str] = []
    if card.get("notes"):
        parts.append(card["notes"])
    dw = card.get("done_when")
    if dw:
        parts.append("Done when: " + json.dumps(dw, sort_keys=True))
    source = [
        f"{label}: {card[k]}"
        for k, label in (("source_host", "host"), ("source_cwd", "cwd"), ("source_session", "session"))
        if card.get(k)
    ]
    if source:
        parts.append("Source: " + ", ".join(source))
    parts.append(_CLOSING_LINE)
    return "\n\n".join(parts)


class DocketMirror:
    def __init__(
        self,
        client: DocketClient,
        area: str = "LifeOS asks",
        interval: float = 60.0,
        list_cards: Callable[[], list[dict]] = human_queue.list_open_cards,
        resolve_card: Callable[..., Any] = human_queue.resolve_card,
        lookup_card: Optional[Callable[[str], Any]] = None,
    ) -> None:
        self._client = client
        self._area = area
        self._interval = interval
        self._list_cards = list_cards
        self._resolve_card = resolve_card
        self._lookup_card = lookup_card or (lambda card_id: get_task_manager().get(card_id))
        self._space_id: Optional[str] = None
        self._owner_id: Optional[str] = None
        self._sent: dict[str, str] = {}
        self._stop_event = threading.Event()
        self._poke_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # -- lifecycle -------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="DocketMirror")
        self._thread.start()
        logger.info("Docket mirror started")

    def stop(self, timeout: float = 6.0) -> None:
        self._stop_event.set()
        self._poke_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def poke(self) -> None:
        self._poke_event.set()

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.reconcile()
            except Exception as e:
                # Type only: the message may carry card content.
                logger.error("docket_mirror: unexpected pass failure (%s)", type(e).__name__)
            if self._poke_event.wait(self._interval) and not self._stop_event.is_set():
                # Clear before the settle wait so a poke arriving during it
                # still triggers the next pass.
                self._poke_event.clear()
                self._stop_event.wait(_POKE_DELAY)

    # -- one pass --------------------------------------------------------
    def reconcile(self) -> None:
        """Run one pass. Never raises on a Docket failure."""
        try:
            self._reconcile()
        except DocketError as e:
            logger.warning("docket_mirror: pass aborted: %s", e)

    def _ensure_ids(self) -> None:
        if self._space_id is None:
            spaces = _rows(self._client.request("GET", "/api/spaces"))
            match = next((s for s in spaces if s.get("name") == self._area), None)
            if match is None:
                match = self._client.request(
                    "POST", "/api/spaces", {"name": self._area, "agent_write_policy": "opt_in"}
                )
            if not match or not match.get("id"):
                raise DocketError("space lookup returned no id")
            self._space_id = match["id"]
        if self._owner_id is None:
            actors = _rows(self._client.request("GET", "/api/actors"))
            humans = [a for a in actors if a.get("kind") == "human"]
            owner = next((a for a in humans if a.get("is_owner")), None) or next(iter(humans), None)
            if owner is None or not owner.get("id"):
                raise DocketError("no human actor found")
            self._owner_id = owner["id"]

    def _list_items(self) -> list[dict]:
        items: list[dict] = []
        cursor: Optional[str] = None
        while True:
            q = {"space_id": self._space_id, "kind": "task", "limit": 200}
            if cursor:
                q["cursor"] = cursor
            page = self._client.request("GET", "/api/items?" + urllib.parse.urlencode(q)) or {}
            items.extend(page.get("data") or [])
            cursor = page.get("next_cursor")
            if not cursor:
                return items

    def _card_is_closed(self, card_id: str) -> bool:
        """Authoritative per-card check: the card exists and is done or
        cancelled. A missing card (an empty or partial listing, a reindex)
        is not evidence that it was resolved."""
        task = self._lookup_card(card_id)
        return task is not None and task.status in ("done", "cancelled")

    def _reconcile(self) -> None:
        self._ensure_ids()
        cards = {c["id"]: c for c in self._list_cards()}
        items = self._list_items()

        # An open card whose Docket item is gone (deleted there) is re-sent.
        present = {i.get("slug") for i in items}
        for card_id in cards:
            slug = SLUG_PREFIX + card_id
            if slug not in present:
                self._sent.pop(slug, None)

        resolved = completed = 0
        closed_now: set[str] = set()
        for item in items:
            if self._stop_event.is_set():
                return
            slug = item.get("slug") or ""
            if not slug.startswith(SLUG_PREFIX):
                continue
            card_id = slug[len(SLUG_PREFIX):]
            status = (item.get("work") or {}).get("status")
            key = item.get("key") or slug
            if status in _DONE_STATUSES:
                if card_id in cards:
                    verb = "Done" if status == "done" else "Canceled"
                    if self._resolve_card(card_id, note=f"{verb} in Docket ({key})") is None:
                        logger.warning("docket_mirror: resolve failed for %s", slug)
                        continue
                    self._sent.pop(slug, None)
                    closed_now.add(card_id)
                    resolved += 1
            elif card_id not in cards and self._card_is_closed(card_id):
                self._client.request(
                    "POST", f"/api/items/{urllib.parse.quote(str(item['id']), safe='')}/complete", {}
                )
                completed += 1

        upserts = 0
        for card_id, card in cards.items():
            if self._stop_event.is_set():
                return
            if card_id in closed_now:
                continue
            slug = SLUG_PREFIX + card_id
            body = _card_body(card)
            digest = hashlib.sha256(f"{card['title']}\0{body}".encode("utf-8")).hexdigest()
            if self._sent.get(slug) == digest:
                continue
            self._client.request(
                "PUT",
                "/api/items/by-slug/" + urllib.parse.quote(slug, safe=""),
                {
                    "title": card["title"],
                    "kind": "task",
                    "visibility": "standard",
                    "space_id": self._space_id,
                    "work": {"assignee_id": self._owner_id},
                    "body": body,
                },
            )
            self._sent[slug] = digest
            upserts += 1

        if upserts or resolved or completed:
            logger.info(
                "docket_mirror: pass done upserted=%d resolved=%d completed=%d",
                upserts, resolved, completed,
            )


_mirror: Optional[DocketMirror] = None


def start_mirror() -> Optional[DocketMirror]:
    """Start the mirror when configured; None (and no thread) otherwise."""
    global _mirror
    config = load_config()
    if config is None:
        return None
    if _mirror is None or not _mirror.is_alive():
        _mirror = DocketMirror(
            DocketClient(config["url"], config["token"]),
            area=config["area"],
            interval=config["interval"],
        )
        _mirror.start()
    return _mirror


def stop_mirror() -> None:
    global _mirror
    if _mirror is not None:
        _mirror.stop()
        _mirror = None


def poke() -> None:
    """Request a prompt pass. A no-op when the mirror isn't running."""
    mirror = _mirror
    if mirror is not None:
        mirror.poke()
