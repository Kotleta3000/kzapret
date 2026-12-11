"""Редактирование списков доменов zapret/lists/*.txt (без привязки к UI)."""
from __future__ import annotations

import urllib.parse
from pathlib import Path
from typing import List

from . import net, paths
from .i18n import t

# ipset-all.txt управляется командой /zapret ipset (on/off, заглушка/полный список),
# поэтому руками его не правим и не сбрасываем.
_EXCLUDED = {"ipset-all.txt"}


class ListError(Exception):
    """Ошибка операции со списком; текст уже переведён и готов к показу."""


def available() -> List[str]:
    """Имена всех *.txt в zapret/lists/ (парсится с диска, ничего не захардкожено)."""
    if not paths.ZAPRET_LISTS.is_dir():
        return []
    return sorted(
        p.name for p in paths.ZAPRET_LISTS.glob("*.txt")
        if p.name.lower() not in _EXCLUDED
    )


def _path(name: str) -> Path:
    for n in available():
        if n.lower() == name.lower():
            return paths.ZAPRET_LISTS / n
    raise ListError(t("Unknown list: {name}", name=name))


def read(name: str) -> List[str]:
    """Непустые строки списка; номер строки в UI = индекс + 1."""
    p = _path(name)
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise ListError(str(exc)) from exc
    return [ln.strip() for ln in text.splitlines() if ln.strip()]


def _write(name: str, lines: List[str]) -> None:
    p = _path(name)
    try:
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(lines) + ("\n" if lines else ""))
    except OSError as exc:
        raise ListError(str(exc)) from exc


def normalize(value: str) -> str:
    """Приводит ввод к виду записи в списке: example.com (без схемы/пути, lower-case)."""
    v = value.strip().lower()
    if "://" in v:
        v = v.split("://", 1)[1]
    for sep in ("/", "?", "#"):
        v = v.split(sep, 1)[0]
    v = v.rstrip(".")
    if not v:
        raise ListError(t("Empty value."))
    if any(ch.isspace() for ch in v):
        raise ListError(t("Value must not contain spaces."))
    return v


def add(name: str, value: str) -> str:
    entry = normalize(value)
    lines = read(name)
    if entry in (ln.lower() for ln in lines):
        raise ListError(t("Already in the list: {entry}", entry=entry))
    lines.append(entry)
    _write(name, lines)
    return entry


def delete(name: str, number: int) -> str:
    lines = read(name)
    if not 1 <= number <= len(lines):
        raise ListError(t("Number must be 1..{n}", n=len(lines)))
    removed = lines.pop(number - 1)
    _write(name, lines)
    return removed


def reset(name: str) -> None:
    """Сброс списка до «заводского»: скачать файл из оригинального репозитория Flowseal
    (curl, без git и без клонирования). Блокирующая функция - вызывать из потока."""
    target = _path(name)
    url = f"{paths.ZAPRET_RAW_URL}/lists/{urllib.parse.quote(target.name)}"
    try:
        data = net.fetch_bytes(url, timeout=30)
    except net.NetError as exc:
        if exc.not_found:
            raise ListError(t("{name} does not exist in the original repository.",
                              name=target.name)) from exc
        raise ListError(t("Download failed: {err}", err=exc)) from exc
    try:
        target.write_bytes(data)
    except OSError as exc:
        raise ListError(str(exc)) from exc
