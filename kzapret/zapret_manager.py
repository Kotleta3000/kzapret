"""Управление zapret: запуск winws с захватом логов, game filter, ipset, тесты."""
from __future__ import annotations

import ctypes
import os
import random
import re
import asyncio
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Callable, Dict, List, Optional

from . import logger, paths
from .process import ManagedProcess, run_capture

_NO_WINDOW = 0x08000000


# Ядро zapret: с версии 2.0.0 flowseal перешёл на zapret2 (winws2.exe).
# Старые сборки используют winws.exe — поддерживаем оба имени.
PROC_NAMES = ("winws2.exe", "winws.exe")


def winws_running() -> bool:
    for name in PROC_NAMES:
        try:
            out = subprocess.run(
                ["tasklist", "/FI", f"IMAGENAME eq {name}", "/NH"],
                capture_output=True, text=True, errors="replace", creationflags=_NO_WINDOW,
            ).stdout
        except Exception:  # noqa: BLE001
            continue
        if name in out.lower():
            return True
    return False


def kill_winws(wait: float = 5.0) -> None:
    """Снести любые winws2.exe/winws.exe и дождаться, пока реально умрут (иначе новый не стартует)."""
    if not winws_running():
        return
    cmd = ["taskkill", "/F", "/T"]
    for name in PROC_NAMES:
        cmd += ["/IM", name]
    subprocess.run(cmd, capture_output=True, creationflags=_NO_WINDOW)
    deadline = time.time() + wait
    while time.time() < deadline:
        if not winws_running():
            return
        time.sleep(0.2)


# Строка запуска во всех general*.bat:
#   start "zapret: %~n0" /min "%BIN%winws2.exe" --debug=0 ...
# (раньше был winws.exe). Убираем `start "..." /min`, чтобы процесс шёл в foreground.
_START_RE = re.compile(
    r'start\s+"[^"]*"(?:\s+/(?:min|max|b|wait|low|normal|high|abovenormal|belownormal|realtime))*'
    r'\s+("[^"]*winws2?\.exe")',
    re.IGNORECASE,
)
_RUN_BAT = paths.ZAPRET_DIR / ".kzapret_run.bat"
_DUMMY_IP = "203.0.113.113/32"


def installed() -> bool:
    return paths.ZAPRET_SERVICE.exists() and paths.ZAPRET_BIN.exists()


def _natural_key(name: str) -> str:
    return re.sub(r"\d+", lambda m: m.group(0).zfill(8), name)


def list_configs() -> List[str]:
    """Все батники-стратегии zapret: файлы, имя которых начинается с `general`
    (general.bat, general (ALT2).bat, ...), в том же порядке, что и сам zapret."""
    if not paths.ZAPRET_DIR.exists():
        return []
    bats = [
        p.name
        for p in paths.ZAPRET_DIR.glob("*.bat")
        if p.name.lower().startswith("general")
    ]
    return sorted(bats, key=_natural_key)


def resolve_config(name: str, configs: Optional[List[str]] = None) -> Optional[str]:
    """Имя стратегии из ввода пользователя -> точное имя батника.

    Принимает кавычки, любой регистр и имя без `.bat`.
    """
    configs = list_configs() if configs is None else configs
    name = name.strip().strip('"').strip("'").strip()
    if not name:
        return None
    low = name.lower()
    for cand in (low, low + ".bat"):
        for c in configs:
            if c.lower() == cand:
                return c
    return None


def version() -> Optional[str]:
    try:
        return paths.ZAPRET_VERSION_FILE.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


# ---------- game filter (файл utils/game_filter.enabled) ----------
# Формат service.bat 1.10.3+/2.x:   mode=all|tcp|udp  /  tcp=1024-65535  /  udp=1024-65535
# Старый формат (одна строка all|tcp|udp) service.bat тоже понимает.

_GF_DEFAULT_RANGE = "1024-65535"


def _read_gamefilter_file() -> Dict[str, str]:
    """Разбор файла так же, как :game_switch_status в service.bat."""
    out = {"mode": "off", "tcp": _GF_DEFAULT_RANGE, "udp": _GF_DEFAULT_RANGE}
    if not paths.GAME_FILTER_FLAG.exists():
        return out
    try:
        lines = paths.GAME_FILTER_FLAG.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return out
    for raw in lines:
        key, sep, val = raw.strip().partition("=")
        key, val = key.strip().lower(), val.strip()
        if key == "mode" and val.lower() in ("all", "tcp", "udp"):
            out["mode"] = val.lower()
        elif key == "all":
            out["mode"] = "all"
        elif key in ("tcp", "udp"):
            if not val:
                out["mode"] = key
            else:
                out[key] = val
    return out


