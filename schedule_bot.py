"""
Телеграм-бот расписания.
Каждые 10 минут проверяет публичную папку Облака Mail.ru, скачивает новые .xlsx,
разбирает их и раздаёт расписание по схеме: /start -> дата -> класс -> буква.
Файлы без даты в названии, где внутри листа найдено несколько дней недели
(ПОНЕДЕЛЬНИК/ВТОРНИК/...), показываются отдельной кнопкой «Общее расписание»
и ведут в выбор дня недели, а дальше — как обычно, класс -> буква.

ВНИМАНИЕ: этот файл сам по себе НЕ умеет ходить в Telegram через MTProto-
прокси. Если Telegram у тебя доступен только через локальный MTProxy —
запускай schedule_bot_mtproto.py, а не этот файл напрямую (этот файл тогда
годится только для проверки парсера через --debug).

Установка:   pip install requests openpyxl
Запуск:      BOT_TOKEN=123:ABC python schedule_bot.py
Проверка парсера без бота:   python schedule_bot.py --debug
"""
import asyncio
import hashlib
import html as htmllib
import io
import importlib
import json
import logging
import os
import re
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote

import openpyxl
import requests

import sources

def load_holidays():
    """Загружает календарь заново, чтобы изменения school_calendar.py
    подхватывались без старого значения, если модуль был уже импортирован."""
    if "HOLIDAYS" in os.environ:            # задано в настройках лаунчера (может быть пустым = без каникул)
        return sources.parse_holidays(os.environ["HOLIDAYS"])[0]
    try:
        import school_calendar as cal
        cal = importlib.reload(cal)
        return list(getattr(cal, "HOLIDAYS", []) or [])
    except (ImportError, AttributeError):
        return []


HOLIDAYS = load_holidays()

BOT_TOKEN = os.getenv("BOT_TOKEN", "")


def parse_mail_folder(value):
    """https://cloud.mail.ru/public/5U6H/ddj3h89S9  ->  '5U6H/ddj3h89S9' (или уже готовое '5U6H/ddj3h89S9')."""
    value = str(value or "").strip()
    m = re.search(r"cloud\.mail\.ru/public/([^/\s?#]+/[^/\s?#]+)", value)
    if m:
        return m.group(1)
    return value if re.fullmatch(r"[^/\s?#]+/[^/\s?#]+", value) else None


def _env_int(name, default):
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


def _env_float(name, default):
    try:
        return float(str(os.getenv(name, "") or default).replace(",", "."))
    except ValueError:
        return default


# источник расписания: SCHEDULE_LINK (её задаёт лаунчер), раньше — MAIL_LINK; если ничего нет — старая папка
SOURCE_KIND, SOURCE_DATA = sources.detect(os.getenv("SCHEDULE_LINK") or os.getenv("MAIL_LINK"))
if not SOURCE_KIND:
    SOURCE_KIND, SOURCE_DATA = "mail", "5U6H/ddj3h89S9"
FOLDER = SOURCE_DATA if SOURCE_KIND == "mail" else ""
PAGE_URL = f"https://cloud.mail.ru/public/{FOLDER}"
REFRESH_SECONDS = _env_int("REFRESH_SECONDS", 600)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
}

MONTHS = {
    "января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6,
    "июля": 7, "августа": 8, "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12,
}
MONTHS_REV = {v: k for k, v in MONTHS.items()}

WEEKDAY_NAMES = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
WEEKDAY_ORDER = {name: i for i, name in enumerate(WEEKDAY_NAMES)}

# Екатеринбургское время: UTC+5. Так отсчёты не зависят от часового пояса Android/Termux.
EKB_TZ = timezone(timedelta(hours=_env_int("TZ_OFFSET_HOURS", 5)))


def today_ekb() -> date:
    return datetime.now(EKB_TZ).date()


def plural_days(n: int) -> str:
    n_abs = abs(n) % 100
    n1 = n_abs % 10
    if 11 <= n_abs <= 14:
        word = "дней"
    elif n1 == 1:
        word = "день"
    elif 2 <= n1 <= 4:
        word = "дня"
    else:
        word = "дней"
    return f"{n} {word}"


def holiday_status(today=None):
    """Текст для главного экрана: до ближайших каникул или до их конца."""
    today = today or today_ekb()
    parsed = []
    holidays = load_holidays()
    for title, start_s, end_s in holidays:
        try:
            start = date.fromisoformat(start_s)
            end = date.fromisoformat(end_s)
        except (TypeError, ValueError):
            continue
        if end < start:
            continue
        parsed.append((start, end, str(title)))
    parsed.sort()

    for start, end, title in parsed:
        if start <= today <= end:
            left = (end - today).days
            if left == 0:
                return f"🏖 {title}: последний день каникул"
            return f"🏖 {title}: до конца {plural_days(left)}"
        if today < start:
            left = (start - today).days
            return f"⏳ До каникул «{title}»: {plural_days(left)}"
    return None


def canon_weekday(word: str) -> str:
    return word[:1].upper() + word[1:]

# латинские буквы-двойники -> кириллица (в таблицах такое бывает)
LAT2CYR = str.maketrans("abcekmhopx", "авсекмнорх")
CLASS_RE = re.compile(r"^(\d{1,2})\s*([а-яёa-z]\d?)$")

log = logging.getLogger("schedule")

SESSION = requests.Session()
SESSION.trust_env = False   # не использовать системный прокси/VPN для Mail.ru


# ───────────────────────── Погода (Курган) ─────────────────────────
# Источник — wttr.in (JSON-режим format=j1,lang=ru). Open-Meteo пробовали
# раньше — у многих провайдеров РФ к нему просто не достучаться (таймауты/
# обрыв TLS), а wttr.in в такой же ситуации отвечает нормально.

KURGAN_LAT = _env_float("WEATHER_LAT", 55.4410)     # по умолчанию Курган
KURGAN_LON = _env_float("WEATHER_LON", 65.3411)
WEATHER_TTL = 900  # 15 минут — не дёргать wttr.in на каждый /start
_weather_cache = {"ts": 0.0, "text": None}


def _condition_icon(text):
    """Смайл по ключевым словам в русском описании погоды от wttr.in."""
    t = (text or "").lower()
    if "гроза" in t:
        return "⛈"
    if "метел" in t or "снег" in t:
        return "🌨"
    if "ливень" in t or "дожд" in t:
        return "🌧"
    if "морось" in t:
        return "🌦"
    if "туман" in t or "дымк" in t:
        return "🌫"
    if "пасмур" in t:
        return "☁️"
    if "облач" in t:
        return "⛅"
    if "ясно" in t or "солнечно" in t:
        return "☀️"
    return "🌡"


