"""CodeFlow entry point."""

from __future__ import annotations

import sys
import sqlite3

if sys.version_info < (3, 10):
    sys.exit("CodeFlow requires Python 3.10 or newer.")

try:
    from PySide6.QtWidgets import QApplication, QMessageBox
except ImportError:
    sys.exit("PySide6 is not installed. Run setup.bat (or: pip install -r requirements.txt).")

from core.logging_setup import configure_logging
from core.settings import APP_ROOT, Settings
from core.vscode import VSCodeError, recover_typing_workspaces
from database.sessions import SessionStore
from ui.main_window import MainWindow
from ui.theme import DARK_QSS


def main() -> int:
    configure_logging(APP_ROOT / "logs")
    app = QApplication(sys.argv)
    app.setApplicationName("CodeFlow")
    app.setStyle("Fusion")
    app.setStyleSheet(DARK_QSS)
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
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
