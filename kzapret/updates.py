"""Проверка и установка обновлений: kzapret, zapret, tg-ws-proxy.

Без git: репозитории скачиваются zip-архивом (curl) и накатываются поверх папки.
Манифест `.kzapret_manifest.json` (sha256 файлов, как они были в репозитории) позволяет
не затирать правки пользователя, если upstream этот файл не менял, и удалять файлы,
которые из репозитория убрали.
"""
from __future__ import annotations

import ast
import hashlib
import importlib.util
import io
import json
import re
import subprocess
import sys
import sysconfig
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from . import __version__, logger, net, paths, proxy_manager, zapret_manager
from .i18n import t

_NO_WINDOW = 0x08000000
EXIT_RESTART = 75  # код выхода «kzapret обновился, перезапусти меня» (ждёт kzapret.bat)

LogFn = Optional[Callable[[str], None]]

_TEXT_EXT = {".txt", ".bat", ".cmd", ".ini", ".lua", ".json", ".py", ".md", ".cfg", ".conf", ".ps1"}


@dataclass
class UpdateInfo:
    name: str
    current: Optional[str]
    latest: Optional[str]
    has_update: bool
    error: Optional[str] = None
    note: Optional[str] = None
    new_deps: List[str] = field(default_factory=list)


# ---------------------------------------------------------------- версии

def _ver_tuple(s: str) -> Optional[Tuple[int, ...]]:
    nums = re.findall(r"\d+", s or "")
    return tuple(int(n) for n in nums) if nums else None


def _is_newer(latest: str, cur: str) -> bool:
    a, b = _ver_tuple(latest), _ver_tuple(cur)
    if a is None or b is None:
        return latest != cur
    return a > b


def _fail(name: str, cur: Optional[str], latest: Optional[str]) -> UpdateInfo:
    return UpdateInfo(name, cur, latest, False, error=t("could not check the version"))


def check_kzapret() -> UpdateInfo:
    cur = __version__
    if (paths.ROOT / ".git").exists():
        # рабочая копия разработчика: zip-обновление затёрло бы правки
        return UpdateInfo("kzapret", cur, None, False,
                          note=t("dev checkout (.git found) - update it with git pull"))
    raw = net.fetch_text(paths.KZAPRET_VERSION_URL)
    m = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', raw or "")
    if not m:
        return _fail("kzapret", cur, None)
    latest = m.group(1).strip()
    return UpdateInfo("kzapret", cur, latest, _is_newer(latest, cur))


def check_zapret() -> UpdateInfo:
    cur = zapret_manager.version()
    raw = net.fetch_text(paths.ZAPRET_VERSION_URL)
    latest = raw.strip() if raw else None
    if cur is None or not latest:
        return _fail("zapret", cur, latest)
    return UpdateInfo("zapret", cur, latest, _is_newer(latest, cur))


def check_proxy(on_line: LogFn = None) -> UpdateInfo:
    """Версия из последнего релиза; если есть обновление - ещё и новые зависимости
    (дописываются в requirements.txt)."""
    cur = proxy_manager.version()
    latest = None
    raw = net.fetch_text(paths.PROXY_LATEST_API)
    if raw:
        try:
            tag = json.loads(raw).get("tag_name") or ""
            latest = tag.lstrip("vV").strip() or None
        except (json.JSONDecodeError, AttributeError):
            latest = None
    if cur is None or latest is None:
        return _fail("tg-ws-proxy", cur, latest)
    info = UpdateInfo("tg-ws-proxy", cur, latest, _is_newer(latest, cur))
    if info.has_update:
        try:
            files = _files_from_zip(_proxy_zip())
            info.new_deps = _sync_requirements(files, on_line)
        except Exception as exc:  # noqa: BLE001 - проверка зависимостей не должна ломать проверку версии
            logger.get("kzapret").warning("proxy deps check failed: %s", exc)
    return info


# ---------------------------------------------------------------- архивы

def _norm(rel: str, data: bytes) -> bytes:
    """.bat/.cmd всегда с CRLF: cmd.exe плохо переваривает LF (метки, goto)."""
    if rel.lower().endswith((".bat", ".cmd")):
        data = data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    return data


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _iter_zip(zf: zipfile.ZipFile):
    """(rel, info) без корневой папки `repo-main/`; мусорные пути отбрасываются."""
    for info in zf.infolist():
        if info.filename.endswith("/") or "/" not in info.filename:
            continue
        rel = info.filename.split("/", 1)[1]
        parts = rel.split("/")
        if not rel or rel.startswith("/") or ".." in parts or ":" in parts[0]:
            continue
        yield rel, info


def _download_zip(repo: str, name: str, on_line: LogFn) -> bytes:
    if on_line:
        on_line(t("Downloading {name} ...", name=name))
    return net.fetch_bytes(paths.archive_url(repo), timeout=300)


