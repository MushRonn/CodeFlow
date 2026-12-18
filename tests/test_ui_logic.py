"""Headless Qt tests for selection logic and the scan worker.

These run with the offscreen platform plugin. They verify widget logic only;
they do not replace manual testing on a real Windows desktop.
"""

from __future__ import annotations

import os
import time
from dataclasses import replace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from core.scanner import scan_project  # noqa: E402
from core.hotkeys import GlobalHotkeys  # noqa: E402
from core.settings import Settings  # noqa: E402
from database.sessions import SessionStore  # noqa: E402
from tests.test_scanner import make_sample_project  # noqa: E402
from ui.main_window import MainWindow  # noqa: E402
from ui.project_explorer import COL_NAME, ProjectTree  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(app, monkeypatch, tmp_path):
    monkeypatch.setattr(Settings, "save", lambda self, path=None: None)
    win = MainWindow(Settings(), SessionStore(tmp_path / "sessions.sqlite3"), enable_hotkeys=False)
    yield win
    win.close()


def find_item(tree: ProjectTree, name: str):
    stack = [tree.invisibleRootItem()]
    while stack:
        node = stack.pop()
        for i in range(node.childCount()):
            child = node.child(i)
            if child.text(COL_NAME) == name:
                return child
            stack.append(child)
    raise AssertionError(name)


def test_tree_selection_and_tristate(app, tmp_path):
    src = make_sample_project(tmp_path / "p")
    result = scan_project(src)
    tree = ProjectTree()
    tree.populate(result, 30)

    selected = {e.relative_path.as_posix() for e in tree.selected_entries()}
    assert "assets/logo.png" not in selected          # binary is never selectable
    assert {"main.py", "src/app.py", "setup/setup.bat"} <= selected
    assert len(selected) == 7

    # Folder containing only a binary file has no checkbox.
    assets = find_item(tree, "assets")
    assert not (assets.flags() & Qt.ItemFlag.ItemIsUserCheckable)

    # Unchecking one file makes its folder partially checked.
    find_item(tree, "app.py").setCheckState(COL_NAME, Qt.CheckState.Unchecked)
    src_folder = find_item(tree, "src")
    assert src_folder.checkState(COL_NAME) == Qt.CheckState.PartiallyChecked
    assert "src/app.py" not in {e.relative_path.as_posix() for e in tree.selected_entries()}

    # Unchecking a folder unchecks everything beneath it.
    src_folder.setCheckState(COL_NAME, Qt.CheckState.Unchecked)
    assert not any(e.relative_path.parts[0] == "src" for e in tree.selected_entries())

    # Checking it again selects all children.
    src_folder.setCheckState(COL_NAME, Qt.CheckState.Checked)
    assert sum(1 for e in tree.selected_entries() if e.relative_path.parts[0] == "src") == 3

    tree.set_all_checked(False)
    assert tree.selected_entries() == []
    tree.set_all_checked(True)
    assert len(tree.selected_entries()) == 7


def test_tree_emits_selection_changed(app, tmp_path):
    src = make_sample_project(tmp_path / "p")
    tree = ProjectTree()
    tree.populate(scan_project(src), 30)
    hits: list[int] = []
    tree.selection_changed.connect(lambda: hits.append(1))
    find_item(tree, "main.py").setCheckState(COL_NAME, Qt.CheckState.Unchecked)
    assert hits


def test_background_scan_populates_window(app, window, tmp_path):
    src = make_sample_project(tmp_path / "p")
    window.explorer.set_paths(str(src), str(tmp_path / "d"))
    window._start_scan(str(src))
    deadline = time.time() + 10
    while window._thread is not None and time.time() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert window._thread is None
    assert window._result is not None
    assert len(window.explorer.tree.selected_entries()) == 7
    assert window.dashboard._cards["discovered"]._value.text() == "7"
    assert window.dashboard._cards["assets"]._value.text() == "1"
    assert window.explorer.prepare_button.isEnabled()


def test_wpm_change_updates_estimates(app, tmp_path):
    src = make_sample_project(tmp_path / "p")
    tree = ProjectTree()
    tree.populate(scan_project(src), 10)
    item = find_item(tree, "utils.py")
    slow = item.text(5)
    tree.set_wpm(150)
    assert item.text(5) != slow


