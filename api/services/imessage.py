"""
iMessage integration for LifeOS.

Exports iMessage history from macOS Messages database to a local SQLite database,
with support for incremental sync and entity resolution by phone number.

Privacy note: This reads from ~/Library/Messages/chat.db which requires
Full Disk Access permission in System Preferences.
"""
import logging
import re
import sqlite3
import uuid as uuid_mod
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from api.services.imessage_identity import message_key
from api.services.phone_utils import normalize_phone
from config.settings import settings

logger = logging.getLogger(__name__)

LOCAL_TZ = ZoneInfo(settings.timezone)


def _normalize_date_bound(value, *, end: bool) -> Optional[str]:
    """Coerce a date bound into a UTC ISO-8601 string for timestamp comparison.

    Accepts a ``datetime``, a ``YYYY-MM-DD`` string, or a full ISO datetime
    string. The chat orchestrator passes bounds as strings, so this is what
    keeps a date-filtered ``query_messages`` from crashing on ``str.isoformat``.

    Date-only values are expanded to the start (``00:00:00``) or end
    (``23:59:59.999999``) of that day in the configured local timezone, so a
    single-day query (``start_date == end_date``, e.g. "yesterday" or "on
    June 30") covers the whole local day instead of collapsing to midnight.
    Stored timestamps are UTC, so the result is converted to UTC for correct
    lexicographic comparison. Unparseable values are ignored (returns ``None``)
    so a malformed date can never crash or silently empty the query.
    """
    if value is None:
        return None

    if isinstance(value, datetime):
        dt = value
    else:
        s = str(value).strip()
        if not s:
            return None
        is_date_only = len(s) == 10 and s[4] == "-" and s[7] == "-"
        try:
            if is_date_only:
                dt = datetime.strptime(s, "%Y-%m-%d")
                if end:
                    dt = dt.replace(hour=23, minute=59, second=59, microsecond=999999)
            else:
                dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            logger.warning("Ignoring unparseable date bound: %r", value)
            return None

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=LOCAL_TZ)
    return dt.astimezone(timezone.utc).isoformat()

# Apple's epoch starts at 2001-01-01 00:00:00 UTC
# Dates are stored in nanoseconds
APPLE_EPOCH_OFFSET = 978307200  # Seconds from Unix epoch to Apple epoch
NANOS_PER_SECOND = 1_000_000_000


def apple_timestamp_to_datetime(apple_ts: int) -> Optional[datetime]:
    """
    Convert Apple timestamp (nanoseconds since 2001-01-01) to datetime.

    Args:
        apple_ts: Apple timestamp in nanoseconds

    Returns:
        UTC datetime or None if invalid
    """
    if not apple_ts:
        return None
    try:
        # Convert nanoseconds to seconds, then add Apple epoch offset
        unix_ts = (apple_ts / NANOS_PER_SECOND) + APPLE_EPOCH_OFFSET
        return datetime.fromtimestamp(unix_ts, tz=timezone.utc)
    except (ValueError, OSError):
        return None


def datetime_to_apple_timestamp(dt: datetime) -> int:
    """
    Convert datetime to Apple timestamp (nanoseconds since 2001-01-01).

    Args:
        dt: datetime to convert

    Returns:
        Apple timestamp in nanoseconds
    """
    unix_ts = dt.timestamp()
    apple_seconds = unix_ts - APPLE_EPOCH_OFFSET
    return int(apple_seconds * NANOS_PER_SECOND)


def extract_text_from_attributed_body(blob: bytes) -> Optional[str]:
    """
    Extract text content from NSAttributedString binary data.

    Newer iOS/macOS versions store message text in the attributedBody column
    as a binary NSKeyedArchiver/typedstream format instead of the text column.

    Args:
        blob: Binary attributedBody data

    Returns:
        Extracted text content, or None if extraction fails
    """
    if not blob:
        return None

    try:
        # Decode as UTF-8, ignoring invalid bytes
        decoded = blob.decode("utf-8", errors="ignore")

        # Find sequences of printable characters (2+ chars)
        matches = re.findall(r"[\x20-\x7e\u00a0-\uffff]{2,}", decoded)

        # Filter out common metadata/class names
        skip_patterns = {
            "NSMutableAttributedString",
            "NSAttributedString",
            "NSString",
            "NSDictionary",
            "NSNumber",
            "NSArray",
            "NSObject",
            "NSValue",
            "NSFont",
            "NSParagraphStyle",
            "NSColor",
            "NSMutableParagraphStyle",
            "__kIMMessagePartAttributeName",
            "__kIMDataDetectedAttributeName",
            "__kIMFileTransferGUIDAttributeName",
            "__kIMFilenameAttributeName",
            "__kIMInlineMediaHeightAttributeName",
            "__kIMInlineMediaWidthAttributeName",
            "__kIMBaseWritingDirectionAttributeName",
            "streamtyped",
            "$class",
            "$classes",
            "$classname",
        }

        # Find best candidate (longest non-metadata string)
        candidates = [
            m
            for m in matches
            if m not in skip_patterns
            and len(m) > 1
            and not m.startswith("$")
            and not m.startswith("__kIM")
            and not m.startswith("NS")
        ]

        if candidates:
            # Return the longest candidate that looks like actual message content
            return max(candidates, key=len)

        return None
    except Exception:
        return None


