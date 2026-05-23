#!/usr/bin/env python3
"""2dehands.be public-search monitor bot for Telegram.

Read-only. Fetches public search pages on 2dehands.be, filters by listing
attributes (price/location/photo/delivery), and forwards new matching
listings to a single allowed Telegram chat. No authentication, no cookies,
no message sending on the marketplace side.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional
from urllib.parse import quote_plus, urljoin

import httpx
from bs4 import BeautifulSoup
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import Application, CommandHandler, ContextTypes

# Config -------------------------------------------------------------------

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
ALLOWED_CHAT_ID = int(os.environ.get("ALLOWED_CHAT_ID", "0") or "0")

BASE_URL = "https://www.2dehands.be"
USER_AGENT = (
    "Mozilla/5.0 (compatible; personal-2dh-monitor/0.1; "
    "single-user, low-rate)"
)

MIN_INTERVAL_MIN = 5
DEFAULT_INTERVAL_MIN = 10
REQUEST_TIMEOUT = 20.0

STATE_PATH = Path(__file__).resolve().parent / "bot_state.json"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("2dh-monitor")


# State --------------------------------------------------------------------


@dataclass
class Filters:
    query: str = ""
    min_price: Optional[int] = None
    max_price: Optional[int] = None
    location: str = ""
    only_with_photo: bool = False
    only_with_delivery: bool = False
    check_interval_min: int = DEFAULT_INTERVAL_MIN


@dataclass
class State:
    filters: Filters = field(default_factory=Filters)
    seen_ids: list = field(default_factory=list)
    running: bool = False

    def to_json(self) -> str:
        return json.dumps(
            {
                "filters": asdict(self.filters),
                "seen_ids": self.seen_ids[-2000:],
                "running": self.running,
            },
            ensure_ascii=False,
            indent=2,
        )


def load_state() -> State:
    if not STATE_PATH.exists():
        return State()
    try:
        raw = json.loads(STATE_PATH.read_text("utf-8"))
        return State(
            filters=Filters(**raw.get("filters", {})),
            seen_ids=raw.get("seen_ids", []),
            running=raw.get("running", False),
        )
    except Exception as exc:
        log.warning("Could not load state, starting fresh: %s", exc)
        return State()


def save_state(state: State) -> None:
    STATE_PATH.write_text(state.to_json(), encoding="utf-8")


STATE: State = load_state()


# Fetch / parse -------------------------------------------------------------


@dataclass
class Listing:
    listing_id: str
    title: str
    price_str: str
    price_value: Optional[float]
    location: str
    url: str
    has_photo: bool
    has_delivery: bool

    def matches(self, f: Filters) -> bool:
        if f.min_price is not None and self.price_value is not None:
            if self.price_value < f.min_price:
                return False
        if f.max_price is not None and self.price_value is not None:
            if self.price_value > f.max_price:
                return False
        if f.location and f.location.lower() not in self.location.lower():
            return False
        if f.only_with_photo and not self.has_photo:
            return False
        if f.only_with_delivery and not self.has_delivery:
            return False
        return True


def _build_search_url(f: Filters) -> str:
    if not f.query.strip():
        return ""
    slug = quote_plus(f.query.strip())
    url = f"{BASE_URL}/q/{slug}/"
    params = []
    # 2dehands expects prices in cents
    if f.min_price is not None:
        params.append(f"priceFrom={int(f.min_price) * 100}")
    if f.max_price is not None:
        params.append(f"priceTo={int(f.max_price) * 100}")
    if params:
        url += "?" + "&".join(params)
    return url


_price_re = re.compile(r"(\d+(?:[.,]\d+)?)")
_no_price_kw = ("bieden", "gratis", "n.o.t.k", "ruilen", "zie", "op aanvraag")


def _parse_price(text: str) -> Optional[float]:
    if not text:
        return None
    t = text.strip().lower()
    if any(kw in t for kw in _no_price_kw):
        return None
    # strip thousands sep "." and use "," as decimal
    cleaned = t.replace(".", "").replace(",", ".")
    m = _price_re.search(cleaned)
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def _extract_listings(html: str) -> list[Listing]:
    soup = BeautifulSoup(html, "html.parser")
    results: list[Listing] = []

    candidates = soup.select("li.hz-Listing")
    if not candidates:
        candidates = soup.select('[data-testid="listing-card"]')
    if not candidates:
        candidates = soup.select("article")

    for card in candidates:
        link = card.select_one('a[href*="/v/"], a[href*="/a/"]')
        if not link:
            continue
        href = link.get("href") or ""
        if not href:
            continue
        full_url = urljoin(BASE_URL, href)

        m = re.search(r"/(m\d+|\d{6,})(?:[-/]|$)", href)
        listing_id = m.group(1) if m else full_url

        title_el = card.select_one(
            "h3, h2, .hz-Listing-title, [class*='Listing-title']"
        )
        title = (
            title_el.get_text(strip=True)
            if title_el
            else link.get_text(strip=True)
        )

        price_el = card.select_one(
            "[class*='Listing-price'], [class*='price'], "
            "[data-testid='listing-price']"
        )
        price_str = price_el.get_text(" ", strip=True) if price_el else ""
        price_value = _parse_price(price_str)

        loc_el = card.select_one(
            "[class*='Listing-location'], [class*='location']"
        )
        location = loc_el.get_text(" ", strip=True) if loc_el else ""

        has_photo = bool(card.select_one("img[src]"))
        text_blob = card.get_text(" ", strip=True).lower()
        has_delivery = (
            "verzenden" in text_blob
            or "bezorgen" in text_blob
            or "levering" in text_blob
        )

        if not title:
            continue

        results.append(
            Listing(
                listing_id=str(listing_id),
                title=title,
                price_str=price_str,
                price_value=price_value,
                location=location,
                url=full_url,
                has_photo=has_photo,
                has_delivery=has_delivery,
            )
        )
    if not results:
        log.warning(
            "No listings parsed (page len=%d). "
            "Site layout may have changed, or response was blocked.",
            len(html),
        )
    return results


async def fetch_listings(f: Filters) -> tuple[list[Listing], Optional[str]]:
    url = _build_search_url(f)
    if not url:
        return [], "query is empty — set one with /set query <text>"
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "nl-BE,nl;q=0.9,en;q=0.8",
    }
    try:
        async with httpx.AsyncClient(
            headers=headers,
            timeout=REQUEST_TIMEOUT,
            follow_redirects=True,
        ) as client:
            r = await client.get(url)
            if r.status_code in (403, 429):
                return [], (
                    f"site refused request (HTTP {r.status_code}). "
                    "Increase /set check_interval_min and try later."
                )
            if r.status_code >= 400:
                return [], f"HTTP {r.status_code}"
            return _extract_listings(r.text), None
    except httpx.HTTPError as exc:
        return [], f"network error: {exc}"


# Telegram -----------------------------------------------------------------


VALID_FIELDS = {
    "query",
    "min_price",
    "max_price",
    "location",
    "only_with_photo",
    "only_with_delivery",
    "check_interval_min",
}


HELP_TEXT = (
    "Бот мониторит публичный поиск 2dehands.be и присылает новые подходящие "
    "объявления. Read-only, ничего никому не отправляет на сайте.\n\n"
    "Команды:\n"
    "  /filters — показать текущие фильтры\n"
    "  /set <поле> <значение> — задать фильтр\n"
    "  /clear — сбросить фильтры\n"
    "  /run — запустить мониторинг\n"
    "  /stop — остановить мониторинг\n"
    "  /status — статус и фильтры\n"
    "  /check — разовая проверка прямо сейчас\n\n"
    "Поля: query, min_price, max_price, location, only_with_photo, "
    "only_with_delivery, check_interval_min (мин. 5)\n\n"
    "Пример:\n"
    "  /set query iphone 12\n"
    "  /set max_price 400\n"
    "  /set location Antwerpen\n"
    "  /set only_with_delivery true\n"
    "  /run"
)


def _authorized(update: Update) -> bool:
    chat = update.effective_chat
    return chat is not None and chat.id == ALLOWED_CHAT_ID


def _format_filters(f: Filters) -> str:
    return (
        "Текущие фильтры:\n"
        f"  query:               {f.query or '—'}\n"
        f"  min_price:           {f.min_price if f.min_price is not None else '—'}\n"
        f"  max_price:           {f.max_price if f.max_price is not None else '—'}\n"
        f"  location:            {f.location or '—'}\n"
        f"  only_with_photo:     {f.only_with_photo}\n"
        f"  only_with_delivery:  {f.only_with_delivery}\n"
        f"  check_interval_min:  {f.check_interval_min}\n"
    )


def _coerce(field_name: str, raw: str):
    raw = raw.strip()
    if field_name in {"min_price", "max_price"}:
        if raw.lower() in {"none", "-", ""}:
            return None
        return int(float(raw))
    if field_name == "check_interval_min":
        v = int(float(raw))
        return max(MIN_INTERVAL_MIN, v)
    if field_name in {"only_with_photo", "only_with_delivery"}:
        return raw.lower() in {"1", "true", "yes", "y", "да", "on"}
    if field_name in {"query", "location"}:
        return raw
    raise ValueError(f"unknown field: {field_name}")


def _escape(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id if update.effective_chat else 0
    if not _authorized(update):
        await update.message.reply_text(
            f"Этот бот привязан к другому пользователю. "
            f"Ваш chat_id: {chat_id} — установите ALLOWED_CHAT_ID в env и "
            "перезапустите бота, чтобы привязать его к этому чату."
        )
        log.warning("Unauthorized /start from chat_id=%s", chat_id)
        return
    await update.message.reply_text(HELP_TEXT)


async def cmd_filters(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    await update.message.reply_text(_format_filters(STATE.filters))


async def cmd_clear(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    STATE.filters = Filters()
    save_state(STATE)
    await update.message.reply_text("Фильтры сброшены.\n" + _format_filters(STATE.filters))


async def cmd_set(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    text = (update.message.text or "").split(maxsplit=2)
    if len(text) < 3:
        await update.message.reply_text("Использование: /set <поле> <значение>")
        return
    _, field_name, value = text
    field_name = field_name.lower()
    if field_name not in VALID_FIELDS:
        await update.message.reply_text(
            f"Неизвестное поле: {field_name}\n"
            f"Доступно: {', '.join(sorted(VALID_FIELDS))}"
        )
        return
    try:
        setattr(STATE.filters, field_name, _coerce(field_name, value))
    except Exception as exc:
        await update.message.reply_text(f"Не понял значение: {exc}")
        return
    save_state(STATE)
    await update.message.reply_text(
        f"OK. {field_name} = {getattr(STATE.filters, field_name)!r}"
    )


async def _send_listing(ctx: ContextTypes.DEFAULT_TYPE, lst: Listing):
    badges = []
    if lst.has_delivery:
        badges.append("📦 доставка")
    if lst.has_photo:
        badges.append("🖼")
    badge_str = " · ".join(badges)
    text = (
        f"<b>{_escape(lst.title)}</b>\n"
        f"💶 {_escape(lst.price_str or '—')}    "
        f"📍 {_escape(lst.location or '—')}"
        f"{('    ' + badge_str) if badge_str else ''}\n"
        f"{lst.url}"
    )
    await ctx.bot.send_message(
        chat_id=ALLOWED_CHAT_ID,
        text=text,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=False,
    )


async def _do_check(ctx: ContextTypes.DEFAULT_TYPE) -> tuple[int, Optional[str]]:
    listings, err = await fetch_listings(STATE.filters)
    if err:
        return 0, err
    seen = set(STATE.seen_ids)
    new_matching = [
        lst
        for lst in listings
        if lst.listing_id not in seen and lst.matches(STATE.filters)
    ]
    for lst in listings:
        if lst.listing_id not in seen:
            STATE.seen_ids.append(lst.listing_id)
    if len(STATE.seen_ids) > 2000:
        STATE.seen_ids = STATE.seen_ids[-2000:]
    save_state(STATE)
    for lst in new_matching:
        try:
            await _send_listing(ctx, lst)
        except Exception as exc:
            log.warning("send_message failed: %s", exc)
        await asyncio.sleep(0.3)  # gentle to Telegram
    return len(new_matching), None


async def cmd_check(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    if not STATE.filters.query:
        await update.message.reply_text("Сначала задайте /set query <…>")
        return
    await update.message.reply_text("Проверяю…")
    n, err = await _do_check(ctx)
    if err:
        await update.message.reply_text(f"Ошибка: {err}")
    else:
        await update.message.reply_text(f"Готово. Новых подходящих: {n}.")


JOB_NAME = "2dh-monitor-loop"


async def _scheduled_check(ctx: ContextTypes.DEFAULT_TYPE):
    if not STATE.running:
        return
    n, err = await _do_check(ctx)
    if err:
        log.warning("scheduled check error: %s", err)
        if "refused" in err or "403" in err or "429" in err:
            STATE.running = False
            save_state(STATE)
            try:
                await ctx.bot.send_message(
                    chat_id=ALLOWED_CHAT_ID,
                    text=f"⛔ {err}\nМониторинг остановлен.",
                )
            except Exception:
                pass
            for job in ctx.job_queue.get_jobs_by_name(JOB_NAME):
                job.schedule_removal()


async def cmd_run(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    if not STATE.filters.query:
        await update.message.reply_text("Сначала задайте /set query <…>")
        return
    for job in ctx.job_queue.get_jobs_by_name(JOB_NAME):
        job.schedule_removal()
    interval = max(MIN_INTERVAL_MIN, STATE.filters.check_interval_min) * 60
    ctx.job_queue.run_repeating(
        _scheduled_check,
        interval=interval,
        first=5,
        name=JOB_NAME,
    )
    STATE.running = True
    save_state(STATE)
    await update.message.reply_text(
        f"✅ Мониторинг запущен. Проверка каждые {interval // 60} мин."
    )


async def cmd_stop(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    for job in ctx.job_queue.get_jobs_by_name(JOB_NAME):
        job.schedule_removal()
    STATE.running = False
    save_state(STATE)
    await update.message.reply_text("⏹ Мониторинг остановлен.")


async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    jobs = ctx.job_queue.get_jobs_by_name(JOB_NAME)
    is_on = STATE.running and bool(jobs)
    await update.message.reply_text(
        f"Статус: {'работает' if is_on else 'остановлен'}\n"
        f"Запомненных id: {len(STATE.seen_ids)}\n\n"
        + _format_filters(STATE.filters)
    )


def main() -> int:
    if not BOT_TOKEN:
        print("ERROR: TELEGRAM_BOT_TOKEN env var is required", file=sys.stderr)
        return 1
    if not ALLOWED_CHAT_ID:
        print(
            "ERROR: ALLOWED_CHAT_ID env var is required "
            "(write any message to the bot, then check /start reply for your id)",
            file=sys.stderr,
        )
        return 1

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CommandHandler("filters", cmd_filters))
    app.add_handler(CommandHandler("clear", cmd_clear))
    app.add_handler(CommandHandler("set", cmd_set))
    app.add_handler(CommandHandler("run", cmd_run))
    app.add_handler(CommandHandler("stop", cmd_stop))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("check", cmd_check))

    log.info("Bot starting. Allowed chat id: %s", ALLOWED_CHAT_ID)
    app.run_polling(allowed_updates=Update.ALL_TYPES)
    return 0


if __name__ == "__main__":
    sys.exit(main())
