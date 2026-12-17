from __future__ import annotations

import json
import logging
import socket
import threading
from pathlib import Path

import pytest

from core.editor_bridge import EditorBridgeError, VSCodeEditorBridge
from core.vscode import VSCodeController


def test_bridge_logs_connection_timeout(caplog):
    bridge = VSCodeEditorBridge()
    try:
        with caplog.at_level(logging.ERROR, logger="core.editor_bridge"):
            with pytest.raises(EditorBridgeError, match="did not connect"):
                bridge.wait_for_connection(timeout=0)

        assert "did not connect within" in caplog.text
    finally:
        bridge.close()


def test_bridge_keeps_connection_after_slow_reply_and_ignores_stale_state(tmp_path):
    destination = tmp_path / "main.py"
    bridge = VSCodeEditorBridge()
    connection, stream = connect_fake_extension(bridge)

    def serve_delayed_state():
        first = json.loads(stream.readline().decode("utf-8"))
        second = json.loads(stream.readline().decode("utf-8"))
        for request, text in ((first, "stale"), (second, "current")):
            stream.write(
                (
                    json.dumps(
                        {
                            "id": request["id"],
                            "token": request["token"],
                            "path": str(destination.resolve()),
                            "text": text,
                            "cursorOffset": len(text),
                        }
                    )
                    + "\n"
                ).encode("utf-8")
            )
        stream.flush()

    server = threading.Thread(target=serve_delayed_state, daemon=True)
    server.start()

    try:
        with pytest.raises(TimeoutError, match="Timed out"):
            bridge.get_state(timeout=0.05)

        assert bridge._connection_ready.is_set()
        state = bridge.get_state(timeout=0.5)
        assert state.text == "current"
        assert state.cursor_offset == len("current")
    finally:
        bridge.close()
        stream.close()
        connection.close()


def connect_fake_extension(bridge: VSCodeEditorBridge):
    connection = socket.create_connection(("127.0.0.1", bridge.port), timeout=1)
    stream = connection.makefile("rwb")
    stream.write(
        (
            json.dumps({"type": "hello", "token": bridge.token}) + "\n"
        ).encode("utf-8")
    )
    stream.flush()
    ready = json.loads(stream.readline().decode("utf-8"))
    assert ready == {"type": "ready", "token": bridge.token}
    bridge.wait_for_connection(timeout=1)
    return connection, stream


def serve_state(stream, path, text, cursor_offset):
    while True:
        line = stream.readline()
        if not line:
            return
        request = json.loads(line.decode("utf-8"))
        if request.get("type") == "shutdown":
            stream.write(
                (
                    json.dumps(
                        {
                            "type": "shutdownAck",
                            "token": request["token"],
                        }
                    )
                    + "\n"
                ).encode("utf-8")
            )
            stream.flush()
            return
        stream.write(
            (
                json.dumps(
                    {
                        "id": request["id"],
                        "token": request["token"],
                        "path": str(path),
                        "text": text,
                        "cursorOffset": cursor_offset,
                    }
                )
                + "\n"
            ).encode("utf-8")
        )
        stream.flush()


def test_bridge_verifies_live_document_text_and_utf16_caret(tmp_path):
    destination = tmp_path / "main.js"
    expected = "a😀b\n"
    bridge = VSCodeEditorBridge()
    connection, stream = connect_fake_extension(bridge)
    server = threading.Thread(
        target=serve_state,
        args=(
            stream,
            destination.resolve(),
            expected,
            len(expected.encode("utf-16-le")) // 2,
        ),
        daemon=True,
    )
    server.start()

    try:
        bridge.verify_document(destination, expected, timeout=0.5)
    finally:
        bridge.close()
        stream.close()
        connection.close()


def test_bridge_rejects_document_that_did_not_receive_keyboard_input(tmp_path):
    destination = tmp_path / "main.py"
    bridge = VSCodeEditorBridge()
    connection, stream = connect_fake_extension(bridge)
    server = threading.Thread(
        target=serve_state,
        args=(stream, destination.resolve(), "par", 3),
        daemon=True,
    )
    server.start()

    try:
        with pytest.raises(EditorBridgeError, match="did not receive"):
            bridge.verify_document(destination, "partial", timeout=0.12)
    finally:
        bridge.close()
        stream.close()
        connection.close()


def test_bridge_stops_immediately_when_another_editor_is_active(tmp_path):
    bridge = VSCodeEditorBridge()
    connection, stream = connect_fake_extension(bridge)
    server = threading.Thread(
        target=serve_state,
        args=(stream, tmp_path / "other.py", "", 0),
        daemon=True,
    )
    server.start()

    try:
        with pytest.raises(EditorBridgeError, match="changed while typing"):
            bridge.verify_document(tmp_path / "target.py", "x", timeout=0.5)
    finally:
        bridge.close()
        stream.close()
        connection.close()


def test_controller_verifies_crlf_editor_from_normalized_source(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "core.vscode.TYPING_WORKSPACE_ROOT", tmp_path / "workspaces"
    )
    destination = tmp_path / "destination" / "allowlist.php"
    controller = VSCodeController(keyboard=None)
    controller.begin_typing_session(
        destination.parent, "crlf-editor-session", follow_cursor=False
    )
    controller.configure_typing_file("CRLF")
    bridge = controller._editor_bridge
    assert bridge is not None
    connection, stream = connect_fake_extension(bridge)
    server = threading.Thread(
        target=serve_state,
        args=(
            stream,
            destination.resolve(),
            "<?php\r\n",
            len("<?php\r\n".encode("utf-16-le")) // 2,
        ),
        daemon=True,
    )
    server.start()

    try:
        controller.verify_editor_document(destination, "<?php\n")
    finally:
        controller.restore_typing_session()
        stream.close()
        connection.close()


def test_bridge_wait_for_editor_requests_open_when_previous_file_is_active(tmp_path):
    first_file = tmp_path / "allowlist.php"
    second_file = tmp_path / "dashboard.php"
    bridge = VSCodeEditorBridge()
    connection, stream = connect_fake_extension(bridge)
    active_path = [first_file.resolve()]
    open_requests: list[str] = []

    def serve_multi_file():
        while True:
            line = stream.readline()
            if not line:
                return
            request = json.loads(line.decode("utf-8"))
            if request.get("type") == "shutdown":
                stream.write(
                    (
                        json.dumps({"type": "shutdownAck", "token": request["token"]})
                        + "\n"
                    ).encode("utf-8")
                )
                stream.flush()
                return
            if request.get("method") == "open":
                open_requests.append(request["path"])
                active_path[0] = Path(request["path"]).resolve()
                payload = {"id": request["id"], "token": request["token"], "ok": True}
            else:
                payload = {
                    "id": request["id"],
                    "token": request["token"],
                    "path": str(active_path[0]),
                    "text": "",
                    "cursorOffset": 0,
                }
            stream.write((json.dumps(payload) + "\n").encode("utf-8"))
            stream.flush()

    server = threading.Thread(target=serve_multi_file, daemon=True)
    server.start()

    try:
        state = bridge.wait_for_editor(second_file, timeout=2.0)
        assert Path(state.path).resolve() == second_file.resolve()
        assert open_requests == [str(second_file.resolve())]
    finally:
        bridge.close()
        stream.close()
        connection.close()


def test_bridge_read_json_line_reads_buffered_line_with_zero_timeout():
    buf = bytearray(b'{"type": "ready"}\n')
    message = VSCodeEditorBridge._read_json_line(None, buf, timeout=0)  # type: ignore[arg-type]
    assert message == {"type": "ready"}
    assert buf == bytearray()
