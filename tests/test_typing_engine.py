from __future__ import annotations

import ctypes
import os
import threading
import time
from pathlib import Path

import pytest

from core.typing_engine import (
    FocusLostError,
    TypingEngine,
    TypingError,
    TypingMode,
    WindowsKeyboard,
    _make_input_type,
    _title_matches_destination,
)


class FakeKeyboard:
    def __init__(self) -> None:
        self.active = True
        self.characters: list[str] = []
        self.shortcuts: list[str] = []
        self.editor_focuses = 0

    def is_target_active(self, destination: Path) -> bool:
        return self.active

    def bind_target(self, destination: Path) -> bool:
        return self.active

    def focus_editor(self, destination: Path) -> None:
        self.editor_focuses += 1

    def type_character(self, character: str) -> None:
        self.characters.append(character)

    def press_shortcut(self, shortcut: str) -> None:
        self.shortcuts.append(shortcut)


def test_instant_mode_emits_keyboard_characters_and_progress(tmp_path):
    keyboard = FakeKeyboard()
    progress = []
    engine = TypingEngine(keyboard, mode=TypingMode.INSTANT, progress=progress.append)
    target = tmp_path / "main.py"

    result = engine.type_text("a\tb\r\né😀", target)

    assert keyboard.characters == ["a", "\t", "b", "\n", "é", "😀"]
    assert keyboard.editor_focuses == 1
    assert keyboard.shortcuts == ["A"]
    assert (result.typed, result.total) == (6, 6)
    assert [item.typed for item in progress] == [1, 2, 3, 4, 5, 6]


def test_document_verifier_confirms_each_character_before_continuing(tmp_path):
    keyboard = FakeKeyboard()
    verified = []
    engine = TypingEngine(
        keyboard,
        mode=TypingMode.INSTANT,
        document_verifier=lambda destination, text, cancelled: verified.append(text),
    )

    engine.type_text("ab\n", tmp_path / "main.py")

    assert keyboard.characters == ["a", "b", "\n"]
    assert verified == ["a", "ab", "ab\n"]


def test_document_verification_failure_stops_before_next_character(tmp_path):
    keyboard = FakeKeyboard()

    def reject_second_character(destination, text, cancelled):
        if text == "ab":
            raise TypingError("VS Code did not receive the character.")

    engine = TypingEngine(
        keyboard,
        mode=TypingMode.INSTANT,
        document_verifier=reject_second_character,
    )

    with pytest.raises(TypingError, match="did not receive"):
        engine.type_text("abc", tmp_path / "main.py")

    assert keyboard.characters == ["a", "b"]


def test_focus_loss_stops_before_sending_more_input(tmp_path):
    keyboard = FakeKeyboard()
    engine = TypingEngine(keyboard, mode=TypingMode.INSTANT)
    target = tmp_path / "main.py"

    def lose_focus(progress):
        keyboard.active = False

    engine.progress = lose_focus
    with pytest.raises(FocusLostError, match="lost focus"):
        engine.type_text("ab", target)
    assert keyboard.characters == ["a"]


def test_pause_resume_and_stop_are_cooperative(tmp_path):
    keyboard = FakeKeyboard()
    engine = TypingEngine(keyboard, mode=TypingMode.INSTANT)
    engine.pause()
    outcome: list[BaseException] = []

    def run():
        try:
            engine.type_text("x", tmp_path / "main.py")
        except BaseException as exc:
            outcome.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    time.sleep(0.1)
    assert thread.is_alive()
    engine.resume()
    thread.join(timeout=2)
    assert not thread.is_alive()
    assert keyboard.characters == ["x"]
    assert outcome == []

    stopped = TypingEngine(FakeKeyboard(), mode=TypingMode.INSTANT)
    stopped.pause()
    stopped.stop()
    with pytest.raises(TypingError, match="stopped"):
        stopped.type_text("x", tmp_path / "main.py")


def test_pause_allows_focus_to_leave_until_resume(tmp_path):
    keyboard = FakeKeyboard()
    engine = TypingEngine(keyboard, mode=TypingMode.INSTANT)
    engine.pause()
    outcome: list[BaseException] = []

    def run():
        try:
            engine.type_text("x", tmp_path / "main.py")
        except BaseException as exc:
            outcome.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    time.sleep(0.05)
    keyboard.active = False
    time.sleep(0.1)
    assert thread.is_alive()
    assert outcome == []

    keyboard.active = True
    engine.resume()
    thread.join(timeout=2)

    assert not thread.is_alive()
    assert keyboard.characters == ["x"]
    assert outcome == []


