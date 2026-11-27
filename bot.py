"""
Telegram-бот: нагадування про відключення світла (Тернопільобленерго).

Що вміє:
  • за ~30 хв до відключення надсилає нагадування;
  • коли обленерго оновлює графік або публікує графік на завтра — надсилає його;
  • /grafik — показати поточний графік, /start — підписатися.

Встановлення:
  pip install "python-telegram-bot[job-queue]>=21" httpx

Запуск:
  BOT_TOKEN=123:ABC GROUP=3.1 python bot.py
  python bot.py --test        # лише перевірити, що API віддає дані (без Telegram)
"""

import asyncio
import json
import logging
import os
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

# ---------------- налаштування ----------------
GROUP = os.environ.get("GROUP", "3.1")              # ваша підчерга
LEAD_MIN = int(os.environ.get("LEAD_MIN", "30"))    # за скільки хвилин попереджати
CHECK_EVERY_SEC = int(os.environ.get("CHECK_EVERY_SEC", "300"))
STATE_FILE = Path(os.environ.get("STATE_FILE", "state.json"))

TZ = ZoneInfo("Europe/Kyiv")
API_URL = "https://api-poweron.toe.com.ua/api/a_gpv_g"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept": "application/ld+json, application/json, */*",
    # Якщо API повертає порожній список — додайте сюди заголовки з
    # "Copy as cURL" у браузері (наприклад, Referer / Origin).
}

ON, OFF, MAYBE = "0", "1", "10"
SLOT = timedelta(minutes=30)

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
log = logging.getLogger("bot")


# ---------------- робота з API ----------------
@dataclass
class Block:
    """Суцільний відрізок без світла (або з можливим відключенням)."""
    slots: list  # [(datetime, status), ...]

    @property
    def start(self) -> datetime:
        return self.slots[0][0]

    @property
    def end(self) -> datetime:
        return self.slots[-1][0] + SLOT

    def key(self) -> str:
        return self.start.isoformat()

    def describe(self) -> str:
        sure = [t for t, s in self.slots if s == OFF]
        if not sure:
            return f"⚪ {hm(self.start)}–{hm(self.end)} — можливе відключення"
        s_start, s_end = sure[0], sure[-1] + SLOT
        text = f"🔴 {hm(s_start)}–{hm(s_end)}"
        extra = []
        if self.start < s_start:
            extra.append(f"можливо вже з {hm(self.start)}")
        if self.end > s_end:
            extra.append(f"можливо до {hm(self.end)}")
        return text + (f" ({', '.join(extra)})" if extra else "")


def hm(t: datetime) -> str:
    return t.strftime("%H:%M")


async def fetch_graphs(client: httpx.AsyncClient) -> list[dict]:
    now_utc = datetime.now(ZoneInfo("UTC")).replace(microsecond=0)
    params = [
        ("after", (now_utc - timedelta(days=1)).isoformat()),
        ("before", (now_utc + timedelta(days=2)).isoformat()),
        ("group[]", GROUP),
        ("time", str(int(time.time() * 1000))),  # захист від кешу
    ]
    r = await client.get(API_URL, params=params, headers=HEADERS, timeout=20)
    r.raise_for_status()
    return r.json().get("hydra:member", [])


def parse(graphs: list[dict]) -> tuple[dict[date, list], dict[str, str]]:
    """-> ({дата: [(datetime, status), ...]}, {дата_iso: dateCreate})"""
    days: dict[date, list] = {}
    versions: dict[str, str] = {}
    for g in graphs:
        d = date.fromisoformat(g["dateGraph"][:10])
        times = g.get("dataJson", {}).get(GROUP, {}).get("times", {})
        if not times:
            continue
        slots = []
        for hhmm, status in times.items():
            h, m = map(int, hhmm.split(":"))
            slots.append((datetime(d.year, d.month, d.day, h, m, tzinfo=TZ), str(status)))
        slots.sort()
        # якщо за одну дату кілька записів — беремо найсвіжіший
        if d.isoformat() not in versions or g["dateCreate"] > versions[d.isoformat()]:
            days[d] = slots
            versions[d.isoformat()] = g["dateCreate"]
    return days, versions


def find_blocks(days: dict[date, list]) -> list[Block]:
    """Склеює послідовні слоти без світла в блоки (зокрема через північ)."""
    all_slots = sorted(s for d in sorted(days) for s in days[d])
    blocks, cur = [], []
    for t, st in all_slots:
        if st != ON and (not cur or cur[-1][0] + SLOT == t):
            cur.append((t, st))
        else:
            if cur:
                blocks.append(Block(cur))
            cur = [(t, st)] if st != ON else []
    if cur:
        blocks.append(Block(cur))
    return blocks


def day_summary(d: date, blocks: list[Block]) -> str:
    day_blocks = [b for b in blocks if b.start.date() == d]
    title = f"📅 {d.strftime('%d.%m.%Y')}, черга {GROUP}"
    if not day_blocks:
        return f"{title}\n🟢 Відключень не заплановано"
    return title + "\n" + "\n".join(b.describe() for b in day_blocks)


# ---------------- стан (підписники, що вже надіслано) ----------------
def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"chats": [], "notified": [], "versions": {}}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------- Telegram ----------------
async def current_summary() -> str:
    async with httpx.AsyncClient() as client:
        days, _ = parse(await fetch_graphs(client))
    if not days:
        return "Графік поки не опубліковано (або API повернуло порожню відповідь)."
    blocks = find_blocks(days)
    today = datetime.now(TZ).date()
    return "\n\n".join(day_summary(d, blocks) for d in sorted(days) if d >= today)


async def cmd_start(update, context):
    state = context.bot_data["state"]
    chat_id = update.effective_chat.id
    if chat_id not in state["chats"]:
        state["chats"].append(chat_id)
        save_state(state)
    await update.message.reply_text(
        f"Привіт! Нагадуватиму за {LEAD_MIN} хв до відключення для черги {GROUP} "
        f"і повідомлятиму, коли графік зміниться.\n\n/grafik — поточний графік\n/stop — відписатися"
    )
    await update.message.reply_text(await current_summary())


async def cmd_stop(update, context):
    state = context.bot_data["state"]
    chat_id = update.effective_chat.id
    if chat_id in state["chats"]:
        state["chats"].remove(chat_id)
        save_state(state)
    await update.message.reply_text("Відписано. /start — щоб підписатися знову.")


async def cmd_grafik(update, context):
    await update.message.reply_text(await current_summary())


async def broadcast(bot, state, text):
    for chat_id in state["chats"]:
        try:
            await bot.send_message(chat_id, text)
        except Exception as e:
            log.warning("Не вдалося надіслати в %s: %s", chat_id, e)


async def check_job(context):
    state = context.bot_data["state"]
    client: httpx.AsyncClient = context.bot_data["http"]
    try:
        days, versions = parse(await fetch_graphs(client))
    except Exception as e:
        log.warning("Помилка запиту до API: %s", e)
        return
    if not days:
        log.info("API повернуло порожній графік")
        return

    blocks = find_blocks(days)
    now = datetime.now(TZ)

    # 1) графік оновили або опублікували новий день
    first_run = not state["versions"]
    for d_iso, ver in versions.items():
        if state["versions"].get(d_iso) != ver:
            state["versions"][d_iso] = ver
            d = date.fromisoformat(d_iso)
            if not first_run and d >= now.date():
                await broadcast(context.bot, state, "🔄 Графік оновлено\n\n" + day_summary(d, blocks))

    # 2) нагадування за LEAD_MIN хвилин
    for b in blocks:
        minutes_left = (b.start - now).total_seconds() / 60
        if 0 < minutes_left <= LEAD_MIN and b.key() not in state["notified"]:
            state["notified"].append(b.key())
            await broadcast(
                context.bot, state,
                f"⚡ Через {round(minutes_left)} хв відключення!\n{b.describe()}",
            )

    # прибираємо старе, щоб файл не ріс
    state["notified"] = [k for k in state["notified"]
                         if datetime.fromisoformat(k) > now - timedelta(days=2)]
    cutoff = (now.date() - timedelta(days=2)).isoformat()
    state["versions"] = {k: v for k, v in state["versions"].items() if k >= cutoff}
    save_state(state)


async def post_init(app):
    app.bot_data["state"] = load_state()
    app.bot_data["http"] = httpx.AsyncClient()


async def post_shutdown(app):
    await app.bot_data["http"].aclose()


def main():
    from telegram.ext import Application, CommandHandler

    app = (Application.builder().token(os.environ["BOT_TOKEN"])
           .post_init(post_init).post_shutdown(post_shutdown).build())
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("stop", cmd_stop))
    app.add_handler(CommandHandler("grafik", cmd_grafik))
    app.job_queue.run_repeating(check_job, interval=CHECK_EVERY_SEC, first=5)
    log.info("Бот запущено, черга %s", GROUP)
    app.run_polling()


if __name__ == "__main__":
    if "--test" in sys.argv:
        print(asyncio.run(current_summary()))
    else:
        main()
