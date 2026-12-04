"""Send links to new, relevant public Bashkortostan publications."""

import asyncio
import json
import logging
import os
import re
import sqlite3
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import Message
from bs4 import BeautifulSoup


LOG = logging.getLogger("bashkort_monitor")
BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
ALLOWED_USERNAME = os.getenv("ALLOWED_USERNAME", "kr72z").lstrip("@").casefold()
POLL_SECONDS = max(30, int(os.getenv("POLL_SECONDS", "30")))
DATA_DIR = Path(os.getenv("DATA_DIR", "/app/data"))
DB_PATH = DATA_DIR / "monitor.sqlite3"

SOURCES = {
    "bashinform": "https://www.bashinform.ru/news",
    "glavarb": "https://glavarb.ru/ru/",
    "radiyhabirov": "https://vk.ru/radiyhabirov",
}
FIRST_LINK = (
    "https://www.bashinform.ru/news/social/2024-01-23/"
    "my-dolzhny-ob-edinitsya-v-bashkirii-zapustili-fleshmob-v-podderzhku-radiya-habirova-3613799"
)
PERSON = re.compile(
    r"писател|поэт|учен|учён|историк|артист|акт[её]р|пев[её]ц|"
    r"художник|режисс[её]р|музыкант|интеллигенц|деятел[ья] культур|"
    r"профессор|академик|журналист",
    re.I,
)
SUPPORT = re.compile(
    r"поддерж|одобр|поблагодар|благодарн|высоко оценил|выступил в поддержку|"
    r"лояльн|хабиров|путин|власт|правительств",
    re.I,
)
INDEPENDENCE = re.compile(
    r"независимост|суверенитет|распад[а-я ]{0,15}(рф|росси)|"
    r"развал[а-я ]{0,15}(рф|росси)|самоопределени",
    re.I,
)
REGION = re.compile(r"башкир|башкортостан|уф[аеыу]|республик", re.I)


def db() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DB_PATH)
    connection.execute(
        "CREATE TABLE IF NOT EXISTS seen (url TEXT PRIMARY KEY, sent INTEGER NOT NULL DEFAULT 0)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
    connection.commit()
    return connection


def normalized_url(base: str, href: str) -> str | None:
    url = urljoin(base, href)
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        return None
    return urlunsplit((parts.scheme, parts.netloc.lower(), parts.path.rstrip("/"), "", ""))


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
        elif source == "glavarb":
            accepted = host.endswith("glavarb.ru") and bool(re.search(r"/news/|/press", path, re.I))
        else:
            accepted = host.endswith("vk.ru") and bool(re.search(r"/wall-?\d+_\d+", path))
        if accepted:
            title = anchor.get_text(" ", strip=True)
            if title:
                found[url] = title
    return list(found.items())


def relevant(text: str) -> bool:
    return bool((REGION.search(text) and PERSON.search(text) and SUPPORT.search(text))
                or (REGION.search(text) and INDEPENDENCE.search(text)))


async def fetch(session: aiohttp.ClientSession, url: str) -> str:
    async with session.get(url, timeout=aiohttp.ClientTimeout(total=18)) as response:
        response.raise_for_status()
        return await response.text()


async def monitor(bot: Bot) -> None:
    connection = db()
    first_pass = connection.execute("SELECT COUNT(*) FROM seen").fetchone()[0] == 0
    headers = {"User-Agent": "BashkortostanMonitor/1.0 (public link watcher)"}
    async with aiohttp.ClientSession(headers=headers) as session:
        while True:
            chat_row = connection.execute("SELECT value FROM settings WHERE key='chat_id'").fetchone()
            chat_id = int(chat_row[0]) if chat_row else None
            sample_sent = connection.execute(
                "SELECT 1 FROM settings WHERE key='first_link_sent'"
            ).fetchone()
            if chat_id is not None and not sample_sent:
                await bot.send_message(chat_id, FIRST_LINK, disable_web_page_preview=True)
                connection.execute(
                    "INSERT OR REPLACE INTO settings(key, value) VALUES('first_link_sent', '1')"
                )
                connection.execute(
                    "INSERT OR REPLACE INTO seen(url, sent) VALUES(?, 1)", (FIRST_LINK,)
                )
                connection.commit()
                LOG.info("First link sent")
            for name, listing in SOURCES.items():
                try:
                    html = await fetch(session, listing)
                    for url, title in candidates(name, html):
                        if connection.execute("SELECT 1 FROM seen WHERE url=?", (url,)).fetchone():
                            continue
                        connection.execute("INSERT INTO seen(url) VALUES(?)", (url,))
                        connection.commit()
                        if first_pass or chat_id is None:
                            continue
                        try:
                            article = await fetch(session, url)
                            content = BeautifulSoup(article, "html.parser")
                            for tag in content(["script", "style", "nav", "footer"]):
                                tag.decompose()
                            text = title + " " + content.get_text(" ", strip=True)[:15000]
                        except Exception as error:
                            LOG.warning("Article unavailable %s: %s", url, error)
                            text = title
                        if relevant(text):
                            await bot.send_message(chat_id, url, disable_web_page_preview=True)
                            connection.execute("UPDATE seen SET sent=1 WHERE url=?", (url,))
                            connection.commit()
                except Exception as error:
                    LOG.warning("Source unavailable %s: %s", name, error)
            first_pass = False
            await asyncio.sleep(POLL_SECONDS)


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
        await message.answer("Мониторинг включён. Буду присылать только ссылки на новые материалы.")

    task = asyncio.create_task(monitor(bot))
    try:
        await dispatcher.start_polling(bot)
    finally:
        task.cancel()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())

