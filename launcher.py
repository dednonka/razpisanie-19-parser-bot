"""Лаунчер бота расписания: настройки + запуск/остановка + встроенная консоль.

Запускается в Termux (и на ПК) одной командой, без сторонних библиотек:

    python launcher.py

и открывает в браузере страницу http://127.0.0.1:8765 — с неё всё и делается.
Эта же страница потом показывается внутри APK/EXE (WebView), поэтому весь интерфейс
живёт здесь, а оболочки приложения остаются тонкими.

Настройки лежат в settings.json рядом с файлом. Лаунчер запускает бота отдельным
процессом и передаёт ему настройки переменными окружения.
Режим выбирается сам:
  * заданы API_ID и API_HASH  -> schedule_bot_mtproto.py (через MTProto-прокси, автосмена прокси);
  * не заданы                 -> schedule_bot.py (обычный режим, нужен только токен и ссылка на папку).
"""
import codecs
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import sources
import uploads

FROZEN = bool(getattr(sys, "frozen", False))                 # собрано PyInstaller в .exe
# HERE — где лежит код и страница (в .exe это временная папка распаковки),
# DATA_DIR — куда писать настройки, сессии Telegram и запомненный прокси (должна быть постоянной)
HERE = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
# INPROC — бот запускается не отдельным процессом, а потоком внутри этого же процесса.
# Нужно для Android-приложения с Python внутри (Chaquopy): там нельзя запустить второй python.
INPROC = os.getenv("SCHEDULEBOT_INPROC") == "1" or "--inproc" in sys.argv
if os.getenv("LAUNCHER_DATA_DIR"):                           # Android: filesDir приложения
    DATA_DIR = os.environ["LAUNCHER_DATA_DIR"]
    os.makedirs(DATA_DIR, exist_ok=True)
elif FROZEN:
    DATA_DIR = os.path.join(os.getenv("APPDATA") or os.path.expanduser("~"), "ScheduleBot")
    os.makedirs(DATA_DIR, exist_ok=True)
else:
    DATA_DIR = HERE
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
UPLOADS_DIR = os.path.join(DATA_DIR, "schedule_uploads")   # расписание, загруженное вручную
MAX_BODY = 62 * 1024 * 1024
UI_FILE = os.getenv("LAUNCHER_UI_FILE") or os.path.join(HERE, "launcher_ui.html")


def read_ui():
    """Страница интерфейса. Внутри APK (Chaquopy) файлы кода не лежат на диске — читаем через загрузчик."""
    try:
        with open(UI_FILE, "rb") as fh:
            return fh.read()
    except OSError:
        import pkgutil
        data = pkgutil.get_data(__name__ if __name__ != "__main__" else "launcher", "launcher_ui.html")
        if data is None:
            raise
        return data
PORT = int(os.getenv("LAUNCHER_PORT", "8765"))
LOG_LIMIT = 300_000

# ───────────────────────── схема настроек ─────────────────────────
# Все переменные бота. У каждой есть значение по умолчанию, кроме токена, API ID, API hash
# и ссылки на папку (её у каждой школы своя).

GROUPS = [
    {"id": "main", "title": "Обязательные",
     "note": "Только эти две настройки нужны, чтобы бот заработал."},
    {"id": "proxy", "title": "Прокси (по желанию)",
     "note": "Нужны, если Telegram у тебя не открывается напрямую. Если заполнить API ID и API hash, "
             "бот работает через MTProto-прокси и сам берёт новые из канала со ссылками, когда прокси "
             "умирает. Без них бот работает напрямую, как обычно."},
    {"id": "holidays", "title": "Каникулы",
     "note": "Бот показывает, сколько осталось до каникул и до их конца. Каждая строка: "
             "название; начало; конец (даты включительно, вид ГГГГ-ММ-ДД). Строки с # пропускаются."},
    {"id": "extra", "title": "Дополнительно",
     "note": "Подходят большинству школ как есть. Меняй, если у школы другой город, часовой пояс или смены."},
]

