from __future__ import annotations

import os
import hashlib
from pathlib import Path

import pytest

from core.formatting import format_duration, format_size
from core.models import FileKind
from core.scanner import (
    SUPPORTED_EXTENSIONS,
    decode_bytes,
    detect_line_ending,
    estimate_typing_seconds,
    normalize_extensions,
    scan_project,
)

PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"


def make_sample_project(root: Path) -> Path:
    (root / "src").mkdir(parents=True)
    (root / "assets").mkdir()
    (root / "setup").mkdir()
    (root / "main.py").write_text("print('hi')\n", encoding="utf-8", newline="")
    (root / "README.md").write_text("# Test\n", encoding="utf-8")
    (root / "requirements.txt").write_text("pytest\n", encoding="utf-8")
    (root / "src" / "app.py").write_text("import os\n", encoding="utf-8")
    (root / "src" / "config.py").write_text("X = 1\n", encoding="utf-8")
    (root / "src" / "utils.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    (root / "assets" / "logo.png").write_bytes(PNG_BYTES)
    (root / "setup" / "setup.bat").write_text("@echo off\r\n", encoding="utf-8", newline="")
    return root


def by_path(result):
    return {e.relative_path.as_posix(): e for e in result.entries}


def test_scans_example_project(tmp_path):
    root = make_sample_project(tmp_path / "TestProject")
    result = scan_project(root)
    entries = by_path(result)

    assert set(entries) == {
        "main.py", "README.md", "requirements.txt",
        "src/app.py", "src/config.py", "src/utils.py",
        "assets/logo.png", "setup/setup.bat",
    }
    assert entries["main.py"].kind is FileKind.TEXT
    assert entries["main.py"].content_hash == hashlib.sha256(
        (root / "main.py").read_bytes()
    ).hexdigest()
    assert entries["src/utils.py"].kind is FileKind.TEXT
    assert entries["assets/logo.png"].kind is FileKind.BINARY
    assert entries["setup/setup.bat"].line_ending == "CRLF"
    assert entries["main.py"].line_ending == "LF"
    assert not result.errors


def test_relative_paths_are_preserved_for_nested_dirs(tmp_path):
    deep = tmp_path / "a" / "b" / "c" / "d"
    deep.mkdir(parents=True)
    (deep / "x.py").write_text("x = 1\n")
    result = scan_project(tmp_path)
    assert [e.relative_path for e in result.entries] == [Path("a/b/c/d/x.py")]
    assert result.entries[0].absolute_path == deep / "x.py"


def test_empty_file_detected(tmp_path):
    (tmp_path / "empty.py").write_bytes(b"")
    (tmp_path / "empty.unknown").write_bytes(b"")
    entries = by_path(scan_project(tmp_path))
    assert entries["empty.py"].kind is FileKind.EMPTY
    assert entries["empty.py"].is_selectable
    assert entries["empty.unknown"].kind is FileKind.UNSUPPORTED


def test_excluded_dirs_are_pruned_case_insensitively(tmp_path):
    (tmp_path / "node_modules" / "pkg").mkdir(parents=True)
    (tmp_path / "node_modules" / "pkg" / "index.js").write_text("x")
    (tmp_path / "__PyCache__").mkdir()
    (tmp_path / "__PyCache__" / "a.py").write_text("x")
    (tmp_path / "keep.py").write_text("x")
    result = scan_project(tmp_path)
    assert [e.relative_path.as_posix() for e in result.entries] == ["keep.py"]
    assert {p.as_posix() for p in result.excluded_dirs} == {"node_modules", "__PyCache__"}


def test_custom_excluded_dirs_replace_defaults(tmp_path):
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "a.js").write_text("x")
    (tmp_path / "skipme").mkdir()
    (tmp_path / "skipme" / "b.py").write_text("x")
    result = scan_project(tmp_path, excluded_dirs=["skipme"])
    assert {e.relative_path.as_posix() for e in result.entries} == {"node_modules/a.js"}


def test_unsupported_text_extension_is_not_selectable(tmp_path):
    (tmp_path / "notes.xyz").write_text("plain text")
    entry = scan_project(tmp_path).entries[0]
    assert entry.kind is FileKind.UNSUPPORTED
    assert not entry.is_selectable


def test_custom_extension_makes_file_supported(tmp_path):
    (tmp_path / "notes.xyz").write_text("plain text")
    result = scan_project(tmp_path, extensions=SUPPORTED_EXTENSIONS | {"xyz"})
    assert result.entries[0].kind is FileKind.TEXT


def test_binary_with_supported_extension_is_binary(tmp_path):
    (tmp_path / "fake.py").write_bytes(PNG_BYTES)
    assert scan_project(tmp_path).entries[0].kind is FileKind.BINARY


