from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from core.vscode import (
    MAX_RETAINED_WORKSPACES,
    VSCodeController,
    VSCodeError,
    find_vscode_executable,
    is_process_running,
    recover_typing_workspaces,
)


def test_companion_extension_activates_immediately():
    package_path = Path(__file__).resolve().parents[1] / "vscode_extension" / "package.json"
    package = json.loads(package_path.read_text(encoding="utf-8"))
    assert "*" in package["activationEvents"]


class FakeKeyboard:
    def __init__(self) -> None:
        self.active = True
        self.shortcuts: list[str] = []

    def is_target_active(self, destination: Path) -> bool:
        return self.active

    def bind_target(self, destination: Path) -> bool:
        return self.active

    def focus_editor(self, destination: Path) -> None:
        return None

    def type_character(self, character: str) -> None:
        raise AssertionError("This test must not type characters.")

    def press_shortcut(self, shortcut: str) -> None:
        self.shortcuts.append(shortcut)


def test_missing_vscode_is_reported(monkeypatch, tmp_path):
    monkeypatch.setattr("core.vscode.shutil.which", lambda name: None)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "program files"))
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "program files x86"))
    with pytest.raises(VSCodeError, match="could not be found"):
        find_vscode_executable()


def test_open_destination_uses_separate_window_and_goto(tmp_path, monkeypatch):
    executable = tmp_path / "Code.exe"
    executable.touch()
    destination = tmp_path / "out" / "src" / "main.py"
    keyboard = FakeKeyboard()
    commands = []
    monkeypatch.setattr("core.vscode.find_vscode_executable", lambda configured="": executable)
    monkeypatch.setattr("core.vscode.subprocess.Popen", lambda args, **kwargs: commands.append(args))

    VSCodeController(keyboard).open_destination(destination)

    assert destination.parent.is_dir()
    assert commands[0][1:] == ["--new-window", "--goto", f"{destination.resolve()}:1:1"]


def test_open_destination_uses_typing_workspace(tmp_path, monkeypatch):
    executable = tmp_path / "Code.exe"
    executable.touch()
    destination = tmp_path / "out" / "main.py"
    workspace = tmp_path / "typing.code-workspace"
    workspace.touch()
    commands = []
    controller = VSCodeController(FakeKeyboard())
    monkeypatch.setattr("core.vscode.find_vscode_executable", lambda configured="": executable)
    monkeypatch.setattr("core.vscode.subprocess.Popen", lambda args, **kwargs: commands.append(args))
    controller.wait_for_active = lambda destination, timeout, cancelled=None: None

    controller.open_destination(destination, workspace_file=workspace)

    assert commands[0][1:] == [
        "--new-window",
        str(workspace),
        "--goto",
        f"{destination.resolve()}:1:1",
    ]


def test_typing_session_launches_with_editor_bridge_extension(tmp_path, monkeypatch):
    executable = tmp_path / "Code.exe"
    executable.touch()
    workspace_root = tmp_path / "workspaces"
    monkeypatch.setattr("core.vscode.TYPING_WORKSPACE_ROOT", workspace_root)
    destination = tmp_path / "out" / "main.py"
    commands = []
    controller = VSCodeController(FakeKeyboard())
    workspace = controller.begin_typing_session(tmp_path / "out", "bridge-session", False)
    activation_order = []
    controller.wait_for_active = (
        lambda destination, timeout, cancelled=None: activation_order.append("window")
    )
    controller._editor_bridge.wait_for_connection = (
        lambda timeout, cancelled=None: activation_order.append("bridge")
    )
    controller._editor_bridge.wait_for_editor = (
        lambda destination, timeout, cancelled=None: activation_order.append("editor")
    )
    monkeypatch.setattr("core.vscode.find_vscode_executable", lambda configured="": executable)
    launch_options = []

    def launch(args, **kwargs):
        commands.append(args)
        launch_options.append(kwargs)
        return None

    monkeypatch.setattr("core.vscode.subprocess.Popen", launch)

    try:
        controller.open_destination(destination, workspace_file=workspace)
        profile_index = commands[0].index("--user-data-dir")
        assert Path(commands[0][profile_index + 1]) == workspace.with_suffix(".user-data")
        extensions_index = commands[0].index("--extensions-dir")
        assert Path(commands[0][extensions_index + 1]) == workspace.with_suffix(".extensions")
        assert Path(commands[0][extensions_index + 1]).is_dir()
        assert list(Path(commands[0][extensions_index + 1]).iterdir()) == []
        profile_settings = json.loads(
            (
                workspace.with_suffix(".user-data")
                / "User"
                / "settings.json"
            ).read_text(encoding="utf-8")
        )
        assert profile_settings["chat.welcomePage.signIn.enabled"] is False
        assert profile_settings["chat.titleBar.signIn.enabled"] is False
        assert profile_settings["workbench.startupEditor"] == "none"
        assert profile_settings["workbench.welcomePage.experimentalOnboarding"] is False
        assert profile_settings["workbench.welcomePage.walkthroughs.openOnInstall"] is False
        assert profile_settings["workbench.secondarySideBar.defaultVisibility"] == "hidden"
        assert commands[0][1:profile_index] == [
            "--new-window",
            "--disable-workspace-trust",
            "--skip-welcome",
        ]
        assert commands[0][extensions_index + 2:extensions_index + 5] == [
            (
                "--extensionDevelopmentPath="
                + str(Path(__file__).resolve().parents[1] / "vscode_extension")
            ),
            str(workspace),
            "--goto",
        ]
        assert (
            json.loads(workspace.read_text(encoding="utf-8"))["settings"][
                "codeflow.editorBridgeLog"
            ]
            == str(workspace.with_suffix(".bridge.log"))
        )
        assert launch_options[0]["env"]["CODEFLOW_BRIDGE_PORT"].isdigit()
        assert launch_options[0]["env"]["CODEFLOW_BRIDGE_TOKEN"]
        assert launch_options[0]["env"]["CODEFLOW_BRIDGE_LOG"].endswith(".bridge.log")
        assert activation_order == ["bridge", "editor", "window"]

        next_destination = tmp_path / "out" / "next.py"
        controller.open_destination(next_destination, workspace_file=workspace)
        assert "--reuse-window" in commands[1]
        assert "--new-window" not in commands[1]
        assert commands[1][-3:] == [
            str(workspace),
            "--goto",
            f"{next_destination.resolve()}:1:1",
        ]
        assert activation_order[-3:] == ["bridge", "editor", "window"]
    finally:
        controller.restore_typing_session()


