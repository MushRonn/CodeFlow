"""Dedicated HTML typing and VS Code editor-verification regression suite."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.editor_bridge import EditorBridgeError, EditorState
from core.models import FileStatus, QueueItem
from core.scanner import scan_project
from core.settings import Settings
from core.typing_engine import TypingMode
from core.vscode import VSCodeController
from database.sessions import SessionStore
from ui.workers import TypingWorker


class SimulatedHtmlKeyboard:
    """Simulates keyboard input into a VS Code editor buffer."""

    def __init__(self, auto_create_quotes: bool = False) -> None:
        self.destination: Path | None = None
        self.buffer = ""
        self.line_ending = "\n"
        self.auto_create_quotes = auto_create_quotes
        self.active_editor_path: Path | None = None

    def is_target_active(self, destination: Path) -> bool:
        return self.destination is not None and destination == self.destination

    def bind_target(self, destination: Path) -> bool:
        return self.is_target_active(destination)

    def focus_editor(self, destination: Path) -> None:
        return None

    def type_character(self, character: str) -> None:
        if character == "\n":
            self.buffer += self.line_ending
        else:
            self.buffer += character
        if self.auto_create_quotes and self.buffer.endswith('<html lang="'):
            # Simulates VS Code html.autoCreateQuotes inserting the closing quote.
            self.buffer += '"'

    def press_shortcut(self, shortcut: str) -> None:
        if shortcut == "A":
            self.buffer = ""
        elif shortcut == "S" and self.destination is not None:
            self.destination.write_text(self.buffer, encoding="utf-8", newline="")


def _run_html_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    filename: str,
    content: str,
    auto_create_quotes: bool = False,
) -> tuple[bool, str, Path, QueueItem]:
    monkeypatch.setattr(
        "core.vscode.TYPING_WORKSPACE_ROOT", tmp_path / "typing-workspaces"
    )
    source_root = tmp_path / "src"
    source_root.mkdir(exist_ok=True)
    source_file = source_root / filename
    source_file.write_text(content, encoding="utf-8", newline="")

    entry = scan_project(source_root).entries[0]
    destination_root = tmp_path / "dst"
    destination_root.mkdir(exist_ok=True)
    destination_file = destination_root / filename
    item = QueueItem(entry=entry, destination=destination_file)
    store = SessionStore(tmp_path / "sessions.sqlite3")
    session_id = store.create_session(source_root, destination_root, [item])
    keyboard = SimulatedHtmlKeyboard(auto_create_quotes=auto_create_quotes)

    def fake_open_destination(
        self: VSCodeController,
        destination: Path,
        cancelled=None,
        workspace_file=None,
    ) -> Path:
        keyboard.destination = destination
        keyboard.active_editor_path = destination
        keyboard.line_ending = self._typing_line_ending
        keyboard.buffer = destination.read_text(encoding="utf-8")
        return destination

    def fake_verify_editor_document(
        self: VSCodeController,
        destination: Path,
        expected_text: str,
        cancelled=None,
    ) -> None:
        editor_text = (
            expected_text.replace("\n", "\r\n")
            if self._typing_line_ending == "\r\n"
            else expected_text
        )
        state = EditorState(
            path=str(keyboard.active_editor_path) if keyboard.active_editor_path else None,
            text=keyboard.buffer,
            cursor_offset=len(keyboard.buffer.encode("utf-16-le")) // 2,
        )
        if state.text != editor_text or state.cursor_offset != len(editor_text.encode("utf-16-le")) // 2:
            from core.vscode import describe_text_mismatch

            raise EditorBridgeError(
                f"VS Code document diverged while typing {destination}. "
                f"{describe_text_mismatch(editor_text, state.text)}"
            )

    monkeypatch.setattr(VSCodeController, "open_destination", fake_open_destination)
    monkeypatch.setattr(
        VSCodeController, "verify_editor_document", fake_verify_editor_document
    )

    worker = TypingWorker(
        [item],
        Settings(estimate_wpm=150, typing_mode=TypingMode.INSTANT.value),
        session_id,
        store,
        source_root,
        destination_root,
        keyboard,
    )
    worker.destination_requested.connect(
        lambda _path: worker.answer_destination("type")
    )
    results: list[tuple[bool, str]] = []
    worker.finished.connect(lambda ok, msg: results.append((ok, msg)))
    worker.run()
    ok, msg = results[0]
    return ok, msg, destination_file, item


# Test A: Minimal HTML
def test_minimal_html_with_doctype_and_lang_attribute(tmp_path, monkeypatch):
    html = (
        "<!DOCTYPE html>\r\n"
        '<html lang="en">\r\n'
        "<head>\r\n"
        '  <meta charset="UTF-8">\r\n'
        "  <title>Minimal</title>\r\n"
        "</head>\r\n"
        "<body>\r\n"
        "  <h1>Hello</h1>\r\n"
        "</body>\r\n"
        "</html>\r\n"
    )
    ok, msg, dst, item = _run_html_worker(tmp_path, monkeypatch, "index.html", html)
    assert ok is True
    assert msg == "completed"
    assert item.status is FileStatus.COMPLETED
    assert dst.read_text(encoding="utf-8", newline="") == html


# Test B: Embedded CSS
def test_html_with_embedded_css(tmp_path, monkeypatch):
    html = (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        "  <style>\n"
        "    :root { --accent: #3d8bfd; --gap: 1rem; }\n"
        "    .card > .title { color: var(--accent); margin: var(--gap); }\n"
        "    @media (max-width: 768px) { .card { padding: 8px; } }\n"
        "    @keyframes fade { from { opacity: 0; } to { opacity: 1; } }\n"
        "  </style>\n"
        "</head>\n"
        "<body><div class=\"card\"><span class=\"title\">CSS</span></div></body>\n"
        "</html>\n"
    )
    ok, _, dst, item = _run_html_worker(tmp_path, monkeypatch, "styles.html", html)
    assert ok is True
    assert item.status is FileStatus.COMPLETED
    assert dst.read_text(encoding="utf-8", newline="") == html


# Test C: Embedded JavaScript
def test_html_with_embedded_javascript(tmp_path, monkeypatch):
    html = (
        "<!DOCTYPE html>\n"
        "<html>\n"
        "<body>\n"
        '  <button id="go">Run</button>\n'
        "  <script>\n"
        "    const state = { items: [1, 2, 3], ok: true };\n"
        "    async function load(id) {\n"
        "      const label = `Item #${id}`;\n"
        "      return { label, count: state.items.length };\n"
        "    }\n"
        "    document.getElementById('go').addEventListener('click', async () => {\n"
        "      await load(1);\n"
        "    });\n"
        "  </script>\n"
        "</body>\n"
        "</html>\n"
    )
    ok, _, dst, item = _run_html_worker(tmp_path, monkeypatch, "script.html", html)
    assert ok is True
    assert item.status is FileStatus.COMPLETED
    assert dst.read_text(encoding="utf-8", newline="") == html


# Test D: Mixed HTML, CSS, JavaScript, and PHP
def test_mixed_html_css_js_php_template(tmp_path, monkeypatch):
    template = (
        "<?php\n"
        "$title = 'Dashboard';\n"
        "$items = ['alpha', 'beta'];\n"
        "?>\n"
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        "  <title><?= htmlspecialchars($title, ENT_QUOTES) ?></title>\n"
        "  <style>.badge { color: #fff; }</style>\n"
        "</head>\n"
        '<body data-user="<?= $title ?>">\n'
        "  <?php foreach ($items as $name): ?>\n"
        '    <span class="badge"><?= $name ?></span>\n'
        "  <?php endforeach; ?>\n"
        "  <script>console.log(<?= json_encode($items) ?>);</script>\n"
        "</body>\n"
        "</html>\n"
    )
    ok, _, dst, item = _run_html_worker(tmp_path, monkeypatch, "template.php", template)
    assert ok is True
    assert item.status is FileStatus.COMPLETED
    assert dst.read_text(encoding="utf-8", newline="") == template


# Test E: Large HTML document
def test_large_html_document(tmp_path, monkeypatch):
    rows = "".join(
        f'      <tr data-id="{i}"><td>Row {i}</td><td>Value &amp; {i}</td></tr>\r\n'
        for i in range(250)
    )
    html = (
        "<!DOCTYPE html>\r\n"
        '<html lang="en">\r\n'
        "<head><title>Large</title></head>\r\n"
        "<body>\r\n"
        "  <table>\r\n"
        "    <tbody>\r\n"
        f"{rows}"
        "    </tbody>\r\n"
        "  </table>\r\n"
        "</body>\r\n"
        "</html>\r\n"
    )
    assert len(html) > 15_000
    ok, _, dst, item = _run_html_worker(tmp_path, monkeypatch, "large.html", html)
    assert ok is True
    assert item.status is FileStatus.COMPLETED
    assert dst.read_text(encoding="utf-8", newline="") == html


# Test F: Special characters
def test_html_special_characters_and_unicode(tmp_path, monkeypatch):
    html = (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<body>\n"
        '  <p data-q=\'single\' data-dq="double">A &amp; B &lt; C &gt; D — café 🚀</p>\n'
        "  <script>const s = `line1\nline2\\n\\t{ok}`;</script>\n"
        "</body>\n"
        "</html>\n"
    )
    ok, _, dst, item = _run_html_worker(tmp_path, monkeypatch, "special.html", html)
    assert ok is True
    assert item.status is FileStatus.COMPLETED
    assert dst.read_text(encoding="utf-8", newline="") == html


# Test G: Mixed CRLF and LF rejected safely
def test_mixed_crlf_and_lf_html_is_rejected_before_typing(tmp_path, monkeypatch):
    mixed = "<!DOCTYPE html>\r\n<html>\n<body>hi</body>\r\n</html>\n"
    ok, msg, _, item = _run_html_worker(tmp_path, monkeypatch, "mixed.html", mixed)
    assert ok is False
    assert item.status is FileStatus.FAILED
    assert "mixed" in msg.lower()


# Test H: VS Code HTML auto-edit settings & divergence detection
def test_typing_workspace_disables_html_auto_create_quotes_and_emmet(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "core.vscode.TYPING_WORKSPACE_ROOT", tmp_path / "typing-workspaces"
    )
    dst = tmp_path / "dst"
    dst.mkdir()
    controller = VSCodeController(SimulatedHtmlKeyboard())
    workspace = controller.begin_typing_session(dst, "html-session", follow_cursor=True)
    try:
        doc = json.loads(workspace.read_text(encoding="utf-8"))
        settings = doc["settings"]
        assert settings["html.autoCreateQuotes"] is False
        assert settings["html.autoClosingTags"] is False
        assert settings["html.format.enable"] is False
        assert settings["html.suggest.html5"] is False
        assert settings["emmet.showExpandedAbbreviation"] == "never"
        assert settings["emmet.showAbbreviationSuggestions"] is False
        assert settings["[html]"]["html.autoCreateQuotes"] is False
        assert settings["[html]"]["editor.autoClosingQuotes"] == "never"
    finally:
        controller.restore_typing_session()

    restored = json.loads(workspace.read_text(encoding="utf-8"))
    assert restored["settings"] == {}


def test_auto_create_quotes_divergence_is_detected_at_exact_character(tmp_path, monkeypatch):
    html = '<!DOCTYPE html>\r\n<html lang="en">\r\n</html>\r\n'
    ok, msg, _, item = _run_html_worker(
        tmp_path,
        monkeypatch,
        "index.html",
        html,
        auto_create_quotes=True,
    )
    assert ok is False
    assert item.status is FileStatus.FAILED
    assert "First difference at character 29" in msg
    assert "source length 29, destination length 30" in msg
