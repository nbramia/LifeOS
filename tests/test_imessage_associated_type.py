"""associated_message_type: export, migration, refresh and REST contract."""
import json
import shutil
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routes import imessage as imessage_routes
from api.services.imessage import IMessageStore, datetime_to_apple_timestamp
from scripts import refresh_imessage_message_types as refresh_cli

pytestmark = pytest.mark.unit

PHONE = "+15550001111"
PERSON = "00000000-0000-4000-8000-000000000001"
BASE = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=1)

LEGACY_SCHEMA = """
    CREATE TABLE messages (
        rowid INTEGER PRIMARY KEY, text TEXT, timestamp TEXT NOT NULL,
        is_from_me INTEGER NOT NULL, handle TEXT NOT NULL,
        handle_normalized TEXT, service TEXT NOT NULL, person_entity_id TEXT
    );
    CREATE TABLE sync_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def make_source(path, types, with_column=True):
    """chat.db stand-in; ``types`` maps rowid -> associated_message_type."""
    with closing(sqlite3.connect(path)) as conn, conn:
        # The type column has no declared affinity, so invalid values keep
        # their storage class.
        column = ", associated_message_type" if with_column else ""
        conn.executescript(f"""
            CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT);
            INSERT INTO handle VALUES (1, '{PHONE}'), (2, '+15550002222');
            CREATE TABLE message (
                ROWID INTEGER PRIMARY KEY, text TEXT, attributedBody BLOB,
                date INTEGER, is_from_me INTEGER, handle_id INTEGER,
                service TEXT{column}
            );
        """)
    add_source_rows(path, types, with_column)
    return path


def add_source_rows(path, types, with_column=True):
    with closing(sqlite3.connect(path)) as conn, conn:
        for rowid, value in types.items():
            row = [rowid, f"synthetic {rowid}", None,
                   datetime_to_apple_timestamp(BASE + timedelta(seconds=rowid)), 1, 1, "iMessage"]
            if with_column:
                row.append(value)
            conn.execute(f"INSERT INTO message VALUES ({','.join('?' * len(row))})", row)


def make_legacy_store(path, source):
    """Export ``source`` and rewrite the result in the schema without the column."""
    exported = path.with_name("exported.db")
    store = IMessageStore(str(exported))
    store.SOURCE_DB_PATH = source
    store.export_from_source()
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(LEGACY_SCHEMA)
        conn.execute("ATTACH ? AS e", (str(exported),))
        with conn:
            conn.execute(
                "INSERT INTO messages SELECT rowid, text, timestamp, is_from_me, handle,"
                " handle_normalized, service, ? FROM e.messages", (PERSON,))
            conn.execute("INSERT INTO sync_state SELECT * FROM e.sync_state")
    return path


def rows(path, columns="*"):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(f"SELECT {columns} FROM messages ORDER BY rowid").fetchall()


def types_of(path):
    return dict(rows(path, "rowid, associated_message_type"))


def cursor_of(path):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute("SELECT * FROM sync_state").fetchall()


def edit(path, sql, params=()):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(sql, params)


@pytest.fixture
def legacy(tmp_path):
    """(store, source) where the store was exported without the type column."""
    source = make_source(tmp_path / "chat.db", {1: 0, 2: 2000, 3: 3001, 4: None, 5: 1000})
    store = IMessageStore(str(make_legacy_store(tmp_path / "imessage.db", source)))
    store.SOURCE_DB_PATH = source
    return store, source


class TestExport:
    def test_fresh_incremental_and_full_resync_keep_exact_values(self, tmp_path):
        source = make_source(tmp_path / "chat.db", {1: 0, 2: 2000})
        store = IMessageStore(str(tmp_path / "imessage.db"))
        store.SOURCE_DB_PATH = source
        store.export_from_source()
        assert types_of(store.storage_path) == {1: 0, 2: 2000}

        add_source_rows(source, {3: 3006, 4: 0})
        assert store.export_from_source()["messages_exported"] == 2
        expected = {1: 0, 2: 2000, 3: 3006, 4: 0}
        assert types_of(store.storage_path) == expected

        store.export_from_source(full_resync=True)
        assert types_of(store.storage_path) == expected

    def test_null_and_invalid_values_are_unknown(self, tmp_path):
        source = make_source(tmp_path / "chat.db", {1: None, 2: "2000", 3: 2.0, 4: b"\x00", 5: ""})
        store = IMessageStore(str(tmp_path / "imessage.db"))
        store.SOURCE_DB_PATH = source
        store.export_from_source()
        assert types_of(store.storage_path) == dict.fromkeys(range(1, 6))

    def test_source_without_the_column_exports_unknown(self, tmp_path):
        source = make_source(tmp_path / "chat.db", {1: None, 2: None}, with_column=False)
        store = IMessageStore(str(tmp_path / "imessage.db"))
        store.SOURCE_DB_PATH = source
        assert store.export_from_source()["messages_exported"] == 2
        assert types_of(store.storage_path) == {1: None, 2: None}
        assert store.refresh_associated_message_types()["source_type_unknown"] == 2


class TestMigration:
    def test_adds_nullable_column_and_keeps_everything_else(self, tmp_path):
        source = make_source(tmp_path / "chat.db", {1: 0, 2: 2000})
        path = make_legacy_store(tmp_path / "imessage.db", source)
        before, cursor = rows(path), cursor_of(path)

        for _ in range(2):  # opening an up-to-date store changes nothing
            store = IMessageStore(str(path))
            assert rows(path) == [(*row, None) for row in before]
            assert cursor_of(path) == cursor

        # Migrating does not re-export: only rows past the cursor are read.
        store.SOURCE_DB_PATH = source
        add_source_rows(source, {3: 2001})
        assert store.export_from_source()["messages_exported"] == 1
        assert types_of(path) == {1: None, 2: None, 3: 2001}

    def test_reads_survive_a_legacy_file_replacing_an_open_store(self, tmp_path):
        """The Apple import copies the export over the live store file."""
        source = make_source(tmp_path / "chat.db", {1: 0})
        legacy_path = make_legacy_store(tmp_path / "legacy.db", source)
        store = IMessageStore(str(tmp_path / "imessage.db"))
        shutil.copy2(legacy_path, store.storage_path)

        for records in (
            store.query_messages(),
            store.search_messages("synthetic"),
            store.get_messages_for_phone(PHONE),
            store.get_messages_for_entity(PERSON),
        ):
            assert [(r.rowid, r.associated_message_type) for r in records] == [(1, None)]


class TestRefresh:
    def test_fills_verified_rows_and_touches_nothing_else(self, legacy):
        store, source = legacy
        path = store.storage_path
        other = "rowid, text, timestamp, is_from_me, handle, handle_normalized, service, person_entity_id"
        before, cursor = rows(path, other), cursor_of(path)
        add_source_rows(source, {6: 0})  # not exported yet; refresh must not add it

        stats = store.refresh_associated_message_types()
        assert types_of(path) == {1: 0, 2: 2000, 3: 3001, 4: None, 5: 1000}
        assert (stats["examined"], stats["updated"], stats["source_type_unknown"]) == (5, 4, 1)
        assert stats["complete"] is True
        assert rows(path, other) == before
        assert cursor_of(path) == cursor

        again = store.refresh_associated_message_types()
        assert (again["examined"], again["updated"]) == (1, 0)
        assert types_of(path) == {1: 0, 2: 2000, 3: 3001, 4: None, 5: 1000}
        assert store.export_from_source()["messages_exported"] == 1

    @pytest.mark.parametrize("change", [
        "text = 'different synthetic text'",
        "text = NULL",
        "date = date + 1000000000",
        "date = 0",
        "is_from_me = 0",
        "handle_id = 2",
        "handle_id = 0",
    ])
    def test_a_different_message_at_the_rowid_stays_unknown(self, legacy, change):
        store, source = legacy
        edit(source, f"UPDATE message SET {change} WHERE ROWID = 2")
        stats = store.refresh_associated_message_types()
        assert stats["source_mismatch"] == 1
        assert types_of(store.storage_path) == {1: 0, 2: None, 3: 3001, 4: None, 5: 1000}

    def test_missing_source_row_and_bad_stored_timestamp_stay_unknown(self, legacy):
        store, source = legacy
        edit(source, "DELETE FROM message WHERE ROWID = 1")
        edit(store.storage_path, "UPDATE messages SET timestamp = 'invalid' WHERE rowid = 2")
        stats = store.refresh_associated_message_types()
        assert (stats["source_missing"], stats["source_mismatch"]) == (1, 1)
        assert types_of(store.storage_path) == {1: None, 2: None, 3: 3001, 4: None, 5: 1000}

    def test_text_from_attributed_body_and_subsecond_drift_verify(self, legacy):
        store, source = legacy
        edit(source, "UPDATE message SET text = NULL, attributedBody = ?, date = date + 1000000"
             " WHERE ROWID = 2", (b"streamtyped\x00\x00synthetic 2\x00NSString",))
        assert store.refresh_associated_message_types()["source_mismatch"] == 0
        assert types_of(store.storage_path)[2] == 2000

    def test_bounded_runs_resume_past_unresolvable_rows(self, legacy, monkeypatch):
        store, source = legacy
        monkeypatch.setattr("api.services.imessage._REFRESH_BATCH_SIZE", 2)
        edit(source, "DELETE FROM message WHERE ROWID IN (1, 2, 3)")

        first = store.refresh_associated_message_types(max_rows=3)
        assert (first["examined"], first["next_after_rowid"], first["complete"]) == (3, 3, False)
        second = store.refresh_associated_message_types(max_rows=3, after_rowid=3)
        assert (second["examined"], second["updated"], second["complete"]) == (2, 1, True)
        assert types_of(store.storage_path)[5] == 1000

        with pytest.raises(ValueError):
            store.refresh_associated_message_types(max_rows=0)

    def test_retry_after_an_interrupted_run_completes(self, legacy, monkeypatch):
        store, _source = legacy
        monkeypatch.setattr("api.services.imessage._REFRESH_BATCH_SIZE", 2)
        real, calls = store._iter_source_rows, []

        def fail_second(query, params):
            calls.append(params)
            if len(calls) == 2:
                raise sqlite3.OperationalError("disk I/O error")
            return real(query, params)

        monkeypatch.setattr(store, "_iter_source_rows", fail_second)
        with pytest.raises(sqlite3.OperationalError):
            store.refresh_associated_message_types()
        assert types_of(store.storage_path) == {1: 0, 2: 2000, 3: None, 4: None, 5: None}

        store.refresh_associated_message_types()
        assert types_of(store.storage_path) == {1: 0, 2: 2000, 3: 3001, 4: None, 5: 1000}

    def test_row_changed_between_verification_and_write_is_not_filled(self, legacy, monkeypatch):
        store, _source = legacy
        real = store._iter_source_rows

        def change_store_after_read(query, params):
            found = list(real(query, params))
            edit(store.storage_path, "UPDATE messages SET text = 'replaced' WHERE rowid = 2")
            return found

        monkeypatch.setattr(store, "_iter_source_rows", change_store_after_read)
        stats = store.refresh_associated_message_types()
        assert (stats["updated"], stats["changed_during_refresh"]) == (3, 1)
        assert types_of(store.storage_path)[2] is None


    def test_execute_migrates_a_legacy_file_that_replaced_an_open_store(self, tmp_path):
        source = make_source(tmp_path / "chat.db", {1: 0, 2: 2000})
        legacy_path = make_legacy_store(tmp_path / "legacy.db", source)
        store = IMessageStore(str(tmp_path / "imessage.db"))
        store.SOURCE_DB_PATH = source
        shutil.copy2(legacy_path, store.storage_path)
        assert store.refresh_associated_message_types(dry_run=True)["updated"] == 2
        assert store.refresh_associated_message_types()["updated"] == 2
        assert types_of(store.storage_path) == {1: 0, 2: 2000}


class TestRefreshCommand:
    def run(self, store, source, *extra):
        return refresh_cli.main(
            ["--imessage-db", str(store.storage_path), "--source-db", str(source), *extra])

    def test_dry_run_then_execute_prints_counts_only(self, legacy, capsys):
        store, source = legacy
        assert self.run(store, source) == 0
        preview = capsys.readouterr()
        assert json.loads(preview.out)["updated"] == 4
        assert set(types_of(store.storage_path).values()) == {None}

        assert self.run(store, source, "--execute") == 0
        done = capsys.readouterr()
        assert json.loads(done.out)["updated"] == 4
        assert types_of(store.storage_path)[2] == 2000
        for output in (preview, done):
            assert "synthetic" not in output.out + output.err
            assert PHONE not in output.out + output.err

    @pytest.mark.parametrize("journal_mode", ["delete", "wal"])
    @pytest.mark.parametrize("migrated", [False, True])
    def test_preview_leaves_the_store_unchanged(self, tmp_path, capsys, journal_mode, migrated):
        source = make_source(tmp_path / "chat.db", {1: 0, 2: 2000, 3: None})
        path = make_legacy_store(tmp_path / "imessage # 1.db", source)
        if migrated:
            IMessageStore(str(path))
            edit(path, "UPDATE messages SET associated_message_type = 0 WHERE rowid = 1")
        with closing(sqlite3.connect(path)) as conn:
            conn.execute(f"PRAGMA journal_mode={journal_mode}")

        def snapshot():
            with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as conn:
                return {
                    "schema": conn.execute("SELECT type, name, sql FROM sqlite_master").fetchall(),
                    "journal_mode": conn.execute("PRAGMA journal_mode").fetchone(),
                    "row_count": conn.execute("SELECT COUNT(*) FROM messages").fetchone(),
                    "rows": conn.execute("SELECT * FROM messages ORDER BY rowid").fetchall(),
                    "cursor": conn.execute("SELECT * FROM sync_state").fetchall(),
                }

        before, content = snapshot(), path.read_bytes()
        assert before["journal_mode"] == (journal_mode,)
        assert before["row_count"] == (3,)
        assert ("associated_message_type" in str(before["schema"])) is migrated

        args = ["--imessage-db", str(path), "--source-db", str(source)]
        assert refresh_cli.main(args) == 0
        assert path.read_bytes() == content
        assert snapshot() == before
        preview = json.loads(capsys.readouterr().out)
        assert (preview["examined"], preview["updated"]) == ((2, 1) if migrated else (3, 2))

        assert refresh_cli.main([*args, "--execute"]) == 0
        done = json.loads(capsys.readouterr().out)
        assert {**preview, "dry_run": False} == done
        assert types_of(path) == {1: 0, 2: 2000, 3: None}

    def test_preview_sees_rows_still_in_the_wal(self, tmp_path, capsys):
        source = make_source(tmp_path / "chat.db", {1: 0, 2: 2000})
        path = make_legacy_store(tmp_path / "imessage.db", source)
        with closing(sqlite3.connect(path)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            with writer:
                writer.execute("DELETE FROM messages WHERE rowid = 1")
            assert refresh_cli.main(["--imessage-db", str(path), "--source-db", str(source)]) == 0
        assert json.loads(capsys.readouterr().out)["examined"] == 1

    def test_missing_databases_fail_without_creating_them(self, legacy, tmp_path, capsys):
        store, _source = legacy
        absent = tmp_path / "absent.db"
        assert self.run(store, absent) == 1
        assert refresh_cli.main(["--imessage-db", str(absent)]) == 1
        assert not absent.exists()


class TestRestContract:
    @pytest.fixture
    def client(self, legacy, monkeypatch):
        store, _source = legacy
        monkeypatch.setattr(imessage_routes, "get_imessage_store", lambda: store)
        app = FastAPI()
        app.include_router(imessage_routes.router)
        return TestClient(app), store

    @pytest.mark.parametrize("url", [
        "/api/imessage/search?q=synthetic",
        f"/api/imessage/search?phone=%2B{PHONE[1:]}&direction=sent",
        f"/api/imessage/person/{PERSON}",
    ])
    def test_exact_value_or_null_with_other_fields_unchanged(self, client, url):
        http, store = client
        before = http.get(url).json()
        assert [m["associated_message_type"] for m in before["messages"]] == [None] * 5

        store.refresh_associated_message_types()
        after = http.get(url).json()
        assert [m["associated_message_type"] for m in after["messages"]] == [1000, None, 3001, 2000, 0]

        def without_type(body):
            return [{k: v for k, v in m.items() if k != "associated_message_type"}
                    for m in body["messages"]]

        assert without_type(after) == without_type(before)
        assert set(without_type(after)[0]) == {
            "text", "timestamp", "is_from_me", "handle", "handle_normalized",
            "service", "person_entity_id",
        }

    def test_schema_field_is_optional(self, client):
        http, _store = client
        schema = http.get("/openapi.json").json()["components"]["schemas"]["MessageResponse"]
        assert "associated_message_type" in schema["properties"]
        assert "associated_message_type" not in schema["required"]
