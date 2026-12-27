"""SQLite storage. One file, WAL mode, shared by the CLI, the MCP server and the hook.

The hook opens the database on every shell command, often while `engram index`
is writing. So opening a current database only reads: `PRAGMA user_version` says
whether any work is needed, and WAL readers never wait for a writer.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from contextlib import contextmanager
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator

from engram.config import EngramError, private_dir
from engram.redact import REDACTED, redact_text, redact_value

if TYPE_CHECKING:
    from engram.config import Config

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 3
BUSY_TIMEOUT_S = 5.0

_SCHEMA_RESOURCE = "schema.sql"
# Created by v2 through the sqlite-vec extension, never queried, gone in v3.
_V2_VECTOR_TABLES = ("vec_file_chunks", "vec_memory")


class DatabaseError(EngramError):
    """The database cannot be used. `code` is stable, the message says what to do."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def explain_error(exc: sqlite3.Error, db_path: Path) -> DatabaseError:
    """Turn a raw SQLite error into one that tells the reader what to do about it."""
    text = str(exc)
    if "locked" in text or "busy" in text:
        return DatabaseError("database_busy", (
            f"The Engram database is busy: another process, probably `engram index`, has "
            f"held it for over {BUSY_TIMEOUT_S:.0f}s. Try again in a moment."))
    if "not a database" in text or "malformed" in text or "no such table" in text:
        return DatabaseError("database_corrupt", (
            f"The Engram database at {db_path} is damaged ({text}). Run `engram clear` to "
            "replace it, then `engram index` to rebuild the graph."))
    return DatabaseError("database_error", f"Cannot use the Engram database at {db_path}: {text}.")


def open_db(config: Config) -> sqlite3.Connection:
    """Open the Engram database, creating or upgrading it if needed."""
    db_path = config.db_path
    try:
        _keep_private(db_path)
        conn = sqlite3.connect(str(db_path), timeout=BUSY_TIMEOUT_S, isolation_level=None,
                               check_same_thread=False)
    except OSError as exc:
        raise DatabaseError("database_error",
                            f"Cannot open the Engram database at {db_path}: {exc}.") from exc
    except sqlite3.Error as exc:
        raise explain_error(exc, db_path) from exc

    conn.row_factory = sqlite3.Row
    try:
        version = _user_version(conn)
        if version < SCHEMA_VERSION:
            _upgrade(conn)
        elif version > SCHEMA_VERSION:
            raise DatabaseError("database_newer", (
                f"The Engram database at {db_path} was written by a newer Engram (schema "
                f"v{version}, this one reads v{SCHEMA_VERSION}). Upgrade engram-devops."))
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA synchronous = NORMAL")
    except sqlite3.Error as exc:
        conn.close()
        raise explain_error(exc, db_path) from exc
    except BaseException:
        conn.close()
        raise
    return conn


def _keep_private(db_path: Path) -> None:
    """The graph maps out someone's infrastructure, so only its owner may read it."""
    if os.name != "posix":
        db_path.parent.mkdir(parents=True, exist_ok=True)
        return
    try:
        mode = db_path.stat().st_mode
    except FileNotFoundError:
        private_dir(db_path.parent)
        # SQLite gives -wal and -shm the mode of the main file.
        os.close(os.open(db_path, os.O_CREAT | os.O_RDWR, 0o600))
        return
    if mode & 0o077:
        for path in db_files(db_path):
            try:
                path.chmod(0o600)
            except OSError as exc:
                logger.debug("could not restrict %s: %s", path, exc)