_proxy_zip_cache: Optional[bytes] = None


def _proxy_zip(fresh: bool = False) -> bytes:
    global _proxy_zip_cache
    if fresh or _proxy_zip_cache is None:
        _proxy_zip_cache = net.fetch_bytes(paths.archive_url(paths.PROXY_REPO), timeout=300)
    return _proxy_zip_cache


def sync_archive(
    zip_bytes: bytes,
    dest: Path,
    manifest: Path,
    *,
    skip: Tuple[str, ...] = (),
    keep: Callable[[str], bool] = lambda rel: False,
    stage: Tuple[str, ...] = (),
    on_line: LogFn = None,
) -> List[str]:
    """Накатывает архив на `dest`. Возвращает список файлов, которые не удалось записать.

    skip  - префиксы путей, которые не трогаем вообще;
    keep  - файлы, которые не перезаписываем, если уже существуют;
    stage - файлы, которые пишутся как `<имя>.new` (kzapret.bat не меняют на ходу).
    Логика для существующего файла (old - хэш из прошлой установки):
      совпал с архивом -> пропуск; пользователь правил, а upstream нет -> оставляем;
      иначе перезаписываем, а правленый текстовый файл сохраняем как `.kzapret.bak`.
    """
    try:
        old: Dict[str, str] = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        old = {}
    new: Dict[str, str] = {}
    failed: List[str] = []
    in_archive = set()

    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        for rel, info in _iter_zip(zf):
            low = rel.lower()
            if any(low.startswith(p) for p in skip):
                continue
            in_archive.add(rel)
            if keep(rel) and (dest / rel).exists():
                if rel in old:
                    new[rel] = old[rel]
                continue
            data = _norm(rel, zf.read(info))
            h = _sha(data)
            new[rel] = h
            target = dest / rel
            out = target.with_name(target.name + ".new") if rel in stage else target
            try:
                if target.exists():
                    local = target.read_bytes()
                    lh = _sha(local)
                    if lh == h:
                        continue
                    o = old.get(rel)
                    if o is not None and lh != o and h == o:
                        new[rel] = o          # правка пользователя, upstream не менялся
                        continue
                    if (o is None or lh != o) and len(local) < 1_000_000 \
                            and Path(rel).suffix.lower() in _TEXT_EXT:
                        bak = target.with_name(target.name + ".kzapret.bak")
                        bak.write_bytes(local)
                        if on_line:
                            on_line(t("Your edited {name} saved as {bak}",
                                      name=rel, bak=bak.name))
                target.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(data)
            except OSError:
                failed.append(rel)
                if rel in old:
                    new[rel] = old[rel]
                else:
                    new.pop(rel, None)

    # файлы, удалённые из репозитория (и не правленные локально)
    for rel, o in old.items():
        if rel in in_archive or rel in new:
            continue
        f = dest / rel
        try:
            if f.is_file() and _sha(f.read_bytes()) == o:
                f.unlink()
        except OSError:
            pass

    try:
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps(new, indent=0), encoding="utf-8")
    except OSError:
        pass
    return failed


def _report(failed: List[str], on_line: LogFn) -> bool:
    if failed and on_line:
        on_line(t("Files not updated (in use?): {files}", files=", ".join(failed[:8])))
    return not failed


# ---------------------------------------------------------------- zapret

_ZAPRET_KEEP = {
    "lists/ipset-all.txt", "lists/ipset-all.txt.backup",
    "utils/game_filter.enabled", "utils/youtube_ws.enabled",
}


def _zapret_keep(rel: str) -> bool:
    return rel in _ZAPRET_KEEP or (rel.startswith("lists/") and rel.endswith("-user.txt"))


def install_zapret(on_line: LogFn = None) -> bool:
    """Установка и обновление zapret - одно и то же: накат архива на папку."""
    try:
        data = _download_zip(paths.ZAPRET_REPO, "zapret-discord-youtube", on_line)
        failed = sync_archive(data, paths.ZAPRET_DIR, paths.ZAPRET_MANIFEST,
                              skip=(".github/",), keep=_zapret_keep, on_line=on_line)
    except (net.NetError, zipfile.BadZipFile) as exc:
        if on_line:
            on_line(t("Download failed: {err}", err=exc))
        return False
    return _report(failed, on_line)


update_zapret = install_zapret


# ---------------------------------------------------------------- tg-ws-proxy