FIELDS = [
    # ── обязательные
    {"key": "BOT_TOKEN", "group": "main", "label": "Токен бота", "default": "", "required": True,
     "secret": True, "placeholder": "123456789:AA…",
     "link": {"text": "Получить токен у @BotFather", "url": "https://t.me/BotFather"},
     "help": "Создай бота у @BotFather командой /newbot и вставь выданный токен."},
    {"key": "SCHEDULE_LINK", "group": "main", "label": "Где лежит расписание (.xlsx)", "default": "",
     "required": True, "placeholder": "https://cloud.mail.ru/public/XXXX/YYYY",
     "help": "Можно оставить пустым, если загрузить файлы на Главной («Загрузить расписание»). "
             "Бот берёт только .xlsx-таблицы. Подходит: публичная папка Облака Mail.ru, Яндекс.Диска "
             "(disk.yandex.ru/d/…) или Google Drive (drive.google.com/drive/folders/…); прямые ссылки на "
             ".xlsx через запятую; папка на этом устройстве (например /sdcard/Download/schedule)."},
    # ── прокси
    {"key": "API_ID", "group": "proxy", "label": "API ID", "default": "", "kind": "number",
     "link": {"text": "Получить на my.telegram.org/apps", "url": "https://my.telegram.org/apps"},
     "help": "Число с my.telegram.org (раздел API development tools)."},
    {"key": "API_HASH", "group": "proxy", "label": "API hash", "default": "", "secret": True,
     "link": {"text": "Получить на my.telegram.org/apps", "url": "https://my.telegram.org/apps"},
     "help": "Строка оттуда же, рядом с API ID."},
    {"key": "MTPROXY_LINK", "group": "proxy", "label": "Свой прокси (необязательно)", "default": "",
     "placeholder": "tg://proxy?server=…&port=…&secret=…",
     "help": "Ссылка tg://proxy. Пусто — бот возьмёт прокси из канала-источника сам."},
    {"key": "PROXY_AUTOSWITCH", "group": "proxy", "label": "Автосмена прокси", "default": "1", "kind": "bool",
     "help": "Когда прокси перестаёт отвечать, подобрать следующий из канала-источника."},
    {"key": "PROXY_SOURCE", "group": "proxy", "label": "Канал со ссылками на прокси",
     "default": "https://t.me/MTProxy4free", "help": "Откуда брать свежие tg://proxy ссылки."},
    {"key": "PROXY_VIA_ACCOUNT", "group": "proxy", "label": "Читать канал через мой аккаунт", "default": "0",
     "kind": "bool", "help": "Включай, только если страница канала в браузере не открывается (t.me заблокирован). "
                             "При первом запуске консоль попросит войти в ТВОЙ аккаунт Telegram: телефон, затем "
                             "код из приложения Telegram (не с my.telegram.org). Нужны API ID и API hash."},
    {"key": "PROXY_CHECK_INTERVAL", "group": "proxy", "label": "Проверка прокси, секунд", "default": "30",
     "kind": "number", "help": "Как часто проверять, что прокси жив."},
    {"key": "HOLIDAYS", "group": "holidays", "label": "Даты каникул", "default": sources.DEFAULT_HOLIDAYS,
     "kind": "textarea", "help": "Пример: Осенних каникул; 2026-10-26; 2026-11-03"},
    {"key": "REFRESH_SECONDS", "group": "extra", "label": "Обновлять папку, секунд", "default": "600",
     "kind": "number", "help": "Как часто бот заглядывает в Облако."},
    {"key": "TZ_OFFSET_HOURS", "group": "extra", "label": "Часовой пояс (UTC+)", "default": "5",
     "kind": "number", "help": "Екатеринбург и Курган — 5, Москва — 3."},
    {"key": "PROJECT_LINK", "group": "extra", "label": "Ссылка на проект (необязательно)", "default": os.getenv("PROJECT_LINK", ""),
     "placeholder": "https://github.com/…", "help": "Если задана, в конце настроек появится кликабельная ссылка. "
                                                     "В Termux можно задать переменной PROJECT_LINK."},
    {"key": "WEATHER_LAT", "group": "extra", "label": "Погода: широта", "default": "55.4410",
     "help": "Координаты города для строки погоды (по умолчанию Курган)."},
    {"key": "WEATHER_LON", "group": "extra", "label": "Погода: долгота", "default": "65.3411"},
    {"key": "SHIFT1_CLASSES", "group": "extra", "label": "1 смена (если в листе не указано)",
     "default": "5,7,9,10,11,8ю", "help": "Классы через запятую: «5» — вся параллель, «8ю» — один класс."},
    {"key": "SHIFT2_CLASSES", "group": "extra", "label": "2 смена (если в листе не указано)",
     "default": "6,8"},
    {"key": "PROXY_STATE_FILE", "group": "extra", "label": "Файл запомненного прокси",
     "default": "proxy_state.json"},
]
BY_KEY = {f["key"]: f for f in FIELDS}
NO_RESET = {"BOT_TOKEN", "SCHEDULE_LINK", "API_ID", "API_HASH", "PROJECT_LINK"}      # «по умолчанию» их не сбрасывает


