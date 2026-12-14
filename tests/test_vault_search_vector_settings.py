"""LIFEOS_VAULT_SEARCH_ORDINARY_GLOBS, LIFEOS_VAULT_VECTOR_EXCLUDE_GLOBS and large path-filtered vector queries."""
import json
import uuid
from unittest.mock import MagicMock

import pytest

from api.services.bm25_index import BM25Index
from api.services.bulk_content import bulk_path_matcher, no_people_folder_matcher
from api.services.hybrid_search import HybridSearch
from api.services.index_exclusion import glob_path_matcher, matches_exclude_globs, vector_exclude_matcher
from api.services.indexer import VECTOR_EXCLUDE_STATE_KEY, IndexerService
from api.services import vectorstore as vectorstore_module
from api.services.vectorstore import VectorStore
from config.settings import Settings, settings
from tests import test_indexer_mentions

pytestmark = pytest.mark.unit

world = test_indexer_mentions.world

KB = "Work/Knowledge Base"
ORDINARY = f"{KB}/Synthesis/**,{KB}/Funders/*/*.md"


@pytest.fixture
def vault_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "vault_path", tmp_path)
    monkeypatch.setattr(settings, "vault_no_people_paths_raw", KB)
    monkeypatch.setattr(settings, "vault_search_ordinary_globs_raw", "")
    monkeypatch.setattr(settings, "vault_vector_exclude_globs_raw", "")
    monkeypatch.setattr(settings, "vault_index_exclude_globs_raw", "")
    return tmp_path


def abs_path(root, rel):
    return f"{root.resolve().as_posix()}/{rel}"


class TestSettings:
    def test_both_default_to_empty(self):
        assert Settings.model_fields["vault_search_ordinary_globs_raw"].default == ""
        assert Settings.model_fields["vault_vector_exclude_globs_raw"].default == ""

    def test_comma_separated_lists_parse(self, monkeypatch):
        monkeypatch.setattr(settings, "vault_search_ordinary_globs_raw", " A/** , B/*.md,, ")
        monkeypatch.setattr(settings, "vault_vector_exclude_globs_raw", "C/**/Raw/**")
        assert settings.vault_search_ordinary_globs == ["A/**", "B/*.md"]
        assert settings.vault_vector_exclude_globs == ["C/**/Raw/**"]

    def test_env_aliases(self, monkeypatch):
        monkeypatch.setenv("LIFEOS_VAULT_SEARCH_ORDINARY_GLOBS", "X/**")
        monkeypatch.setenv("LIFEOS_VAULT_VECTOR_EXCLUDE_GLOBS", "Y/**")
        fresh = Settings(_env_file=None)
        assert fresh.vault_search_ordinary_globs == ["X/**"]
        assert fresh.vault_vector_exclude_globs == ["Y/**"]


FUNDERS = (
    "F/*.md,F/Funders/*/*.md,!F/Funders/*/* - *.md,F/Indexes/**,!F/Indexes/Timeline/**"
)


class TestNegatedGlobs:
    @pytest.mark.parametrize("rel,expected", [
        ("F/Funders/Acme/Acme.md", True),
        ("F/Funders/Acme/Acme - Questions.md", False),
        ("F/Indexes/Timeline/2024.md", False),
        ("F/Indexes/Funders.md", True),
        ("F/Overview.md", True),
        ("Other/a.md", False),
    ])
    def test_negated_entry_removes_matches(self, rel, expected):
        assert matches_exclude_globs(rel, FUNDERS.split(",")) is expected

    def test_negation_is_case_insensitive_and_order_independent(self):
        assert matches_exclude_globs("a/B.md", ["!A/B.md", "a/**"]) is False
        assert matches_exclude_globs("a/c.md", ["!A/B.md", "a/**"]) is True

    def test_only_negated_entries_match_nothing(self):
        assert matches_exclude_globs("a/b.md", ["!a/c.md"]) is False

    def test_tail_check_cannot_bypass_negation(self, vault_settings):
        matcher = glob_path_matcher(["Notes/**", "!Notes/Keep/*.md"])
        for tail in ("", "_3", "::2", "::summary"):
            assert matcher(abs_path(vault_settings, f"Notes/Keep/a.md{tail}")) is False
            assert matcher(abs_path(vault_settings, f"Notes/Other/a.md{tail}")) is True

    def test_glob_path_matcher_with_only_negations_matches_nothing(self, vault_settings):
        assert glob_path_matcher(["!Notes/a.md"])(abs_path(vault_settings, "Notes/b.md")) is False


