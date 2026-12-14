# Search & Indexing Pipeline

> **Status:** Complete
> **Owner:** Search Pipeline
> **Last Updated:** 2026-11-03

How LifeOS searches across vault content using hybrid vector + keyword search.

---

## Pipeline Overview

```
Query → Name Expansion → [Vector Search + BM25 Search] → RRF Fusion → Boosting → Dedup → Reranking → Bulk Blending → Results
```

---

## Components

### 1. Name Expansion

Nicknames are expanded to canonical names (e.g., "Al" → "Alex") before search. This ensures queries about people match documents regardless of which name variant was used.

### 2. Dual Search

- **Vector Search**: Semantic similarity via ChromaDB embeddings
- **BM25 Search**: Keyword matching via SQLite FTS5; every query term is quoted so no input character is FTS5 syntax. A strict all-terms query runs first; any remaining slots up to the limit are filled with any-term (stop words removed) matches not already returned, unless the strict query already filled the limit; results carry `match_mode` (`and` rows first, then `or`)

Both searches run in parallel and their results are combined.

### 3. RRF Fusion

Reciprocal Rank Fusion combines results from both search backends:

```
score = Σ 1/(60 + rank)
```

This normalizes rankings across different scoring scales.

### 4. Boosting

Post-fusion boosting adjusts scores based on:
- **Recency**: 0-50% boost for newer documents
- **Filename match**: 2x boost when the query matches a filename

### 5. Deduplication

`deduplicate_overlapping_chunks()` removes near-duplicate results from the same source file. With 20% chunk overlap, adjacent chunks from the same document may both appear in results. The deduplicator keeps only the highest-scored chunk when adjacent chunks from the same file are present.

### 6. Reranking

A cross-encoder reranker (`api/services/reranker.py`) re-scores top results for relevance. Unlike bi-encoder similarity (used in vector search), the cross-encoder processes query and document together, catching nuances like negation and specificity.

- **Model**: `cross-encoder/ms-marco-MiniLM-L6-v2` (configurable via `LIFEOS_RERANKER_MODEL`)
- **Toggle**: Enabled by default, configurable via `LIFEOS_RERANKER_ENABLED`
- **Protected indices**: For factual queries (as determined by `query_classifier.py`), high-signal results containing query keywords are protected from being displaced by reranking. Semantic queries have no protected results.
- **Candidate pool**: Fetches `rerank_candidates` (default 50) results from the hybrid pipeline, then re-ranks and returns `top_k`

### 7. Bulk Content

A note under a folder in `LIFEOS_VAULT_NO_PEOPLE_PATHS` is bulk content, decided from the chunk's path at query time (`api/services/bulk_content.py`), so there is nothing to re-embed or backfill. With no folder configured, the arms are called as usual.

