"""Recursive project scanner.

The scanner only reads the source tree. It never modifies, moves, or deletes
anything. Symbolic links are recorded and skipped so a link cannot lead the
scan (or later processing) outside the selected project.
"""

from __future__ import annotations

import codecs
import hashlib
import logging
import os
import stat
from collections.abc import Callable, Iterable
from pathlib import Path

from .models import FileKind, ScanEntry, ScanResult

logger = logging.getLogger(__name__)

SUPPORTED_EXTENSIONS: frozenset[str] = frozenset(
    {
        # Python
        ".py", ".pyw",
        # Web
        ".html", ".htm", ".css", ".js", ".jsx", ".ts", ".tsx", ".php",
        # Programming
        ".java", ".c", ".cpp", ".h", ".hpp", ".cs", ".go", ".rs", ".rb",
        # Data and configuration
        ".json", ".xml", ".yaml", ".yml", ".toml", ".ini", ".sql",
        # Documentation
        ".md", ".txt",
        # Scripts
        ".bat", ".sh", ".ps1",
    }
)

DEFAULT_EXCLUDED_DIRS: frozenset[str] = frozenset(
    {
        ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
        ".idea", ".vscode", ".mypy_cache", ".pytest_cache", ".tox",
        "dist", "build",
    }
)

SAMPLE_BYTES = 8192
MAX_FULL_ANALYSIS_BYTES = 16 * 1024 * 1024
CONTROL_CHAR_LIMIT = 0.30
_ALLOWED_CONTROL = frozenset("\t\n\r\f\v")


def normalize_extensions(values: Iterable[str]) -> frozenset[str]:
    """Lowercase extensions and make sure each starts with a dot."""
    result: set[str] = set()
    for raw in values:
        ext = raw.strip().lower()
        if not ext:
            continue
        if not ext.startswith("."):
            ext = "." + ext
        if ext != ".":
            result.add(ext)
    return frozenset(result)


def normalize_dir_names(values: Iterable[str]) -> frozenset[str]:
    """Lowercase directory names for case-insensitive matching."""
    return frozenset(v.strip().strip("/\\").lower() for v in values if v.strip().strip("/\\"))


def estimate_typing_seconds(char_count: int, wpm: float) -> float:
    """Approximate typing time using the 5 characters per word convention.

    This ignores pauses, symbol penalties, and file transitions, which the
    typing engine (Phase 2) will account for.
    """
    if wpm <= 0:
        raise ValueError("wpm must be positive")
    return char_count / (wpm * 5) * 60


def _bom_encoding(head: bytes) -> str | None:
    if head.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    if head.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        return "utf-32"
    if head.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return "utf-16"
    return None


def _has_excess_control_chars(text: str) -> bool:
    if not text:
        return False
    bad = sum(1 for ch in text if ord(ch) < 32 and ch not in _ALLOWED_CONTROL)
    return bad / len(text) > CONTROL_CHAR_LIMIT


def decode_bytes(data: bytes, partial: bool = False) -> tuple[str, str] | None:
    """Decode bytes as text.

    Returns ``(encoding, text)`` or ``None`` if the data looks binary.
    ``partial`` means ``data`` is only a prefix of the file, so a multi-byte
    character cut off at the end is not an error.
    """
    bom = _bom_encoding(data[:4])
    candidates: tuple[str, ...]
    if bom:
        candidates = (bom,)
    else:
        if b"\x00" in data[:SAMPLE_BYTES]:
            return None
        candidates = ("utf-8", "cp1252")

    for encoding in candidates:
        decoder = codecs.getincrementaldecoder(encoding)()
        try:
            text = decoder.decode(data, final=not partial)
        except UnicodeDecodeError:
            continue
        if _has_excess_control_chars(text[:SAMPLE_BYTES]):
            return None
        return encoding, text
    return None


def detect_line_ending(text: str) -> str:
    """Return LF, CRLF, CR, mixed, or none."""
    crlf = text.count("\r\n")
    lf = text.count("\n") - crlf
    cr = text.count("\r") - crlf
    found = [name for name, n in (("LF", lf), ("CRLF", crlf), ("CR", cr)) if n > 0]
    if not found:
        return "none"
    return found[0] if len(found) == 1 else "mixed"


def _is_reparse_link(path: Path) -> bool:
    if os.path.islink(path):
        return True
    isjunction = getattr(os.path, "isjunction", None)
    return bool(isjunction is not None and isjunction(path))


