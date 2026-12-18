"""Persistent application settings stored as JSON."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from .scanner import DEFAULT_EXCLUDED_DIRS, SUPPORTED_EXTENSIONS

logger = logging.getLogger(__name__)

APP_ROOT = Path(__file__).resolve().parent.parent
SETTINGS_PATH = APP_ROOT / "config" / "settings.json"

MIN_WPM = 10
MAX_WPM = 150


@dataclass
class Settings:
    source_dir: str = ""
    destination_dir: str = ""
    extensions: list[str] = field(default_factory=lambda: sorted(SUPPORTED_EXTENSIONS))
    excluded_dirs: list[str] = field(default_factory=lambda: sorted(DEFAULT_EXCLUDED_DIRS))
    estimate_wpm: int = 30
    copy_assets: bool = False
    typing_mode: str = "Balanced"
    follow_typing_cursor: bool = True
    code_executable: str = ""
    use_ollama: bool = False
    ollama_url: str = "http://127.0.0.1:11434"
    ollama_model: str = ""
    keyboard_association_enabled: bool = False
    enrolled_keyboards: list[dict[str, object]] = field(default_factory=list)
    inspection_enabled: bool = False
    inspection_min_chars: int = 120
    inspection_max_chars: int = 280
    inspection_file_count: int = 1
    inspection_duration_sec: float = 2.0
    inspection_related_only: bool = True
    inspection_mouse_navigation: bool = True

    @classmethod
    def load(cls, path: Path = SETTINGS_PATH) -> "Settings":
        if not path.exists():
            return cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.error("Could not read settings (%s); using defaults.", exc)
            return cls()
        if not isinstance(raw, dict):
            logger.error("Settings file is not a JSON object; using defaults.")
            return cls()

        defaults = cls()
        values: dict[str, object] = {}
        for item in fields(cls):
            if item.name not in raw:
                continue
            value = raw[item.name]
            expected = type(getattr(defaults, item.name))
            if item.name == "enrolled_keyboards":
                if not isinstance(value, list) or not all(isinstance(v, dict) for v in value):
                    continue
                values[item.name] = value
                continue
            if expected is float:
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    continue
                values[item.name] = float(value)
                continue
            if (expected is int and isinstance(value, bool)) or not isinstance(value, expected):
                continue
            if expected is list and not all(isinstance(v, str) for v in value):
                continue
            values[item.name] = value
        settings = cls(**values)  # type: ignore[arg-type]
        settings.estimate_wpm = max(MIN_WPM, min(MAX_WPM, int(settings.estimate_wpm)))
        settings.inspection_min_chars = max(20, int(settings.inspection_min_chars))
        settings.inspection_max_chars = max(
            settings.inspection_min_chars, int(settings.inspection_max_chars)
        )
        settings.inspection_file_count = max(1, min(2, int(settings.inspection_file_count)))
        settings.inspection_duration_sec = max(0.2, min(30.0, float(settings.inspection_duration_sec)))
        if settings.typing_mode not in {"Realistic", "Balanced", "Instant"}:
            settings.typing_mode = "Balanced"
        return settings

    def save(self, path: Path = SETTINGS_PATH) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".json.tmp")
        temp.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        os.replace(temp, path)