def defaults():
    return {f["key"]: f["default"] for f in FIELDS}


def load_settings():
    values = defaults()
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as fh:
            saved = json.load(fh)
        for k in values:
            if k in saved and isinstance(saved[k], str):
                values[k] = saved[k]
        if not values["SCHEDULE_LINK"] and isinstance(saved.get("MAIL_LINK"), str):
            values["SCHEDULE_LINK"] = saved["MAIL_LINK"]          # настройки старой версии
    except (OSError, ValueError):
        pass
    return values


def save_settings(values):
    clean = {k: str(values.get(k, "")).strip() for k in BY_KEY}
    tmp = SETTINGS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(clean, fh, ensure_ascii=False, indent=1)
    try:
        os.chmod(tmp, 0o600)                 # в файле токен — читать только владельцу
    except OSError:
        pass
    os.replace(tmp, SETTINGS_FILE)
    return clean


def validate(v):
    """-> {ключ: текст ошибки}. Пустой словарь — можно запускать."""
    err = {}
    for f in FIELDS:
        k, val = f["key"], str(v.get(f["key"], "")).strip()
        if f.get("required") and not val:
            if k == "SCHEDULE_LINK" and uploads.list_uploads(UPLOADS_DIR):
                continue                              # есть загруженные вручную файлы — ссылка не нужна
            err[k] = "Обязательное поле (или загрузи файлы расписания на Главной)" if k == "SCHEDULE_LINK" else "Обязательное поле"
        elif val and f.get("kind") == "number" and not re.fullmatch(r"-?\d+", val):
            err[k] = "Нужно целое число"
    if "BOT_TOKEN" not in err and v.get("BOT_TOKEN") and not re.fullmatch(r"\d+:[\w-]{20,}", v["BOT_TOKEN"].strip()):
        err["BOT_TOKEN"] = "Не похоже на токен (должно быть вида 123456789:AA…)"
    if "SCHEDULE_LINK" not in err and v.get("SCHEDULE_LINK"):
        kind, _ = sources.detect(v["SCHEDULE_LINK"])
        if not kind:
            err["SCHEDULE_LINK"] = ("Не узнаю источник. Нужна ссылка на папку Mail.ru / Яндекс.Диска / Google Drive, "
                                    "прямые ссылки на .xlsx или существующая папка на устройстве")
    _, hol_errors = sources.parse_holidays(v.get("HOLIDAYS", ""))
    if hol_errors:
        err["HOLIDAYS"] = "; ".join(hol_errors[:3])
    api_id, api_hash = v.get("API_ID", "").strip(), v.get("API_HASH", "").strip()
    if bool(api_id) != bool(api_hash):
        err["API_HASH" if api_id else "API_ID"] = "Заполни вместе с API ID/API hash — или оставь оба пустыми"
    link = v.get("MTPROXY_LINK", "").strip()
    if link and not re.search(r"proxy\?.*server=.+&.*port=\d+.*secret=", link):
        err["MTPROXY_LINK"] = "Нужна ссылка вида tg://proxy?server=…&port=…&secret=…"
    if v.get("PROJECT_LINK", "").strip() and not re.match(r"https?://\S+$", v["PROJECT_LINK"].strip()):
        err["PROJECT_LINK"] = "Нужна ссылка, начинающаяся с http:// или https://"
    for k in ("WEATHER_LAT", "WEATHER_LON"):
        if v.get(k, "").strip() and not re.fullmatch(r"-?\d+(?:[.,]\d+)?", v[k].strip()):
            err[k] = "Нужно число, например 55.44"
    if v.get("PROXY_VIA_ACCOUNT") == "1" and not (api_id and api_hash):
        err["PROXY_VIA_ACCOUNT"] = "Для входа через аккаунт нужны API ID и API hash"
    return err


