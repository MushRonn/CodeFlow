"""Main application window: wires the tabs, scanning, and queue preparation."""

from __future__ import annotations

import logging
import sqlite3
import webbrowser
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QThread, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QInputDialog, QMainWindow, QMessageBox, QTabWidget

from core.hotkeys import GlobalHotkeys
from core.keyboard_monitor import (
    KeyboardConnectionState,
    KeyboardDevice,
    KeyboardMonitor,
    KeyboardMonitorStatus,
)
from core.file_manager import (
    DestinationError,
    PrepareReport,
    apply_conflict_policy,
    build_queue,
    prepare_destination,
    safe_destination_path,
    validate_directories,
)
from core.models import ConflictPolicy, FileKind, FileStatus, QueueItem, ScanEntry, ScanResult
from core.settings import Settings
from core.typing_engine import WindowsKeyboard
from ui.dashboard import DashboardTab
from ui.project_explorer import ProjectExplorerTab
from ui.queue_view import QueueTab
from ui.settings_window import SettingsTab
from ui.workers import AnalysisWorker, PrepareWorker, ScanWorker, TypingWorker
from database.sessions import SessionStore

logger = logging.getLogger(__name__)

MAX_LISTED = 40


class MainWindow(QMainWindow):
    def __init__(
        self,
        settings: Settings,
        session_store: SessionStore | None = None,
        enable_hotkeys: bool = True,
    ) -> None:
        super().__init__()
        self.setWindowTitle("CodeFlow")
        self.resize(1180, 760)

        self.settings = settings
        self.session_store = session_store or SessionStore()
        self._result: ScanResult | None = None
        self._queue: list[QueueItem] = []
        self._session_id: str | None = None
        self._session_source_root: Path | None = None
        self._session_destination_root: Path | None = None
        self._resume_session_id: str | None = None
        self._status = "Idle"
        self._thread: QThread | None = None
        self._worker: ScanWorker | None = None
        self._prepare_thread: QThread | None = None
        self._prepare_worker: PrepareWorker | None = None
        self._typing_thread: QThread | None = None
        self._typing_worker: TypingWorker | None = None
        self._analysis_thread: QThread | None = None
        self._analysis_worker: AnalysisWorker | None = None

        self.dashboard = DashboardTab()
        self.explorer = ProjectExplorerTab()
        self.queue_tab = QueueTab()
        self.settings_tab = SettingsTab(settings)

        tabs = QTabWidget()
        tabs.addTab(self.dashboard, "Dashboard")
        tabs.addTab(self.explorer, "Project Explorer")
        tabs.addTab(self.queue_tab, "Queue")
        tabs.addTab(self.settings_tab, "Settings")
        self.tabs = tabs
        self.setCentralWidget(tabs)
        self.statusBar().showMessage("Ready")

        self.explorer.set_paths(settings.source_dir, settings.destination_dir)
        self.explorer.assets_check.setChecked(settings.copy_assets)

        self.explorer.scan_requested.connect(self._start_scan)
        self.explorer.prepare_requested.connect(self._on_prepare)
        self.explorer.paths_changed.connect(self._on_paths_changed)
        self.explorer.selection_changed.connect(self._refresh_dashboard)
        self.explorer.assets_option_changed.connect(self._on_assets_option)
        self.settings_tab.settings_saved.connect(self._on_settings_saved)
        self.queue_tab.start_requested.connect(self._start_typing)
        self.queue_tab.pause_requested.connect(self._toggle_pause)
        self.queue_tab.stop_requested.connect(self._stop_typing)
        self.queue_tab.retry_requested.connect(self._retry_failed)
        self.queue_tab.history_requested.connect(self._show_session_history)
        self.queue_tab.analyze_requested.connect(self._analyze_selected)
        self.queue_tab.preview_requested.connect(self._preview_selected)

        self.hotkeys = GlobalHotkeys()
        self.hotkeys.triggered.connect(self._on_hotkey)
        self.hotkeys.failed.connect(self.statusBar().showMessage)
        self._hotkeys_enabled = enable_hotkeys and self.hotkeys.start()

        self.keyboard_monitor = KeyboardMonitor()
        self.keyboard_monitor.status_changed.connect(self._on_keyboard_status_changed)
        self._sync_keyboard_monitor()
        self._refresh_dashboard()

    # ----- helpers ------------------------------------------------------

    def _sync_keyboard_monitor(self) -> None:
        enrolled = [
            KeyboardDevice.from_dict(item)
            for item in self.settings.enrolled_keyboards
            if isinstance(item, dict)
        ]
        self.keyboard_monitor.configure(
            self.settings.keyboard_association_enabled, enrolled
        )
        if self.settings.keyboard_association_enabled:
            self.keyboard_monitor.start()
        else:
            self.keyboard_monitor.stop()
        self._on_keyboard_status_changed(self.keyboard_monitor.status)

    def _on_keyboard_status_changed(self, status: KeyboardMonitorStatus) -> None:
        if not self.settings.keyboard_association_enabled:
            self.queue_tab.set_keyboard_status("Keyboard: Association off")
            return
        labels = {
            KeyboardConnectionState.CONNECTED: status.message or "Keyboard connected",
            KeyboardConnectionState.DISCONNECTED: status.message or "Keyboard disconnected",
            KeyboardConnectionState.RECONNECTING: status.message or "Keyboard reconnecting...",
            KeyboardConnectionState.UNKNOWN: status.message or "Keyboard unknown",
            KeyboardConnectionState.DEVICE_ERROR: status.message or "Keyboard device error",
        }
        self.queue_tab.set_keyboard_status(labels.get(status.state, status.message))

    def _set_status(self, text: str) -> None:
        self._status = text
        self.statusBar().showMessage(text)
        self._refresh_dashboard()

    def _refresh_dashboard(self) -> None:
        self.dashboard.refresh(
            self._result,
            self.explorer.tree.selected_entries(),
            self.settings.estimate_wpm,
            self._queue,
            self.explorer.source_dir(),
            self.explorer.destination_dir(),
            self._status,
        )

    def _persist(self) -> None:
        try:
            self.settings.save()
        except OSError as exc:
            logger.error("Could not save settings: %s", exc)
            self.statusBar().showMessage(f"Could not save settings: {exc}")

    def _on_paths_changed(self) -> None:
        self.settings = replace(
            self.settings,
            source_dir=self.explorer.source_dir(),
            destination_dir=self.explorer.destination_dir(),
        )
        self._persist()
        self._refresh_dashboard()

    def _on_assets_option(self, enabled: bool) -> None:
        self.settings = replace(self.settings, copy_assets=enabled)
        self._persist()

    def _on_settings_saved(self, updated: Settings) -> None:
        self.settings = replace(
            updated,
            source_dir=self.explorer.source_dir(),
            destination_dir=self.explorer.destination_dir(),
            copy_assets=self.explorer.assets_check.isChecked(),
        )
        self._persist()
        self._sync_keyboard_monitor()
        self.explorer.tree.set_wpm(updated.estimate_wpm)
        if self._queue:
            self.queue_tab.set_queue(self._queue, updated.estimate_wpm)
        self._refresh_dashboard()
        self.statusBar().showMessage("Settings saved. Rescan to apply extension and folder changes.")

    # ----- scanning -------------------------------------------------------

    def _start_scan(self, source: str) -> None:
        if self._thread is not None or self._typing_thread is not None or self._prepare_thread is not None:
            self._resume_session_id = None
            return
        if not source or not Path(source).is_dir():
            self._resume_session_id = None
            QMessageBox.warning(self, "Scan Project", "Select an existing source folder first.")
            return
        self._on_paths_changed()
        self._queue = []
        if self._resume_session_id is None:
            self._session_id = None
            self._session_source_root = None
            self._session_destination_root = None
        self.queue_tab.set_queue([], self.settings.estimate_wpm)
        self.explorer.set_busy(True)
        self._set_status("Scanning project")

        self._thread = QThread(self)
        self._worker = ScanWorker(source, self.settings.extensions, self.settings.excluded_dirs)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.progress.connect(self._on_scan_progress)
        self._worker.completed.connect(self._on_scan_completed)
        self._worker.failed.connect(self._on_scan_failed)
        self._worker.completed.connect(self._thread.quit)
        self._worker.failed.connect(self._thread.quit)
        self._thread.finished.connect(self._cleanup_scan)
        self._thread.start()

    def _on_scan_progress(self, count: int, folder: str) -> None:
        where = f" in {folder}" if folder else ""
        self.statusBar().showMessage(f"Scanning: {count} files{where}")

    def _on_scan_completed(self, result: ScanResult) -> None:
        self._result = result
        self.explorer.set_scan_result(result, self.settings.estimate_wpm)
        message = f"Scan finished: {len(result.entries)} files found"
        if result.errors:
            message += f", {len(result.errors)} problem(s) - see the log"
        self._set_status("Idle")
        self.statusBar().showMessage(message)
        if result.errors:
            QMessageBox.warning(
                self, "Scan problems",
                "Some items could not be read:\n\n" + "\n".join(result.errors[:MAX_LISTED]),
            )
        if self._resume_session_id is not None:
            self._restore_session_queue(self._resume_session_id, result)

    def _on_scan_failed(self, message: str) -> None:
        self._resume_session_id = None
        self._set_status("Idle")
        QMessageBox.critical(self, "Scan failed", message)

    def _cleanup_scan(self) -> None:
        if self._worker is not None:
            self._worker.deleteLater()
        if self._thread is not None:
            self._thread.deleteLater()
        self._worker = None
        self._thread = None
        self.explorer.set_busy(False)

    # ----- queue and destination -------------------------------------------

    def _ask_conflict_policy(self, queue: list[QueueItem]) -> ConflictPolicy | None:
        conflicts = [i for i in queue if i.conflict]
        if not conflicts:
            return ConflictPolicy.SKIP
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Existing files")
        box.setText(f"{len(conflicts)} file(s) already exist in the destination.")
        listed = [i.entry.relative_path.as_posix() for i in conflicts[:MAX_LISTED]]
        if len(conflicts) > MAX_LISTED:
            listed.append(f"... and {len(conflicts) - MAX_LISTED} more")
        box.setInformativeText("Choose what to do with them. Source files are never changed.")
        box.setDetailedText("\n".join(listed))
        skip = box.addButton("Skip Existing", QMessageBox.ButtonRole.AcceptRole)
        overwrite = box.addButton("Overwrite Existing", QMessageBox.ButtonRole.DestructiveRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(skip)
        box.exec()
        clicked = box.clickedButton()
        if clicked is skip:
            return ConflictPolicy.SKIP
        if clicked is overwrite:
            return ConflictPolicy.OVERWRITE
        return None

    def _ask_asset_conflict_policy(
        self, assets: list[ScanEntry], destination: str
    ) -> ConflictPolicy | None:
        conflicts = []
        try:
            for asset in assets:
                target = safe_destination_path(destination, asset.relative_path)
                if target.exists():
                    conflicts.append(asset.relative_path.as_posix())
        except DestinationError as exc:
            QMessageBox.critical(self, "Cannot copy assets", str(exc))
            return None
        if not conflicts:
            return ConflictPolicy.SKIP
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Existing binary assets")
        box.setText(f"{len(conflicts)} binary asset(s) already exist in the destination.")
        box.setInformativeText("Choose whether to skip or overwrite those asset files.")
        box.setDetailedText("\n".join(conflicts[:MAX_LISTED]))
        skip = box.addButton("Skip Existing Assets", QMessageBox.ButtonRole.AcceptRole)
        overwrite = box.addButton(
            "Overwrite Existing Assets", QMessageBox.ButtonRole.DestructiveRole
        )
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(skip)
        box.exec()
        clicked = box.clickedButton()
        if clicked is skip:
            return ConflictPolicy.SKIP
        if clicked is overwrite:
            return ConflictPolicy.OVERWRITE
        return None

    def _on_prepare(self) -> None:
        if self._typing_thread is not None or self._prepare_thread is not None or self._thread is not None:
            return
        entries = self.explorer.tree.selected_entries()
        if not entries or self._result is None:
            QMessageBox.information(self, "Prepare", "Select at least one file first.")
            return

        source, destination = self.explorer.source_dir(), self.explorer.destination_dir()
        validation = validate_directories(source, destination)
        if not validation.ok:
            QMessageBox.critical(self, "Cannot continue", "\n".join(validation.errors))
            return
        if validation.warnings:
            answer = QMessageBox.question(
                self, "Check destination", "\n".join(validation.warnings) + "\n\nContinue?"
            )
            if answer != QMessageBox.StandardButton.Yes:
                return

        try:
            queue = build_queue(entries, destination)
        except (DestinationError, ValueError) as exc:
            QMessageBox.critical(self, "Cannot build queue", str(exc))
            return

        policy = self._ask_conflict_policy(queue)
        if policy is None:
            return
        apply_conflict_policy(queue, policy)

        copy_assets = self.explorer.assets_check.isChecked()
        assets = self._result.of_kind(FileKind.BINARY)
        asset_policy = (
            self._ask_asset_conflict_policy(assets, destination)
            if copy_assets else ConflictPolicy.SKIP
        )
        if asset_policy is None:
            return
        text_count = sum(1 for i in queue if i.entry.kind is FileKind.TEXT)
        empty_count = sum(1 for i in queue if i.entry.kind is FileKind.EMPTY)
        summary = (
            f"This will create the folder structure in:\n{destination}\n\n"
            f"{text_count} source file(s) will be queued for typing.\n"
            f"{empty_count} empty file(s) will be created.\n"
            f"{len(assets) if copy_assets else 0} binary asset(s) will be copied.\n\n"
            "Source files are not modified. Continue?"
        )
        if QMessageBox.question(self, "Prepare destination", summary) != QMessageBox.StandardButton.Yes:
            return

        self._pending_prepare_roots = (Path(source), Path(destination))
        self._set_status("Preparing destination")
        self.explorer.set_locked(True, "Preparing...")
        QGuiApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        self._prepare_thread = QThread(self)
        self._prepare_worker = PrepareWorker(
            queue,
            Path(source),
            Path(destination),
            assets,
            copy_assets,
            asset_policy,
            self.session_store,
        )
        self._prepare_worker.moveToThread(self._prepare_thread)
        self._prepare_thread.started.connect(self._prepare_worker.run)
        self._prepare_worker.completed.connect(self._on_prepare_completed)
        self._prepare_worker.failed.connect(self._on_prepare_failed)
        self._prepare_worker.completed.connect(self._prepare_thread.quit)
        self._prepare_worker.failed.connect(self._prepare_thread.quit)
        self._prepare_thread.finished.connect(self._cleanup_prepare)
        self._prepare_thread.start()

    def _on_prepare_completed(
        self,
        queue: list[QueueItem],
        report: PrepareReport,
        session_id: str | None,
        session_error: str,
    ) -> None:
        self._queue = queue
        self._session_id = session_id
        self._session_source_root, self._session_destination_root = getattr(
            self, "_pending_prepare_roots", (None, None)
        )
        if session_error:
            QMessageBox.critical(
                self, "Session could not be saved",
                f"The destination was prepared, but session recovery is unavailable:\n{session_error}",
            )
        self.queue_tab.set_queue(queue, self.settings.estimate_wpm)
        for item in queue:
            if item.status is FileStatus.COMPLETED:
                self.explorer.tree.update_status(item.entry.relative_path, "Created")
            elif item.status is FileStatus.SKIPPED:
                self.explorer.tree.update_status(item.entry.relative_path, "Skipped")
            elif item.status is FileStatus.FAILED:
                self.explorer.tree.update_status(item.entry.relative_path, "Failed")
        self._set_status("Idle")
        self.tabs.setCurrentWidget(self.queue_tab)
        self._show_report(report)

    def _on_prepare_failed(self, message: str) -> None:
        self._set_status("Destination preparation failed")
        QMessageBox.critical(self, "Prepare failed", message)

    def _cleanup_prepare(self) -> None:
        QGuiApplication.restoreOverrideCursor()
        if self._prepare_worker is not None:
            self._prepare_worker.deleteLater()
        if self._prepare_thread is not None:
            self._prepare_thread.deleteLater()
        self._prepare_worker = None
        self._prepare_thread = None
        self.explorer.set_locked(self._typing_thread is not None)

    def _show_report(self, report: PrepareReport) -> None:
        text = (
            f"Folders created: {report.directories_created}\n"
            f"Empty files created: {report.empty_files_created}\n"
            f"Assets copied: {report.assets_copied}\n"
            f"Skipped: {len(report.skipped)}\n"
            f"Errors: {len(report.errors)}\n\n"
            "Select Start Typing on the Queue tab when ready."
        )
        if report.errors:
            QMessageBox.warning(
                self, "Destination prepared with errors",
                text + "\n\n" + "\n".join(report.errors[:MAX_LISTED]),
            )
        else:
            QMessageBox.information(self, "Destination prepared", text)

    # ----- typing, recovery, and local analysis ----------------------------

    def _start_typing(self) -> None:
        if self._typing_thread is not None or self._prepare_thread is not None:
            logger.info("Ignored Start Typing request: another background task is active")
            return
        if self._session_id is None:
            logger.warning("Start Typing rejected: no recoverable session is prepared")
            QMessageBox.warning(self, "Typing", "Prepare a destination to create a recoverable session.")
            return
        if not any(
            item.entry.kind is FileKind.TEXT and item.status is FileStatus.PENDING
            for item in self._queue
        ):
            logger.info("Start Typing ignored: no pending text files")
            QMessageBox.information(self, "Typing", "There are no pending text files to type.")
            return
        if self.settings.keyboard_association_enabled and not self.keyboard_monitor.is_ready_for_typing():
            QMessageBox.warning(
                self,
                "Physical keyboard required",
                self.keyboard_monitor.status.message,
            )
            return
        source_root = self._session_source_root or Path(self.explorer.source_dir())
        destination_root = self._session_destination_root or Path(self.explorer.destination_dir())
        logger.info("Start Typing accepted for session %s", self._session_id)
        try:
            keyboard = WindowsKeyboard()
            self.session_store.set_session_status(self._session_id, "active")
        except (OSError, RuntimeError, sqlite3.Error, ValueError) as exc:
            logger.exception("Could not start typing session %s", self._session_id)
            QMessageBox.critical(self, "Keyboard input unavailable", str(exc))
            return

        self._typing_thread = QThread(self)
        self._typing_worker = TypingWorker(
            self._queue,
            self.settings,
            self._session_id,
            self.session_store,
            source_root,
            destination_root,
            keyboard,
            keyboard_monitor=self.keyboard_monitor,
        )
        self._typing_worker.moveToThread(self._typing_thread)
        self._typing_thread.started.connect(self._typing_worker.run)
        self._typing_worker.progress.connect(self.queue_tab.set_progress)
        self._typing_worker.current_file.connect(self._on_typing_current_file)
        self._typing_worker.diagnostic_status.connect(self._on_typing_diagnostic)
        self._typing_worker.activity_changed.connect(self._on_typing_activity)
        self._typing_worker.destination_requested.connect(self._confirm_destination)
        self._typing_worker.finished.connect(self._on_typing_finished)
        self._typing_worker.finished.connect(self._typing_thread.quit)
        self._typing_thread.finished.connect(self._cleanup_typing)
        self.queue_tab.set_running(True)
        self.explorer.set_locked(True)
        if self._hotkeys_enabled:
            self.hotkeys.set_typing_active(True)
        self._set_status("Typing into VS Code")
        logger.info(
            "Starting typing QThread for session %s with %d queued files",
            self._session_id,
            len(self._queue),
        )
        self._typing_thread.start()

    def _confirm_destination(self, path: str) -> None:
        worker = self._typing_worker
        if worker is None:
            return
        self.showNormal()
        self.raise_()
        self.activateWindow()
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Confirm destination editor")
        box.setText(
            "CodeFlow will create or prepare this destination file, open it in a "
            "VS Code window, and wait until that editor is foreground before "
            "sending keyboard input. Confirm the destination path:"
        )
        box.setInformativeText(path)
        type_button = box.addButton("Type into this file", QMessageBox.ButtonRole.AcceptRole)
        skip_button = box.addButton("Skip file", QMessageBox.ButtonRole.DestructiveRole)
        stop_button = box.addButton("Stop session", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(stop_button)
        box.exec()
        if self._typing_worker is not worker:
            return
        clicked = box.clickedButton()
        if clicked is type_button:
            if self.queue_tab.is_paused:
                worker.resume()
                self.queue_tab.set_running(True, paused=False)
            worker.answer_destination("type")
            self.hide()
        elif clicked is skip_button:
            worker.answer_destination("skip")
        else:
            worker.answer_destination("stop")

    def _on_typing_current_file(self, relative_path: str) -> None:
        self.queue_tab.set_current_file(relative_path)
        self.queue_tab.update_item_status(relative_path, FileStatus.IN_PROGRESS.value)

    def _on_typing_diagnostic(self, message: str) -> None:
        self._set_status(message)

    def _on_typing_activity(self, _state: str, detail: str) -> None:
        self.queue_tab.set_activity(detail)

    def _on_typing_finished(self, success: bool, message: str) -> None:
        for item in self._queue:
            self.queue_tab.update_item_status(item.entry.relative_path.as_posix(), item.status.value)
            self.explorer.tree.update_status(item.entry.relative_path, item.status.value.title())
        self.queue_tab.set_running(False)
        self._refresh_dashboard()
        self.showNormal()
        self.raise_()
        self.activateWindow()
        if success:
            self._set_status(f"Session {message}")
            self.queue_tab.set_idle(f"Session {message}")
        else:
            self._set_status("Typing stopped with an error")
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Critical)
            box.setWindowTitle("Typing stopped")
            box.setTextFormat(Qt.TextFormat.PlainText)
            box.setText(message)
            box.exec()

    def _cleanup_typing(self) -> None:
        if self._hotkeys_enabled:
            self.hotkeys.set_typing_active(False)
        if self._typing_worker is not None:
            self._typing_worker.deleteLater()
        if self._typing_thread is not None:
            self._typing_thread.deleteLater()
        self._typing_worker = None
        self._typing_thread = None
        self.queue_tab.set_running(False)
        self.explorer.set_locked(self._prepare_thread is not None)

    def _toggle_pause(self) -> None:
        if self._typing_worker is None:
            return
        if not self.queue_tab.is_paused:
            self._typing_worker.pause()
            self.queue_tab.set_running(True, paused=True)
            self._set_status("Typing paused")
        else:
            self.hide()
            self._typing_worker.resume()
            self.queue_tab.set_running(True, paused=False)
            self._set_status("Typing into VS Code")

    def _stop_typing(self) -> None:
        if self._typing_worker is not None:
            self._typing_worker.stop()
            self.queue_tab.set_idle("Emergency stop requested")
            self._set_status("Emergency stop requested")

    def _on_hotkey(self, key: str) -> None:
        if key == "F9":
            self._start_typing()
        elif key == "F8":
            self._toggle_pause()
        elif key == "ESC":
            self._stop_typing()
        elif key == "F10":
            self._toggle_window_visibility()

    def reveal_window(self) -> None:
        if self._typing_worker is not None and not self.queue_tab.is_paused:
            self._typing_worker.pause()
            self.queue_tab.set_running(True, paused=True)
            self._set_status("Typing paused - press F8 in VS Code to resume")
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _toggle_window_visibility(self) -> None:
        if self.isVisible():
            self.hide()
            return
        self.reveal_window()

    def _retry_failed(self) -> None:
        if self._session_id is None or self._typing_thread is not None or self._prepare_thread is not None:
            return
        retryable = [
            item for item in self._queue
            if item.status in {
                FileStatus.FAILED, FileStatus.INTERRUPTED, FileStatus.SKIPPED,
            }
        ]
        if not retryable:
            return
        try:
            records = {
                record.relative_path: record
                for record in self.session_store.list_files(self._session_id)
            }
        except sqlite3.Error as exc:
            QMessageBox.critical(self, "Could not retry", str(exc))
            return
        has_checkpoint = any(
            records.get(item.entry.relative_path.as_posix()) is not None
            and records[item.entry.relative_path.as_posix()].typed_chars > 0
            for item in retryable
        )
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Resume or restart files")
        box.setText(
            "Verified completed files will be left unchanged. Choose how to "
            "continue the incomplete files."
        )
        box.setInformativeText(
            "Resume uses only a saved destination that exactly matches its "
            "verified checkpoint. Restart replaces the incomplete destination "
            "and begins that file from the start."
        )
        resume_button = (
            box.addButton("Resume Verified Checkpoint", QMessageBox.ButtonRole.AcceptRole)
            if has_checkpoint else None
        )
        restart_button = box.addButton(
            "Restart From Beginning", QMessageBox.ButtonRole.DestructiveRole
        )
        cancel_button = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(resume_button or restart_button)
        box.exec()
        clicked = box.clickedButton()
        if clicked is cancel_button or clicked not in {resume_button, restart_button}:
            return
        resume_checkpoint = clicked is resume_button
        try:
            empty_retries: list[QueueItem] = []
            for item in retryable:
                relative = item.entry.relative_path.as_posix()
                self.session_store.retry_file(
                    self._session_id,
                    relative,
                    resume_checkpoint=resume_checkpoint,
                    conflict_action=ConflictPolicy.OVERWRITE,
                )
                item.status = FileStatus.PENDING
                item.conflict = item.destination.exists()
                item.conflict_action = ConflictPolicy.OVERWRITE
                if item.entry.kind is FileKind.EMPTY:
                    empty_retries.append(item)
            report = PrepareReport()
            if empty_retries:
                destination_root = self._session_destination_root or Path(
                    self.explorer.destination_dir()
                )
                try:
                    report = prepare_destination(empty_retries, destination_root)
                except OSError as exc:
                    report.errors.append(str(exc))
                    for item in empty_retries:
                        item.status = FileStatus.FAILED
                errors_by_path = {
                    error.split(":", 1)[0]: error for error in report.errors
                }
                for item in empty_retries:
                    self.session_store.update_file(
                        self._session_id,
                        item.entry.relative_path.as_posix(),
                        item.status,
                        error=errors_by_path.get(item.entry.relative_path.as_posix(), ""),
                    )
            self.queue_tab.set_queue(self._queue, self.settings.estimate_wpm)
        except (KeyError, ValueError, OSError, sqlite3.Error) as exc:
            QMessageBox.critical(self, "Could not retry", str(exc))
            return
        if any(
            item.entry.kind is FileKind.TEXT and item.status is FileStatus.PENDING
            for item in self._queue
        ):
            self._start_typing()
        elif all(item.status in {FileStatus.COMPLETED, FileStatus.SKIPPED} for item in self._queue):
            try:
                self.session_store.set_session_status(self._session_id, "completed")
            except (KeyError, ValueError, sqlite3.Error) as exc:
                QMessageBox.critical(self, "Could not save session", str(exc))
                return
            if report.errors:
                QMessageBox.warning(self, "Retry failed", "\n".join(report.errors))
            else:
                QMessageBox.information(self, "Retry complete", "Failed files were retried.")

    def _show_session_history(self) -> None:
        if self._typing_thread is not None or self._prepare_thread is not None or self._thread is not None:
            return
        try:
            sessions = self.session_store.list_sessions()
        except sqlite3.Error as exc:
            QMessageBox.critical(self, "Session History", f"Could not read history: {exc}")
            return
        if not sessions:
            QMessageBox.information(self, "Session History", "No sessions have been saved.")
            return
        labels = [
            f"{session.created_at[:19]} | {session.id[:8]} | {session.status} | "
            f"{session.destination_root}"
            for session in sessions
        ]
        chosen, accepted = QInputDialog.getItem(
            self, "Session History", "Saved sessions:", labels, 0, False
        )
        if not accepted:
            return
        session = sessions[labels.index(chosen)]
        try:
            files = self.session_store.list_files(session.id)
        except sqlite3.Error as exc:
            QMessageBox.critical(self, "Session History", f"Could not read session files: {exc}")
            return
        details = "\n".join(
            f"{record.relative_path}: {record.status.value} "
            f"(attempts: {record.attempts})"
            + (f" - {record.error}" if record.error else "")
            for record in files[:MAX_LISTED]
        )
        if len(files) > MAX_LISTED:
            details += f"\n... and {len(files) - MAX_LISTED} more file(s)"
        if session.status == "completed" and not any(
            record.status is FileStatus.SKIPPED for record in files
        ):
            QMessageBox.information(
                self, "Session History",
                "This session is already complete.\n\n" + (details or "No files recorded."),
            )
            return
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Resume session")
        box.setText(
            "Resume this session? Retried files start from the beginning and replace "
            "their destination contents. "
        )
        box.setInformativeText(
            f"Source: {session.source_root}\nDestination: {session.destination_root}"
        )
        box.setDetailedText(details or "No files recorded.")
        box.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        box.setDefaultButton(QMessageBox.StandardButton.No)
        if box.exec() != QMessageBox.StandardButton.Yes:
            return
        self._resume_session_id = session.id
        self.explorer.set_paths(session.source_root, session.destination_root)
        self._start_scan(session.source_root)

    def _restore_session_queue(self, session_id: str, result: ScanResult) -> None:
        entries = {entry.relative_path.as_posix(): entry for entry in result.entries}
        try:
            session = self.session_store.get_session(session_id)
            records = self.session_store.list_files(session_id)
            restored: list[QueueItem] = []
            for record in records:
                entry = entries.get(record.relative_path)
                if entry is None or not entry.is_selectable:
                    raise ValueError(
                        f"Source file is missing or unsupported: {record.relative_path}"
                    )
                dest_path = Path(record.destination_path)
                exists = dest_path.exists()
                conflict_action = record.conflict_action
                if (
                    conflict_action is None
                    and exists
                    and record.status is FileStatus.PENDING
                ):
                    conflict_action = ConflictPolicy.OVERWRITE
                restored.append(
                    QueueItem(
                        entry=entry,
                        destination=dest_path,
                        status=record.status,
                        conflict=exists,
                        conflict_action=conflict_action,
                    )
                )
        except (KeyError, OSError, ValueError, sqlite3.Error) as exc:
            self._resume_session_id = None
            QMessageBox.critical(self, "Cannot resume session", str(exc))
            return
        self._queue = restored
        self._session_id = session_id
        self._session_source_root = Path(session.source_root)
        self._session_destination_root = Path(session.destination_root)
        self._resume_session_id = None
        self.queue_tab.set_queue(restored, self.settings.estimate_wpm)
        for item in restored:
            self.explorer.tree.update_status(
                item.entry.relative_path,
                item.status.value.replace("_", " ").title(),
            )
        self.tabs.setCurrentWidget(self.queue_tab)
        self._set_status("Session restored. Review the queue and start or retry files.")

    def _on_analysis_completed(self, result: str) -> None:
        QMessageBox.information(self, "Local analysis", result)

    def _on_analysis_failed(self, message: str) -> None:
        QMessageBox.critical(self, "Local analysis failed", message)

    def _cleanup_analysis(self) -> None:
        if self._analysis_worker is not None:
            self._analysis_worker.deleteLater()
        if self._analysis_thread is not None:
            self._analysis_thread.deleteLater()
        self._analysis_worker = None
        self._analysis_thread = None
        self.queue_tab.set_analysis_busy(False)

    def _analyze_selected(self, row: int) -> None:
        if self._analysis_thread is not None:
            return
        if row < 0 or row >= len(self._queue):
            QMessageBox.information(self, "Local analysis", "Select a file in the queue first.")
            return
        if not self.settings.use_ollama:
            QMessageBox.information(
                self, "Local analysis",
                "Enable Ollama in Settings before requesting local AI analysis.",
            )
            return
        item = self._queue[row]
        if not self.settings.ollama_model:
            QMessageBox.information(
                self, "Local analysis", "Choose an Ollama model in Settings first."
            )
            return
        self._analysis_thread = QThread(self)
        self._analysis_worker = AnalysisWorker(
            item.entry.absolute_path,
            item.entry.encoding,
            self.settings.ollama_url,
            self.settings.ollama_model,
        )
        self._analysis_worker.moveToThread(self._analysis_thread)
        self._analysis_thread.started.connect(self._analysis_worker.run)
        self._analysis_worker.completed.connect(self._on_analysis_completed)
        self._analysis_worker.failed.connect(self._on_analysis_failed)
        self._analysis_worker.completed.connect(self._analysis_thread.quit)
        self._analysis_worker.failed.connect(self._analysis_thread.quit)
        self._analysis_thread.finished.connect(self._cleanup_analysis)
        self.queue_tab.set_analysis_busy(True)
        self._analysis_thread.start()

    def _preview_selected(self, row: int) -> None:
        if row < 0 or row >= len(self._queue):
            return
        item = self._queue[row]
        if item.entry.extension not in {".html", ".htm"}:
            QMessageBox.information(self, "Browser preview", "Select an HTML file to preview.")
            return
        if not item.destination.is_file():
            QMessageBox.information(
                self, "Browser preview",
                "The destination HTML file does not exist yet. Type and save it first.",
            )
            return
        try:
            opened = webbrowser.open(item.destination.resolve().as_uri())
        except (OSError, ValueError) as exc:
            QMessageBox.critical(self, "Browser preview failed", str(exc))
            return
        if not opened:
            QMessageBox.warning(
                self, "Browser preview failed",
                "Windows could not open the default browser for this file.",
            )

    # ----- lifecycle --------------------------------------------------------

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        if self._worker is not None:
            self._worker.cancel()
        if self._thread is not None:
            self._thread.quit()
            self._thread.wait(15000)
            if self._thread.isRunning():
                QMessageBox.warning(
                    self, "Scan is stopping",
                    "The project scan has not stopped yet. Wait for cancellation before closing.",
                )
                event.ignore()
                return
        if self._prepare_thread is not None:
            self._prepare_thread.quit()
            self._prepare_thread.wait(15000)
            if self._prepare_thread.isRunning():
                QMessageBox.warning(
                    self, "Prepare is stopping",
                    "Destination preparation has not finished yet. Wait before closing.",
                )
                event.ignore()
                return
        if self._typing_worker is not None:
            self._typing_worker.stop()
        if self._typing_thread is not None:
            self._typing_thread.wait(15000)
            if self._typing_thread.isRunning():
                QMessageBox.warning(
                    self, "Typing is stopping",
                    "CodeFlow is still waiting for the typing worker to stop. "
                    "Wait for the emergency stop to finish before closing.",
                )
                event.ignore()
                return
        if self._analysis_thread is not None:
            self._analysis_thread.quit()
            self._analysis_thread.wait(3000)
            if self._analysis_thread.isRunning():
                QMessageBox.warning(
                    self, "Analysis is stopping",
                    "Wait for local Ollama analysis to finish before closing.",
                )
                event.ignore()
                return
        if self._hotkeys_enabled:
            self.hotkeys.stop()
        self.keyboard_monitor.stop()
        super().closeEvent(event)
