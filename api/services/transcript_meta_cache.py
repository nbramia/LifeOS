"""Memo of parsed transcript metadata, keyed by the file's identity on disk.

The Claude Code and Codex ingest services both summarize a week of
append-only transcripts, gigabytes in total, of which only a handful change
between two snapshots. Each keeps one of these so a snapshot parses only the
files whose mtime or size moved.
"""
from __future__ import annotations

import threading
from collections import OrderedDict
from typing import Generic, TypeVar

M = TypeVar("M")

# Comfortably above one snapshot's worth of files (each engine caps a scan at
# 200 files per root, with one root for this host and one per mirrored host).
_MAX_ENTRIES = 2000


class TranscriptMetaCache(Generic[M]):
    """Thread-safe LRU of path -> parsed metadata, valid for one mtime + size.

    Stored objects are shared between callers: copy before mutating.
    """

    def __init__(self, max_entries: int = _MAX_ENTRIES) -> None:
        self._max_entries = max_entries
        self._entries: OrderedDict[str, tuple[tuple[float, int], M]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, path: str, mtime: float, size: int) -> M | None:
        with self._lock:
            entry = self._entries.get(path)
            if entry is None or entry[0] != (mtime, size):
                return None
            self._entries.move_to_end(path)
            return entry[1]

    def put(self, path: str, mtime: float, size: int, meta: M) -> None:
        with self._lock:
            self._entries[path] = ((mtime, size), meta)
            self._entries.move_to_end(path)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
