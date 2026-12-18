"""Authenticated local bridge to verify VS Code's active editor document."""

from __future__ import annotations

import json
import logging
import os
import socket
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Callable

logger = logging.getLogger(__name__)


class EditorBridgeError(RuntimeError):
    """Raised when CodeFlow cannot verify the active VS Code document."""


@dataclass(frozen=True)
class EditorState:
    path: str | None
    text: str
    cursor_offset: int | None
    top_line: int | None = None


class VSCodeEditorBridge:
    """Small loopback-only request bridge used by the bundled VS Code extension."""

    def __init__(self) -> None:
        self._token = uuid.uuid4().hex
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(2)
        self._listener.settimeout(0.2)
        self.port = self._listener.getsockname()[1]
        self._connection: socket.socket | None = None
        self._reader_buffer = bytearray()
        self._conn_lock = threading.Lock()
        self._connection_ready = threading.Event()
        self._closed = threading.Event()
        self._request_lock = threading.Lock()
        self._thread = threading.Thread(
            target=self._accept_connections,
            name="codeflow-vscode-bridge",
            daemon=True,
        )
        self._thread.start()
        logger.info("VS Code editor bridge listening on 127.0.0.1:%d", self.port)

    @property
    def token(self) -> str:
        return self._token

    def close(self) -> None:
        self._closed.set()
        with self._conn_lock:
            self._connection_ready.clear()
            connection = self._connection
            self._connection = None
            self._reader_buffer = bytearray()
        if connection is not None:
            self._stop_connection(connection)
        self._listener.close()
        if self._thread.is_alive():
            self._thread.join(timeout=1)

    def _accept_connections(self) -> None:
        while not self._closed.is_set():
            try:
                connection, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                if not self._closed.is_set():
                    logger.exception("VS Code editor bridge listener failed")
                return
            connection.settimeout(0.5)
            try:
                connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            try:
                logger.info("Received VS Code editor bridge connection")
                hello = self._read_json_line(connection, bytearray(), 3.0)
                if (
                    hello.get("type") != "hello"
                    or hello.get("token") != self._token
                ):
                    raise EditorBridgeError("VS Code bridge authentication failed.")
                connection.sendall(
                    (json.dumps({"type": "ready", "token": self._token}) + "\n")
                    .encode("utf-8")
                )
                with self._conn_lock:
                    if self._closed.is_set():
                        connection.close()
                        return
                    old_connection = self._connection
                    self._connection = connection
                    self._reader_buffer = bytearray()
                    self._connection_ready.set()
                if old_connection is not None:
                    self._stop_connection(old_connection)
                logger.info("Authenticated VS Code editor bridge connected")
            except (EditorBridgeError, OSError, ValueError):
                logger.exception("Rejected VS Code editor bridge connection")
                connection.close()

    def _stop_connection(self, connection: socket.socket) -> None:
        try:
            connection.settimeout(0.2)
            connection.sendall(
                (
                    json.dumps({"type": "shutdown", "token": self._token})
                    + "\n"
                ).encode("utf-8")
            )
            self._read_json_line(connection, bytearray(), 0.2)
        except (OSError, TimeoutError, ValueError, EditorBridgeError):
            logger.debug("VS Code bridge shutdown handshake did not complete")
        try:
            connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            logger.debug("VS Code bridge connection already closed")
        connection.close()

    @staticmethod
    def _read_json_line(
        connection: socket.socket,
        buffer: bytearray,
        timeout: float,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, object]:
        deadline = time.monotonic() + timeout
        while True:
            if cancelled is not None and cancelled():
                raise EditorBridgeError("VS Code editor verification was cancelled.")
            newline = buffer.find(b"\n")
            if newline >= 0:
                raw = bytes(buffer[:newline])
                del buffer[:newline + 1]
                message = json.loads(raw.decode("utf-8"))
                if not isinstance(message, dict):
                    raise EditorBridgeError("VS Code bridge sent an invalid response.")
                return message
            if time.monotonic() >= deadline:
                raise TimeoutError("Timed out waiting for the VS Code editor bridge.")
            try:
                chunk = connection.recv(65536)
            except socket.timeout:
                continue
            if not chunk:
                raise EditorBridgeError("VS Code editor bridge disconnected.")
            buffer.extend(chunk)
            if len(buffer) > 16 * 1024 * 1024:
                raise EditorBridgeError("VS Code bridge response exceeded the size limit.")

    def wait_for_connection(
        self,
        timeout: float,
        cancelled: Callable[[], bool] | None = None,
    ) -> None:
        logger.info(
            "Waiting up to %.1f seconds for VS Code companion extension connection",
            timeout,
        )
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if cancelled is not None and cancelled():
                raise EditorBridgeError("VS Code editor activation was cancelled.")
            if self._connection_ready.wait(0.1):
                return
        logger.error(
            "VS Code companion extension did not connect within %.1f seconds",
            timeout,
        )
        raise EditorBridgeError(
            "The CodeFlow VS Code companion extension did not connect. "
            "No keyboard input was sent."
        )

    def _send_request(
        self,
        method: str,
        timeout: float,
        cancelled: Callable[[], bool] | None = None,
        **extra: object,
    ) -> dict[str, object]:
        with self._request_lock:
            with self._conn_lock:
                connection = self._connection
                reader_buffer = self._reader_buffer
                ready = self._connection_ready.is_set()
            if connection is None or not ready:
                raise EditorBridgeError("VS Code editor bridge is not connected.")
            request_id = uuid.uuid4().hex
            request: dict[str, object] = {
                "type": "request",
                "id": request_id,
                "token": self._token,
                "method": method,
                **extra,
            }
            try:
                connection.sendall((json.dumps(request) + "\n").encode("utf-8"))
                deadline = time.monotonic() + timeout
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 and b"\n" not in reader_buffer:
                        raise TimeoutError(
                            f"Timed out waiting for VS Code editor {method} response."
                        )
                    response = self._read_json_line(
                        connection,
                        reader_buffer,
                        max(0.0, remaining),
                        cancelled,
                    )
                    if response.get("token") != self._token:
                        raise EditorBridgeError(
                            "VS Code bridge response failed authentication."
                        )
                    if response.get("id") != request_id:
                        logger.warning(
                            "Ignoring stale VS Code editor response %s while "
                            "waiting for request %s",
                            response.get("id"),
                            request_id,
                        )
                        continue
                    if response.get("error"):
                        raise EditorBridgeError(str(response["error"]))
                    return response
            except TimeoutError:
                logger.warning(
                    "Timed out waiting for VS Code editor response %s; "
                    "keeping the authenticated bridge open",
                    request_id,
                )
                raise
            except (EditorBridgeError, OSError, ValueError):
                self._drop_connection(connection)
                raise

    def get_state(
        self,
        timeout: float = 1.0,
        cancelled: Callable[[], bool] | None = None,
    ) -> EditorState:
        response = self._send_request("state", timeout=timeout, cancelled=cancelled)
        path_value = response.get("path")
        text_value = response.get("text")
        cursor_value = response.get("cursorOffset")
        if path_value is not None and not isinstance(path_value, str):
            raise EditorBridgeError(
                "VS Code bridge returned an invalid document path."
            )
        if not isinstance(text_value, str):
            raise EditorBridgeError(
                "VS Code bridge returned invalid document text."
            )
        if cursor_value is not None and (
            not isinstance(cursor_value, int) or cursor_value < 0
        ):
            raise EditorBridgeError(
                "VS Code bridge returned an invalid caret position."
            )
        top_line_value = response.get("topLine")
        if top_line_value is not None and (
            not isinstance(top_line_value, int) or top_line_value < 0
        ):
            top_line_value = None
        return EditorState(path_value, text_value, cursor_value, top_line_value)

    def open_document(
        self,
        destination: Path,
        timeout: float = 2.0,
        cancelled: Callable[[], bool] | None = None,
        line: int | None = None,
        character: int | None = None,
        top_line: int | None = None,
    ) -> None:
        extra: dict[str, object] = {"path": str(destination.resolve())}
        if line is not None and character is not None:
            extra["line"] = line
            extra["character"] = character
        if top_line is not None:
            extra["topLine"] = top_line
        self._send_request(
            "open",
            timeout=timeout,
            cancelled=cancelled,
            **extra,
        )

    def _drop_connection(self, connection: socket.socket) -> None:
        with self._conn_lock:
            if self._connection is not connection:
                return
            logger.error("VS Code editor bridge connection was lost")
            self._connection = None
            self._connection_ready.clear()
            self._reader_buffer = bytearray()
        try:
            connection.close()
        except OSError:
            logger.debug("VS Code bridge socket already closed")

    def wait_for_editor(
        self,
        destination: Path,
        timeout: float,
        cancelled: Callable[[], bool] | None = None,
    ) -> EditorState:
        expected_path = os.path.normcase(str(destination.resolve()))
        started = time.monotonic()
        deadline = started + timeout
        last_state: EditorState | None = None
        last_open_attempt = 0.0
        last_open_conn: socket.socket | None = None
        while time.monotonic() < deadline:
            if cancelled is not None and cancelled():
                raise EditorBridgeError("VS Code editor verification was cancelled.")
            try:
                state = self.get_state(
                    timeout=min(0.5, max(0.05, deadline - time.monotonic())),
                    cancelled=cancelled,
                )
            except (EditorBridgeError, OSError, TimeoutError):
                if not self._connection_ready.wait(0.05):
                    continue
                time.sleep(0.05)
                continue
            last_state = state
            if state.path is not None and os.path.normcase(
                str(Path(state.path).resolve())
            ) == expected_path:
                logger.info(
                    "VS Code editor API confirmed active document %s (%d characters)",
                    destination,
                    len(state.text),
                )
                return state
            now = time.monotonic()
            with self._conn_lock:
                current_conn = self._connection
            if (
                current_conn is not None
                and now - started >= 0.3
                and (current_conn is not last_open_conn or now - last_open_attempt >= 1.5)
                and deadline - now > 0.1
            ):
                last_open_conn = current_conn
                last_open_attempt = now
                try:
                    self.open_document(
                        destination,
                        timeout=min(1.5, deadline - now),
                        cancelled=cancelled,
                    )
                except (EditorBridgeError, OSError, TimeoutError) as exc:
                    logger.debug(
                        "Direct VS Code open fallback for %s did not complete: %s",
                        destination,
                        exc,
                    )
            time.sleep(0.05)
        active_path = last_state.path if last_state is not None else "no active text editor"
        raise EditorBridgeError(
            f"VS Code did not activate the requested editor {destination}; "
            f"the active document was {active_path}. No keyboard input was sent."
        )

    def verify_document(
        self,
        destination: Path,
        expected_text: str,
        timeout: float = 1.5,
        cancelled: Callable[[], bool] | None = None,
    ) -> None:
        expected_path = os.path.normcase(str(destination.resolve()))
        expected_cursor = len(expected_text.encode("utf-16-le")) // 2
        deadline = time.monotonic() + timeout
        last_state: EditorState | None = None
        last_timeout: TimeoutError | None = None
        while time.monotonic() < deadline:
            if cancelled is not None and cancelled():
                raise EditorBridgeError("VS Code document verification was cancelled.")
            try:
                state = self.get_state(
                    timeout=min(0.5, max(0.05, deadline - time.monotonic())),
                    cancelled=cancelled,
                )
            except TimeoutError as exc:
                last_timeout = exc
                time.sleep(min(0.05, max(0, deadline - time.monotonic())))
                continue
            last_state = state
            if state.path is None or os.path.normcase(
                str(Path(state.path).resolve())
            ) != expected_path:
                raise EditorBridgeError(
                    f"Active VS Code editor changed while typing {destination}; "
                    f"active document: {state.path or 'none'}."
                )
            if state.text == expected_text and state.cursor_offset == expected_cursor:
                return
            if not expected_text.startswith(state.text):
                from core.vscode import describe_text_mismatch

                raise EditorBridgeError(
                    f"VS Code document diverged while typing {destination}. "
                    f"{describe_text_mismatch(expected_text, state.text)}"
                )
            time.sleep(0.01)

        actual = last_state.text if last_state is not None else ""
        from core.vscode import describe_text_mismatch

        timeout_detail = (
            f"Last bridge response: {last_timeout}. " if last_timeout else ""
        )
        raise EditorBridgeError(
            f"VS Code did not receive the submitted keyboard character in "
            f"{destination} within {timeout:.1f} seconds. "
            f"{timeout_detail}"
            f"{describe_text_mismatch(expected_text, actual)}"
        )