def bot_mode(v):
    return "mtproto" if v.get("API_ID", "").strip() and v.get("API_HASH", "").strip() else "direct"


def bot_script(v):
    return "schedule_bot_mtproto.py" if bot_mode(v) == "mtproto" else "schedule_bot.py"


# ───────────────────────── процесс бота ─────────────────────────

class BotProcess:
    def __init__(self):
        self.proc = None
        self.started = 0.0
        self.mode = None
        self.log = ""
        self.base = 0                      # сколько символов уже выброшено из начала лога
        self.lock = threading.Lock()

    def _append(self, text):
        with self.lock:
            self.log += text
            if len(self.log) > LOG_LIMIT:
                cut = len(self.log) - LOG_LIMIT
                self.log = self.log[cut:]
                self.base += cut

    def running(self):
        return self.proc is not None and self.proc.poll() is None

    def start(self, values):
        if self.running():
            return False
        env = dict(os.environ)
        for k, val in values.items():
            val = str(val).strip()
            if val or k == "HOLIDAYS":              # пустой список каникул = «каникул нет», а не «по умолчанию»
                env[k] = val
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        script = bot_script(values)
        self.mode = bot_mode(values)
        self._append(f"\n=== запуск: {script} ===\n")
        cmd = ([sys.executable, "--run-bot", script] if FROZEN
               else [sys.executable, "-X", "utf8", "-u", os.path.join(HERE, script)])
        self.proc = subprocess.Popen(
            cmd, cwd=DATA_DIR, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            start_new_session=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.started = time.time()
        threading.Thread(target=self._pump, args=(self.proc,), daemon=True).start()
        return True

    def _pump(self, proc):
        dec = codecs.getincrementaldecoder("utf-8")(errors="replace")
        fd = proc.stdout.fileno()
        while True:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            self._append(dec.decode(chunk))
        code = proc.wait()
        self._append(f"\n=== бот остановлен (код {code}) ===\n")

    def stop(self):
        if not self.running():
            return False
        try:
            os.killpg(self.proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, AttributeError):
            self.proc.terminate()
        try:
            self.proc.wait(8)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, AttributeError):
                self.proc.kill()
        return True

    def send(self, line):
        if not self.running():
            return False
        self._append(f"› {line}\n")
        try:
            self.proc.stdin.write((line + "\n").encode("utf-8"))
            self.proc.stdin.flush()
            return True
        except (OSError, ValueError):
            return False

    def read_log(self, since):
        with self.lock:
            since = max(since, self.base)
            return self.log[since - self.base:], self.base + len(self.log)

    def status(self):
        return {"running": self.running(), "mode": self.mode,
                "uptime": int(time.time() - self.started) if self.running() else 0,
                "pid": self.proc.pid if self.running() else None}


class _Tee:
    """Пишет и в исходный поток (logcat/консоль), и в лог лаунчера — чтобы вывод бота был виден в «Консоли»."""

    def __init__(self, orig, sink):
        self.orig, self.sink = orig, sink
        self.encoding = "utf-8"
        self.errors = "replace"

    def write(self, text):
        if not isinstance(text, str):
            text = text.decode("utf-8", "replace")
        try:
            if self.orig:
                self.orig.write(text)
        except Exception:
            pass
        self.sink(text)
        return len(text)

    def flush(self):
        try:
            if self.orig:
                self.orig.flush()
        except Exception:
            pass

    def isatty(self):
        return False

    def fileno(self):
        raise OSError("нет файлового дескриптора")


class _QueueStdin:
    """Вместо клавиатуры: строки, которые пользователь вводит в «Консоли», попадают сюда (для input())."""

    def __init__(self):
        import queue
        self.q = queue.Queue()
        self.encoding = "utf-8"

    def put(self, line):
        self.q.put(line)

    def readline(self, *a):
        return self.q.get()                       # "" = конец ввода

    def read(self, *a):
        return self.q.get()

    def isatty(self):
        return False

    def fileno(self):
        raise OSError("нет файлового дескриптора")