def test_unicode_and_special_symbols(tmp_path):
    text = "名前 = 'héllo wörld'  # emoji \U0001F600\nx = {'a': [1, 2]} @ \\ ~ ^ | `\n"
    (tmp_path / "u.py").write_text(text, encoding="utf-8")
    entry = scan_project(tmp_path).entries[0]
    assert entry.kind is FileKind.TEXT
    assert entry.encoding == "utf-8"
    assert entry.char_count == len(text)


@pytest.mark.parametrize(
    ("raw", "encoding"),
    [
        ("a = 1\n".encode("utf-8-sig"), "utf-8-sig"),
        ("a = 1\n".encode("utf-16"), "utf-16"),
        (b"caf\xe9 = 1\n", "cp1252"),
    ],
)
def test_encoding_detection(tmp_path, raw, encoding):
    (tmp_path / "e.py").write_bytes(raw)
    entry = scan_project(tmp_path).entries[0]
    assert entry.kind is FileKind.TEXT
    assert entry.encoding == encoding


def test_line_ending_detection():
    assert detect_line_ending("a\nb\n") == "LF"
    assert detect_line_ending("a\r\nb\r\n") == "CRLF"
    assert detect_line_ending("a\rb\r") == "CR"
    assert detect_line_ending("a\r\nb\n") == "mixed"
    assert detect_line_ending("abc") == "none"


def test_char_count_treats_crlf_as_one_newline(tmp_path):
    (tmp_path / "w.py").write_bytes(b"a\r\nb\r\n")
    assert scan_project(tmp_path).entries[0].char_count == 4


def test_large_file_is_scanned_without_hanging(tmp_path):
    big = tmp_path / "big.py"
    line = "value = 123456789  # padding padding padding\n"
    big.write_text(line * 100_000, encoding="utf-8")  # about 4.5 MB
    entry = scan_project(tmp_path).entries[0]
    assert entry.kind is FileKind.TEXT
    assert entry.size > 4_000_000
    assert entry.char_count == len(line) * 100_000


def test_oversized_file_uses_estimate(tmp_path, monkeypatch):
    import core.scanner as scanner

    monkeypatch.setattr(scanner, "MAX_FULL_ANALYSIS_BYTES", 1000)
    (tmp_path / "big.py").write_text("x = 1\n" * 1000, encoding="utf-8")
    entry = scan_project(tmp_path).entries[0]
    assert entry.kind is FileKind.TEXT
    assert entry.line_ending == "unknown"
    assert "estimated" in entry.note


def test_partial_decode_tolerates_cut_multibyte_character():
    data = ("é" * 10).encode("utf-8")[:-1]
    assert decode_bytes(data, partial=True) is not None
    # The same truncated data is not valid UTF-8 when it is the whole file;
    # it falls back to cp1252 rather than being dropped.
    assert decode_bytes(data, partial=False)[0] == "cp1252"


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlinks unavailable")
def test_symlinks_are_skipped(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (real / "a.py").write_text("x")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.py").write_text("x")
    project = tmp_path / "project"
    project.mkdir()
    try:
        (project / "link_dir").symlink_to(outside, target_is_directory=True)
        (project / "link_file.py").symlink_to(real / "a.py")
    except OSError:
        pytest.skip("cannot create symlinks here")
    result = scan_project(project)
    assert result.entries == []
    assert {p.name for p in result.skipped_links} == {"link_dir", "link_file.py"}


def test_cancel_stops_scan(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "x.py").write_text("x")
    result = scan_project(tmp_path, cancel=lambda: True)
    assert result.cancelled
    assert result.entries == []


def test_scan_rejects_non_directory(tmp_path):
    f = tmp_path / "f.txt"
    f.write_text("x")
    with pytest.raises(NotADirectoryError):
        scan_project(f)


def test_scan_never_modifies_source(tmp_path):
    root = make_sample_project(tmp_path / "p")
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}
    scan_project(root)
    after = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}
    assert before == after


def test_normalize_extensions():
    assert normalize_extensions(["PY", " .Js ", "", "."]) == {".py", ".js"}


def test_estimate_typing_seconds():
    assert estimate_typing_seconds(150, 30) == pytest.approx(60.0)
    assert estimate_typing_seconds(0, 30) == 0
    with pytest.raises(ValueError):
        estimate_typing_seconds(10, 0)


def test_formatting_helpers():
    assert format_size(512) == "512 B"
    assert format_size(2048) == "2.0 KB"
    assert format_duration(0.2) == "< 1 s"
    assert format_duration(75) == "1 min 15 s"
    assert format_duration(3725) == "1 h 02 min"
