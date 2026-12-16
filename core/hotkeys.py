"""Windows global hotkeys for visibility, start, pause/resume, and stop."""

from __future__ import annotations

import ctypes
import logging
import os
import threading

from PySide6.QtCore import QObject, Signal

logger = logging.getLogger(__name__)


class GlobalHotkeys(QObject):
    triggered = Signal(str)
    failed = Signal(str)

    _WM_HOTKEY = 0x0312
    _WM_QUIT = 0x0012
    _WM_STATE = 0x8001
    _MOD_NOREPEAT = 0x4000
    _HOTKEYS = {
        1: ("F8", 0x77),
        2: ("F9", 0x78),
        3: ("ESC", 0x1B),
        4: ("F10", 0x79),
    }

    def __init__(self) -> None:
        super().__init__()
        self._thread: threading.Thread | None = None
        self._thread_id = 0
        self._ready = threading.Event()
        self._registration_error = ""
        self._user32 = None
        self._typing_active = False

    def start(self) -> bool:
        if os.name != "nt":
            self.failed.emit("Global hotkeys are available only on Windows.")
            return False
        if self._thread is not None:
            return True
        self._ready.clear()
        self._registration_error = ""
        self._typing_active = False
        self._thread = threading.Thread(target=self._message_loop, daemon=True)
        self._thread.start()
        if not self._ready.wait(3):
            self.failed.emit("Windows global hotkey registration timed out.")
            self.stop()
            return False
        if self._registration_error:
            message = self._registration_error
            self.stop()
            self.failed.emit(message)
            return False
        return True

    def _message_loop(self) -> None:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._user32 = user32

        class MSG(ctypes.Structure):
            _fields_ = [
                ("hwnd", ctypes.c_void_p),
                ("message", ctypes.c_uint),
                ("wParam", ctypes.c_size_t),
                ("lParam", ctypes.c_ssize_t),
                ("time", ctypes.c_ulong),
                ("pt_x", ctypes.c_long),
                ("pt_y", ctypes.c_long),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentThreadId.restype = ctypes.c_ulong
        self._thread_id = kernel32.GetCurrentThreadId()
        user32.PeekMessageW.argtypes = (
            ctypes.POINTER(MSG), ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint,
            ctypes.c_uint,
        )
        user32.GetMessageW.argtypes = (
            ctypes.POINTER(MSG), ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint,
        )
        user32.GetMessageW.restype = ctypes.c_int
        user32.RegisterHotKey.argtypes = (
            ctypes.c_void_p, ctypes.c_int, ctypes.c_uint, ctypes.c_uint,
        )
        user32.RegisterHotKey.restype = ctypes.c_int
        user32.UnregisterHotKey.argtypes = (ctypes.c_void_p, ctypes.c_int)
        user32.PostThreadMessageW.argtypes = (
            ctypes.c_ulong, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t,
        )

        msg = MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
        registered: list[int] = []
        for hotkey_id in (2, 4):
            if not user32.RegisterHotKey(
                None, hotkey_id, self._MOD_NOREPEAT, self._HOTKEYS[hotkey_id][1]
            ):
                error = ctypes.get_last_error()
                message = (
                    f"Could not register global hotkey {self._HOTKEYS[hotkey_id][0]} "
                    f"(Windows error {error})."
                )
                if hotkey_id in (2, 4):
                    self._registration_error = message
                    break
                self.failed.emit(message)
            else:
                registered.append(hotkey_id)
        self._ready.set()
        if self._registration_error:
            for hotkey_id in registered:
                user32.UnregisterHotKey(None, hotkey_id)
            return

        while True:
            result = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if result <= 0:
                break
            if msg.message == self._WM_STATE:
                wanted = self._typing_active
                if wanted and not all(hotkey_id in registered for hotkey_id in (1, 3)):
                    added: list[int] = []
                    for hotkey_id in (1, 3):
                        if hotkey_id in registered:
                            continue
                        key = self._HOTKEYS[hotkey_id][1]
                        if not user32.RegisterHotKey(
                            None, hotkey_id, self._MOD_NOREPEAT, key
                        ):
                            error = ctypes.get_last_error()
                            self.failed.emit(
                                f"Could not register {self._HOTKEYS[hotkey_id][0]} "
                                f"while typing (Windows error {error})."
                            )
                            for added_id in added:
                                user32.UnregisterHotKey(None, added_id)
                                registered.remove(added_id)
                            break
                        registered.append(hotkey_id)
                        added.append(hotkey_id)
                elif not wanted:
                    for hotkey_id in (1, 3):
                        if hotkey_id in registered:
                            user32.UnregisterHotKey(None, hotkey_id)
                            registered.remove(hotkey_id)
            elif msg.message == self._WM_HOTKEY:
                action = self._HOTKEYS.get(int(msg.wParam))
                if action:
                    self.triggered.emit(action[0])
        for hotkey_id in registered:
            user32.UnregisterHotKey(None, hotkey_id)

    def stop(self) -> None:
        thread = self._thread
        if thread is None:
            return
        if self._thread_id and self._user32 is not None:
            self._user32.PostThreadMessageW(
                self._thread_id, self._WM_QUIT, 0, 0
            )
        thread.join(timeout=3)
        if not thread.is_alive():
            self._thread = None

    def set_typing_active(self, active: bool) -> None:
        self._typing_active = active
        if self._thread_id and self._user32 is not None:
            self._user32.PostThreadMessageW(
                self._thread_id, self._WM_STATE, 0, 0
            )