def test_save_verifies_exact_source_line_endings(tmp_path):
    destination = tmp_path / "out.py"
    destination.write_bytes(b"first\r\nsecond\r\n")
    keyboard = FakeKeyboard()

    VSCodeController(keyboard).save_and_verify(destination, "first\r\nsecond\r\n")

    assert keyboard.shortcuts == ["S"]


def test_save_rejects_changed_line_endings(tmp_path):
    destination = tmp_path / "out.py"
    destination.write_bytes(b"first\r\nsecond\r\n")
    with pytest.raises(VSCodeError, match="do not match"):
        VSCodeController(FakeKeyboard()).save_and_verify(
            destination, "first\nsecond\n", timeout=0.01
        )


def test_save_mismatch_reports_first_difference(tmp_path):
    destination = tmp_path / "out.py"
    destination.write_bytes(b"source\nwrong\n")
    with pytest.raises(VSCodeError) as error:
        VSCodeController(FakeKeyboard()).save_and_verify(
            destination, "source\nright\n", timeout=0.01
        )

    assert "First difference at character 7" in str(error.value)
    assert "source length 13, destination length 13" in str(error.value)


def test_typing_workspace_disables_editor_rewrites_and_restores_settings(
    tmp_path, monkeypatch
):
    import json

    workspace_root = tmp_path / "workspaces"
    monkeypatch.setattr("core.vscode.TYPING_WORKSPACE_ROOT", workspace_root)
    controller = VSCodeController(FakeKeyboard())
    workspace = controller.begin_typing_session(tmp_path / "destination", "session-1", True)
    controller.configure_typing_file("CRLF")

    document = json.loads(workspace.read_text(encoding="utf-8"))
    assert document["folders"] == [{"path": str((tmp_path / "destination").resolve())}]
    assert document["settings"]["editor.autoIndent"] == "none"
    assert document["settings"]["editor.autoClosingBrackets"] == "never"
    assert document["settings"]["editor.autoClosingQuotes"] == "never"
    assert document["settings"]["html.autoClosingTags"] is False
    assert document["settings"]["javascript.autoClosingTags"] is False
    assert document["settings"]["intelephense.shortOpenEchoAutoClose"] is False
    assert document["settings"]["chat.welcomePage.signIn.enabled"] is False
    assert document["settings"]["chat.titleBar.signIn.enabled"] is False
    assert document["settings"]["workbench.startupEditor"] == "none"
    assert document["settings"]["workbench.welcomePage.experimentalOnboarding"] is False
    assert document["settings"]["workbench.welcomePage.walkthroughs.openOnInstall"] is False
    assert document["settings"]["workbench.secondarySideBar.defaultVisibility"] == "hidden"
    assert document["settings"]["editor.formatOnType"] is False
    assert document["settings"]["[python]"]["editor.autoIndent"] == "none"
    assert document["settings"]["[php]"]["editor.autoClosingBrackets"] == "never"
    assert document["settings"]["editor.wordWrap"] == "on"
    assert document["settings"]["editor.smoothScrolling"] is True
    assert document["settings"]["window.title"] == "${activeEditorLong}"
    assert document["settings"]["codeflow.editorBridgePort"] == controller._editor_bridge.port
    assert document["settings"]["codeflow.editorBridgeToken"] == controller._editor_bridge.token
    assert document["settings"]["files.eol"] == "\r\n"

    controller.restore_typing_session()

    assert json.loads(workspace.read_text(encoding="utf-8"))["settings"] == {}
    assert not workspace.with_suffix(".owner.json").exists()


