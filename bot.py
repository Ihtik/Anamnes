"""Send links to new, relevant public Bashkortostan publications."""

import asyncio
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
import gzip
import hashlib
import logging
import os
import re
import sqlite3
from pathlib import Path
from time import monotonic
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
    KeyboardButton, Message, ReplyKeyboardMarkup,
)
from bs4 import BeautifulSoup


LOG = logging.getLogger("bashkort_monitor")
BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
ALLOWED_USERNAME = os.getenv("ALLOWED_USERNAME", "kr72z").lstrip("@").casefold()
POLL_SECONDS = max(60, int(os.getenv("POLL_SECONDS", "300")))
DATA_DIR = Path(os.getenv("DATA_DIR", "/app/data"))
DB_PATH = DATA_DIR / "monitor.sqlite3"

SOURCES = {
    "bashinform": "https://www.bashinform.ru/news",
    "svoboda": "https://www.svoboda.org/z/24258",
    "pravitelstvorb": "https://pravitelstvorb.ru/news/",
    "itbashkortostan": "https://it.bashkortostan.ru/presscenter/news/",
    "prufy": "https://prufy.ru/",
    "ufa1": "https://ufa1.ru/",
    "bashnews": "https://bash.news/",
    "gtrkrb": "https://gtrkrb.ru/news-list",
    "igazeta": "https://i-gazeta.com/",
    "bashgazet": "https://rus.bashgazet.ru/",
    "realnoe": "https://realnoevremya.ru/region/bashkortostan",
    "utv": "https://utv.ru/",
    "bezformata": "https://ufa.bezformata.com/",
    "kulturarb": "https://kulturarb.ru/ru/news",
    "gorodufa": "https://gorodufa.ru/about/info/news/",
    "erbash": "https://bashkortostan.er.ru/activity/news",
    "mgazeta": "https://mgazeta.com/",
    "gorobzor": "https://gorobzor.ru/novosti",
    "resbash": "https://resbash.ru/feed",
    "rbcufa": "https://ufa.rbc.ru/",
    "glavarb": "https://glavarb.ru/ru/",
    "radiyhabirov": "https://vk.ru/radiyhabirov",
}
FRESH_FOR = timedelta(minutes=60)
ARCHIVE_TARGET = 50
ARCHIVE_LAST_PAGE = 100
SCAN_LOCK = asyncio.Lock()
DELIVERY_LOCK = asyncio.Lock()
PERSON = re.compile(
    r"\b(?:писател|поэт|уч[её]н(?:ый|ые|ых|ого|ому|ым|ыми|ая|ой|ую)|"
    r"историк|артист|акт[её]р|пев[её]ц|художник|режисс[её]р|музыкант|"
    r"интеллигенц|деятел[ья] культур|профессор|академик|журналист)",
    re.I,
)
SUPPORT = re.compile(
    r"\b(?:поддерж|одобр|поблагодар|благодарн|высоко оценил|"
    r"выступил в поддержку|лояльн|похвал|положительно оценил)",
    re.I,
)
AUTHORITY = re.compile(r"\b(?:хабиров|путин|власт|правительств|глав[аеыу] республик)", re.I)
INDEPENDENCE = re.compile(
    r"независимост|суверенитет|распад[а-я ]{0,15}(рф|росси)|"
    r"развал[а-я ]{0,15}(рф|росси)|самоопределени",
    re.I,
)
BASHKORT_ISSUES = re.compile(
    r"баймакск|алсынов|куштау|политзаключ|политическ[а-я ]{0,12}дел|"
    r"протест[а-я ]{0,20}башкир|башкир[а-я ]{0,20}протест",
    re.I,
)
AI_TOPIC = re.compile(
    r"искусственн[а-я ]{0,15}интеллект|нейросет|машинн[а-я ]{0,10}обучен|\bИИ\b",
    re.I,
)
BASHKIR_LANGUAGE = re.compile(
    r"башкирск[а-я ]{0,10}язык|башҡорт\s+тел[еә]|башкир[а-я ]{0,12}лексик|"
    r"башкир[а-я ]{0,12}перевод",
    re.I,
)
TAXI_TOPIC = re.compile(r"\bтакси\b|таксист|таксопарк|агрегатор[а-я ]{0,15}такси", re.I)
REGION = re.compile(r"башкир|башкортостан|уф[аеыу]|республик", re.I)
BASHKIR_KEYWORD = re.compile(r"\bбашкир\w*", re.I)
GRANTS_SCIENCE = re.compile(
    r"\bгрант\w*|\bнаук\w*|\bнауч\w*|\bуч[её]н\w*|"
    r"\bисследован\w*|\bисследователь\w*|\bлаборатор\w*|\bРНФ\b|\bРФФИ\b", re.I,
)