class TestOrdinaryGlobs:
    def test_negated_entry_flips_ranking(self, vault_settings, monkeypatch):
        questions = abs_path(vault_settings, "F/Funders/Acme/Acme - Questions.md")
        profile = abs_path(vault_settings, "F/Funders/Acme/Acme.md")
        monkeypatch.setattr(settings, "vault_no_people_paths_raw", "F")
        monkeypatch.setattr(settings, "vault_search_ordinary_globs_raw", "F/Funders/*/*.md")
        assert bulk_path_matcher()(questions) is False
        monkeypatch.setattr(settings, "vault_search_ordinary_globs_raw", "F/Funders/*/*.md,!F/Funders/*/* - *.md")
        assert bulk_path_matcher()(questions) is True
        assert bulk_path_matcher()(profile) is False

    @pytest.mark.parametrize("rel,bulk", [
        (f"{KB}/Raw/a.md", True),
        (f"{KB}/Synthesis/a.md", False),
        (f"{KB}/Synthesis/deep/a.md_3", False),
        (f"{KB}/Funders/Acme/Acme.md", False),
        (f"{KB}/Funders/Acme/Raw/a.md", True),
        (f"{KB}/funders/acme/acme.md::summary", False),
        ("Notes/a.md", False),
    ])
    def test_glob_carves_notes_out_of_bulk(self, vault_settings, monkeypatch, rel, bulk):
        monkeypatch.setattr(settings, "vault_search_ordinary_globs_raw", ORDINARY)
        assert bulk_path_matcher()(abs_path(vault_settings, rel)) is bulk

    def test_empty_setting_leaves_the_whole_folder_bulk(self, vault_settings):
        assert bulk_path_matcher()(abs_path(vault_settings, f"{KB}/Synthesis/a.md")) is True

    def test_no_folder_configured_means_no_rule_even_with_globs(self, vault_settings, monkeypatch):
        monkeypatch.setattr(settings, "vault_no_people_paths_raw", "")
        monkeypatch.setattr(settings, "vault_search_ordinary_globs_raw", ORDINARY)
        assert bulk_path_matcher() is None

    def test_list_lookup_still_sees_the_whole_no_people_folder(self, vault_settings, monkeypatch):
        monkeypatch.setattr(settings, "vault_search_ordinary_globs_raw", ORDINARY)
        assert no_people_folder_matcher()(abs_path(vault_settings, f"{KB}/Synthesis/a.md")) is True

    def test_ordinary_note_ranks_as_an_ordinary_result(self, vault_settings, monkeypatch, tmp_path):
        bm25 = BM25Index(db_path=str(tmp_path / "bm25.db"))
        synth = abs_path(vault_settings, f"{KB}/Synthesis/Funder.md")
        other = abs_path(vault_settings, "Notes/Other.md")
        bm25.add_document(f"{synth}_0", "zzfunder zzfunder zzfunder profile", "Funder.md")
        bm25.add_document(f"{other}_0", "zzfunder mentioned once", "Other.md")
        vectors = MagicMock()
        vectors.search.return_value = []
        search = HybridSearch(vector_store=vectors, bm25_index=bm25)

        before = search.search("zzfunder", top_k=1, use_reranker=False)
        monkeypatch.setattr(settings, "vault_search_ordinary_globs_raw", ORDINARY)
        after = search.search("zzfunder", top_k=1, use_reranker=False)

        assert [r["file_path"] for r in before] == [other]
        assert [r["file_path"] for r in after] == [synth]