def db_files(db_path: Path) -> list[Path]:
    """The database file and the WAL files that belong to it."""
    return [p for p in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")) if p.exists()]


# ---------------------------------------------------------------------------
# Creating and upgrading.
# ---------------------------------------------------------------------------

def _user_version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def _statements(script: str) -> Iterator[str]:
    """Split a script so it can run inside a transaction; executescript() commits first."""
    buffer = ""
    for line in script.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            yield buffer
            buffer = ""


def _enable_wal(conn: sqlite3.Connection) -> None:
    # Switching journal mode does not wait on the busy timeout, so two processes
    # creating the database together need a retry.
    deadline = time.monotonic() + BUSY_TIMEOUT_S
    while True:
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or time.monotonic() > deadline:
                raise
            time.sleep(0.02)


def _upgrade(conn: sqlite3.Connection) -> None:
    """Create the schema, or bring an older database up to date, in one transaction."""
    _enable_wal(conn)
    # Zero freed pages, so scrubbed secrets do not linger in them.
    conn.execute("PRAGMA secure_delete = ON")
    conn.execute("BEGIN IMMEDIATE")
    try:
        if _user_version(conn) >= SCHEMA_VERSION:  # another process got here first
            conn.execute("COMMIT")
            return
        from_v2 = _has_table(conn, "schema_meta")
        if from_v2:
            _drop_v2_search_tables(conn)
        script = (resources.files("engram") / _SCHEMA_RESOURCE).read_text(encoding="utf-8")
        for statement in _statements(script):
            conn.execute(statement)
        if from_v2:
            conn.execute("DELETE FROM memory_fts")
            conn.execute("INSERT INTO memory_fts(memory_id, content, service_name) "
                         "SELECT id, content, service_name FROM memory")
            _scrub_secrets(conn)
            # Extractors changed too: make the next `engram index` read every file again.
            conn.execute("UPDATE file SET content_hash = ''")
            conn.execute("INSERT OR REPLACE INTO schema_meta VALUES ('compact_pending', '1')")
        conn.execute("INSERT OR REPLACE INTO schema_meta VALUES ('schema_version', ?)",
                     (str(SCHEMA_VERSION),))
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    if from_v2:
        compact_if_pending(conn)


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                        (name,)).fetchone() is not None


