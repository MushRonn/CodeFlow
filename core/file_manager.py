"""Destination folder management.

Responsibilities: validating the source/destination pair, building the
processing queue, detecting conflicts, recreating the directory structure,
creating empty files, and optionally copying binary assets. Source files are
only ever read.
"""

from __future__ import annotations

import logging
import os
import shutil
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .models import ConflictPolicy, FileKind, FileStatus, QueueItem, ScanEntry

logger = logging.getLogger(__name__)


class DestinationError(Exception):
    """Raised when a destination path is unsafe or unusable."""


@dataclass
class ValidationResult:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


@dataclass
class PrepareReport:
    directories_created: int = 0
    empty_files_created: int = 0
    assets_copied: int = 0
    skipped: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _norm(path: str | Path) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def _is_within(child: str | Path, parent: str | Path) -> bool:
    """True if ``child`` is ``parent`` or lies inside it (symlinks resolved)."""
    c, p = _norm(child), _norm(parent)
    try:
        return os.path.commonpath([c, p]) == p
    except ValueError:  # different drives on Windows
        return False


def _nearest_existing(path: Path) -> Path:
    current = path
    while not current.exists():
        if current.parent == current:
            break
        current = current.parent
    return current


def validate_directories(source: str | Path, destination: str | Path) -> ValidationResult:
    """Check that the source and destination are safe to use together."""
    result = ValidationResult()

    if not str(source).strip():
        result.errors.append("No source folder selected.")
    if not str(destination).strip():
        result.errors.append("No destination folder selected.")
    if result.errors:
        return result

    src, dst = Path(source), Path(destination)

    if not src.exists():
        result.errors.append(f"Source folder does not exist: {src}")
    elif not src.is_dir():
        result.errors.append(f"Source is not a folder: {src}")

    if dst.exists() and not dst.is_dir():
        result.errors.append(f"Destination is not a folder: {dst}")
    if dst.parent == dst:
        result.errors.append("A drive root cannot be used as the destination.")
    if result.errors:
        return result

    if _norm(src) == _norm(dst):
        result.errors.append("Source and destination are the same folder.")
    elif _is_within(dst, src):
        result.errors.append("The destination is inside the source folder.")
    elif _is_within(src, dst):
        result.errors.append("The source folder is inside the destination folder.")

    anchor = _nearest_existing(dst)
    if not anchor.is_dir():
        result.errors.append(f"Cannot create the destination under: {anchor}")
    elif not os.access(anchor, os.W_OK):
        result.errors.append(f"No write permission for: {anchor}")

    if dst.is_dir():
        try:
            if any(dst.iterdir()):
                result.warnings.append("The destination folder is not empty.")
        except OSError as exc:
            result.errors.append(f"Cannot inspect destination folder {dst}: {exc}")

    return result


def safe_destination_path(destination_root: str | Path, relative: Path) -> Path:
    """Join a relative path to the destination, refusing any escape."""
    if relative.is_absolute() or ".." in relative.parts:
        raise DestinationError(f"Unsafe relative path: {relative}")
    root = Path(destination_root)
    candidate = root / relative
    if not _is_within(candidate, root):
        raise DestinationError(f"Path escapes the destination folder: {relative}")
    return candidate


def build_queue(entries: Iterable[ScanEntry], destination: str | Path) -> list[QueueItem]:
    """Create queue items for the selected entries and flag existing files."""
    items: list[QueueItem] = []
    for entry in entries:
        if not entry.is_selectable:
            raise ValueError(f"{entry.relative_path} cannot be processed ({entry.kind.value})")
        dest = safe_destination_path(destination, entry.relative_path)
        if dest.is_dir():
            raise DestinationError(f"A folder already exists at the file path: {dest}")
        if dest.exists():
            try:
                if os.path.samefile(entry.absolute_path, dest):
                    raise DestinationError(
                        f"Source and destination are the same file: {entry.relative_path}"
                    )
            except OSError as exc:
                raise DestinationError(
                    f"Cannot safely check destination file identity for {dest}: {exc}"
                ) from exc
        items.append(QueueItem(entry=entry, destination=dest, conflict=dest.exists()))
    return items


