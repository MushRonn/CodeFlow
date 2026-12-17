from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.models import ConflictPolicy, FileStatus, QueueItem
from core.scanner import scan_project
from core.settings import Settings
from core.typing_engine import TypingMode
from core.vscode import VSCodeController
from database.sessions import SessionStore
from ui.workers import TypingWorker


class FakeKeyboard:
    def __init__(self) -> None:
        self.characters: list[str] = []
        self.shortcuts: list[str] = []
        self.buffer = ""
        self.destination: Path | None = None
        self.line_ending = "\n"

    def is_target_active(self, destination: Path) -> bool:
        return self.destination is not None and destination == self.destination

    def bind_target(self, destination: Path) -> bool:
        return self.is_target_active(destination)

    def focus_editor(self, destination: Path) -> None:
        return None

    def type_character(self, character: str) -> None:
        self.characters.append(character)
        self.buffer += self.line_ending if character == "\n" else character

    def press_shortcut(self, shortcut: str) -> None:
        self.shortcuts.append(shortcut)
        if shortcut == "A":
            self.buffer = ""
        elif shortcut == "S" and self.destination is not None:
            self.destination.write_text(self.buffer, encoding="utf-8", newline="")


@pytest.fixture(autouse=True)
def use_simulated_editor_verification(monkeypatch):
    monkeypatch.setattr(
        VSCodeController,
        "verify_editor_document",
        lambda self, destination, expected_text, cancelled=None: None,
    )


def test_worker_types_saves_verifies_and_persists_file(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "core.vscode.TYPING_WORKSPACE_ROOT", tmp_path / "typing-workspaces"
    )
    source_root = tmp_path / "source"
    source_root.mkdir()
    source_file = source_root / "main.py"
    source_file.write_text("print('done')\n", encoding="utf-8", newline="")
    entry = scan_project(source_root).entries[0]
    destination_root = tmp_path / "destination"
    destination_root.mkdir()
    item = QueueItem(entry, destination_root / entry.relative_path)
    store = SessionStore(tmp_path / "sessions.sqlite3")
    session_id = store.create_session(source_root, destination_root, [item])
    keyboard = FakeKeyboard()
    worker = TypingWorker(
        [item],
        Settings(estimate_wpm=150, typing_mode=TypingMode.INSTANT.value),
        session_id,
        store,
        source_root,
        destination_root,
        keyboard,
    )
    def open_destination(destination, cancelled=None, workspace_file=None):
        keyboard.destination = destination
        assert workspace_file is not None
        opened_workspaces.append(workspace_file)
        workspace_settings = json.loads(
            workspace_file.read_text(encoding="utf-8")
        )["settings"]
        assert workspace_settings["editor.autoIndent"] == "none"
        assert workspace_settings["editor.autoClosingBrackets"] == "never"
        keyboard.line_ending = workspace_settings["files.eol"]
        return destination.resolve()

    opened_workspaces = []
    worker.vscode.open_destination = open_destination
    worker.vscode.wait_for_active = lambda destination, timeout, cancelled=None: None
    worker.destination_requested.connect(
        lambda path: worker.answer_destination("type")
    )
    finished = []
    diagnostic_stages = []
    worker.finished.connect(lambda success, message: finished.append((success, message)))
    worker.diagnostic_status.connect(diagnostic_stages.append)

    worker.run()

    assert finished == [(True, "completed")]
    assert item.status is FileStatus.COMPLETED
    assert keyboard.characters == list("print('done')\n")
    assert keyboard.shortcuts == ["A", "S", "S"]
    assert (destination_root / "main.py").read_text(encoding="utf-8") == "print('done')\n"
    assert store.list_files(session_id)[0].status is FileStatus.COMPLETED
    assert diagnostic_stages.index("worker_started: session " + session_id) < (
        diagnostic_stages.index(
            "first_character_document_verified: main.py: character index 0"
        )
    )
    assert any("target_window_detected:" in stage for stage in diagnostic_stages)
    assert "final_document_verified: main.py" in diagnostic_stages
    assert json.loads(
        opened_workspaces[0].read_text(encoding="utf-8")
    )["settings"] == {}
    assert not opened_workspaces[0].with_suffix(".owner.json").exists()


