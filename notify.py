"""
Одноразова перевірка графіка — для запуску з GitHub Actions за розкладом.

  • за ~30 хв до відключення надсилає нагадування в Telegram;
  • коли графік оновили / опублікували на завтра — надсилає новий графік;
  • стан (що вже надіслано) зберігає у state.json, який workflow комітить у репозиторій.

Змінні середовища: BOT_TOKEN, CHAT_ID, GROUP (за замовчуванням 3.1),
LEAD_MIN (за замовчуванням 35), SEND_SUMMARY=1 — надіслати поточний графік (для перевірки).
Без BOT_TOKEN просто друкує повідомлення в консоль.
"""

import asyncio
import json
import os
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx

from bot import GROUP, TZ, day_summary, fetch_graphs, find_blocks, parse

TOKEN = os.environ.get("BOT_TOKEN")
CHAT_ID = os.environ.get("CHAT_ID")
# GitHub може запускати розклад із затримкою, тому вікно трохи ширше за 30 хв
LEAD_MIN = int(os.environ.get("LEAD_MIN", "35"))
SEND_SUMMARY = os.environ.get("SEND_SUMMARY", "").lower() in ("1", "true", "yes")
STATE_FILE = Path("state.json")


async def send(client: httpx.AsyncClient, text: str) -> None:
    if not TOKEN or not CHAT_ID:
        print("[Telegram не налаштовано, повідомлення]\n" + text + "\n")
        return
    r = await client.post(
        f"https://api.telegram.org/bot{TOKEN}/sendMessage",
        json={"chat_id": CHAT_ID, "text": text},
        timeout=20,
    )
    if r.status_code != 200:
        print("Помилка Telegram:", r.status_code, r.text)
    r.raise_for_status()


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"notified": [], "versions": {}}


async def main() -> None:
    state = load_state()
    before = json.dumps(state, sort_keys=True)
    now = datetime.now(TZ)

    async with httpx.AsyncClient() as client:
        try:
            graphs = await fetch_graphs(client)
        except Exception as e:
            print("⚠️ Помилка запиту до API обленерго:", repr(e))
            if SEND_SUMMARY:
                await send(client, f"⚠️ Не вдалося отримати графік: {e!r}")
            return

        days, versions = parse(graphs)
        print(f"API: записів {len(graphs)}, днів з графіком для черги {GROUP}: {len(days)}")
        if not days:
            print("⚠️ API повернуло порожній графік")
            if SEND_SUMMARY:
                await send(client, "⚠️ API обленерго повернуло порожній графік.")
            return

        blocks = find_blocks(days)
        for d in sorted(days):
            print(day_summary(d, blocks), "\n")

        if SEND_SUMMARY:
            text = "\n\n".join(day_summary(d, blocks) for d in sorted(days) if d >= now.date())
            await send(client, "✅ Бот працює. Поточний графік:\n\n" + text)

        # 1) графік оновили або з'явився новий день
        first_run = not state["versions"]
        for d_iso, ver in sorted(versions.items()):
            if state["versions"].get(d_iso) != ver:
                state["versions"][d_iso] = ver
                d = date.fromisoformat(d_iso)
                if not first_run and d >= now.date():
                    await send(client, "🔄 Графік оновлено\n\n" + day_summary(d, blocks))

        # 2) нагадування перед відключенням
        for b in blocks:
            minutes_left = (b.start - now).total_seconds() / 60
            if 0 < minutes_left <= LEAD_MIN and b.key() not in state["notified"]:
                await send(client, f"⚡ Через {round(minutes_left)} хв відключення!\n{b.describe()}")
                state["notified"].append(b.key())

    # прибираємо старе, щоб файл не ріс
    state["notified"] = [k for k in state["notified"]
                         if datetime.fromisoformat(k) > now - timedelta(days=2)]
    cutoff = (now.date() - timedelta(days=2)).isoformat()
    state["versions"] = {k: v for k, v in state["versions"].items() if k >= cutoff}

    if json.dumps(state, sort_keys=True) != before:
        STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        print("state.json оновлено")


if __name__ == "__main__":
    asyncio.run(main())
