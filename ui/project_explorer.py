"""Project Explorer tab: folder pickers, file tree with selection."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QCheckBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.formatting import format_duration, format_size
from core.models import FileKind, ScanEntry, ScanResult
from core.scanner import estimate_typing_seconds

ROLE_ENTRY = Qt.ItemDataRole.UserRole
CHECKED = Qt.CheckState.Checked
UNCHECKED = Qt.CheckState.Unchecked
PARTIAL = Qt.CheckState.PartiallyChecked
CHECKABLE = Qt.ItemFlag.ItemIsUserCheckable

COL_NAME, COL_EXT, COL_SIZE, COL_KIND, COL_STATUS, COL_EST = range(6)

KIND_LABELS = {
    FileKind.TEXT: "Source file",
    FileKind.EMPTY: "Empty file",
    FileKind.BINARY: "Binary (asset)",
    FileKind.UNSUPPORTED: "Unsupported type",
    FileKind.UNREADABLE: "Unreadable",
}
_GREY = QBrush(QColor("#6b6e75"))


@dataclass
class _Node:
    dirs: dict[str, "_Node"] = field(default_factory=dict)
    files: list[ScanEntry] = field(default_factory=list)


class ProjectTree(QTreeWidget):
    selection_changed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setColumnCount(6)
        self.setHeaderLabels(["Name", "Ext", "Size", "Type", "Status", "Est. typing time"])
        self.setAlternatingRowColors(True)
        self.setUniformRowHeights(True)
        header = self.header()
        header.setSectionResizeMode(COL_NAME, QHeaderView.ResizeMode.Stretch)
        for col in (COL_EXT, COL_SIZE, COL_KIND, COL_STATUS, COL_EST):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        self._guard = False
        self._wpm = 30
        self._file_items: dict[Path, QTreeWidgetItem] = {}
        self.itemChanged.connect(self._on_item_changed)

    # ----- population -------------------------------------------------

    def populate(self, result: ScanResult, wpm: int) -> None:
        self._guard = True
        self.setUpdatesEnabled(False)
        try:
            self.clear()
            self._file_items.clear()
            self._wpm = wpm
            root = _Node()
            for entry in result.entries:
                node = root
                for part in entry.relative_path.parent.parts:
                    node = node.dirs.setdefault(part, _Node())
                node.files.append(entry)
            self._build_level(self.invisibleRootItem(), root)
            for i in range(self.topLevelItemCount()):
                self._recompute(self.topLevelItem(i))
            self.expandToDepth(0)
        finally:
            self.setUpdatesEnabled(True)
            self._guard = False
        self.selection_changed.emit()

    def _build_level(self, parent: QTreeWidgetItem, node: _Node) -> None:
        for name in sorted(node.dirs, key=str.lower):
            folder = QTreeWidgetItem(parent)
            folder.setText(COL_NAME, name)
            folder.setFlags(Qt.ItemFlag.ItemIsEnabled)
            self._build_level(folder, node.dirs[name])
        for entry in sorted(node.files, key=lambda e: e.relative_path.name.lower()):
            item = QTreeWidgetItem(parent)
            item.setData(COL_NAME, ROLE_ENTRY, entry)
            item.setText(COL_NAME, entry.relative_path.name)
            item.setText(COL_EXT, entry.extension)
            item.setText(COL_SIZE, format_size(entry.size))
            item.setTextAlignment(
                COL_SIZE, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            )
            item.setText(COL_KIND, KIND_LABELS[entry.kind])
            item.setToolTip(COL_NAME, self._tooltip(entry))
            if entry.is_selectable:
                item.setFlags(
                    Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | CHECKABLE
                )
                item.setCheckState(COL_NAME, CHECKED)
                item.setText(COL_STATUS, "Pending")
                item.setText(COL_EST, self._estimate_text(entry))
            else:
                item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                item.setText(COL_STATUS, "Not processed")
                for col in range(6):
                    item.setForeground(col, _GREY)
            self._file_items[entry.relative_path] = item

    @staticmethod
    def _tooltip(entry: ScanEntry) -> str:
        parts = [str(entry.relative_path)]
        if entry.encoding:
            parts.append(f"Encoding: {entry.encoding}")
        if entry.line_ending not in ("none",):
            parts.append(f"Line endings: {entry.line_ending}")
        if entry.note:
            parts.append(entry.note)
        return "\n".join(parts)

    def _estimate_text(self, entry: ScanEntry) -> str:
        if entry.kind is not FileKind.TEXT:
            return "-"
        return format_duration(estimate_typing_seconds(entry.char_count, self._wpm))

    def set_wpm(self, wpm: int) -> None:
        self._wpm = wpm
        self._guard = True
        self.setUpdatesEnabled(False)
        try:
            for item in self._file_items.values():
                entry = item.data(COL_NAME, ROLE_ENTRY)
                if entry is not None and entry.is_selectable:
                    item.setText(COL_EST, self._estimate_text(entry))
        finally:
            self.setUpdatesEnabled(True)
            self._guard = False

    def update_status(self, relative_path: Path, text: str) -> None:
        item = self._file_items.get(relative_path)
        if item is None:
            return
        self._guard = True
        try:
            item.setText(COL_STATUS, text)
        finally:
            self._guard = False

    # ----- check state handling ----------------------------------------

    def _recompute(self, item: QTreeWidgetItem) -> Qt.CheckState | None:
        """Set a folder's state from its descendants; return its state."""
        if item.data(COL_NAME, ROLE_ENTRY) is not None:
            return item.checkState(COL_NAME) if item.flags() & CHECKABLE else None
        states = [
            s
            for s in (self._recompute(item.child(i)) for i in range(item.childCount()))
            if s is not None
        ]
        if not states:
            return None
        if all(s == CHECKED for s in states):
            state = CHECKED
        elif all(s == UNCHECKED for s in states):
            state = UNCHECKED
        else:
            state = PARTIAL
        item.setFlags(item.flags() | CHECKABLE)
        item.setCheckState(COL_NAME, state)
        return state

    def _set_descendants(self, item: QTreeWidgetItem, state: Qt.CheckState) -> None:
        for i in range(item.childCount()):
            child = item.child(i)
            if child.flags() & CHECKABLE:
                child.setCheckState(COL_NAME, state)
            if child.data(COL_NAME, ROLE_ENTRY) is None:
                self._set_descendants(child, state)

    def _update_ancestors(self, item: QTreeWidgetItem) -> None:
        parent = item.parent()
        while parent is not None:
            states = {
                parent.child(i).checkState(COL_NAME)
                for i in range(parent.childCount())
                if parent.child(i).flags() & CHECKABLE
            }
            if states == {CHECKED}:
                parent.setCheckState(COL_NAME, CHECKED)
            elif states == {UNCHECKED}:
                parent.setCheckState(COL_NAME, UNCHECKED)
            else:
                parent.setCheckState(COL_NAME, PARTIAL)
            parent = parent.parent()

    def _on_item_changed(self, item: QTreeWidgetItem, column: int) -> None:
        if self._guard or column != COL_NAME or not (item.flags() & CHECKABLE):
            return
        self._guard = True
        try:
            state = item.checkState(COL_NAME)
            is_folder = item.data(COL_NAME, ROLE_ENTRY) is None
            if is_folder and state != PARTIAL:
                self._set_descendants(item, state)
            self._update_ancestors(item)
        finally:
            self._guard = False
        self.selection_changed.emit()

    def set_all_checked(self, checked: bool) -> None:
        state = CHECKED if checked else UNCHECKED
        self._guard = True
        self.setUpdatesEnabled(False)
        try:
            self._set_descendants(self.invisibleRootItem(), state)
            for i in range(self.topLevelItemCount()):
                self._recompute(self.topLevelItem(i))
        finally:
            self.setUpdatesEnabled(True)
            self._guard = False
        self.selection_changed.emit()

    # ----- queries -----------------------------------------------------

    def selected_entries(self) -> list[ScanEntry]:
        return [
            item.data(COL_NAME, ROLE_ENTRY)
            for item in self._file_items.values()
            if item.flags() & CHECKABLE and item.checkState(COL_NAME) == CHECKED
        ]