def test_worker_resumes_only_from_a_saved_verified_checkpoint(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "core.vscode.TYPING_WORKSPACE_ROOT", tmp_path / "typing-workspaces"
    )
    source_root = tmp_path / "source"
    source_root.mkdir()
    source_text = "x" * 250
    source_file = source_root / "main.js"
    source_file.write_text(source_text, encoding="utf-8")
    entry = scan_project(source_root).entries[0]
    destination_root = tmp_path / "destination"
    destination_root.mkdir()
    destination = destination_root / entry.relative_path
    item = QueueItem(entry, destination)
    store = SessionStore(tmp_path / "sessions.sqlite3")
    session_id = store.create_session(source_root, destination_root, [item])

    class InterruptedKeyboard(FakeKeyboard):
        def type_character(self, character: str) -> None:
            if len(self.characters) == 100:
                raise OSError("simulated interruption after checkpoint")
            super().type_character(character)

    keyboard = InterruptedKeyboard()

    def run_worker(keyboard):
        worker = TypingWorker(
            [item], Settings(typing_mode=TypingMode.INSTANT.value), session_id,
            store, source_root, destination_root, keyboard,
        )

        def open_destination(path, cancelled=None, workspace_file=None):
            keyboard.destination = path
            if store.list_files(session_id)[0].typed_chars:
                keyboard.buffer = path.read_text(encoding="utf-8")
            if workspace_file is not None:
                settings = json.loads(
                    workspace_file.read_text(encoding="utf-8")
                )["settings"]
                keyboard.line_ending = settings["files.eol"]
            return path.resolve()

        worker.vscode.open_destination = open_destination
        worker.vscode.wait_for_active = lambda path, timeout, cancelled=None: None
        worker.destination_requested.connect(
            lambda path: worker.answer_destination("type")
        )
        finished = []
        worker.finished.connect(
            lambda success, message: finished.append((success, message))
        )
        worker.run()
        return finished

    first_result = run_worker(keyboard)
    record = store.list_files(session_id)[0]
    assert first_result[0][0] is False
    assert item.status is FileStatus.FAILED
    assert record.status is FileStatus.FAILED
    assert record.typed_chars == 100
    assert destination.read_text(encoding="utf-8") == source_text[:100]

    store.retry_file(session_id, "main.js", resume_checkpoint=True)
    item.status = FileStatus.PENDING
    resumed_keyboard = FakeKeyboard()
    second_result = run_worker(resumed_keyboard)

    assert second_result[0] == (True, "completed")
    assert destination.read_text(encoding="utf-8") == source_text
    assert resumed_keyboard.characters == list(source_text[100:])
    assert store.list_files(session_id)[0].status is FileStatus.COMPLETED


def test_worker_detects_silently_dropped_keyboard_input_at_checkpoint(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "core.vscode.TYPING_WORKSPACE_ROOT", tmp_path / "typing-workspaces"
    )
    source_root = tmp_path / "source"
    source_root.mkdir()
    source_text = "y" * 250
    source_file = source_root / "main.js"
    source_file.write_text(source_text, encoding="utf-8")
    entry = scan_project(source_root).entries[0]
    destination_root = tmp_path / "destination"
    destination_root.mkdir()
    item = QueueItem(entry, destination_root / entry.relative_path)
    store = SessionStore(tmp_path / "sessions.sqlite3")
    session_id = store.create_session(source_root, destination_root, [item])

    class DroppingKeyboard(FakeKeyboard):
        def type_character(self, character: str) -> None:
            self.characters.append(character)
            if len(self.characters) <= 140:
                self.buffer += character

    keyboard = DroppingKeyboard()
    worker = TypingWorker(
        [item], Settings(typing_mode=TypingMode.INSTANT.value), session_id,
        store, source_root, destination_root, keyboard,
    )

    def open_destination(path, cancelled=None, workspace_file=None):
        keyboard.destination = path
        return path.resolve()

    worker.vscode.open_destination = open_destination
    worker.vscode.wait_for_active = lambda path, timeout, cancelled=None: None
    original_save_and_verify = worker.vscode.save_and_verify

    def quick_save_and_verify(path, expected_text, timeout=10, cancelled=None):
        return original_save_and_verify(
            path, expected_text, timeout=0.01, cancelled=cancelled
        )

    worker.vscode.save_and_verify = quick_save_and_verify
    worker.destination_requested.connect(
        lambda path: worker.answer_destination("type")
    )
    finished = []
    worker.finished.connect(
        lambda success, message: finished.append((success, message))
    )

    worker.run()

    record = store.list_files(session_id)[0]
    assert finished[0][0] is False
    assert item.status is FileStatus.FAILED
    assert record.typed_chars == 100
    assert record.status is FileStatus.FAILED
    assert destination_root.joinpath("main.js").read_text(encoding="utf-8") == source_text[:140]
    assert "First difference at character 140" in record.error