def test_saving_settings_preserves_current_project_paths(window):
    window.explorer.set_paths("current-source", "current-destination")
    window.explorer.assets_check.setChecked(True)
    window._on_settings_saved(
        replace(
            window.settings,
            source_dir="stale-source",
            destination_dir="stale-destination",
            copy_assets=False,
            estimate_wpm=80,
        )
    )

    assert window.settings.source_dir == "current-source"
    assert window.settings.destination_dir == "current-destination"
    assert window.settings.copy_assets
    assert window.settings.estimate_wpm == 80


def test_f10_shows_hides_and_pauses_active_session(window):
    class Worker:
        def __init__(self):
            self.pauses = 0
            self.resumes = 0

        def pause(self):
            self.pauses += 1

        def resume(self):
            self.resumes += 1

        def stop(self):
            pass

    worker = Worker()
    window._typing_worker = worker
    window.queue_tab.set_running(True)

    window._on_hotkey("F10")

    assert window.isVisible()
    assert worker.pauses == 1
    assert window.queue_tab.is_paused

    window._on_hotkey("F10")

    assert not window.isVisible()
    assert worker.pauses == 1

    window._on_hotkey("F10")
    window._toggle_pause()

    assert not window.isVisible()
    assert worker.resumes == 1
    assert not window.queue_tab.is_paused


def test_f10_is_reserved_as_the_global_visibility_hotkey():
    assert GlobalHotkeys._HOTKEYS[4][0] == "F10"


def test_queue_disables_history_and_window_guards_mutations_while_typing(window):
    class RunningThread:
        pass

    window._typing_thread = RunningThread()
    window.queue_tab.set_running(True)

    assert not window.queue_tab.history_button.isEnabled()
    # Calling scan/prepare/history while typing must be ignored without clearing queue.
    sentinel = [object()]
    window._queue = sentinel
    window._start_scan("nonexistent")
    window._on_prepare()
    window._show_session_history()
    assert window._queue is sentinel
    window._typing_thread = None