@dataclass
class IMessageRecord:
    """Represents a single iMessage/SMS message."""

    rowid: int  # Original ROWID from chat.db (for incremental sync)
    text: str
    timestamp: datetime
    is_from_me: bool
    handle: str  # Phone number or email (raw from iMessage)
    handle_normalized: Optional[str]  # E.164 phone number if applicable
    service: str  # "iMessage", "SMS", "RCS"
    person_entity_id: Optional[str] = None  # Joined PersonEntity ID
    # chat.db message.associated_message_type, unmodified: 0 is an ordinary
    # message, nonzero an associated action such as a reaction. None = unknown.
    associated_message_type: Optional[int] = None


def _exact_int(value) -> Optional[int]:
    """The value if SQLite stored it as an integer, else None (unknown)."""
    return value if type(value) is int else None


def _message_text(text: Optional[str], attributed_body: Optional[bytes]) -> Optional[str]:
    """Exported text of a chat.db row: the text column, else attributedBody."""
    if not text and attributed_body:
        return extract_text_from_attributed_body(attributed_body)
    return text


def _row_to_record(row: sqlite3.Row) -> IMessageRecord:
    """Build a record from a ``SELECT *`` row of the messages table.

    The store file can be replaced underneath a running process by an export
    whose schema has no associated_message_type column; that reads as unknown.
    """
    has_type = "associated_message_type" in row.keys()
    return IMessageRecord(
        rowid=row["rowid"],
        text=row["text"],
        timestamp=datetime.fromisoformat(row["timestamp"]),
        is_from_me=bool(row["is_from_me"]),
        handle=row["handle"],
        handle_normalized=row["handle_normalized"],
        service=row["service"],
        person_entity_id=row["person_entity_id"],
        associated_message_type=(
            _exact_int(row["associated_message_type"]) if has_type else None
        ),
    )


# Store rows checked against the source per refresh query; below SQLite's
# lowest default bound-variable limit (999).
_REFRESH_BATCH_SIZE = 500


