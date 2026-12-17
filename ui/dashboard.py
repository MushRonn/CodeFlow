"""Dashboard tab: summary statistics derived from real scan and queue data."""

from __future__ import annotations

from PySide6.QtWidgets import QFrame, QGridLayout, QLabel, QVBoxLayout, QWidget

from core.formatting import format_duration
from core.models import FileKind, FileStatus, QueueItem, ScanEntry, ScanResult
from core.scanner import estimate_typing_seconds


class StatCard(QFrame):
    def __init__(self, title: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("card")
        self._title = QLabel(title)
        self._title.setObjectName("cardTitle")
        self._value = QLabel("-")
        self._value.setObjectName("cardValue")
        layout = QVBoxLayout(self)
        layout.addWidget(self._title)
        layout.addWidget(self._value)

    def set_value(self, text: str) -> None:
        self._value.setText(text)


CARD_ORDER = [
    ("discovered", "Discovered files (processable)"),
    ("selected", "Selected files"),
    ("empty", "Empty files"),
    ("assets", "Binary assets"),
    ("unsupported", "Unsupported text files"),
    ("excluded", "Excluded folders"),
    ("chars", "Selected characters"),
    ("estimate", "Estimated typing time"),
    ("completed", "Completed"),
    ("pending", "Pending"),
    ("in_progress", "In progress"),
    ("failed", "Failed"),
    ("interrupted", "Interrupted"),
    ("skipped", "Skipped"),
]


class DashboardTab(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._cards: dict[str, StatCard] = {}
        grid = QGridLayout()
        for index, (key, title) in enumerate(CARD_ORDER):
            card = StatCard(title)
            self._cards[key] = card
            grid.addWidget(card, index // 4, index % 4)

        self._source = QLabel("Source: -")
        self._destination = QLabel("Destination: -")
        self._status = QLabel("Status: Idle")
        self._note = QLabel(
            "CodeFlow sends keyboard events only after you confirm the destination "
            "editor in VS Code. F9 starts, F8 pauses/resumes, and Esc stops while typing."
            " F10 shows or hides CodeFlow; opening the window during typing pauses the session."
        )
        for label in (self._source, self._destination, self._note):
            label.setObjectName("muted")
        self._source.setWordWrap(True)
        self._destination.setWordWrap(True)
        self._note.setWordWrap(True)

        layout = QVBoxLayout(self)
        layout.addLayout(grid)
        layout.addSpacing(12)
        layout.addWidget(self._status)
        layout.addWidget(self._source)
        layout.addWidget(self._destination)
        layout.addWidget(self._note)
        layout.addStretch(1)
        self.refresh(None, [], 30, [], "", "", "Idle")

    def refresh(
        self,
        result: ScanResult | None,
        selected: list[ScanEntry],
        wpm: int,
        queue: list[QueueItem],
        source: str,
        destination: str,
        status: str,
    ) -> None:
        c = self._cards
        if result is None:
            for key in ("discovered", "empty", "assets", "unsupported", "excluded"):
                c[key].set_value("-")
        else:
            discovered = empty = assets = unsupported = 0
            for entry in result.entries:
                if entry.is_selectable:
                    discovered += 1
                if entry.kind is FileKind.EMPTY:
                    empty += 1
                elif entry.kind is FileKind.BINARY:
                    assets += 1
                elif entry.kind is FileKind.UNSUPPORTED:
                    unsupported += 1
            c["discovered"].set_value(str(discovered))
            c["empty"].set_value(str(empty))
            c["assets"].set_value(str(assets))
            c["unsupported"].set_value(str(unsupported))
            c["excluded"].set_value(str(len(result.excluded_dirs)))

        chars = sum(e.char_count for e in selected)
        c["selected"].set_value(str(len(selected)))
        c["chars"].set_value(f"{chars:,}")
        c["estimate"].set_value(format_duration(estimate_typing_seconds(chars, wpm)) if chars else "-")

        if not queue:
            for key in ("completed", "pending", "in_progress", "failed", "interrupted", "skipped"):
                c[key].set_value("-")
        else:
            counts = {state: 0 for state in FileStatus}
            for item in queue:
                counts[item.status] += 1
            c["completed"].set_value(str(counts[FileStatus.COMPLETED]))
            c["pending"].set_value(str(counts[FileStatus.PENDING]))
            c["in_progress"].set_value(str(counts[FileStatus.IN_PROGRESS]))
            c["failed"].set_value(str(counts[FileStatus.FAILED]))
            c["interrupted"].set_value(str(counts[FileStatus.INTERRUPTED]))
            c["skipped"].set_value(str(counts[FileStatus.SKIPPED]))

        self._status.setText(f"Status: {status}")
        self._source.setText(f"Source: {source or '-'}")
        self._destination.setText(f"Destination: {destination or '-'}")

