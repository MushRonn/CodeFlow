"""Tests for physical keyboard association, IDE navigation, and multi-file workflow."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from core.editor_bridge import EditorState
from core.keyboard_monitor import (
    KeyboardConnectionState,
    KeyboardDevice,
    KeyboardMonitor,
    classify_connection_mode,
    enumerate_physical_keyboards,
    matches_enrolled_device,
)
from core.models import FileStatus, QueueItem
from core.navigation import (
    AutomationState,
    extract_referenced_paths,
    select_related_files,
)
from core.scanner import scan_project
from core.settings import Settings
from core.typing_engine import TypingMode
from core.vscode import VSCodeController
from database.sessions import SessionStore
from ui.workers import TypingWorker


# ----- Keyboard association tests -----------------------------------------


def test_classify_connection_modes():
    usb_mode, _ = classify_connection_mode(
        "HID\\VID_046D&PID_C33F\\7&1234", ("HID\\VID_046D&PID_C33F",), "HID"
    )
    assert "USB" in usb_mode

    bt_mode, _ = classify_connection_mode(
        "BTHENUM\\{00001124-0000-1000-8000-00805F9B34FB}_VID&0002046D",
        ("BTHENUM\\DEV_1234",),
        "BTHENUM",
    )
    assert bt_mode == "Bluetooth"

    rf_mode, rf_note = classify_connection_mode(
        "HID\\VID_046D&PID_C548\\7&9999",
        ("HID\\VID_046D&PID_C548",),
        "HID",
        "Logitech Lightspeed Receiver",
    )
    assert rf_mode == "2.4 GHz Receiver"
    assert "receiver" in rf_note.lower()


def test_multi_mode_enrollment_matches_usb_bt_and_receiver():
    usb = KeyboardDevice("HID\\VID_1234&PID_0001\\1", ("HID\\VID_1234&PID_0001",), "TriMode", "USB / Wireless Dongle")
    bt = KeyboardDevice("BTHENUM\\DEV_AABBCC\\1", ("BTHENUM\\DEV_AABBCC",), "TriMode BT", "Bluetooth")
    rf = KeyboardDevice("HID\\VID_1234&PID_0002\\2", ("HID\\VID_1234&PID_0002",), "TriMode Receiver", "2.4 GHz Receiver")
    other = KeyboardDevice("HID\\VID_9999&PID_9999\\1", ("HID\\VID_9999&PID_9999",), "Other", "USB / Wireless Dongle")

    enrolled = [usb, bt, rf]
    assert matches_enrolled_device(usb, enrolled)
    assert matches_enrolled_device(bt, enrolled)
    assert matches_enrolled_device(rf, enrolled)
    assert not matches_enrolled_device(other, enrolled)


def test_keyboard_monitor_states_connected_reconnecting_disconnected_inactivity_and_error():
    dev = KeyboardDevice("HID\\VID_1234&PID_0001\\1", ("HID\\VID_1234&PID_0001",), "MyKB", "USB / Wireless Dongle")
    present: list[KeyboardDevice] = [dev]
    should_fail = False

    def enum():
        if should_fail:
            raise OSError("SetupAPI failure")
        return list(present)

    mon = KeyboardMonitor(enumerator=enum, reconnect_grace_seconds=0.1)

    # Unknown when disabled or no enrolled devices
    assert mon.check_now().state is KeyboardConnectionState.UNKNOWN
    mon.configure(True, [])
    assert mon.check_now().state is KeyboardConnectionState.UNKNOWN

    # Connected at startup; inactivity does NOT cause disconnection
    mon.configure(True, [dev])
    assert mon.check_now().state is KeyboardConnectionState.CONNECTED
    assert mon.is_ready_for_typing() is True
    # Repeated checks with no user keystrokes remain CONNECTED
    assert mon.check_now().state is KeyboardConnectionState.CONNECTED

    # Brief interruption enters RECONNECTING, then DISCONNECTED after grace
    present.clear()
    assert mon.check_now().state is KeyboardConnectionState.RECONNECTING
    import time
    time.sleep(0.15)
    assert mon.check_now().state is KeyboardConnectionState.DISCONNECTED
    assert mon.is_ready_for_typing() is False

    # Reconnection returns to CONNECTED
    present.append(dev)
    assert mon.check_now().state is KeyboardConnectionState.CONNECTED

    # Device enumeration error enters DEVICE_ERROR
    should_fail = True
    assert mon.check_now().state is KeyboardConnectionState.DEVICE_ERROR


def test_live_windows_keyboard_enumeration_runs():
    if os.name != "nt":
        pytest.skip("Windows-only HID enumeration")
    devices = enumerate_physical_keyboards()
    assert isinstance(devices, list)


# ----- Navigation & Multi-file workflow tests -----------------------------


class FakeMultiFileKeyboard:
    def __init__(self) -> None:
        self.destination: Path | None = None
        self.buffers: dict[Path, str] = {}
        self.active_editor: Path | None = None
        self.cursors: dict[Path, tuple[int, int]] = {}
        self.top_lines: dict[Path, int] = {}
        self.line_ending = "\n"

    def is_target_active(self, destination: Path) -> bool:
        return self.destination is not None and destination == self.destination

    def bind_target(self, destination: Path) -> bool:
        return self.is_target_active(destination)

    def focus_editor(self, destination: Path) -> None:
        return None

    def type_character(self, character: str) -> None:
        assert self.active_editor is not None
        cur = self.buffers.get(self.active_editor, "")
        self.buffers[self.active_editor] = cur + (
            self.line_ending if character == "\n" else character
        )

    def press_shortcut(self, shortcut: str) -> None:
        assert self.active_editor is not None
        if shortcut == "A":
            self.buffers[self.active_editor] = ""
        elif shortcut == "S":
            self.active_editor.write_text(
                self.buffers[self.active_editor], encoding="utf-8", newline=""
            )


def _setup_multi_file_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    files: dict[str, str],
    settings: Settings,
    keyboard_monitor: KeyboardMonitor | None = None,
    on_char_hook=None,
    on_inspect_hook=None,
    on_open_hook=None,
):
    monkeypatch.setattr(
        "core.vscode.TYPING_WORKSPACE_ROOT", tmp_path / "typing-workspaces"
    )
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    for rel, content in files.items():
        p = src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8", newline="")

    scan = scan_project(src)
    by_rel = {e.relative_path.as_posix(): e for e in scan.selectable}
    ordered = [by_rel[k] for k in files if k in by_rel]
    queue = [QueueItem(entry=e, destination=dst / e.relative_path) for e in ordered]
    store = SessionStore(tmp_path / "sessions.sqlite3")
    sid = store.create_session(src, dst, queue)
    kb = FakeMultiFileKeyboard()
    if on_char_hook is not None:
        orig_type = kb.type_character

        def wrapped_type(ch: str) -> None:
            orig_type(ch)
            on_char_hook(kb)

        kb.type_character = wrapped_type  # type: ignore[method-assign]

    def fake_open_destination(self: VSCodeController, destination: Path, cancelled=None, workspace_file=None) -> Path:
        kb.destination = destination
        kb.active_editor = destination
        kb.line_ending = self._typing_line_ending
        kb.buffers[destination] = destination.read_text(encoding="utf-8")
        return destination

    def fake_open_and_restore(self: VSCodeController, destination: Path, line=None, character=None, top_line=None, cancelled=None) -> None:
        kb.destination = destination
        kb.active_editor = destination
        if destination not in kb.buffers and destination.exists():
            kb.buffers[destination] = destination.read_text(encoding="utf-8")
        if line is not None and character is not None:
            kb.cursors[destination] = (line, character)
        if top_line is not None:
            kb.top_lines[destination] = top_line
        if on_open_hook is not None:
            on_open_hook(destination, line, character, top_line)
        if on_inspect_hook is not None:
            on_inspect_hook(destination)

    def fake_get_state(self: VSCodeController, cancelled=None):
        if kb.active_editor is None:
            return None
        txt = kb.buffers.get(kb.active_editor, "")
        return EditorState(
            path=str(kb.active_editor),
            text=txt,
            cursor_offset=len(txt.encode("utf-16-le")) // 2,
            top_line=kb.top_lines.get(kb.active_editor, 0),
        )

    def fake_verify(self: VSCodeController, destination: Path, expected_text: str, cancelled=None) -> None:
        assert kb.active_editor == destination
        editor_text = (
            expected_text.replace("\n", "\r\n")
            if self._typing_line_ending == "\r\n"
            else expected_text
        )
        assert kb.buffers.get(destination, "") == editor_text

    monkeypatch.setattr(VSCodeController, "open_destination", fake_open_destination)
    monkeypatch.setattr(VSCodeController, "open_and_restore_editor", fake_open_and_restore)
    monkeypatch.setattr(VSCodeController, "get_editor_state", fake_get_state)
    monkeypatch.setattr(VSCodeController, "verify_editor_document", fake_verify)

    worker = TypingWorker(
        queue,
        settings,
        sid,
        store,
        src,
        dst,
        kb,
        keyboard_monitor=keyboard_monitor,
    )
    worker.destination_requested.connect(lambda _p: worker.answer_destination("type"))
    states: list[tuple[str, str]] = []
    worker.activity_changed.connect(lambda s, d: states.append((s, d)))
    results: list[tuple[bool, str]] = []
    worker.finished.connect(lambda ok, msg: results.append((ok, msg)))
    return worker, queue, dst, kb, states, results


def test_select_related_files_prefers_imports_and_siblings(tmp_path):
    dst = tmp_path / "dst"
    (dst / "css").mkdir(parents=True)
    (dst / "js").mkdir(parents=True)
    (dst / "css" / "style.css").write_text("body{}", encoding="utf-8")
    (dst / "js" / "app.js").write_text("console.log(1);", encoding="utf-8")
    (dst / "index.html").write_text("", encoding="utf-8")

    src = tmp_path / "src"
    (src / "css").mkdir(parents=True)
    (src / "js").mkdir(parents=True)
    (src / "css" / "style.css").write_text("body{}", encoding="utf-8")
    (src / "js" / "app.js").write_text("console.log(1);", encoding="utf-8")
    html = '<link rel="stylesheet" href="css/style.css"><script src="js/app.js"></script>'
    (src / "index.html").write_text(html, encoding="utf-8")

    scan = scan_project(src)
    queue = [
        QueueItem(entry=e, destination=dst / e.relative_path)
        for e in scan.selectable
    ]
    idx_item = next(i for i in queue if i.entry.relative_path.as_posix() == "index.html")

    refs = extract_referenced_paths(html, "index.html")
    assert refs == ["css/style.css", "js/app.js"]

    related = select_related_files(idx_item, html, queue, max_files=2, related_only=True)
    assert related == [dst / "css" / "style.css", dst / "js" / "app.js"]


def test_disconnect_during_inspection_restores_destination_and_completes(
    tmp_path, monkeypatch
):
    dev = KeyboardDevice(
        "HID\\VID_1234&PID_0001\\1",
        ("HID\\VID_1234&PID_0001",),
        "TriMode",
        "USB / Wireless Dongle",
    )
    present: list[KeyboardDevice] = [dev]
    mon = KeyboardMonitor(enumerator=lambda: list(present), reconnect_grace_seconds=0.05)
    mon.configure(True, [dev])

    files = {
        "css/style.css": "body { color: #fff; }\n",
        "index.html": (
            "<!DOCTYPE html>\n"
            '<link rel="stylesheet" href="css/style.css">\n'
            "<div>hello</div>\n"
        ),
    }
    settings = Settings(
        estimate_wpm=150,
        typing_mode=TypingMode.INSTANT.value,
        keyboard_association_enabled=True,
        enrolled_keyboards=[dev.to_dict()],
        inspection_enabled=True,
        inspection_min_chars=20,
        inspection_max_chars=20,
        inspection_file_count=1,
        inspection_duration_sec=0.05,
        inspection_related_only=True,
    )

    disconnected = False
    inspected: list[str] = []

    def on_inspect(dest: Path) -> None:
        nonlocal disconnected
        inspected.append(dest.name)
        # Drop the keyboard while a related file is the active editor.
        if not disconnected and dest.name == "style.css":
            disconnected = True
            present.clear()
            import threading

            threading.Timer(0.15, lambda: present.append(dev)).start()

    worker, queue, dst, kb, states, results = _setup_multi_file_worker(
        tmp_path,
        monkeypatch,
        files,
        settings,
        keyboard_monitor=mon,
        on_inspect_hook=on_inspect,
    )
    worker.run()

    assert results == [(True, "completed")]
    for rel, expected in files.items():
        assert (dst / rel).read_text(encoding="utf-8", newline="") == expected
    assert all(item.status is FileStatus.COMPLETED for item in queue)
    assert "style.css" in inspected
    state_names = [state for state, _ in states]
    assert AutomationState.PAUSED_DISCONNECTED.value in state_names
    assert AutomationState.RETURNING_TO_ORIGINAL.value in state_names


def test_multi_file_queue_with_inspection_and_keyboard_reconnect(tmp_path, monkeypatch):
    dev = KeyboardDevice("HID\\VID_1234&PID_0001\\1", ("HID\\VID_1234&PID_0001",), "TriMode", "USB / Wireless Dongle")
    present: list[KeyboardDevice] = [dev]
    mon = KeyboardMonitor(enumerator=lambda: list(present), reconnect_grace_seconds=0.05)
    mon.configure(True, [dev])

    files = {
        "css/style.css": "body { color: #fff; }\n",
        "js/app.js": "const ok = true;\n",
        "index.html": (
            "<!DOCTYPE html>\n"
            '<html lang="en">\n'
            '<head><link rel="stylesheet" href="css/style.css"></head>\n'
            '<body><script src="js/app.js"></script></body>\n'
            "</html>\n"
        ),
    }

    settings = Settings(
        estimate_wpm=150,
        typing_mode=TypingMode.INSTANT.value,
        keyboard_association_enabled=True,
        enrolled_keyboards=[dev.to_dict()],
        inspection_enabled=True,
        inspection_min_chars=35,
        inspection_max_chars=40,
        inspection_file_count=2,
        inspection_duration_sec=0.05,
        inspection_related_only=True,
    )

    disconnected_once = False

    def on_char(kb: FakeMultiFileKeyboard) -> None:
        nonlocal disconnected_once
        if (
            not disconnected_once
            and kb.active_editor is not None
            and kb.active_editor.name == "index.html"
            and len(kb.buffers[kb.active_editor]) == 50
        ):
            disconnected_once = True
            present.clear()
            import threading
            threading.Timer(0.15, lambda: present.append(dev)).start()

    inspected_files: list[str] = []

    def on_inspect(dest: Path) -> None:
        inspected_files.append(dest.name)

    worker, queue, dst, kb, states, results = _setup_multi_file_worker(
        tmp_path,
        monkeypatch,
        files,
        settings,
        keyboard_monitor=mon,
        on_char_hook=on_char,
        on_inspect_hook=on_inspect,
    )
    worker.run()

    assert results == [(True, "completed")]
    for rel, expected in files.items():
        assert (dst / rel).read_text(encoding="utf-8", newline="") == expected
    assert all(item.status is FileStatus.COMPLETED for item in queue)

    state_names = [s for s, _ in states]
    assert AutomationState.PAUSED_DISCONNECTED.value in state_names
    assert AutomationState.INSPECTING_FILE.value in state_names
    assert AutomationState.RETURNING_TO_ORIGINAL.value in state_names
    assert AutomationState.READY.value in state_names
    assert AutomationState.PREPARING_NEXT_FILE.value in state_names
    assert AutomationState.COMPLETED.value in state_names
    assert "style.css" in inspected_files
    assert "app.js" in inspected_files
    assert "index.html" in inspected_files


def test_inspection_restores_typing_offset_and_leaves_inspected_files_unchanged(
    tmp_path, monkeypatch
):
    files = {
        "css/style.css": "body { color: #fff; }\n",
        "index.html": (
            '<link rel="stylesheet" href="css/style.css">\n'
            "<p>tail</p>\n"
        ),
    }
    settings = Settings(
        estimate_wpm=150,
        typing_mode=TypingMode.INSTANT.value,
        inspection_enabled=True,
        inspection_min_chars=20,
        inspection_max_chars=20,
        inspection_file_count=1,
        inspection_duration_sec=0.01,
        inspection_related_only=True,
    )
    open_calls: list[tuple[str, int | None, int | None, int | None]] = []
    inspected_snapshots: dict[str, str] = {}

    def on_open(dest: Path, line, character, top_line) -> None:
        open_calls.append((dest.name, line, character, top_line))

    def on_inspect(dest: Path) -> None:
        if dest.name == "style.css":
            inspected_snapshots[dest.name] = (tmp_path / "dst" / "css" / "style.css").read_text(
                encoding="utf-8"
            )

    worker, queue, dst, kb, states, results = _setup_multi_file_worker(
        tmp_path,
        monkeypatch,
        files,
        settings,
        on_inspect_hook=on_inspect,
        on_open_hook=on_open,
    )
    worker.run()

    assert results == [(True, "completed")]
    for rel, expected in files.items():
        assert (dst / rel).read_text(encoding="utf-8", newline="") == expected
    assert inspected_snapshots == {"style.css": files["css/style.css"]}
    returns = [call for call in open_calls if call[0] == "index.html"]
    assert returns
    prefix = files["index.html"][:40]
    expected_line = prefix.count("\n")
    expected_character = 40 - prefix.rfind("\n") - 1
    assert returns[-1][1:] == (expected_line, expected_character, 0)
    assert kb.cursors[dst / "index.html"] == (expected_line, expected_character)


@pytest.mark.parametrize("mouse_enabled", [True, False])
def test_inspection_mouse_navigation_can_be_disabled(
    tmp_path, monkeypatch, mouse_enabled
):
    moves: list[int] = []
    monkeypatch.setattr(
        "ui.workers.move_mouse_to_explorer",
        lambda hwnd, stop_check=None: moves.append(1) or True,
    )
    files = {
        "css/style.css": "body {}\n",
        "index.html": (
            '<link rel="stylesheet" href="css/style.css">\n'
            "<p>tail</p>\n"
        ),
    }
    settings = Settings(
        estimate_wpm=150,
        typing_mode=TypingMode.INSTANT.value,
        inspection_enabled=True,
        inspection_min_chars=20,
        inspection_max_chars=20,
        inspection_file_count=1,
        inspection_duration_sec=0.01,
        inspection_related_only=True,
        inspection_mouse_navigation=mouse_enabled,
    )
    worker, queue, dst, kb, states, results = _setup_multi_file_worker(
        tmp_path, monkeypatch, files, settings
    )
    worker.run()

    assert results == [(True, "completed")]
    assert bool(moves) is mouse_enabled