def weather_line():
    """Строка погоды для Кургана, с кэшем на WEATHER_TTL секунд.
    Никогда не бросает исключение наружу — при любой ошибке сети просто
    вернёт старое значение из кэша (или None, если ещё ни разу не получилось)."""
    try:
        now_ts = time.time()
        if _weather_cache["text"] is not None and now_ts - _weather_cache["ts"] < WEATHER_TTL:
            return _weather_cache["text"]
    except Exception:
        now_ts = time.time()
    try:
        # компактный текстовый формат вместо тяжёлого j1 (несколько КБ JSON с
        # прогнозом на 3 дня и астрономией) — на канале, где большие ответы
        # обрываются на полпути, короткая строка долетает надёжнее
        fmt = quote("%t|%h|%w|%C", safe="")
        url = f"https://wttr.in/~{KURGAN_LAT},{KURGAN_LON}?format={fmt}&m&lang=ru"
        r = SESSION.get(url, timeout=6)
        r.raise_for_status()
        raw_t, raw_h, raw_w, raw_c = (r.text.strip().split("|") + ["", "", "", ""])[:4]

        def first_int(s):
            mm = re.search(r"[+-]?\d+", s)
            return int(mm.group()) if mm else None

        temp = first_int(raw_t)
        if temp is None:
            raise ValueError(f"не распознал температуру в ответе: {r.text!r}")
        humidity = first_int(raw_h) or 0
        wind = (first_int(raw_w) or 0) / 3.6   # км/ч -> м/с
        cond = raw_c.strip() or "—"

        if temp < -15:
            temp_icon = "❄️"
        elif temp < 15:
            temp_icon = "🥶"
        elif temp < 24:
            temp_icon = "🌡️"
        else:
            temp_icon = "🥵"

        text = (
            f"{temp_icon} {temp:+.0f}°C, {_condition_icon(cond)} {cond.lower()}, "
            f"💨 ветер {wind:.0f} м/с, 💦 влажность {humidity:.0f}%"
        )
        _weather_cache.update(ts=now_ts, text=text)
        return text
    except Exception:
        log.exception("Не удалось получить погоду")
        try:
            return _weather_cache["text"]   # старое значение, если было, иначе None
        except Exception:
            return None


# ───────────────────────── 1. Облако Mail.ru ─────────────────────────

def list_folder():
    """Возвращает [(имя_файла, [список_возможных_ссылок_для_скачивания])] из выбранного источника."""
    if SOURCE_KIND != "mail":
        return sources.list_source(SOURCE_KIND, SOURCE_DATA, SESSION, HEADERS)
    return _list_mail()


def _list_mail():
    r = SESSION.get(PAGE_URL, headers=HEADERS, timeout=20)
    r.raise_for_status()
    page = r.text

    m = re.search(r'"weblink_get"\s*:\s*\[?\s*\{[^}]*?"url"\s*:\s*"([^"]+)"', page)
    if not m:
        raise RuntimeError("Не нашёл weblink_get на странице (Mail.ru поменял вёрстку?)")
    base = m.group(1).replace("\\/", "/").rstrip("/")

    files = {}
    dec = json.JSONDecoder()
    for lm in re.finditer(r'"list"\s*:\s*(?=\[)', page):
        try:
            arr, _ = dec.raw_decode(page, lm.end())
        except ValueError:
            continue
        for it in arr:
            if (
                isinstance(it, dict)
                and it.get("kind") == "file"
                and str(it.get("name", "")).lower().endswith(".xlsx")
            ):
                name = it["name"]
                links = []
                if it.get("weblink"):
                    links.append(f"{base}/{quote(it['weblink'])}")
                links.append(f"{base}/{quote(FOLDER + '/' + name)}")
                files[name] = links
    return list(files.items())


def download(links):
    last = None
    for url in links:
        if url.startswith("file://"):                       # файл на самом устройстве
            try:
                with open(url[7:], "rb") as fh:
                    data = fh.read()
                if data[:2] == b"PK":
                    return data
                last = f"не xlsx: {url}"
            except OSError as e:
                last = str(e)
            continue
        try:
            r = SESSION.get(url, headers=HEADERS, timeout=30)
            if r.status_code == 200 and r.content[:2] == b"PK":  # xlsx = zip
                return r.content
            last = f"{r.status_code} {url}"
        except requests.RequestException as e:
            last = str(e)
    raise RuntimeError(f"Не удалось скачать файл: {last}")


# ───────────────────────── 2. Разбор xlsx ─────────────────────────

def to_int(v):
    try:
        return int(float(str(v).strip().replace(",", ".")))
    except (TypeError, ValueError):
        return None


def cval(ws, merges, r, c):
    """Значение ячейки с учётом объединения: для любой ячейки внутри
    объединённого диапазона возвращает значение его левой верхней ячейки."""
    key = (r, c)
    if key in merges:
        return merges[key]
    return ws.cell(r, c).value


def build_merge_map(ws):
    m = {}
    for rng in ws.merged_cells.ranges:
        top = ws.cell(rng.min_row, rng.min_col).value
        for r in range(rng.min_row, rng.max_row + 1):
            for c in range(rng.min_col, rng.max_col + 1):
                m[(r, c)] = top
    return m

# строки-баннеры без номера урока, которые не показываем как «событие»
# (обычные ежедневные надписи, неинтересные сами по себе)
def is_daily_banner(text) -> bool:
    """«Разговоры о важном» / «Россия — мои горизонты» в любом написании
    (дефис, тире, регистр, лишние пробелы, ё/е). Эти строки бот добавляет сам
    нулевым уроком, поэтому как отдельное событие 📌 их не показываем."""
    t = re.sub(r"[\s\-–—−]+", "", str(text or "").casefold().replace("ё", "е"))
    return "разговор" in t and "важн" in t or "горизонт" in t




def find_weekday(text: str):
    t = str(text or "").strip().lower()
    for name in WEEKDAY_NAMES:
        if t == name or t.startswith(name + " ") or t.startswith(name + "\n"):
            return name
    return None


def find_header_row(ws, r_start, r_end):
    limit = min(r_end, r_start + 20)
    for r in range(r_start, limit + 1):
        for c in range(1, ws.max_column + 1):
            if str(ws.cell(r, c).value or "").strip().lower() == "класс":
                return r
    return None


