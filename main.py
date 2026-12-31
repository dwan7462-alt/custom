import os
import re
import time
import sqlite3
import logging

import httpx
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ConversationHandler,
    ContextTypes,
    Defaults,
    filters,
)

# ---------------- Configuration ----------------

BOT_TOKEN = os.environ["BOT_TOKEN"]
SMS_USER = os.environ["SMS_USER"]
SMS_PASS = os.environ["SMS_PASS"]

SMS_URL = os.environ.get(
    "SMS_URL",
    "https://api.sms-gate.app/3rdparty/v1/message",
)

ALLOWED_IDS = {
    int(item.strip())
    for item in os.environ.get("ALLOWED_IDS", "").split(",")
    if item.strip()
}

DAILY_LIMIT = int(os.environ.get("SMS_DAILY_LIMIT", "20"))
COOLDOWN_SECONDS = int(os.environ.get("SMS_COOLDOWN_SECONDS", "10"))
NUMBER_COOLDOWN_SECONDS = int(
    os.environ.get("NUMBER_COOLDOWN_SECONDS", "60")
)
MAX_MESSAGE_LENGTH = 1000
DB_PATH = os.environ.get("DB_PATH", "sms_bot.db")

NUMBER, MESSAGE = range(2)

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("sms_bot")


# ---------------- Telegram plain-text helpers ----------------

async def reply_plain(message, text):
    return await message.reply_text(str(text), parse_mode=None)


async def edit_plain(message, text):
    return await message.edit_text(str(text), parse_mode=None)


# ---------------- Database and rate limits ----------------

