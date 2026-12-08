"""Process-wide logging with bounded on-disk history."""

from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path


LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def configure_logging(project_root: Path | None = None) -> Path:
    """Configure console and rotating-file logging once and return the log path."""

    root = Path(project_root or os.getenv("YOMIAGE_RUNTIME_DIR") or Path(__file__).resolve().parent.parent)
    configured_path = root / os.getenv("LOG_FILE", "logs/yomiage.log")
    configured_path = configured_path.resolve()
    configured_path.parent.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger()
    if getattr(logger, "_yomiage_configured", False):
        return Path(getattr(logger, "_yomiage_log_path", configured_path))

    level_name = os.getenv("LOG_LEVEL", "INFO").strip().upper()
    level = getattr(logging, level_name, logging.INFO)
    formatter = logging.Formatter(LOG_FORMAT)

    console = logging.StreamHandler()
    console.setFormatter(formatter)
    file_handler = RotatingFileHandler(
        configured_path,
        maxBytes=max(1, int(os.getenv("LOG_MAX_BYTES", str(10 * 1024 * 1024)))),
        backupCount=max(1, int(os.getenv("LOG_BACKUP_COUNT", "5"))),
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)

    logger.setLevel(level)
    logger.addHandler(console)
    logger.addHandler(file_handler)
    logger._yomiage_configured = True
    logger._yomiage_log_path = str(configured_path)
    logging.captureWarnings(True)
    logging.getLogger(__name__).info("Logging initialized: %s", configured_path)
    return configured_path
