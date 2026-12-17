from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from core.file_manager import (
    DestinationError,
    apply_conflict_policy,
    build_queue,
    prepare_destination,
    safe_destination_path,
    validate_directories,
)
from core.models import ConflictPolicy, FileKind, FileStatus, ScanEntry
from core.scanner import scan_project
from tests.test_scanner import make_sample_project


def tree_hash(root: Path) -> str:
    digest = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        digest.update(str(p.relative_to(root)).encode())
        if p.is_file():
            digest.update(p.read_bytes())
    return digest.hexdigest()


def test_validation_accepts_separate_folders(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    res = validate_directories(src, tmp_path / "dest" / "new")
    assert res.ok, res.errors


def test_validation_rejects_missing_source(tmp_path):
    res = validate_directories(tmp_path / "nope", tmp_path / "dest")
    assert not res.ok


def test_validation_rejects_empty_inputs():
    res = validate_directories("", "")
    assert len(res.errors) == 2


def test_validation_rejects_same_folder(tmp_path):
    res = validate_directories(tmp_path, tmp_path)
    assert any("same" in e for e in res.errors)


def test_validation_rejects_destination_inside_source(tmp_path):
    res = validate_directories(tmp_path, tmp_path / "out")
    assert any("inside the source" in e for e in res.errors)


def test_validation_rejects_source_inside_destination(tmp_path):
    src = tmp_path / "dest" / "src"
    src.mkdir(parents=True)
    res = validate_directories(src, tmp_path / "dest")
    assert any("inside the destination" in e for e in res.errors)


def test_validation_does_not_confuse_prefix_names(tmp_path):
    (tmp_path / "proj").mkdir()
    (tmp_path / "proj_copy").mkdir()
    assert validate_directories(tmp_path / "proj", tmp_path / "proj_copy").ok


def test_validation_rejects_destination_that_is_a_file(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    f = tmp_path / "f"
    f.write_text("x")
    assert not validate_directories(src, f).ok


def test_validation_warns_on_non_empty_destination(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    dst = tmp_path / "dst"
    dst.mkdir()
    (dst / "a.txt").write_text("x")
    res = validate_directories(src, dst)
    assert res.ok and res.warnings


def test_safe_destination_path_blocks_escape(tmp_path):
    assert safe_destination_path(tmp_path, Path("a/b.py")) == tmp_path / "a" / "b.py"
    with pytest.raises(DestinationError):
        safe_destination_path(tmp_path, Path("../evil.py"))
    with pytest.raises(DestinationError):
        safe_destination_path(tmp_path, Path("a/../../evil.py"))
    with pytest.raises(DestinationError):
        safe_destination_path(tmp_path, (tmp_path / "abs.py").resolve())


def test_build_queue_rejects_binary_entries(tmp_path):
    src = make_sample_project(tmp_path / "p")
    binary = next(e for e in scan_project(src).entries if e.kind is FileKind.BINARY)
    with pytest.raises(ValueError):
        build_queue([binary], tmp_path / "d")


def test_conflicts_detected_and_skip_policy(tmp_path):
    src = make_sample_project(tmp_path / "p")
    dst = tmp_path / "d"
    (dst / "src").mkdir(parents=True)
    (dst / "src" / "app.py").write_text("existing")
    entries = scan_project(src).selectable
    queue = build_queue(entries, dst)
    conflicts = [i for i in queue if i.conflict]
    assert [i.entry.relative_path.as_posix() for i in conflicts] == ["src/app.py"]

    apply_conflict_policy(queue, ConflictPolicy.SKIP)
    assert conflicts[0].status is FileStatus.SKIPPED
    prepare_destination(queue, dst)
    assert (dst / "src" / "app.py").read_text() == "existing"


def test_overwrite_policy_is_recorded(tmp_path):
    src = make_sample_project(tmp_path / "p")
    dst = tmp_path / "d"
    dst.mkdir()
    (dst / "main.py").write_text("old")
    queue = build_queue(scan_project(src).selectable, dst)
    apply_conflict_policy(queue, ConflictPolicy.OVERWRITE)
    item = next(i for i in queue if i.conflict)
    assert item.conflict_action is ConflictPolicy.OVERWRITE
    assert item.status is FileStatus.PENDING


def test_prepare_recreates_structure_and_leaves_text_untyped(tmp_path):
    src = make_sample_project(tmp_path / "p")
    dst = tmp_path / "d"
    queue = build_queue(scan_project(src).selectable, dst)
    report = prepare_destination(queue, dst)
    assert (dst / "src").is_dir() and (dst / "setup").is_dir()
    # Phase 1 never writes text content; those files are typed later.
    assert not (dst / "main.py").exists()
    assert report.errors == []
    assert all(i.status is FileStatus.PENDING for i in queue)


def test_prepare_creates_empty_files_without_overwriting(tmp_path):
    src = tmp_path / "p"
    src.mkdir()
    (src / "empty.py").write_bytes(b"")
    (src / "other.py").write_bytes(b"")
    dst = tmp_path / "d"
    dst.mkdir()
    (dst / "other.py").write_text("keep me")
    queue = build_queue(scan_project(src).selectable, dst)
    apply_conflict_policy(queue, ConflictPolicy.SKIP)
    report = prepare_destination(queue, dst)
    assert (dst / "empty.py").read_bytes() == b""
    assert (dst / "other.py").read_text() == "keep me"
    assert report.empty_files_created == 1
    assert report.skipped == ["other.py"]


def test_asset_copy_is_off_by_default_and_preserves_paths(tmp_path):
    src = make_sample_project(tmp_path / "p")
    result = scan_project(src)
    dst = tmp_path / "d"
    queue = build_queue(result.selectable, dst)

    report = prepare_destination(queue, dst, assets=result.of_kind(FileKind.BINARY))
    assert report.assets_copied == 0
    assert not (dst / "assets" / "logo.png").exists()

    report = prepare_destination(
        queue, dst, assets=result.of_kind(FileKind.BINARY), copy_assets=True
    )
    assert report.assets_copied == 1
    assert (dst / "assets" / "logo.png").read_bytes() == (src / "assets" / "logo.png").read_bytes()


def test_asset_copy_does_not_overwrite_by_default(tmp_path):
    src = make_sample_project(tmp_path / "p")
    result = scan_project(src)
    dst = tmp_path / "d"
    (dst / "assets").mkdir(parents=True)
    (dst / "assets" / "logo.png").write_bytes(b"mine")
    prepare_destination([], dst, assets=result.of_kind(FileKind.BINARY), copy_assets=True)
    assert (dst / "assets" / "logo.png").read_bytes() == b"mine"


def test_prepare_never_modifies_source(tmp_path):
    src = make_sample_project(tmp_path / "p")
    before = tree_hash(src)
    result = scan_project(src)
    dst = tmp_path / "d"
    queue = build_queue(result.selectable, dst)
    prepare_destination(queue, dst, assets=result.of_kind(FileKind.BINARY), copy_assets=True)
    assert tree_hash(src) == before


def test_manually_built_entry_with_traversal_is_rejected(tmp_path):
    bad = ScanEntry(Path("../x.py"), tmp_path / "x.py", 1, FileKind.TEXT)
    with pytest.raises(DestinationError):
        build_queue([bad], tmp_path / "d")


def test_validation_reports_destination_permission_failure(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    monkeypatch.setattr("core.file_manager.os.access", lambda path, mode: False)

    result = validate_directories(source, tmp_path / "new" / "destination")

    assert not result.ok
    assert any("write permission" in error for error in result.errors)


def test_prepare_reports_file_permission_failure(tmp_path, monkeypatch):
    import builtins

    source = tmp_path / "source.py"
    source.write_bytes(b"")
    destination = tmp_path / "out"
    destination.mkdir()
    item = build_queue(scan_project(tmp_path).selectable, destination)[0]
    original_open = builtins.open

    def fail_target(path, *args, **kwargs):
        if Path(path) == item.destination:
            raise PermissionError("access denied")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fail_target)
    report = prepare_destination([item], destination)

    assert item.status is FileStatus.FAILED
    assert report.errors and "access denied" in report.errors[0]


def test_queue_rejects_destination_hardlinked_to_source(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    source_file = source / "main.py"
    source_file.write_text("source", encoding="utf-8")
    destination = tmp_path / "destination"
    destination.mkdir()
    target = destination / "main.py"
    try:
        target.hardlink_to(source_file)
    except OSError:
        pytest.skip("hard links are unavailable")

    with pytest.raises(DestinationError, match="same file"):
        build_queue(scan_project(source).selectable, destination)
    assert source_file.read_text(encoding="utf-8") == "source"


def test_prepare_rejects_symlink_destination_on_empty_overwrite(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / "empty.py").write_bytes(b"")
    destination = tmp_path / "destination"
    destination.mkdir()
    target = destination / "empty.py"
    target.write_text("existing", encoding="utf-8")

    item = build_queue(scan_project(source).selectable, destination)[0]
    apply_conflict_policy([item], ConflictPolicy.OVERWRITE)

    original_is_symlink = Path.is_symlink
    monkeypatch.setattr(
        Path,
        "is_symlink",
        lambda self: True if self == target else original_is_symlink(self),
    )

    report = prepare_destination([item], destination)
    assert item.status is FileStatus.FAILED
    assert any("symbolic link" in err for err in report.errors)
    assert target.read_text(encoding="utf-8") == "existing"