def install_proxy(on_line: LogFn = None) -> bool:
    try:
        if on_line:
            on_line(t("Downloading {name} ...", name="tg-ws-proxy"))
        data = _proxy_zip(fresh=True)
        failed = sync_archive(data, paths.PROXY_DIR, paths.PROXY_MANIFEST,
                              skip=(".github/", "docs/", "packaging/", "tests/"),
                              on_line=on_line)
        _sync_requirements(_files_from_zip(data), on_line)
    except (net.NetError, zipfile.BadZipFile) as exc:
        if on_line:
            on_line(t("Download failed: {err}", err=exc))
        return False
    return _report(failed, on_line)


def update_proxy(on_line: LogFn = None) -> bool:
    """Обновление прокси + установка новых пакетов из requirements.txt в venv."""
    if not install_proxy(on_line):
        return False
    return install_requirements(on_line)


# ---------------------------------------------------------------- зависимости

# import-имя -> имя на PyPI для того, чего нет в pyproject прокси; всё остальное
# (неизвестное) автоматически не ставим - только предупреждаем.
_KNOWN_DISTS = {
    "cryptography": "cryptography", "certifi": "certifi", "httpx": "httpx",
    "h2": "h2", "psutil": "psutil", "pyperclip": "pyperclip", "PIL": "Pillow",
}
_PROXY_OWN = {"proxy", "ui", "utils", "windows", "macos", "linux"}