def _build_entry(abs_path: Path, rel_path: Path, size: int, supported: bool) -> ScanEntry:
    if size == 0:
        kind = FileKind.EMPTY if supported else FileKind.UNSUPPORTED
        digest = hashlib.sha256(b"").hexdigest() if supported else ""
        return ScanEntry(rel_path, abs_path, 0, kind, content_hash=digest)

    # Fully read only supported files that are small enough; a sample is
    # enough to decide binary versus text for everything else.
    partial = (not supported) or size > MAX_FULL_ANALYSIS_BYTES
    with abs_path.open("rb") as handle:
        data = handle.read(SAMPLE_BYTES if partial else -1)
        digest = ""
        if supported:
            hasher = hashlib.sha256(data)
            if partial:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    hasher.update(chunk)
            digest = hasher.hexdigest()

    decoded = decode_bytes(data, partial=partial)
    if decoded is None:
        return ScanEntry(
            rel_path, abs_path, size, FileKind.BINARY,
            note="Binary content", content_hash=digest,
        )

    encoding, text = decoded
    if not supported:
        return ScanEntry(
            rel_path, abs_path, size, FileKind.UNSUPPORTED,
            encoding=encoding, note="Text file with an unsupported extension",
            content_hash=digest,
        )
    if partial:
        return ScanEntry(
            rel_path, abs_path, size, FileKind.TEXT,
            encoding=encoding, line_ending="unknown", char_count=size,
            note="Large file: character count estimated from size",
            content_hash=digest,
        )
    return ScanEntry(
        rel_path, abs_path, size, FileKind.TEXT,
        encoding=encoding,
        line_ending=detect_line_ending(text),
        char_count=len(text.replace("\r\n", "\n")),
        content_hash=digest,
    )


def scan_project(
    root: str | Path,
    extensions: Iterable[str] | None = None,
    excluded_dirs: Iterable[str] | None = None,
    progress: Callable[[int, str], None] | None = None,
    cancel: Callable[[], bool] | None = None,
) -> ScanResult:
    """Recursively scan ``root`` and classify every regular file.

    Raises ``NotADirectoryError`` if ``root`` is not a directory.
    """
    root_path = Path(root)
    if not root_path.is_dir():
        raise NotADirectoryError(f"Not a directory: {root_path}")

    supported = (
        SUPPORTED_EXTENSIONS if extensions is None else normalize_extensions(extensions)
    )
    excluded = (
        DEFAULT_EXCLUDED_DIRS if excluded_dirs is None else normalize_dir_names(excluded_dirs)
    )

    result = ScanResult(root=root_path)

    def on_walk_error(err: OSError) -> None:
        message = f"Cannot read directory {err.filename}: {err.strerror}"
        logger.warning(message)
        result.errors.append(message)

    count = 0
    for dirpath, dirnames, filenames in os.walk(
        root_path, topdown=True, followlinks=False, onerror=on_walk_error
    ):
        if cancel is not None and cancel():
            result.cancelled = True
            break

        current = Path(dirpath)
        kept: list[str] = []
        for name in sorted(dirnames, key=str.lower):
            full = current / name
            rel = full.relative_to(root_path)
            if name.lower() in excluded:
                result.excluded_dirs.append(rel)
            elif _is_reparse_link(full):
                result.skipped_links.append(rel)
            else:
                kept.append(name)
        dirnames[:] = kept

        for name in sorted(filenames, key=str.lower):
            full = current / name
            rel = full.relative_to(root_path)
            try:
                if _is_reparse_link(full):
                    result.skipped_links.append(rel)
                    continue
                info = full.stat()
                if not stat.S_ISREG(info.st_mode):
                    continue
                entry = _build_entry(full, rel, info.st_size, full.suffix.lower() in supported)
            except OSError as exc:
                message = f"Cannot read {rel}: {exc.strerror or exc}"
                logger.warning(message)
                result.errors.append(message)
                result.entries.append(
                    ScanEntry(rel, full, 0, FileKind.UNREADABLE, note=message)
                )
                continue

            result.entries.append(entry)
            count += 1
            if progress is not None and count % 25 == 0:
                progress(count, str(rel.parent))

    if progress is not None:
        progress(count, "")
    logger.info("Scan of %s finished: %d files, %d errors", root_path, count, len(result.errors))
    return result
