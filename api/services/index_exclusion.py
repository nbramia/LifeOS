"""Vault paths kept out of the index and out of search, decided from the path alone.

The globs come from ``LIFEOS_VAULT_INDEX_EXCLUDE_GLOBS``. They are vault-relative,
case-insensitive, and use ``*`` (within a folder), ``**`` (across folders) and ``?``. An entry starting with
``!`` removes matches: a path matches a list when it matches at least one positive
glob and no ``!`` glob. A list of only ``!`` entries matches nothing.
"""
from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Callable, Iterable, Optional

from api.services.vault_listing import vault_relative_path
from config.settings import settings


def _glob_to_regex(glob: str) -> re.Pattern:
    glob = glob.strip().replace("\\", "/")
    while glob.startswith(("./", "/")):
        glob = glob[2:] if glob.startswith("./") else glob[1:]
    out = []
    i = 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif glob[i] == "*":
            out.append("[^/]*")
            i += 1
        elif glob[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(glob[i]))
            i += 1
    return re.compile("".join(out), re.IGNORECASE)


@lru_cache(maxsize=16)
def _compile(globs: tuple[str, ...]) -> tuple[tuple[re.Pattern, ...], tuple[re.Pattern, ...]]:
    positive = tuple(_glob_to_regex(g) for g in globs if not g.lstrip().startswith("!"))
    negative = tuple(_glob_to_regex(g.lstrip()[1:]) for g in globs if g.lstrip().startswith("!"))
    return positive, negative


def _matches_forms(forms: Iterable[str], globs: Iterable[str]) -> bool:
    """Whether some form matches a positive glob and no form matches a ``!`` glob."""
    positive, negative = _compile(tuple(globs))
    forms = [str(f).replace("\\", "/") for f in forms]
    if any(p.fullmatch(f) for p in negative for f in forms):
        return False
    return any(p.fullmatch(f) for p in positive for f in forms)


def matches_exclude_globs(rel_path: str, globs: Iterable[str]) -> bool:
    """Whether a vault-relative POSIX path (or chunk id tail) matches the glob list."""
    return _matches_forms([rel_path], globs)


def glob_path_matcher(globs: Iterable[str]) -> Optional[Callable[[str], bool]]:
    """
    A test for whether a note path or chunk id falls under the glob list ``globs``.

    Args:
        globs: Vault-relative globs

    Returns:
        The test, or None when ``globs`` is empty
    """
    globs = tuple(globs)
    if not globs:
        return None
    root = Path(settings.vault_path).resolve()

    def excluded(path: str) -> bool:
        rel = vault_relative_path(path, root)
        if rel is None:
            rel = vault_relative_path(path, Path(settings.vault_path))
        if rel is None:
            return False
        # Chunk ids (``{path}_{n}``, ``{path}::{n}``, ``{path}::summary``) match as their file.
        base = re.sub(r"(?:::(?:\d+|summary)|_\d+)$", "", rel)
        return _matches_forms((rel, base), globs)

    return excluded


def index_exclude_matcher() -> Optional[Callable[[str], bool]]:
    """
    A test for whether a note path or chunk id falls under an excluded glob.

    Returns:
        The test, or None when ``LIFEOS_VAULT_INDEX_EXCLUDE_GLOBS`` is empty
    """
    return glob_path_matcher(settings.vault_index_exclude_globs)


def vector_exclude_matcher() -> Optional[Callable[[str], bool]]:
    """
    A test for whether a note path or chunk id is kept out of the vector store.

    Returns:
        The test, or None when ``LIFEOS_VAULT_VECTOR_EXCLUDE_GLOBS`` is empty
    """
    return glob_path_matcher(settings.vault_vector_exclude_globs)