def test_worker_stops_after_first_event_is_not_in_saved_document(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "core.vscode.TYPING_WORKSPACE_ROOT", tmp_path / "typing-workspaces"
    )
    source_root = tmp_path / "source"
    source_root.mkdir()
    source_text = "0123456789" * 10
    source_file = source_root / "main.py"
    source_file.write_text(source_text, encoding="utf-8")
    entry = scan_project(source_root).entries[0]
    destination_root = tmp_path / "destination"
    destination_root.mkdir()
    item = QueueItem(entry, destination_root / entry.relative_path)
    store = SessionStore(tmp_path / "sessions.sqlite3")
    session_id = store.create_session(source_root, destination_root, [item])

    class LostFirstEventKeyboard(FakeKeyboard):
        def type_character(self, character: str) -> None:
            self.characters.append(character)

    keyboard = LostFirstEventKeyboard()
    worker = TypingWorker(
        [item], Settings(typing_mode=TypingMode.INSTANT.value), session_id,
        store, source_root, destination_root, keyboard,
    )
    worker.vscode.open_destination = lambda path, cancelled=None, workspace_file=None: (
        setattr(keyboard, "destination", path) or path.resolve()
    )
    worker.vscode.wait_for_active = lambda path, timeout, cancelled=None: None
    original_save_and_verify = worker.vscode.save_and_verify

    def quick_save_and_verify(path, expected_text, timeout=10, cancelled=None):
        return original_save_and_verify(
            path, expected_text, timeout=0.01, cancelled=cancelled
        )

    worker.vscode.save_and_verify = quick_save_and_verify
    worker.destination_requested.connect(
        lambda path: worker.answer_destination("type")
    )
    diagnostics = []
    worker.diagnostic_status.connect(diagnostics.append)
    finished = []
    worker.finished.connect(
        lambda success, message: finished.append((success, message))
    )

    worker.run()

    assert finished[0][0] is False
    assert len(keyboard.characters) == 1
    assert destination_root.joinpath("main.py").read_bytes() == b""
    assert store.list_files(session_id)[0].typed_chars == 0
    assert any("First keyboard event accepted by Windows" in item for item in diagnostics)
    assert any("typing_failed:" in item for item in diagnostics)


