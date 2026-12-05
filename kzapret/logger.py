"""Файловые логи kzapret (папка logs/ рядом с kzapret.bat).

  logs/kzapret.log - команды и сообщения панели System, ошибки и падения приложения
  logs/zapret.log  - жизненный цикл zapret: команда запуска, весь вывод winws, код выхода
  logs/proxy.log   - вывод tg-ws-proxy

Файлы ротируются (1 МБ x 3 копии), чтобы не пухнуть.
"""
from __future__ import annotations

import ctypes
import logging
import logging.handlers
import platform
import sys
import threading
import traceback
from typing import Dict

from . import paths

_loggers: Dict[str, logging.Logger] = {}
_FMT = logging.Formatter("%(asctime)s %(levelname)-5s %(message)s", "%Y-%m-%d %H:%M:%S")


def get(name: str) -> logging.Logger:
    """Логгер, пишущий в logs/<name>.log (создаётся при первом обращении)."""
    lg = _loggers.get(name)
    if lg is not None:
        return lg
    lg = logging.getLogger(f"kzapret.{name}")
    lg.setLevel(logging.DEBUG)
    lg.propagate = False
    try:
        paths.LOG_DIR.mkdir(parents=True, exist_ok=True)
        h = logging.handlers.RotatingFileHandler(
            paths.LOG_DIR / f"{name}.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8"
        )
        h.setFormatter(_FMT)
        lg.addHandler(h)
    except OSError:  # нет прав / диск только для чтения - логи не должны ронять приложение
        lg.addHandler(logging.NullHandler())
    _loggers[name] = lg
    return lg


def _is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001
        return False


def start_session() -> None:
    """Шапка сессии + перехват необработанных исключений (в т.ч. из потоков)."""
    lg = get("kzapret")
    lg.info("=" * 60)
    lg.info("kzapret session start | python %s | %s | admin=%s",
            platform.python_version(), platform.platform(), _is_admin())
    lg.info("root: %s", paths.ROOT)

    def _hook(exc_type, exc, tb):
        lg.critical("Uncaught exception:\n%s", "".join(traceback.format_exception(exc_type, exc, tb)))
        sys.__excepthook__(exc_type, exc, tb)

    def _thread_hook(args):
        lg.critical("Uncaught exception in thread %s:\n%s", args.thread.name if args.thread else "?",
                    "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)))

    sys.excepthook = _hook
    threading.excepthook = _thread_hook


def exception(msg: str, exc: BaseException, name: str = "kzapret") -> None:
    get(name).error("%s\n%s", msg, "".join(traceback.format_exception(exc)))
