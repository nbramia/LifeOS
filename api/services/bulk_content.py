"""Which indexed notes are bulk content, decided at query time from the path alone."""
from __future__ import annotations

from typing import Callable, Optional

from api.services.index_exclusion import glob_path_matcher
from api.services.vault_listing import no_people_reason, vault_relative_path
from config.settings import settings


def no_people_folder_matcher() -> Optional[Callable[[str], bool]]:
    """
    A test for whether a chunk id or note path sits under a no-people folder.

    Returns:
        The test, or None when ``LIFEOS_VAULT_NO_PEOPLE_PATHS`` names no folder
    """
    folders = settings.vault_no_people_paths
    if not folders:
        return None
    root = settings.vault_path.resolve()
    return lambda path: no_people_reason(vault_relative_path(path, root), {}, folders) == "folder"


def bulk_path_matcher() -> Optional[Callable[[str], bool]]:
    """
    A test for whether a chunk id or note path ranks as bulk content in search.

    A note under a no-people folder is bulk unless it matches
    ``LIFEOS_VAULT_SEARCH_ORDINARY_GLOBS``; that setting changes ranking only,
    and the note still creates no people data.

    Returns:
        The test, or None when ``LIFEOS_VAULT_NO_PEOPLE_PATHS`` names no folder
    """
    in_folder = no_people_folder_matcher()
    if in_folder is None:
        return None
    ordinary = glob_path_matcher(settings.vault_search_ordinary_globs)
    if ordinary is None:
        return in_folder
    return lambda path: in_folder(path) and not ordinary(path)