def test_background_prepare_populates_queue_and_session(app, window, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    src = make_sample_project(tmp_path / "p")
    dst = tmp_path / "d"
    window.explorer.set_paths(str(src), str(dst))
    window._start_scan(str(src))
    deadline = time.time() + 10
    while window._thread is not None and time.time() < deadline:
        app.processEvents()
        time.sleep(0.01)

    monkeypatch.setattr(QMessageBox, "question", lambda *args, **kwargs: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, "information", lambda *args, **kwargs: QMessageBox.StandardButton.Ok)

    window._on_prepare()
    deadline = time.time() + 10
    while window._prepare_thread is not None and time.time() < deadline:
        app.processEvents()
        time.sleep(0.01)

    assert window._prepare_thread is None
    assert window._session_id is not None
    assert len(window._queue) == 7
    assert window._session_source_root == src
    assert window._session_destination_root == dst
    assert window.tabs.currentWidget() is window.queue_tab


def test_restore_session_queue_preserves_overwrite_for_pending_conflicts(window, tmp_path):
    from core.models import ConflictPolicy, FileStatus, QueueItem

    src = tmp_path / "src"
    src.mkdir()
    f = src / "a.py"
    f.write_text("x = 1\n", encoding="utf-8")
    dst = tmp_path / "dst"
    dst.mkdir()
    (dst / "a.py").write_text("old", encoding="utf-8")
    result = scan_project(src)
    item = QueueItem(
        result.entries[0],
        dst / "a.py",
        status=FileStatus.PENDING,
        conflict=True,
        conflict_action=ConflictPolicy.OVERWRITE,
    )
    sid = window.session_store.create_session(src, dst, [item])
    window._restore_session_queue(sid, result)

    assert len(window._queue) == 1
    assert window._queue[0].conflict is True
    assert window._queue[0].conflict_action is ConflictPolicy.OVERWRITE


def test_settings_tab_rejects_nonlocal_ollama_url_on_save(window, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args, **kwargs: warnings.append(args[2]))
    saved = []
    window.settings_tab.settings_saved.connect(saved.append)
    window.settings_tab.ollama_url_edit.setText("https://remote.example.com")
    window.settings_tab._save()

    assert warnings
    assert saved == []


def test_restore_session_queue_updates_explorer_tree_statuses(window, tmp_path):
    from core.models import FileStatus, QueueItem

    src = tmp_path / "src"
    src.mkdir()
    f = src / "a.py"
    f.write_text("x = 1\n", encoding="utf-8")
    dst = tmp_path / "dst"
    dst.mkdir()
    result = scan_project(src)
    window.explorer.set_scan_result(result, 30)
    item = QueueItem(result.entries[0], dst / "a.py", status=FileStatus.PENDING)
    sid = window.session_store.create_session(src, dst, [item])
    window.session_store.update_file(sid, "a.py", FileStatus.COMPLETED, typed_chars=6)

    window._restore_session_queue(sid, result)
    assert find_item(window.explorer.tree, "a.py").text(4) == "Completed"


def test_confirm_destination_ignores_stale_worker_after_stop(window, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    class FakeWorker:
        def __init__(self):
            self.decisions = []

        def answer_destination(self, decision: str) -> None:
            self.decisions.append(decision)

    worker = FakeWorker()
    window._typing_worker = worker
    window.show()

    def fake_exec(self):
        # Simulate typing worker stopping/cleaning up while modal dialog is open.
        window._typing_worker = None
        target_btn = next(
            btn for btn in self.buttons() if btn.text() == "Type into this file"
        )
        monkeypatch.setattr(QMessageBox, "clickedButton", lambda _self: target_btn)
        return 0

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    window._confirm_destination("C:\\dst\\a.py")

    assert worker.decisions == []
    assert window.isVisible()


def test_prepare_handles_empty_selection_and_active_worker(window, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    info_calls = []
    monkeypatch.setattr(QMessageBox, "information", lambda *args, **kwargs: info_calls.append(args[2]))
    window._on_prepare()
    assert info_calls == ["Select at least one file first."]
    assert window._prepare_thread is None

    # Active typing thread blocks preparation safely.
    sentinel = object()
    window._typing_thread = sentinel
    window._on_prepare()
    assert window._prepare_thread is None
    window._typing_thread = None


def test_prepare_with_existing_destination_files_and_assets(app, window, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    from core.models import ConflictPolicy, FileStatus

    src = make_sample_project(tmp_path / "p")
    dst = tmp_path / "d"
    dst.mkdir()
    (dst / "main.py").write_text("existing", encoding="utf-8")
    (dst / "assets").mkdir()
    (dst / "assets" / "logo.png").write_bytes(b"old-png")

    window.explorer.set_paths(str(src), str(dst))
    window.explorer.assets_check.setChecked(True)
    window._start_scan(str(src))
    deadline = time.time() + 10
    while window._thread is not None and time.time() < deadline:
        app.processEvents()
        time.sleep(0.01)

    def choose_button(label_prefix: str):
        def fake_exec(self):
            btn = next(b for b in self.buttons() if b.text().startswith(label_prefix))
            monkeypatch.setattr(QMessageBox, "clickedButton", lambda _s: btn)
            return 0
        return fake_exec

    monkeypatch.setattr(QMessageBox, "question", lambda *args, **kwargs: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, "information", lambda *args, **kwargs: QMessageBox.StandardButton.Ok)

    # First test cancelling at conflict dialog leaves queue empty.
    monkeypatch.setattr(QMessageBox, "exec", choose_button("Cancel"))
    window._on_prepare()
    assert window._prepare_thread is None
    assert window._queue == []

    # Now test Skip Existing / Skip Existing Assets, then repeated preparation with Overwrite.
    monkeypatch.setattr(QMessageBox, "exec", choose_button("Skip Existing"))
    window._on_prepare()
    deadline = time.time() + 10
    while window._prepare_thread is not None and time.time() < deadline:
        app.processEvents()
        time.sleep(0.01)
    first_sid = window._session_id
    assert first_sid is not None
    main_item = next(i for i in window._queue if i.entry.relative_path.as_posix() == "main.py")
    assert main_item.conflict_action is ConflictPolicy.SKIP
    assert main_item.status is FileStatus.SKIPPED

    monkeypatch.setattr(QMessageBox, "exec", choose_button("Overwrite Existing"))
    window._on_prepare()
    deadline = time.time() + 10
    while window._prepare_thread is not None and time.time() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert window._session_id is not None
    assert window._session_id != first_sid
    main_item_2 = next(i for i in window._queue if i.entry.relative_path.as_posix() == "main.py")
    assert main_item_2.conflict_action is ConflictPolicy.OVERWRITE
    assert main_item_2.status is FileStatus.PENDING