def db() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DB_PATH)
    connection.execute(
        "CREATE TABLE IF NOT EXISTS seen (url TEXT PRIMARY KEY, sent INTEGER NOT NULL DEFAULT 0)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
    connection.execute("CREATE TABLE IF NOT EXISTS feedback_items (id TEXT PRIMARY KEY, title TEXT NOT NULL)")
    connection.execute("CREATE TABLE IF NOT EXISTS exclusions (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT UNIQUE NOT NULL)")
    connection.execute(
        "CREATE TABLE IF NOT EXISTS pending (url TEXT PRIMARY KEY, found_at TEXT NOT NULL, title TEXT NOT NULL DEFAULT '')"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS older (url TEXT PRIMARY KEY, title TEXT NOT NULL, "
        "published_at TEXT NOT NULL, source TEXT NOT NULL, sent INTEGER NOT NULL DEFAULT 0, "
        "body_length INTEGER NOT NULL DEFAULT 0)"
    )
    older_columns = {row[1] for row in connection.execute("PRAGMA table_info(older)")}
    if "body_length" not in older_columns:
        connection.execute("ALTER TABLE older ADD COLUMN body_length INTEGER NOT NULL DEFAULT 0")
    if "topics" not in older_columns:
        connection.execute("ALTER TABLE older ADD COLUMN topics TEXT NOT NULL DEFAULT ''")
    pending_columns = {row[1] for row in connection.execute("PRAGMA table_info(pending)")}
    if "title" not in pending_columns:
        connection.execute("ALTER TABLE pending ADD COLUMN title TEXT NOT NULL DEFAULT ''")
    if not connection.execute(
        "SELECT 1 FROM settings WHERE key='freshness_policy'"
    ).fetchone():
        connection.execute("DELETE FROM pending")
        connection.execute(
            "INSERT INTO settings(key, value) VALUES('freshness_policy', '1')"
        )
    if not connection.execute(
        "SELECT 1 FROM settings WHERE key='older_fallback_policy'"
    ).fetchone():
        # Previously skipped older links were stored as seen without their dates.
        connection.execute("DELETE FROM seen WHERE sent=0")
        connection.execute(
            "INSERT INTO settings(key, value) VALUES('older_fallback_policy', '1')"
        )
    if not connection.execute(
        "SELECT 1 FROM settings WHERE key='content_scope_policy'"
    ).fetchone():
        # Recheck unsent links after narrowing extraction to the article text.
        connection.execute("DELETE FROM pending")
        connection.execute("DELETE FROM older WHERE sent=0 OR url IN "
                           "(SELECT url FROM seen WHERE sent=0)")
        connection.execute("DELETE FROM seen WHERE sent=0")
        connection.execute(
            "INSERT INTO settings(key, value) VALUES('content_scope_policy', '1')"
        )
    if not connection.execute(
        "SELECT 1 FROM settings WHERE key='topic_policy'"
    ).fetchone():
        # Older queued rows lack topic labels, so recollect them with the new filter.
        connection.execute("DELETE FROM pending")
        connection.execute("DELETE FROM older WHERE sent=0")
        connection.execute("DELETE FROM seen WHERE sent=0")
        connection.execute("DELETE FROM settings WHERE key='archive:bashinform:next_page'")
        connection.execute("INSERT INTO settings(key, value) VALUES('topic_policy', '1')")
    if not connection.execute(
        "SELECT 1 FROM settings WHERE key='headline_policy'"
    ).fetchone():
        # Rebuild the unsent reserve using only article headlines for topic matching.
        connection.execute("DELETE FROM pending")
        connection.execute("DELETE FROM older WHERE sent=0")
        connection.execute("DELETE FROM seen WHERE sent=0")
        connection.execute("DELETE FROM settings WHERE key='archive:bashinform:next_page'")
        connection.execute("INSERT INTO settings(key, value) VALUES('headline_policy', '1')")
    if not connection.execute(
        "SELECT 1 FROM settings WHERE key='bashkir_keyword_policy'"
    ).fetchone():
        connection.execute("DELETE FROM pending")
        connection.execute("DELETE FROM older WHERE sent=0")
        connection.execute("DELETE FROM seen WHERE sent=0")
        connection.execute("DELETE FROM settings WHERE key='archive:bashinform:next_page'")
        connection.execute("INSERT INTO settings(key, value) VALUES('bashkir_keyword_policy', '1')")
    if not connection.execute(
        "SELECT 1 FROM settings WHERE key='grants_science_policy'"
    ).fetchone():
        connection.execute("DELETE FROM seen WHERE sent=0 AND url NOT IN (SELECT url FROM older)")
        connection.execute("DELETE FROM settings WHERE key='archive:bashinform:next_page'")
        connection.execute("INSERT INTO settings(key, value) VALUES('grants_science_policy', '1')")
    connection.commit()
    return connection


def setting(connection: sqlite3.Connection, key: str, default: str = "") -> str:
    row = connection.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_setting(connection: sqlite3.Connection, key: str, value: str) -> None:
    connection.execute(
        "INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)", (key, value)
    )
    connection.commit()


def source_order(connection: sqlite3.Connection) -> list[str]:
    saved = setting(connection, "source_order").split(",")
    return list(dict.fromkeys([key for key in saved if key in SOURCES] + list(SOURCES)))


def priority_sql(connection: sqlite3.Connection, column: str) -> str:
    return ("CASE " + column + " " +
            " ".join(f"WHEN '{key}' THEN {rank}" for rank, key in enumerate(source_order(connection))) +
            f" ELSE {len(SOURCES)} END")


MODES = {"immediate": "Сразу после обнаружения", "hourly": "Раз в час", "daily": "Раз в день"}
TOPIC_LABELS = {
    "grants_science": "Гранты и наука в Башкортостане",
    "bashkir_keyword": "Башкир*",
    "independence": "Независимость республик",
    "bashkort_issues": "Башкирская общественная повестка",
    "loyalty": "Лояльность интеллигенции властям",
    "ai": "Искусственный интеллект",
    "bashkir_language": "Башкирский язык",
    "taxi": "Такси",
}
SOURCE_LABELS = {
    "bashinform": "Башинформ",
    "svoboda": "Радио Свобода: Башкортостан",
    "pravitelstvorb": "Правительство Башкортостана",
    "itbashkortostan": "Минцифры Башкортостана",
    "prufy": "Пруфы",
    "ufa1": "УФА1.ру",
    "bashnews": "Bash.news",
    "gtrkrb": "ГТРК Башкортостан",
    "igazeta": "Электрогазета",
    "bashgazet": "Газета Башкортостан",
    "realnoe": "Реальное время: Башкортостан",
    "utv": "UTV",
    "bezformata": "БезФормата: Уфа",
    "kulturarb": "Культурный мир Башкортостана",
    "gorodufa": "Администрация Уфы",
    "erbash": "Единая Россия: Башкортостан",
    "mgazeta": "Молодёжная газета",
    "gorobzor": "ГорОбзор",
    "resbash": "Республика Башкортостан",
    "rbcufa": "РБК Уфа",
    "glavarb": "Сайт главы Башкортостана",
    "radiyhabirov": "VK: Радий Хабиров",
}


def main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(keyboard=[
        [KeyboardButton(text="Следующий материал")],
        [KeyboardButton(text="Настройки"), KeyboardButton(text="Источники"),
         KeyboardButton(text="Темы")],
    ], resize_keyboard=True)


def settings_keyboard(mode: str, all_news: bool = False) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=("✓ " if key == mode else "") + label,
                              callback_data=f"frequency:{key}")]
        for key, label in MODES.items()
    ] + [
        [InlineKeyboardButton(text=("✓ " if all_news else "○ ") + "Все новости без тематических фильтров",
                              callback_data="all_news")],
        [InlineKeyboardButton(text="Исключённые новости", callback_data="exclusions")]
    ])