class TestOrdinaryStillCreatesNoPeople:
    CONTENT = "---\npeople: [Quillon Example]\n---\n**Robin** with Mirel\n"

    def test_ordinary_glob_note_under_a_no_people_folder_creates_nothing(self, world, monkeypatch):
        monkeypatch.setattr(settings, "vault_no_people_paths_raw", KB)
        monkeypatch.setattr(settings, "vault_search_ordinary_globs_raw", ORDINARY)
        path = world.note(f"{KB}/Synthesis/page.md", self.CONTENT)
        assert bulk_path_matcher()(str(path.resolve())) is False

        world.index(path)

        assert world.people.count() == 0
        assert world.interactions.added == {}
        assert world.source_entity(path, "Quillon Example") is None
        assert world.source_entity(path, "Robin") is None
        assert world.indexer.vector_store.update_document.called


class TestVectorExcludeGlobs:
    def test_matcher_follows_the_setting(self, vault_settings, monkeypatch):
        assert vector_exclude_matcher() is None
        monkeypatch.setattr(settings, "vault_vector_exclude_globs_raw", f"{KB}/**/Raw/**,{KB}/Channel Archive/**")
        excluded = vector_exclude_matcher()
        assert excluded(abs_path(vault_settings, f"{KB}/Funders/Acme/Raw/a.md"))
        assert excluded(abs_path(vault_settings, f"{KB}/Funders/Acme/Raw/a.md_4"))
        assert excluded(abs_path(vault_settings, f"{KB}/Channel Archive/2026/a.md"))
        assert not excluded(abs_path(vault_settings, f"{KB}/Funders/Acme/Acme.md"))

    def test_glob_helper_accepts_any_list(self, vault_settings):
        assert glob_path_matcher([]) is None
        assert glob_path_matcher(["Notes/*.md"])(abs_path(vault_settings, "Notes/a.md"))


class TestVectorExcludedIndexing:
    def test_excluded_note_reaches_keyword_index_but_not_the_vector_store(self, world, monkeypatch):
        monkeypatch.setattr(settings, "vault_vector_exclude_globs_raw", f"{KB}/Raw/**")
        raw = world.note(f"{KB}/Raw/dump.md", "# Dump\n\nzzexactphrase lives here.\n")
        kept = world.note(f"{KB}/Synthesis/page.md", "# Page\n\nSynthesis text.\n")

        world.index(raw)
        world.index(kept)

        vectors = world.indexer.vector_store
        assert [c.args[0] for c in vectors.delete_document.call_args_list] == [str(raw.resolve())]
        written = [c.args[1]["file_path"] for c in vectors.update_document.call_args_list]
        assert written == [str(kept.resolve())]
        indexed = [c.kwargs["doc_id"] for c in world.indexer.bm25_index.add_document.call_args_list]
        assert any(i.startswith(str(raw.resolve())) for i in indexed)


class FakeVectors:
    def __init__(self):
        self.deleted: list[list[str]] = []

    def delete_documents(self, paths):
        self.deleted.append(list(paths))

    def delete_document(self, path):
        self.deleted.append([path])


@pytest.fixture
def indexed_vault(tmp_path, monkeypatch):
    """A vault whose notes are all indexed already, as a run before the setting left it."""
    root = tmp_path / "vault"
    rels = [f"{KB}/Raw/a.md", f"{KB}/Raw/b.md", f"{KB}/Synthesis/c.md", "Notes/d.md"]
    state = {}
    for rel in rels:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# Note\n\ntext\n")
        state[str(path)] = path.stat().st_mtime
    monkeypatch.setattr(settings, "vault_path", root)
    monkeypatch.setattr(settings, "vault_index_exclude_globs_raw", "")
    monkeypatch.setattr(settings, "vault_vector_exclude_globs_raw", "")
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps(state))

    indexer = IndexerService(vault_path=str(root), db_path=str(tmp_path / "db"), tag_store=MagicMock(get=lambda k: None), connect_stores=False)
    indexer.INDEX_STATE_FILE = str(state_file)
    indexer.vector_store = FakeVectors()
    indexer.bm25_index = BM25Index(db_path=str(tmp_path / "bm25.db"))
    monkeypatch.setattr(IndexerService, "_invalidate_queued_summary", staticmethod(lambda path: None))
    indexer.root = root
    indexer.state_file = state_file
    return indexer