def parse_days(content: bytes):
    """-> {день_недели или None: {(класс, буква): {"shift","lessons","notices"}}}

    Один блок = одна табличка «класс/звонки/уроки» на листе. Обычный файл на
    один день даёт ровно один блок; файл-«мастер» на всю неделю (заголовки
    ПОНЕДЕЛЬНИК/ВТОРНИК/... внутри листа) — несколько."""
    wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True)
    days_result: dict = {}

    for ws in wb.worksheets:
        merges = build_merge_map(ws)

        captions = []
        for r in range(1, ws.max_row + 1):
            for c in range(1, ws.max_column + 1):
                wd = find_weekday(ws.cell(r, c).value)
                if wd:
                    captions.append((r, wd))
                    break

        if captions:
            blocks = []
            for i, (r, wd) in enumerate(captions):
                start = r + 1
                end = captions[i + 1][0] - 1 if i + 1 < len(captions) else ws.max_row
                blocks.append((wd, start, end))
        else:
            blocks = [(None, 1, ws.max_row)]

        for wd, r_start, r_end in blocks:
            header_row = find_header_row(ws, r_start, r_end)
            if not header_row:
                continue

            time_cols = [
                c for c in range(1, ws.max_column + 1)
                if str(ws.cell(header_row, c).value or "").strip().lower() == "класс"
            ]
            num_cols = [
                c for c in range(1, ws.max_column + 1)
                if "урока" in str(ws.cell(header_row, c).value or "").lower()
                or "урока" in str(ws.cell(header_row + 1, c).value or "").lower()
            ]

            for c in range(1, ws.max_column + 1):
                raw = str(ws.cell(header_row, c).value or "").strip().lower()
                m = CLASS_RE.match(raw)
                if not m:
                    continue
                grade = int(m.group(1))
                letter = m.group(2).translate(LAT2CYR)

                left = [t for t in time_cols if t < c]
                if not left:
                    continue
                tcol = max(left)
                nleft = [n for n in num_cols if n < tcol]
                ncol = max(nleft) if nleft else tcol - 1

                # события на несколько уроков подряд (вертикальное объединение
                # ячеек в колонке этого класса, например «экскурсия»)
                notices = []
                skip_rows = set()
                for rng in ws.merged_cells.ranges:
                    if (
                        rng.min_col <= c <= rng.max_col
                        and rng.max_row > rng.min_row
                        and rng.min_row > header_row
                        and rng.min_row >= r_start
                        and rng.max_row <= r_end
                    ):
                        text = str(ws.cell(rng.min_row, rng.min_col).value or "").strip()
                        if text and not is_daily_banner(text):
                            notices.append(text)
                        skip_rows.update(range(rng.min_row, rng.max_row + 1))

                lessons = []
                for r in range(header_row + 1, r_end + 1):
                    if r in skip_rows:
                        continue
                    subj = str(cval(ws, merges, r, c) or "").strip()
                    if not subj:
                        continue
                    num = to_int(cval(ws, merges, r, ncol)) if ncol >= 1 else None
                    t = str(cval(ws, merges, r, tcol) or "").strip()
                    if num is None:
                        # строка без номера урока: обычную «Разговоры о важном»
                        # молчим, а прочие подписи (Медосмотр, «Россия — мои
                        # горизонты» и т.п.) показываем отдельным событием
                        if t and not is_daily_banner(subj):
                            notices.append(subj)
                        continue
                    lessons.append((num, t, subj))

                key = (grade, letter)
                day_dict = days_result.setdefault(wd, {})
                if key not in day_dict or lessons or notices:
                    day_dict[key] = {"shift": ws.title, "lessons": lessons, "notices": notices}

    return days_result


def date_from_name(name: str):
    m = re.search(r"(\d{1,2})\s+([а-яё]+)\s+(\d{4})", name.lower())
    if m and m.group(2) in MONTHS:
        try:
            return date(int(m.group(3)), MONTHS[m.group(2)], int(m.group(1)))
        except ValueError:
            pass
    return None


# ───────────────────────── форматирование ответа ─────────────────────────

# расшифровка сокращений (дополняй сам)
ABBR = {
    "русс": "русский", "русск": "русский", "литер": "литература", "лит": "литература",
    "матем": "математика", "геогр": "география", "биолог": "биология",
    "истор": "история", "инф": "информатика", "информ": "информатика",
    "ин": "иностранный язык", "англ": "английский", "англ.язык": "английский",
    "нем": "немецкий", "фк": "физкультура", "физ-ра": "физкультура",
    "ит": "ИТ",
}


def fmt_time(t: str) -> str:
    ts = re.findall(r"(\d{1,2})[-:.](\d{2})", t)
    if len(ts) == 2:
        return f"{ts[0][0]}:{ts[0][1]} - {ts[1][0]}:{ts[1][1]}"
    return t


def fmt_subject(s: str) -> str:
    m = re.match(r"^(/?[^\d/]+?)\s*(\d+)$", s.strip())   # «русс 24» -> «русский 24 каб»
    if m:
        name = m.group(1).strip()
        key = name.lstrip("/").lower()
        name = ABBR.get(key, name)
        return f"{name} {m.group(2)} каб"
    return s


# ───────────────────────── 3. Кэш расписаний ─────────────────────────

# имя файла -> {"sid", "title", "sort", "data"} — обычные файлы на один день
SCHEDULES: dict = {}
# имя файла -> {"key", "title", "days": {день_недели: {...}}} — файлы-мастера на неделю
WEEK_FILES: dict = {}


def _store_file(name, content, digest):
    """Разбирает файл и кладёт его в SCHEDULES или WEEK_FILES (заменяя старую запись)."""
    days = parse_days(content)
    d = date_from_name(name)
    SCHEDULES.pop(name, None)
    WEEK_FILES.pop(name, None)
    if d is None and len(days) > 1:
        # файл-мастер сразу на несколько дней недели («ПРОЕКТ» и т.п.)
        WEEK_FILES[name] = {
            "key": hashlib.md5(name.encode()).hexdigest()[:8],
            "title": name.rsplit(".", 1)[0],
            "days": days,
            "digest": digest,
        }
    else:
        # день недели берём из даты в имени, а если её нет — из подписи
        # («ЧЕТВЕРГ») внутри самого файла, чтобы «нулевые» уроки работали и там
        wd_name = next((k for k in days if k), None)
        data = next(iter(days.values()), {})
        SCHEDULES[name] = {
            "weekday": WEEKDAY_ORDER.get(wd_name) if d is None else d.weekday(),
            "sid": d.isoformat() if d else "f" + hashlib.md5(name.encode()).hexdigest()[:8],
            "title": f"{d.day} {MONTHS_REV[d.month]} {d.year}" if d else name.rsplit(".", 1)[0],
            "sort": d.isoformat() if d else name,
            "data": data,
            "digest": digest,
        }


def sync_refresh():
    """Синхронизирует кэш с папкой.

    Раньше файл, имя которого уже было в кэше, пропускался навсегда — поэтому
    если в облаке заменяли файл с тем же именем (правка расписания на день),
    бот этого не замечал. Теперь каждый файл скачивается целиком, считается
    SHA-256 от ВСЕГО содержимого, и если хэш изменился — файл разбирается заново.
    Если новая версия не скачалась или не разобралась — остаётся старая.
    Возвращает список имён файлов, которые добавились или изменились.
    """
    files = list_folder()
    names_now = {n for n, _ in files}
    changed = []
    for name, links in files:
        known = SCHEDULES.get(name) or WEEK_FILES.get(name)
        try:
            content = download(links)
            digest = hashlib.sha256(content).hexdigest()
            if known and known.get("digest") == digest:
                continue                      # содержимое то же самое
            log.info("%s: %s", "Файл изменился" if known else "Новый файл", name)
            _store_file(name, content, digest)
            changed.append(name)
        except Exception:
            log.exception("Не удалось обработать файл %s (оставляю прежнюю версию)", name)
    for name in list(SCHEDULES):        # удалённые из папки — убираем и у себя
        if name not in names_now:
            log.info("Файл удалён из папки: %s", name)
            del SCHEDULES[name]
    for name in list(WEEK_FILES):
        if name not in names_now:
            log.info("Файл удалён из папки: %s", name)
            del WEEK_FILES[name]
    return changed


