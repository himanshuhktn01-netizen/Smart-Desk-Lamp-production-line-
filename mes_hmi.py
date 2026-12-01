"""Launch the dedicated MES application independently of the operator HMI."""

from __future__ import annotations

import sys
from functools import partial
from pathlib import Path

SOURCE_ROOT = Path(__file__).resolve().parent / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from PySide6.QtWidgets import QApplication

from HMI.mes.main_window import MESMainWindow
from HMI.mes.workers import create_mes_runtime_services
from HMI.styles import apply_industrial_theme
from lampline.storage.database import DEFAULT_DATABASE_PATH


def main(argv: list[str] | None = None) -> int:
    """Create the MES application and launch its worker-backed window."""

    application = QApplication(argv if argv is not None else sys.argv)
    application.setApplicationName("Smart Lamp Production Line MES")
    apply_industrial_theme(application)
    window = MESMainWindow(partial(create_mes_runtime_services, DEFAULT_DATABASE_PATH))
    application.aboutToQuit.connect(window.shutdown)
    window.show()
    return application.exec()


if __name__ == "__main__":
    raise SystemExit(main())