`LIFEOS_VAULT_SEARCH_ORDINARY_GLOBS` (vault-relative globs, the syntax of `LIFEOS_VAULT_INDEX_EXCLUDE_GLOBS`) carves notes out of the bulk set: a note under a no-people folder that matches a glob ranks as an ordinary result. It changes ranking only. The note still creates no people, links, interactions or source entities, because that rule reads `LIFEOS_VAULT_NO_PEOPLE_PATHS` alone, as does the [CRM list lookup](../product/crm-people.md#lists). Empty by default.

All three vault glob lists (`LIFEOS_VAULT_INDEX_EXCLUDE_GLOBS`, `LIFEOS_VAULT_SEARCH_ORDINARY_GLOBS`, `LIFEOS_VAULT_VECTOR_EXCLUDE_GLOBS`) share one matcher, `matches_exclude_globs` in `api/services/index_exclusion.py`. An entry starting with `!` removes matches: a path matches a list when it matches at least one positive glob and no `!` glob, and a list of only `!` entries matches nothing. A chunk id is tested as both itself and its file path, and a `!` match on either form rejects it. For example, `F/*.md,F/Funders/*/*.md,!F/Funders/*/* - *.md,F/Indexes/**,!F/Indexes/Timeline/**` matches `F/Funders/Acme/Acme.md` and `F/Indexes/Funders.md` but not `F/Funders/Acme/Acme - Questions.md` or `F/Indexes/Timeline/2024.md`.

Bulk chunks compete only among themselves, so they can't take an ordinary note's candidate slot or reach the cross-encoder. Chroma can't filter on a path prefix, so the vector arm fetches the nearest 400 chunks and splits them; if bulk chunks take most of those, the ordinary pool is smaller and the keyword arm carries more. The keyword arm runs one query for each kind, skipping the bulk one when ordinary results already hold all the terms and fill `top_k`. Corpus-wide BM25 statistics still count bulk chunks.

A bulk chunk holding all of a query's terms when no ordinary note does leads the results. Other bulk chunks only fill slots ordinary results left empty. A result set holds at most 30% bulk chunks, and at least one when the query asks for one. No recency, name or facet boost applies to them. A list is reached by its exact words, a `folder` facet or the [CRM lookup](../product/crm-people.md#lists): facets that leave only bulk files rank them as usual, with no bound. `include_bulk=False` leaves them out entirely, and person briefings and meeting prep use it.

### Query Classification Impact

The query classifier (`api/services/query_classifier.py`) determines whether a query is factual or semantic. This affects the pipeline:
- **Factual queries**: Up to 3 top results containing query keywords are protected from reranking displacement
- **Semantic queries**: All results are eligible for reranking reorder

---

### What Gets Indexed

Every `.md` file in the vault except those under `_`-prefixed folders. Bulk content (`LIFEOS_VAULT_NO_PEOPLE_PATHS`, frontmatter `people: false` or `generated:`) is indexed for search like any other note and contributes no people data; see [Data & Sync](data-and-sync.md). A note under one of those folders ranks as in [Bulk Content](#7-bulk-content).

Notes matching `LIFEOS_VAULT_VECTOR_EXCLUDE_GLOBS` are chunked into the keyword index but not embedded, so only BM25 finds them. The index state records the globs the vector store was last reconciled with (`__vector_exclude_globs__`). When they differ from the setting, the next index run, incremental or full and whether or not the files changed, deletes the Chroma chunks of every indexed note that matches the current globs but not the recorded ones (one `file_path $in` delete per 2,000 paths), and drops from the state the notes that match the recorded globs but not the current ones, so that run embeds them. The globs are recorded only after the delete succeeds, so a failure is retried. `scan_changes` reports the pending files as `vector_purge`, so the 15-minute vault index job does not skip as idle. An excluded note indexed later never reaches Chroma, and any chunks it has there are deleted. BM25 holds more chunks than Chroma by the size of the excluded set.

### Chunking and the embedding ceiling

`api/services/chunker.py` cuts a note into chunks before embedding. A note of 500 tokens or fewer (by `tiktoken`) is one chunk. A longer note is cut into windows of about 384 words with a 38-word overlap. A meeting note (frontmatter `granola_id` or `wispr_id`) is cut by header, and a section over 500 tokens is cut into windows the same way. Each chunk then gets its contextual prefix, and every chunk goes to the keyword index as well as the vector store.

Every chunk is held to a hard limit of `LIFEOS_EMBEDDING_MAX_SEQ_LENGTH` minus 256 tokens (1,792 by default), counted in the embedding model's own tokens from its locally cached tokenizer, never downloaded. The 256 are room for the prefix. A chunk over the limit, such as a long table, a URL or an unbroken run of text, is split on token boundaries into near-equal pieces that share up to 50 tokens, with its header carried to each piece; a chunk within the limit is untouched. No text is dropped: the keyword index and the summarizer receive all of it. If the model's tokenizer is not cached, sizes are measured with `tiktoken`, and with a four-characters-per-token estimate if that is missing too.

`LIFEOS_EMBEDDING_MAX_SEQ_LENGTH` (2,048 by default) is also the embedding service's ceiling on the tokens of any text it encodes, queries included. The model is held to the lower of this and its own limit. Text over the ceiling is left out of its vector only; the stored text is unchanged, and the service logs how many texts and how long (never the text). The chunk limit keeps vault notes under the ceiling, so for them the log never appears and the keyword index holds all of the text. Slack messages, calendar events and person profiles are embedded whole without the chunker, and the keyword index does not hold them: a Slack message over the ceiling (a very small fraction of messages) has its tail left out of the vector, and that tail is reachable only by reading the stored message.

Chunks are cut when a note is indexed. Chunks already stored are replaced only when their note changes. A chunk within the limit is never altered, so nothing is re-embedded because of the limit.

### Vault Tags

`api/services/vault_tagger.py` derives per-note facets (document type, domain, primary and secondary topics, project, actionability, has-decision, sensitivity) into `data/vault_tags.db` via `api/services/vault_tag_store.py`, a database separate from `bm25_index.db`. Rows are keyed by file path and current while the content hash and the taxonomy `vocab_version` match; modification time never triggers re-tagging. Closed-set facets come from one Jev call per note, gated by `LIFEOS_JEV_VAULT_TAGGING`, a folder allowlist, and an on-box sensitivity rule; raw probabilities are stored so thresholds can change without re-inference. Tags are never written to frontmatter. See [configuration.md](../../guides/configuration.md) for the privacy contract.

**Operator labels as evidence.** For every non-restricted note, whether or not Jev is called: a frontmatter `type:` mapped by the taxonomy's `type_doc_types` sets `doc_type` with confidence 1.0 and `doc_type_source` `frontmatter`, and Jev is not asked the document-type question (other facets are still asked); otherwise the source is `jev`, or `code` for a record Jev never saw (rows written before the column existed read as `jev`). A human tag (frontmatter or inline) mapped by `tag_topics` always appears among the stored topics: as a secondary topic, or as the primary topic with confidence 1.0 when no primary exists or the classifier named only the topic's parent domain. `topics_json` records the mapped topics under `from_tags`. A `topic` facet matches a note's primary or secondary topics. `people/<slug>` tags are candidate names for the note's `people` metadata (the slug's hyphens and underscores read as spaces, then alias resolution runs as for body text); they never become `tag:` metadata keys or `tags` metadata.

**Meeting notes.** A note is a meeting note when its frontmatter has `granola_id` or `wispr_id` (a path containing `Granola` also qualifies for indexing). Meeting notes are chunked by header, their chunks carry a `meeting notes ... with <attendees>` context prefix, and their people mentions are attributed to a `meeting` source entity with the note's `provider`, wherever the file lives in the vault.

**Tag phrase in chunk context.** Each chunk's contextual prefix (`generate_chunk_context`) carries a tag phrase when the file's tag row has `doc_type_conf` of 0.6 or above: `Classified as <doc_type> in the <domain> domain about <topic>`, plus ` for project <project>` when `project_conf` is 0.6 or above and the project is not `none`. Underscores and `/` in tag values become spaces (`work/hiring` reads `work hiring`), parts without a value are omitted, and no people names appear. The prefix is embedded and keyword-indexed with the chunk, so a note is reachable by what it is about even when its body never uses the word. The indexer looks the row up by vault-relative POSIX path, the key `sync_vault_tag.py` writes; a missing store or row leaves the prefix unchanged. A change to a file's phrase tuple re-embeds it on the next reindex — see [data-and-sync.md](data-and-sync.md).

### Facets

`HybridSearch.search(..., facets=SearchFacets(...))` (`api/services/search_facets.py`) narrows a search by `folder`, `note_type`, `people`, `tags` (human tags), and the machine facets `doc_type`, `domain`, `topic`, `project`. A list matches any of its items; different facets must all match. The `/api/search` `filters`, the `search_vault` orchestrator tool, and the `lifeos_search` MCP tool expose the same fields.

Facets resolve to a set of allowed absolute file paths that both arms use as a pre-filter before ranking:

| Facet | Source |
|-------|--------|
| `doc_type`, `domain`, `topic`, `project` | Vault tag store. It keys vault-relative paths; they are joined to the resolved (symlink-free) `settings.vault_path`, the same resolution the indexer keys files by, to match the absolute paths the indexes use. A missing or empty store matches nothing. A `topic` matches a note whose primary or secondary topic it is, or whose stored topic distribution ranks it within the top `TOPIC_MATCH_TOP_K` or gives it probability of at least `TOPIC_MATCH_MIN_P` (`vault_tag_store.py`; chosen by `scripts/jev_eval/calibrate_topic_match.py` against notes carrying a mapped human tag). A parent `topic` matches its `parent/child` topics the same way. Only matching widens; the stored primary topic is unchanged. The distribution is mirrored on every `upsert` into the `vault_tag_topics` side table (`file_path`, `topic`, `p`, `rank`; only topics with p > 0) so a query never parses JSON; over 9,000 synthetic rows a topic query takes about 16 ms. |
| `note_type` | Alias for a vault folder (`Work`, `Personal`, `LifeOS`, `Granola`, `ML` = `Work/ML`, `Other` = the rest), resolved by path; other values match stored chunk metadata |
| `tags` | Vector-store chunk metadata: each tag is also stored as a boolean key `tag:<lowercased tag>` (the JSON `tags` string remains). Every nightly vault reindex runs a metadata-only scan of all chunks (`VectorStore.backfill_search_keys`, no re-embedding) that writes the `tag:` keys onto chunks whose JSON `tags` are non-empty and the `modified_day` key onto chunks lacking it; a complete chunk is not written, so completion is never inferred from a marker and a replaced or partially migrated collection is repaired. The run reports `search_keys_backfilled`; on a synthetic 48,000-chunk collection the first pass writes every chunk in about 5 s and a no-op pass takes about 1.5 s. |
| `people` | Whole person values, compared case-insensitively without stemming. The BM25 `people` column (space-joined, stemmed) only narrows candidate files; each candidate is confirmed against the vector store's per-chunk `people` lists, so `Robert` never matches `Roberts` and `Stone Blake` never matches `Avery Stone` plus `Blake Reed`. |
| `folder` | Vault-relative directory, matched on a path-segment boundary (`Work/Meetings` never matches `Work/Meetings-old`); a value that escapes the vault matches nothing. Applied as a prefix test on the other facets' sets, or as a prefix scan of the BM25 catalog when it is the only facet. |

The vector arm restricts with a Chroma `where` on `file_path` (`$in`). A set longer than 2,000 paths is first tried as one unfiltered query for the nearest `max(20 x fetch_count, 1,000)` chunks, cut to the allowed paths (`VectorStore._query_oversampled`). That equals the exact result whenever it holds `fetch_count` allowed chunks, or the query returned every chunk, which a folder facet over a large folder satisfies in one request. Otherwise the set runs as batched `$in` queries whose candidates are merged by distance, so the result equals one unbounded query without an oversized parameter list. On a synthetic 48,000-chunk, 9,600-file collection (1,536 dimensions) a restricted vector query costs about 40 ms up to 2,000 files, about 70 ms for 4,000 and about 190 ms for the whole set, against 4 ms unrestricted. The BM25 arm restricts inside the FTS query with a per-row path check, applied before `LIMIT`, so a selective restriction still fills the candidate list.

A `date_from`/`date_to` window (inclusive) constrains candidates before either arm's limit. Each chunk carries an integer `modified_day` (days since 1970-01-01, from `modified_date`; `-1000000` when the date does not parse). The vector arm adds a `modified_day` range clause (`$gte`/`$lte`, `$and`ed with any other `where`) inside the query, OR `modified_day = -1000000` so undated chunks pass; chunks not yet backfilled carry no key and are excluded until the reindex writes it. The BM25 arm checks `doc_dates` inside the FTS query, and undated chunks pass there too. On a synthetic 48,000-chunk collection (32 dimensions) fetching 50 candidates costs about 2 ms unwindowed, about 50 ms with half the chunks in the window and about 12 ms with 2%. The `/api/search` `filters.date_from/to` are intersected with the top-level `date_from/to` and behave identically.

A facet set that matches zero files returns `[]` immediately; nothing is recorded as a degradation. With no facets the arms are called exactly as without this feature. With `SearchFacets(..., boost=True)` nothing is filtered; results whose file matches the facets have their fused score multiplied by `LIFEOS_SEARCH_FACET_BOOST` (default 1.2). The `search_attribution` span records the names of the facets used, never their values.

## Key Files

| File | Purpose |
|------|---------|
| `api/services/hybrid_search.py` | Main search logic |
| `api/services/vectorstore.py` | ChromaDB wrapper |
| `api/services/bm25_index.py` | BM25 index |
| `api/services/search_facets.py` | Facet model and facet-to-allowed-paths resolution |
| `api/services/query_classifier.py` | Factual vs semantic detection |
| `api/services/reranker.py` | Cross-encoder re-ranking service |
| `api/services/query_router.py` | LLM-based source routing + person name extraction |
| `api/services/person_indexer.py` | People index: search and finding people by description (see [Data & Sync](data-and-sync.md)) |
| `api/services/vault_tagger.py`, `api/services/vault_tag_store.py` | Per-note facet tagging and its rebuildable store |

## Related Documents

- [Data & Sync](data-and-sync.md) -- Data ingestion and vector store indexing
- [Architecture](architecture.md) -- System architecture and code structure
- [ADR-004: Hybrid Search](../../adr/004-hybrid-search.md) -- Why both vector and keyword search
- [ADR-012: Embedding Pipeline](../../adr/012-embedding-pipeline.md) -- Encoder model choice, GPU/CPU fallback, OOM protection