def test_typing_workspace_can_leave_cursor_behavior_unchanged(tmp_path, monkeypatch):
    import json

    monkeypatch.setattr("core.vscode.TYPING_WORKSPACE_ROOT", tmp_path / "workspaces")
    controller = VSCodeController(FakeKeyboard())
    workspace = controller.begin_typing_session(
        tmp_path / "destination", "session-2", False
    )

    settings = json.loads(workspace.read_text(encoding="utf-8"))["settings"]

    assert settings["editor.autoIndent"] == "none"
    assert "editor.wordWrap" not in settings
    assert "editor.cursorSurroundingLines" not in settings
    assert "editor.wordWrap" not in settings["[python]"]
    controller.restore_typing_session()


def test_startup_recovers_abandoned_typing_workspace(tmp_path, monkeypatch):
    import json

    root = tmp_path / "workspaces"
    root.mkdir()
    workspace = root / "codeflow-typing-abandoned.code-workspace"
    workspace.write_text(
        json.dumps({"folders": [{"path": str(tmp_path)}], "settings": {"editor.autoIndent": "none"}}),
        encoding="utf-8",
    )
    workspace.with_suffix(".owner.json").write_text(
        json.dumps({"pid": 2147483647}), encoding="utf-8"
    )
    monkeypatch.setattr("core.vscode.TYPING_WORKSPACE_ROOT", root)

    assert recover_typing_workspaces() == 1
    assert json.loads(workspace.read_text(encoding="utf-8"))["settings"] == {}
    assert not workspace.with_suffix(".owner.json").exists()


def test_startup_leaves_live_typing_workspace_alone(tmp_path, monkeypatch):
    root = tmp_path / "workspaces"
    root.mkdir()
    workspace = root / "codeflow-typing-active.code-workspace"
    workspace.write_text(
        json.dumps(
            {
                "folders": [{"path": str(tmp_path)}],
                "settings": {"editor.autoIndent": "none"},
            }
        ),
        encoding="utf-8",
    )
    workspace.with_suffix(".owner.json").write_text(
        json.dumps({"pid": os.getpid()}), encoding="utf-8"
    )
    monkeypatch.setattr("core.vscode.TYPING_WORKSPACE_ROOT", root)

    assert recover_typing_workspaces() == 0
    assert json.loads(workspace.read_text(encoding="utf-8"))["settings"] == {
        "editor.autoIndent": "none"
    }


def test_save_rejects_mismatched_destination_contents(tmp_path):
    destination = tmp_path / "out.py"
    destination.write_text("wrong", encoding="utf-8")
    with pytest.raises(VSCodeError, match="do not match"):
        VSCodeController(FakeKeyboard()).save_and_verify(
            destination, "expected", timeout=0.01
        )


def test_save_refuses_when_vscode_is_not_foreground(tmp_path):
    destination = tmp_path / "out.py"
    keyboard = FakeKeyboard()
    keyboard.active = False
    with pytest.raises(VSCodeError, match="lost focus"):
        VSCodeController(keyboard).save_and_verify(destination, "")


def test_document_verification_fails_closed_without_editor_bridge(tmp_path):
    with pytest.raises(VSCodeError, match="bridge is not active"):
        VSCodeController(FakeKeyboard()).verify_editor_document(
            tmp_path / "out.py",
            "expected",
        )


def test_document_verification_uses_configured_crlf_for_live_editor_text(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "core.vscode.TYPING_WORKSPACE_ROOT", tmp_path / "workspaces"
    )
    controller = VSCodeController(FakeKeyboard())
    controller.begin_typing_session(tmp_path / "destination", "crlf-session", False)
    controller.configure_typing_file("CRLF")
    verified = []
    controller._editor_bridge.verify_document = (
        lambda destination, expected_text, cancelled=None: verified.append(
            (destination, expected_text)
        )
    )

    try:
        controller.verify_editor_document(
            tmp_path / "destination" / "allowlist.php",
            "<?php\n",
        )
    finally:
        controller.restore_typing_session()

    assert verified == [
        (tmp_path / "destination" / "allowlist.php", "<?php\r\n")
    ]


