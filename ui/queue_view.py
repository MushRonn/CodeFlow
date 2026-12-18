"""Queue tab: shows the files scheduled for processing."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.formatting import format_duration, format_size
from core.models import FileKind, FileStatus, QueueItem
from core.scanner import estimate_typing_seconds

HEADERS = ["#", "File", "Size", "Est. typing time", "Existing file", "Status"]


class QueueTab(QWidget):
    start_requested = Signal()
    pause_requested = Signal()
    stop_requested = Signal()
    retry_requested = Signal()
    history_requested = Signal()
    analyze_requested = Signal(int)
    preview_requested = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.table = QTableWidget(0, len(HEADERS))
        self.table.setHorizontalHeaderLabels(HEADERS)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for col in (0, 2, 3, 4, 5):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        self.start_button = QPushButton("Start Typing")
        self.start_button.setObjectName("primary")
        self.start_button.setToolTip(
            "F9 starts typing. The window hides after you confirm the destination; "
            "press F10 to show or hide CodeFlow."
        )
        self.pause_button = QPushButton("Pause")
        self.pause_button.setToolTip(
            "Pause before using the CodeFlow window. F8 also pauses/resumes typing."
        )
        self.pause_button.setEnabled(False)
        self.stop_button = QPushButton("Emergency Stop (Esc)")
        self.stop_button.setEnabled(False)
        self.retry_button = QPushButton("Retry / Overwrite")
        self.retry_button.setEnabled(False)
        self.history_button = QPushButton("Session History")
        self.analyze_button = QPushButton("Analyze Selected Locally")
        self.analyze_button.setEnabled(False)
        self.preview_button = QPushButton("Preview HTML")
        self.preview_button.setEnabled(False)
        actions = QHBoxLayout()
        for button in (
            self.start_button, self.pause_button, self.stop_button,
            self.retry_button, self.history_button, self.analyze_button,
            self.preview_button,
        ):
            actions.addWidget(button)
        self.current_file = QLabel("Idle")
        self.current_file.setObjectName("muted")
        self.keyboard_status_label = QLabel("Keyboard: Association off")
        self.keyboard_status_label.setObjectName("muted")
        status_row = QHBoxLayout()
        status_row.addWidget(self.current_file, 1)
        status_row.addWidget(self.keyboard_status_label)
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setValue(0)
        layout = QVBoxLayout(self)
        layout.addLayout(actions)
        layout.addLayout(status_row)
        layout.addWidget(self.progress)
        layout.addWidget(self.table)
        self.start_button.clicked.connect(self.start_requested)
        self.pause_button.clicked.connect(self.pause_requested)
        self.stop_button.clicked.connect(self.stop_requested)
        self.retry_button.clicked.connect(self.retry_requested)
        self.history_button.clicked.connect(self.history_requested)
        self.analyze_button.clicked.connect(
            lambda: self.analyze_requested.emit(self.table.currentRow())
        )
        self.preview_button.clicked.connect(
            lambda: self.preview_requested.emit(self.table.currentRow())
        )
        self.table.itemSelectionChanged.connect(self._update_controls)
        self._queue: list[QueueItem] = []
        self._row_by_path: dict[str, int] = {}
        self._running = False
        self._paused = False
        self._analysis_busy = False

    @property
    def is_paused(self) -> bool:
        return self._paused

    def set_queue(self, queue: list[QueueItem], wpm: int) -> None:
        self._queue = queue
        self._row_by_path.clear()
        self.table.setRowCount(len(queue))
        for row, item in enumerate(queue):
            entry = item.entry
            self._row_by_path[entry.relative_path.as_posix()] = row
            if entry.kind is FileKind.TEXT:
                est = format_duration(estimate_typing_seconds(entry.char_count, wpm))
            else:
                est = "-"
            if item.conflict:
                existing = item.conflict_action.value if item.conflict_action else "exists"
            else:
                existing = "-"
            cells = [
                str(row + 1),
                entry.relative_path.as_posix(),
                format_size(entry.size),
                est,
                existing,
                item.status.value,
            ]
            for col, text in enumerate(cells):
                cell = QTableWidgetItem(text)
                if col in (0, 2):
                    cell.setTextAlignment(
                        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
                    )
                self.table.setItem(row, col, cell)
        self._update_controls()

    def set_running(self, running: bool, paused: bool = False) -> None:
        self._running = running
        self._paused = paused
        self._update_controls()

    def set_current_file(self, relative_path: str) -> None:
        self.current_file.setText(f"Current file: {relative_path}")
        self.progress.setValue(0)
        row = self._row_by_path.get(relative_path)
        if row is not None:
            cell = self.table.item(row, 5)
            if cell is not None:
                cell.setText(FileStatus.IN_PROGRESS.value)

    def set_progress(self, progress) -> None:
        if progress.total:
            self.progress.setValue(round(progress.typed / progress.total * 1000))
        else:
            self.progress.setValue(1000)

    def set_idle(self, message: str = "Idle") -> None:
        self.current_file.setText(message)

    def set_activity(self, message: str) -> None:
        self.current_file.setText(message)

    def set_keyboard_status(self, message: str) -> None:
        self.keyboard_status_label.setText(message)

    def set_analysis_busy(self, busy: bool) -> None:
        self._analysis_busy = busy
        self._update_controls()

    def update_item_status(self, relative_path: str, status: str) -> None:
        row = self._row_by_path.get(relative_path)
        if row is not None:
            cell = self.table.item(row, 5)
            if cell is not None:
                cell.setText(status)
        self._update_controls()

    def selected_row(self) -> int:
        return self.table.currentRow()

    def _has_pending(self) -> bool:
        return any(
            item.entry.kind is FileKind.TEXT and item.status is FileStatus.PENDING
            for item in self._queue
        )

    def _has_retryable(self) -> bool:
        return any(
            item.status in {FileStatus.FAILED, FileStatus.INTERRUPTED, FileStatus.SKIPPED}
            for item in self._queue
        )

    def _update_controls(self, *args) -> None:
        self.start_button.setEnabled(not self._running and self._has_pending())
        self.pause_button.setEnabled(self._running)
        self.pause_button.setText("Resume" if self._paused else "Pause")
        self.stop_button.setEnabled(self._running)
        self.retry_button.setEnabled(not self._running and self._has_retryable())
        self.history_button.setEnabled(not self._running)
        row = self.table.currentRow()
        selected = 0 <= row < len(self._queue)
        self.analyze_button.setEnabled(selected and not self._analysis_busy)
        self.preview_button.setEnabled(
            selected
            and self._queue[row].entry.extension in {".html", ".htm"}
            and self._queue[row].destination.is_file()
        )