def test_resume_with_focus_outside_vscode_still_stops(tmp_path):
    keyboard = FakeKeyboard()
    engine = TypingEngine(keyboard, mode=TypingMode.INSTANT)
    engine.pause()
    outcome: list[BaseException] = []

    def run():
        try:
            engine.type_text("x", tmp_path / "main.py")
        except BaseException as exc:
            outcome.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    time.sleep(0.05)
    keyboard.active = False
    engine.resume()
    thread.join(timeout=2)

    assert not thread.is_alive()
    assert keyboard.characters == []
    assert len(outcome) == 1
    assert isinstance(outcome[0], FocusLostError)


def test_focus_change_before_pause_click_does_not_fail_session(tmp_path):
    keyboard = FakeKeyboard()
    engine = TypingEngine(keyboard, mode=TypingMode.INSTANT)
    outcome: list[BaseException] = []

    def pause_after_focus_change(progress):
        if progress.typed == 1:
            keyboard.active = False
            threading.Timer(0.03, engine.pause).start()

    engine.progress = pause_after_focus_change

    def run():
        try:
            engine.type_text("ab", tmp_path / "main.py")
        except BaseException as exc:
            outcome.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    time.sleep(0.1)
    assert thread.is_alive()
    assert keyboard.characters == ["a"]

    keyboard.active = True
    engine.resume()
    thread.join(timeout=2)

    assert not thread.is_alive()
    assert keyboard.characters == ["a", "b"]
    assert outcome == []


def test_pause_during_document_verification_waits_for_resume(tmp_path):
    keyboard = FakeKeyboard()
    engine = TypingEngine(keyboard, mode=TypingMode.INSTANT)
    verification_paused = threading.Event()
    outcome: list[BaseException] = []

    def verify_document(destination, expected_text, cancelled=None):
        if expected_text == "a":
            keyboard.active = False
            engine.pause()
            verification_paused.set()

    engine.document_verifier = verify_document

    def run():
        try:
            engine.type_text("ab", tmp_path / "main.py")
        except BaseException as exc:
            outcome.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    assert verification_paused.wait(timeout=1)
    time.sleep(0.05)
    assert thread.is_alive()
    assert keyboard.characters == ["a"]
    assert outcome == []

    keyboard.active = True
    engine.resume()
    thread.join(timeout=2)

    assert not thread.is_alive()
    assert keyboard.characters == ["a", "b"]
    assert outcome == []


def test_typing_rejects_nonpositive_speed():
    with pytest.raises(ValueError, match="positive"):
        TypingEngine(FakeKeyboard(), wpm=0)


def test_balanced_mode_varies_around_configured_wpm(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "core.typing_engine.random.uniform",
        lambda low, high: (low + high) / 2,
    )
    engine = TypingEngine(FakeKeyboard(), wpm=60, mode=TypingMode.BALANCED)
    base = 12 / 60

    assert engine._delay("a") == pytest.approx(base)
    assert engine._delay(".") == pytest.approx(base * 1.15)
    assert TypingEngine(
        FakeKeyboard(), wpm=60, mode=TypingMode.INSTANT
    )._delay("a") == 0


def test_keyboard_injection_errors_are_not_suppressed(tmp_path):
    class BrokenKeyboard(FakeKeyboard):
        def type_character(self, character: str) -> None:
            raise OSError("SendInput denied")

    engine = TypingEngine(BrokenKeyboard(), mode=TypingMode.INSTANT)
    with pytest.raises(OSError, match="SendInput denied"):
        engine.type_text("x", tmp_path / "main.py")