def apply_conflict_policy(queue: Sequence[QueueItem], policy: ConflictPolicy) -> None:
    """Apply an explicit, user-chosen policy to every conflicting item."""
    for item in queue:
        if not item.conflict:
            continue
        item.conflict_action = policy
        if policy is ConflictPolicy.SKIP:
            item.status = FileStatus.SKIPPED


def _make_dirs(path: Path) -> int:
    """Create ``path`` and parents; return how many directories were new."""
    missing = 0
    current = path
    while not current.exists():
        missing += 1
        if current.parent == current:
            break
        current = current.parent
    path.mkdir(parents=True, exist_ok=True)
    return missing


def prepare_destination(
    queue: Sequence[QueueItem],
    destination: str | Path,
    assets: Iterable[ScanEntry] = (),
    copy_assets: bool = False,
    asset_policy: ConflictPolicy = ConflictPolicy.SKIP,
) -> PrepareReport:
    """Recreate directories, create empty files, and optionally copy assets.

    Text files are not written here: they are typed in later phases. Existing
    files are only replaced when the item carries an explicit OVERWRITE action.
    """
    report = PrepareReport()
    dest_root = Path(destination)
    report.directories_created += _make_dirs(dest_root)

    for item in queue:
        if item.status is FileStatus.SKIPPED:
            report.skipped.append(str(item.entry.relative_path))
            continue
        try:
            report.directories_created += _make_dirs(item.destination.parent)
            if item.entry.kind is not FileKind.EMPTY:
                continue
            if item.destination.is_symlink():
                raise DestinationError(
                    f"Destination is a symbolic link: {item.entry.relative_path}"
                )
            if item.destination.exists() and os.path.samefile(
                item.entry.absolute_path, item.destination
            ):
                raise DestinationError(
                    f"Source and destination are the same file: {item.entry.relative_path}"
                )
            overwrite = item.conflict_action is ConflictPolicy.OVERWRITE
            mode = "wb" if overwrite else "xb"
            with open(item.destination, mode):
                pass
            item.status = FileStatus.COMPLETED
            report.empty_files_created += 1
        except FileExistsError:
            item.status = FileStatus.SKIPPED
            report.skipped.append(str(item.entry.relative_path))
        except (OSError, DestinationError) as exc:
            item.status = FileStatus.FAILED
            message = f"{item.entry.relative_path}: {exc}"
            logger.error("Prepare failed: %s", message)
            report.errors.append(message)

    if copy_assets:
        for asset in assets:
            if asset.kind is not FileKind.BINARY:
                continue
            try:
                target = safe_destination_path(dest_root, asset.relative_path)
                if target.is_symlink():
                    raise DestinationError(
                        f"Asset destination is a symbolic link: {asset.relative_path}"
                    )
                if target.exists() and asset_policy is not ConflictPolicy.OVERWRITE:
                    report.skipped.append(str(asset.relative_path))
                    continue
                if target.exists() and os.path.samefile(asset.absolute_path, target):
                    raise DestinationError(
                        f"Source and destination are the same asset: {asset.relative_path}"
                    )
                report.directories_created += _make_dirs(target.parent)
                shutil.copy2(asset.absolute_path, target)
                report.assets_copied += 1
            except (OSError, DestinationError) as exc:
                message = f"{asset.relative_path}: {exc}"
                logger.error("Asset copy failed: %s", message)
                report.errors.append(message)

    logger.info(
        "Destination prepared: %d dirs, %d empty files, %d assets, %d skipped, %d errors",
        report.directories_created, report.empty_files_created, report.assets_copied,
        len(report.skipped), len(report.errors),
    )
    return report
