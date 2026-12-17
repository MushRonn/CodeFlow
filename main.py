"""CodeFlow entry point."""

from __future__ import annotations

import hashlib
import logging
import sys
import sqlite3

if sys.version_info < (3, 10):
    sys.exit("CodeFlow requires Python 3.10 or newer.")

try:
    from PySide6.QtNetwork import QLocalServer, QLocalSocket
    from PySide6.QtWidgets import QApplication, QMessageBox
except ImportError:
    sys.exit("PySide6 is not installed. Run setup.bat (or: pip install -r requirements.txt).")

from core.logging_setup import configure_logging
from core.settings import APP_ROOT, Settings
from core.vscode import VSCodeError, recover_typing_workspaces
from database.sessions import SessionStore
from ui.main_window import MainWindow
from ui.theme import DARK_QSS

logger = logging.getLogger(__name__)


def _instance_server_name() -> str:
    digest = hashlib.sha256(str(APP_ROOT.resolve()).encode("utf-8")).hexdigest()[:16]
    return f"CodeFlow-Instance-{digest}"


def _notify_running_instance(server_name: str) -> bool:
    socket = QLocalSocket()
    socket.connectToServer(server_name)
    if not socket.waitForConnected(250):
        return False
    socket.write(b"SHOW\n")
    socket.waitForBytesWritten(250)
    socket.disconnectFromServer()
    return True


def _install_excepthook() -> None:
    previous = sys.excepthook

    def handle_exception(exc_type, exc_value, exc_traceback) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            previous(exc_type, exc_value, exc_traceback)
            return
        logger.critical(
            "Unhandled exception in CodeFlow",
            exc_info=(exc_type, exc_value, exc_traceback),
        )
        previous(exc_type, exc_value, exc_traceback)

    sys.excepthook = handle_exception


def main() -> int:
    configure_logging(APP_ROOT / "logs")
    _install_excepthook()
    app = QApplication(sys.argv)
    app.setApplicationName("CodeFlow")
    app.setStyle("Fusion")
    app.setStyleSheet(DARK_QSS)

    server_name = _instance_server_name()
    if _notify_running_instance(server_name):
        logger.info("CodeFlow is already running; brought existing window to front.")
        return 0

    instance_server = QLocalServer(app)
    if not instance_server.listen(server_name):
        QLocalServer.removeServer(server_name)
        if not instance_server.listen(server_name):
            logger.warning("Could not bind single-instance socket %s", server_name)

    try:
        recover_typing_workspaces()
    except (OSError, ValueError, VSCodeError) as exc:
        QMessageBox.critical(None, "CodeFlow recovery error", str(exc))
        return 1
    try:
        sessions = SessionStore()
    except (OSError, sqlite3.Error) as exc:
        QMessageBox.critical(None, "CodeFlow database error", str(exc))
        return 1
    window = MainWindow(Settings.load(), session_store=sessions)

    def on_second_instance() -> None:
        while instance_server.hasPendingConnections():
            conn = instance_server.nextPendingConnection()
            if conn is not None:
                conn.waitForReadyRead(100)
                conn.close()
        window.reveal_window()

    instance_server.newConnection.connect(on_second_instance)
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