class IMessageStore:
    """
    Storage for exported iMessage data.

    Provides:
    - Export from macOS Messages database
    - Incremental sync tracking
    - Query by phone number / person entity
    """

    # Source database path (macOS Messages)
    SOURCE_DB_PATH = Path.home() / "Library" / "Messages" / "chat.db"

    def __init__(
        self, storage_path: str = "./data/imessage.db", ensure_schema: bool = True
    ):
        """
        Initialize the iMessage store.

        Args:
            storage_path: Path to local SQLite database for exports
            ensure_schema: Create or migrate the database on open. False leaves
                the file untouched, for callers that only preview changes.
        """
        self.storage_path = Path(storage_path)
        if ensure_schema:
            self._ensure_schema()

    def _ensure_schema(self) -> None:
        """Create the local database schema if it doesn't exist."""
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)

        with closing(sqlite3.connect(self.storage_path)) as conn, conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS messages (
                    rowid INTEGER PRIMARY KEY,
                    text TEXT,
                    timestamp TEXT NOT NULL,
                    is_from_me INTEGER NOT NULL,
                    handle TEXT NOT NULL,
                    handle_normalized TEXT,
                    service TEXT NOT NULL,
                    person_entity_id TEXT,
                    associated_message_type INTEGER
                );

                CREATE INDEX IF NOT EXISTS idx_messages_handle_normalized
                    ON messages(handle_normalized);

                CREATE INDEX IF NOT EXISTS idx_messages_timestamp
                    ON messages(timestamp);

                CREATE INDEX IF NOT EXISTS idx_messages_person_entity_id
                    ON messages(person_entity_id);

                CREATE TABLE IF NOT EXISTS sync_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
            """)
            columns = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
            if "associated_message_type" not in columns:
                try:
                    conn.execute(
                        "ALTER TABLE messages ADD COLUMN associated_message_type INTEGER"
                    )
                except sqlite3.OperationalError as e:
                    # Another process opening the store added it first.
                    if "duplicate column name" not in str(e).lower():
                        raise

    def _get_last_synced_rowid(self) -> int:
        """Get the last synced ROWID for incremental sync."""
        with closing(sqlite3.connect(self.storage_path)) as conn:
            cursor = conn.execute(
                "SELECT value FROM sync_state WHERE key = 'last_rowid'"
            )
            row = cursor.fetchone()
            return int(row[0]) if row else 0

    def _set_last_synced_rowid(
        self, rowid: int, conn: Optional[sqlite3.Connection] = None
    ) -> None:
        """Update the last synced ROWID.

        Args:
            rowid: New high-water mark.
            conn: Optional caller-owned connection to reuse. When omitted a
                connection is opened and closed for this call.
        """
        sql = """
            INSERT OR REPLACE INTO sync_state (key, value)
            VALUES ('last_rowid', ?)
        """
        if conn is not None:
            with conn:
                conn.execute(sql, (str(rowid),))
            return

        with closing(sqlite3.connect(self.storage_path)) as own_conn, own_conn:
            own_conn.execute(sql, (str(rowid),))

    def export_from_source(
        self,
        limit: Optional[int] = None,
        full_resync: bool = False,
    ) -> dict:
        """
        Export messages from macOS Messages database.

        Args:
            limit: Maximum number of messages to export (for testing)
            full_resync: If True, clear and re-export all data

        Returns:
            Dict with export statistics
        """
        if not self.SOURCE_DB_PATH.exists():
            raise FileNotFoundError(
                f"iMessage database not found at {self.SOURCE_DB_PATH}. "
                "Ensure Full Disk Access is granted."
            )

        if full_resync:
            self._clear_data()

        last_rowid = self._get_last_synced_rowid()
        logger.info(f"Starting iMessage export from ROWID > {last_rowid}")

        stats = {
            "messages_exported": 0,
            "messages_skipped": 0,
            "last_rowid": last_rowid,
            "new_last_rowid": last_rowid,
        }

        # Query source database
        # Include attributedBody for extracting text from newer iOS/macOS versions
        query = """
            SELECT
                m.ROWID,
                m.text,
                m.attributedBody,
                m.date,
                m.is_from_me,
                h.id as handle,
                m.service,
                {associated_message_type} AS associated_message_type
            FROM message m
            LEFT JOIN handle h ON m.handle_id = h.ROWID
            WHERE m.ROWID > ?
            ORDER BY m.ROWID ASC
        """

        if limit:
            query += f" LIMIT {limit}"

        # One destination connection for the whole export. Reconnecting per
        # batch leaks a file descriptor each time and dies at the default
        # macOS `ulimit -n` of 256 partway through a full export.
        with closing(sqlite3.connect(self.storage_path)) as dest_conn:
            batch = []
            max_rowid = last_rowid

            for row in self._iter_source_rows(query, (last_rowid,)):
                rowid = row["ROWID"]
                text = row["text"]
                attributed_body = row["attributedBody"]
                apple_ts = row["date"]
                is_from_me = bool(row["is_from_me"])
                handle = row["handle"] or ""
                service = row["service"] or "Unknown"

                # Try text field first, then attributedBody
                final_text = _message_text(text, attributed_body)

                # Skip messages with no extractable text (attachments, etc.)
                if not final_text:
                    stats["messages_skipped"] += 1
                    max_rowid = max(max_rowid, rowid)
                    continue

                # Convert timestamp
                timestamp = apple_timestamp_to_datetime(apple_ts)
                if not timestamp:
                    stats["messages_skipped"] += 1
                    max_rowid = max(max_rowid, rowid)
                    continue

                # Normalize phone number
                handle_normalized = normalize_phone(handle) if handle else None

                batch.append((
                    rowid,
                    final_text,
                    timestamp.isoformat(),
                    1 if is_from_me else 0,
                    handle,
                    handle_normalized,
                    service,
                    _exact_int(row["associated_message_type"]),
                ))

                max_rowid = max(max_rowid, rowid)
                stats["messages_exported"] += 1

                # Batch insert
                if len(batch) >= 1000:
                    self._insert_batch(batch, dest_conn)
                    batch = []

            # Insert remaining
            if batch:
                self._insert_batch(batch, dest_conn)

            # Update sync state
            if max_rowid > last_rowid:
                self._set_last_synced_rowid(max_rowid, dest_conn)
                stats["new_last_rowid"] = max_rowid

        logger.info(
            f"iMessage export complete: {stats['messages_exported']} messages, "
            f"ROWID {last_rowid} -> {stats['new_last_rowid']}"
        )

        return stats

    def _iter_source_rows(self, query: str, params: tuple):
        """Yield rows from the macOS Messages database.

        ``{associated_message_type}`` in the query becomes that source column,
        or NULL when the source schema does not have it.

        The source connection and its error handling live entirely inside this
        generator. A generator's ``except`` clause is only active while the
        generator itself is running, so a sqlite3.OperationalError raised by
        the consumer's loop body — i.e. while writing to the *destination*
        database — can never be misreported as a Full Disk Access problem on
        the source.
        """
        try:
            with closing(
                sqlite3.connect(f"file:{self.SOURCE_DB_PATH}?mode=ro", uri=True)
            ) as source_conn:
                source_conn.row_factory = sqlite3.Row
                columns = {
                    row["name"]
                    for row in source_conn.execute("PRAGMA table_info(message)")
                }
                expression = (
                    "m.associated_message_type"
                    if "associated_message_type" in columns
                    else "NULL"
                )
                yield from source_conn.execute(
                    query.format(associated_message_type=expression), params
                )
        except sqlite3.OperationalError as e:
            if "unable to open database" in str(e).lower():
                raise PermissionError(
                    f"Cannot read the iMessage database at {self.SOURCE_DB_PATH} "
                    f"({e}). Grant Full Disk Access to Terminal/IDE in "
                    "System Preferences."
                ) from e
            raise

    def _insert_batch(
        self, batch: list, conn: Optional[sqlite3.Connection] = None
    ) -> None:
        """Insert a batch of messages.

        Args:
            batch: Rows to insert. A row without the trailing
                associated_message_type is stored with it unknown (NULL).
            conn: Optional caller-owned connection to reuse. Exports pass the
                connection they hold open for the whole run; opening one per
                batch exhausts the process file-descriptor limit on a full
                export.
        """
        sql = """
            INSERT OR REPLACE INTO messages
            (rowid, text, timestamp, is_from_me, handle, handle_normalized, service,
             associated_message_type)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """
        batch = [(*row, None)[:8] for row in batch]
        if conn is not None:
            with conn:
                conn.executemany(sql, batch)
            return

        with closing(sqlite3.connect(self.storage_path)) as own_conn, own_conn:
            own_conn.executemany(sql, batch)

    def refresh_associated_message_types(
        self,
        max_rows: int = 10_000,
        after_rowid: int = 0,
        dry_run: bool = False,
    ) -> dict:
        """Fill unknown associated message types from the source database.

        Examines at most ``max_rows`` stored messages whose type is unknown,
        in rowid order after ``after_rowid``. A chat.db ROWID can name a
        different message once chat.db is rebuilt, so a type is copied only
        when the source row at that rowid also has the same message key (UTC
        second and direction), handle and exported text. Anything else stays
        unknown.

        Only associated_message_type is written, and only while it is still
        NULL on an otherwise unchanged row, so a retry or a concurrent run is
        harmless. The export cursor is not read or written.

        A dry run opens the store read-only and accepts one without the
        associated_message_type column, where every row is unknown. Otherwise
        the column is added first if it is missing.

        Returns:
            Counts, plus ``next_after_rowid`` to resume from and ``complete``,
            True when no unknown rows remain past it.
        """
        if max_rows < 1:
            raise ValueError("max_rows must be at least 1")
        if not self.SOURCE_DB_PATH.exists():
            raise FileNotFoundError(
                f"iMessage database not found at {self.SOURCE_DB_PATH}. "
                "Ensure Full Disk Access is granted."
            )

        stats = {
            "examined": 0,
            "updated": 0,
            "source_missing": 0,
            "source_mismatch": 0,
            "source_type_unknown": 0,
            "changed_during_refresh": 0,
            "next_after_rowid": after_rowid,
            "complete": False,
        }

        if dry_run:
            store_conn = sqlite3.connect(
                f"{self.storage_path.resolve().as_uri()}?mode=ro", uri=True
            )
        else:
            self._ensure_schema()
            store_conn = sqlite3.connect(self.storage_path)

        with closing(store_conn) as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
            unknown = (
                "associated_message_type IS NULL"
                if "associated_message_type" in columns
                else "1"
            )
            while stats["examined"] < max_rows:
                size = min(_REFRESH_BATCH_SIZE, max_rows - stats["examined"])
                stored_rows = conn.execute(
                    f"""
                    SELECT rowid, text, timestamp, is_from_me, handle
                    FROM messages
                    WHERE {unknown} AND rowid > ?
                    ORDER BY rowid LIMIT ?
                    """,
                    (stats["next_after_rowid"], size),
                ).fetchall()
                if stored_rows:
                    self._refresh_batch(conn, stored_rows, stats, dry_run)
                    stats["examined"] += len(stored_rows)
                    stats["next_after_rowid"] = stored_rows[-1][0]
                if len(stored_rows) < size:
                    stats["complete"] = True
                    break

        logger.info(f"Associated message type refresh: {stats}")
        return stats

    def _refresh_batch(
        self, conn: sqlite3.Connection, stored_rows: list, stats: dict, dry_run: bool
    ) -> None:
        """Verify one batch of stored rows against the source and fill types."""
        placeholders = ",".join("?" * len(stored_rows))
        query = f"""
            SELECT m.ROWID, m.text, m.attributedBody, m.date, m.is_from_me,
                   h.id AS handle,
                   {{associated_message_type}} AS associated_message_type
            FROM message m
            LEFT JOIN handle h ON m.handle_id = h.ROWID
            WHERE m.ROWID IN ({placeholders})
        """
        source = {
            row["ROWID"]: row
            for row in self._iter_source_rows(query, tuple(r[0] for r in stored_rows))
        }

        updates = []
        for rowid, text, timestamp, is_from_me, handle in stored_rows:
            row = source.get(rowid)
            if row is None:
                stats["source_missing"] += 1
                continue
            stored_key = message_key(timestamp, is_from_me)
            source_key = message_key(
                apple_timestamp_to_datetime(row["date"]), row["is_from_me"]
            )
            if (
                stored_key is None
                or stored_key != source_key
                or handle != (row["handle"] or "")
                or text != _message_text(row["text"], row["attributedBody"])
            ):
                stats["source_mismatch"] += 1
                continue
            value = _exact_int(row["associated_message_type"])
            if value is None:
                stats["source_type_unknown"] += 1
                continue
            updates.append((value, rowid, text, timestamp, is_from_me, handle))

        if dry_run or not updates:
            stats["updated"] += len(updates)
            return
        with conn:
            written = conn.executemany(
                """
                UPDATE messages SET associated_message_type = ?
                WHERE rowid = ? AND associated_message_type IS NULL
                AND text IS ? AND timestamp = ? AND is_from_me = ? AND handle = ?
                """,
                updates,
            ).rowcount
        stats["updated"] += written
        stats["changed_during_refresh"] += len(updates) - written

    def checkpoint(self) -> None:
        """Fold the write-ahead log back into the main database file.

        The store runs in WAL mode, so recent writes live in a ``-wal`` sidecar
        until a checkpoint. Anything that copies ``storage_path`` as a single
        file — the Apple export does — silently ships a stale database unless
        the WAL has been folded in first.

        SQLite checkpoints automatically when the last connection closes, but
        that is skipped whenever any other connection is still open, which
        fails silently. Callers that are about to copy the file should ask for
        a checkpoint explicitly rather than rely on that.
        """
        with closing(sqlite3.connect(self.storage_path)) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def _clear_data(self) -> None:
        """Clear all exported data (for full resync)."""
        with closing(sqlite3.connect(self.storage_path)) as conn, conn:
            conn.execute("DELETE FROM messages")
            conn.execute("DELETE FROM sync_state")
        logger.info("Cleared iMessage export data for full resync")

    def update_entity_mappings(self, phone_to_entity: dict[str, str]) -> int:
        """
        Update person_entity_id for messages based on phone mappings.

        Args:
            phone_to_entity: Dict mapping E.164 phones to entity IDs

        Returns:
            Number of messages updated
        """
        total_updated = 0

        with closing(sqlite3.connect(self.storage_path)) as conn, conn:
            for phone, entity_id in phone_to_entity.items():
                cursor = conn.execute(
                    """
                    UPDATE messages
                    SET person_entity_id = ?
                    WHERE handle_normalized = ?
                    AND (person_entity_id IS NULL OR person_entity_id != ?)
                    """,
                    (entity_id, phone, entity_id),
                )
                total_updated += cursor.rowcount

        logger.info(f"Updated entity mappings for {total_updated} messages (by phone)")
        return total_updated

    def update_entity_mappings_by_handle(self, handle_to_entity: dict[str, str]) -> int:
        """
        Update person_entity_id for messages based on raw handle (email) mappings.

        Args:
            handle_to_entity: Dict mapping email handles to entity IDs

        Returns:
            Number of messages updated
        """
        total_updated = 0

        with closing(sqlite3.connect(self.storage_path)) as conn, conn:
            for handle, entity_id in handle_to_entity.items():
                # Match case-insensitively on handle
                cursor = conn.execute(
                    """
                    UPDATE messages
                    SET person_entity_id = ?
                    WHERE LOWER(handle) = LOWER(?)
                    AND (person_entity_id IS NULL OR person_entity_id != ?)
                    """,
                    (entity_id, handle, entity_id),
                )
                total_updated += cursor.rowcount

        logger.info(f"Updated entity mappings for {total_updated} messages (by email handle)")
        return total_updated

    def get_messages_for_phone(
        self,
        phone: str,
        limit: int = 100,
        since: Optional[datetime] = None,
    ) -> list[IMessageRecord]:
        """
        Get messages for a phone number.

        Args:
            phone: E.164 format phone number
            limit: Maximum messages to return
            since: Only return messages newer than this time

        Returns:
            List of IMessageRecord objects, most recent first
        """
        query = """
            SELECT * FROM messages
            WHERE handle_normalized = ?
        """
        params = [phone]

        if since:
            query += " AND timestamp > ?"
            params.append(since.isoformat())

        query += " ORDER BY timestamp DESC LIMIT ?"
        params.append(limit)

        with closing(sqlite3.connect(self.storage_path)) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute(query, params)

            return [_row_to_record(row) for row in cursor]

    def get_messages_for_entity(
        self,
        entity_id: str,
        limit: int = 100,
        since: Optional[datetime] = None,
    ) -> list[IMessageRecord]:
        """
        Get messages for a PersonEntity.

        Args:
            entity_id: PersonEntity ID
            limit: Maximum messages to return
            since: Only return messages newer than this time

        Returns:
            List of IMessageRecord objects, most recent first
        """
        query = """
            SELECT * FROM messages
            WHERE person_entity_id = ?
        """
        params = [entity_id]

        if since:
            query += " AND timestamp > ?"
            params.append(since.isoformat())

        query += " ORDER BY timestamp DESC LIMIT ?"
        params.append(limit)

        with closing(sqlite3.connect(self.storage_path)) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute(query, params)

            return [_row_to_record(row) for row in cursor]

    def search_messages(
        self,
        query: str,
        limit: int = 50,
        phone: Optional[str] = None,
        entity_id: Optional[str] = None,
    ) -> list[IMessageRecord]:
        """
        Search messages by text content.

        Args:
            query: Search query (case-insensitive substring)
            limit: Maximum results
            phone: Optional filter by phone number
            entity_id: Optional filter by entity ID

        Returns:
            List of matching IMessageRecord objects
        """
        sql = """
            SELECT * FROM messages
            WHERE text LIKE ?
        """
        params = [f"%{query}%"]

        if phone:
            sql += " AND handle_normalized = ?"
            params.append(phone)

        if entity_id:
            sql += " AND person_entity_id = ?"
            params.append(entity_id)

        sql += " ORDER BY timestamp DESC LIMIT ?"
        params.append(limit)

        with closing(sqlite3.connect(self.storage_path)) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute(sql, params)

            return [_row_to_record(row) for row in cursor]

    def query_messages(
        self,
        entity_id: Optional[str] = None,
        phone: Optional[str] = None,
        search_term: Optional[str] = None,
        start_date: Optional[str | datetime] = None,
        end_date: Optional[str | datetime] = None,
        direction: Optional[str] = None,  # "sent", "received", or None for both
        limit: int = 100,
    ) -> list[IMessageRecord]:
        """
        Flexible message query with date range and search support.

        This method is designed for the orchestrator to query messages
        with custom parameters based on user questions.

        Args:
            entity_id: Filter by PersonEntity ID
            phone: Filter by E.164 phone number
            search_term: Search within message text (case-insensitive)
            start_date: Only messages newer than this datetime
            end_date: Only messages older than this datetime
            direction: "sent" for is_from_me=1, "received" for is_from_me=0
            limit: Maximum messages to return

        Returns:
            List of IMessageRecord objects, ordered by timestamp DESC
        """
        sql = """
            SELECT * FROM messages
            WHERE 1=1
        """
        params = []

        if entity_id:
            sql += " AND person_entity_id = ?"
            params.append(entity_id)

        if phone:
            sql += " AND handle_normalized = ?"
            params.append(phone)

        if search_term:
            sql += " AND text LIKE ?"
            params.append(f"%{search_term}%")

        start_bound = _normalize_date_bound(start_date, end=False)
        if start_bound:
            sql += " AND timestamp >= ?"
            params.append(start_bound)

        end_bound = _normalize_date_bound(end_date, end=True)
        if end_bound:
            sql += " AND timestamp <= ?"
            params.append(end_bound)

        if direction == "sent":
            sql += " AND is_from_me = 1"
        elif direction == "received":
            sql += " AND is_from_me = 0"

        sql += " ORDER BY timestamp DESC LIMIT ?"
        params.append(limit)

        with closing(sqlite3.connect(self.storage_path)) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute(sql, params)

            return [_row_to_record(row) for row in cursor]

    def format_messages_for_context(
        self,
        messages: list[IMessageRecord],
        include_direction: bool = True,
    ) -> str:
        """
        Format messages as markdown for LLM context.

        Args:
            messages: List of IMessageRecord objects
            include_direction: Whether to show → (sent) and ← (received) arrows

        Returns:
            Markdown-formatted message history
        """
        if not messages:
            return "_No messages found._"

        lines = []
        current_date = None

        for msg in messages:
            msg_date = msg.timestamp.strftime("%Y-%m-%d")

            # Add date header when date changes
            if msg_date != current_date:
                if current_date is not None:
                    lines.append("")  # Blank line between days
                lines.append(f"### {msg_date}")
                current_date = msg_date

            time_str = msg.timestamp.strftime("%H:%M")
            direction = ""
            if include_direction:
                direction = "→ " if msg.is_from_me else "← "

            # Truncate very long messages
            text = msg.text
            if len(text) > 300:
                text = text[:300] + "..."

            # Escape markdown in message text
            text = text.replace("\n", " ").strip()
            lines.append(f"- **{time_str}** {direction}{text}")

        return "\n".join(lines)

    def get_statistics(self) -> dict:
        """Get statistics about the exported messages."""
        with closing(sqlite3.connect(self.storage_path)) as conn:
            stats = {}

            # Total messages
            cursor = conn.execute("SELECT COUNT(*) FROM messages")
            stats["total_messages"] = cursor.fetchone()[0]

            # Messages by service
            cursor = conn.execute(
                "SELECT service, COUNT(*) FROM messages GROUP BY service"
            )
            stats["by_service"] = dict(cursor.fetchall())

            # Messages from me vs received
            cursor = conn.execute(
                "SELECT is_from_me, COUNT(*) FROM messages GROUP BY is_from_me"
            )
            from_me_counts = dict(cursor.fetchall())
            stats["sent"] = from_me_counts.get(1, 0)
            stats["received"] = from_me_counts.get(0, 0)

            # Unique handles
            cursor = conn.execute(
                "SELECT COUNT(DISTINCT handle_normalized) FROM messages "
                "WHERE handle_normalized IS NOT NULL"
            )
            stats["unique_contacts"] = cursor.fetchone()[0]

            # Messages with entity mapping
            cursor = conn.execute(
                "SELECT COUNT(*) FROM messages WHERE person_entity_id IS NOT NULL"
            )
            stats["messages_with_entity"] = cursor.fetchone()[0]

            # Date range
            cursor = conn.execute(
                "SELECT MIN(timestamp), MAX(timestamp) FROM messages"
            )
            row = cursor.fetchone()
            stats["oldest_message"] = row[0]
            stats["newest_message"] = row[1]

            # Last sync ROWID
            stats["last_synced_rowid"] = self._get_last_synced_rowid()

            return stats

    def get_recent_conversations(
        self,
        days: int = 7,
        limit: int = 20,
    ) -> list[dict]:
        """
        Get recent conversations (contacts with messages in the last N days).

        Args:
            days: Number of days to look back
            limit: Maximum contacts to return

        Returns:
            List of dicts with contact info and message counts
        """
        with closing(sqlite3.connect(self.storage_path)) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute(
                """
                SELECT
                    handle_normalized,
                    handle,
                    person_entity_id,
                    COUNT(*) as message_count,
                    MAX(timestamp) as last_message,
                    SUM(CASE WHEN is_from_me = 1 THEN 1 ELSE 0 END) as sent,
                    SUM(CASE WHEN is_from_me = 0 THEN 1 ELSE 0 END) as received
                FROM messages
                WHERE timestamp > datetime('now', ?)
                AND handle_normalized IS NOT NULL
                GROUP BY handle_normalized
                ORDER BY last_message DESC
                LIMIT ?
                """,
                (f"-{days} days", limit),
            )

            return [dict(row) for row in cursor]


# Singleton instance
_imessage_store: Optional[IMessageStore] = None


def get_imessage_store(storage_path: str = "./data/imessage.db") -> IMessageStore:
    """
    Get or create the singleton IMessageStore.

    Args:
        storage_path: Path to local SQLite database

    Returns:
        IMessageStore instance
    """
    global _imessage_store
    if _imessage_store is None:
        _imessage_store = IMessageStore(storage_path)
    return _imessage_store


def sync_imessages() -> dict:
    """
    Convenience function for nightly sync.

    Returns:
        Export statistics
    """
    store = get_imessage_store()
    return store.export_from_source()


def join_imessages_to_entities() -> dict:
    """
    Join iMessage records to PersonEntity records by phone number or email.

    Looks up all unique handles in the iMessage store and maps them
    to PersonEntity records via phone or email lookup.

    Returns:
        Dict with join statistics
    """
    from api.services.person_entity import get_person_entity_store

    store = get_imessage_store()
    entity_store = get_person_entity_store()

    # Get unique phone numbers from messages
    with closing(sqlite3.connect(store.storage_path)) as conn:
        cursor = conn.execute(
            """
            SELECT DISTINCT handle_normalized
            FROM messages
            WHERE handle_normalized IS NOT NULL
            """
        )
        phones = [row[0] for row in cursor]

        # Also get unique email-like handles (those without normalized phone)
        cursor = conn.execute(
            """
            SELECT DISTINCT handle
            FROM messages
            WHERE handle_normalized IS NULL
            AND handle LIKE '%@%'
            """
        )
        emails = [row[0].lower() for row in cursor]

    logger.info(f"Found {len(phones)} unique phone numbers and {len(emails)} unique emails to map")

    # Build phone -> entity_id mapping
    phone_to_entity: dict[str, str] = {}
    phones_matched = 0
    phones_unmatched = 0

    for phone in phones:
        entity = entity_store.get_by_phone(phone)
        if entity:
            phone_to_entity[phone] = entity.id
            phones_matched += 1
        else:
            phones_unmatched += 1

    # Build email -> entity_id mapping
    email_to_entity: dict[str, str] = {}
    emails_matched = 0
    emails_unmatched = 0

    for email in emails:
        entity = entity_store.get_by_email(email)
        if entity:
            email_to_entity[email] = entity.id
            emails_matched += 1
        else:
            emails_unmatched += 1

    # Update messages with entity mappings (phones via handle_normalized)
    messages_updated = 0
    if phone_to_entity:
        messages_updated = store.update_entity_mappings(phone_to_entity)

    # Update messages with entity mappings (emails via handle)
    if email_to_entity:
        messages_updated += store.update_entity_mappings_by_handle(email_to_entity)

    stats = {
        "unique_phones": len(phones),
        "phones_matched": phones_matched,
        "phones_unmatched": phones_unmatched,
        "unique_emails": len(emails),
        "emails_matched": emails_matched,
        "emails_unmatched": emails_unmatched,
        "messages_updated": messages_updated,
    }

    logger.info(f"Entity join complete: {stats}")
    return stats


def sync_and_join_imessages() -> dict:
    """
    Convenience function for nightly sync: export + entity join.

    Returns:
        Combined statistics
    """
    export_stats = sync_imessages()
    join_stats = join_imessages_to_entities()

    return {
        "export": export_stats,
        "join": join_stats,
    }


def resolve_entity_id_confidence(entity_id: str) -> tuple[Optional[str], bool]:
    """Resolve a UUID or name slug (e.g. 'john-doe') to a person's UUID.

    Returns `(resolved_id, ambiguous)`. `ambiguous` is True when
    `entity_resolver.resolve()` reported `match_type="fuzzy_ambiguous"` — two
    or more candidates scored close enough together that the top pick isn't
    reliably the right person (confidence is reduced accordingly, but the
    bare id alone can't carry that).

    `resolve_entity_id()` below discards this flag for callers that only ever
    need the id. A caller whose output could expose one person's private data
    in response to a request about another — e.g. get_message_history, which
    this resolution feeds on every call — should use this function directly
    and disclose the uncertainty instead of presenting the match as certain.

    `entity_id` is filled in by an LLM tool call, so None, non-string types,
    and empty/whitespace strings all arrive in practice. `uuid.UUID(...)`
    raises TypeError on None and AttributeError on a non-string (no
    `.replace()`) rather than the ValueError this function otherwise expects
    for "not a UUID" — so those are rejected up front as simply unresolved,
    the same outcome a caller gets for any other name that doesn't match.
    """
    if not isinstance(entity_id, str) or not entity_id.strip():
        return None, False
    try:
        uuid_mod.UUID(entity_id)
        return entity_id, False
    except ValueError:
        from api.services.entity_resolver import get_entity_resolver
        resolver = get_entity_resolver()
        # Convert slug format (e.g. "omara-taylor") to name with spaces
        name = entity_id.replace("-", " ")
        result = resolver.resolve(name=name)
        if result and result.entity:
            return result.entity.id, result.match_type == "fuzzy_ambiguous"
        return None, False


def resolve_entity_id(entity_id: str) -> Optional[str]:
    """If entity_id isn't a UUID, try resolving it as a person name.

    Thin wrapper over `resolve_entity_id_confidence()` — see that function's
    docstring if the caller's output could expose the wrong person's data on
    an ambiguous match.
    """
    resolved_id, _ambiguous = resolve_entity_id_confidence(entity_id)
    return resolved_id


def query_person_messages(
    entity_id: str,
    search_term: Optional[str] = None,
    start_date: Optional[str | datetime] = None,
    end_date: Optional[str | datetime] = None,
    limit: int = 100,
) -> dict:
    """
    Query iMessage history for a person - designed for orchestrator use.

    This function is called by the chat orchestrator when it needs to
    retrieve message history with specific parameters (date ranges, search terms).

    Args:
        entity_id: PersonEntity ID to query messages for
        search_term: Optional text to search within messages
        start_date: Only include messages newer than this date
        end_date: Only include messages older than this date
        limit: Maximum messages to return (default 100)

    Returns:
        Dict with:
        - messages: List of IMessageRecord objects
        - formatted: Markdown-formatted message history
        - count: Number of messages returned
        - date_range: Actual date range of returned messages
    """
    resolved_id = resolve_entity_id(entity_id)
    if not resolved_id:
        return {
            "messages": [],
            "formatted": f"Could not resolve person '{entity_id}'. Use people search to find the correct entity ID.",
            "count": 0,
            "date_range": None,
        }

    store = get_imessage_store()

    messages = store.query_messages(
        entity_id=resolved_id,
        search_term=search_term,
        start_date=start_date,
        end_date=end_date,
        limit=limit,
    )

    # Reverse to show chronological order (oldest first)
    messages_chronological = list(reversed(messages))

    formatted = store.format_messages_for_context(messages_chronological)

    # Calculate actual date range
    date_range = None
    if messages:
        oldest = min(m.timestamp for m in messages)
        newest = max(m.timestamp for m in messages)
        date_range = {
            "start": oldest.isoformat(),
            "end": newest.isoformat(),
        }

    return {
        "messages": messages_chronological,
        "formatted": formatted,
        "count": len(messages),
        "date_range": date_range,
    }