class ProjectExplorerTab(QWidget):
    scan_requested = Signal(str)
    prepare_requested = Signal()
    paths_changed = Signal()
    selection_changed = Signal()
    assets_option_changed = Signal(bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        self.source_edit = QLineEdit()
        self.source_edit.setPlaceholderText("Folder containing the project to recreate")
        self.dest_edit = QLineEdit()
        self.dest_edit.setPlaceholderText("Empty or new folder where the project will be rebuilt")
        browse_src = QPushButton("Browse...")
        browse_dst = QPushButton("Browse...")
        self.scan_button = QPushButton("Scan Project")
        self.scan_button.setObjectName("primary")

        self.tree = ProjectTree()
        self.select_all_button = QPushButton("Select All")
        self.deselect_all_button = QPushButton("Deselect All")
        self.expand_button = QPushButton("Expand All")
        self.collapse_button = QPushButton("Collapse All")
        self.summary_label = QLabel("No project scanned.")
        self.summary_label.setObjectName("muted")

        self.assets_check = QCheckBox(
            "Copy binary assets (images, fonts, archives) to the destination"
        )
        self.prepare_button = QPushButton("Build Queue and Prepare Destination")
        self.prepare_button.setObjectName("primary")
        self.prepare_button.setEnabled(False)

        grid_src = QHBoxLayout()
        grid_src.addWidget(QLabel("Source folder:"))
        grid_src.addWidget(self.source_edit, 1)
        grid_src.addWidget(browse_src)
        grid_src.addWidget(self.scan_button)

        grid_dst = QHBoxLayout()
        grid_dst.addWidget(QLabel("Destination:"))
        grid_dst.addWidget(self.dest_edit, 1)
        grid_dst.addWidget(browse_dst)

        toolbar = QHBoxLayout()
        for button in (
            self.select_all_button, self.deselect_all_button,
            self.expand_button, self.collapse_button,
        ):
            toolbar.addWidget(button)
        toolbar.addStretch(1)
        toolbar.addWidget(self.summary_label)

        bottom = QHBoxLayout()
        bottom.addWidget(self.assets_check)
        bottom.addStretch(1)
        bottom.addWidget(self.prepare_button)

        layout = QVBoxLayout(self)
        layout.addLayout(grid_src)
        layout.addLayout(grid_dst)
        layout.addLayout(toolbar)
        layout.addWidget(self.tree, 1)
        layout.addLayout(bottom)

        self._has_scan = False
        self._locked = False
        self._browse_src = browse_src
        self._browse_dst = browse_dst

        browse_src.clicked.connect(lambda: self._browse(self.source_edit))
        browse_dst.clicked.connect(lambda: self._browse(self.dest_edit))
        self.source_edit.editingFinished.connect(self.paths_changed)
        self.dest_edit.editingFinished.connect(self.paths_changed)
        self.scan_button.clicked.connect(lambda: self.scan_requested.emit(self.source_dir()))
        self.prepare_button.clicked.connect(self.prepare_requested)
        self.select_all_button.clicked.connect(lambda: self.tree.set_all_checked(True))
        self.deselect_all_button.clicked.connect(lambda: self.tree.set_all_checked(False))
        self.expand_button.clicked.connect(self.tree.expandAll)
        self.collapse_button.clicked.connect(self.tree.collapseAll)
        self.tree.selection_changed.connect(self._on_selection_changed)
        self.assets_check.toggled.connect(self.assets_option_changed)

    def _browse(self, target: QLineEdit) -> None:
        start = target.text().strip() or str(Path.home())
        chosen = QFileDialog.getExistingDirectory(self, "Select folder", start)
        if chosen:
            target.setText(str(Path(chosen)))
            self.paths_changed.emit()

    def _on_selection_changed(self) -> None:
        count = len(self.tree.selected_entries())
        self.prepare_button.setEnabled(not self._locked and count > 0)
        self.summary_label.setText(f"{count} file(s) selected")
        self.selection_changed.emit()

    def source_dir(self) -> str:
        return self.source_edit.text().strip()

    def destination_dir(self) -> str:
        return self.dest_edit.text().strip()

    def set_paths(self, source: str, destination: str) -> None:
        self.source_edit.setText(source)
        self.dest_edit.setText(destination)

    def set_busy(self, busy: bool) -> None:
        self.scan_button.setEnabled(not busy and not self._locked)
        self.scan_button.setText("Scanning..." if busy else "Scan Project")

    def set_locked(self, locked: bool, prepare_text: str | None = None) -> None:
        self._locked = locked
        self.source_edit.setReadOnly(locked)
        self.dest_edit.setReadOnly(locked)
        self._browse_src.setEnabled(not locked)
        self._browse_dst.setEnabled(not locked)
        self.scan_button.setEnabled(not locked)
        self.assets_check.setEnabled(not locked)
        if prepare_text is not None:
            self.prepare_button.setText(prepare_text)
        elif not locked:
            self.prepare_button.setText("Build Queue and Prepare Destination")
        count = len(self.tree.selected_entries())
        self.prepare_button.setEnabled(not locked and count > 0)

    def set_scan_result(self, result: ScanResult, wpm: int) -> None:
        self._has_scan = True
        self.tree.populate(result, wpm)