def sources_keyboard(connection: sqlite3.Connection) -> InlineKeyboardMarkup:
    order = source_order(connection)
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=("✓ " if setting(connection, f"source:{key}", "on") == "on" else "○ ") + label,
            callback_data=f"source:{key}",
        )] + ([InlineKeyboardButton(text="↑", callback_data=f"move:up:{key}")]
              if index else []) +
        ([InlineKeyboardButton(text="↓", callback_data=f"move:down:{key}")]
         if index < len(order) - 1 else [])
        for index, key in enumerate(order)
        for label in [SOURCE_LABELS[key]]
    ])


def topic_enabled(connection: sqlite3.Connection, topic: str) -> bool:
    return setting(connection, f"topic:{topic}", "off" if topic == "ai" else "on") == "on"


def topics_allowed(connection: sqlite3.Connection, topics: str) -> bool:
    if setting(connection, "all_news", "off") == "on":
        return True
    matched = [topic for topic in topics.split(",") if topic in TOPIC_LABELS]
    return bool(matched) and all(topic_enabled(connection, topic) for topic in matched)


def topics_keyboard(connection: sqlite3.Connection) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=("✓ " if topic_enabled(connection, key) else "○ ") + label,
            callback_data=f"topic:{key}",
        )] for key, label in TOPIC_LABELS.items()
    ])


def topics_description(connection: sqlite3.Connection) -> str:
    if setting(connection, "all_news", "off") == "on":
        return ('Включён режим «Все новости». Тематический отбор временно отключён.\n\n'
                'Выбор тем сохраняется и начнёт действовать после выключения режима '
                '«Все новости» в настройках.')
    return "Темы для выдачи:"


def duplicate_titles(left: str, right: str) -> bool:
    def normalized(value: str) -> str:
        return re.sub(r"\s+", " ", re.sub(r"[^а-яёa-z0-9]+", " ", value.casefold())).strip()
    left, right = normalized(left), normalized(right)
    if not left or not right:
        return False
    # Publishers describe the same water death with different verbs.
    def water_death(value: str) -> str | None:
        if not (re.search(r"рыбак", value) and
                re.search(r"утон|погиб|тел[аоы]?\b", value)):
            return None
        number = re.search(r"\b(два|двух|двое|2|четыре|четырех|четырёх|четверо|4)\b", value)
        if not number:
            return None
        return "2" if number.group() in ("два", "двух", "двое", "2") else "4"
    event = water_death(left)
    if event and event == water_death(right):
        return True
    return left == right or SequenceMatcher(None, left, right).ratio() >= 0.86


def similar_news(left: str, right: str) -> bool:
    if duplicate_titles(left, right):
        return True
    # A dislike of a water-death story also covers variants with another victim count.
    def water_death(value: str) -> bool:
        return bool(re.search(r"рыбак", value, re.I) and
                    re.search(r"утон|погиб|\bтела\b", value, re.I))
    if water_death(left) and water_death(right):
        return True
    def words(value: str) -> set[str]:
        return {word[:5] for word in re.findall(r"[а-яёa-z]+", value.casefold())
                if len(word) >= 4 and not word.startswith(("башкир", "башкортостан", "республик", "сегодня"))}
    a, b = words(left), words(right)
    common = a & b
    return len(common) >= 2 and len(common) / max(1, min(len(a), len(b))) >= 0.6


def excluded(connection: sqlite3.Connection, title: str) -> bool:
    if setting(connection, "all_news", "off") == "on":
        return False
    return any(similar_news(title, row[0]) for row in connection.execute("SELECT title FROM exclusions"))


def feedback_keyboard(connection: sqlite3.Connection, url: str, title: str) -> InlineKeyboardMarkup:
    item = hashlib.sha256(url.encode()).hexdigest()[:20]
    connection.execute("INSERT OR REPLACE INTO feedback_items(id,title) VALUES(?,?)", (item, title))
    connection.commit()
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Не показывать похожие", callback_data=f"exclude:{item}")
    ]])


def exclusions_keyboard(connection: sqlite3.Connection) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Вернуть: " + title[:65], callback_data=f"restore:{item}")
    ] for item, title in connection.execute("SELECT id,title FROM exclusions ORDER BY id DESC")])


def deduplicate(connection: sqlite3.Connection) -> None:
    rows = connection.execute(
        "SELECT url, title, published_at, sent, body_length FROM older "
        "ORDER BY published_at"
    ).fetchall()
    groups: list[list[tuple]] = []
    for row in rows:
        match = next((group for group in groups
                      if abs(datetime.fromisoformat(group[0][2]) -
                             datetime.fromisoformat(row[2])) <= timedelta(hours=36)
                      and duplicate_titles(row[1], group[0][1])), None)
        if match is None:
            groups.append([row])
        else:
            match.append(row)
    for group in groups:
        if len(group) < 2:
            continue
        already_sent = next((row for row in group if connection.execute(
            "SELECT 1 FROM seen WHERE url=? AND sent=1", (row[0],)
        ).fetchone()), None)
        earliest = min(group, key=lambda row: row[2])
        fullest = max(group, key=lambda row: row[4])
        best = already_sent or (fullest if fullest[4] >= max(500, earliest[4] * 1.5)
                                else earliest)
        for row in group:
            if row[0] != best[0]:
                connection.execute("UPDATE older SET sent=1 WHERE url=?", (row[0],))
                connection.execute("DELETE FROM pending WHERE url=?", (row[0],))
    connection.commit()


