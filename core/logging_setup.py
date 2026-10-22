"""Единая настройка логирования: консоль + файл data/jobbot.log.

Это технический лог процесса (для отладки). Бизнес-журнал действий
(что отправлено, кому, результат) пишется отдельно в БД через DB.log().
"""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from core.config import PROJECT_ROOT

_LOG_FILE = PROJECT_ROOT / "data" / "jobbot.log"


def setup_logging(level: int = logging.INFO) -> logging.Logger:
    _LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter(
        "%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S"
    )

    root = logging.getLogger()
    root.setLevel(level)
    # не плодим хендлеры при повторном вызове
    if not root.handlers:
        console = logging.StreamHandler()
        console.setFormatter(fmt)
        root.addHandler(console)

        fileh = RotatingFileHandler(
            _LOG_FILE, maxBytes=5_000_000, backupCount=3, encoding="utf-8"
        )
        fileh.setFormatter(fmt)
        root.addHandler(fileh)

    # приглушаем болтливые библиотеки
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("aiogram").setLevel(logging.INFO)
    logging.getLogger("telethon").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)

    return logging.getLogger("jobbot")