class InprocBot(BotProcess):
    """Тот же интерфейс, что у BotProcess, но бот работает потоком внутри процесса.
    Остановка — мягкая: модуль бота сам завершается по request_stop()."""

    MODULES = ("schedule_bot", "schedule_bot_mtproto", "school_calendar")

    def __init__(self):
        super().__init__()
        self.thread = None
        self.stdin = _QueueStdin()
        self._streams_ready = False

    def running(self):
        return self.thread is not None and self.thread.is_alive()

    def _install_streams(self):
        if not self._streams_ready:
            sys.stdout = _Tee(sys.stdout, self._append)
            sys.stderr = _Tee(sys.stderr, self._append)
            sys.stdin = self.stdin
            self._streams_ready = True

    def start(self, values):
        if self.running():
            return False
        self._install_streams()
        for k, val in values.items():               # окружение процесса = текущие настройки
            val = str(val).strip()
            if val or k == "HOLIDAYS":
                os.environ[k] = val
            else:
                os.environ.pop(k, None)             # убранная настройка не должна «залипнуть» с прошлого запуска
        os.environ["POLL_TIMEOUT"] = "20"           # чтобы остановка занимала секунды, а не минуту
        os.chdir(DATA_DIR)                          # сюда же пишутся сессии Telegram и proxy_state.json
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        for m in self.MODULES:                      # свежий импорт: настройки читаются при импорте
            sys.modules.pop(m, None)
        script = bot_script(values)
        self.mode = bot_mode(values)
        self._append(f"\n=== запуск: {script} ===\n")
        self.thread = threading.Thread(target=self._run, args=(script[:-3],), daemon=True)
        self.started = time.time()
        self.thread.start()
        return True

    def _run(self, modname):
        import asyncio
        import importlib
        import traceback
        code = 0
        try:
            asyncio.set_event_loop(asyncio.new_event_loop())   # в потоке нет цикла событий по умолчанию
            importlib.import_module(modname).entry()
        except SystemExit as e:
            code = e.code if e.code is not None else 0
            if isinstance(e.code, str):
                self._append(e.code + "\n")
        except BaseException:
            code = 1
            self._append(traceback.format_exc())
        self._append(f"\n=== бот остановлен (код {code}) ===\n")

    def stop(self):
        if not self.running():
            return False
        for m in self.MODULES:                      # просим остановиться все загруженные модули бота
            fn = getattr(sys.modules.get(m), "request_stop", None)
            if fn:
                try:
                    fn()
                except Exception:
                    pass
        self.stdin.put("")                          # разбудить input(), если бот ждёт ввода
        self.thread.join(60)
        if self.thread.is_alive():
            self._append("\nБот не остановился за 60 секунд. Если он завис — закрой и снова открой приложение.\n")
        return True

    def send(self, line):
        if not self.running():
            return False
        self._append(f"› {line}\n")
        self.stdin.put(line + "\n")
        return True

    def status(self):
        return {"running": self.running(), "mode": self.mode,
                "uptime": int(time.time() - self.started) if self.running() else 0, "pid": None}


BOT = InprocBot() if INPROC else BotProcess()


# ───────────────────────── HTTP ─────────────────────────