async def deliver_pending(connection: sqlite3.Connection, bot: Bot, chat_id: int,
                          limit: int | None = None) -> int:
    deduplicate(connection)
    delivered = 0
    priority = priority_sql(connection, "older.source")
    rows = connection.execute(
        "SELECT pending.url, pending.title, pending.found_at, older.topics FROM pending "
        "LEFT JOIN older ON older.url=pending.url "
        "ORDER BY substr(COALESCE(older.published_at, pending.found_at), 1, 10) DESC, "
        f"{priority}, COALESCE(older.published_at, pending.found_at) DESC"
    ).fetchall()
    for url, title, found_at, topics in rows:
        if connection.execute("SELECT 1 FROM older WHERE url=? AND sent=1", (url,)).fetchone():
            connection.execute("DELETE FROM pending WHERE url=?", (url,))
            connection.commit()
            continue
        if not topics_allowed(connection, topics or ""):
            continue
        if excluded(connection, title):
            continue
        if datetime.now(timezone.utc) - datetime.fromisoformat(found_at) > FRESH_FOR:
            connection.execute("DELETE FROM pending WHERE url=?", (url,))
            connection.commit()
            continue
        await bot.send_message(chat_id, f"{title or 'Новая публикация'}\n{url}", disable_web_page_preview=True,
                               reply_markup=feedback_keyboard(connection, url, title))
        connection.execute("DELETE FROM pending WHERE url=?", (url,))
        connection.execute("UPDATE older SET sent=1 WHERE url=?", (url,))
        connection.execute("UPDATE seen SET sent=1 WHERE url=?", (url,))
        connection.commit()
        delivered += 1
        if limit is not None and delivered >= limit:
            break
    return delivered


async def deliver_older(connection: sqlite3.Connection, bot: Bot, chat_id: int) -> bool:
    deduplicate(connection)
    enabled = [key for key in SOURCES
               if setting(connection, f"source:{key}", "on") == "on"]
    if not enabled:
        return False
    placeholders = ",".join("?" for _ in enabled)
    priority = priority_sql(connection, "source")
    rows = connection.execute(
        f"SELECT url, title, published_at, source, topics FROM older "
        f"WHERE sent=0 AND source IN ({placeholders}) "
        "ORDER BY substr(published_at, 1, 10) DESC, "
        f"{priority}, published_at DESC, url", enabled,
    ).fetchall()
    row = next((row for row in rows if topics_allowed(connection, row[4]) and
                not excluded(connection, row[1])), None)
    if row is None:
        return False
    url, title, published_at, source, _ = row
    local_date = datetime.fromisoformat(published_at).astimezone(timezone(timedelta(hours=5)))
    date = (local_date.strftime("%d.%m.%Y") if source in ("itbashkortostan", "bezformata", "kulturarb", "gorodufa")
            else local_date.strftime("%d.%m.%Y %H:%M UTC+5"))
    await bot.send_message(
        chat_id, f"{title or 'Публикация'}\n{url}\nДата публикации: {date}",
        disable_web_page_preview=True,
        reply_markup=feedback_keyboard(connection, url, title),
    )
    connection.execute("UPDATE older SET sent=1 WHERE url=?", (url,))
    connection.execute("UPDATE seen SET sent=1 WHERE url=?", (url,))
    connection.execute("DELETE FROM pending WHERE url=?", (url,))
    connection.commit()
    return True


def normalized_url(base: str, href: str) -> str | None:
    url = urljoin(base, href)
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        return None
    path = parts.path if parts.netloc.lower().endswith("bezformata.com") else parts.path.rstrip("/")
    return urlunsplit((parts.scheme, parts.netloc.lower(), path, "", ""))


def candidates(source: str, html: str) -> list[tuple[str, str]]:
    soup = BeautifulSoup(html, "html.parser")
    found = {}
    for anchor in soup.select("a[href]"):
        url = normalized_url(SOURCES[source], anchor.get("href", ""))
        if not url:
            continue
        path = urlsplit(url).path
        host = urlsplit(url).netloc
        if source == "bashinform":
            accepted = host.endswith("bashinform.ru") and bool(re.search(r"/news/.+/\d", path))
        elif source == "svoboda":
            accepted = host.endswith("svoboda.org") and bool(re.search(r"^/a/.+/\d+\.html$", path))
        elif source == "prufy":
            accepted = host == "prufy.ru" and bool(re.search(r"/news/[^/]+/\d+-", path))
        elif source == "ufa1":
            accepted = host == "ufa1.ru" and bool(re.search(r"^/text/[^/]+/\d{4}/\d{2}/\d{2}/\d+", path))
        elif source == "bashnews":
            accepted = host == "bash.news" and bool(re.search(r"^/news/\d+-", path))
        elif source == "gtrkrb":
            accepted = host == "gtrkrb.ru" and bool(re.search(r"/\d{5,}-", path))
        elif source == "igazeta":
            accepted = host == "i-gazeta.com" and bool(re.search(r"^/(news|articles)/.+/\d{4}-\d{2}-\d{2}/", path))
        elif source == "bashgazet":
            accepted = host == "rus.bashgazet.ru" and bool(re.search(r"^/[^/]+/\d+-[^/]+\.html$", path))
        elif source == "realnoe":
            accepted = host == "realnoevremya.ru" and bool(re.search(r"^/(news|articles)/\d{4,}-", path))
        elif source == "utv":
            accepted = host == "utv.ru" and bool(re.search(r"^/material/[^/]+", path))
        elif source == "pravitelstvorb":
            accepted = host == "pravitelstvorb.ru" and bool(re.search(r"^/news/\d+", path))
        elif source == "itbashkortostan":
            accepted = host == "it.bashkortostan.ru" and bool(re.search(r"^/presscenter/news/\d+", path))
        elif source == "bezformata":
            accepted = host == "ufa.bezformata.com" and bool(re.search(r"^/listnews/[^/]+/\d+", path))
        elif source == "kulturarb":
            accepted = (host == "kulturarb.ru" and bool(re.search(r"^/ru/news/[^/]+", path))
                        and path not in ("/ru/news/novosti", "/ru/news/arkhiv-novostej",
                                         "/ru/news/natsproekty", "/ru/news/sobytiya-na-pro-kultura-rf",
                                         "/ru/news/sobytiya"))
        elif source == "gorodufa":
            accepted = host == "gorodufa.ru" and bool(re.search(r"^/about/info/news/\d{8}-", path))
        elif source == "erbash":
            accepted = host == "bashkortostan.er.ru" and bool(re.search(r"^/activity/news/[^/]+", path))
        elif source == "mgazeta":
            accepted = host == "mgazeta.com" and bool(re.search(r"^/(news|articles)/[^/]+/\d{4}-\d{2}-\d{2}/", path))
        elif source == "gorobzor":
            accepted = host == "gorobzor.ru" and bool(re.search(r"^/novosti/[^/]+/\d+-", path))
        elif source == "resbash":
            accepted = host == "resbash.ru" and bool(re.search(r"^/(news|articles)/[^/]+/\d{4}-\d{2}-\d{2}/", path))
        elif source == "rbcufa":
            accepted = host == "ufa.rbc.ru" and bool(re.search(r"^/ufa/\d{2}/\d{2}/\d{4}/[0-9a-f]{24}$", path))
        elif source == "glavarb":
            accepted = host.endswith("glavarb.ru") and bool(re.search(r"/news/|/press", path, re.I))
        else:
            accepted = host.endswith("vk.ru") and bool(re.search(r"/wall-?\d+_\d+", path))
        if accepted:
            title = anchor.get_text(" ", strip=True)
            if title:
                found.setdefault(url, title)
    return list(found.items())


