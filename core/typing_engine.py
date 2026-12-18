"""Foreground-guarded keyboard typing for CodeFlow."""

from __future__ import annotations

import ctypes
import logging
import os
import random
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Protocol

logger = logging.getLogger(__name__)


class TypingMode(str, Enum):
    REALISTIC = "Realistic"
    BALANCED = "Balanced"
    INSTANT = "Instant"


class TypingError(RuntimeError):
    """Raised when CodeFlow cannot safely send keyboard input."""


class FocusLostError(TypingError):
    """Raised when VS Code or the requested destination loses focus."""


class KeyboardBackend(Protocol):
    def is_target_active(self, destination: Path) -> bool: ...

    def bind_target(self, destination: Path) -> bool: ...

    def focus_editor(self, destination: Path) -> None: ...

    def type_character(self, character: str) -> None: ...

    def press_shortcut(self, shortcut: str) -> None: ...


@dataclass(frozen=True)
class TypingProgress:
    typed: int
    total: int
    character: str
    elapsed_seconds: float


@dataclass(frozen=True)
class TypingCheckpoint:
    typed: int
    total: int
    text: str


@dataclass(frozen=True)
class TypingResult:
    typed: int
    total: int
    elapsed_seconds: float


def _make_input_type() -> type[ctypes.Structure]:
    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", ctypes.c_ushort),
            ("wScan", ctypes.c_ushort),
            ("dwFlags", ctypes.c_ulong),
            ("time", ctypes.c_ulong),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", ctypes.c_long),
            ("dy", ctypes.c_long),
            ("mouseData", ctypes.c_ulong),
            ("dwFlags", ctypes.c_ulong),
            ("time", ctypes.c_ulong),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ("uMsg", ctypes.c_ulong),
            ("wParamL", ctypes.c_ushort),
            ("wParamH", ctypes.c_ushort),
        ]

    class INPUTUNION(ctypes.Union):
        _fields_ = [
            ("mi", MOUSEINPUT),
            ("ki", KEYBDINPUT),
            ("hi", HARDWAREINPUT),
        ]

    class INPUT(ctypes.Structure):
        _anonymous_ = ("union",)
        _fields_ = [("type", ctypes.c_ulong), ("union", INPUTUNION)]

    return INPUT