def get_gamefilter() -> str:
    return _read_gamefilter_file()["mode"]


def set_gamefilter(mode: str) -> None:
    mode = mode.lower()
    if mode in ("off", "none", "disable", "disabled", ""):
        if paths.GAME_FILTER_FLAG.exists():
            paths.GAME_FILTER_FLAG.unlink()
        return
    if mode not in ("all", "tcp", "udp"):
        raise ValueError("gamefilter: ожидается off|tcp|udp|all")
    cur = _read_gamefilter_file()  # сохраняем свои диапазоны портов
    paths.ZAPRET_UTILS.mkdir(parents=True, exist_ok=True)
    paths.GAME_FILTER_FLAG.write_text(
        f"mode={mode}\ntcp={cur['tcp']}\nudp={cur['udp']}\n", encoding="ascii"
    )


# ---------- YouTube WS (файл utils/youtube_ws.enabled) ----------
# Отдельный профиль wssize для googlevideo (загрузка видео YouTube), service.bat -> пункт 7.
# Режимы объявлены в service.bat строками `call :youtube_ws_mode <имя> ...`.

_YT_WS_DEFAULT = "ws-disorder"          # так делает service.bat, если файла ещё нет
_YT_WS_FALLBACK_MODES = ["disabled", "ws-fake", "ws-disorder", "ws-disorder2"]
_YT_WS_MODE_RE = re.compile(r"^\s*call\s+:youtube_ws_mode\s+([A-Za-z][A-Za-z0-9-]*)\s*(?:\"|$)",
                            re.IGNORECASE | re.MULTILINE)


def youtube_ws_modes() -> List[str]:
    """Доступные режимы — из service.bat (на случай новых режимов), иначе известный набор."""
    try:
        text = paths.ZAPRET_SERVICE.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return list(_YT_WS_FALLBACK_MODES)
    found: List[str] = []
    for m in _YT_WS_MODE_RE.finditer(text):
        name = m.group(1).lower()
        if name not in found:
            found.append(name)
    return found or list(_YT_WS_FALLBACK_MODES)


def get_youtube_ws() -> str:
    if not paths.YOUTUBE_WS_FILE.exists():
        return _YT_WS_DEFAULT
    try:
        text = paths.YOUTUBE_WS_FILE.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return _YT_WS_DEFAULT
    for raw in text.splitlines():
        m = re.fullmatch(r"\s*mode=([A-Za-z][A-Za-z0-9-]*)\s*", raw)
        if m:
            return m.group(1).lower()
    return _YT_WS_DEFAULT


def set_youtube_ws(mode: str) -> str:
    """Записать режим. Возвращает каноничное имя режима. ValueError — если режима нет."""
    mode = mode.strip().strip('"').lower()
    modes = youtube_ws_modes()
    if mode in ("off", "none", "disable"):
        mode = "disabled"
    if mode not in modes:
        raise ValueError(f"youtube-ws: expected {'|'.join(modes)}")
    paths.ZAPRET_UTILS.mkdir(parents=True, exist_ok=True)
    paths.YOUTUBE_WS_FILE.write_text(f"mode={mode}\n", encoding="ascii")
    return mode


# ---------- ipset (lists/ipset-all.txt) ----------

def get_ipset_status() -> str:
    """none | loaded | any — по тому же признаку, что и service.bat."""
    if not paths.IPSET_FILE.exists():
        return "none"
    try:
        text = paths.IPSET_FILE.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "none"
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if len(lines) == 0:
        return "any"
    if any(_DUMMY_IP in ln for ln in lines):
        return "none"
    return "loaded"