def matching_topics(text: str) -> list[str]:
    return [topic for topic, matched in (
        ("grants_science", bool(GRANTS_SCIENCE.search(text))),
        ("bashkir_keyword", bool(BASHKIR_KEYWORD.search(text))),
        ("independence", bool(INDEPENDENCE.search(text))),
        ("bashkort_issues", bool(BASHKORT_ISSUES.search(text))),
        ("loyalty", bool(PERSON.search(text)) and
         bool(SUPPORT.search(text)) and bool(AUTHORITY.search(text))),
        ("ai", bool(AI_TOPIC.search(text))),
        ("bashkir_language", bool(BASHKIR_LANGUAGE.search(text))),
        ("taxi", bool(TAXI_TOPIC.search(text))),
    ) if matched]


def relevant(text: str) -> bool:
    return bool(matching_topics(text))


async def fetch(session: aiohttp.ClientSession, url: str) -> str:
    if urlsplit(url).netloc in ("ufa.bezformata.com", "bashkortostan.er.ru"):
        def standard_fetch() -> str:
            request = Request(url, headers={"User-Agent": "Mozilla/5.0",
                                            "Referer": f"https://{urlsplit(url).netloc}/"})
            with urlopen(request, timeout=18) as response:
                raw = response.read()
                if raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
                return raw.decode("utf-8", "replace")
        return await asyncio.to_thread(standard_fetch)
    async with session.get(url, timeout=aiohttp.ClientTimeout(total=18)) as response:
        response.raise_for_status()
        return await response.text()