def _canon(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _req_name(line: str) -> Optional[str]:
    s = line.split("#", 1)[0].strip()
    m = re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", s)
    if not m or s.startswith(("-", "git+", "http")):
        return None
    return _canon(m.group(0))


def _is_stdlib(name: str) -> bool:
    names = getattr(sys, "stdlib_module_names", None)  # Python 3.10+
    if names is not None:
        return name in names
    if name in sys.builtin_module_names:
        return True
    try:
        spec = importlib.util.find_spec(name)
    except Exception:  # noqa: BLE001
        return False
    origin = (spec.origin or "") if spec else ""
    return bool(origin) and origin.startswith(sysconfig.get_paths()["stdlib"]) \
        and "site-packages" not in origin


class _Imports(ast.NodeVisitor):
    """Собирает импорты; те, что внутри try/except ImportError, считаются необязательными."""

    def __init__(self) -> None:
        self.required: set = set()
        self._optional = 0

    def _add(self, mod: str) -> None:
        if not self._optional:
            self.required.add(mod.split(".")[0])

    def visit_Import(self, node):  # noqa: N802
        for a in node.names:
            self._add(a.name)

    def visit_ImportFrom(self, node):  # noqa: N802
        if node.level == 0 and node.module:
            self._add(node.module)

    def visit_Try(self, node):  # noqa: N802
        def names(h):
            if h.type is None:
                return {"Exception"}
            return {n.id for n in ast.walk(h.type) if isinstance(n, ast.Name)}
        soft = any(names(h) & {"ImportError", "ModuleNotFoundError", "Exception"}
                   for h in node.handlers)
        self._optional += soft
        for n in node.body:
            self.visit(n)
        self._optional -= soft
        for part in (node.handlers, node.orelse, node.finalbody):
            for n in part:
                self.visit(n)

    visit_TryStar = visit_Try  # noqa: N815


def _files_from_zip(zip_bytes: bytes) -> Dict[str, bytes]:
    """Только то, что нужно для анализа зависимостей: pyproject.toml и proxy/**/*.py."""
    out: Dict[str, bytes] = {}
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        for rel, info in _iter_zip(zf):
            if rel == "pyproject.toml" or (rel.startswith("proxy/") and rel.endswith(".py")):
                out[rel] = zf.read(info)
    return out


def _files_from_disk() -> Dict[str, bytes]:
    out: Dict[str, bytes] = {}
    base = paths.PROXY_DIR
    pp = base / "pyproject.toml"
    if pp.is_file():
        out["pyproject.toml"] = pp.read_bytes()
    if (base / "proxy").is_dir():
        for f in (base / "proxy").rglob("*.py"):
            out[f.relative_to(base).as_posix()] = f.read_bytes()
    return out


def _declared(pyproject: bytes) -> Dict[str, List[str]]:
    """Имя пакета -> строки из `dependencies = [...]` в pyproject.toml прокси."""
    text = pyproject.decode("utf-8", errors="replace")
    m = re.search(r"(?ms)^dependencies\s*=\s*\[(.*?)^\]", text)
    out: Dict[str, List[str]] = {}
    for a, b in re.findall(r'"([^"\n]+)"|\'([^\'\n]+)\'', m.group(1) if m else ""):
        spec = a or b
        n = _req_name(spec)
        if n:
            out.setdefault(n, []).append(spec)
    return out


def _proxy_requirements(files: Dict[str, bytes]) -> Tuple[List[str], List[str]]:
    """(строки requirements, непонятные импорты).

    У tg-ws-proxy нет requirements.txt: зависимости лежат в pyproject.toml и включают
    GUI-библиотеки (трей), а kzapret запускает прокси headless. Поэтому берём только те
    пакеты, которые реально импортирует proxy/*.py.
    """
    declared = _declared(files.get("pyproject.toml", b""))
    own = set(_PROXY_OWN)
    mods: set = set()
    for rel, data in files.items():
        if not rel.endswith(".py"):
            continue
        try:
            v = _Imports()
            v.visit(ast.parse(data.decode("utf-8", errors="replace")))
            mods |= v.required
        except SyntaxError:
            continue
    lines: List[str] = []
    unknown: List[str] = []
    for m in sorted(mods):
        if m in own or _is_stdlib(m):
            continue
        key = _canon(m)
        if key in declared:
            lines += declared[key]
        elif m in _KNOWN_DISTS:
            lines.append(_KNOWN_DISTS[m])
        else:
            unknown.append(m)
    return lines, unknown


def _sync_requirements(files: Dict[str, bytes], on_line: LogFn = None) -> List[str]:
    """Дописывает в requirements.txt недостающие пакеты прокси. Возвращает их имена."""
    if not files:
        return []
    lines, unknown = _proxy_requirements(files)
    req = paths.REQUIREMENTS_FILE
    try:
        text = req.read_text(encoding="utf-8")
    except OSError:
        text = ""
    have = {n for n in (_req_name(ln) for ln in text.splitlines()) if n}
    add: List[str] = []
    for ln in lines:
        n = _req_name(ln)
        if n and n not in have:
            add.append(ln)
    # если для пакета несколько строк (маркеры платформ) - добавляем все, но имя пакета одно
    added_names = sorted({_req_name(ln) for ln in add if _req_name(ln)})
    if unknown and on_line:
        on_line(t("tg-ws-proxy imports not mapped to packages (install manually if it fails): {names}",
                  names=", ".join(unknown)))
    if not add:
        return []
    block = "\n# tg-ws-proxy (added by kzapret)\n" + "\n".join(add) + "\n"
    if text and not text.endswith("\n"):
        block = "\n" + block.lstrip("\n")
    try:
        with open(req, "a", encoding="utf-8", newline="\n") as f:
            f.write(block)
    except OSError as exc:
        if on_line:
            on_line(t("Could not update requirements.txt: {exc}", exc=exc))
        return []
    if on_line:
        on_line(t("New tg-ws-proxy dependencies added to requirements.txt: {names}",
                  names=", ".join(added_names)))
    return added_names


def sync_local_requirements(on_line: LogFn = None) -> List[str]:
    """То же по установленному прокси (после самообновления kzapret requirements.txt мог
    быть заменён версией из репозитория)."""
    if not proxy_manager.installed():
        return []
    return _sync_requirements(_files_from_disk(), on_line)


def install_requirements(on_line: LogFn = None) -> bool:
    """pip install -r requirements.txt в venv kzapret (им же запускается прокси)."""
    py = paths.python_for_proxy()
    if on_line:
        on_line(t("Installing packages from requirements.txt ..."))
    try:
        p = subprocess.run(
            [py, "-m", "pip", "install", "--disable-pip-version-check",
             "-r", str(paths.REQUIREMENTS_FILE)],
            capture_output=True, text=True, errors="replace",
            creationflags=_NO_WINDOW, timeout=900,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        if on_line:
            on_line(t("pip install failed: {err}", err=exc))
        return False
    out = (p.stdout + p.stderr).strip()
    logger.get("kzapret").info("pip install -r requirements.txt rc=%s\n%s", p.returncode, out)
    if p.returncode != 0:
        if on_line:
            tail = out.splitlines()[-1] if out else p.returncode
            on_line(t("pip install failed: {err}", err=tail))
        return False
    return True


# ---------------------------------------------------------------- kzapret

_KZAPRET_SKIP = (
    "kzapret.json", "logs/", "zapret/", "tg-ws-proxy/", ".venv/", ".python/", "tools/",
    ".git/", ".github/",
)


def update_kzapret(on_line: LogFn = None) -> bool:
    """Накат новой версии kzapret поверх папки. kzapret.bat кладётся как kzapret.bat.new
    (его подменяет сам батник после выхода). Настройки, логи, venv и репозитории обходов
    не трогаются. После успеха нужен перезапуск (код выхода EXIT_RESTART)."""
    try:
        data = _download_zip(paths.KZAPRET_REPO, "kzapret", on_line)
        failed = sync_archive(data, paths.ROOT, paths.KZAPRET_MANIFEST,
                              skip=_KZAPRET_SKIP, stage=("kzapret.bat",), on_line=on_line)
    except (net.NetError, zipfile.BadZipFile) as exc:
        if on_line:
            on_line(t("Download failed: {err}", err=exc))
        return False
    return _report(failed, on_line)
