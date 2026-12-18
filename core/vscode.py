"""VS Code discovery, opening, and destination verification."""

from __future__ import annotations

import ctypes
import json
import logging
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from collections.abc import Callable

from .editor_bridge import EditorBridgeError, VSCodeEditorBridge
from .typing_engine import KeyboardBackend

logger = logging.getLogger(__name__)

TYPING_WORKSPACE_ROOT = (
    Path(__file__).resolve().parent.parent / "config" / "typing_workspaces"
)
_LANGUAGE_IDS = (
    "python", "php", "javascript", "javascriptreact", "typescript",
    "typescriptreact", "html", "css", "java", "c", "cpp", "csharp",
    "go", "rust", "ruby", "json", "xml", "yaml", "toml", "ini",
    "sql", "markdown", "plaintext", "bat", "shellscript", "powershell",
)
_EDITOR_AUTOMATION_SETTINGS: dict[str, object] = {
    "editor.autoIndent": "none",
    "editor.autoClosingBrackets": "never",
    "editor.autoClosingQuotes": "never",
    "editor.autoClosingComments": "never",
    "editor.autoClosingOvertype": "never",
    "editor.autoSurround": "never",
    "html.autoClosingTags": False,
    "html.autoCreateQuotes": False,
    "html.format.enable": False,
    "html.suggest.html5": False,
    "javascript.autoClosingTags": False,
    "typescript.autoClosingTags": False,
    "js/ts.autoClosingTags.enabled": False,
    "emmet.showExpandedAbbreviation": "never",
    "emmet.showAbbreviationSuggestions": False,
    "emmet.triggerExpansionOnTab": False,
    "editor.linkedEditing": False,
    "editor.formatOnType": False,
    "editor.formatOnPaste": False,
    "editor.formatOnSave": False,
    "editor.codeActionsOnSave": {},
    "editor.acceptSuggestionOnEnter": "off",
    "editor.suggestOnTriggerCharacters": False,
    "editor.quickSuggestions": False,
    "editor.inlineSuggest.enabled": False,
    "editor.tabCompletion": "off",
    "editor.snippetSuggestions": "none",
    "intelephense.shortOpenEchoAutoClose": False,
}
_EDITOR_TRACKING_SETTINGS: dict[str, object] = {
    "editor.wordWrap": "on",
    "editor.wrappingIndent": "same",
    "editor.cursorSurroundingLines": 3,
    "editor.cursorSurroundingLinesStyle": "default",
    "editor.smoothScrolling": True,
}
_TYPING_STARTUP_SETTINGS: dict[str, object] = {
    "chat.welcomePage.signIn.enabled": False,
    "chat.titleBar.signIn.enabled": False,
    "workbench.startupEditor": "none",
    "workbench.welcomePage.experimentalOnboarding": False,
    "workbench.welcomePage.walkthroughs.openOnInstall": False,
    "workbench.secondarySideBar.defaultVisibility": "hidden",
}


class VSCodeError(RuntimeError):
    """Raised when the requested VS Code operation cannot be completed."""


