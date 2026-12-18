"""Background workers so the UI never blocks on disk access."""

from __future__ import annotations

import logging
import hashlib
import os
import random
import sqlite3
import threading
import time
from collections.abc import Iterable
from pathlib import Path

from PySide6.QtCore import QObject, Signal, Slot

from ai.ollama import OllamaClient, OllamaError, syntax_errors
from core.file_manager import (
    DestinationError,
    PrepareReport,
    prepare_destination,
    safe_destination_path,
    validate_directories,
)
from core.keyboard_monitor import KeyboardConnectionState, KeyboardMonitor
from core.models import ConflictPolicy, FileKind, FileStatus, QueueItem, ScanEntry
from core.navigation import (
    AutomationState,
    SavedTypingContext,
    move_mouse_to_explorer,
    select_related_files,
)
from core.scanner import detect_line_ending, scan_project
from core.settings import Settings
from core.typing_engine import (
    KeyboardBackend,
    TypingCheckpoint,
    TypingEngine,
    TypingError,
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
    diagnostic_status = Signal(str)
    activity_changed = Signal(str, str)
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
        keyboard_monitor: KeyboardMonitor | None = None,
    ) -> None:
        super().__init__()
        self.queue = queue
        self.settings = settings
        self.session_id = session_id
        self.session_store = session_store
        self.source_root = source_root.resolve()
        self.destination_root = destination_root.resolve()
        self.keyboard = keyboard
        self.keyboard_monitor = keyboard_monitor
        self._confirmation = threading.Event()
        self._decision: str | None = None
        self._cancelled = threading.Event()
        self._active_destination: Path | None = None
        self._active_expected_prefix: str | None = None
        self._active_label: str = ""
        self._active_line: int | None = None
        self._active_col: int | None = None
        self._active_top_line: int | None = None
        self._next_inspection_chars: int | None = None
        self.vscode = VSCodeController(keyboard, settings.code_executable)
        self.engine = TypingEngine(
            keyboard,
            wpm=settings.estimate_wpm,
            mode=TypingMode(settings.typing_mode),
            progress=self.progress.emit,
            diagnostic=self._typing_diagnostic,
            document_verifier=self._verify_and_track_document,
            hardware_ready=self._is_hardware_ready,
            on_hardware_disconnected=self._on_hardware_disconnected,
        )

    def _set_automation_state(self, state: AutomationState, detail: str) -> None:
        self.activity_changed.emit(state.value, detail)
        self._report_stage(state.value, detail)

    def _verify_and_track_document(
        self,
        destination: Path,
        expected_text: str,
        cancelled=None,
    ) -> None:
        self.vscode.verify_editor_document(destination, expected_text, cancelled)
        self._active_expected_prefix = expected_text

    def _is_hardware_ready(self) -> bool:
        if not self.settings.keyboard_association_enabled or self.keyboard_monitor is None:
            return True
        return self.keyboard_monitor.is_ready_for_typing()

    def _on_hardware_disconnected(self) -> None:
        if self.keyboard_monitor is None:
            raise TypingError("Configured physical keyboard is disconnected.")
        self._set_automation_state(
            AutomationState.PAUSED_DISCONNECTED,
            "Keyboard disconnected — typing paused",
        )
        while not self._cancelled.is_set():
            status = self.keyboard_monitor.check_now()
            if status.state is KeyboardConnectionState.CONNECTED:
                if self._active_destination is not None and self._active_expected_prefix is not None:
                    self._set_automation_state(
                        AutomationState.DOCUMENT_VALIDATION,
                        f"Validating: {self._active_label or self._active_destination.name}",
                    )
                    # The active editor may be an inspected related file rather
                    # than the destination. Reopen and restore the exact caret
                    # position before verifying the destination document.
                    if self._active_line is not None and self._active_col is not None:
                        self.vscode.open_and_restore_editor(
                            self._active_destination,
                            line=self._active_line - 1,
                            character=self._active_col - 1,
                            top_line=self._active_top_line,
                            cancelled=self._cancelled.is_set,
                        )
                    else:
                        self.vscode.wait_for_active(
                            self._active_destination, 10.0, self._cancelled.is_set
                        )
                    self.vscode.verify_editor_document(
                        self._active_destination,
                        self._active_expected_prefix,
                        cancelled=self._cancelled.is_set,
                    )
                self._set_automation_state(
                    AutomationState.TYPING,
                    f"Resuming typing: {self._active_label}" if self._active_label else "Resuming typing",
                )
                return
            if status.state is KeyboardConnectionState.RECONNECTING:
                self._set_automation_state(
                    AutomationState.RECONNECTING,
                    "Keyboard reconnecting...",
                )
            self._cancelled.wait(0.1)
        raise TypingError("Typing stopped by the user while keyboard was disconnected.")

    def _report_stage(self, stage: str, details: str = "") -> None:
        message = f"{stage}: {details}" if details else stage
        logger.info("DIAGNOSTIC %s", message)
        self.diagnostic_status.emit(message)

    def _typing_diagnostic(self, details: str) -> None:
        self._report_stage("keyboard_input", details)

    def answer_destination(self, decision: str) -> None:
        if decision not in {"type", "skip", "stop"}:
            raise ValueError(f"Unknown destination decision: {decision}")
        self._decision = decision
        self._confirmation.set()
        logger.info("Destination confirmation answered: %s", decision)

    def pause(self) -> None:
        logger.info("Typing worker received pause request")
        self.engine.pause()

    def resume(self) -> None:
        logger.info("Typing worker received resume request")
        self.engine.resume()

    def stop(self) -> None:
        logger.warning("Typing worker received stop request")
        self._cancelled.set()
        self.engine.stop()
        self._decision = "stop"
        self._confirmation.set()

    def _confirm_destination(self, destination: Path) -> str:
        self._decision = None
        self._confirmation.clear()
        self._report_stage("destination_confirmation", str(destination))
        self.destination_requested.emit(str(destination))
        deadline = time.monotonic() + 300
        while not self._confirmation.wait(0.1):
            if self._cancelled.is_set():
                logger.warning(
                    "Destination confirmation cancelled for %s", destination
                )
                return "stop"
            if time.monotonic() >= deadline:
                logger.error(
                    "Destination confirmation timed out for %s", destination
                )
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
        if item.entry.kind is FileKind.EMPTY:
            return ""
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

    @staticmethod
    def _checkpoint_text(normalized_text: str, line_ending: str) -> str:
        if line_ending == "CRLF":
            return normalized_text.replace("\n", "\r\n")
        return normalized_text

    def _verify_resume_checkpoint(
        self,
        item: QueueItem,
        destination: Path,
        source_text: str,
        checkpoint_chars: int,
        line_ending: str,
    ) -> None:
        normalized = source_text.replace("\r\n", "\n").replace("\r", "\n")
        if checkpoint_chars < 1 or checkpoint_chars > len(normalized):
            raise ValueError(
                f"Invalid saved checkpoint {checkpoint_chars} for "
                f"{item.entry.relative_path}."
            )
        if destination.is_symlink() or not destination.is_file():
            raise ValueError(
                f"Cannot resume {item.entry.relative_path}: "
                "the saved destination checkpoint is missing or unsafe."
            )
        try:
            actual = destination.read_bytes().decode("utf-8-sig")
        except (OSError, UnicodeError) as exc:
            raise ValueError(
                f"Cannot resume {item.entry.relative_path}: the saved destination "
                f"could not be read as UTF-8 ({exc}). "
                "Choose Restart From Beginning to replace it."
            ) from exc
        expected = self._checkpoint_text(
            normalized[:checkpoint_chars], line_ending
        )
        if actual != expected:
            from core.vscode import describe_text_mismatch

            raise ValueError(
                f"Cannot resume {item.entry.relative_path}: the saved destination "
                "does not match its verified checkpoint. "
                f"{describe_text_mismatch(expected, actual)} "
                "Choose Restart from Beginning to replace it."
            )
        logger.info(
            "Verified resume checkpoint for %s at character %d/%d",
            item.entry.relative_path,
            checkpoint_chars,
            len(normalized),
        )

    @staticmethod
    def _matches_existing_destination(destination: Path, expected_text: str) -> bool:
        if not destination.is_file() or destination.is_symlink():
            return False
        try:
            return destination.read_bytes().decode("utf-8-sig") == expected_text
        except (OSError, UnicodeError):
            return False

    @Slot()
    def run(self) -> None:
        active_item: QueueItem | None = None
        active_checkpoint_chars = 0
        finished_success = False
        finished_message = ""
        destination_confirmed = False
        prepared_any_file = False
        try:
            self._report_stage("worker_started", f"session {self.session_id}")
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
                if prepared_any_file:
                    self._set_automation_state(
                        AutomationState.PREPARING_NEXT_FILE,
                        f"Preparing next file: {item.entry.relative_path.as_posix()}",
                    )
                prepared_any_file = True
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
                self._report_stage(
                    "source_loaded",
                    f"{record.relative_path}: {len(source_text)} decoded characters",
                )
                line_ending = item.entry.line_ending
                if line_ending == "unknown":
                    line_ending = detect_line_ending(source_text)
                normalized_source = source_text.replace("\r\n", "\n").replace("\r", "\n")
                expected_text = self._checkpoint_text(
                    normalized_source, line_ending
                )
                if self._matches_existing_destination(destination, expected_text):
                    self.session_store.update_file(
                        self.session_id,
                        record.relative_path,
                        FileStatus.COMPLETED,
                        typed_chars=len(normalized_source),
                    )
                    item.status = FileStatus.COMPLETED
                    logger.info(
                        "Preserved already-correct destination without retyping: %s",
                        destination,
                    )
                    active_item = None
                    active_checkpoint_chars = 0
                    continue
                resume_from = record.typed_chars
                active_checkpoint_chars = resume_from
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
                if destination_confirmed:
                    decision = "type"
                    self._report_stage(
                        "destination_auto_approved",
                        f"{record.relative_path}: continuing the confirmed typing session",
                    )
                else:
                    decision = self._confirm_destination(destination)
                if decision == "skip":
                    self._report_stage(
                        "file_skipped", record.relative_path
                    )
                    self.session_store.update_file(
                        self.session_id,
                        record.relative_path,
                        FileStatus.SKIPPED,
                        typed_chars=active_checkpoint_chars,
                    )
                    item.status = FileStatus.SKIPPED
                    active_item = None
                    continue
                if decision != "type":
                    self._report_stage(
                        "typing_stopped_before_open", record.relative_path
                    )
                    self.session_store.update_file(
                        self.session_id, record.relative_path, FileStatus.INTERRUPTED,
                        typed_chars=active_checkpoint_chars,
                        error="Stopped before typing began",
                    )
                    item.status = FileStatus.INTERRUPTED
                    break
                destination_confirmed = True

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
                if resume_from:
                    self._verify_resume_checkpoint(
                        item,
                        destination,
                        source_text,
                        resume_from,
                        line_ending,
                    )
                else:
                    self._prepare_destination_file(item, destination)
                    self._report_stage(
                        "destination_file_prepared",
                        f"{record.relative_path}: {destination}",
                    )
                self._report_stage(
                    "destination_open_requested", str(destination)
                )
                opened_target = self.vscode.open_destination(
                    destination,
                    self._cancelled.is_set,
                    workspace_file=self.vscode.typing_workspace,
                )
                logger.info(
                    "Destination editor opened for %s (resolved target %s)",
                    record.relative_path,
                    opened_target,
                )
                self._report_stage(
                    "destination_opened",
                    f"{record.relative_path}: {opened_target}",
                )
                self._report_stage(
                    "target_editor_confirmed",
                    f"VS Code editor API identifies {destination}",
                )
                self.vscode.wait_for_active(
                    destination, 300, self._cancelled.is_set
                )
                self._report_stage(
                    "target_window_detected",
                    f"VS Code title identifies {destination}",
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
                logger.info(
                    "Starting keyboard input for %s at character %d/%d",
                    record.relative_path,
                    resume_from,
                    len(normalized_source),
                )
                self.session_store.update_file(
                    self.session_id, record.relative_path, FileStatus.IN_PROGRESS,
                    typed_chars=resume_from,
                    increment_attempt=True,
                )

                def save_checkpoint(checkpoint: TypingCheckpoint) -> None:
                    checkpoint_text = self._checkpoint_text(
                        checkpoint.text, line_ending
                    )
                    logger.info(
                        "Saving and verifying checkpoint for %s at character %d/%d",
                        record.relative_path,
                        checkpoint.typed,
                        checkpoint.total,
                    )
                    self.vscode.save_and_verify(
                        destination,
                        checkpoint_text,
                        cancelled=self._cancelled.is_set,
                    )
                    if checkpoint.typed == resume_from + 1:
                        self._report_stage(
                            "first_character_document_verified",
                            f"{record.relative_path}: character index {resume_from}",
                        )
                    self.session_store.update_file(
                        self.session_id,
                        record.relative_path,
                        FileStatus.IN_PROGRESS,
                        typed_chars=checkpoint.typed,
                    )
                    nonlocal active_checkpoint_chars
                    active_checkpoint_chars = checkpoint.typed
                    logger.info(
                        "Verified typing checkpoint for %s at character %d/%d",
                        record.relative_path,
                        checkpoint.typed,
                        checkpoint.total,
                    )

                self.engine.checkpoint = save_checkpoint
                self._active_destination = destination
                resume_prefix = normalized_source[:resume_from]
                self._active_expected_prefix = resume_prefix
                self._active_line = resume_prefix.count("\n") + 1
                self._active_col = resume_from - resume_prefix.rfind("\n")
                self._active_top_line = None
                self._active_label = item.entry.relative_path.name
                if self.settings.inspection_enabled:
                    self._next_inspection_chars = resume_from + random.randint(
                        self.settings.inspection_min_chars,
                        self.settings.inspection_max_chars,
                    )
                else:
                    self._next_inspection_chars = None

                def on_safe_boundary(
                    typed_count: int,
                    normalized_prefix: str,
                    cur_line: int,
                    cur_col: int,
                ) -> None:
                    nonlocal active_checkpoint_chars
                    self._active_expected_prefix = normalized_prefix
                    self._active_line = cur_line
                    self._active_col = cur_col
                    if (
                        not self.settings.inspection_enabled
                        or self._next_inspection_chars is None
                        or typed_count < self._next_inspection_chars
                    ):
                        return
                    related = select_related_files(
                        item,
                        source_text,
                        self.queue,
                        max_files=self.settings.inspection_file_count,
                        related_only=self.settings.inspection_related_only,
                    )
                    self._next_inspection_chars = typed_count + random.randint(
                        self.settings.inspection_min_chars,
                        self.settings.inspection_max_chars,
                    )
                    if not related:
                        return
                    if not self._is_hardware_ready():
                        self._on_hardware_disconnected()
                    self._set_automation_state(
                        AutomationState.INSPECTION_PREPARATION,
                        f"Preparing inspection from {item.entry.relative_path.name}",
                    )
                    state_snapshot = self.vscode.get_editor_state(
                        cancelled=self._cancelled.is_set
                    )
                    top_line = getattr(state_snapshot, "top_line", None)
                    self._active_top_line = top_line
                    ctx = SavedTypingContext(
                        relative_path=record.relative_path,
                        destination=destination,
                        typed_chars=typed_count,
                        line=cur_line,
                        column=cur_col,
                        scroll_top_line=top_line,
                        expected_normalized_prefix=normalized_prefix,
                        expected_disk_prefix=self._checkpoint_text(
                            normalized_prefix, line_ending
                        ),
                        line_ending=line_ending,
                    )
                    self.vscode.save_and_verify(
                        destination,
                        ctx.expected_disk_prefix,
                        cancelled=self._cancelled.is_set,
                    )
                    self.session_store.update_file(
                        self.session_id,
                        record.relative_path,
                        FileStatus.IN_PROGRESS,
                        typed_chars=typed_count,
                    )
                    active_checkpoint_chars = typed_count
                    get_hwnd = getattr(self.keyboard, "_target_hwnd", None)
                    for target_file in related:
                        if self._cancelled.is_set():
                            raise TypingError("Typing stopped by the user.")
                        if not self._is_hardware_ready():
                            self._on_hardware_disconnected()
                            break
                        self._set_automation_state(
                            AutomationState.INSPECTING_FILE,
                            f"Inspecting: {target_file.name}",
                        )
                        if self.settings.inspection_mouse_navigation:
                            move_mouse_to_explorer(
                                get_hwnd, self._cancelled.is_set
                            )
                        self.vscode.open_and_restore_editor(
                            target_file,
                            line=0,
                            character=0,
                            top_line=0,
                            cancelled=self._cancelled.is_set,
                        )
                        inspect_deadline = time.monotonic() + self.settings.inspection_duration_sec
                        while time.monotonic() < inspect_deadline:
                            if self._cancelled.is_set():
                                raise TypingError("Typing stopped by the user.")
                            if not self._is_hardware_ready():
                                self._on_hardware_disconnected()
                                break
                            time.sleep(0.05)
                    self._set_automation_state(
                        AutomationState.RETURNING_TO_ORIGINAL,
                        f"Returning to: {item.entry.relative_path.name}",
                    )
                    self.vscode.open_and_restore_editor(
                        ctx.destination,
                        line=ctx.line - 1,
                        character=ctx.column - 1,
                        top_line=ctx.scroll_top_line,
                        cancelled=self._cancelled.is_set,
                    )
                    self._set_automation_state(
                        AutomationState.DOCUMENT_VALIDATION,
                        f"Validating: {item.entry.relative_path.name}",
                    )
                    self.vscode.verify_editor_document(
                        ctx.destination,
                        ctx.expected_normalized_prefix,
                        cancelled=self._cancelled.is_set,
                    )
                    self._active_top_line = None
                    self._set_automation_state(
                        AutomationState.TYPING,
                        f"Typing: {item.entry.relative_path.name}",
                    )

                self.engine.on_safe_boundary = on_safe_boundary
                self._set_automation_state(
                    AutomationState.KEYBOARD_CHECK,
                    f"Checking keyboard for {item.entry.relative_path.name}",
                )
                if not self._is_hardware_ready():
                    self._on_hardware_disconnected()
                self._set_automation_state(
                    AutomationState.READY,
                    f"Ready to type: {item.entry.relative_path.name}",
                )
                self._set_automation_state(
                    AutomationState.TYPING,
                    f"Typing: {item.entry.relative_path.name}",
                )
                result: TypingResult = self.engine.type_text(
                    source_text,
                    destination,
                    replace_existing=not bool(resume_from),
                    resume_from=resume_from,
                )
                self._set_automation_state(
                    AutomationState.COMPLETING_FILE,
                    f"Completing: {item.entry.relative_path.name}",
                )
                self._report_stage(
                    "typing_loop_completed",
                    f"{record.relative_path}: submitted {result.typed}/"
                    f"{result.total} characters",
                )
                self.vscode.save_and_verify(
                    destination,
                    expected_text,
                    cancelled=self._cancelled.is_set,
                )
                self._report_stage(
                    "final_document_verified", record.relative_path
                )
                self.session_store.update_file(
                    self.session_id, record.relative_path, FileStatus.COMPLETED,
                    typed_chars=result.typed,
                )
                item.status = FileStatus.COMPLETED
                active_item = None
                active_checkpoint_chars = 0
                self._active_destination = None
                self._active_expected_prefix = None
                self._active_line = None
                self._active_col = None
                self._active_top_line = None
            unfinished = any(
                item.status not in {FileStatus.COMPLETED, FileStatus.SKIPPED}
                for item in self.queue
            )
            session_status = "interrupted" if unfinished or self._cancelled.is_set() else "completed"
            self.session_store.set_session_status(self.session_id, session_status)
            finished_success = True
            finished_message = session_status
            if session_status == "completed":
                self._set_automation_state(
                    AutomationState.COMPLETED, "Queue completed"
                )
        except Exception as exc:
            active_path = (
                active_item.entry.relative_path.as_posix()
                if active_item is not None
                else "<session>"
            )
            logger.exception(
                "Typing session %s stopped on %s after verified character %d: %s",
                self.session_id,
                active_path,
                active_checkpoint_chars,
                exc,
            )
            self._set_automation_state(
                AutomationState.ERROR,
                f"{active_path}: {exc}",
            )
            self._report_stage(
                "typing_failed",
                f"{active_path} after verified character "
                f"{active_checkpoint_chars}: {exc}",
            )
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
                        typed_chars=active_checkpoint_chars,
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
        logger.info(
            "DIAGNOSTIC worker_finished: success=%s status=%s",
            finished_success,
            finished_message,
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


class PrepareWorker(QObject):
    """Prepare destination folders/assets and snapshot the session off the UI thread."""

    completed = Signal(object, object, object, str)
    failed = Signal(str)

    def __init__(
        self,
        queue: list[QueueItem],
        source_root: Path,
        destination_root: Path,
        assets: list[ScanEntry],
        copy_assets: bool,
        asset_policy: ConflictPolicy,
        session_store: SessionStore,
    ) -> None:
        super().__init__()
        self.queue = queue
        self.source_root = Path(source_root)
        self.destination_root = Path(destination_root)
        self.assets = assets
        self.copy_assets = copy_assets
        self.asset_policy = asset_policy
        self.session_store = session_store

    @Slot()
    def run(self) -> None:
        try:
            report: PrepareReport = prepare_destination(
                self.queue,
                self.destination_root,
                assets=self.assets,
                copy_assets=self.copy_assets,
                asset_policy=self.asset_policy,
            )
        except (OSError, DestinationError) as exc:
            logger.exception("Could not prepare destination %s", self.destination_root)
            self.failed.emit(str(exc))
            return

        session_id: str | None = None
        session_error = ""
        try:
            session_id = self.session_store.create_session(
                self.source_root, self.destination_root, self.queue
            )
        except (OSError, ValueError, sqlite3.Error) as exc:
            logger.exception("Could not save prepared session")
            session_error = str(exc)
        self.completed.emit(self.queue, report, session_id, session_error)
