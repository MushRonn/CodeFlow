from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from core.models import ConflictPolicy, FileKind, FileStatus, QueueItem, ScanEntry
from core.scanner import scan_project
from database.sessions import SessionStore


def create_queue_item(source: Path, destination: Path) -> QueueItem:
    source.write_text("print('hello')\n", encoding="utf-8")
    entry = ScanEntry(
        relative_path=Path("main.py"),
        absolute_path=source,
        size=source.stat().st_size,
        kind=FileKind.TEXT,
        encoding="utf-8",
        char_count=14,
    )
    return QueueItem(entry=entry, destination=destination)


def test_session_persists_file_status_and_source_digest(tmp_path):
    source = tmp_path / "source.py"
    destination = tmp_path / "out" / "main.py"
    queue = [create_queue_item(source, destination)]
    store = SessionStore(tmp_path / "sessions.sqlite3")

    session_id = store.create_session(tmp_path, tmp_path / "out", queue)
    record = store.list_files(session_id)[0]
    assert record.status is FileStatus.PENDING
    assert len(record.source_sha256) == 64
    assert store.get_session(session_id).status == "active"

    store.update_file(session_id, "main.py", FileStatus.COMPLETED, typed_chars=14)
    assert store.list_files(session_id)[0].typed_chars == 14


def test_recovery_marks_in_progress_file_interrupted_and_retryable(tmp_path):
    source = tmp_path / "source.py"
    queue = [create_queue_item(source, tmp_path / "out" / "main.py")]
    database = tmp_path / "sessions.sqlite3"
    store = SessionStore(database)
    session_id = store.create_session(tmp_path, tmp_path / "out", queue)
    store.update_file(
        session_id, "main.py", FileStatus.IN_PROGRESS,
        typed_chars=5, increment_attempt=True,
    )

    recovered = SessionStore(database)
    record = recovered.list_files(session_id)[0]
    assert record.status is FileStatus.INTERRUPTED
    assert record.attempts == 1
    assert recovered.get_session(session_id).status == "interrupted"

    recovered.retry_file(session_id, "main.py")
    assert recovered.list_files(session_id)[0].status is FileStatus.PENDING
    assert recovered.list_files(session_id)[0].typed_chars == 0


def test_retry_can_preserve_only_the_verified_checkpoint(tmp_path):
    source = tmp_path / "source.py"
    queue = [create_queue_item(source, tmp_path / "out" / "main.py")]
    store = SessionStore(tmp_path / "sessions.sqlite3")
    session_id = store.create_session(tmp_path, tmp_path / "out", queue)
    store.update_file(
        session_id, "main.py", FileStatus.FAILED, typed_chars=100
    )

    store.retry_file(session_id, "main.py", resume_checkpoint=True)
    record = store.list_files(session_id)[0]
    assert record.status is FileStatus.PENDING
    assert record.typed_chars == 100

    store.update_file(session_id, "main.py", FileStatus.FAILED, typed_chars=100)
    store.retry_file(session_id, "main.py", resume_checkpoint=False)
    assert store.list_files(session_id)[0].typed_chars == 0


def test_session_refuses_source_changed_since_scan(tmp_path):
    source_root = tmp_path / "source"
    source_root.mkdir()
    source = source_root / "main.py"
    source.write_text("before", encoding="utf-8")
    entry = scan_project(source_root).entries[0]
    source.write_text("after!", encoding="utf-8")
    item = QueueItem(entry, tmp_path / "out" / "main.py")

    with pytest.raises(ValueError, match="changed after scanning"):
        SessionStore(tmp_path / "sessions.sqlite3").create_session(
            source_root, tmp_path / "out", [item]
        )


def test_session_store_migrates_legacy_schema_and_persists_conflict_action(tmp_path):
    db_path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                source_root TEXT NOT NULL,
                destination_root TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE session_files (
                session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                relative_path TEXT NOT NULL,
                source_path TEXT NOT NULL,
                destination_path TEXT NOT NULL,
                status TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                typed_chars INTEGER NOT NULL DEFAULT 0,
                source_sha256 TEXT NOT NULL,
                error TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (session_id, relative_path)
            );
            """
        )

    store = SessionStore(db_path)
    source = tmp_path / "source.py"
    item = create_queue_item(source, tmp_path / "out" / "main.py")
    item.conflict = True
    item.conflict_action = ConflictPolicy.OVERWRITE
    sid = store.create_session(tmp_path, tmp_path / "out", [item])
    record = store.list_files(sid)[0]
    assert record.conflict_action is ConflictPolicy.OVERWRITE
    assert store.get_session(sid).owner_pid is not None


def test_recovery_skips_session_owned_by_live_external_process(tmp_path, monkeypatch):
    source = tmp_path / "source.py"
    queue = [create_queue_item(source, tmp_path / "out" / "main.py")]
    db_path = tmp_path / "sessions.sqlite3"
    store = SessionStore(db_path)
    sid = store.create_session(tmp_path, tmp_path / "out", queue)
    store.update_file(sid, "main.py", FileStatus.IN_PROGRESS, typed_chars=3)
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE sessions SET owner_pid = ? WHERE id = ?", (999999, sid))

    monkeypatch.setattr("database.sessions.is_process_running", lambda pid: pid == 999999)
    live_check = SessionStore(db_path)
    assert live_check.list_files(sid)[0].status is FileStatus.IN_PROGRESS

    monkeypatch.setattr("database.sessions.is_process_running", lambda pid: False)
    recovered = SessionStore(db_path)
    assert recovered.list_files(sid)[0].status is FileStatus.INTERRUPTED
