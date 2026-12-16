"""Shared data models for CodeFlow."""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from pathlib import Path


class FileKind(str, enum.Enum):
    """Classification of a discovered file."""

    TEXT = "text"
    EMPTY = "empty"
    BINARY = "binary"
    UNSUPPORTED = "unsupported"
    UNREADABLE = "unreadable"


class FileStatus(str, enum.Enum):
    """Processing status of a queued file."""

    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"
    INTERRUPTED = "interrupted"
    SKIPPED = "skipped"


class ConflictPolicy(str, enum.Enum):
    """What to do when a destination file already exists."""

    SKIP = "skip"
    OVERWRITE = "overwrite"


@dataclass
class ScanEntry:
    """A single file found by the scanner."""

    relative_path: Path
    absolute_path: Path
    size: int
    kind: FileKind
    encoding: str | None = None
    line_ending: str = "none"
    char_count: int = 0
    note: str = ""
    content_hash: str = ""

    @property
    def extension(self) -> str:
        return self.absolute_path.suffix.lower()

    @property
    def is_selectable(self) -> bool:
        """Only text and empty files can be selected for processing."""
        return self.kind in (FileKind.TEXT, FileKind.EMPTY)


@dataclass
class ScanResult:
    """Everything the scanner found in a project folder."""

    root: Path
    entries: list[ScanEntry] = field(default_factory=list)
    excluded_dirs: list[Path] = field(default_factory=list)
    skipped_links: list[Path] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    cancelled: bool = False

    def of_kind(self, *kinds: FileKind) -> list[ScanEntry]:
        return [e for e in self.entries if e.kind in kinds]

    @property
    def selectable(self) -> list[ScanEntry]:
        return [e for e in self.entries if e.is_selectable]


@dataclass
class QueueItem:
    """A file scheduled for processing, with its destination."""

    entry: ScanEntry
    destination: Path
    status: FileStatus = FileStatus.PENDING
    conflict: bool = False
    conflict_action: ConflictPolicy | None = None