def week_file_by_key(key):
    for wf in WEEK_FILES.values():
        if wf["key"] == key:
            return wf
    return None


def by_sid(sid):
    if sid.startswith("w~"):
        _, file_key, wd = sid.split("~", 2)
        wf = week_file_by_key(file_key)
        if not wf or wd not in wf["days"]:
            return None
        return {"sid": sid, "title": f"{canon_weekday(wd)} · {wf['title']}", "data": wf["days"][wd]}
    for s in SCHEDULES.values():
        if s["sid"] == sid:
            return s
    return None


def home_target(sid):
    """Куда ведёт кнопка «домой»: к списку дат или к списку дней недели файла-мастера."""
    if sid.startswith("w~"):
        file_key = sid.split("~", 2)[1]
        return f"wk:{file_key}"
    return "back"


# ───────────────────────── 3.5. Поиск ближайшего урока ─────────────────────────

def primary_week_file():
    """Выбирает самый похожий на главный недельный файл: больше дней/классов."""
    if not WEEK_FILES:
        return None
    return max(
        WEEK_FILES.values(),
        key=lambda wf: (
            len(wf.get("days", {})),
            sum(len(day) for day in wf.get("days", {}).values()),
            wf.get("title", ""),
        ),
    )


def find_classes_data():
    wf = primary_week_file()
    return wf, (wf.get("days", {}) if wf else {})




def lesson_start_minutes(t: str):
    """Начало урока в минутах от полуночи; None, если время не распознано."""
    m = re.search(r"(\d{1,2})[-:.](\d{2})", str(t or ""))
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def subject_rooms(raw):
    """Достаёт номера кабинетов из исходной записи предмета."""
    nums = re.findall(r"\d+", str(raw or ""))
    out = []
    for n in nums:
        if n not in out:
            out.append(n)
    return out


def _unslash_gym(raw):
    """«с/з» = спортзал, а не разделитель подгрупп: «ФК 1 с/з» -> «ФК 1 зал»."""
    return re.sub(r"(?<![а-яё])с\s*/\s*з(?![а-яё])", " зал ", str(raw or ""), flags=re.I)


def _subject_parts(raw):
    """Разбирает ячейку на части по '/'.

    Важное правило для школьной таблицы:
      левая часть до '/' = 1-я подгруппа,
      правая часть после '/' = 2-я подгруппа.

    Поэтому 'ин(м)/ит' — это два разных предмета: иностранный язык у 1-й
    подгруппы и ИТ у 2-й. Они должны быть двумя отдельными кнопками.
    """
    raw = _unslash_gym(raw)
    return str(raw or '').strip().split('/')


def _clean_subject_part(part):
    """Оставляет только название предмета из одной части ячейки."""
    part = _unslash_gym(part).strip()
    if not part:
        return ''
    part = re.sub(r'\d+', ' ', part)
    part = re.sub(r'\bакт(?:овый)?\.?\s*зал\b', ' ', part, flags=re.I)
    part = re.sub(r'\b(?:каб(?:инет)?|зал)\b', ' ', part, flags=re.I)
    # (м), (е), (с) и т.п. — инициалы/метка учителя.
    part = re.sub(r'\s*\([^)]+\)\s*', ' ', part)
    part = re.sub(r'\s+', ' ', part).strip(' /-—_\t')
    if not part:
        return ''
    key = part.lstrip('/').casefold()
    return ABBR.get(key, part.lstrip('/'))


def subject_label(raw):
    """Возвращает название одного предмета. Для ячейки с '/'
    используется первая непустая часть; список предметов строится отдельно
    по каждой части."""
    for part in _subject_parts(raw):
        label = _clean_subject_part(part)
        if label:
            return label
    return ''


def subject_parts_with_groups(raw):
    """[(label, subgroup, raw_part, index)] для всех непустых частей."""
    parts = _subject_parts(raw)
    out = []
    for idx, part in enumerate(parts):
        label = _clean_subject_part(part)
        if not label:
            continue
        subgroup = None if '/' not in str(raw or '') else (1 if idx == 0 else 2)
        out.append((label, subgroup, part, idx))
    return out


def subject_subgroups(raw):
    """Подгруппа предмета в исходной ячейке: (), (1,), (2,) или (1, 2)."""
    groups = [g for _label, g, _part, _idx in subject_parts_with_groups(raw) if g is not None]
    if not groups:
        return ()
    return tuple(sorted(set(groups)))


def subject_display(raw):
    label = subject_label(raw)
    groups = subject_subgroups(raw)
    if not groups:
        return label
    if groups == (1,):
        return f'{label} — 1 подгруппа'
    if groups == (2,):
        return f'{label} — 2 подгруппа'
    return f'{label} — обе подгруппы'


def _part_rooms(part):
    nums = re.findall(r'\d+', str(part or ''))
    out = []
    for n in nums:
        if n not in out:
            out.append(n)
    return out


def subjects_for_class(grade, letter):
    """Уникальные предметы класса. Каждая сторона '/' — отдельный предмет."""
    _, days = find_classes_data()
    found = {}
    for wd in WEEKDAY_NAMES:
        info = days.get(wd, {}).get((int(grade), letter))
        if not info:
            continue
        for _num, _t, subj in info.get('lessons', []):
            for label, _group, _part, _idx in subject_parts_with_groups(subj):
                found.setdefault(label.casefold(), label)
    return [found[k] for k in sorted(found)]


def subject_match_parts(raw, target):
    """Все части ячейки, соответствующие выбранному предмету (может быть
    несколько — например, один и тот же предмет одновременно у обеих
    подгрупп, просто в разных кабинетах)."""
    target_label = str(target or '').strip().casefold()
    return [
        (label, group, part, idx)
        for label, group, part, idx in subject_parts_with_groups(raw)
        if label.casefold() == target_label
    ]


def subject_matches(raw, target):
    return bool(subject_match_parts(raw, target))



def screen_find_grades():
    _, days = find_classes_data()
    grades = sorted({g for day in days.values() for g, _ in day})
    if not grades:
        return "🔎 В общем недельном файле пока нет классов.", kb([], extra_rows=[[btn("🏠 К датам", "back")]])
    return (
        "🔎 <b>Какой предмет ближайший?</b>\nВыбери класс:\n\n<i>Поиск ориентируется по общему файлу со всем расписанием. Рекомендуем перепроверять результат по расписанию на конкретную дату.</i>",
        kb([btn(str(g), f"fg:{g}") for g in grades], extra_rows=[[btn("⬅️ К датам", "back")]]),
    )


