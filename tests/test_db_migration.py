"""Opening, upgrading and clearing the database.

tests/data/engram_v2.db.gz was written by Engram 0.4.1 with sqlite-vec installed:
vec0 tables with rows in them, plaintext secrets, memories and annotations.
"""

from __future__ import annotations

import gzip
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from engram import db
from engram.config import Config
from engram.graph import get_user_annotations

_V2 = Path(__file__).parent / "data" / "engram_v2.db.gz"
_SECRETS = (b"hunter2pass", b"tok_plain_secret_1")
_ROOT = Path(__file__).parent.parent
posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")


@pytest.fixture()
def v2(tmp_path) -> Config:
    cfg = Config(data_dir=tmp_path / "db")
    cfg.ensure_dirs()
    cfg.db_path.write_bytes(gzip.decompress(_V2.read_bytes()))
    return cfg


def _plaintext(cfg: Config) -> list[str]:
    return [p.name for p in cfg.data_dir.iterdir() if any(s in p.read_bytes() for s in _SECRETS)]


def _count(conn, table: str) -> int:
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


# --- upgrading ------------------------------------------------------------------

def test_v2_upgrades_without_sqlite_vec(v2):
    conn = db.open_db(v2)
    assert db.schema_version(conn) == 3
    assert db.integrity_check(conn)
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
    assert "memory_fts" in names
    if hasattr(conn, "setconfig"):
        assert not [n for n in names if n.startswith("vec_") or "chunk" in n]
    conn.execute("VACUUM")


def test_upgrade_keeps_what_the_user_wrote(v2):
    conn = db.open_db(v2)
    assert {r["content"] for r in conn.execute("SELECT content FROM memory")} == {
        "prod postgres hit a connection timeout", "Müller owns the 数据库 failover"}
    uid = conn.execute("SELECT uid FROM resource WHERE name = 'db'").fetchone()[0]
    assert get_user_annotations(conn, uid) == {"owner": "platform-team"}
    assert [_count(conn, t) for t in ("annotation", "emission", "resource", "edge", "entity")] == \
        [1, 1, 2, 2, 4]
    assert conn.execute("SELECT count(*) FROM memory_fts WHERE memory_fts MATCH 'timeout'"
                        ).fetchone()[0] == 1


def test_upgrade_removes_plaintext_secrets_from_the_file(v2):
    assert _plaintext(v2) == ["engram.db"]
    conn = db.open_db(v2)
    assert _plaintext(v2) == []
    values = {r["name"]: r["value"] for r in conn.execute("SELECT name, value FROM entity WHERE value <> ''")}
    assert values == {"DATABASE_URL": "postgres://app:<redacted>@db.prod:5432/app",
                      "API_TOKEN": "<redacted>", "LOG_LEVEL": "debug"}
    conn.close()
    assert _plaintext(v2) == []


def test_secrets_only_in_a_leftover_wal_are_removed_too(v2):
    code = ("import os, signal, sqlite3, sys; c = sqlite3.connect(sys.argv[1], isolation_level=None);"
            "c.execute(\"UPDATE entity SET value = 'postgres://a:hunter2pass@late/x' WHERE name = 'LOG_LEVEL'\");"
            "os._exit(1)")
    subprocess.run([sys.executable, "-c", code, str(v2.db_path)])
    assert "engram.db-wal" in _plaintext(v2)
    db.open_db(v2)
    assert _plaintext(v2) == []