def _drop_v2_search_tables(conn: sqlite3.Connection) -> None:
    """Remove the unused chunk and vector tables, without needing sqlite-vec installed."""
    conn.execute("DROP TABLE IF EXISTS fts_file_chunk")
    conn.execute("DROP TABLE IF EXISTS file_chunk")

    # DROP TABLE on a virtual table needs its module, so take the entry out of the
    # schema by hand and then drop the ordinary tables that held its data.
    if hasattr(conn, "setconfig"):  # Python 3.12+
        conn.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, False)
    marks = ",".join("?" * len(_V2_VECTOR_TABLES))
    try:
        conn.execute("PRAGMA writable_schema = ON")
        conn.execute(f"DELETE FROM sqlite_master WHERE type = 'table' AND rootpage = 0 "
                     f"AND name IN ({marks})", _V2_VECTOR_TABLES)
    except sqlite3.OperationalError as exc:
        # Apple's SQLite forbids this. The entries that stay behind are inert.
        logger.debug("left the vec0 table definitions in place: %s", exc)
    finally:
        conn.execute("PRAGMA writable_schema = RESET")
    names = [r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    for name in names:
        if any(name.startswith(f"{table}_") for table in _V2_VECTOR_TABLES):
            conn.execute(f'DROP TABLE "{name}"')


def _scrub_secrets(conn: sqlite3.Connection) -> None:
    """v2 stored env values verbatim. Redact what is there; hosts and names survive."""
    secrets: dict[str, set[str]] = {}
    for row in conn.execute(
            "SELECT uid, file_path, name, value, context_snippet FROM entity").fetchall():
        value = redact_value(row["name"], row["value"])
        snippet = row["context_snippet"]
        if value != row["value"]:
            secrets.setdefault(row["file_path"], set()).add(row["value"])
            snippet = snippet.replace(row["value"], value)
        snippet = redact_text(snippet)
        if (value, snippet) != (row["value"], row["context_snippet"]):
            conn.execute("UPDATE entity SET value = ?, context_snippet = ? WHERE uid = ?",
                         (value, snippet, row["uid"]))

    for row in conn.execute(
            "SELECT uid, file_path, properties, context_snippet FROM resource").fetchall():
        properties, snippet = row["properties"], redact_text(row["context_snippet"])
        try:
            properties = json.dumps(redact_properties(json.loads(properties)))
        except ValueError:
            properties = redact_text(properties)
        for secret in secrets.get(row["file_path"], ()):
            if len(secret) >= 8:  # shorter ones would hit ordinary words
                properties = properties.replace(json.dumps(secret)[1:-1], REDACTED)
                snippet = snippet.replace(secret, REDACTED)
        if (properties, snippet) != (row["properties"], row["context_snippet"]):
            conn.execute("UPDATE resource SET properties = ?, context_snippet = ? WHERE uid = ?",
                         (properties, snippet, row["uid"]))

    for row in conn.execute("SELECT id, properties FROM edge WHERE properties <> '{}'").fetchall():
        properties = redact_text(row["properties"])
        if properties != row["properties"]:
            conn.execute("UPDATE edge SET properties = ? WHERE id = ?", (properties, row["id"]))


def redact_properties(data: Any, name: str = "") -> Any:
    """redact_value for nested data. Handles {"KEY": v} and {"name": "KEY", "value": v}."""
    if isinstance(data, dict):
        label = data.get("name")
        return {k: redact_properties(v, label if k == "value" and isinstance(label, str) else str(k))
                for k, v in data.items()}
    if isinstance(data, list):
        return [redact_properties(v, name) for v in data]
    return redact_value(name, data) if isinstance(data, str) else data


def compact_if_pending(conn: sqlite3.Connection) -> None:
    """Finish an upgrade: rewrite the file so no page still holds pre-scrub data.

    Needs a moment without other readers. If there is none, the marker stays and
    the next caller tries again.
    """
    if not conn.execute("SELECT 1 FROM schema_meta WHERE key = 'compact_pending'").fetchone():
        return
    try:
        conn.execute("VACUUM")
        if conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0:
            conn.execute("DELETE FROM schema_meta WHERE key = 'compact_pending'")
    except sqlite3.OperationalError as exc:
        logger.debug("could not compact the database yet: %s", exc)


# ---------------------------------------------------------------------------
# Helpers.
# ---------------------------------------------------------------------------

@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run a block in a single write transaction."""
    # IMMEDIATE: a deferred BEGIN that later writes fails at once instead of waiting.
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def schema_version(conn: sqlite3.Connection) -> int:
    """Return the currently-installed schema version."""
    return _user_version(conn)


def integrity_check(conn: sqlite3.Connection) -> bool:
    """SQLite-native integrity check."""
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
    except sqlite3.DatabaseError:
        return False
    return row is not None and row[0] == "ok"


# ---------------------------------------------------------------------------
# Clearing. Rows are deleted in place: a running server or hook has the file
# open, and on Windows it could not be unlinked at all.
# ---------------------------------------------------------------------------

_GRAPH_TABLES = ("edge", "entity", "resource_service", "resource", "file", "project",
                 "service", "technology")
# Nothing can rebuild these.
_USER_TABLES = {"memory": "memories", "annotation_user": "annotations",
                "annotation": "label records (`engram unlabel` needs them)",
                "emission": "AGENTS.md signatures"}


def user_data_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """How much of the database only the user could recreate."""
    return {label: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table, label in _USER_TABLES.items()}


def clear_db(conn: sqlite3.Connection, *, keep_user_data: bool) -> None:
    conn.execute("PRAGMA secure_delete = ON")
    with transaction(conn):
        for table in _GRAPH_TABLES + (() if keep_user_data else tuple(_USER_TABLES)):
            conn.execute(f"DELETE FROM {table}")
        conn.execute("INSERT INTO memory_fts(memory_fts) VALUES ('optimize')")
        conn.execute("INSERT OR REPLACE INTO schema_meta VALUES ('compact_pending', '1')")
    compact_if_pending(conn)


def delete_db_files(db_path: Path) -> None:
    """For a damaged database. A stale -wal would be replayed into its replacement."""
    for path in reversed(db_files(db_path)):
        path.unlink(missing_ok=True)