def set_ipset(enabled: bool, log: Optional[Callable[[str], None]] = None) -> str:
    """on -> полный список (loaded, при необходимости качаем); off -> заглушка (none)."""
    def _say(m: str):
        if log:
            log(m)
    paths.ZAPRET_LISTS.mkdir(parents=True, exist_ok=True)
    if enabled:
        if get_ipset_status() == "loaded":
            return "loaded"
        _say("Скачиваю актуальный ipset-список...")
        try:
            req = urllib.request.Request(
                paths.IPSET_SERVICE_URL, headers={"Cache-Control": "no-cache", "User-Agent": "kzapret"}
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = resp.read()
            paths.IPSET_FILE.write_bytes(data)
            _say("ipset-список обновлён (loaded).")
        except Exception as exc:  # noqa: BLE001
            _say(f"Не удалось скачать список: {exc}. ipset оставлен как есть.")
        return get_ipset_status()
    else:
        # backup текущего (если loaded) и ставим заглушку
        if get_ipset_status() == "loaded":
            try:
                paths.IPSET_BACKUP.write_bytes(paths.IPSET_FILE.read_bytes())
            except OSError:
                pass
        paths.IPSET_FILE.write_text(_DUMMY_IP + "\n", encoding="ascii")
        return "none"

# ---------- обновление ipset-списка и hosts (как service.bat -> 9 / 10) ----------

def _http_download(url: str, timeout: int = 20) -> bytes:
    req = urllib.request.Request(
        url, headers={"Cache-Control": "no-cache", "User-Agent": "kzapret"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def update_ipset(log: Optional[Callable[[str], None]] = None) -> str:
    """Скачать свежий ipset-all.txt из репозитория flowseal (service.bat :ipset_update).

    Возвращает статус ipset после обновления ("loaded") или бросает исключение при ошибке.
    Как и в service.bat, успешное обновление переводит фильтр в режим loaded.
    """
    def _say(m: str):
        if log:
            log(m)

    before = get_ipset_status()
    if before != "loaded":
        _say(f"Внимание: после обновления ipset-фильтр сменится с '{before}' на 'loaded'.")
    _say("Скачиваю ipset-all...")
    data = _http_download(paths.IPSET_SERVICE_URL)
    if not data.strip():
        raise RuntimeError("репозиторий вернул пустой список")
    paths.ZAPRET_LISTS.mkdir(parents=True, exist_ok=True)
    tmp = paths.IPSET_FILE.with_name(paths.IPSET_FILE.name + ".kzapret_tmp")
    tmp.write_bytes(data)
    os.replace(tmp, paths.IPSET_FILE)
    n = len([ln for ln in data.decode("utf-8", errors="replace").splitlines() if ln.strip()])
    status = get_ipset_status()
    _say(f"ipset-список обновлён: {n} записей ({status}).")
    return status


_HOSTS_BEGIN = "# --- kzapret hosts begin (managed block, do not edit) ---"
_HOSTS_END = "# --- kzapret hosts end ---"


def _hosts_names(lines: List[str]) -> set:
    names = set()
    for ln in lines:
        body = ln.split("#", 1)[0].split()
        if len(body) >= 2:
            names.update(h.lower() for h in body[1:])
    return names


def update_hosts(log: Optional[Callable[[str], None]] = None) -> str:
    """Обновить системный hosts (service.bat :hosts_update).

    service.bat только открывает блокнот для ручного копирования; kzapret запущен от админа,
    поэтому применяет блок сам: между маркерами в конце файла (старый блок kzapret заменяется).
    Возвращает "uptodate" или "updated". При ошибке бросает исключение.
    """
    def _say(m: str):
        if log:
            log(m)

    _say("Проверка hosts-файла...")
    url = f"{paths.HOSTS_SERVICE_URL}?t={random.randrange(10**9, 10**10)}"
    repo_text = _http_download(url, timeout=15).decode("utf-8-sig", errors="replace")
    repo_lines = [ln.rstrip() for ln in repo_text.splitlines() if ln.strip()]
    if not repo_lines:
        raise RuntimeError("репозиторий вернул пустой hosts")

    hosts_path = paths.HOSTS_FILE
    try:
        raw = hosts_path.read_bytes()
    except OSError as exc:
        raise RuntimeError(f"не удалось прочитать {hosts_path}: {exc}") from exc
    cur = raw.decode("utf-8", errors="surrogateescape")

    # Актуален, если в hosts есть ВСЕ строки репозитория (service.bat проверяет только первую
    # и последнюю - так пропускаются изменения в середине списка). Пробелы нормализуем.
    def _norm(line: str) -> str:
        return " ".join(line.split())

    present = {_norm(ln) for ln in cur.splitlines()}
    if all(_norm(ln) in present for ln in repo_lines):
        _say("hosts-файл актуален.")
        return "uptodate"

    _say("hosts нужно обновить.")
    nl = "\r\n" if "\r\n" in cur else "\n"

    # убрать прежний блок kzapret
    lines = cur.splitlines()
    kept: List[str] = []
    skipping = False
    for ln in lines:
        if ln.strip() == _HOSTS_BEGIN:
            skipping = True
            continue
        if skipping:
            if ln.strip() == _HOSTS_END:
                skipping = False
            continue
        kept.append(ln)
    while kept and not kept[-1].strip():
        kept.pop()

    # дубликаты, добавленные вручную раньше, не трогаем — только предупреждаем
    wanted = _hosts_names(repo_lines)
    dups = [ln for ln in kept if not ln.lstrip().startswith("#")
            and _hosts_names([ln]) & wanted]
    if dups:
        _say(f"Внимание: в hosts уже есть {len(dups)} ручных записей тех же доменов "
             "(возможно, старые) - удалите их вручную:")
        for ln in dups[:10]:
            _say("  " + ln.strip())

    new_lines = kept + ["", _HOSTS_BEGIN] + repo_lines + [_HOSTS_END]
    new_text = nl.join(new_lines) + nl

    backup = hosts_path.with_name("hosts.kzapret.bak")
    try:
        backup.write_bytes(raw)
        hosts_path.write_bytes(new_text.encode("utf-8", errors="surrogateescape"))
    except PermissionError as exc:
        # без прав админа - сохраняем готовый блок для ручной вставки
        paths.LOG_DIR.mkdir(parents=True, exist_ok=True)
        manual = paths.LOG_DIR / "hosts_zapret.txt"
        manual.write_text(nl.join(repo_lines) + nl, encoding="utf-8")
        raise RuntimeError(
            f"нет прав на запись в hosts ({exc}). Готовый блок: {manual}"
        ) from exc
    _say(f"hosts обновлён ({len(repo_lines)} строк). Резервная копия: {backup.name}")
    try:
        subprocess.run(["ipconfig", "/flushdns"], capture_output=True, creationflags=_NO_WINDOW)
    except Exception:  # noqa: BLE001
        pass
    return "updated"


# ---------- запуск winws с захватом логов ----------

def _build_run_bat(config_name: str, debug: bool = False) -> str:
    """Берём оригинальный general*.bat и убираем `start /min`, чтобы winws шёл в foreground.

    debug=True добавляет `--debug=1` (подробный вывод winws2) - для /zapret diag.
    Возвращает текст получившегося батника (он же пишется в лог).
    """
    src = paths.ZAPRET_DIR / config_name
    text = src.read_text(encoding="utf-8", errors="replace")
    if not _START_RE.search(text):
        raise RuntimeError(
            f"Не нашёл строку запуска winws2.exe/winws.exe в {config_name} — формат конфига изменился."
        )
    patched = _START_RE.sub(r"\1 --debug=1" if debug else r"\1", text)
    _RUN_BAT.write_text(patched, encoding="utf-8")
    return patched


def _service_state(name: str) -> str:
    """Состояние Windows-службы по `sc query`: RUNNING / STOPPED / ... / '' (не установлена)."""
    try:
        out = subprocess.run(["sc", "query", name], capture_output=True, text=True,
                             errors="replace", creationflags=_NO_WINDOW).stdout
    except Exception:  # noqa: BLE001
        return ""
    m = re.search(r"STATE\s*:\s*\d+\s+(\w+)", out)
    return m.group(1).upper() if m else ""


def preflight(config_name: str) -> "tuple[List[str], List[str]]":
    """Проверка окружения перед запуском. Возвращает (проблемы, справочная информация)."""
    problems: List[str] = []
    info: List[str] = [f"zapret version: {version() or '?'}", f"config: {config_name}"]

    try:
        is_admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001
        is_admin = True  # не Windows / не смогли проверить - не ругаемся
    info.append(f"admin: {is_admin}")
    if not is_admin:
        problems.append("kzapret запущен не от администратора - WinDivert не загрузится")

    try:
        text = (paths.ZAPRET_DIR / config_name).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return [f"не удалось прочитать {config_name}: {exc}"], info

    m = _START_RE.search(text)
    exe = re.search(r"winws2?\.exe", m.group(1), re.IGNORECASE).group(0).lower() if m else "winws2.exe"
    info.append(f"engine: {exe}")

    need = [(paths.ZAPRET_BIN / exe, f"bin\\{exe}")]
    for fname in ("WinDivert.dll", "WinDivert64.sys"):
        need.append((paths.ZAPRET_BIN / fname, f"bin\\{fname}"))
    if exe.lower() == "winws2.exe":
        need.append((paths.ZAPRET_BIN / "cygwin1.dll", "bin\\cygwin1.dll"))
    dirs = {"BIN": (paths.ZAPRET_BIN, "bin"), "LISTS": (paths.ZAPRET_LISTS, "lists"),
            "LUA": (paths.ZAPRET_DIR / "lua", "lua")}
    for var, fname in sorted(set(re.findall(r'%(BIN|LISTS|LUA)%([^"\s^%]+)', text))):
        base, label = dirs[var]
        if fname.lower() == exe.lower() or fname.lower().endswith("-user.txt"):
            continue  # exe проверен выше, user-списки service.bat создаёт сам
        need.append((base / fname, f"{label}\\{fname}"))
    seen = set()
    for path, label in need:
        if label in seen:
            continue
        seen.add(label)
        if not path.exists():
            problems.append(f"нет файла {label} - выполните /zapret update (или переустановите zapret)")
        elif path.stat().st_size == 0:
            problems.append(f"файл {label} пустой")

    if _service_state("zapret") == "RUNNING":
        problems.append("установлена и работает служба Windows 'zapret' - она конфликтует "
                        "(service.bat -> Remove Services)")
    for other in ("GoodbyeDPI", "winws1", "winws2"):
        if _service_state(other) == "RUNNING":
            problems.append(f"работает служба '{other}' - остановите её перед запуском")
    info.append(f"WinDivert driver: {_service_state('WinDivert') or 'not loaded'}")
    return problems, info


class ZapretRuntime:
    def __init__(self):
        self.proc = ManagedProcess("zapret")
        self.current_config: Optional[str] = None
        self.started_at: float = 0.0
        self.output_lines: int = 0       # сколько строк вывода успел выдать текущий запуск

    @property
    def running(self) -> bool:
        return self.proc.running

    @property
    def uptime(self) -> float:
        return time.time() - self.started_at if self.started_at else 0.0

    async def start(self, config_name: str, on_line: Callable[[str], None],
                    on_exit: Optional[Callable[[Optional[int]], None]] = None) -> None:
        log = logger.get("zapret")
        await self.stop()
        # winws отказывается стартовать, если уже есть копия с тем же фильтром —
        # сносим любые висящие winws (от старого запуска / прошлой сессии) и ждём смерти.
        kill_winws()
        log.info("=" * 60)
        log.info("START %s", config_name)
        problems, info = preflight(config_name)
        for line in info:
            log.info("preflight: %s", line)
        for line in problems:
            log.warning("preflight PROBLEM: %s", line)
        for line in problems:
            on_line(f"[kzapret] ! {line}")
        patched = _build_run_bat(config_name)
        log.info("run bat (%s):\n%s", _RUN_BAT, patched)
        env = os.environ.copy()
        env["NO_UPDATE_CHECK"] = "1"  # глушим автопроверку обновлений внутри bat
        self.current_config = config_name
        self.started_at = time.time()
        self.output_lines = 0

        def _count(line: str) -> None:
            self.output_lines += 1
            on_line(line)

        def _exit(rc: Optional[int]) -> None:
            log.info("EXIT code=%s uptime=%.1fs output_lines=%d", rc, self.uptime, self.output_lines)
            if on_exit:
                on_exit(rc)

        await self.proc.start(
            ["cmd", "/c", str(_RUN_BAT)],
            cwd=str(paths.ZAPRET_DIR),
            on_line=_count,
            on_exit=_exit,
            env=env,
            kill_names=list(PROC_NAMES),
        )
        log.info("spawned cmd pid=%s", self.proc.pid)

    async def stop(self) -> None:
        await self.proc.stop()


async def diagnose(config_name: str, on_line: Callable[[str], None], seconds: float = 12.0) -> None:
    """Запуск стратегии с `--debug=1` на несколько секунд: показывает, почему winws падает.

    Всё пишется в logs/zapret.log. Процесс гасится по таймауту (или сам завершается раньше).
    """
    log = logger.get("zapret")
    log.info("=" * 60)
    log.info("DIAG %s", config_name)
    problems, info = preflight(config_name)
    for line in info:
        on_line(f"[diag] {line}")
        log.info("preflight: %s", line)
    if problems:
        for line in problems:
            on_line(f"[diag] ПРОБЛЕМА: {line}")
            log.warning("preflight PROBLEM: %s", line)
    else:
        on_line("[diag] предпроверка: проблем не найдено")
    kill_winws()
    patched = _build_run_bat(config_name, debug=True)
    log.info("diag run bat:\n%s", patched)
    env = os.environ.copy()
    env["NO_UPDATE_CHECK"] = "1"
    lines: List[str] = []

    def _line(line: str) -> None:
        lines.append(line)
        log.info("diag> %s", line)
        on_line(line)

    proc = ManagedProcess("zapret-diag")
    done = asyncio.Event()
    result: List[Optional[int]] = []

    def _exit(rc: Optional[int]) -> None:
        result.append(rc)
        done.set()

    await proc.start(["cmd", "/c", str(_RUN_BAT)], cwd=str(paths.ZAPRET_DIR),
                     on_line=_line, on_exit=_exit, env=env, kill_names=list(PROC_NAMES))
    try:
        await asyncio.wait_for(done.wait(), timeout=seconds)
        msg = f"[diag] процесс завершился сам, код {result[0]}, строк вывода: {len(lines)}"
    except asyncio.TimeoutError:
        msg = f"[diag] за {seconds:.0f} с процесс не упал (строк вывода: {len(lines)}) - гашу"
    finally:
        await proc.stop()
    log.info(msg)
    on_line(msg)


# ---------- тесты (как service.bat -> 11 -> 1 -> 1) ----------

_BEST_RE = re.compile(r"Best strategy:\s*(.+?)\s*$")


def _prepare_test_script() -> Path:
    """Копия test zapret.ps1 в той же папке utils (чтобы $PSScriptRoot был верным),
    с шим-ом Read-Host (автоответы) и заглушённым финальным ReadKey."""
    original = paths.TEST_SCRIPT.read_text(encoding="utf-8", errors="replace")
    modified = (
        original
        .replace("[void][System.Console]::ReadKey($true)", "$null")
        .replace("[System.Console]::ReadKey($true)", "$null")
    )
    out = paths.ZAPRET_UTILS / ".kzapret_test_run.ps1"
    out.write_text(_TEST_PREFIX + "\n" + modified, encoding="utf-8")
    return out


async def run_tests(on_line: Callable[[str], None],
                    test_type: str = "1", mode: str = "1",
                    since: float = 0.0) -> Optional[str]:
    """Гоняет utils/test zapret.ps1 (standard/all по умолчанию). Возвращает лучший конфиг.

    test_type: 1=standard, 2=dpi; mode: 1=all, 2=selected (в авто не используем).
    Ответы передаём через переменные окружения KZ_TEST_TYPE/KZ_TEST_MODE.
    """
    if not paths.TEST_SCRIPT.exists():
        on_line("[kzapret] Не найден тестовый скрипт zapret.")
        return None

    runner = _prepare_test_script()
    env = os.environ.copy()
    env["KZ_TEST_TYPE"] = test_type
    env["KZ_TEST_MODE"] = mode
    env["NO_UPDATE_CHECK"] = "1"

    await run_capture(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(runner)],
        cwd=str(paths.ZAPRET_DIR),
        on_line=on_line,
        env=env,
    )
    return latest_best_config(since)


def latest_best_config(since: float = 0.0) -> Optional[str]:
    """Читает 'Best strategy:' из самого свежего файла результатов.

    since: игнорировать файлы старше этого времени (чтобы не взять результат прошлого теста)."""
    if not paths.TEST_RESULTS_DIR.exists():
        return None
    files = sorted(
        paths.TEST_RESULTS_DIR.glob("test_results_*.txt"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for f in files:
        try:
            if since and f.stat().st_mtime < since - 2:
                continue
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in reversed(text.splitlines()):
            m = _BEST_RE.search(line)
            if m and m.group(1) and m.group(1).lower() != "null":
                return m.group(1).strip()
    return None


# Префикс к копии оригинального теста: автоответы на Read-Host (тип теста / режим).
_TEST_PREFIX = r"""
$global:KzAnswers = @()
if ($env:KZ_TEST_TYPE) { $global:KzAnswers += $env:KZ_TEST_TYPE } else { $global:KzAnswers += '1' }
if ($env:KZ_TEST_MODE) { $global:KzAnswers += $env:KZ_TEST_MODE } else { $global:KzAnswers += '1' }
$global:KzIdx = 0
function global:Read-Host {
    param([string]$Prompt, [switch]$AsSecureString)
    if ($global:KzIdx -lt $global:KzAnswers.Count) {
        $a = $global:KzAnswers[$global:KzIdx]
        $global:KzIdx++
        Write-Host ("{0}: {1}" -f $Prompt, $a)
        return $a
    }
    return '1'
}
"""