class WindowsKeyboard:
    """Inject Unicode/key events through Win32 SendInput; never uses a clipboard."""

    _INPUT_KEYBOARD = 1
    _KEYEVENTF_EXTENDEDKEY = 0x0001
    _KEYEVENTF_KEYUP = 0x0002
    _KEYEVENTF_UNICODE = 0x0004
    _VK_RETURN = 0x0D
    _VK_CONTROL = 0x11
    _VK_A = 0x41
    _VK_S = 0x53
    _VK_1 = 0x31

    def __init__(self) -> None:
        if os.name != "nt":
            raise OSError("Keyboard injection is supported only on Windows.")

        INPUT = _make_input_type()
        self._input_type = INPUT
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._user32.SendInput.argtypes = (
            ctypes.c_uint,
            ctypes.POINTER(INPUT),
            ctypes.c_int,
        )
        self._user32.SendInput.restype = ctypes.c_uint
        self._user32.GetForegroundWindow.restype = ctypes.c_void_p
        self._user32.GetWindowThreadProcessId.argtypes = (
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_ulong),
        )
        self._user32.GetWindowTextW.argtypes = (
            ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int,
        )
        self._user32.GetWindowTextW.restype = ctypes.c_int
        self._kernel32 = self._init_kernel32()
        self._target_hwnd: int | None = None

    @staticmethod
    def _init_kernel32():
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = (
            ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong,
        )
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.QueryFullProcessImageNameW.argtypes = (
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_wchar_p,
            ctypes.POINTER(ctypes.c_ulong),
        )
        kernel32.QueryFullProcessImageNameW.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
        kernel32.CloseHandle.restype = ctypes.c_int
        return kernel32

    def _send(self, virtual_key: int, scan_code: int, flags: int) -> None:
        self._send_events([(virtual_key, scan_code, flags)])

    def _send_events(self, events: list[tuple[int, int, int]]) -> None:
        input_events = (self._input_type * len(events))()
        for event, (virtual_key, scan_code, flags) in zip(input_events, events):
            event.type = self._INPUT_KEYBOARD
            event.ki.wVk = virtual_key
            event.ki.wScan = scan_code
            event.ki.dwFlags = flags
        sent = self._user32.SendInput(
            len(input_events), input_events, ctypes.sizeof(self._input_type)
        )
        if sent != len(input_events):
            error = ctypes.get_last_error()
            if 0 < sent < len(events):
                self._release_partially_sent_keys(events[:sent])
            logger.error(
                "SendInput accepted %d/%d events; last event vk=0x%02X "
                "scan=0x%04X flags=0x%X error=%d",
                sent,
                len(input_events),
                events[-1][0],
                events[-1][1],
                events[-1][2],
                error,
            )
            raise TypingError(
                f"Windows accepted {sent} of {len(input_events)} keyboard events "
                f"(SendInput error {error}). "
                "Check that VS Code is not running elevated."
            )
        logger.debug("SendInput accepted all %d keyboard event(s)", sent)

    def _release_partially_sent_keys(
        self, accepted_events: list[tuple[int, int, int]]
    ) -> None:
        pressed: list[tuple[int, int, int]] = []
        for virtual_key, scan_code, flags in accepted_events:
            identity = (virtual_key, scan_code)
            if flags & self._KEYEVENTF_KEYUP:
                for index in range(len(pressed) - 1, -1, -1):
                    if pressed[index][:2] == identity:
                        pressed.pop(index)
                        break
            else:
                pressed.append((virtual_key, scan_code, flags))
        if not pressed:
            return
        release_events = (self._input_type * len(pressed))()
        for event, (virtual_key, scan_code, flags) in zip(
            release_events, reversed(pressed)
        ):
            event.type = self._INPUT_KEYBOARD
            event.ki.wVk = virtual_key
            event.ki.wScan = scan_code
            event.ki.dwFlags = flags | self._KEYEVENTF_KEYUP
        released = self._user32.SendInput(
            len(release_events),
            release_events,
            ctypes.sizeof(self._input_type),
        )
        if released != len(release_events):
            logger.error(
                "Could not release %d partially submitted key(s); "
                "Windows released %d",
                len(release_events),
                released,
            )
        else:
            logger.warning(
                "Released %d key(s) after partial SendInput acceptance",
                released,
            )

    def bind_target(self, destination: Path) -> bool:
        self._target_hwnd = None
        hwnd = self._user32.GetForegroundWindow()
        if not hwnd or not self._matches_target(hwnd, destination):
            return False
        self._target_hwnd = int(hwnd)
        title_buffer = ctypes.create_unicode_buffer(1024)
        self._user32.GetWindowTextW(hwnd, title_buffer, len(title_buffer))
        logger.info(
            "Identified target VS Code window 0x%X (%s) for %s",
            self._target_hwnd,
            title_buffer.value,
            destination,
        )
        return True

    def is_target_active(self, destination: Path) -> bool:
        hwnd = self._user32.GetForegroundWindow()
        if not hwnd:
            return False
        if self._target_hwnd is not None and int(hwnd) != self._target_hwnd:
            return False
        return self._matches_target(hwnd, destination)

    def get_target_process_id(self) -> int | None:
        if self._target_hwnd is None:
            return None
        process_id = ctypes.c_ulong()
        if not self._user32.GetWindowThreadProcessId(
            self._target_hwnd, ctypes.byref(process_id)
        ):
            return None
        return int(process_id.value) if process_id.value else None

    def focus_editor(self, destination: Path) -> None:
        if not self.is_target_active(destination):
            raise FocusLostError(
                f"VS Code lost focus before the editor could be selected for "
                f"{destination.name}."
            )
        logger.info("Selecting destination editor group once for %s", destination)
        self.press_shortcut("EDITOR")
        time.sleep(0.1)
        if not self.is_target_active(destination):
            raise FocusLostError(
                f"VS Code lost focus while selecting the editor for "
                f"{destination.name}."
            )
        logger.info(
            "Destination editor group selected for %s; target VS Code window verified",
            destination,
        )

    def _matches_target(self, hwnd: int, destination: Path) -> bool:
        process_id = ctypes.c_ulong()
        self._user32.GetWindowThreadProcessId(hwnd, ctypes.byref(process_id))
        if not process_id.value:
            return False
        kernel32 = getattr(self, "_kernel32", None)
        if kernel32 is None:
            kernel32 = self._init_kernel32()
            self._kernel32 = kernel32
        process = kernel32.OpenProcess(0x1000, False, process_id.value)
        if not process:
            return False
        try:
            buffer = ctypes.create_unicode_buffer(1024)
            length = ctypes.c_ulong(len(buffer))
            if not kernel32.QueryFullProcessImageNameW(
                process, 0, buffer, ctypes.byref(length)
            ):
                if ctypes.get_last_error() != 122:  # ERROR_INSUFFICIENT_BUFFER
                    return False
                buffer = ctypes.create_unicode_buffer(32768)
                length = ctypes.c_ulong(len(buffer))
                if not kernel32.QueryFullProcessImageNameW(
                    process, 0, buffer, ctypes.byref(length)
                ):
                    return False
            image_name = Path(buffer.value).name.casefold()
            if image_name not in {"code.exe", "code - insiders.exe"}:
                return False
            title_buffer = ctypes.create_unicode_buffer(1024)
            self._user32.GetWindowTextW(hwnd, title_buffer, len(title_buffer))
            return _title_matches_destination(title_buffer.value, destination)
        finally:
            kernel32.CloseHandle(process)

    def _key(self, virtual_key: int, pressed: bool) -> None:
        self._send(virtual_key, 0, 0 if pressed else self._KEYEVENTF_KEYUP)

    def _press_key(self, virtual_key: int) -> None:
        self._send_events([
            (virtual_key, 0, 0),
            (virtual_key, 0, self._KEYEVENTF_KEYUP),
        ])

    def _send_unicode_character(self, codepoint: int) -> None:
        self._send_events([
            (0, codepoint, self._KEYEVENTF_UNICODE),
            (0, codepoint, self._KEYEVENTF_UNICODE | self._KEYEVENTF_KEYUP),
        ])

    def _require_bound_window_foreground(self) -> None:
        foreground = self._user32.GetForegroundWindow()
        if (
            self._target_hwnd is None
            or not foreground
            or int(foreground) != self._target_hwnd
        ):
            raise FocusLostError(
                "VS Code lost foreground focus immediately before keyboard input."
            )

    def type_character(self, character: str) -> None:
        self._require_bound_window_foreground()
        if character == "\n":
            self._press_key(self._VK_RETURN)
        else:
            # Unicode text input preserves literal tabs regardless of editor indentation settings.
            codepoint = ord(character)
            if codepoint <= 0xFFFF:
                self._send_unicode_character(codepoint)
            else:
                value = codepoint - 0x10000
                events: list[tuple[int, int, int]] = []
                for surrogate in (0xD800 + (value >> 10), 0xDC00 + (value & 0x3FF)):
                    events.extend([
                        (0, surrogate, self._KEYEVENTF_UNICODE),
                        (
                            0,
                            surrogate,
                            self._KEYEVENTF_UNICODE | self._KEYEVENTF_KEYUP,
                        ),
                    ])
                self._send_events(events)

    def press_shortcut(self, shortcut: str) -> None:
        self._require_bound_window_foreground()
        keys = {
            "A": (self._VK_A, 0),
            "S": (self._VK_S, 0),
            "EDITOR": (self._VK_1, 0),
            "END": (0x23, self._KEYEVENTF_EXTENDEDKEY),
        }
        try:
            key, key_flags = keys[shortcut]
        except KeyError as exc:
            raise ValueError(f"Unsupported shortcut: {shortcut}") from exc
        self._send_events([
            (self._VK_CONTROL, 0, 0),
            (key, 0, key_flags),
            (key, 0, key_flags | self._KEYEVENTF_KEYUP),
            (self._VK_CONTROL, 0, self._KEYEVENTF_KEYUP),
        ])


