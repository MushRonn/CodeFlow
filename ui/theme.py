"""Dark theme stylesheet."""

DARK_QSS = """
* { font-family: "Segoe UI", sans-serif; font-size: 10pt; }
QMainWindow, QWidget { background-color: #1e1f22; color: #dfe1e5; }
QTabWidget::pane { border: 1px solid #3a3d41; top: -1px; }
QTabBar::tab { background: #2b2d30; color: #9da0a8; padding: 8px 18px; border: 1px solid #3a3d41; border-bottom: none; }
QTabBar::tab:selected { background: #1e1f22; color: #ffffff; border-bottom: 2px solid #3d8bfd; }
QTabBar::tab:hover:!selected { color: #ffffff; }
QLineEdit, QPlainTextEdit, QSpinBox { background: #2b2d30; border: 1px solid #43464a; border-radius: 3px; padding: 4px; selection-background-color: #2f65ca; }
QLineEdit:focus, QPlainTextEdit:focus, QSpinBox:focus { border: 1px solid #3d8bfd; }
QPushButton { background: #3b3e43; border: 1px solid #4a4d52; border-radius: 3px; padding: 6px 14px; }
QPushButton:hover { background: #46494f; }
QPushButton:pressed { background: #2f3236; }
QPushButton:disabled { color: #6b6e75; background: #2b2d30; border-color: #35373b; }
QPushButton#primary { background: #2f65ca; border-color: #3d8bfd; color: #ffffff; }
QPushButton#primary:hover { background: #3a74e0; }
QPushButton#primary:disabled { background: #2b3a57; color: #78839a; border-color: #35435f; }
QTreeWidget, QTableWidget { background: #25272a; alternate-background-color: #2a2c30; border: 1px solid #3a3d41; gridline-color: #3a3d41; }
QTreeWidget::item:selected, QTableWidget::item:selected { background: #2f65ca; color: #ffffff; }
QHeaderView::section { background: #2b2d30; color: #c0c3ca; padding: 5px; border: none; border-right: 1px solid #3a3d41; border-bottom: 1px solid #3a3d41; }
QFrame#card { background: #2b2d30; border: 1px solid #3a3d41; border-radius: 6px; }
QLabel#cardTitle { color: #9da0a8; font-size: 9pt; }
QLabel#cardValue { color: #ffffff; font-size: 16pt; font-weight: 600; }
QLabel#muted { color: #9da0a8; }
QStatusBar { background: #2b2d30; color: #9da0a8; }
QCheckBox::indicator, QTreeView::indicator { width: 13px; height: 13px; border: 1px solid #8a8d94; border-radius: 2px; background: #2b2d30; }
QCheckBox::indicator:checked, QTreeView::indicator:checked { background: #3d8bfd; border-color: #3d8bfd; }
QCheckBox::indicator:indeterminate, QTreeView::indicator:indeterminate { background: #56688c; border-color: #8a8d94; }
QScrollBar:vertical { background: #25272a; width: 12px; }
QScrollBar::handle:vertical { background: #4a4d52; min-height: 24px; border-radius: 5px; }
QScrollBar:horizontal { background: #25272a; height: 12px; }
QScrollBar::handle:horizontal { background: #4a4d52; min-width: 24px; border-radius: 5px; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
QToolTip { background: #2b2d30; color: #dfe1e5; border: 1px solid #4a4d52; }
"""
