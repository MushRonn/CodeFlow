"""Windows physical keyboard enumeration and hardware-presence monitoring."""

from __future__ import annotations

import ctypes
import logging
import os
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import Enum

from PySide6.QtCore import QObject, Signal

logger = logging.getLogger(__name__)


class KeyboardConnectionState(str, Enum):
    CONNECTED = "connected"
    DISCONNECTED = "disconnected"
    RECONNECTING = "reconnecting"
    UNKNOWN = "unknown"
    DEVICE_ERROR = "device_error"


@dataclass(frozen=True)
class KeyboardDevice:
    """A physical keyboard device reported by Windows Plug and Play / HID."""

    instance_id: str
    hardware_ids: tuple[str, ...] = ()
    name: str = "Keyboard"
    mode: str = "Unknown"
    enumerator: str = ""
    note: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "instance_id": self.instance_id,
            "hardware_ids": list(self.hardware_ids),
            "name": self.name,
            "mode": self.mode,
            "enumerator": self.enumerator,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> "KeyboardDevice":
        raw_hw = data.get("hardware_ids", [])
        hw_ids = (
            tuple(str(item) for item in raw_hw if isinstance(item, str))
            if isinstance(raw_hw, list)
            else ()
        )
        return cls(
            instance_id=str(data.get("instance_id", "")),
            hardware_ids=hw_ids,
            name=str(data.get("name", "Keyboard")),
            mode=str(data.get("mode", "Unknown")),
            enumerator=str(data.get("enumerator", "")),
            note=str(data.get("note", "")),
        )


@dataclass(frozen=True)
class KeyboardMonitorStatus:
    state: KeyboardConnectionState
    active_device: KeyboardDevice | None = None
    message: str = ""


_GENERIC_HARDWARE_IDS = frozenset(
    {
        "hid_device_system_keyboard",
        "hid_device_up:0001_u:0006",
        "hid_device",
    }
)


def classify_connection_mode(
    instance_id: str,
    hardware_ids: Sequence[str],
    enumerator: str = "",
    name: str = "",
) -> tuple[str, str]:
    """Infer USB, Bluetooth, or 2.4 GHz receiver mode and any hardware caveat."""
    combined = " ".join(
        [instance_id, enumerator, name, *hardware_ids]
    ).casefold()
    if any(token in combined for token in ("bthenum", "bthle", "bluetooth", "{00001124", "{00001812")):
        return (
            "Bluetooth",
            "Bluetooth HID presence depends on Windows pairing/link state.",
        )
    if any(token in combined for token in ("receiver", "dongle", "unifying", "lightspeed", "2.4g", "wireless")):
        return (
            "2.4 GHz Receiver",
            "Windows reports the USB receiver; keyboard power-off cannot be detected via standard HID.",
        )
    if "usb" in combined or "vid_" in combined:
        return (
            "USB / Wireless Dongle",
            "If using a 2.4 GHz USB dongle, Windows may still report it present when the keyboard is off.",
        )
    return ("HID", "")


def matches_enrolled_device(
    connected: KeyboardDevice,
    enrolled: Sequence[KeyboardDevice],
) -> bool:
    """Match by Device Instance ID or specific non-generic Hardware ID."""
    connected_id = connected.instance_id.strip().casefold()
    connected_hw = {
        h.strip().casefold()
        for h in connected.hardware_ids
        if h.strip() and h.strip().casefold() not in _GENERIC_HARDWARE_IDS
    }
    for candidate in enrolled:
        cand_id = candidate.instance_id.strip().casefold()
        if cand_id and connected_id and cand_id == connected_id:
            return True
        cand_hw = {
            h.strip().casefold()
            for h in candidate.hardware_ids
            if h.strip() and h.strip().casefold() not in _GENERIC_HARDWARE_IDS
        }
        if cand_hw and connected_hw and (cand_hw & connected_hw):
            return True
    return False


