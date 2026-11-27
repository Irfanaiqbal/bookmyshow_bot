#!/usr/bin/env python3
"""
bms_booking_bot.py — BookMyShow booking monitor Telegram bot
Runs polling in a background thread + a tiny Flask health page for Render/UptimeRobot.
"""

import os
import re
import sys
import json
import time
import random
import threading
import asyncio
import logging
from datetime import datetime

from curl_cffi import requests as cffi_requests
from bs4 import BeautifulSoup
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)
from flask import Flask

# ============================================================
#  PASTE YOUR TELEGRAM BOT TOKEN HERE
# ============================================================
BOT_TOKEN = "8195744417:AAEkiP1PW1BuhHR6vs_hiybPLrgZLCW6WGY"
# ============================================================

CHECK_INTERVAL_SECONDS = 60 * 60
FINGERPRINTS = ["safari", "edge", "firefox"]
STATE_FILE = "bms_monitors.json"

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("bms-bot")

# ---------------------------------------------------------------- state
def load_state() -> dict:
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            log.warning("Could not read state file: %s", e)
    return {}

def save_state(state: dict) -> None:
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
    except Exception as e:
        log.warning("Could not write state file: %s", e)

STATE = load_state()
STATE_LOCK = asyncio.Lock()

# ---------------------------------------------------------------- scraping
def fetch_html(url: str, timeout: int = 30):
    for fp in FINGERPRINTS:
        try:
            session = cffi_requests.Session(impersonate=fp)
            session.headers.update({
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            })
            resp = session.get(url, timeout=timeout)
            if resp.status_code == 200:
                return resp.text, fp
            log.info("fingerprint %s -> HTTP %s", fp, resp.status_code)
        except Exception as e:
            log.info("fingerprint %s raised: %s", fp, e)
        time.sleep(1)
    return None, None

def has_book_tickets(html: str):
    m = re.search(
        r'<a[^>]*href="([^"]+)"[^>]*>[^<]*Book\s*tickets?[^<]*</a>',
        html, re.IGNORECASE,
    )
    if m:
        return True, m.group(1)
    if re.search(r"Book\s*tickets?", html, re.IGNORECASE):
        return True, None
    return False, None

def extract_meta(html: str) -> dict:
    info = {"title": None, "image": None}
    soup = BeautifulSoup(html, "html.parser")

    og_title = soup.find("meta", property="og:title")
    og_image = soup.find("meta", property="og:image")
    if og_title and og_title.get("content"):
        info["title"] = og_title["content"].strip()
    if og_image and og_image.get("content"):
        info["image"] = og_image["content"].strip()

    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
        except Exception:
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if isinstance(item, dict) and item.get("@type") == "Movie":
                info["title"] = info["title"] or item.get("name")
                info["image"] = info["image"] or item.get("image")

    if not info["title"]:
        h1 = soup.find("h1")
        if h1:
            info["title"] = h1.get_text(strip=True)

    return info

# ---------------------------------------------------------------- checking
async def check_user(user_id: str):
    async with STATE_LOCK:
        monitor = STATE.get(user_id)
        if not monitor or not monitor.get("active"):
            return None
    url = monitor["url"]
    loop = asyncio.get_running_loop()
    html, fp = await loop.run_in_executor(None, fetch_html, url)
    if html is None:
        log.warning("user %s: fetch failed for %s", user_id, url)
        return {"status": "fetch_failed"}
    found, booking_url = has_book_tickets(html)
    if not found:
        return {"status": "not_open"}
    meta = extract_meta(html)
    final_url = booking_url or url
    async with STATE_LOCK:
        STATE.pop(user_id, None)
        save_state(STATE)
    return {
        "status": "open",
        "title": meta.get("title") or "Movie",
        "image": meta.get("image"),
        "booking_url": final_url,
        "page_url": url,
    }

async def monitor_loop(app: Application):
    log.info("Monitor loop started (interval=%ss)", CHECK_INTERVAL_SECONDS)
    while True:
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)
        async with STATE_LOCK:
            user_ids = [uid for uid, m in STATE.items() if m.get("active")]
        log.info("Hourly check for %d user(s)", len(user_ids))
        for uid in user_ids:
            try:
                result = await check_user(uid)
                if not result:
                    continue
                if result["status"] == "open":
                    await send_open_alert(app, uid, result)
            except Exception as e:
                log.exception("check failed for %s: %s", uid, e)

async def send_open_alert(app: Application, user_id: str, result: dict):
    chat_id = int(user_id)
    title = result["title"]
    booking_url = result["booking_url"]
    page_url = result["page_url"]
    caption = (
        f"🎟️ <b>Booking is OPEN!</b>\n\n"
        f"<b>{title}</b>\n\n"
        f"Book now: {booking_url}\n"
        f"Movie page: {page_url}"
    )
    image_url = result.get("image")
    if image_url:
        try:
            await app.bot.send_photo(
                chat_id=chat_id, photo=image_url,
                caption=caption, parse_mode="HTML",
            )
            return
        except Exception as e:
            log.warning("send_photo failed for %s: %s", user_id, e)
    await app.bot.send_message(
        chat_id=chat_id, text=caption,
        parse_mode="HTML", disable_web_page_preview=False,
    )