class TestVectorPurge:
    def test_unchanged_excluded_files_are_purged_on_the_next_run(self, indexed_vault, monkeypatch):
        monkeypatch.setattr(settings, "vault_vector_exclude_globs_raw", f"{KB}/Raw/**")

        assert indexed_vault.scan_changes(compare_tags=False)["vector_purge"] == 2
        assert indexed_vault.index_all(skip_summaries=True) == 0

        purged = sorted(p for batch in indexed_vault.vector_store.deleted for p in batch)
        assert purged == sorted(str((indexed_vault.root / f"{KB}/Raw/{n}.md").resolve()) for n in "ab")
        assert json.loads(indexed_vault.state_file.read_text())[VECTOR_EXCLUDE_STATE_KEY] == [f"{KB}/Raw/**"]

    def test_second_run_neither_purges_nor_reindexes_unchanged_files(self, indexed_vault, monkeypatch):
        monkeypatch.setattr(settings, "vault_vector_exclude_globs_raw", f"{KB}/Raw/**")
        indexed_vault.index_all(skip_summaries=True)
        indexed_vault.vector_store.deleted.clear()

        assert indexed_vault.scan_changes(compare_tags=False)["vector_purge"] == 0
        assert indexed_vault.scan_changes(compare_tags=False)["to_index"] == []
        assert indexed_vault.index_all(skip_summaries=True) == 0
        assert indexed_vault.vector_store.deleted == []

    def test_no_setting_touches_nothing(self, indexed_vault):
        assert indexed_vault.scan_changes(compare_tags=False)["vector_purge"] == 0
        indexed_vault.index_all(skip_summaries=True)
        assert indexed_vault.vector_store.deleted == []
        assert VECTOR_EXCLUDE_STATE_KEY not in json.loads(indexed_vault.state_file.read_text())

    def test_failed_purge_is_retried_next_run(self, indexed_vault, monkeypatch):
        monkeypatch.setattr(settings, "vault_vector_exclude_globs_raw", f"{KB}/Raw/**")

        def boom(paths):
            raise RuntimeError("chroma down")

        monkeypatch.setattr(indexed_vault.vector_store, "delete_documents", boom)
        indexed_vault.index_all(skip_summaries=True)
        assert VECTOR_EXCLUDE_STATE_KEY not in json.loads(indexed_vault.state_file.read_text())
        assert indexed_vault.scan_changes(compare_tags=False)["vector_purge"] == 2

    def test_negated_entry_keeps_a_note_in_the_vector_store(self, indexed_vault, monkeypatch):
        monkeypatch.setattr(settings, "vault_vector_exclude_globs_raw", f"{KB}/Raw/**,!{KB}/Raw/b.md")

        changes = indexed_vault.scan_changes(compare_tags=False)
        indexed_vault.index_all(skip_summaries=True)

        assert changes["vector_purge"] == 1
        assert indexed_vault.vector_store.deleted == [[str(indexed_vault.root / f"{KB}/Raw/a.md")]]

    def test_files_that_stop_matching_are_embedded_again(self, indexed_vault, monkeypatch):
        monkeypatch.setattr(settings, "vault_vector_exclude_globs_raw", f"{KB}/Raw/**")
        indexed_vault.index_all(skip_summaries=True)

        monkeypatch.setattr(settings, "vault_vector_exclude_globs_raw", f"{KB}/Raw/a.md")
        changes = indexed_vault.scan_changes(compare_tags=False)

        assert changes["to_index"] == [str(indexed_vault.root / f"{KB}/Raw/b.md")]
        assert changes["vector_purge"] == 0


class FakeEmbeddings:
    """Two-dimensional vectors derived from the text, so distances are predictable."""

    def embed_text(self, text):
        return [float(text), 1.0]

    def embed_texts(self, texts):
        return [self.embed_text(t) for t in texts]