def enumerate_physical_keyboards() -> list[KeyboardDevice]:
    """Enumerate currently present Windows keyboard devices via SetupAPI."""
    if os.name != "nt":
        return []

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", ctypes.c_ulong),
            ("Data2", ctypes.c_ushort),
            ("Data3", ctypes.c_ushort),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class SP_DEVINFO_DATA(ctypes.Structure):
        _fields_ = [
            ("cbSize", ctypes.c_ulong),
            ("ClassGuid", GUID),
            ("DevInst", ctypes.c_ulong),
            ("Reserved", ctypes.c_size_t),
        ]

    # GUID_DEVCLASS_KEYBOARD = {4D36E96B-E325-11CE-BFC1-08002BE10318}
    keyboard_guid = GUID(
        0x4D36E96B,
        0xE325,
        0x11CE,
        (ctypes.c_ubyte * 8)(0xBF, 0xC1, 0x08, 0x00, 0x2B, 0xE1, 0x03, 0x18),
    )

    setupapi = ctypes.WinDLL("setupapi", use_last_error=True)
    setupapi.SetupDiGetClassDevsW.argtypes = (
        ctypes.POINTER(GUID),
        ctypes.c_wchar_p,
        ctypes.c_void_p,
        ctypes.c_ulong,
    )
    setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p
    setupapi.SetupDiEnumDeviceInfo.argtypes = (
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.POINTER(SP_DEVINFO_DATA),
    )
    setupapi.SetupDiEnumDeviceInfo.restype = ctypes.c_int
    setupapi.SetupDiGetDeviceInstanceIdW.argtypes = (
        ctypes.c_void_p,
        ctypes.POINTER(SP_DEVINFO_DATA),
        ctypes.c_wchar_p,
        ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong),
    )
    setupapi.SetupDiGetDeviceInstanceIdW.restype = ctypes.c_int
    setupapi.SetupDiGetDeviceRegistryPropertyW.argtypes = (
        ctypes.c_void_p,
        ctypes.POINTER(SP_DEVINFO_DATA),
        ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong),
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong),
    )
    setupapi.SetupDiGetDeviceRegistryPropertyW.restype = ctypes.c_int
    setupapi.SetupDiDestroyDeviceInfoList.argtypes = (ctypes.c_void_p,)
    setupapi.SetupDiDestroyDeviceInfoList.restype = ctypes.c_int

    DIGCF_PRESENT = 0x00000002
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    SPDRP_DEVICEDESC = 0x00000000
    SPDRP_HARDWAREID = 0x00000001
    SPDRP_FRIENDLYNAME = 0x0000000C
    SPDRP_ENUMERATOR_NAME = 0x00000016

    dev_info = setupapi.SetupDiGetClassDevsW(
        ctypes.byref(keyboard_guid), None, None, DIGCF_PRESENT
    )
    if not dev_info or dev_info == INVALID_HANDLE_VALUE:
        raise OSError(f"SetupDiGetClassDevsW failed (error {ctypes.get_last_error()})")

    def read_reg_strings(info_data: SP_DEVINFO_DATA, prop: int) -> list[str]:
        required = ctypes.c_ulong()
        setupapi.SetupDiGetDeviceRegistryPropertyW(
            dev_info, ctypes.byref(info_data), prop, None, None, 0, ctypes.byref(required)
        )
        if required.value == 0:
            return []
        buf = ctypes.create_unicode_buffer(max(1, required.value // 2 + 2))
        reg_type = ctypes.c_ulong()
        if not setupapi.SetupDiGetDeviceRegistryPropertyW(
            dev_info,
            ctypes.byref(info_data),
            prop,
            ctypes.byref(reg_type),
            ctypes.byref(buf),
            ctypes.sizeof(buf),
            ctypes.byref(required),
        ):
            return []
        if reg_type.value == 7:  # REG_MULTI_SZ
            raw = ctypes.wstring_at(buf, required.value // 2)
            return [part for part in raw.split("\x00") if part]
        value = buf.value.strip()
        return [value] if value else []

    devices: list[KeyboardDevice] = []
    try:
        index = 0
        while True:
            info_data = SP_DEVINFO_DATA()
            info_data.cbSize = ctypes.sizeof(SP_DEVINFO_DATA)
            if not setupapi.SetupDiEnumDeviceInfo(dev_info, index, ctypes.byref(info_data)):
                break
            index += 1

            id_buf = ctypes.create_unicode_buffer(1024)
            if not setupapi.SetupDiGetDeviceInstanceIdW(
                dev_info, ctypes.byref(info_data), id_buf, len(id_buf), None
            ):
                continue
            instance_id = id_buf.value.strip()
            if not instance_id:
                continue

            friendly = read_reg_strings(info_data, SPDRP_FRIENDLYNAME)
            desc = read_reg_strings(info_data, SPDRP_DEVICEDESC)
            hardware_ids = tuple(read_reg_strings(info_data, SPDRP_HARDWAREID))
            enumerators = read_reg_strings(info_data, SPDRP_ENUMERATOR_NAME)
            enumerator = enumerators[0] if enumerators else ""
            name = (friendly or desc or ["Physical Keyboard"])[0]
            mode, note = classify_connection_mode(
                instance_id, hardware_ids, enumerator, name
            )
            devices.append(
                KeyboardDevice(
                    instance_id=instance_id,
                    hardware_ids=hardware_ids,
                    name=name,
                    mode=mode,
                    enumerator=enumerator,
                    note=note,
                )
            )
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(dev_info)
    return devices


class KeyboardMonitor(QObject):
    """Monitors hardware presence of enrolled physical keyboards."""

    status_changed = Signal(object)

    def __init__(
        self,
        enumerator: Callable[[], list[KeyboardDevice]] = enumerate_physical_keyboards,
        poll_interval: float = 0.5,
        reconnect_grace_seconds: float = 1.5,
    ) -> None:
        super().__init__()
        self._enumerator = enumerator
        self._poll_interval = poll_interval
        self._reconnect_grace_seconds = reconnect_grace_seconds
        self._lock = threading.Lock()
        self._enabled = False
        self._enrolled: list[KeyboardDevice] = []
        self._status = KeyboardMonitorStatus(
            KeyboardConnectionState.UNKNOWN,
            message="Keyboard association is disabled.",
        )
        self._disconnected_since: float | None = None
        self._was_connected = False
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def configure(self, enabled: bool, enrolled: Sequence[KeyboardDevice]) -> None:
        with self._lock:
            self._enabled = enabled
            self._enrolled = list(enrolled)
            self._disconnected_since = None
            self._was_connected = False
        self.check_now()

    @property
    def status(self) -> KeyboardMonitorStatus:
        with self._lock:
            return self._status

    def is_ready_for_typing(self) -> bool:
        status = self.check_now()
        with self._lock:
            if not self._enabled:
                return True
        return status.state is KeyboardConnectionState.CONNECTED

    def check_now(self) -> KeyboardMonitorStatus:
        with self._lock:
            enabled = self._enabled
            enrolled = list(self._enrolled)

        if not enabled:
            new_status = KeyboardMonitorStatus(
                KeyboardConnectionState.UNKNOWN,
                message="Keyboard association is disabled.",
            )
            self._publish(new_status)
            return new_status

        if not enrolled:
            new_status = KeyboardMonitorStatus(
                KeyboardConnectionState.UNKNOWN,
                message="No physical keyboard enrolled. Select and enroll a keyboard in Settings.",
            )
            self._publish(new_status)
            return new_status

        try:
            present = self._enumerator()
        except Exception as exc:
            logger.exception("Physical keyboard enumeration failed")
            new_status = KeyboardMonitorStatus(
                KeyboardConnectionState.DEVICE_ERROR,
                message=f"Keyboard device detection error: {exc}",
            )
            self._publish(new_status)
            return new_status

        matched = next(
            (dev for dev in present if matches_enrolled_device(dev, enrolled)),
            None,
        )
        now = time.monotonic()
        with self._lock:
            if matched is not None:
                self._disconnected_since = None
                self._was_connected = True
                new_status = KeyboardMonitorStatus(
                    KeyboardConnectionState.CONNECTED,
                    active_device=matched,
                    message=f"Keyboard connected: {matched.name} ({matched.mode})",
                )
            else:
                if self._was_connected:
                    if self._disconnected_since is None:
                        self._disconnected_since = now
                    elapsed = now - self._disconnected_since
                    if elapsed < self._reconnect_grace_seconds:
                        new_status = KeyboardMonitorStatus(
                            KeyboardConnectionState.RECONNECTING,
                            message="Configured keyboard interrupted; waiting for reconnection...",
                        )
                    else:
                        new_status = KeyboardMonitorStatus(
                            KeyboardConnectionState.DISCONNECTED,
                            message="Configured keyboard disconnected.",
                        )
                else:
                    new_status = KeyboardMonitorStatus(
                        KeyboardConnectionState.DISCONNECTED,
                        message="Configured keyboard is not connected.",
                    )
        self._publish(new_status)
        return new_status

    def _publish(self, new_status: KeyboardMonitorStatus) -> None:
        with self._lock:
            changed = new_status != self._status
            self._status = new_status
        if changed:
            self.status_changed.emit(new_status)

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="codeflow-keyboard-monitor", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=2)
            self._thread = None

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            self.check_now()
            self._stop_event.wait(self._poll_interval)
