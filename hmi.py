"""Launch the operator HMI with all production services owned by its worker."""

from __future__ import annotations

import sys
from functools import partial
from pathlib import Path

SOURCE_ROOT = Path(__file__).resolve().parent / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from PySide6.QtWidgets import QApplication

from HMI.main_window import MainWindow
from HMI.styles import apply_industrial_theme
from HMI.workers import create_shared_hmi_services
from lampline.storage.database import DEFAULT_DATABASE_PATH


def main(argv: list[str] | None = None) -> int:
    """Create the application and launch the worker-backed operator window."""

    application = QApplication(argv if argv is not None else sys.argv)
    application.setApplicationName("Smart Lamp Production Line HMI")
    apply_industrial_theme(application)
    window = MainWindow(partial(create_shared_hmi_services, DEFAULT_DATABASE_PATH))
    application.aboutToQuit.connect(window.shutdown)
    window.show()
    return application.exec()


if __name__ == "__main__":
    raise SystemExit(main())