def test_worker_repeats_exact_python_diagnostic_ten_times(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "core.vscode.TYPING_WORKSPACE_ROOT", tmp_path / "typing-workspaces"
    )
    source_text = (
        "# Building a Travel Weather Planner\n"
        "\n"
        "def get_weather(city):\n"
        "    print(f\"Checking weather for {city}\")\n"
        "    return \"Sunny\"\n"
    )
    source_bytes = source_text.replace("\n", "\r\n").encode("utf-8")
    source_root = tmp_path / "source"
    source_root.mkdir()
    destination_root = tmp_path / "destination"
    destination_root.mkdir()
    for index in range(10):
        source_file = source_root / f"diagnostic_{index}.py"
        source_file.write_bytes(source_bytes)

    entries = scan_project(source_root).entries
    items = [
        QueueItem(entry, destination_root / entry.relative_path)
        for entry in entries
    ]
    store = SessionStore(tmp_path / "sessions.sqlite3")
    session_id = store.create_session(source_root, destination_root, items)
    keyboard = FakeKeyboard()
    worker = TypingWorker(
        items,
        Settings(typing_mode=TypingMode.INSTANT.value),
        session_id,
        store,
        source_root,
        destination_root,
        keyboard,
    )

    def open_destination(destination, cancelled=None, workspace_file=None):
        keyboard.destination = destination
        settings = json.loads(workspace_file.read_text(encoding="utf-8"))["settings"]
        keyboard.line_ending = settings["files.eol"]
        return destination.resolve()

    worker.vscode.open_destination = open_destination
    worker.vscode.wait_for_active = lambda destination, timeout, cancelled=None: None
    prompted_destinations = []

    def confirm_first_destination(path):
        prompted_destinations.append(path)
        worker.answer_destination("type")

    worker.destination_requested.connect(confirm_first_destination)
    diagnostics = []
    worker.diagnostic_status.connect(diagnostics.append)
    finished = []
    worker.finished.connect(
        lambda success, message: finished.append((success, message))
    )

    worker.run()

    assert finished == [(True, "completed")]
    assert prompted_destinations == [
        str(destination_root / items[0].entry.relative_path)
    ]
    assert len(keyboard.characters) == len(source_text) * 10
    assert sum(
        stage.startswith("destination_auto_approved:")
        for stage in diagnostics
    ) == 9
    assert all(
        (destination_root / item.entry.relative_path).read_bytes() == source_bytes
        for item in items
    )


def test_worker_marks_missing_focus_as_failed_without_continuing(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "core.vscode.TYPING_WORKSPACE_ROOT", tmp_path / "typing-workspaces"
    )
    source_root = tmp_path / "source"
    source_root.mkdir()
    source_file = source_root / "main.py"
    source_file.write_text("print('x')", encoding="utf-8")
    entry = scan_project(source_root).entries[0]
    destination_root = tmp_path / "destination"
    destination_root.mkdir()
    item = QueueItem(entry, destination_root / entry.relative_path)
    store = SessionStore(tmp_path / "sessions.sqlite3")
    session_id = store.create_session(source_root, destination_root, [item])
    keyboard = FakeKeyboard()
    worker = TypingWorker(
        [item], Settings(typing_mode=TypingMode.INSTANT.value), session_id,
        store, source_root, destination_root, keyboard,
    )
    opened_workspaces = []

    def open_destination(destination, cancelled=None, workspace_file=None):
        assert workspace_file is not None
        opened_workspaces.append(workspace_file)
        return destination.resolve()

    worker.vscode.open_destination = open_destination
    worker.vscode.wait_for_active = lambda destination, timeout, cancelled=None: None
    worker.destination_requested.connect(
        lambda path: worker.answer_destination("type")
    )
    worker.finished.connect(lambda success, message: None)
    keyboard.is_target_active = lambda destination: False

    worker.run()

    assert item.status is FileStatus.FAILED
    assert keyboard.characters == []
    assert store.list_files(session_id)[0].status is FileStatus.FAILED
    assert json.loads(
        opened_workspaces[0].read_text(encoding="utf-8")
    )["settings"] == {}
    assert not opened_workspaces[0].with_suffix(".owner.json").exists()