@pytest.fixture
def store():
    import chromadb

    name = f"synthetic-{uuid.uuid4().hex}"
    client = chromadb.EphemeralClient()
    built = VectorStore.__new__(VectorStore)
    built.collection_name = name
    built._client = client
    built._collection = client.get_or_create_collection(name=name, metadata={"hnsw:space": "l2"})
    built._embedding_service = FakeEmbeddings()
    yield built
    client.delete_collection(name)


def add_files(store, folder, count, start=0):
    paths = []
    for i in range(start, start + count):
        path = f"/vault/{folder}/n{i:03}.md"
        store.add_document(
            [{"content": str(i), "chunk_index": 0}],
            {"file_path": path, "file_name": f"n{i:03}.md", "modified_date": "2026-01-01", "note_type": "Work"},
        )
        paths.append(path)
    return paths


class TestLargePathFilter:
    def test_delete_documents_removes_every_chunk_of_the_paths_in_batches(self, store, monkeypatch):
        monkeypatch.setattr(vectorstore_module, "FILE_PATH_BATCH", 3)
        gone = add_files(store, "Raw", 8)
        kept = add_files(store, "Kept", 2, start=100)

        store.delete_documents(gone)

        assert store.file_paths_matching() == set(kept)

    def test_dense_path_list_is_one_vector_query_not_one_per_batch(self, store, monkeypatch):
        monkeypatch.setattr(vectorstore_module, "FILE_PATH_BATCH", 3)
        folder = add_files(store, "Big", 40)
        add_files(store, "Other", 10, start=100)
        calls = []
        real_query = store._collection.query
        store._collection.query = lambda **kw: calls.append(kw) or real_query(**kw)

        hits = store.search("5", top_k=4, file_paths=folder, fetch_count=4)

        assert len(calls) == 1
        assert {h["file_path"] for h in hits} <= set(folder)
        assert len(hits) == 4

    def test_result_equals_the_batched_query(self, store, monkeypatch):
        monkeypatch.setattr(vectorstore_module, "FILE_PATH_BATCH", 3)
        folder = add_files(store, "Big", 40)
        add_files(store, "Other", 10, start=100)
        embedding = store._embedding_service.embed_text("17")

        sampled = store._query_restricted(embedding, 5, [], folder)
        monkeypatch.setattr(vectorstore_module, "OVERSAMPLE_MIN", 0)
        monkeypatch.setattr(vectorstore_module, "OVERSAMPLE_FACTOR", 0)
        monkeypatch.setattr(store, "_query_oversampled", lambda *a, **k: None)
        batched = store._query_restricted(embedding, 5, [], folder)

        assert sampled["ids"] == batched["ids"]
        assert sampled["distances"] == batched["distances"]

    def test_sparse_allowed_set_falls_back_and_still_finds_its_nearest_chunks(self, store, monkeypatch):
        monkeypatch.setattr(vectorstore_module, "FILE_PATH_BATCH", 3)
        monkeypatch.setattr(vectorstore_module, "OVERSAMPLE_MIN", 5)
        monkeypatch.setattr(vectorstore_module, "OVERSAMPLE_FACTOR", 1)
        # The allowed files sit far from the query, behind many nearer chunks.
        add_files(store, "Near", 40)
        far = add_files(store, "Far", 8, start=500)
        embedding = store._embedding_service.embed_text("0")

        res = store._query_restricted(embedding, 4, [], far)

        assert [i.rsplit("::", 1)[0] for i in res["ids"][0]] == far[:4]

    def test_small_collection_is_answered_from_the_one_query(self, store, monkeypatch):
        monkeypatch.setattr(vectorstore_module, "FILE_PATH_BATCH", 3)
        folder = add_files(store, "Big", 6)
        embedding = store._embedding_service.embed_text("0")
        calls = []
        real_query = store._collection.query
        store._collection.query = lambda **kw: calls.append(kw) or real_query(**kw)

        res = store._query_restricted(embedding, 50, [], folder)

        assert len(calls) == 1
        assert len(res["ids"][0]) == 6