def test_checkpoints_include_exact_normalized_prefix_and_resume_position(tmp_path):
    keyboard = FakeKeyboard()
    checkpoints = []
    engine = TypingEngine(
        keyboard,
        mode=TypingMode.INSTANT,
        checkpoint=checkpoints.append,
        checkpoint_interval=3,
    )

    result = engine.type_text("a\r\nb\tc", tmp_path / "main.py")

    assert [item.typed for item in checkpoints] == [1, 3]
    assert [item.text for item in checkpoints] == ["a", "a\nb"]
    assert result.typed == result.total == 5

    resumed_keyboard = FakeKeyboard()
    resumed = TypingEngine(resumed_keyboard, mode=TypingMode.INSTANT)
    resumed_result = resumed.type_text(
        "a\nb\tc", tmp_path / "main.py", replace_existing=False, resume_from=3
    )
    assert resumed_keyboard.shortcuts == ["END"]
    assert resumed_keyboard.characters == ["\t", "c"]
    assert resumed_result.typed == resumed_result.total == 5


def test_typing_has_no_fixed_45_minute_deadline(tmp_path, monkeypatch):
    keyboard = FakeKeyboard()
    engine = TypingEngine(keyboard, mode=TypingMode.INSTANT)
    clock = [0.0]

    def advance_clock():
        value = clock[0]
        clock[0] += 23 * 60
        return value

    monkeypatch.setattr("core.typing_engine.time.monotonic", advance_clock)
    result = engine.type_text("long", tmp_path / "main.py")

    assert keyboard.characters == list("long")
    assert result.elapsed_seconds > 45 * 60


def test_editor_group_is_focused_once_not_between_characters(tmp_path):
    keyboard = FakeKeyboard()
    engine = TypingEngine(keyboard, mode=TypingMode.INSTANT)

    engine.type_text("abcdefghij", tmp_path / "main.py")

    assert keyboard.editor_focuses == 1
    assert keyboard.characters == list("abcdefghij")


def test_character_submission_logs_index_line_and_column(tmp_path, caplog):
    keyboard = FakeKeyboard()
    engine = TypingEngine(keyboard, mode=TypingMode.INSTANT)

    with caplog.at_level("DEBUG", logger="core.typing_engine"):
        engine.type_text("a\nb", tmp_path / "main.py")

    assert "character 1/3 at line 1, column 1" in caplog.text
    assert "character 2/3 at line 1, column 2" in caplog.text
    assert "character 3/3 at line 2, column 1" in caplog.text
    assert "document receipt awaits save verification" in caplog.text


def test_title_match_requires_exact_absolute_destination_path(tmp_path):
    destination = tmp_path / "workspace" / "lab.py"
    title = f"{destination.resolve()} - CodeFlow - Visual Studio Code"

    assert _title_matches_destination(title, destination)
    assert not _title_matches_destination("lab.py - CodeFlow - Visual Studio Code", destination)
    assert not _title_matches_destination(
        str(tmp_path / "other" / "lab.py") + " - CodeFlow",
        destination,
    )


def test_shortcut_is_submitted_as_one_ordered_press_release_batch():
    class FakeUser32:
        def __init__(self):
            self.events = []

        def GetForegroundWindow(self):
            return 123

        def SendInput(self, count, events, size):
            self.events = [
                (event.ki.wVk, event.ki.dwFlags) for event in events
            ]
            return count

    keyboard = WindowsKeyboard.__new__(WindowsKeyboard)
    keyboard._input_type = _make_input_type()
    keyboard._user32 = FakeUser32()
    keyboard._target_hwnd = 123

    keyboard.press_shortcut("A")

    assert keyboard._user32.events == [
        (keyboard._VK_CONTROL, 0),
        (keyboard._VK_A, 0),
        (keyboard._VK_A, keyboard._KEYEVENTF_KEYUP),
        (keyboard._VK_CONTROL, keyboard._KEYEVENTF_KEYUP),
    ]


def test_unicode_character_press_and_release_are_one_batch():
    class FakeUser32:
        def __init__(self):
            self.batch_counts = []
            self.events = []

        def GetForegroundWindow(self):
            return 123

        def SendInput(self, count, events, size):
            self.batch_counts.append(count)
            self.events = [
                (event.ki.wScan, event.ki.dwFlags) for event in events
            ]
            return count

    keyboard = WindowsKeyboard.__new__(WindowsKeyboard)
    keyboard._input_type = _make_input_type()
    keyboard._user32 = FakeUser32()
    keyboard._target_hwnd = 123

    keyboard.type_character("#")

    assert keyboard._user32.batch_counts == [2]
    assert keyboard._user32.events == [
        (ord("#"), keyboard._KEYEVENTF_UNICODE),
        (ord("#"), keyboard._KEYEVENTF_UNICODE | keyboard._KEYEVENTF_KEYUP),
    ]