def _title_matches_destination(title: str, destination: Path) -> bool:
    expected = str(destination.resolve()).casefold()
    return expected in title.casefold()


class TypingEngine:
    """Types source text in a background thread, with cooperative controls."""

    def __init__(
        self,
        keyboard: KeyboardBackend,
        wpm: int = 60,
        mode: TypingMode = TypingMode.BALANCED,
        progress: Callable[[TypingProgress], None] | None = None,
        checkpoint: Callable[[TypingCheckpoint], None] | None = None,
        checkpoint_interval: int = 100,
        diagnostic: Callable[[str], None] | None = None,
        document_verifier: (
            Callable[[Path, str, Callable[[], bool] | None], None] | None
        ) = None,
        hardware_ready: Callable[[], bool] | None = None,
        on_hardware_disconnected: Callable[[], None] | None = None,
        on_safe_boundary: Callable[[int, str, int, int], None] | None = None,
    ) -> None:
        if wpm < 1:
            raise ValueError("WPM must be positive.")
        if checkpoint_interval < 1:
            raise ValueError("Checkpoint interval must be positive.")
        self.keyboard = keyboard
        self.wpm = wpm
        self.mode = mode
        self.progress = progress
        self.checkpoint = checkpoint
        self.checkpoint_interval = checkpoint_interval
        self.diagnostic = diagnostic
        self.document_verifier = document_verifier
        self.hardware_ready = hardware_ready
        self.on_hardware_disconnected = on_hardware_disconnected
        self.on_safe_boundary = on_safe_boundary
        self._stop = threading.Event()
        self._resume = threading.Event()
        self._resume.set()
        self._paused_since_active = False

    def pause(self) -> None:
        logger.info("Typing pause requested")
        self._paused_since_active = True
        self._resume.clear()

    def resume(self) -> None:
        logger.info("Typing resume requested")
        self._resume.set()

    def stop(self) -> None:
        logger.warning("Typing stop requested")
        self._stop.set()
        self._resume.set()

    def _check_active(
        self, destination: Path, check_hardware: bool = True
    ) -> None:
        was_paused = self._paused_since_active
        while True:
            if self._stop.is_set():
                logger.warning("Typing stopped by user before next character")
                raise TypingError("Typing stopped by the user.")
            if not self._resume.wait(0.05):
                was_paused = True
                continue
            if self._stop.is_set():
                logger.warning("Typing stopped by user before next character")
                raise TypingError("Typing stopped by the user.")
            if (
                check_hardware
                and self.hardware_ready is not None
                and not self.hardware_ready()
            ):
                if self.on_hardware_disconnected is not None:
                    self.on_hardware_disconnected()
                    was_paused = True
                    continue
                raise TypingError("Configured physical keyboard is disconnected.")
            if self.keyboard.is_target_active(destination):
                if self._resume.is_set():
                    self._paused_since_active = False
                    return
                was_paused = True
                continue

            # A deliberate pause hides/shows CodeFlow, so focus may need a
            # moment to return to VS Code after Resume. Ordinary focus loss
            # still fails promptly and never sends another character.
            grace = 1.0 if (was_paused or self._paused_since_active) else 0.15
            deadline = time.monotonic() + grace
            while time.monotonic() < deadline:
                if self._stop.is_set():
                    raise TypingError("Typing stopped by the user.")
                if not self._resume.is_set():
                    was_paused = True
                    break
                if self.keyboard.is_target_active(destination):
                    if self._resume.is_set():
                        self._paused_since_active = False
                        return
                    was_paused = True
                    break
                self._stop.wait(0.01)
            if not self._resume.is_set():
                was_paused = True
                continue
            logger.error("Target VS Code window lost focus: %s", destination)
            raise FocusLostError(
                f"Typing stopped because VS Code lost focus or "
                f"{destination.name} is no longer the active editor."
            )

    def _wait(self, seconds: float, destination: Path) -> None:
        deadline = time.monotonic() + seconds
        while True:
            if self._stop.is_set():
                raise TypingError("Typing stopped by the user.")
            if not self._resume.wait(0.05):
                continue
            # Hardware enumeration is comparatively expensive; the caller checks
            # it once immediately before every character.
            self._check_active(destination, check_hardware=False)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            self._stop.wait(min(remaining, 0.02))

    def _delay(self, character: str) -> float:
        if self.mode is TypingMode.INSTANT:
            return 0
        base = 12 / self.wpm
        if self.mode is TypingMode.REALISTIC:
            factor = random.uniform(0.65, 1.65)
            if character in ".!?;:":
                factor += random.uniform(0.8, 2.0)
            elif character in ",)]}":
                factor += random.uniform(0.2, 0.8)
            return base * factor
        # Balanced mode varies around the selected WPM instead of running at
        # roughly twice the configured speed (the estimate's nominal rate).
        factor = random.uniform(0.8, 1.2)
        if character in ".!?":
            factor += 0.15
        return base * factor

    def type_text(
        self,
        text: str,
        destination: Path,
        replace_existing: bool = True,
        resume_from: int = 0,
    ) -> TypingResult:
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        started = time.monotonic()
        total = len(normalized)
        if resume_from < 0 or resume_from > total:
            raise ValueError("Resume position is outside the source text.")
        typed = resume_from
        document_verified = resume_from
        prefix = normalized[:resume_from]
        line = prefix.count("\n") + 1
        last_newline = prefix.rfind("\n")
        column = resume_from - last_newline
        logger.info(
            "Typing started for %s: %d characters, resume position %d, mode %s",
            destination,
            total,
            resume_from,
            self.mode.value,
        )
        if self.diagnostic is not None:
            self.diagnostic(
                f"Typing started: {total} source characters; "
                f"resume position {resume_from}"
            )
        try:
            self._check_active(destination)
            self.keyboard.focus_editor(destination)
            self._check_active(destination)
            if self.diagnostic is not None:
                self.diagnostic(
                    "Editor group selected; active VS Code title still "
                    "matches the exact destination path"
                )
            if replace_existing:
                logger.info("Selecting existing destination contents for replacement")
                self.keyboard.press_shortcut("A")
                self._check_active(destination)
            elif resume_from:
                logger.info("Moving editor caret to verified checkpoint at EOF")
                self.keyboard.press_shortcut("END")
                self._check_active(destination)

            for character in normalized[resume_from:]:
                self._wait(self._delay(character), destination)
                self._check_active(destination)
                if typed == resume_from and self.diagnostic is not None:
                    self.diagnostic(
                        f"Submitting first character at source index {typed}"
                    )
                    logger.info(
                        "Sending first keyboard character to %s at source index %d",
                        destination,
                        typed,
                    )
                self.keyboard.type_character(character)
                typed += 1
                if typed == resume_from + 1:
                    logger.info(
                        "Windows SendInput accepted the first character event for "
                        "%s; VS Code document receipt is not yet confirmed",
                        destination,
                    )
                    if self.diagnostic is not None:
                        self.diagnostic(
                            "First keyboard event accepted by Windows; "
                            "document receipt not yet confirmed"
                        )
                if self.document_verifier is not None:
                    self.document_verifier(
                        destination,
                        normalized[:typed],
                        self._stop.is_set,
                    )
                    self._check_active(destination, check_hardware=False)
                    document_verified = typed
                    if (
                        typed == resume_from + 1
                        or typed % self.checkpoint_interval == 0
                    ):
                        logger.info(
                            "VS Code document confirmed through character %d/%d "
                            "for %s",
                            typed,
                            total,
                            destination,
                        )
                logger.debug(
                    "Keyboard input submitted through character %d/%d at "
                    "line %d, column %d for %s; document receipt awaits save "
                    "verification",
                    typed,
                    total,
                    line,
                    column,
                    destination,
                )
                if typed == resume_from + 1 or typed % self.checkpoint_interval == 0:
                    logger.info(
                        "Keyboard input submitted through character %d/%d at "
                        "line %d, column %d for %s; document receipt awaits save "
                        "verification",
                        typed,
                        total,
                        line,
                        column,
                        destination,
                    )
                if self.progress is not None:
                    self.progress(
                        TypingProgress(
                            typed, total, character, time.monotonic() - started
                        )
                    )
                if (
                    self.checkpoint is not None
                    and (
                        typed == resume_from + 1
                        or typed % self.checkpoint_interval == 0
                    )
                    and typed < total
                ):
                    self._check_active(destination, check_hardware=False)
                    logger.info(
                        "Typing checkpoint requested at character %d/%d for %s",
                        typed,
                        total,
                        destination,
                    )
                    self.checkpoint(
                        TypingCheckpoint(typed, total, normalized[:typed])
                    )
                if character == "\n":
                    line += 1
                    column = 1
                else:
                    column += 1
                if self.on_safe_boundary is not None and typed < total:
                    self.on_safe_boundary(typed, normalized[:typed], line, column)
        except Exception:
            logger.exception(
                "Typing loop terminated for %s after Windows accepted character "
                "%d/%d and VS Code document verification reached %d",
                destination,
                typed,
                total,
                document_verified,
            )
            raise

        elapsed = time.monotonic() - started
        logger.info(
            "Typing loop completed for %s: keyboard API accepted %d/%d "
            "characters in %.1f seconds; saved-document verification still required",
            destination,
            typed,
            total,
            elapsed,
        )
        return TypingResult(typed, total, elapsed)
