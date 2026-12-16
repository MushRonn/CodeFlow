"""Background workers so the UI never blocks on disk access."""

from __future__ import annotations

import logging
import hashlib
import os
import sqlite3
import threading
import time
from collections.abc import Iterable
from pathlib import Path

from PySide6.QtCore import QObject, Signal, Slot

from ai.ollama import OllamaClient, OllamaError, syntax_errors
from core.file_manager import (
    DestinationError,
    safe_destination_path,
    validate_directories,
)
from core.models import ConflictPolicy, FileStatus, QueueItem
from core.scanner import detect_line_ending, scan_project
from core.settings import Settings
from core.typing_engine import (
    KeyboardBackend,
    TypingEngine,
    TypingMode,
    TypingResult,
)
from core.vscode import VSCodeController
from database.sessions import SessionStore

logger = logging.getLogger(__name__)


class ScanWorker(QObject):
    progress = Signal(int, str)
    completed = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        root: str,
        extensions: Iterable[str],
        excluded_dirs: Iterable[str],
    ) -> None:
        super().__init__()
        self._root = root
        self._extensions = list(extensions)
        self._excluded = list(excluded_dirs)
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    @Slot()
    def run(self) -> None:
        try:
            result = scan_project(
                self._root,
                extensions=self._extensions,
                excluded_dirs=self._excluded,
                progress=self.progress.emit,
                cancel=lambda: self._cancelled,
            )
        except Exception as exc:  # reported to the UI and logged, never swallowed
            logger.exception("Scan failed")
            self.failed.emit(str(exc))
            return
        self.completed.emit(result)


