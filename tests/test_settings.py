from __future__ import annotations

import json

from core.settings import MAX_WPM, MIN_WPM, Settings


def test_round_trip(tmp_path):
    path = tmp_path / "s.json"
    s = Settings(
        source_dir="a",
        destination_dir="b",
        estimate_wpm=60,
        copy_assets=True,
        typing_mode="Realistic",
        follow_typing_cursor=False,
        code_executable="C:\\VS Code\\Code.exe",
        use_ollama=True,
        ollama_url="http://localhost:11434",
        ollama_model="local-model",
    )
    s.save(path)
    assert Settings.load(path) == s


def test_missing_file_gives_defaults(tmp_path):
    assert Settings.load(tmp_path / "none.json") == Settings()


def test_corrupt_file_gives_defaults(tmp_path):
    path = tmp_path / "s.json"
    path.write_text("{not json")
    assert Settings.load(path) == Settings()


def test_wrong_types_are_ignored_and_wpm_clamped(tmp_path):
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"extensions": "oops", "estimate_wpm": 9999, "unknown": 1}))
    s = Settings.load(path)
    assert s.extensions == Settings().extensions
    assert s.estimate_wpm == MAX_WPM
    path.write_text(json.dumps({"estimate_wpm": 1}))
    assert Settings.load(path).estimate_wpm == MIN_WPM


def test_invalid_typing_mode_falls_back_to_balanced(tmp_path):
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"typing_mode": "unrecognized"}))
    assert Settings.load(path).typing_mode == "Balanced"


def test_bool_is_ignored_for_integer_wpm(tmp_path):
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"estimate_wpm": True}))
    assert Settings.load(path).estimate_wpm == Settings().estimate_wpm