def test_worker_restores_workspace_when_stopped_before_typing(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "core.vscode.TYPING_WORKSPACE_ROOT", tmp_path / "typing-workspaces"
    )
    source_root = tmp_path / "source"
    source_root.mkdir()
    source_file = source_root / "main.py"
    source_file.write_text("print('x')", encoding="utf-8")
    entry = scan_project(source_root).entries[0]
    destination_root = tmp_path / "destination"
    destination_root.mkdir()
    destination = destination_root / entry.relative_path
    destination.write_text("preserve on stop", encoding="utf-8")
    item = QueueItem(
        entry,
        destination,
        conflict=True,
        conflict_action=ConflictPolicy.OVERWRITE,
    )
    store = SessionStore(tmp_path / "sessions.sqlite3")
    session_id = store.create_session(source_root, destination_root, [item])
    keyboard = FakeKeyboard()
    worker = TypingWorker(
        [item], Settings(typing_mode=TypingMode.INSTANT.value), session_id,
        store, source_root, destination_root, keyboard,
    )
    opened_workspaces = []

    def open_destination(destination, cancelled=None, workspace_file=None):
        assert workspace_file is not None
        opened_workspaces.append(workspace_file)
        return destination.resolve()

    worker.vscode.open_destination = open_destination
    worker.vscode.wait_for_active = lambda destination, timeout, cancelled=None: None
    requested_workspaces = []

    def stop_before_typing(path):
        requested_workspaces.append(worker.vscode.typing_workspace)
        worker.answer_destination("stop")

    worker.destination_requested.connect(stop_before_typing)
    finished = []
    worker.finished.connect(lambda success, message: finished.append((success, message)))

    worker.run()

    assert finished == [(True, "interrupted")]
    assert item.status is FileStatus.INTERRUPTED
    assert keyboard.characters == []
    assert json.loads(
        requested_workspaces[0].read_text(encoding="utf-8")
    )["settings"] == {}
    assert opened_workspaces == []
    assert not requested_workspaces[0].with_suffix(".owner.json").exists()
    assert item.destination.read_text(encoding="utf-8") == "preserve on stop"


def test_worker_creates_and_types_each_next_file_after_previous_completes(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "core.vscode.TYPING_WORKSPACE_ROOT", tmp_path / "typing-workspaces"
    )
    source_root = tmp_path / "source"
    source_root.mkdir()
    (source_root / "first.py").write_text("first()\n", encoding="utf-8")
    (source_root / "nested").mkdir()
    (source_root / "nested" / "second.py").write_text(
        "second()\n", encoding="utf-8"
    )
    entries = scan_project(source_root).entries
    destination_root = tmp_path / "destination"
    destination_root.mkdir()
    items = [
        QueueItem(entry, destination_root / entry.relative_path)
        for entry in entries
    ]
    store = SessionStore(tmp_path / "sessions.sqlite3")
    session_id = store.create_session(source_root, destination_root, items)
    keyboard = FakeKeyboard()
    worker = TypingWorker(
        items,
        Settings(typing_mode=TypingMode.INSTANT.value),
        session_id,
        store,
        source_root,
        destination_root,
        keyboard,
    )
    opened: list[Path] = []

    def open_destination(destination, cancelled=None, workspace_file=None):
        assert workspace_file is not None
        assert destination.is_file()
        assert destination.stat().st_size == 0
        opened.append(destination)
        keyboard.destination = destination
        workspace_settings = json.loads(
            workspace_file.read_text(encoding="utf-8")
        )["settings"]
        keyboard.line_ending = workspace_settings["files.eol"]
        return destination.resolve()

    def wait_for_active(destination, timeout, cancelled=None):
        assert destination.is_file()
        assert destination.stat().st_size == 0

    worker.vscode.open_destination = open_destination
    worker.vscode.wait_for_active = wait_for_active
    worker.destination_requested.connect(
        lambda path: worker.answer_destination("type")
    )
    finished = []
    worker.finished.connect(lambda success, message: finished.append((success, message)))

    worker.run()

    assert finished == [(True, "completed")]
    assert [path.relative_to(destination_root).as_posix() for path in opened] == [
        "first.py",
        "nested/second.py",
    ]
    assert [path.read_text(encoding="utf-8") for path in opened] == [
        "first()\n",
        "second()\n",
    ]
    assert all(item.status is FileStatus.COMPLETED for item in items)


