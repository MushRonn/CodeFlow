"""SQLite-backed processing history and crash recovery."""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from core.models import ConflictPolicy, FileStatus, QueueItem
from core.vscode import is_process_running

logger = logging.getLogger(__name__)

DEFAULT_DATABASE = Path(__file__).resolve().parent / "codeflow.sqlite3"


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass(frozen=True)
class SessionRecord:
    id: str
    source_root: str
    destination_root: str
    status: str
    created_at: str
    updated_at: str
    owner_pid: int | None = None


@dataclass(frozen=True)
class SessionFileRecord:
    session_id: str
    relative_path: str
    source_path: str
    destination_path: str
    status: FileStatus
    attempts: int
    typed_chars: int
    source_sha256: str
    error: str
    conflict_action: ConflictPolicy | None = None


class SessionStore:
    def __init__(self, path: Path = DEFAULT_DATABASE) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()
        self.recover_interrupted()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    source_root TEXT NOT NULL,
                    destination_root TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    owner_pid INTEGER
                );
                CREATE TABLE IF NOT EXISTS session_files (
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
                    conflict_action TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (session_id, relative_path)
                );
                """
            )
            session_cols = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(sessions)").fetchall()
            }
            if "owner_pid" not in session_cols:
                connection.execute("ALTER TABLE sessions ADD COLUMN owner_pid INTEGER")
            file_cols = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(session_files)").fetchall()
            }
            if "conflict_action" not in file_cols:
                connection.execute(
                    "ALTER TABLE session_files ADD COLUMN conflict_action TEXT NOT NULL DEFAULT ''"
                )

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    def create_session(
        self,
        source_root: Path,
        destination_root: Path,
        queue: Iterable[QueueItem],
    ) -> str:
        items = list(queue)
        session_id = str(uuid.uuid4())
        now = self._now()
        owner_pid = os.getpid()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO sessions (
                    id, source_root, destination_root, status, created_at, updated_at, owner_pid
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    str(source_root.resolve()),
                    str(destination_root.resolve()),
                    "active",
                    now,
                    now,
                    owner_pid,
                ),
            )
            for item in items:
                try:
                    source_path = item.entry.absolute_path
                    if source_path.is_symlink():
                        raise ValueError("Source became a symbolic link after scanning.")
                    resolved_source = source_path.resolve(strict=True)
                    resolved_source.relative_to(Path(source_root).resolve())
                    digest = _hash_file(resolved_source)
                except (OSError, ValueError) as exc:
                    raise OSError(
                        f"Cannot snapshot source {item.entry.relative_path}: {exc}"
                    ) from exc
                if item.entry.content_hash and digest != item.entry.content_hash:
                    raise ValueError(
                        f"Source changed after scanning: {item.entry.relative_path}. "
                        "Rescan the project before preparing the destination."
                    )
                connection.execute(
                    """
                    INSERT INTO session_files (
                        session_id, relative_path, source_path, destination_path,
                        status, attempts, typed_chars, source_sha256, error,
                        updated_at, conflict_action
                    ) VALUES (?, ?, ?, ?, ?, 0, 0, ?, '', ?, ?)
                    """,
                    (
                        session_id,
                        item.entry.relative_path.as_posix(),
                        str(item.entry.absolute_path.resolve()),
                        str(item.destination.resolve()),
                        item.status.value,
                        digest,
                        now,
                        item.conflict_action.value if item.conflict_action is not None else "",
                    ),
                )
        logger.info("Created session %s with %d queued files", session_id, len(items))
        return session_id

    def update_file(
        self,
        session_id: str,
        relative_path: str,
        status: FileStatus,
        typed_chars: int = 0,
        error: str = "",
        increment_attempt: bool = False,
    ) -> None:
        now = self._now()
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE session_files
                SET status = ?, typed_chars = ?, error = ?, updated_at = ?,
                    attempts = attempts + ?
                WHERE session_id = ? AND relative_path = ?
                """,
                (
                    status.value, typed_chars, error, now, int(increment_attempt),
                    session_id, relative_path,
                ),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"Unknown session file: {session_id}/{relative_path}")
            connection.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (now, session_id),
            )

    def set_session_status(self, session_id: str, status: str) -> None:
        if status not in {"active", "completed", "interrupted"}:
            raise ValueError(f"Unsupported session status: {status}")
        owner_pid = os.getpid() if status == "active" else None
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE sessions SET status = ?, updated_at = ?, owner_pid = ? WHERE id = ?",
                (status, self._now(), owner_pid, session_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"Unknown session: {session_id}")

    def get_session(self, session_id: str) -> SessionRecord:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
        if row is None:
            raise KeyError(f"Unknown session: {session_id}")
        return SessionRecord(**dict(row))

    def list_sessions(self, limit: int = 50) -> list[SessionRecord]:
        if limit < 1:
            raise ValueError("limit must be positive")
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM sessions ORDER BY updated_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [SessionRecord(**dict(row)) for row in rows]

    def list_files(self, session_id: str) -> list[SessionFileRecord]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM session_files WHERE session_id = ? ORDER BY relative_path",
                (session_id,),
            ).fetchall()
        return [
            SessionFileRecord(
                session_id=row["session_id"],
                relative_path=row["relative_path"],
                source_path=row["source_path"],
                destination_path=row["destination_path"],
                status=FileStatus(row["status"]),
                attempts=row["attempts"],
                typed_chars=row["typed_chars"],
                source_sha256=row["source_sha256"],
                error=row["error"],
                conflict_action=(
                    ConflictPolicy(row["conflict_action"])
                    if row["conflict_action"]
                    else None
                ),
            )
            for row in rows
        ]

    def recover_interrupted(self) -> int:
        now = self._now()
        current_pid = os.getpid()
        count = 0
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT s.id, s.owner_pid
                FROM sessions s
                JOIN session_files f ON f.session_id = s.id
                WHERE f.status = ?
                """,
                (FileStatus.IN_PROGRESS.value,),
            ).fetchall()
            recoverable_ids = [
                row["id"]
                for row in rows
                if row["owner_pid"] is None
                or row["owner_pid"] == current_pid
                or not is_process_running(int(row["owner_pid"]))
            ]
            if not recoverable_ids:
                return 0
            placeholders = ", ".join("?" for _ in recoverable_ids)
            cursor = connection.execute(
                f"""
                UPDATE session_files
                SET status = ?, error = 'Application closed before file completed',
                    updated_at = ?
                WHERE status = ? AND session_id IN ({placeholders})
                """,
                (
                    FileStatus.INTERRUPTED.value,
                    now,
                    FileStatus.IN_PROGRESS.value,
                    *recoverable_ids,
                ),
            )
            count = cursor.rowcount
            connection.execute(
                f"""
                UPDATE sessions
                SET status = 'interrupted', updated_at = ?, owner_pid = NULL
                WHERE status = 'active' AND id IN ({placeholders})
                """,
                (now, *recoverable_ids),
            )
        if count:
            logger.warning("Recovered %d interrupted session file(s)", count)
        return count

    def retry_file(
        self,
        session_id: str,
        relative_path: str,
        resume_checkpoint: bool = False,
        conflict_action: ConflictPolicy | None = None,
    ) -> None:
        action_value = conflict_action.value if conflict_action is not None else None
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE session_files
                SET status = ?,
                    typed_chars = CASE WHEN ? THEN typed_chars ELSE 0 END,
                    conflict_action = COALESCE(?, conflict_action),
                    error = '', updated_at = ?
                WHERE session_id = ? AND relative_path = ?
                    AND status IN (?, ?, ?)
                """,
                (
                    FileStatus.PENDING.value,
                    int(resume_checkpoint),
                    action_value,
                    self._now(),
                    session_id,
                    relative_path,
                    FileStatus.FAILED.value,
                    FileStatus.INTERRUPTED.value,
                    FileStatus.SKIPPED.value,
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"File is not retryable: {relative_path}")