# ---------------------------------------------------------------- handlers
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 Hi! I monitor BookMyShow movie pages and alert you when "
        "booking opens.\n\n"
        "Use /monitor to add a movie, /list to see yours, "
        "/stop to cancel, /check to check right now."
    )

async def cmd_monitor(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "📎 Paste the BookMyShow movie URL you want me to watch.\n"
        "Example:\n"
        "https://in.bookmyshow.com/movies/payyanur/avengers-doomsday/ET00439706"
    )
    context.user_data["awaiting_url"] = True

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (update.message.text or "").strip()
    user_id = str(update.effective_user.id)
    if not context.user_data.get("awaiting_url"):
        await update.message.reply_text("Use /monitor to add a movie URL.")
        return
    context.user_data["awaiting_url"] = False
    if not text.startswith(("http://", "https://")):
        await update.message.reply_text("❌ That doesn't look like a URL. Use /monitor again.")
        return
    if "bookmyshow.com" not in text:
        await update.message.reply_text("❌ Please paste a BookMyShow URL.")
        return
    async with STATE_LOCK:
        STATE[user_id] = {
            "url": text,
            "active": True,
            "added_at": datetime.utcnow().isoformat() + "Z",
        }
        save_state(STATE)
    await update.message.reply_text(
        "✅ Monitoring started!\n"
        f"URL: {text}\n\n"
        "I'll check every hour and ping you the moment "
        "\"Book tickets\" appears.\n"
        "Use /check to check immediately, /stop to cancel."
    )

async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = str(update.effective_user.id)
    async with STATE_LOCK:
        m = STATE.get(user_id)
    if not m or not m.get("active"):
        await update.message.reply_text("You have no active monitors. Use /monitor to add one.")
        return
    await update.message.reply_text(
        f"📋 Active monitor:\n{m['url']}\n\n"
        f"Added: {m.get('added_at', 'unknown')}"
    )

async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = str(update.effective_user.id)
    async with STATE_LOCK:
        existed = STATE.pop(user_id, None)
        save_state(STATE)
    if existed:
        await update.message.reply_text("🛑 Monitor stopped and removed.")
    else:
        await update.message.reply_text("You had no active monitor.")

async def cmd_check(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = str(update.effective_user.id)
    async with STATE_LOCK:
        m = STATE.get(user_id)
    if not m or not m.get("active"):
        await update.message.reply_text("No active monitor. Use /monitor first.")
        return
    await update.message.reply_text("🔍 Checking now...")
    result = await check_user(user_id)
    if not result:
        await update.message.reply_text("Monitor no longer active.")
        return
    if result["status"] == "open":
        await send_open_alert(context.application, user_id, result)
    elif result["status"] == "not_open":
        await update.message.reply_text(
            "⏳ Not open yet — no \"Book tickets\" button found.\n"
            "I'll keep checking hourly."
        )
    else:
        await update.message.reply_text("⚠️ Couldn't fetch the page. Will retry next hour.")

# ---------------------------------------------------------------- bot runner
def run_bot():
    """Runs the Telegram bot in its own event loop (background thread)."""
    async def _main():
        app = Application.builder().token(BOT_TOKEN).build()
        app.add_handler(CommandHandler("start", cmd_start))
        app.add_handler(CommandHandler("monitor", cmd_monitor))
        app.add_handler(CommandHandler("list", cmd_list))
        app.add_handler(CommandHandler("stop", cmd_stop))
        app.add_handler(CommandHandler("check", cmd_check))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
        # start hourly monitor
        asyncio.create_task(monitor_loop(app))
        log.info("Bot polling started")
        await app.initialize()
        await app.start()
        await app.updater.start_polling(allowed_updates=Update.ALL_TYPES)
        # keep alive forever
        await asyncio.Event().wait()

    asyncio.run(_main())

# ---------------------------------------------------------------- flask app
flask_app = Flask(__name__)

@flask_app.route("/")
def index():
    # Random numbers so the page isn't blank for UptimeRobot / humans
    n1, n2, n3 = random.randint(1, 999), random.randint(1, 999), random.randint(1, 999)
    active = sum(1 for m in STATE.values() if m.get("active"))
    return (
        f"<html><body style='font-family:monospace;padding:40px;'>"
        f"<h1>BMS Bot is alive ✅</h1>"
        f"<p>Random numbers: {n1} · {n2} · {n3}</p>"
        f"<p>Active monitors: {active}</p>"
        f"<p>Time: {datetime.utcnow().isoformat()}Z</p>"
        f"</body></html>"
    ), 200

@flask_app.route("/health")
def health():
    return "OK", 200

# ---------------------------------------------------------------- entry
if __name__ == "__main__":
    if not BOT_TOKEN or BOT_TOKEN == "PASTE_YOUR_BOT_TOKEN_HERE":
        print("ERROR: set BOT_TOKEN in bot.py", file=sys.stderr)
        sys.exit(1)

    # Start bot in background thread
    threading.Thread(target=run_bot, daemon=True).start()

    # Start Flask (Render provides PORT env var)
    port = int(os.environ.get("PORT", 8080))
    log.info("Starting Flask on port %s", port)
    flask_app.run(host="0.0.0.0", port=port)