def test_partial_sendinput_failure_releases_keys_already_accepted():
    class FakeUser32:
        def __init__(self):
            self.calls = []

        def GetForegroundWindow(self):
            return 123

        def SendInput(self, count, events, size):
            self.calls.append(
                [(event.ki.wVk, event.ki.dwFlags) for event in events]
            )
            return 2 if len(self.calls) == 1 else count

    keyboard = WindowsKeyboard.__new__(WindowsKeyboard)
    keyboard._input_type = _make_input_type()
    keyboard._user32 = FakeUser32()
    keyboard._target_hwnd = 123

    with pytest.raises(TypingError, match="accepted 2 of 4"):
        keyboard.press_shortcut("A")

    assert keyboard._user32.calls[0] == [
        (keyboard._VK_CONTROL, 0),
        (keyboard._VK_A, 0),
        (keyboard._VK_A, keyboard._KEYEVENTF_KEYUP),
        (keyboard._VK_CONTROL, keyboard._KEYEVENTF_KEYUP),
    ]
    assert keyboard._user32.calls[1] == [
        (keyboard._VK_A, keyboard._KEYEVENTF_KEYUP),
        (keyboard._VK_CONTROL, keyboard._KEYEVENTF_KEYUP),
    ]


def test_keyboard_rechecks_bound_window_before_sending_input():
    class FakeUser32:
        def GetForegroundWindow(self):
            return 100

        def SendInput(self, count, events, size):
            raise AssertionError("Input must not be sent to another window.")

    keyboard = WindowsKeyboard.__new__(WindowsKeyboard)
    keyboard._input_type = _make_input_type()
    keyboard._user32 = FakeUser32()
    keyboard._target_hwnd = 200

    with pytest.raises(FocusLostError, match="immediately before keyboard input"):
        keyboard.type_character("x")


@pytest.mark.skipif(os.name != "nt", reason="Win32 INPUT structure")
def test_sendinput_structure_matches_windows_abi():
    expected_size = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
    assert ctypes.sizeof(_make_input_type()) == expected_size


@pytest.mark.skipif(os.name != "nt", reason="Windows foreground API")
def test_windows_foreground_guard_rejects_unrelated_editor():
    keyboard = WindowsKeyboard()
    assert not keyboard.is_target_active(Path("__codeflow_no_target__.py"))


def test_end_shortcut_uses_extended_key_flag():
    class FakeUser32:
        def __init__(self):
            self.events = []

        def GetForegroundWindow(self):
            return 123

        def SendInput(self, count, events, size):
            self.events = [
                (event.ki.wVk, event.ki.dwFlags) for event in events
            ]
            return count

    keyboard = WindowsKeyboard.__new__(WindowsKeyboard)
    keyboard._input_type = _make_input_type()
    keyboard._user32 = FakeUser32()
    keyboard._target_hwnd = 123

    keyboard.press_shortcut("END")

    assert keyboard._user32.events == [
        (keyboard._VK_CONTROL, 0),
        (0x23, keyboard._KEYEVENTF_EXTENDEDKEY),
        (0x23, keyboard._KEYEVENTF_EXTENDEDKEY | keyboard._KEYEVENTF_KEYUP),
        (keyboard._VK_CONTROL, keyboard._KEYEVENTF_KEYUP),
    ]


def test_wait_preserves_resume_grace_when_paused_and_resumed_during_delay(tmp_path):
    class DelayedFocusKeyboard(FakeKeyboard):
        def __init__(self):
            super().__init__()
            self.checks = 0

        def is_target_active(self, destination: Path) -> bool:
            if not self.active:
                self.checks += 1
                if self.checks >= 3:
                    self.active = True
            return self.active

    keyboard = DelayedFocusKeyboard()
    engine = TypingEngine(keyboard, wpm=60, mode=TypingMode.BALANCED)
    engine.pause()
    keyboard.active = False

    def resume_soon():
        time.sleep(0.05)
        engine.resume()

    threading.Thread(target=resume_soon, daemon=True).start()
    engine._wait(0.01, tmp_path / "main.py")
    assert keyboard.active is True