def screen_find_letters(grade):
    _, days = find_classes_data()
    letters = sorted({l for day in days.values() for g, l in day if g == int(grade)})
    if not letters:
        return None
    return (
        f"🔎 Класс {grade}. Выбери букву:",
        kb([btn(f"{grade}{l}", f"fl:{grade}:{l}") for l in letters], extra_rows=[[btn("⬅️ Назад", "find")]]),
    )


def screen_find_subjects(grade, letter):
    subjects = subjects_for_class(grade, letter)
    if not subjects:
        return (
            f"🔎 Для {grade}{htmllib.escape(letter)} предметы не нашлись.",
            kb([], extra_rows=[[btn("⬅️ Назад", f"fg:{grade}"), btn("🏠 К датам", "back")]]),
        )
    buttons = [btn(subj, f"fs:{grade}:{letter}:{i}") for i, subj in enumerate(subjects)]
    return (
        f"🔎 <b>{grade}{htmllib.escape(letter)}</b>\nКакой предмет ищем?\n\n<i>Бот ориентируется по общему файлу со всем расписанием. Рекомендуем перепроверять результат по расписанию на конкретную дату.</i>",
        kb(buttons, per_row=2, extra_rows=[[btn("⬅️ Назад", f"fg:{grade}"), btn("🏠 К датам", "back")]]),
    )


def screen_next_lesson(grade, letter, subject_index):
    wf, days = find_classes_data()
    subjects = subjects_for_class(grade, letter)
    try:
        target = subjects[int(subject_index)]
    except (ValueError, IndexError):
        return None

    now = datetime.now(EKB_TZ)
    today = now.date()
    today_idx = today.weekday()
    now_minutes = now.hour * 60 + now.minute
    hits = []

    for wd, day_data in days.items():
        info = day_data.get((int(grade), letter))
        if not info:
            continue
        wd_idx = WEEKDAY_ORDER.get(wd)
        if wd_idx is None:
            continue
        offset = (wd_idx - today_idx) % 7
        lesson_date = today + timedelta(days=offset)

        for num, t, subj in info.get('lessons', []):
            matches = subject_match_parts(subj, target)
            if not matches:
                continue
            start_min = lesson_start_minutes(t)
            if offset == 0 and start_min is not None and start_min <= now_minutes:
                continue
            hits.append((offset, lesson_date, wd, num, t, matches, start_min or 9999))

    if not hits:
        body = (
            f'Не нашёл <b>{htmllib.escape(str(target))}</b> у '
            f'{grade}{htmllib.escape(letter)} в недельном файле.'
        )
    else:
        offset, lesson_date, wd, num, t, matches, _start_min = min(
            hits, key=lambda x: (x[0], x[6], x[3])
        )
        when = 'сегодня' if offset == 0 else ('завтра' if offset == 1 else f'через {plural_days(offset)}')
        label = matches[0][0]

        if len(matches) == 1:
            _label, group, raw_part, _idx = matches[0]
            groups_line = ''
            if group == 1:
                groups_line = '\n👥 1 подгруппа'
            elif group == 2:
                groups_line = '\n👥 2 подгруппа'
            rooms = _part_rooms(raw_part)
            room_line = f"\n🚪 Кабинет: {htmllib.escape(' / '.join(rooms))}" if rooms else ''
        else:
            # предмет одновременно у нескольких частей (обычно — у обеих
            # подгрупп сразу, просто в разных кабинетах)
            sub_lines = []
            for _label, group, raw_part, _idx in sorted(matches, key=lambda m: (m[1] is None, m[1])):
                rooms = _part_rooms(raw_part)
                room_txt = htmllib.escape(' / '.join(rooms)) if rooms else '—'
                gtxt = f'{group} подгруппа' if group else 'без подгруппы'
                sub_lines.append(f'👥 {gtxt} — каб. {room_txt}')
            groups_line = '\n' + '\n'.join(sub_lines)
            room_line = ''

        body = (
            f'🔎 <b>{grade}{htmllib.escape(letter)} · {htmllib.escape(label)}</b>\n'
            f'Ближайший урок: <b>{canon_weekday(wd)}, {lesson_date.day} {MONTHS_REV[lesson_date.month]}</b> ({when})\n'
            f'⏰ Урок №{num} · {htmllib.escape(fmt_time(t))}{groups_line}{room_line}'
        )
        if wf:
            body += f"\n\n<i>По файлу: {htmllib.escape(wf['title'])}</i>"
    return body, kb([], extra_rows=[[btn('⬅️ К предметам', f'fl:{grade}:{letter}'), btn('🏠 К датам', 'back')]])


def screen_holidays():
    holidays = load_holidays()
    parsed = []
    for title, start_s, end_s in holidays:
        try:
            start = date.fromisoformat(start_s)
            end = date.fromisoformat(end_s)
        except (TypeError, ValueError):
            continue
        if end >= start:
            parsed.append((start, end, str(title)))
    parsed.sort()
    if not parsed:
        return (
            '🏖 <b>Каникулы</b>\n\n'
            'Даты каникул пока не заполнены в <code>school_calendar.py</code>.\n'
            'После изменения файла перезапусти бота — календарь перечитается.',
            kb([], extra_rows=[[btn('⬅️ К датам', 'back')]])
        )
    today = today_ekb()
    lines = ['🏖 <b>Каникулы</b>']
    current_or_next = None
    for start, end, title in parsed:
        if start <= today <= end:
            left = (end - today).days
            current_or_next = f'🏖 Сейчас: <b>{htmllib.escape(title)}</b> — до конца {plural_days(left)}'
            break
        if today < start and current_or_next is None:
            current_or_next = f'⏳ До «{htmllib.escape(title)}»: {plural_days((start - today).days)}'
            break
    if current_or_next:
        lines.append('\n' + current_or_next)
    lines.append('')
    for start, end, title in parsed:
        lines.append(f'• <b>{htmllib.escape(title)}</b>: {start.day:02d}.{start.month:02d}.{start.year} — {end.day:02d}.{end.month:02d}.{end.year}')
    return '\n'.join(lines), kb([], extra_rows=[[btn('⬅️ К датам', 'back')]])


# ───────────────────────── 4. Бот (без aiogram, только requests) ─────────────────────────

TG = requests.Session()   # для Telegram системный VPN/прокси разрешён
if os.getenv("TG_PROXY"):     # например socks5h://127.0.0.1:1080 (нужен pip install pysocks)
    TG.proxies = {"http": os.environ["TG_PROXY"], "https": os.environ["TG_PROXY"]}


def tg(method, **params):
    r = TG.post(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}", json=params, timeout=70)
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"{method}: {data.get('description')}")
    return data["result"]