def test_worker_resets_overwritten_destination_for_source_line_endings(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "core.vscode.TYPING_WORKSPACE_ROOT", tmp_path / "typing-workspaces"
    )
    source_root = tmp_path / "source"
    source_root.mkdir()
    source_file = source_root / "overwrite.php"
    source_file.write_bytes(b"<?php\nif (true) {\n}\n")
    entry = scan_project(source_root).entries[0]
    destination_root = tmp_path / "destination"
    destination_root.mkdir()
    destination = destination_root / entry.relative_path
    destination.write_bytes(b"old content\r\n")
    item = QueueItem(
        entry,
        destination,
        conflict=True,
        conflict_action=ConflictPolicy.OVERWRITE,
    )
    store = SessionStore(tmp_path / "sessions.sqlite3")
    session_id = store.create_session(source_root, destination_root, [item])
    keyboard = FakeKeyboard()
    worker = TypingWorker(
        [item],
        Settings(typing_mode=TypingMode.INSTANT.value),
        session_id,
        store,
        source_root,
        destination_root,
        keyboard,
    )

    def open_destination(path, cancelled=None, workspace_file=None):
        assert workspace_file is not None
        assert path.is_file()
        assert path.read_bytes() == b""
        settings = json.loads(workspace_file.read_text(encoding="utf-8"))["settings"]
        assert settings["files.eol"] == "\n"
        keyboard.destination = path
        keyboard.line_ending = settings["files.eol"]
        return path.resolve()

    worker.vscode.open_destination = open_destination
    worker.vscode.wait_for_active = lambda path, timeout, cancelled=None: None
    worker.destination_requested.connect(
        lambda path: worker.answer_destination("type")
    )
    finished = []
    worker.finished.connect(lambda success, message: finished.append((success, message)))

    worker.run()

    assert finished == [(True, "completed")]
    assert destination.read_bytes() == source_file.read_bytes()


@pytest.mark.parametrize(
    ("filename", "source_text"),
    [
        (
            "nested.py",
            "class Outer:\r\n"
            "    def method(self):\r\n"
            "        def nested():\r\n"
            "            if True:\r\n"
            "                return {'value': 1}\r\n"
            "        return nested()\r\n",
        ),
        (
            "query.php",
            "<?php\n"
            "if ($ready) {\n"
            "    if ($active) {\n"
            "        $sql = \"SELECT id, full_name FROM allowed_students WHERE active = ?\";\n"
            "    }\n"
            "}\n",
        ),
        (
            "objects.js",
            "function outer() {\n"
            "  return {\n"
            "    nested: {\n"
            "      run: () => ({ value: true }),\n"
            "    },\n"
            "  };\n"
            "}\n",
        ),
        (
            "stress-300-lines.php",
            "<?php\n"
            + "\n".join(
                f"$value{line} = \"line {line}\";"
                for line in range(1, 301)
            )
            + "\n",
        ),
        ("long.txt", "x" * 12569),
        ("ten.txt", "0123456789"),
        ("hundred.txt", "a" * 100),
        ("thousand.txt", "0123456789" * 100),
        ("punctuation.txt", "!?@#$%^&*()[]{}<>/\\|:;,.\"'`~ café"),
        ("newlines.txt", "first\n\n\n\n\nlast\n\n"),
        ("tabs.js", "function f() {\n\tif (true) {\n        return '\\t';\n\t}\n}\n"),
        ("comments.html", "<!-- heading -->\n\n<div>\n  <!-- body -->\n\n  <span>text</span>\n</div>\n"),
    ],
)
def test_worker_reproduces_source_text_exactly(
    tmp_path, monkeypatch, filename, source_text
):
    monkeypatch.setattr(
        "core.vscode.TYPING_WORKSPACE_ROOT", tmp_path / "typing-workspaces"
    )
    source_root = tmp_path / "source"
    source_root.mkdir()
    source_file = source_root / filename
    source_file.write_bytes(source_text.encode("utf-8"))
    entry = scan_project(source_root).entries[0]
    destination_root = tmp_path / "destination"
    destination_root.mkdir()
    item = QueueItem(entry, destination_root / entry.relative_path)
    store = SessionStore(tmp_path / "sessions.sqlite3")
    session_id = store.create_session(source_root, destination_root, [item])
    keyboard = FakeKeyboard()
    worker = TypingWorker(
        [item],
        Settings(typing_mode=TypingMode.INSTANT.value),
        session_id,
        store,
        source_root,
        destination_root,
        keyboard,
    )

    def open_destination(destination, cancelled=None, workspace_file=None):
        assert workspace_file is not None
        settings = json.loads(workspace_file.read_text(encoding="utf-8"))["settings"]
        assert settings["editor.autoIndent"] == "none"
        assert settings["editor.formatOnType"] is False
        keyboard.destination = destination
        keyboard.line_ending = settings["files.eol"]
        return destination.resolve()

    worker.vscode.open_destination = open_destination
    worker.vscode.wait_for_active = lambda destination, timeout, cancelled=None: None
    worker.destination_requested.connect(
        lambda path: worker.answer_destination("type")
    )
    finished = []
    worker.finished.connect(lambda success, message: finished.append((success, message)))

    worker.run()

    assert finished == [(True, "completed")]
    assert item.status is FileStatus.COMPLETED
    assert item.destination.read_bytes() == source_file.read_bytes()