def publication_time(html: str, source: str = "") -> datetime | None:
    match = re.search(r'"datePublished"\s*:\s*"([^"]+)"', html)
    if match:
        try:
            published = datetime.fromisoformat(match.group(1).replace("Z", "+00:00"))
            return published.astimezone(timezone.utc) if published.tzinfo else None
        except ValueError:
            pass

    if source == "rbcufa":
        soup = BeautifulSoup(html, "html.parser")
        tag = soup.select_one('meta[itemprop="datePublished"]')
        value = tag.get("content", "") if tag else ""
        try:
            published = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return published.astimezone(timezone.utc) if published.tzinfo else None
        except ValueError:
            return None

    ufa_tz = timezone(timedelta(hours=5))
    if source == "pravitelstvorb":
        soup = BeautifulSoup(html, "html.parser")
        tag = soup.select_one(".news-detail__date")
        value = tag.get_text(" ", strip=True).casefold() if tag else ""
        months = {"янв": 1, "фев": 2, "мар": 3, "апр": 4, "мая": 5,
                  "июн": 6, "июл": 7, "авг": 8, "сен": 9, "окт": 10,
                  "ноя": 11, "дек": 12}
        match = re.search(r"(\d{1,2})\s+([а-яё]+)\.?\s+(\d{4})\s+(\d{1,2}):(\d{2})", value)
        if match and match.group(2)[:3] in months:
            day, month, year, hour, minute = match.groups()
            return datetime(int(year), months[month[:3]], int(day), int(hour),
                            int(minute), tzinfo=ufa_tz).astimezone(timezone.utc)
    if source == "itbashkortostan":
        match = re.search(r'<time[^>]+datetime=["\'](\d{4})-(\d{2})-(\d{2})["\']', html, re.I)
        if match:
            year, month, day = map(int, match.groups())
            return datetime(year, month, day, tzinfo=ufa_tz).astimezone(timezone.utc)
    if source == "bezformata":
        match = re.search(r'(?:itemprop|property)=["\'](?:datePublished|article:published_time)["\'][^>]+content=["\'](\d{4})-(\d{2})-(\d{2})["\']', html, re.I)
        if match:
            year, month, day = map(int, match.groups())
            return datetime(year, month, day, tzinfo=ufa_tz).astimezone(timezone.utc)
    if source == "kulturarb":
        soup = BeautifulSoup(html, "html.parser")
        tag = soup.select_one(".element-itemcreated")
        value = tag.get_text(" ", strip=True).casefold() if tag else ""
        months = {"января": 1, "февраля": 2, "марта": 3, "апреля": 4,
                  "мая": 5, "июня": 6, "июля": 7, "августа": 8,
                  "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12}
        match = re.search(r"(\d{1,2})\s+([а-яё]+)\s+(\d{4})", value)
        if match and match.group(2) in months:
            day, month, year = match.groups()
            return datetime(int(year), months[month], int(day), tzinfo=ufa_tz).astimezone(timezone.utc)
    if source == "gorodufa":
        soup = BeautifulSoup(html, "html.parser")
        tag = soup.select_one('time[itemprop="datePublished"]')
        value = tag.get_text(" ", strip=True).casefold() if tag else ""
        months = {"января": 1, "февраля": 2, "марта": 3, "апреля": 4,
                  "мая": 5, "июня": 6, "июля": 7, "августа": 8,
                  "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12}
        match = re.search(r"(\d{1,2})\s+([а-яё]+)\s+(\d{4})", value)
        if match and match.group(2) in months:
            day, month, year = match.groups()
            return datetime(int(year), months[month], int(day), tzinfo=ufa_tz).astimezone(timezone.utc)
    if source == "erbash":
        soup = BeautifulSoup(html, "html.parser")
        tag = soup.select_one(".single-news__date")
        value = tag.get_text(" ", strip=True).casefold() if tag else ""
        months = {"января": 1, "февраля": 2, "марта": 3, "апреля": 4,
                  "мая": 5, "июня": 6, "июля": 7, "августа": 8,
                  "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12}
        match = re.search(r"(\d{1,2})\s+([а-яё]+)\s+(\d{4}),?\s+(\d{1,2}):(\d{2})", value)
        if match and match.group(2) in months:
            day, month, year, hour, minute = match.groups()
            return datetime(int(year), months[month], int(day), int(hour),
                            int(minute), tzinfo=ufa_tz).astimezone(timezone.utc)
    if source == "bashgazet":
        match = re.search(
            r'href=["\']https?://rus\.bashgazet\.ru/(\d{4})/(\d{2})/(\d{2})/'
            r'["\'][^>]*>[^<]*?(\d{1,2}):(\d{2})', html, re.I,
        )
        if match:
            year, month, day, hour, minute = map(int, match.groups())
            try:
                return datetime(year, month, day, hour, minute, tzinfo=ufa_tz).astimezone(timezone.utc)
            except ValueError:
                return None

    if source == "utv":
        soup = BeautifulSoup(html, "html.parser")
        date_tag = soup.select_one(".container-item__metrics .item-date")
        value = date_tag.get_text(" ", strip=True).casefold() if date_tag else ""
        now = datetime.now(ufa_tz)
        time_match = re.search(r"(\d{1,2}):(\d{2})", value)
        if not time_match:
            return None
        hour, minute = map(int, time_match.groups())
        if "вчера" in value:
            day = (now - timedelta(days=1)).date()
        elif "сегодня" in value:
            day = now.date()
        else:
            months = {"января": 1, "февраля": 2, "марта": 3, "апреля": 4,
                      "мая": 5, "июня": 6, "июля": 7, "августа": 8,
                      "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12}
            date_match = re.search(r"(\d{1,2})\s+([а-яё]+)", value)
            if not date_match or date_match.group(2) not in months:
                return None
            try:
                day = datetime(now.year, months[date_match.group(2)],
                               int(date_match.group(1))).date()
            except ValueError:
                return None
            if day > now.date():
                day = day.replace(year=day.year - 1)
        return datetime(day.year, day.month, day.day, hour, minute,
                        tzinfo=ufa_tz).astimezone(timezone.utc)
    return None


async def scan_once(connection: sqlite3.Connection, session: aiohttp.ClientSession,
                    archive_page: int | None = None) -> bool:
    enabled = ([("bashinform", f"{SOURCES['bashinform']}?page={archive_page}")]
               if archive_page is not None else
               [(name, SOURCES[name]) for name in source_order(connection)
                if setting(connection, f"source:{name}", "on") == "on"])
    initialized = {name: setting(connection, f"initialized:{name}") == "1"
                   for name, _ in enabled}
    listings = await asyncio.gather(
        *(fetch(session, url) for _, url in enabled), return_exceptions=True
    )
    article_limit = asyncio.Semaphore(8)

    async def inspect(name: str, url: str, listing_title: str):
        async with article_limit:
            try:
                article = await fetch(session, url)
                connection.execute("INSERT OR IGNORE INTO seen(url) VALUES(?)", (url,))
                published = publication_time(article, name)
                if published is None:
                    return None
                age = datetime.now(timezone.utc) - published
                if age < timedelta(0):
                    return None
                content = BeautifulSoup(article, "html.parser")
                headline = content.find("h1")
                title = headline.get_text(" ", strip=True) if headline else listing_title
                topics = matching_topics(title)
                if not topics and setting(connection, "all_news", "off") != "on":
                    return None
                for tag in content(["script", "style", "nav", "footer"]):
                    tag.decompose()
                body = content.select_one('[itemprop="articleBody"]')
                if body is None and name == "svoboda":
                    body = content.select_one(".body-container")
                if body is None and name == "bashgazet":
                    body = content.select_one(".stext")
                if body is None and headline is not None and name == "bashinform":
                    body = headline.parent
                if body is None and headline is not None:
                    body = next(
                        (ancestor for ancestor in headline.parents
                         if sum(len(p.get_text(" ", strip=True)) for p in ancestor.select("p")) >= 80),
                        None,
                    )
                if body is None:
                    body = content.find("article")
                if body is None:
                    article_text = ""
                elif name == "bashinform":
                    article_text = body.get_text(" ", strip=True)[:15000]
                else:
                    paragraphs = [p.get_text(" ", strip=True) for p in body.select("p")]
                    article_text = (" ".join(paragraphs) if paragraphs else body.get_text(" ", strip=True))[:15000]
                return (url, title, published, age, len(article_text), ",".join(topics))
            except Exception as error:
                LOG.warning("Article unavailable %s: %s", url, error)
                return None

    all_candidates = []
    for (name, _), result in zip(enabled, listings):
        try:
            if isinstance(result, Exception):
                raise result
            for url, title in candidates(name, result):
                if (archive_page is not None and not matching_topics(title) and
                        setting(connection, "all_news", "off") != "on"):
                    continue
                if connection.execute("SELECT 1 FROM seen WHERE url=?", (url,)).fetchone():
                    continue
                all_candidates.append((name, url, title))
            if archive_page is None:
                connection.execute(
                    "INSERT OR REPLACE INTO settings(key, value) VALUES(?, '1')",
                    (f"initialized:{name}",),
                )
        except Exception as error:
            LOG.warning("Source unavailable %s: %s", name, error)
    connection.commit()
    inspected = await asyncio.gather(
        *(inspect(name, url, title) for name, url, title in all_candidates)
    )
    for (name, _, _), item in zip(all_candidates, inspected):
        if item is None:
            continue
        url, title, published, age, body_length, topics = item
        connection.execute(
            "INSERT OR IGNORE INTO older(url, title, published_at, source, body_length, topics) "
            "VALUES(?, ?, ?, ?, ?, ?)",
            (url, title[:250], published.isoformat(), name, body_length, topics),
        )
        date_only = name in ("itbashkortostan", "bezformata", "kulturarb", "gorodufa")
        newly_seen_today = (initialized[name] and
                            published.astimezone(timezone(timedelta(hours=5))).date() ==
                            datetime.now(timezone(timedelta(hours=5))).date())
        if (archive_page is None and topics_allowed(connection, topics) and
                ((age <= FRESH_FOR and not date_only) or
                 (date_only and newly_seen_today))):
            connection.execute(
                "INSERT OR IGNORE INTO pending(url, found_at, title) VALUES(?, ?, ?)",
                (url, datetime.now(timezone.utc).isoformat(), title[:250]),
            )
    connection.commit()
    deduplicate(connection)
    return all(not isinstance(result, Exception) for result in listings)


async def fill_archive() -> None:
    """Collect a reserve of older articles without delaying button presses."""
    connection = db()
    headers = {"User-Agent": "BashkortostanMonitor/1.0 (public link watcher)"}
    async with aiohttp.ClientSession(headers=headers) as session:
        while True:
            page = int(setting(connection, "archive:bashinform:next_page", "2"))
            reserve = sum(topics_allowed(connection, row[0]) for row in connection.execute(
                "SELECT topics FROM older WHERE sent=0 AND source='bashinform'"
            ))
            if (setting(connection, "source:bashinform", "on") != "on" or
                    reserve >= ARCHIVE_TARGET or page > ARCHIVE_LAST_PAGE):
                await asyncio.sleep(60)
                continue
            async with SCAN_LOCK:
                success = await scan_once(connection, session, archive_page=page)
            if success:
                set_setting(connection, "archive:bashinform:next_page", str(page + 1))
            await asyncio.sleep(1 if success else 60)


async def monitor(bot: Bot) -> None:
    connection = db()
    headers = {"User-Agent": "BashkortostanMonitor/1.0 (public link watcher)"}
    async with aiohttp.ClientSession(headers=headers) as session:
        while True:
            cycle_started = monotonic()
            async with SCAN_LOCK:
                await scan_once(connection, session)
            async with DELIVERY_LOCK:
                chat_id_text = setting(connection, "chat_id")
                if chat_id_text:
                    mode = setting(connection, "frequency", "immediate")
                    last = setting(connection, "last_delivery_at")
                    elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(last)) if last else timedelta.max
                    due = (mode == "immediate" or
                           (mode == "hourly" and elapsed >= timedelta(hours=1)) or
                           (mode == "daily" and elapsed >= timedelta(days=1)))
                    if due:
                        await deliver_pending(connection, bot, int(chat_id_text))
                        if mode != "immediate":
                            set_setting(connection, "last_delivery_at", datetime.now(timezone.utc).isoformat())
            await asyncio.sleep(max(0, POLL_SECONDS - (monotonic() - cycle_started)))


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    bot = Bot(BOT_TOKEN)
    dispatcher = Dispatcher()

    @dispatcher.message(CommandStart(), F.chat.type == "private")
    async def start(message: Message) -> None:
        username = (message.from_user.username or "").casefold() if message.from_user else ""
        if username != ALLOWED_USERNAME:
            await message.answer("Доступ закрыт.")
            return
        connection = db()
        connection.execute(
            "INSERT OR REPLACE INTO settings(key, value) VALUES('chat_id', ?)",
            (str(message.chat.id),),
        )
        connection.commit()
        connection.close()
        await message.answer("Мониторинг включён. Обход — каждые 5 минут.", reply_markup=main_keyboard())

    @dispatcher.message(Command("settings"), F.chat.type == "private")
    @dispatcher.message(F.text == "Настройки", F.chat.type == "private")
    async def settings(message: Message) -> None:
        username = (message.from_user.username or "").casefold() if message.from_user else ""
        if username != ALLOWED_USERNAME:
            return
        connection = db()
        mode = setting(connection, "frequency", "immediate")
        all_news = setting(connection, "all_news", "off") == "on"
        connection.close()
        await message.answer(
            "Обход источников: каждые 5 минут. Частота отправки ссылок:",
            reply_markup=settings_keyboard(mode, all_news),
        )

    @dispatcher.callback_query(F.data == "all_news")
    async def toggle_all_news(callback: CallbackQuery) -> None:
        if (callback.from_user.username or "").casefold() != ALLOWED_USERNAME:
            await callback.answer("Недоступно")
            return
        connection = db()
        enabled = setting(connection, "all_news", "off") != "on"
        set_setting(connection, "all_news", "on" if enabled else "off")
        if enabled:
            connection.execute("DELETE FROM seen WHERE sent=0 AND url NOT IN (SELECT url FROM older)")
            connection.execute("DELETE FROM settings WHERE key='archive:bashinform:next_page'")
            connection.commit()
        keyboard = settings_keyboard(setting(connection, "frequency", "immediate"), enabled)
        connection.close()
        await callback.answer("Все новости включены" if enabled else "Тематический отбор включён")
        if isinstance(callback.message, Message):
            await callback.message.edit_reply_markup(reply_markup=keyboard)

    @dispatcher.callback_query(F.data.startswith("exclude:"))
    async def exclude_news(callback: CallbackQuery) -> None:
        if (callback.from_user.username or "").casefold() != ALLOWED_USERNAME:
            await callback.answer("Недоступно")
            return
        connection = db()
        item = (callback.data or "").removeprefix("exclude:")
        row = connection.execute("SELECT title FROM feedback_items WHERE id=?", (item,)).fetchone()
        if row:
            connection.execute("INSERT OR IGNORE INTO exclusions(title) VALUES(?)", (row[0],))
            connection.commit()
            item_id = connection.execute("SELECT id FROM exclusions WHERE title=?", (row[0],)).fetchone()[0]
            keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Отменить исключение", callback_data=f"restore:{item_id}")
            ]])
            await callback.answer("Сохранено. В режиме «Все новости» исключения не действуют.", show_alert=True)
            if isinstance(callback.message, Message):
                await callback.message.edit_reply_markup(reply_markup=keyboard)
        else:
            await callback.answer("Материал не найден")
        connection.close()

    @dispatcher.callback_query(F.data == "exclusions")
    async def show_exclusions(callback: CallbackQuery) -> None:
        if (callback.from_user.username or "").casefold() != ALLOWED_USERNAME:
            await callback.answer("Недоступно")
            return
        connection = db()
        keyboard = exclusions_keyboard(connection)
        connection.close()
        await callback.answer()
        if isinstance(callback.message, Message):
            await callback.message.answer("Исключённые новости. Нажмите «Вернуть», чтобы отменить исключение."
                                          if keyboard.inline_keyboard else "Исключений пока нет.",
                                          reply_markup=keyboard)

    @dispatcher.callback_query(F.data.startswith("restore:"))
    async def restore_news(callback: CallbackQuery) -> None:
        if (callback.from_user.username or "").casefold() != ALLOWED_USERNAME:
            await callback.answer("Недоступно")
            return
        item_id = (callback.data or "").removeprefix("restore:")
        connection = db()
        connection.execute("DELETE FROM exclusions WHERE id=?", (item_id,))
        connection.commit()
        connection.close()
        await callback.answer("Исключение отменено")
        if isinstance(callback.message, Message):
            await callback.message.edit_reply_markup(reply_markup=None)

    @dispatcher.message(Command("sources"), F.chat.type == "private")
    @dispatcher.message(F.text == "Источники", F.chat.type == "private")
    async def sources(message: Message) -> None:
        username = (message.from_user.username or "").casefold() if message.from_user else ""
        if username != ALLOWED_USERNAME:
            return
        connection = db()
        keyboard = sources_keyboard(connection)
        connection.close()
        await message.answer("Источники для обхода: нажмите на название, чтобы включить или выключить; стрелки меняют приоритет.", reply_markup=keyboard)

    @dispatcher.message(Command("topics"), F.chat.type == "private")
    @dispatcher.message(F.text == "Темы", F.chat.type == "private")
    async def topics(message: Message) -> None:
        username = (message.from_user.username or "").casefold() if message.from_user else ""
        if username != ALLOWED_USERNAME:
            return
        connection = db()
        keyboard = topics_keyboard(connection)
        description = topics_description(connection)
        connection.close()
        await message.answer(description, reply_markup=keyboard)

    @dispatcher.callback_query(F.data.startswith("topic:"))
    async def toggle_topic(callback: CallbackQuery) -> None:
        username = (callback.from_user.username or "").casefold()
        topic = callback.data.removeprefix("topic:") if callback.data else ""
        if username != ALLOWED_USERNAME or topic not in TOPIC_LABELS:
            await callback.answer("Недоступно")
            return
        connection = db()
        set_setting(connection, f"topic:{topic}", "off" if topic_enabled(connection, topic) else "on")
        keyboard = topics_keyboard(connection)
        description = topics_description(connection)
        all_news = setting(connection, "all_news", "off") == "on"
        connection.close()
        await callback.answer("Сохранено для тематического режима" if all_news else "Сохранено")
        if isinstance(callback.message, Message):
            await callback.message.edit_text(description, reply_markup=keyboard)

    @dispatcher.callback_query(F.data.startswith("source:"))
    async def toggle_source(callback: CallbackQuery) -> None:
        username = (callback.from_user.username or "").casefold()
        source = callback.data.removeprefix("source:") if callback.data else ""
        if username != ALLOWED_USERNAME or source not in SOURCES:
            await callback.answer("Недоступно")
            return
        connection = db()
        current = setting(connection, f"source:{source}", "on")
        set_setting(connection, f"source:{source}", "off" if current == "on" else "on")
        keyboard = sources_keyboard(connection)
        connection.close()
        await callback.answer("Сохранено")
        if isinstance(callback.message, Message):
            await callback.message.edit_reply_markup(reply_markup=keyboard)

    @dispatcher.callback_query(F.data.startswith("move:"))
    async def move_source(callback: CallbackQuery) -> None:
        username = (callback.from_user.username or "").casefold()
        parts = (callback.data or "").split(":")
        if (username != ALLOWED_USERNAME or len(parts) != 3 or
                parts[1] not in ("up", "down") or parts[2] not in SOURCES):
            await callback.answer("Недоступно")
            return
        connection = db()
        order = source_order(connection)
        index = order.index(parts[2])
        target = index + (-1 if parts[1] == "up" else 1)
        if 0 <= target < len(order):
            order[index], order[target] = order[target], order[index]
            set_setting(connection, "source_order", ",".join(order))
        keyboard = sources_keyboard(connection)
        connection.close()
        await callback.answer("Приоритет обновлён")
        if isinstance(callback.message, Message):
            await callback.message.edit_reply_markup(reply_markup=keyboard)

    @dispatcher.message(Command("next"), F.chat.type == "private")
    @dispatcher.message(F.text == "Следующий материал", F.chat.type == "private")
    async def next_material(message: Message) -> None:
        username = (message.from_user.username or "").casefold() if message.from_user else ""
        if username != ALLOWED_USERNAME:
            return
        connection = db()
        async with DELIVERY_LOCK:
            count = await deliver_pending(connection, bot, message.chat.id, limit=1)
            if not count:
                count = int(await deliver_older(connection, bot, message.chat.id))
        connection.close()
        if not count:
            await message.answer("Очередь пока пуста. Бот пополняет её в фоновом режиме.")

    @dispatcher.callback_query(F.data.startswith("frequency:"))
    async def change_frequency(callback: CallbackQuery) -> None:
        username = (callback.from_user.username or "").casefold()
        mode = callback.data.removeprefix("frequency:") if callback.data else ""
        if username != ALLOWED_USERNAME or mode not in MODES:
            await callback.answer("Недоступно")
            return
        connection = db()
        set_setting(connection, "frequency", mode)
        set_setting(connection, "last_delivery_at", datetime.now(timezone.utc).isoformat())
        all_news = setting(connection, "all_news", "off") == "on"
        connection.close()
        await callback.answer("Сохранено")
        if callback.message:
            await callback.message.edit_text(
                "Обход источников: каждые 5 минут. Частота отправки ссылок:",
                reply_markup=settings_keyboard(mode, all_news),
            )

    task = asyncio.create_task(monitor(bot))
    archive_task = asyncio.create_task(fill_archive())
    try:
        await dispatcher.start_polling(bot)
    finally:
        task.cancel()
        archive_task.cancel()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())