def btn(text, data):
    return {"text": text, "callback_data": data}


def kb(buttons, per_row=4, extra_rows=()):
    rows = [buttons[i:i + per_row] for i in range(0, len(buttons), per_row)]
    rows.extend(extra_rows)
    return {"inline_keyboard": rows}


def screen_dates():
    items = sorted(list(SCHEDULES.values()), key=lambda x: x["sort"])
    buttons = [btn(s["title"], f"d:{s['sid']}") for s in items]
    extra = [[btn("🔎 Когда следующий урок?", "find")]]
    extra += [[btn("🏫 У каких классов есть урок?", "q")]]
    extra += [[btn("🏖 Каникулы", "hol")]]
    extra += [[btn(f"📚 {wf['title']}", f"wk:{wf['key']}")] for wf in WEEK_FILES.values()]
    if not buttons and len(extra) == 1:
        return "Пока расписаний в папке нет — попробуй чуть позже.", None
    markup = kb(buttons, per_row=2, extra_rows=extra)
    top_lines = []
    status = holiday_status()
    if status:
        top_lines.append(status)
    weather = weather_line()
    if weather:
        top_lines.append(weather)
    head = "За какое число нужно расписание?"
    if top_lines:
        head = "\n".join(top_lines) + "\n\n" + head
    return head, markup


def screen_weekdays(file_key):
    wf = week_file_by_key(file_key)
    if not wf:
        return None
    days_sorted = sorted(wf["days"].keys(), key=lambda w: WEEKDAY_ORDER.get(w, 99))
    buttons = [btn(canon_weekday(w), f"d:w~{file_key}~{w}") for w in days_sorted]
    markup = kb(buttons, per_row=2, extra_rows=[[btn("⬅️ К датам", "back")]])
    return f"📚 {htmllib.escape(wf['title'])}\nВыбери день недели:", markup


def screen_grades(sid):
    s = by_sid(sid)
    if not s:
        return None
    grades = sorted({g for g, _ in s["data"]})
    markup = kb(
        [btn(str(g), f"g:{sid}:{g}") for g in grades],
        extra_rows=[[btn("⬅️ К датам", home_target(sid))]],
    )
    return f"📅 {htmllib.escape(s['title'])}\nВыбери класс:", markup


def screen_letters(sid, grade):
    s = by_sid(sid)
    if not s:
        return None
    letters = sorted({l for g, l in s["data"] if g == int(grade)})
    markup = kb(
        [btn(f"{grade}{l}", f"c:{sid}:{grade}:{l}") for l in letters],
        extra_rows=[[btn("⬅️ Назад", f"d:{sid}")]],
    )
    return f"📅 {htmllib.escape(s['title'])}\nКласс {grade}. Выбери букву:", markup


# ───────────────────────── Понедельник и пропуски ─────────────────────────

TALKS_TITLE = "Разговоры о важном"
TALKS_TIME = "8:00 - 8:30"

HORIZONS_TITLE = "Россия — мои горизонты"
HORIZONS_TIME = "8:00 - 8:30"

def build_lesson_lines(lessons, weekday_idx):
    """Строки уроков: по порядку номеров, пропуски — «N. -».
    В понедельник (weekday_idx == 0) первой строкой идёт «Разговоры о важном».
    В четверг (weekday_idx == 3) первой строкой идёт «Россия — мои горизонты» нулевым уроком."""
    items = sorted(lessons, key=lambda x: x[0])
    
    # Очищаем дубликаты из таблицы, чтобы не было накладок в ОЗУ
    if weekday_idx == 0:
        items = [it for it in items if TALKS_TITLE.casefold() not in str(it[2]).casefold()]
    elif weekday_idx == 3:
        items = [it for it in items if "горизонт" not in str(it[2]).casefold()]
        
    lines = []
    
    # Инжект нулевых уроков в прод расписания
    if weekday_idx == 0:
        lines.append(f"0. {TALKS_TIME} {TALKS_TITLE}")
    elif weekday_idx == 3:
        lines.append(f"0. {HORIZONS_TIME} {HORIZONS_TITLE}")
        
    prev = None
    for num, t, subj in items:
        if prev is not None and 1 < num - prev <= 8:
            for gap in range(prev + 1, num):
                lines.append(f"{gap}. -")
        lines.append(
            f"{num}. {htmllib.escape(fmt_time(t))} {htmllib.escape(fmt_subject(subj))}"
        )
        prev = num if prev is None else max(prev, num)
    return lines

def sid_weekday(sid):
    """Возвращает индекс дня недели (понедельник=0) по идентификатору расписания.

    Для обычного расписания sid — дата в формате YYYY-MM-DD.
    Для недельного файла sid имеет вид w~ключ~название_дня.
    """
    if isinstance(sid, str) and sid.startswith("w~"):
        parts = sid.split("~", 2)
        if len(parts) == 3:
            weekday = find_weekday(parts[2])
            return WEEKDAY_ORDER.get(weekday)
        return None

    try:
        return date.fromisoformat(str(sid)).weekday()
    except (TypeError, ValueError):
        return None


def screen_schedule(sid, grade, letter):
    s = by_sid(sid)
    if not s:
        return None
    info = s["data"].get((int(grade), letter))
    lines = [f"<b>{grade}{htmllib.escape(letter)}</b>  ({htmllib.escape(s['title'])})"]
    if info:
        for note in info.get("notices", []):
            lines.append(f"📌 {htmllib.escape(note)}")
        if info["lessons"]:
            wd_idx = sid_weekday(sid)
            if wd_idx is None:
                wd_idx = s.get("weekday")
            lines.extend(build_lesson_lines(info["lessons"], wd_idx))
        elif not info.get("notices"):
            lines.append("Уроков в этот день нет 🎉")
    else:
        lines.append("Для этого класса данных нет.")
    markup = kb(
        [],
        extra_rows=[[btn("⬅️ Другой класс", f"d:{sid}"), btn("🏠 К датам", home_target(sid))]],
    )
    return "\n".join(lines), markup


# ───────────────────────── «У каких классов есть урок» ─────────────────────────

def is_combined(raw) -> bool:
    """Совмещённая ячейка: через '/' записано несколько уроков/подгрупп
    («кит50/нем65», «труд16/труд8»). «с/з» (спортзал) совмещённым не считается."""
    return "/" in _unslash_gym(raw)


def day_subjects(sid):
    """Предметы выбранного дня (только одиночные уроки, без «Разговоров о важном»
    и «России — моих горизонтов»), отсортированные по алфавиту. None — дня нет."""
    s = by_sid(sid)
    if not s:
        return None
    found = {}
    for info in s["data"].values():
        for _num, _t, subj in info.get("lessons", []):
            if is_combined(subj) or is_daily_banner(subj):
                continue
            label = _clean_subject_part(subj)
            if label:
                found.setdefault(label.casefold(), label)
    return [found[k] for k in sorted(found)]