class TypingWorker(QObject):
    """Reconstruct queued files using guarded keyboard events in VS Code."""

    progress = Signal(object)
    current_file = Signal(str)
    destination_requested = Signal(str)
    finished = Signal(bool, str)

    def __init__(
        self,
        queue: list[QueueItem],
        settings: Settings,
        session_id: str,
        session_store: SessionStore,
        source_root: Path,
        destination_root: Path,
        keyboard: KeyboardBackend,
    ) -> None:
        super().__init__()
        self.queue = queue
        self.settings = settings
        self.session_id = session_id
        self.session_store = session_store
        self.source_root = source_root.resolve()
        self.destination_root = destination_root.resolve()
        self._confirmation = threading.Event()
        self._decision: str | None = None
        self._cancelled = threading.Event()
        self.engine = TypingEngine(
            keyboard,
            wpm=settings.estimate_wpm,
            mode=TypingMode(settings.typing_mode),
            progress=self.progress.emit,
        )
        self.vscode = VSCodeController(keyboard, settings.code_executable)

    def answer_destination(self, decision: str) -> None:
        if decision not in {"type", "skip", "stop"}:
            raise ValueError(f"Unknown destination decision: {decision}")
        self._decision = decision
        self._confirmation.set()

    def pause(self) -> None:
        self.engine.pause()

    def resume(self) -> None:
        self.engine.resume()

    def stop(self) -> None:
        self._cancelled.set()
        self.engine.stop()
        self._decision = "stop"
        self._confirmation.set()

    def _confirm_destination(self, destination: Path) -> str:
        self._decision = None
        self._confirmation.clear()
        self.destination_requested.emit(str(destination))
        deadline = time.monotonic() + 300
        while not self._confirmation.wait(0.1):
            if self._cancelled.is_set():
                return "stop"
            if time.monotonic() >= deadline:
                raise TimeoutError("Destination confirmation timed out.")
        return self._decision or "stop"

    def _load_source_text(self, item: QueueItem, expected_hash: str) -> str:
        source = item.entry.absolute_path
        resolved = source.resolve(strict=True)
        try:
            resolved.relative_to(self.source_root)
        except ValueError as exc:
            raise ValueError(f"Source file escaped the selected project: {source}") from exc
        if source.is_symlink() or not resolved.is_file():
            raise ValueError(f"Source is no longer a regular file: {source}")
        if item.destination.exists() and os.path.samefile(source, item.destination):
            raise DestinationError(
                f"Source and destination are the same file: {item.entry.relative_path}"
            )
        data = resolved.read_bytes()
        actual_hash = hashlib.sha256(data).hexdigest()
        if actual_hash != expected_hash:
            raise ValueError(
                f"Source changed after scanning: {item.entry.relative_path}. "
                "Rescan the project before typing."
            )
        if item.entry.encoding is None:
            raise ValueError(f"Unknown source encoding: {item.entry.relative_path}")
        try:
            return data.decode(item.entry.encoding)
        except (LookupError, UnicodeDecodeError) as exc:
            raise ValueError(
                f"Could not decode {item.entry.relative_path}: {exc}"
            ) from exc

    @staticmethod
    def _prepare_destination_file(item: QueueItem, destination: Path) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.is_symlink():
            raise DestinationError(f"Destination is a symbolic link: {destination}")
        if destination.exists():
            if not destination.is_file():
                raise DestinationError(
                    f"Destination is not a regular file: {destination}"
                )
            if not (
                item.conflict
                and item.conflict_action is ConflictPolicy.OVERWRITE
            ):
                raise DestinationError(
                    f"Destination appeared after queue creation: {destination}"
                )
            if os.path.samefile(item.entry.absolute_path, destination):
                raise DestinationError(
                    f"Source and destination are the same file: "
                    f"{item.entry.relative_path}"
                )
            destination.unlink()
        try:
            with destination.open("xb"):
                pass
        except FileExistsError:
            if (
                destination.is_symlink()
                or not destination.is_file()
                or os.path.samefile(item.entry.absolute_path, destination)
            ):
                raise DestinationError(
                    f"Destination changed while creating the file: {destination}"
                )
        logger.info("Prepared empty destination file for keyboard typing: %s", destination)

    @Slot()
    def run(self) -> None:
        active_item: QueueItem | None = None
        finished_success = False
        finished_message = ""
        try:
            records = {
                record.relative_path: record
                for record in self.session_store.list_files(self.session_id)
            }
            for item in self.queue:
                if item.status in {FileStatus.COMPLETED, FileStatus.SKIPPED}:
                    continue
                active_item = item
                record = records.get(item.entry.relative_path.as_posix())
                if record is None:
                    raise KeyError(f"Missing session record for {item.entry.relative_path}")
                if item.status is not FileStatus.PENDING:
                    continue
                validation = validate_directories(
                    self.source_root, self.destination_root
                )
                if not validation.ok:
                    raise DestinationError("\n".join(validation.errors))

                destination = safe_destination_path(
                    self.destination_root, item.entry.relative_path
                )
                if destination.resolve() != item.destination.resolve():
                    raise DestinationError(
                        f"Destination changed after queue creation: {destination}"
                    )
                source_text = self._load_source_text(item, record.source_sha256)
                line_ending = item.entry.line_ending
                if line_ending == "unknown":
                    line_ending = detect_line_ending(source_text)
                if self.vscode.typing_workspace is None:
                    self.vscode.begin_typing_session(
                        self.destination_root,
                        self.session_id,
                        self.settings.follow_typing_cursor,
                    )
                self.vscode.configure_typing_file(line_ending)
                self.current_file.emit(item.entry.relative_path.as_posix())
                validation = validate_directories(
                    self.source_root, self.destination_root
                )
                if not validation.ok:
                    raise DestinationError("\n".join(validation.errors))
                decision = self._confirm_destination(destination)
                if decision == "skip":
                    self.session_store.update_file(
                        self.session_id, record.relative_path, FileStatus.SKIPPED
                    )
                    item.status = FileStatus.SKIPPED
                    active_item = None
                    continue
                if decision != "type":
                    self.session_store.update_file(
                        self.session_id, record.relative_path, FileStatus.INTERRUPTED,
                        error="Stopped before typing began",
                    )
                    item.status = FileStatus.INTERRUPTED
                    break

                validation = validate_directories(
                    self.source_root, self.destination_root
                )
                if not validation.ok:
                    raise DestinationError("\n".join(validation.errors))
                confirmed_destination = safe_destination_path(
                    self.destination_root, item.entry.relative_path
                )
                if confirmed_destination.resolve() != item.destination.resolve():
                    raise DestinationError(
                        f"Destination path changed while confirming "
                        f"{item.entry.relative_path}."
                    )
                self._prepare_destination_file(item, destination)
                opened_target = self.vscode.open_destination(
                    destination,
                    self._cancelled.is_set,
                    workspace_file=self.vscode.typing_workspace,
                )
                self.vscode.wait_for_active(
                    destination, 300, self._cancelled.is_set
                )
                validation = validate_directories(
                    self.source_root, self.destination_root
                )
                if not validation.ok:
                    raise DestinationError("\n".join(validation.errors))
                if destination.resolve() != opened_target:
                    raise DestinationError(
                        f"Destination path changed while confirming "
                        f"{item.entry.relative_path}."
                    )
                if item.destination.exists() and os.path.samefile(
                    item.entry.absolute_path, item.destination
                ):
                    raise DestinationError(
                        f"Source and destination are the same file: "
                        f"{item.entry.relative_path}"
                    )
                item.status = FileStatus.IN_PROGRESS
                self.session_store.update_file(
                    self.session_id, record.relative_path, FileStatus.IN_PROGRESS,
                    increment_attempt=True,
                )
                result: TypingResult = self.engine.type_text(
                    source_text, destination, replace_existing=True
                )
                self.vscode.save_and_verify(
                    destination, source_text, cancelled=self._cancelled.is_set
                )
                self.session_store.update_file(
                    self.session_id, record.relative_path, FileStatus.COMPLETED,
                    typed_chars=result.typed,
                )
                item.status = FileStatus.COMPLETED
                active_item = None
            unfinished = any(
                item.status not in {FileStatus.COMPLETED, FileStatus.SKIPPED}
                for item in self.queue
            )
            session_status = "interrupted" if unfinished or self._cancelled.is_set() else "completed"
            self.session_store.set_session_status(self.session_id, session_status)
            finished_success = True
            finished_message = session_status
        except Exception as exc:
            logger.exception("Typing session %s stopped after an error", self.session_id)
            failure_message = str(exc)
            if active_item is not None and active_item.status not in {
                FileStatus.COMPLETED, FileStatus.SKIPPED,
            }:
                active_item.status = (
                    FileStatus.INTERRUPTED if self._cancelled.is_set() else FileStatus.FAILED
                )
                try:
                    self.session_store.update_file(
                        self.session_id,
                        active_item.entry.relative_path.as_posix(),
                        active_item.status,
                        error=str(exc),
                    )
                except (KeyError, sqlite3.Error) as persistence_error:
                    failure_message += f"\nCould not save file status: {persistence_error}"
            try:
                self.session_store.set_session_status(self.session_id, "interrupted")
            except (KeyError, ValueError, sqlite3.Error) as persistence_error:
                failure_message += f"\nCould not save session status: {persistence_error}"
            finished_message = failure_message
        finally:
            try:
                self.vscode.restore_typing_session()
            except Exception as exc:
                logger.exception(
                    "Could not restore the VS Code typing workspace for session %s",
                    self.session_id,
                )
                restoration_message = f"Could not restore VS Code editor settings: {exc}"
                finished_message = (
                    f"{finished_message}\n{restoration_message}"
                    if finished_message
                    else restoration_message
                )
                finished_success = False
                try:
                    self.session_store.set_session_status(self.session_id, "interrupted")
                except (KeyError, ValueError, sqlite3.Error) as persistence_error:
                    finished_message += (
                        f"\nCould not save session status: {persistence_error}"
                    )
        self.finished.emit(finished_success, finished_message)


class AnalysisWorker(QObject):
    completed = Signal(str)
    failed = Signal(str)

    def __init__(
        self,
        path: Path,
        encoding: str | None,
        ollama_url: str,
        model: str,
    ) -> None:
        super().__init__()
        self.path = path
        self.encoding = encoding or "utf-8"
        self.ollama_url = ollama_url
        self.model = model

    @Slot()
    def run(self) -> None:
        try:
            code = self.path.read_bytes().decode(self.encoding)
            findings = syntax_errors(self.path.name, code)
            analysis = OllamaClient(self.ollama_url).analyze(
                self.model, code, self.path.name
            )
        except (OSError, UnicodeError, LookupError, ValueError, OllamaError) as exc:
            logger.exception("Local code analysis failed for %s", self.path)
            self.failed.emit(str(exc))
            return
        if findings:
            analysis = "Syntax findings:\n- " + "\n- ".join(findings) + "\n\n" + analysis
        self.completed.emit(
            analysis + "\n\nAI analysis is advisory only. CodeFlow never modifies source files."
        )
