"""Источники расписания (только .xlsx) и разбор каникул. Без побочных эффектов при импорте.

Поддерживаются (вид определяется по самой ссылке):
  mail    — публичная папка Облака Mail.ru   https://cloud.mail.ru/public/XXXX/YYYY
  yandex  — публичная папка/файл Яндекс.Диска https://disk.yandex.ru/d/...  или  https://yadi.sk/d/...
  gdrive  — публичная папка Google Drive      https://drive.google.com/drive/folders/ID
  direct  — прямые ссылки на .xlsx (несколько — через запятую или с новой строки)
  local   — папка на самом устройстве          /sdcard/Download/schedule   или   C:\\schedule
"""
import html as htmllib
import os
import re
from datetime import date
from urllib.parse import quote, unquote, urlparse

KIND_TITLES = {
    "mail": "Облако Mail.ru", "yandex": "Яндекс.Диск", "gdrive": "Google Drive",
    "direct": "прямые ссылки на .xlsx", "local": "папка на устройстве",
}


def _split_links(value):
    return [p for p in re.split(r"[\s,;]+", str(value or "").strip()) if p]


def detect(value):
    """-> (вид, данные) или (None, None), если источник не распознан."""
    value = str(value or "").strip()
    if not value:
        return None, None
    m = re.search(r"cloud\.mail\.ru/public/([^/\s?#]+/[^/\s?#]+)", value)
    if m:
        return "mail", m.group(1)
    if re.fullmatch(r"[^/\s?#:\\]+/[^/\s?#:\\]+", value):          # «5U6H/ddj3h89S9» — как раньше
        return "mail", value
    if re.search(r"(?:disk\.yandex\.[a-z.]+|yadi\.sk)/(?:d|i)/", value):
        return "yandex", value.split()[0]
    m = re.search(r"drive\.google\.com/drive/(?:u/\d+/)?folders/([\w-]+)", value)
    if m:
        return "gdrive", m.group(1)
    links = _split_links(value)
    if links and all(re.match(r"https?://", l, re.I) and urlparse(l).path.lower().endswith(".xlsx") for l in links):
        return "direct", links
    path = os.path.expanduser(value)
    if os.path.isdir(path):
        return "local", path
    return None, None


# ───────────────────────── перечисление файлов ─────────────────────────
# Каждая функция возвращает [(имя_файла, [ссылки_для_скачивания])], только .xlsx.

def _is_xlsx(name):
    return str(name or "").lower().endswith(".xlsx")


def list_yandex(session, public_key, headers=None):
    """Публичное API Яндекс.Диска, токен не нужен."""
    r = session.get("https://cloud-api.yandex.net/v1/disk/public/resources",
                    params={"public_key": public_key, "limit": 500}, headers=headers, timeout=20)
    r.raise_for_status()
    data = r.json()
    items = data.get("_embedded", {}).get("items") if data.get("type") == "dir" else [data]
    out = {}
    for it in items or []:
        if it.get("type") == "file" and _is_xlsx(it.get("name")) and it.get("file"):
            out[it["name"]] = [it["file"]]
    return list(out.items())


def list_gdrive(session, folder_id, headers=None):
    """Публичная папка Google Drive: читаем её «встроенный» вид и берём только загруженные .xlsx."""
    r = session.get("https://drive.google.com/embeddedfolderview", params={"id": folder_id},
                    headers=headers, timeout=20)
    r.raise_for_status()
    page = r.text
    out = {}
    for m in re.finditer(r'id="entry-([\w-]+)"', page):
        chunk = page[m.end(): m.end() + 1500]
        t = re.search(r'flip-entry-title[^>]*>([^<]+)<', chunk)
        if not t:
            continue
        name = htmllib.unescape(t.group(1)).strip()
        if _is_xlsx(name):
            fid = m.group(1)
            out[name] = [f"https://drive.google.com/uc?export=download&id={fid}"]
    return list(out.items())


def list_direct(links):
    out, used = {}, set()
    for i, url in enumerate(links, 1):
        name = unquote(os.path.basename(urlparse(url).path)) or f"table{i}.xlsx"
        if name in used:
            name = f"{i}_{name}"
        used.add(name)
        out[name] = [url]
    return list(out.items())


def list_local(path):
    out = []
    for name in sorted(os.listdir(path)):
        if _is_xlsx(name) and not name.startswith("~$"):          # «~$» — временные файлы Excel
            out.append((name, ["file://" + os.path.join(path, name)]))
    return out


def list_source(kind, data, session, headers=None):
    if kind == "yandex":
        return list_yandex(session, data, headers)
    if kind == "gdrive":
        return list_gdrive(session, data, headers)
    if kind == "direct":
        return list_direct(data)
    if kind == "local":
        return list_local(data)
    raise ValueError(f"неизвестный источник: {kind}")


# ───────────────────────── каникулы ─────────────────────────
# Формат одной строки:  Название; ГГГГ-ММ-ДД; ГГГГ-ММ-ДД   (даты включительно)

DEFAULT_HOLIDAYS = (
    "Осенних каникул; 2026-10-26; 2026-11-03\n"
    "Зимних каникул; 2026-12-31; 2027-01-10\n"
    "Весенних каникул; 2027-03-27; 2027-04-04\n"
    "Летних каникул; 2027-05-27; 2027-08-31"
)


def parse_holidays(text):
    """-> (список (название, начало, конец), список ошибок по строкам)."""
    items, errors = [], []
    for n, line in enumerate(str(text or "").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split(";")]
        if len(parts) != 3 or not parts[0]:
            errors.append(f"строка {n}: нужен вид «Название; 2026-12-31; 2027-01-10»")
            continue
        try:
            start, end = date.fromisoformat(parts[1]), date.fromisoformat(parts[2])
        except ValueError:
            errors.append(f"строка {n}: дата должна быть вида ГГГГ-ММ-ДД")
            continue
        if end < start:
            errors.append(f"строка {n}: конец раньше начала")
            continue
        items.append((parts[0], parts[1], parts[2]))
    return items, errors