def test_upgrade_finishes_later_if_a_reader_is_in_the_way(v2, monkeypatch):
    monkeypatch.setattr(db, "BUSY_TIMEOUT_S", 0.2)
    reader = sqlite3.connect(v2.db_path, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM entity").fetchone()
    conn = db.open_db(v2)
    assert db.schema_version(conn) == 3 and _plaintext(v2)
    reader.close()
    db.compact_if_pending(conn)
    assert _plaintext(v2) == []


def test_next_index_rereads_every_file(v2):
    conn = db.open_db(v2)
    assert {r[0] for r in conn.execute("SELECT content_hash FROM file")} == {""}


def test_a_failed_upgrade_changes_nothing(v2, monkeypatch):
    before = v2.db_path.read_bytes()
    monkeypatch.setattr(db, "_scrub_secrets", lambda conn: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        db.open_db(v2)
    monkeypatch.undo()
    assert sqlite3.connect(v2.db_path).execute("SELECT value FROM schema_meta WHERE key = "
                                               "'schema_version'").fetchone() == ("2",)
    assert v2.db_path.read_bytes() == before
    assert db.schema_version(db.open_db(v2)) == 3


@pytest.mark.parametrize("start", ["empty", "v2"])
def test_many_processes_opening_at_once(v2, start):
    if start == "empty":
        v2.db_path.unlink()
    code = ("import sys; from pathlib import Path; from engram.config import Config; from engram import db;"
            "print(db.schema_version(db.open_db(Config(data_dir=Path(sys.argv[1])))))")
    procs = [subprocess.Popen([sys.executable, "-c", code, str(v2.data_dir)], cwd=_ROOT, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(8)]
    assert [p.communicate() for p in procs] == [("3\n", "")] * 8


# --- opening --------------------------------------------------------------------

def test_opening_does_not_wait_for_a_writer(tmp_cfg):
    db.open_db(tmp_cfg).close()
    writer = sqlite3.connect(tmp_cfg.db_path, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("INSERT INTO technology VALUES ('x', 'y')")
    start = time.monotonic()
    conn = db.open_db(tmp_cfg)
    assert _count(conn, "technology") == 0
    assert time.monotonic() - start < 1
    writer.execute("ROLLBACK")


def test_a_write_waits_for_the_other_writer(tmp_cfg):
    conn = db.open_db(tmp_cfg)
    other = db.open_db(tmp_cfg)
    other.execute("BEGIN IMMEDIATE")
    threading.Timer(0.3, other.execute, ["COMMIT"]).start()
    with db.transaction(conn):
        conn.execute("INSERT INTO technology VALUES ('x', 'y')")
    assert _count(conn, "technology") == 1


@posix_only
def test_files_are_private(tmp_path):
    cfg = Config(data_dir=tmp_path / "new")
    conn = db.open_db(cfg)
    conn.execute("INSERT INTO technology VALUES ('x', 'y')")
    assert {p.name: p.stat().st_mode & 0o777 for p in cfg.data_dir.iterdir()} == {
        "engram.db": 0o600, "engram.db-wal": 0o600, "engram.db-shm": 0o600}
    assert cfg.data_dir.stat().st_mode & 0o777 == 0o700


@posix_only
def test_existing_files_become_private_but_a_shared_directory_is_left_alone(tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o755)
    cfg = Config(data_dir=shared)
    db.open_db(cfg).close()
    cfg.db_path.chmod(0o644)
    db.open_db(cfg)
    assert cfg.db_path.stat().st_mode & 0o777 == 0o600
    assert shared.stat().st_mode & 0o777 == 0o755


@pytest.mark.parametrize("content, code", [(b"this is not a database" * 100, "database_corrupt")])
def test_a_damaged_file_is_explained(tmp_cfg, content, code):
    tmp_cfg.db_path.write_bytes(content)
    with pytest.raises(db.DatabaseError, match="engram clear") as e:
        db.open_db(tmp_cfg)
    assert e.value.code == code


def test_a_newer_database_is_not_touched(tmp_cfg):
    conn = db.open_db(tmp_cfg)
    conn.execute("PRAGMA user_version = 99")
    conn.close()
    with pytest.raises(db.DatabaseError, match="newer Engram"):
        db.open_db(tmp_cfg)


# --- engram clear ---------------------------------------------------------------

@pytest.fixture()
def clear(v2, monkeypatch, tmp_path):
    from engram.cli import cli

    monkeypatch.setattr("engram.config._USER_CONFIG_FILE", tmp_path / "none.yaml")
    monkeypatch.setenv("ENGRAM_DATA_DIR", str(v2.data_dir))
    return lambda *args, **kw: CliRunner().invoke(cli, ["clear", *args], **kw)


def test_clear_says_what_cannot_be_rebuilt_and_can_be_declined(v2, clear):
    result = clear(input="n\n")
    assert result.exit_code == 1
    assert "2 memories" in result.output and "--keep-memory" in result.output
    assert _count(db.open_db(v2), "memory") == 2


def test_clear_empties_everything_including_the_wal(v2, clear):
    db.open_db(v2).execute("UPDATE memory SET content = 'forget-me-please'")
    assert clear("--yes").exit_code == 0
    assert not [p for p in v2.data_dir.iterdir() if b"forget-me-please" in p.read_bytes()]
    conn = db.open_db(v2)
    assert [_count(conn, t) for t in ("memory", "memory_fts", "annotation_user", "resource", "file")] == [0] * 5


def test_clear_keep_memory(v2, clear):
    result = clear("--yes", "--keep-memory")
    assert result.exit_code == 0, result.output
    conn = db.open_db(v2)
    assert [_count(conn, t) for t in ("resource", "file", "edge", "entity")] == [0] * 4
    assert [_count(conn, t) for t in ("memory", "memory_fts", "annotation_user", "annotation", "emission")] == \
        [2, 2, 1, 1, 1]


def test_clear_is_seen_by_a_process_that_has_the_file_open(v2, clear):
    conn = db.open_db(v2)
    clear("--yes")
    assert _count(conn, "resource") == 0


def test_clear_replaces_a_damaged_database_but_not_quietly(v2, clear):
    v2.db_path.write_bytes(b"garbage" * 1000)
    Path(f"{v2.db_path}-wal").write_bytes(b"stale")
    kept = clear("--yes", "--keep-memory")
    assert kept.exit_code == 1 and "damaged" in kept.output
    assert v2.db_path.read_bytes().startswith(b"garbage")
    assert clear("--yes").exit_code == 0
    assert db.integrity_check(db.open_db(v2))