def _atomic_write_json(path: Path, document: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    try:
        temporary.write_text(json.dumps(document, indent=2), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


MAX_RETAINED_WORKSPACES = 10


def _remove_tree(path: Path | None) -> None:
    if path is not None and path.exists():
        shutil.rmtree(path, ignore_errors=True)


def _prune_old_workspace_artifacts(
    active_stems: set[str],
    just_recovered: set[Path],
) -> None:
    if not TYPING_WORKSPACE_ROOT.exists():
        return
    # Prune older clean workspace descriptors and bridge logs, retaining the latest ones for diagnostics.
    clean_workspaces: list[Path] = []
    for path in TYPING_WORKSPACE_ROOT.glob("codeflow-typing-*.code-workspace"):
        if path in just_recovered or path.stem in active_stems:
            continue
        if path.with_suffix(".owner.json").exists():
            continue
        clean_workspaces.append(path)
    clean_workspaces.sort(key=lambda item: item.stat().st_mtime, reverse=True)
    for stale in clean_workspaces[MAX_RETAINED_WORKSPACES:]:
        stale.with_suffix(".bridge.log").unlink(missing_ok=True)
        _remove_tree(stale.with_suffix(".user-data"))
        _remove_tree(stale.with_suffix(".extensions"))
        stale.unlink(missing_ok=True)


def recover_typing_workspaces() -> int:
    """Clear session-only editor overrides left by an interrupted CodeFlow run."""
    if not TYPING_WORKSPACE_ROOT.exists():
        return 0
    recovered = 0
    active_stems: set[str] = set()
    just_recovered: set[Path] = set()
    for path in sorted(TYPING_WORKSPACE_ROOT.glob("codeflow-typing-*.code-workspace")):
        owner_path = path.with_suffix(".owner.json")
        if owner_path.exists():
            try:
                owner = json.loads(owner_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise VSCodeError(
                    f"Could not inspect VS Code workspace owner {owner_path}: {exc}"
                ) from exc
            process_id = owner.get("pid") if isinstance(owner, dict) else None
            vscode_process_id = (
                owner.get("vscode_pid") if isinstance(owner, dict) else None
            )
            if (
                (process_id is not None and (
                    not isinstance(process_id, int) or process_id < 1
                ))
                or (vscode_process_id is not None and (
                    not isinstance(vscode_process_id, int) or vscode_process_id < 1
                ))
                or (process_id is None and vscode_process_id is None)
            ):
                raise VSCodeError(f"Invalid VS Code workspace owner file: {owner_path}")
            if process_id is not None and is_process_running(process_id):
                active_stems.add(path.stem)
                continue
            vscode_is_running = (
                vscode_process_id is not None
                and is_process_running(vscode_process_id)
            )
        else:
            vscode_is_running = False
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise VSCodeError(f"Could not recover VS Code workspace {path}: {exc}") from exc
        if not isinstance(document, dict) or not isinstance(document.get("folders"), list):
            raise VSCodeError(f"Could not recover invalid VS Code workspace {path}.")
        had_overrides = bool(document.get("settings")) or owner_path.exists()
        if document.get("settings"):
            document["settings"] = {}
            _atomic_write_json(path, document)
        if vscode_is_running:
            _atomic_write_json(owner_path, {"vscode_pid": vscode_process_id})
            active_stems.add(path.stem)
        else:
            if owner_path.exists():
                owner_path.unlink()
            _remove_tree(path.with_suffix(".user-data"))
            _remove_tree(path.with_suffix(".extensions"))
        if had_overrides:
            just_recovered.add(path)
            recovered += 1
    _prune_old_workspace_artifacts(active_stems, just_recovered)
    return recovered


def is_process_running(process_id: int) -> bool:
    if process_id < 1:
        return False
    if os.name != "nt":
        try:
            os.kill(process_id, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = (
        ctypes.c_ulong,
        ctypes.c_int,
        ctypes.c_ulong,
    )
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.GetExitCodeProcess.argtypes = (
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_ulong),
    )
    kernel32.GetExitCodeProcess.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
    kernel32.CloseHandle.restype = ctypes.c_int
    handle = kernel32.OpenProcess(0x1000, False, process_id)
    if not handle:
        return ctypes.get_last_error() == 5
    try:
        exit_code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return exit_code.value == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


_process_is_running = is_process_running


def find_vscode_executable(configured: str = "") -> Path:
    candidates: list[Path] = []
    if configured.strip():
        configured_path = Path(configured.strip().strip('"'))
        if configured_path.is_file():
            return configured_path
        located = shutil.which(configured.strip())
        if located:
            candidates.append(Path(located))

    for name in ("Code.exe", "code.exe"):
        located = shutil.which(name)
        if located:
            candidates.append(Path(located))

    local = Path(os.environ.get("LOCALAPPDATA", ""))
    program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    program_files_x86 = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
    candidates.extend(
        [
            local / "Programs" / "Microsoft VS Code" / "Code.exe",
            local / "Programs" / "Microsoft VS Code Insiders" / "Code - Insiders.exe",
            program_files / "Microsoft VS Code" / "Code.exe",
            program_files_x86 / "Microsoft VS Code" / "Code.exe",
        ]
    )
    for candidate in candidates:
        if candidate.is_file() and candidate.suffix.casefold() == ".exe":
            return candidate.resolve()
    raise VSCodeError(
        "Visual Studio Code could not be found. Install VS Code or set its "
        "Code.exe path in Settings."
    )


class VSCodeController:
    def __init__(
        self,
        keyboard: KeyboardBackend,
        executable: str = "",
        activation_timeout: float = 20.0,
    ) -> None:
        self.keyboard = keyboard
        self.executable = executable
        self.activation_timeout = activation_timeout
        self._typing_workspace: Path | None = None
        self._typing_owner: Path | None = None
        self._typing_settings: dict[str, object] = {}
        self._destination_root: Path | None = None
        self._editor_bridge: VSCodeEditorBridge | None = None
        self._typing_line_ending = "\n"
        self._bridge_log: Path | None = None
        self._typing_user_data_dir: Path | None = None
        self._typing_extensions_dir: Path | None = None
        self._typing_window_opened = False
        self._typing_vscode_pid: int | None = None

    @property
    def typing_workspace(self) -> Path | None:
        return self._typing_workspace

    def begin_typing_session(
        self,
        destination_root: Path,
        session_id: str,
        follow_cursor: bool,
    ) -> Path:
        safe_id = re.sub(r"[^A-Za-z0-9_-]", "", session_id)
        if not safe_id:
            raise ValueError("Typing session ID cannot be used as a workspace name.")
        workspace_path = TYPING_WORKSPACE_ROOT / (
            f"codeflow-typing-{safe_id}-{uuid.uuid4().hex}.code-workspace"
        )
        typing_user_data_dir = workspace_path.with_suffix(".user-data")
        typing_extensions_dir = workspace_path.with_suffix(".extensions")
        profile_settings_path = typing_user_data_dir / "User" / "settings.json"

        self._typing_workspace = workspace_path
        self._typing_owner = workspace_path.with_suffix(".owner.json")
        self._bridge_log = workspace_path.with_suffix(".bridge.log")
        self._typing_user_data_dir = typing_user_data_dir
        self._typing_extensions_dir = typing_extensions_dir
        self._typing_window_opened = False
        self._typing_vscode_pid = None
        self._bridge_log.unlink(missing_ok=True)
        self._destination_root = destination_root.resolve()
        self._editor_bridge = VSCodeEditorBridge()
        editor_settings = _EDITOR_AUTOMATION_SETTINGS.copy()
        self._typing_settings = {
            **_EDITOR_AUTOMATION_SETTINGS,
            **_TYPING_STARTUP_SETTINGS,
            "files.encoding": "utf8",
            "files.eol": "\n",
            "window.title": "${activeEditorLong}",
            "codeflow.editorBridgePort": self._editor_bridge.port,
            "codeflow.editorBridgeToken": self._editor_bridge.token,
            "codeflow.editorBridgeLog": str(self._bridge_log),
        }
        if follow_cursor:
            editor_settings.update(_EDITOR_TRACKING_SETTINGS)
            self._typing_settings.update(_EDITOR_TRACKING_SETTINGS)
        for language_id in _LANGUAGE_IDS:
            self._typing_settings[f"[{language_id}]"] = editor_settings.copy()
        try:
            typing_extensions_dir.mkdir(parents=True, exist_ok=True)
            _atomic_write_json(
                profile_settings_path, _TYPING_STARTUP_SETTINGS.copy()
            )
            _atomic_write_json(self._typing_owner, {"pid": os.getpid()})
            self._write_typing_workspace()
        except Exception:
            if self._editor_bridge is not None:
                self._editor_bridge.close()
                self._editor_bridge = None
            if self._typing_owner is not None:
                self._typing_owner.unlink(missing_ok=True)
            _remove_tree(typing_user_data_dir)
            _remove_tree(typing_extensions_dir)
            self._reset_session_state()
            raise
        return workspace_path

    def _reset_session_state(self) -> None:
        self._typing_workspace = None
        self._typing_owner = None
        self._typing_settings = {}
        self._bridge_log = None
        self._typing_user_data_dir = None
        self._typing_extensions_dir = None
        self._typing_window_opened = False
        self._typing_vscode_pid = None

    def configure_typing_file(self, line_ending: str) -> None:
        if self._typing_workspace is None:
            raise VSCodeError("The CodeFlow typing workspace has not been started.")
        if line_ending == "CRLF":
            eol = "\r\n"
        elif line_ending in {"LF", "none"}:
            eol = "\n"
        else:
            raise VSCodeError(
                f"VS Code cannot reproduce {line_ending} line endings exactly. "
                "Convert this source file to LF or CRLF, then rescan."
            )
        self._typing_line_ending = eol
        self._typing_settings["files.eol"] = eol
        self._write_typing_workspace()

    def _write_typing_workspace(self) -> None:
        if self._typing_workspace is None:
            raise VSCodeError("The CodeFlow typing workspace has not been started.")
        if self._destination_root is None:
            raise VSCodeError("The CodeFlow destination has not been configured.")
        document: dict[str, object] = {
            "name": self._destination_root.name,
            "folders": [{"path": str(self._destination_root)}],
            "settings": self._typing_settings.copy(),
        }
        _atomic_write_json(self._typing_workspace, document)

    def restore_typing_session(self) -> None:
        if self._typing_workspace is None:
            return
        try:
            document = json.loads(self._typing_workspace.read_text(encoding="utf-8"))
            if not isinstance(document, dict) or not isinstance(document.get("folders"), list):
                raise VSCodeError(
                    f"Could not restore invalid VS Code workspace {self._typing_workspace}."
                )
            document["settings"] = {}
            _atomic_write_json(self._typing_workspace, document)
            logger.info("Restored VS Code editor settings for %s", self._typing_workspace)
        finally:
            if self._editor_bridge is not None:
                self._editor_bridge.close()
                self._editor_bridge = None
            if self._typing_owner is not None and self._typing_owner.exists():
                if (
                    self._typing_vscode_pid is not None
                    and is_process_running(self._typing_vscode_pid)
                ):
                    _atomic_write_json(
                        self._typing_owner,
                        {"vscode_pid": self._typing_vscode_pid},
                    )
                else:
                    self._typing_owner.unlink(missing_ok=True)
                    _remove_tree(self._typing_user_data_dir)
                    _remove_tree(self._typing_extensions_dir)
            self._reset_session_state()

    def open_destination(
        self,
        destination: Path,
        cancelled: Callable[[], bool] | None = None,
        workspace_file: Path | None = None,
    ) -> Path:
        target = destination.resolve()
        logger.info("Opening destination file in VS Code: %s", target)
        target.parent.mkdir(parents=True, exist_ok=True)
        executable = find_vscode_executable(self.executable)
        try:
            command = [str(executable)]
            if self._editor_bridge is not None:
                command.append(
                    "--reuse-window" if self._typing_window_opened else "--new-window"
                )
                command.extend(["--disable-workspace-trust", "--skip-welcome"])
                if self._typing_user_data_dir is None:
                    raise VSCodeError(
                        "The isolated CodeFlow VS Code profile was not prepared."
                    )
                if self._typing_extensions_dir is None:
                    raise VSCodeError(
                        "The isolated CodeFlow VS Code extensions directory was not prepared."
                    )
                command.extend(
                    ["--user-data-dir", str(self._typing_user_data_dir)]
                )
                command.extend(
                    ["--extensions-dir", str(self._typing_extensions_dir)]
                )
                extension_path = (
                    Path(__file__).resolve().parent.parent / "vscode_extension"
                )
                if not (extension_path / "package.json").is_file():
                    raise VSCodeError(
                        f"CodeFlow's VS Code companion extension is missing: "
                        f"{extension_path}"
                    )
                command.append(f"--extensionDevelopmentPath={extension_path}")
            else:
                command.append("--new-window")
            if workspace_file is not None:
                command.append(str(workspace_file))
            command.extend(["--goto", f"{target}:1:1"])
            logger.info("Launching VS Code with arguments: %r", command[1:])
            environment = os.environ.copy()
            if self._editor_bridge is not None:
                environment["CODEFLOW_BRIDGE_PORT"] = str(self._editor_bridge.port)
                environment["CODEFLOW_BRIDGE_TOKEN"] = self._editor_bridge.token
                if self._bridge_log is not None:
                    environment["CODEFLOW_BRIDGE_LOG"] = str(self._bridge_log)
            process = subprocess.Popen(command, close_fds=True, env=environment)
            logger.info(
                "VS Code launch request submitted for %s (PID %s)",
                target,
                process.pid if process is not None else "unknown",
            )
        except OSError as exc:
            raise VSCodeError(f"Could not open VS Code: {exc}") from exc

        if self._editor_bridge is not None:
            try:
                self._editor_bridge.wait_for_connection(
                    self.activation_timeout, cancelled
                )
                self._editor_bridge.wait_for_editor(
                    target, self.activation_timeout, cancelled
                )
            except EditorBridgeError as exc:
                detail = str(exc)
                if self._bridge_log is not None and self._bridge_log.is_file():
                    try:
                        tail = self._bridge_log.read_text(
                            encoding="utf-8", errors="replace"
                        ).splitlines()[-20:]
                        if tail:
                            detail += "\nVS Code companion bridge log:\n" + "\n".join(tail)
                    except OSError as log_error:
                        logger.warning(
                            "Could not read VS Code companion bridge log %s: %s",
                            self._bridge_log,
                            log_error,
                        )
                raise VSCodeError(detail) from exc
            self._typing_window_opened = True
        self.wait_for_active(target, self.activation_timeout, cancelled)
        get_target_process_id = getattr(
            self.keyboard, "get_target_process_id", None
        )
        self._typing_vscode_pid = (
            get_target_process_id() if callable(get_target_process_id) else None
        )
        return target

    def verify_editor_document(
        self,
        destination: Path,
        expected_text: str,
        cancelled: Callable[[], bool] | None = None,
    ) -> None:
        if self._editor_bridge is None:
            raise VSCodeError(
                "The VS Code editor bridge is not active; keyboard input is unsafe."
            )
        editor_text = expected_text
        if self._typing_line_ending == "\r\n":
            editor_text = expected_text.replace("\n", "\r\n")
        try:
            self._editor_bridge.verify_document(
                destination,
                editor_text,
                cancelled=cancelled,
            )
        except EditorBridgeError as exc:
            raise VSCodeError(str(exc)) from exc

    def get_editor_state(
        self,
        cancelled: Callable[[], bool] | None = None,
    ) -> object | None:
        if self._editor_bridge is None:
            return None
        try:
            return self._editor_bridge.get_state(cancelled=cancelled)
        except (EditorBridgeError, OSError, TimeoutError):
            return None

    def open_and_restore_editor(
        self,
        destination: Path,
        line: int | None = None,
        character: int | None = None,
        top_line: int | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> None:
        if self._editor_bridge is None:
            raise VSCodeError("The VS Code editor bridge is not active.")
        try:
            self._editor_bridge.open_document(
                destination,
                timeout=min(5.0, self.activation_timeout),
                cancelled=cancelled,
                line=line,
                character=character,
                top_line=top_line,
            )
            self._editor_bridge.wait_for_editor(
                destination, self.activation_timeout, cancelled
            )
        except EditorBridgeError as exc:
            raise VSCodeError(str(exc)) from exc
        self.wait_for_active(destination, self.activation_timeout, cancelled)

    def wait_for_active(
        self,
        destination: Path,
        timeout: float,
        cancelled: Callable[[], bool] | None = None,
    ) -> None:
        logger.info(
            "Waiting up to %.1f seconds for VS Code window title to identify "
            "the exact active destination %s",
            timeout,
            destination.resolve(),
        )
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if cancelled is not None and cancelled():
                logger.warning(
                    "VS Code activation wait cancelled for %s", destination
                )
                raise VSCodeError("Typing stopped by the user.")
            if self.keyboard.bind_target(destination):
                logger.info("Target VS Code window is ready for %s", destination)
                return
            time.sleep(0.1)
        logger.error(
            "Timed out waiting for VS Code title to identify exact destination %s",
            destination.resolve(),
        )
        raise VSCodeError(
            f"VS Code did not identify the exact destination editor for "
            f"{destination}. "
            "Click the destination editor and retry."
        )

    def save_and_verify(
        self,
        destination: Path,
        expected_text: str,
        timeout: float = 10.0,
        cancelled: Callable[[], bool] | None = None,
    ) -> None:
        logger.info("Save started for destination %s", destination)
        if not self.keyboard.is_target_active(destination):
            raise VSCodeError("VS Code lost focus before the destination could be saved.")
        self.keyboard.press_shortcut("S")
        logger.info("Save shortcut submitted for %s; waiting for saved content", destination)
        deadline = time.monotonic() + timeout
        last_error: OSError | None = None
        last_mismatch = ""
        while time.monotonic() < deadline:
            if cancelled is not None and cancelled():
                logger.warning("Save verification cancelled for %s", destination)
                raise VSCodeError("Typing stopped by the user.")
            try:
                actual = destination.read_bytes().decode("utf-8-sig")
                if actual == expected_text:
                    logger.info(
                        "Save and exact content verification completed for %s "
                        "(%d characters)",
                        destination,
                        len(actual),
                    )
                    return
                if not last_mismatch:
                    last_mismatch = describe_text_mismatch(expected_text, actual)
            except OSError as exc:
                last_error = exc
            except UnicodeError as exc:
                last_mismatch = f"saved file is not valid UTF-8 ({exc})"
            time.sleep(0.1)
        detail = f" ({last_error})" if last_error else ""
        logger.error(
            "Save verification failed for %s after %.1f seconds: %s",
            destination,
            timeout,
            last_mismatch or last_error or "destination contents differ",
        )
        raise VSCodeError(
            f"Saved contents do not match the source for {destination}{detail}. "
            f"{last_mismatch} "
            "The file is left in place for review."
        )


def describe_text_mismatch(expected: str, actual: str) -> str:
    limit = min(len(expected), len(actual))
    offset = next(
        (index for index in range(limit) if expected[index] != actual[index]),
        limit,
    )
    expected_fragment = repr(expected[max(0, offset - 20):offset + 40])
    actual_fragment = repr(actual[max(0, offset - 20):offset + 40])
    return (
        f"First difference at character {offset}; "
        f"source length {len(expected)}, destination length {len(actual)}. "
        f"Source near difference: {expected_fragment}; "
        f"destination: {actual_fragment}."
    )
