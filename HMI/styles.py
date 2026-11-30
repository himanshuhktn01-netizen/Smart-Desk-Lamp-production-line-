"""Dark industrial visual theme shared by the HMI widgets."""

from __future__ import annotations

from PySide6.QtWidgets import QApplication, QWidget

INDUSTRIAL_STYLESHEET = """
QWidget { background-color: #111820; color: #e6edf3; font-family: "Segoe UI", "Arial", sans-serif; font-size: 13px; }
QMainWindow, QDialog { background-color: #111820; }
QFrame#sidebar { background-color: #17212b; border-right: 1px solid #293744; }
QLabel#brand { color: #f3f7fa; font-size: 19px; font-weight: 700; }
QLabel#subtle, QLabel#page_subtitle { color: #9eacb9; }
QLabel#page_title { color: #f3f7fa; font-size: 22px; font-weight: 700; }
QLabel#section_heading { color: #c8d6e0; font-size: 14px; font-weight: 700; }
QLabel#flow_arrow { color: #35b8d4; font-size: 22px; font-weight: 700; }
QLabel#node_heading { color: #e6edf3; font-weight: 700; }
QLabel#node_detail { color: #9eacb9; }
QFrame#bin_node { background: #17212b; border: 1px solid #2d3b47; border-radius: 6px; }
QLabel#status_value { color: #52d3a2; font-size: 16px; font-weight: 700; }
QLabel#notice { color: #e7bd60; background: #332b19; padding: 9px; border-radius: 5px; }
QLabel#error_banner { color: #ffe2e2; background: #612e35; padding: 9px; border-radius: 5px; }
QPushButton { color: #e6edf3; background: #263441; border: 1px solid #3b4b59; border-radius: 5px; padding: 8px 12px; }
QPushButton:hover { background: #334655; }
QPushButton:pressed { background: #1d2a35; }
QPushButton:disabled { color: #74818c; background: #1c252d; border-color: #2a353e; }
QPushButton#nav_button { text-align: left; padding: 10px 12px; background: transparent; border: 0; }
QPushButton#nav_button:checked { color: #ffffff; background: #263b4a; border-left: 3px solid #34c99a; }
QPushButton#primary { color: #071a15; background: #34c99a; border-color: #34c99a; font-weight: 700; }
QPushButton#primary:hover { background: #55dbb0; }
QPushButton#danger { color: white; background: #a63d48; border-color: #bd4d58; }
QPushButton#warning { color: #171208; background: #e7bd60; border-color: #e7bd60; }
QTableWidget { background: #17212b; alternate-background-color: #1c2833; border: 1px solid #2d3b47; gridline-color: #2d3b47; selection-background-color: #285348; selection-color: #ffffff; }
QProgressBar { background: #263441; border: 0; border-radius: 3px; }
QProgressBar::chunk { background: #32b9d1; border-radius: 3px; }
QHeaderView::section { color: #b6c2cc; background: #202d38; border: 0; border-bottom: 1px solid #354450; padding: 8px; font-weight: 600; }
QLineEdit, QComboBox, QSpinBox, QTextEdit { background: #17212b; border: 1px solid #394955; border-radius: 4px; padding: 6px; }
QScrollArea { border: 0; }
"""


def apply_industrial_theme(application: QApplication | QWidget) -> None:
    """Apply the shared theme to the application or a window."""

    application.setStyleSheet(INDUSTRIAL_STYLESHEET)