# запасное правило смен, если в названии листа нет «1 смена» / «2 смена»
def _parse_class_list(value):
    """'5,7,9,10,11,8ю' -> ({5, 7, 9, 10, 11}, {(8, 'ю')}): целые классы и отдельные параллели."""
    grades, classes = set(), set()
    for tok in re.split(r"[\s,;]+", str(value or "").casefold()):
        m = re.fullmatch(r"(\d{1,2})([а-яёa-z]\d?)?", tok)
        if not m:
            continue
        if m.group(2):
            classes.add((int(m.group(1)), m.group(2).translate(LAT2CYR)))
        else:
            grades.add(int(m.group(1)))
    return grades, classes


SHIFT1_GRADES, SHIFT1_CLASSES = _parse_class_list(os.getenv("SHIFT1_CLASSES") or "5,7,9,10,11,8ю")
SHIFT2_GRADES, SHIFT2_CLASSES = _parse_class_list(os.getenv("SHIFT2_CLASSES") or "6,8")


def shift_of(sheet_title, grade, letter):
    """-> (номер смены или None, подпись). Сначала смотрим на название листа («1 смена»),
    если там смены нет — по классу: 1 смена: 5, 7, 9, 10, 11 и 8ю; 2 смена: 6 и остальные 8-е."""
    t = str(sheet_title or "").casefold()
    m = re.search(r"([12])\s*смен", t)
    if m:
        return int(m.group(1)), f"{m.group(1)} смена"
    g, l = int(grade), str(letter).casefold()
    # отдельный класс (8ю) важнее целой параллели (8)
    if (g, l) in SHIFT1_CLASSES:
        return 1, "1 смена"
    if (g, l) in SHIFT2_CLASSES:
        return 2, "2 смена"
    if g in SHIFT1_GRADES:
        return 1, "1 смена"
    if g in SHIFT2_GRADES:
        return 2, "2 смена"
    return None, str(sheet_title or "Остальные")


def classes_with_lesson(sid, subject):
    """У каких классов в выбранный день есть этот предмет (только одиночные уроки).

    -> список записей {"cls": (класс, буква), "shift": (№, подпись), "num", "time", "rooms"},
    по одной на каждый урок; None, если расписания нет."""
    s = by_sid(sid)
    if not s:
        return None
    target = str(subject or "").casefold()
    out = []
    for (grade, letter), info in sorted(s["data"].items()):
        shift = shift_of(info.get("shift"), grade, letter)
        for num, t, subj in info.get("lessons", []):
            if is_combined(subj) or is_daily_banner(subj):
                continue
            if _clean_subject_part(subj).casefold() == target:
                out.append({"cls": (grade, letter), "shift": shift, "num": num,
                            "time": t, "rooms": subject_rooms(subj)})
    return out


def _room_key(room):
    return (0, int(room), room) if room.isdigit() else ((1, 0, room) if room else (2, 0, ""))


def format_by_shift_and_room(entries):
    """{подпись смены: [строки]} — внутри смены кабинеты по возрастанию,
    в кабинете уроки строго по очереди (по номеру/времени урока)."""
    shifts = {}
    for e in entries:
        room = "/".join(e["rooms"])
        shifts.setdefault(e["shift"], {}).setdefault(room, []).append(e)
    blocks = {}
    for shift in sorted(shifts, key=lambda x: (x[0] is None, x[0] or 0, x[1])):
        lines = []
        for room in sorted(shifts[shift], key=_room_key):
            lines.append(f"🚪 <u>каб. {htmllib.escape(room)}</u>" if room else "🚪 <u>кабинет не указан</u>")
            for e in sorted(shifts[shift][room],
                            key=lambda e: (e["num"], lesson_start_minutes(e["time"]) or 0, e["cls"])):
                g, l = e["cls"]
                lines.append(f"<b>{g}{htmllib.escape(l)}</b> — {e['num']} ур. {htmllib.escape(fmt_time(e['time']))}")
        blocks[shift[1]] = lines
    return blocks


def screen_q_source():
    buttons = [[btn(f"📚 Общий: {wf['title']}", f"qw:{wf['key']}")] for wf in WEEK_FILES.values()]
    if SCHEDULES:
        buttons.append([btn("📅 Отдельные дни (файлы на дату)", "qd")])
    buttons.append([btn("🏠 К датам", "back")])
    if len(buttons) == 1:
        return "Пока расписаний в папке нет — попробуй чуть позже.", kb([], extra_rows=buttons)
    return (
        "🔎 <b>У каких классов есть урок?</b>\nПо какому файлу смотрим?\n\n"
        "<i>«Общий» — один файл на всю неделю, «отдельные дни» — файлы, выложенные на конкретную дату.</i>",
        kb([], extra_rows=buttons),
    )


def screen_q_weekdays(file_key):
    wf = week_file_by_key(file_key)
    if not wf:
        return None
    days = sorted(wf["days"].keys(), key=lambda w: WEEKDAY_ORDER.get(w, 99))
    buttons = [btn(canon_weekday(w), f"qx:w~{file_key}~{w}") for w in days]
    return (
        f"🔎 <b>{htmllib.escape(wf['title'])}</b>\nКакой день недели?",
        kb(buttons, per_row=3, extra_rows=[[btn("⬅️ Назад", "q"), btn("🏠 К датам", "back")]]),
    )


def screen_q_dates():
    items = sorted(SCHEDULES.values(), key=lambda x: x["sort"])
    if not items:
        return None
    return (
        "🔎 <b>Отдельные дни</b>\nЗа какое число?",
        kb([btn(i["title"], f"qx:{i['sid']}") for i in items], per_row=2,
           extra_rows=[[btn("⬅️ Назад", "q"), btn("🏠 К датам", "back")]]),
    )


def _q_back(sid):
    return f"qw:{sid.split('~', 2)[1]}" if sid.startswith("w~") else "qd"


def screen_q_subjects(sid):
    s = by_sid(sid)
    subjects = day_subjects(sid)
    if s is None or subjects is None:
        return None
    nav = [[btn("⬅️ Назад", _q_back(sid)), btn("🏠 К датам", "back")]]
    if not subjects:
        return f"🔎 {htmllib.escape(s['title'])}\nОдиночных уроков не нашлось.", kb([], extra_rows=nav)
    buttons = [btn(sub, f"qr:{sid}:{i}") for i, sub in enumerate(subjects)]
    return (
        f"🔎 <b>{htmllib.escape(s['title'])}</b>\nКакой предмет ищем?",
        kb(buttons, per_row=2, extra_rows=nav),
    )


