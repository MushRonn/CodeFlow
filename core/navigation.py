"""Related-file selection, typing-state snapshots, and natural IDE navigation."""

from __future__ import annotations

import ctypes
import logging
import os
import posixpath
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from .models import QueueItem

logger = logging.getLogger(__name__)


class AutomationState(str, Enum):
    IDLE = "IDLE"
    KEYBOARD_CHECK = "KEYBOARD_CHECK"
    READY = "READY"
    TYPING = "TYPING"
    INSPECTION_PREPARATION = "INSPECTION_PREPARATION"
    INSPECTING_FILE = "INSPECTING_FILE"
    RETURNING_TO_ORIGINAL = "RETURNING_TO_ORIGINAL"
    DOCUMENT_VALIDATION = "DOCUMENT_VALIDATION"
    PAUSED_DISCONNECTED = "PAUSED_DISCONNECTED"
    RECONNECTING = "RECONNECTING"
    COMPLETING_FILE = "COMPLETING_FILE"
    PREPARING_NEXT_FILE = "PREPARING_NEXT_FILE"
    COMPLETED = "COMPLETED"
    ERROR = "ERROR"


@dataclass(frozen=True)
class SavedTypingContext:
    """Snapshot of the active document and typing position before inspection."""

    relative_path: str
    destination: Path
    typed_chars: int
    line: int
    column: int
    scroll_top_line: int | None
    expected_normalized_prefix: str
    expected_disk_prefix: str
    line_ending: str


_REF_PATTERNS = (
    re.compile(r"""(?:href|src)\s*=\s*["']([^"'#?]+)["']""", re.IGNORECASE),
    re.compile(r"""(?:import|from)\s+["']([^"']+)["']"""),
    re.compile(r"""require(?:_once)?\s*\(?\s*["']([^"']+)["']\s*\)?"""),
    re.compile(r"""include(?:_once)?\s*\(?\s*["']([^"']+)["']\s*\)?"""),
    re.compile(r"""@import\s+["']([^"']+)["']"""),
)


def extract_referenced_paths(source_text: str, current_rel: str) -> list[str]:
    """Extract normalized relative POSIX paths referenced by source_text."""
    base_dir = posixpath.dirname(current_rel)
    candidates: list[str] = []
    for pattern in _REF_PATTERNS:
        for match in pattern.findall(source_text):
            ref = match.strip().replace("\\", "/")
            if not ref or "://" in ref or ref.startswith(("data:", "mailto:", "//")):
                continue
            joined = posixpath.normpath(
                posixpath.join(base_dir, ref.lstrip("/")) if not ref.startswith("/") else ref.lstrip("/")
            )
            if not joined.startswith("..") and joined not in candidates:
                candidates.append(joined)
    return candidates


def select_related_files(
    current_item: QueueItem,
    source_text: str,
    queue: Sequence[QueueItem],
    max_files: int = 2,
    related_only: bool = True,
) -> list[Path]:
    """Choose 1-2 existing destination files related to current_item for read-only inspection."""
    if max_files < 1:
        return []
    current_rel = current_item.entry.relative_path.as_posix()
    current_dir = current_item.entry.relative_path.parent.as_posix()

    existing_by_rel: dict[str, Path] = {}
    for item in queue:
        rel = item.entry.relative_path.as_posix()
        if rel == current_rel:
            continue
        if item.destination.is_file() and not item.destination.is_symlink():
            existing_by_rel[rel] = item.destination

    if not existing_by_rel:
        return []

    chosen: list[Path] = []
    seen: set[Path] = set()

    def add_candidate(path: Path) -> None:
        if path not in seen and len(chosen) < max_files:
            seen.add(path)
            chosen.append(path)

    # 1. Direct references/imports in source_text
    for ref in extract_referenced_paths(source_text, current_rel):
        if ref in existing_by_rel:
            add_candidate(existing_by_rel[ref])
        else:
            # Match by basename if path differs slightly
            ref_name = posixpath.basename(ref)
            for rel, dest in existing_by_rel.items():
                if posixpath.basename(rel) == ref_name:
                    add_candidate(dest)

    # 2. Same-directory sibling files
    for rel, dest in existing_by_rel.items():
        if posixpath.dirname(rel) == current_dir:
            add_candidate(dest)

    # 3. Other existing project files if not restricted
    if not related_only:
        for dest in existing_by_rel.values():
            add_candidate(dest)

    return chosen


def move_mouse_to_explorer(
    target_hwnd: int | None,
    stop_check: Callable[[], bool] | None = None,
    steps: int = 18,
    duration: float = 0.25,
) -> bool:
    """Smoothly move the cursor toward VS Code's Explorer sidebar without clicking text."""
    if os.name != "nt" or not target_hwnd:
        return False

    class RECT(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_long),
            ("top", ctypes.c_long),
            ("right", ctypes.c_long),
            ("bottom", ctypes.c_long),
        ]

    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetWindowRect.argtypes = (ctypes.c_void_p, ctypes.POINTER(RECT))
    user32.GetWindowRect.restype = ctypes.c_int
    user32.GetCursorPos.argtypes = (ctypes.POINTER(POINT),)
    user32.GetCursorPos.restype = ctypes.c_int
    user32.SetCursorPos.argtypes = (ctypes.c_int, ctypes.c_int)
    user32.SetCursorPos.restype = ctypes.c_int
    rect = RECT()
    if not user32.GetWindowRect(ctypes.c_void_p(target_hwnd), ctypes.byref(rect)):
        return False
    width = rect.right - rect.left
    height = rect.bottom - rect.top
    if width < 200 or height < 200:
        return False

    start = POINT()
    if not user32.GetCursorPos(ctypes.byref(start)):
        return False

    # Target the left Explorer sidebar area inside VS Code without clicking editor text.
    target_x = rect.left + min(140, max(60, width // 8))
    target_y = rect.top + min(220, max(120, height // 4))
    step_delay = duration / max(1, steps)

    for index in range(1, steps + 1):
        if stop_check is not None and stop_check():
            return False
        t = index / steps
        # Smoothstep easing
        eased = t * t * (3 - 2 * t)
        nx = int(round(start.x + (target_x - start.x) * eased))
        ny = int(round(start.y + (target_y - start.y) * eased))
        user32.SetCursorPos(nx, ny)
        time.sleep(step_delay)
    return True