def test_worker_overwrites_non_utf8_existing_destination_without_crashing(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "core.vscode.TYPING_WORKSPACE_ROOT", tmp_path / "typing-workspaces"
    )
    source_root = tmp_path / "source"
    source_root.mkdir()
    source_file = source_root / "main.py"
    source_file.write_text("print('clean')\n", encoding="utf-8", newline="")
    entry = scan_project(source_root).entries[0]
    destination_root = tmp_path / "destination"
    destination_root.mkdir()
    destination = destination_root / entry.relative_path
    destination.write_bytes(b"\xff\xfe\x80\x81invalid-utf8")
    item = QueueItem(
        entry,
        destination,
        conflict=True,
        conflict_action=ConflictPolicy.OVERWRITE,
    )
    store = SessionStore(tmp_path / "sessions.sqlite3")
    session_id = store.create_session(source_root, destination_root, [item])
    keyboard = FakeKeyboard()
    worker = TypingWorker(
        [item],
        Settings(typing_mode=TypingMode.INSTANT.value),
        session_id,
        store,
        source_root,
        destination_root,
        keyboard,
    )

    def open_destination(path, cancelled=None, workspace_file=None):
        keyboard.destination = path
        keyboard.line_ending = "\n"
        return path.resolve()

    worker.vscode.open_destination = open_destination
    worker.vscode.wait_for_active = lambda path, timeout, cancelled=None: None
    worker.destination_requested.connect(lambda path: worker.answer_destination("type"))
    finished = []
    worker.finished.connect(lambda success, message: finished.append((success, message)))

    worker.run()

    assert finished == [(True, "completed")]
    assert destination.read_text(encoding="utf-8") == "print('clean')\n"


def test_worker_reports_clear_error_when_resuming_corrupt_non_utf8_checkpoint(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "core.vscode.TYPING_WORKSPACE_ROOT", tmp_path / "typing-workspaces"
    )
    source_root = tmp_path / "source"
    source_root.mkdir()
    source_file = source_root / "main.py"
    source_file.write_text("x" * 150, encoding="utf-8")
    entry = scan_project(source_root).entries[0]
    destination_root = tmp_path / "destination"
    destination_root.mkdir()
    destination = destination_root / entry.relative_path
    destination.write_bytes(b"\xff\xfe\x80\x81")
    item = QueueItem(entry, destination)
    store = SessionStore(tmp_path / "sessions.sqlite3")
    session_id = store.create_session(source_root, destination_root, [item])
    store.update_file(session_id, "main.py", FileStatus.FAILED, typed_chars=50)
    store.retry_file(session_id, "main.py", resume_checkpoint=True)
    worker = TypingWorker(
        [item],
        Settings(typing_mode=TypingMode.INSTANT.value),
        session_id,
        store,
        source_root,
        destination_root,
        FakeKeyboard(),
    )
    worker.destination_requested.connect(lambda path: worker.answer_destination("type"))
    finished = []
    worker.finished.connect(lambda success, message: finished.append((success, message)))

    worker.run()

    assert finished[0][0] is False
    assert "UTF-8" in finished[0][1]
    assert "Restart From Beginning" in finished[0][1]