def screen_q_result(sid, subject_index, shift_label=None):
    s = by_sid(sid)
    subjects = day_subjects(sid)
    try:
        subject = subjects[int(subject_index)]
    except (TypeError, ValueError, IndexError):
        return None
    if s is None:
        return None
    blocks = format_by_shift_and_room(classes_with_lesson(sid, subject) or [])
    head = (f"🔎 <b>{htmllib.escape(subject)}</b> — {htmllib.escape(s['title'])}\n"
            "<i>только одиночные уроки, без подгрупп и совмещённых</i>")
    nav = [btn("⬅️ Другой предмет", f"qx:{sid}"), btn("🏠 К датам", "back")]
    if not blocks:
        return head + "\n\nВ этот день такого урока у классов нет.", kb([], extra_rows=[nav])

    def render(labels):
        return "\n".join([head] + [f"\n<b>{htmllib.escape(l)}:</b>\n" + "\n".join(blocks[l]) for l in labels])

    text = render(list(blocks))
    rows = [nav]
    if len(text) > 3800:                       # лимит Telegram — 4096: показываем по одной смене
        label = shift_label if shift_label in blocks else next(iter(blocks))
        text = render([label])
        if len(text) > 3900:
            text = text[:3900].rsplit("\n", 1)[0] + "\n…"
        rows.insert(0, [btn(("• " if l == label else "") + l, f"qr:{sid}:{subject_index}:{l}") for l in blocks])
    return text, kb([], extra_rows=rows)


def route_callback(data):
    """Единый разбор нажатий кнопок: 'вид:арг:арг' -> (текст, клавиатура) или None.
    Его используют и Telegram (оба файла), и VK."""
    kind, *a = str(data).split(":")
    if kind == "back":
        return screen_dates()
    if kind == "find":
        return screen_find_grades()
    if kind == "hol":
        return screen_holidays()
    if kind == "fg":
        return screen_find_letters(a[0])
    if kind == "fl":
        return screen_find_subjects(a[0], a[1])
    if kind == "fs":
        return screen_next_lesson(a[0], a[1], a[2])
    if kind == "wk":
        return screen_weekdays(a[0])
    if kind == "d":
        return screen_grades(a[0])
    if kind == "g":
        return screen_letters(a[0], a[1])
    if kind == "c":
        return screen_schedule(a[0], a[1], a[2])
    if kind == "q":
        return screen_q_source()
    if kind == "qw":
        return screen_q_weekdays(a[0])
    if kind == "qd":
        return screen_q_dates()
    if kind == "qx":
        return screen_q_subjects(a[0])
    if kind == "qr":
        return screen_q_result(a[0], a[1], a[2] if len(a) > 2 else None)
    return None


def handle_message(msg):
    text = (msg.get("text") or "").strip()
    chat_id = msg["chat"]["id"]
    if text.startswith("/start"):
        body, markup = screen_dates()
        if markup:
            body = "Привет! 👋 Я показываю расписание уроков.\n\n" + body
        tg("sendMessage", chat_id=chat_id, text=body, reply_markup=markup, parse_mode="HTML")
    elif text.startswith("/update"):
        sync_refresh()
        tg("sendMessage", chat_id=chat_id, text=f"Обновлено. Расписаний в базе: {len(SCHEDULES)}")


def handle_callback(cb):
    res = route_callback(cb["data"])
    if res is None:
        tg("answerCallbackQuery", callback_query_id=cb["id"],
           text="Это расписание уже удалили, нажми /start", show_alert=True)
        return
    tg("answerCallbackQuery", callback_query_id=cb["id"])
    text, markup = res
    m = cb["message"]
    try:
        tg("editMessageText", chat_id=m["chat"]["id"], message_id=m["message_id"],
           text=text, reply_markup=markup or {"inline_keyboard": []}, parse_mode="HTML")
    except RuntimeError as e:
        if "not modified" not in str(e):
            raise


STOP_EVENT = threading.Event()      # «пора останавливаться» — для запуска внутри приложения (Android), где процесс не убить
POLL_TIMEOUT = _env_int("POLL_TIMEOUT", 50)


def request_stop():
    STOP_EVENT.set()


def refresher():
    while not STOP_EVENT.is_set():
        try:
            sync_refresh()
        except Exception:
            log.exception("Не удалось обновить папку")
        STOP_EVENT.wait(REFRESH_SECONDS)


def run_bot():
    threading.Thread(target=refresher, daemon=True).start()
    while True:
        try:
            me = tg("getMe")
            break
        except requests.RequestException as e:
            log.error("Нет связи с Telegram (включи VPN на устройстве?): %s", e.__class__.__name__)
            if STOP_EVENT.wait(10):
                return
        except RuntimeError as e:
            sys.exit(f"Telegram отклонил токен: {e}")
    log.info("Бот запущен: @%s", me.get("username"))
    offset = None
    while not STOP_EVENT.is_set():
        params = {"timeout": POLL_TIMEOUT, "allowed_updates": ["message", "callback_query"]}
        if offset:
            params["offset"] = offset
        try:
            updates = tg("getUpdates", **params)
        except Exception:
            log.exception("Ошибка связи с Telegram, пробую снова")
            STOP_EVENT.wait(3)
            continue
        for u in updates:
            offset = u["update_id"] + 1
            try:
                if "callback_query" in u:
                    handle_callback(u["callback_query"])
                elif "message" in u:
                    handle_message(u["message"])
            except Exception:
                log.exception("Ошибка обработки обновления")


# ───────────────────────── запуск ─────────────────────────

def debug():
    for n, links in list_folder():
        days = parse_days(download(links))
        d = date_from_name(n)
        kind = "файл-мастер на неделю" if (d is None and len(days) > 1) else "обычный день"
        print(f"\n=== {n} ({kind}), дней найдено: {len(days)}")
        for wd, data in sorted(days.items(), key=lambda kv: WEEKDAY_ORDER.get(kv[0], -1)):
            print(f"--- {canon_weekday(wd) if wd else '(без подписи дня)'}: найдено классов {len(data)}")
            by_shift = {}
            for (g, l), v in sorted(data.items()):
                by_shift.setdefault(v["shift"], []).append(f"{g}{l}")
            for shift, cl in by_shift.items():
                print(f"[{shift}] {len(cl)}: {' '.join(cl)}")
            with_notices = {f"{g}{l}": v["notices"] for (g, l), v in data.items() if v["notices"]}
            if with_notices:
                print("Заметки (без номера урока):", with_notices)
            empty = [f"{g}{l}" for (g, l), v in sorted(data.items()) if not v["lessons"] and not v["notices"]]
            print("Классы без уроков:", " ".join(empty) or "нет")
            for k in [(7, "г"), (8, "ю")]:
                if k in data:
                    print(f"{k[0]}{k[1]}:", data[k]["lessons"], data[k]["notices"])


def entry():
    """Запуск бота из лаунчера внутри приложения (без отдельного процесса)."""
    logging.basicConfig(level=logging.INFO)
    if not BOT_TOKEN:
        sys.exit("Не задан токен бота")
    run_bot()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    if "--debug" in sys.argv:
        debug()
    else:
        if not BOT_TOKEN:
            sys.exit("Задай токен: BOT_TOKEN=... python schedule_bot.py")
        run_bot()