class Handler(BaseHTTPRequestHandler):
    server_version = "Launcher/1.0"

    def log_message(self, *a):
        pass

    # запросы принимаем только «с самого устройства»: защита от DNS-rebinding и чужих сайтов
    def _host_ok(self):
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
        return host in ("127.0.0.1", "localhost")

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}")
        except (ValueError, OSError):
            return {}

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, {"error": "forbidden"})
        u = urlparse(self.path)
        if u.path == "/":
            try:
                return self._send(200, read_ui(), "text/html; charset=utf-8")
            except Exception:
                return self._send(500, "launcher_ui.html не найден".encode("utf-8"), "text/plain; charset=utf-8")
        if u.path == "/api/schema":
            return self._send(200, {"groups": GROUPS, "fields": FIELDS, "no_reset": sorted(NO_RESET)})
        if u.path == "/api/settings":
            v = load_settings()
            return self._send(200, {"values": v, "errors": validate(v), "mode": bot_mode(v)})
        if u.path == "/api/uploads":
            return self._send(200, {"files": uploads.list_uploads(UPLOADS_DIR)})
        if u.path == "/api/status":
            return self._send(200, BOT.status())
        if u.path == "/api/log":
            try:
                since = int(parse_qs(u.query).get("since", ["0"])[0])
            except ValueError:
                since = 0
            text, nxt = BOT.read_log(since)
            return self._send(200, {"text": text, "next": nxt})
        self._send(404, {"error": "not found"})

    def _upload(self, query):
        """Сырое тело запроса = файл. Заголовок X-Requested-With нельзя выставить с чужого сайта без CORS."""
        if self.headers.get("X-Requested-With") != "schedulebot":
            return self._send(403, {"error": "forbidden"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0 or n > MAX_BODY:
            return self._send(413, {"error": "Файл пустой или слишком большой"})
        data = self.rfile.read(n)
        name = parse_qs(query).get("name", [""])[0]
        try:
            saved, skipped = uploads.save_upload(UPLOADS_DIR, name, data)
        except uploads.UploadError as e:
            return self._send(400, {"error": str(e)})
        v = load_settings()
        return self._send(200, {"saved": saved, "skipped": skipped, "files": uploads.list_uploads(UPLOADS_DIR),
                                "errors": validate(v)})

    def do_POST(self):
        u = urlparse(self.path)
        if u.path == "/api/upload" and self._host_ok():
            return self._upload(u.query)
        if not self._host_ok() or "application/json" not in (self.headers.get("Content-Type") or ""):
            return self._send(403, {"error": "forbidden"})
        path, body = urlparse(self.path).path, self._json()
        if path == "/api/settings":
            v = save_settings(body.get("values") or {})
            return self._send(200, {"values": v, "errors": validate(v), "mode": bot_mode(v)})
        if path == "/api/start":
            if "values" in body:
                save_settings(body["values"])
            v = load_settings()
            errors = validate(v)
            if errors:
                return self._send(400, {"errors": errors})
            os.makedirs(UPLOADS_DIR, exist_ok=True)
            return self._send(200, {"started": BOT.start(dict(v, UPLOADS_DIR=UPLOADS_DIR)), **BOT.status()})
        if path == "/api/uploads/delete":
            if body.get("all"):
                uploads.clear_uploads(UPLOADS_DIR)
            else:
                names = body.get("names")
                if not isinstance(names, list):
                    names = [body.get("name")]
                for n in names[:500]:
                    uploads.delete_upload(UPLOADS_DIR, n)
            return self._send(200, {"files": uploads.list_uploads(UPLOADS_DIR), "errors": validate(load_settings())})
        if path == "/api/stop":
            return self._send(200, {"stopped": BOT.stop(), **BOT.status()})
        if path == "/api/send":
            return self._send(200, {"sent": BOT.send(str(body.get("line", ""))[:500])})
        self._send(404, {"error": "not found"})


def make_server(port=PORT):
    return ThreadingHTTPServer(("127.0.0.1", port), Handler)    # только localhost


def run_bot_script(script):
    """Внутренний режим для .exe: тот же файл запускается заново и исполняет скрипт бота
    (в собранной программе отдельного python нет)."""
    import runpy
    # в собранном .exe переменные окружения вроде PYTHONIOENCODING могут игнорироваться, и русский
    # текст уходит в консоль лаунчера в кодировке Windows -> «кракозябры»; задаём UTF-8 явно
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    sys.path.insert(0, HERE)
    sys.argv = [script] + sys.argv[3:]
    runpy.run_path(os.path.join(HERE, script), run_name="__main__")


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "--run-bot":
        return run_bot_script(sys.argv[2])
    srv = make_server()
    url = f"http://127.0.0.1:{PORT}"
    print(f"Лаунчер запущен: {url}")
    if "--no-browser" not in sys.argv:
        try:
            if os.path.exists("/data/data/com.termux"):                     # Termux
                subprocess.Popen(["termux-open-url", url], stderr=subprocess.DEVNULL)
            else:
                webbrowser.open(url)
        except Exception:
            pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        BOT.stop()


if __name__ == "__main__":
    main()