def init_db():
    db_dir = os.path.dirname(os.path.abspath(DB_PATH))
    os.makedirs(db_dir, exist_ok=True)

    with sqlite3.connect(DB_PATH, timeout=15) as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS sms_usage (
                user_id INTEGER NOT NULL,
                day TEXT NOT NULL,
                count INTEGER NOT NULL DEFAULT 0,
                last_sent REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, day)
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS number_usage (
                phone TEXT PRIMARY KEY,
                last_sent REAL NOT NULL
            )
        """)


def reserve_sms(user_id: int, phone: str):
    now = time.time()
    day = time.strftime("%Y-%m-%d", time.gmtime())

    try:
        with sqlite3.connect(DB_PATH, timeout=15) as db:
            db.execute("BEGIN IMMEDIATE")

            row = db.execute(
                "SELECT count, last_sent FROM sms_usage WHERE user_id=? AND day=?",
                (user_id, day),
            ).fetchone()
            count, last_sent = row if row else (0, 0)

            if DAILY_LIMIT > 0 and count >= DAILY_LIMIT:
                db.rollback()
                return False, "আজকের SMS limit শেষ।"

            remaining = COOLDOWN_SECONDS - (now - last_sent)
            if remaining > 0:
                db.rollback()
                return False, f"আরও {int(remaining) + 1} সেকেন্ড অপেক্ষা করো।"

            row = db.execute(
                "SELECT last_sent FROM number_usage WHERE phone=?",
                (phone,),
            ).fetchone()
            if row:
                remaining = NUMBER_COOLDOWN_SECONDS - (now - row[0])
                if remaining > 0:
                    db.rollback()
                    return False, (
                        f"এই নম্বরে আবার পাঠাতে {int(remaining) + 1} "
                        "সেকেন্ড অপেক্ষা করো।"
                    )

            db.execute("""
                INSERT INTO sms_usage (user_id, day, count, last_sent)
                VALUES (?, ?, 1, ?)
                ON CONFLICT(user_id, day)
                DO UPDATE SET count=count+1, last_sent=excluded.last_sent
            """, (user_id, day, now))

            db.execute("""
                INSERT INTO number_usage (phone, last_sent)
                VALUES (?, ?)
                ON CONFLICT(phone)
                DO UPDATE SET last_sent=excluded.last_sent
            """, (phone, now))

            db.commit()
        return True, None

    except sqlite3.Error:
        logger.exception("Database error")
        return False, "Database Error হয়েছে। পরে চেষ্টা করো।"


# ---------------- Access control and phone validation ----------------

def allowed(update: Update) -> bool:
    user = update.effective_user
    return bool(user and (not ALLOWED_IDS or user.id in ALLOWED_IDS))


def normalize(raw: str):
    if not raw:
        return None

    digits = re.sub(r"\D", "", raw)

    if digits.startswith("880") and len(digits) == 13:
        local = digits[3:]
    elif digits.startswith("0") and len(digits) == 11:
        local = digits[1:]
    elif len(digits) == 10:
        local = digits
    else:
        return None

    if not re.fullmatch(r"1[3-9]\d{8}", local):
        return None

    return "+880" + local


# ---------------- SMS Gateway ----------------

async def sms_send(number: str, message: str):
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(30, connect=10),
        follow_redirects=False,
    ) as client:
        response = await client.post(
            SMS_URL,
            auth=(SMS_USER, SMS_PASS),
            json={
                "textMessage": {"text": message},
                "phoneNumbers": [number],
            },
        )
        response.raise_for_status()

        try:
            data = response.json()
        except ValueError:
            data = {"response": response.text[:300]}

        if not isinstance(data, dict):
            data = {"response": str(data)[:300]}

        return response.status_code, data


async def do_send(update: Update, number: str, message: str):
    user_id = update.effective_user.id
    ok, error = reserve_sms(user_id, number)

    if not ok:
        await reply_plain(update.message, f"SMS পাঠানো হয়নি!\n{error}")
        return

    wait_message = await reply_plain(update.message, "SMS পাঠানো হচ্ছে...")

    try:
        status, result = await sms_send(number, message)
        gateway_id = result.get("id", "-")

        await edit_plain(
            wait_message,
            "Gateway SMS Request গ্রহণ করেছে।\n\n"
            f"প্রাপক: {number}\n"
            f"মেসেজ: {message}\n"
            f"Gateway ID: {gateway_id}\n"
            f"HTTP Status: {status}\n\n"
            "এটি Gateway request গ্রহণের তথ্য; ফোনে delivery নিশ্চিত করতে "
            "Gateway-এর delivery report দেখো।",
        )

    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        hints = {
            400: "Request format যাচাই করো।",
            401: "SMS Gateway username/password যাচাই করো।",
            403: "API permission নেই।",
            429: "Gateway rate limit অতিক্রম হয়েছে।",
            503: "Gateway সাময়িকভাবে unavailable।",
        }
        await edit_plain(
            wait_message,
            f"SMS ব্যর্থ!\nHTTP {status}\n"
            f"{hints.get(status, 'API Error হয়েছে।')}\n"
            f"{exc.response.text[:300]}",
        )

    except httpx.TimeoutException:
        await edit_plain(
            wait_message,
            "API Timeout হয়েছে। SMS পৌঁছেছে কি না Gateway report-এ যাচাই "
            "না করে আবার পাঠিও না।",
        )

    except httpx.RequestError as exc:
        logger.warning("SMS connection error: %s", type(exc).__name__)
        await edit_plain(
            wait_message,
            "SMS Gateway connection error। Internet এবং API URL যাচাই করো।",
        )

    except Exception:
        logger.exception("Unexpected SMS error")
        await edit_plain(
            wait_message,
            "Unexpected error হয়েছে। Server log যাচাই করো।",
        )


# ---------------- Telegram commands ----------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        await reply_plain(update.message, "তুমি অনুমোদিত নও।")
        return ConversationHandler.END

    context.user_data.clear()
    await reply_plain(
        update.message,
        "SMS SENDER BOT\n\n"
        "যে বাংলাদেশি নম্বরে SMS পাঠাতে চাও সেটি লেখো।\n\n"
        "উদাহরণ:\n01712345678\n+8801712345678\n\n"
        "বাতিল করতে /cancel",
    )
    return NUMBER


async def got_number(update: Update, context: ContextTypes.DEFAULT_TYPE):
    number = normalize(update.message.text or "")
    if not number:
        await reply_plain(
            update.message,
            "ভুল নম্বর! সঠিক বাংলাদেশি নম্বর লেখো, যেমন 01712345678।",
        )
        return NUMBER

    context.user_data["number"] = number
    await reply_plain(update.message, f"প্রাপক: {number}\n\nএখন SMS মেসেজ লেখো।")
    return MESSAGE


async def got_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    number = context.user_data.get("number")
    message = (update.message.text or "").strip()

    if not number:
        await reply_plain(update.message, "নম্বর পাওয়া যায়নি। /start দিয়ে আবার শুরু করো।")
        return ConversationHandler.END

    if not message:
        await reply_plain(update.message, "খালি মেসেজ পাঠানো যাবে না।")
        return MESSAGE

    if len(message) > MAX_MESSAGE_LENGTH:
        await reply_plain(
            update.message,
            f"সর্বোচ্চ {MAX_MESSAGE_LENGTH} অক্ষর লেখা যাবে।",
        )
        return MESSAGE

    await do_send(update, number, message)
    context.user_data.clear()
    return ConversationHandler.END


async def quick(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        await reply_plain(update.message, "তুমি অনুমোদিত নও।")
        return

    parts = (update.message.text or "").split(maxsplit=2)
    if len(parts) < 3:
        await reply_plain(update.message, "ব্যবহার: /sms 01712345678 তোমার মেসেজ")
        return

    number = normalize(parts[1])
    message = parts[2].strip()

    if not number:
        await reply_plain(update.message, "ভুল বাংলাদেশি নম্বর।")
        return

    if not message or len(message) > MAX_MESSAGE_LENGTH:
        await reply_plain(
            update.message,
            f"মেসেজ 1 থেকে {MAX_MESSAGE_LENGTH} অক্ষরের মধ্যে হতে হবে।",
        )
        return

    await do_send(update, number, message)


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await reply_plain(update.message, "বাতিল করা হয়েছে। আবার শুরু করতে /start")
    return ConversationHandler.END


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    if context.error:
        logger.error(
            "Telegram handler error: %s",
            type(context.error).__name__,
            exc_info=(
                type(context.error),
                context.error,
                context.error.__traceback__,
            ),
        )


# ---------------- Start application ----------------

def main():
    if not BOT_TOKEN or not SMS_USER or not SMS_PASS:
        raise RuntimeError("BOT_TOKEN, SMS_USER এবং SMS_PASS সেট করতে হবে।")

    init_db()

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .defaults(Defaults(parse_mode=None))
        .concurrent_updates(False)
        .build()
    )

    conversation = ConversationHandler(
        entry_points=[CommandHandler("start", start)],
        states={
            NUMBER: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, got_number)
            ],
            MESSAGE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, got_message)
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        allow_reentry=True,
    )

    app.add_handler(conversation)
    app.add_handler(CommandHandler("sms", quick))
    app.add_error_handler(error_handler)

    logger.info("SMS bot starting; endpoint=%s", SMS_URL)
    app.run_polling()


if __name__ == "__main__":
    main()