def test_document_verification_keeps_lf_for_live_editor_text(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "core.vscode.TYPING_WORKSPACE_ROOT", tmp_path / "workspaces"
    )
    controller = VSCodeController(FakeKeyboard())
    controller.begin_typing_session(tmp_path / "destination", "lf-session", False)
    controller.configure_typing_file("LF")
    verified = []
    controller._editor_bridge.verify_document = (
        lambda destination, expected_text, cancelled=None: verified.append(
            (destination, expected_text)
        )
    )

    try:
        controller.verify_editor_document(
            tmp_path / "destination" / "main.py",
            "first\nsecond",
        )
    finally:
        controller.restore_typing_session()

    assert verified == [
        (tmp_path / "destination" / "main.py", "first\nsecond")
    ]


def test_recover_workspaces_removes_abandoned_profiles_and_prunes_old_files(
    tmp_path, monkeypatch
):
    root = tmp_path / "workspaces"
    root.mkdir()
    monkeypatch.setattr("core.vscode.TYPING_WORKSPACE_ROOT", root)

    # Create more clean old workspaces than MAX_RETAINED_WORKSPACES.
    for index in range(MAX_RETAINED_WORKSPACES + 3):
        ws = root / f"codeflow-typing-old-{index:02d}.code-workspace"
        ws.write_text(
            json.dumps({"folders": [{"path": str(tmp_path)}], "settings": {}}),
            encoding="utf-8",
        )
        ws.with_suffix(".bridge.log").write_text("log\n", encoding="utf-8")
        os.utime(ws, (1000 + index, 1000 + index))

    abandoned = root / "codeflow-typing-abandoned.code-workspace"
    abandoned.write_text(
        json.dumps({"folders": [{"path": str(tmp_path)}], "settings": {"a": 1}}),
        encoding="utf-8",
    )
    abandoned.with_suffix(".owner.json").write_text(
        json.dumps({"pid": 2147483647}), encoding="utf-8"
    )
    abandoned.with_suffix(".user-data").mkdir()
    abandoned.with_suffix(".extensions").mkdir()

    assert recover_typing_workspaces() == 1
    assert not abandoned.with_suffix(".user-data").exists()
    assert not abandoned.with_suffix(".extensions").exists()
    assert not (root / "codeflow-typing-old-00.code-workspace").exists()
    assert not (root / "codeflow-typing-old-00.bridge.log").exists()
    assert (
        root / f"codeflow-typing-old-{MAX_RETAINED_WORKSPACES + 2:02d}.code-workspace"
    ).exists()


def test_restore_retains_profile_while_vscode_process_is_running(
    tmp_path, monkeypatch
):
    root = tmp_path / "workspaces"
    monkeypatch.setattr("core.vscode.TYPING_WORKSPACE_ROOT", root)
    monkeypatch.setattr(
        "core.vscode.is_process_running", lambda process_id: process_id == 4242
    )
    controller = VSCodeController(FakeKeyboard())
    workspace = controller.begin_typing_session(
        tmp_path / "destination", "live-vscode-session", False
    )
    controller._typing_vscode_pid = 4242

    controller.restore_typing_session()

    assert json.loads(
        workspace.with_suffix(".owner.json").read_text(encoding="utf-8")
    ) == {"vscode_pid": 4242}
    assert workspace.with_suffix(".user-data").is_dir()
    assert workspace.with_suffix(".extensions").is_dir()
    assert json.loads(workspace.read_text(encoding="utf-8"))["settings"] == {}


def test_recovery_keeps_live_vscode_profile_and_clears_session_settings(
    tmp_path, monkeypatch
):
    root = tmp_path / "workspaces"
    root.mkdir()
    monkeypatch.setattr("core.vscode.TYPING_WORKSPACE_ROOT", root)
    monkeypatch.setattr(
        "core.vscode.is_process_running", lambda process_id: process_id == 4242
    )
    workspace = root / "codeflow-typing-live.code-workspace"
    workspace.write_text(
        json.dumps(
            {
                "folders": [{"path": str(tmp_path)}],
                "settings": {"editor.autoIndent": "none"},
            }
        ),
        encoding="utf-8",
    )
    workspace.with_suffix(".owner.json").write_text(
        json.dumps({"vscode_pid": 4242}), encoding="utf-8"
    )
    workspace.with_suffix(".user-data").mkdir()
    workspace.with_suffix(".extensions").mkdir()

    assert recover_typing_workspaces() == 1

    assert json.loads(workspace.read_text(encoding="utf-8"))["settings"] == {}
    assert json.loads(
        workspace.with_suffix(".owner.json").read_text(encoding="utf-8")
    ) == {"vscode_pid": 4242}
    assert workspace.with_suffix(".user-data").is_dir()
    assert workspace.with_suffix(".extensions").is_dir()


def test_is_process_running_distinguishes_live_and_exited_process():
    import subprocess
    import sys

    assert is_process_running(os.getpid())
    assert not is_process_running(0)
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=10)
    assert not is_process_running(proc.pid)
