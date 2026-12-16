from __future__ import annotations

from pathlib import Path

import pytest

from core.models import FileKind, FileStatus, QueueItem, ScanEntry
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
