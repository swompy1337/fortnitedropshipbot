"""Configure project-wide logging."""

from __future__ import annotations

import logging
import sys
from pathlib import Path


def setup_logging(level: str = "INFO", log_file: str | None = "logs/fdsbot.log") -> None:
    """Set up console + optional file logging.

    Idempotent — safe to call more than once.
    """
    root = logging.getLogger()
    if getattr(root, "_fdsbot_configured", False):
        return

    root.setLevel(level)
    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(fmt)
    root.addHandler(stream)

    if log_file:
        path = Path(log_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        file = logging.FileHandler(path, encoding="utf-8")
        file.setFormatter(fmt)
        root.addHandler(file)

    root._fdsbot_configured = True  # type: ignore[attr-defined]
