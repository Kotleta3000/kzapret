"""Загрузка файлов: curl.exe (есть в Windows 10 1803+), запасной путь - urllib.

git больше не нужен: репозитории скачиваются архивом (zip) и распаковываются на месте.
"""
from __future__ import annotations

import shutil
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

_NO_WINDOW = 0x08000000


class NetError(Exception):
    def __init__(self, msg: str, not_found: bool = False):
        super().__init__(msg)
        self.not_found = not_found


def curl_path() -> Optional[str]:
    return shutil.which("curl")


def _curl_args(curl: str, url: str, timeout: int) -> list:
    return [
        curl, "-fsSL",
        "--ssl-no-revoke",            # schannel: не падать, если OCSP/CRL недоступны
        "--retry", "2",
        "--connect-timeout", "10",
        "--max-time", str(timeout),
        "-A", "kzapret",
        "-H", "Cache-Control: no-cache",
        url,
    ]


def fetch_bytes(url: str, timeout: int = 20) -> bytes:
    """Тело ответа. Бросает NetError (not_found=True для HTTP 404)."""
    curl = curl_path()
    if curl:
        try:
            p = subprocess.run(_curl_args(curl, url, timeout), capture_output=True,
                               creationflags=_NO_WINDOW, timeout=timeout + 30)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise NetError(str(exc)) from exc
        if p.returncode != 0:
            err = p.stderr.decode("utf-8", "replace").strip().splitlines()
            msg = err[-1] if err else f"curl exit code {p.returncode}"
            raise NetError(msg, not_found="404" in msg)
        return p.stdout
    # curl не найден (стоит только git) - стандартная библиотека
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "kzapret",
                                                   "Cache-Control": "no-cache"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        raise NetError(f"HTTP {exc.code}", not_found=exc.code == 404) from exc
    except Exception as exc:  # noqa: BLE001
        raise NetError(str(exc)) from exc


def fetch_text(url: str, timeout: int = 15) -> Optional[str]:
    try:
        return fetch_bytes(url, timeout).decode("utf-8", errors="replace")
    except NetError:
        return None


def download(url: str, dest: Path, timeout: int = 300) -> None:
    """Скачать в файл (бросает NetError)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(fetch_bytes(url, timeout))
