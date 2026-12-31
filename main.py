
import os
import re
import time
import sqlite3
import logging
from pathlib import Path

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

# ==========================================
# CONFIGURATION
# ==========================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
SMS_USER = os.getenv("SMS_USER", "").strip()
SMS_PASS = os.getenv("SMS_PASS", "").strip()

SMS_URL = os.getenv(
    "SMS_URL",
    "https://api.sms-gate.app/3rdparty/v1/messages"
).strip()

# Only allow specified Telegram user IDs.
ALLOWED_IDS = {
    int(x.strip())
    for x in os.getenv("ALLOWED_IDS", "").split(",")
    if x.strip().isdigit()
}

DAILY_LIMIT = int(os.getenv("SMS_DAILY_LIMIT", "20"))
COOLDOWN = int(os.getenv("SMS_COOLDOWN_SECONDS", "10"))
NUMBER_COOLDOWN = int(
    os.getenv("NUMBER_COOLDOWN_SECONDS", "60")
)

MAX_MESSAGE_LENGTH = 1000

# Render Free Plan: temporary writable storage.
DB_PATH = os.getenv("DB_PATH", "/tmp/sms_bot.db")

NUMBER, MESSAGE = range(2)

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(message)s",
    level=logging.INFO
)

logger = logging.getLogger(__name__)


# ==========================================
# VALIDATE CONFIGURATION
# ==========================================

def validate_config():
    missing = []

    if not BOT_TOKEN:
        missing.append("BOT_TOKEN")

    if not SMS_USER:
        missing.append("SMS_USER")

    if not SMS_PASS:
        missing.append("SMS_PASS")

    if not ALLOWED_IDS:
        missing.append("ALLOWED_IDS")

    if missing:
        raise RuntimeError(
            "Missing Render Environment Variables: "
            + ", ".join(missing)
        )


# ==========================================
# TELEGRAM HELPERS
# ==========================================

async def reply_plain(message, text):
    return await message.reply_text(
        str(text),
        parse_mode=None
    )


async def edit_plain(message, text):
    return await message.edit_text(
        str(text),
        parse_mode=None
    )


# ==========================================
# DATABASE
# ==========================================

def init_db():
    db_path = Path(DB_PATH)

    if db_path.parent != Path("."):
        db_path.parent.mkdir(
            parents=True,
            exist_ok=True
        )

    with sqlite3.connect(DB_PATH, timeout=10) as db:

        db.execute("""
            CREATE TABLE IF NOT EXISTS sms_usage (
                user_id INTEGER NOT NULL,
                day TEXT NOT NULL,
                count INTEGER NOT NULL DEFAULT 0,
                last_sent REAL NOT NULL DEFAULT 0,
                PRIMARY KEY(user_id, day)
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS number_usage (
                phone TEXT PRIMARY KEY,
                last_sent REAL NOT NULL
            )
        """)

        db.commit()


def reserve_sms(user_id, phone):

    now = time.time()
    day = time.strftime("%Y-%m-%d", time.gmtime())

    try:
        with sqlite3.connect(DB_PATH, timeout=10) as db:

            db.execute("BEGIN IMMEDIATE")

            row = db.execute(
                """
                SELECT count, last_sent
                FROM sms_usage
                WHERE user_id=? AND day=?
                """,
                (user_id, day)
            ).fetchone()

            count, last_sent = row if row else (0, 0)

            if DAILY_LIMIT > 0 and count >= DAILY_LIMIT:
                return False, "আজকের SMS limit শেষ।"

            remaining = COOLDOWN - (now - last_sent)

            if remaining > 0:
                return False, (
                    f"আবার SMS পাঠাতে "
                    f"{int(remaining) + 1} সেকেন্ড অপেক্ষা করো।"
                )

            row = db.execute(
                """
                SELECT last_sent
                FROM number_usage
                WHERE phone=?
                """,
                (phone,)
            ).fetchone()

            if row:
                remaining = NUMBER_COOLDOWN - (now - row[0])

                if remaining > 0:
                    return False, (
                        f"এই নম্বরে আবার পাঠাতে "
                        f"{int(remaining) + 1} সেকেন্ড অপেক্ষা করো।"
                    )

            db.execute("""
                INSERT INTO sms_usage
                (user_id, day, count, last_sent)
                VALUES (?, ?, 1, ?)
                ON CONFLICT(user_id, day)
                DO UPDATE SET
                    count=count+1,
                    last_sent=excluded.last_sent
            """, (user_id, day, now))

            db.execute("""
                INSERT INTO number_usage
                (phone, last_sent)
                VALUES (?, ?)
                ON CONFLICT(phone)
                DO UPDATE SET last_sent=excluded.last_sent
            """, (phone, now))

            db.commit()

        return True, None

    except sqlite3.Error:
        logger.exception("Database error")
        return False, "Database error হয়েছে।"


# ==========================================
# ACCESS CONTROL
# ==========================================

def allowed(update: Update):

    user = update.effective_user

    return bool(
        user and user.id in ALLOWED_IDS
    )


# ==========================================
# PHONE NUMBER VALIDATION
# ==========================================

def normalize(raw):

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


# ==========================================
# SMS GATEWAY API
# ==========================================

async def sms_send(number, message):

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(30, connect=10)
    ) as client:

        response = await client.post(
            SMS_URL,
            auth=(SMS_USER, SMS_PASS),
            json={
                "textMessage": {
                    "text": message
                },
                "phoneNumbers": [number]
            }
        )

        response.raise_for_status()

        try:
            data = response.json()
        except ValueError:
            data = {
                "response": response.text[:300]
            }

        if not isinstance(data, dict):
            data = {
                "response": str(data)[:300]
            }

        return response.status_code, data


# ==========================================
# SEND SMS
# ==========================================

async def do_send(update, number, message):

    user_id = update.effective_user.id

    ok, error = reserve_sms(user_id, number)

    if not ok:
        await reply_plain(
            update.message,
            f"SMS পাঠানো হয়নি!\n{error}"
        )
        return

    wait = await reply_plain(
        update.message,
        "SMS পাঠানো হচ্ছে..."
    )

    try:

        status, result = await sms_send(
            number,
            message
        )

        gateway_id = result.get("id", "-")

        await edit_plain(
            wait,
            "Gateway SMS Request গ্রহণ করেছে।\n\n"
            f"প্রাপক: {number}\n"
            f"Gateway ID: {gateway_id}\n"
            f"HTTP Status: {status}\n\n"
            "Delivery নিশ্চিত করতে Gateway Report দেখো।"
        )

    except httpx.HTTPStatusError as e:

        status = e.response.status_code

        hints = {
            400: "Request Format যাচাই করো।",
            401: "Username অথবা Password ভুল।",
            403: "API Permission নেই।",
            429: "Gateway Rate Limit অতিক্রম হয়েছে।",
            503: "Gateway সাময়িকভাবে unavailable।"
        }

        await edit_plain(
            wait,
            f"SMS ব্যর্থ!\nHTTP {status}\n"
            f"{hints.get(status, 'API Error হয়েছে।')}\n"
            f"{e.response.text[:300]}"
        )

    except httpx.TimeoutException:

        await edit_plain(
            wait,
            "API Timeout হয়েছে। SMS পৌঁছেছে কি না "
            "যাচাই না করে পুনরায় পাঠিও না।"
        )

    except httpx.RequestError as e:

        logger.warning(
            "Connection error: %s",
            type(e).__name__
        )

        await edit_plain(
            wait,
            "SMS Gateway Connection Error!\n"
            "Internet এবং API URL যাচাই করো।"
        )

    except Exception:

        logger.exception("Unexpected SMS error")

        await edit_plain(
            wait,
            "Unexpected Error হয়েছে। Server Log দেখো।"
        )


# ==========================================
# START COMMAND
# ==========================================

async def start(update, ctx):

    if not allowed(update):
        await reply_plain(
            update.message,
            "তুমি অনুমোদিত নও।"
        )
        return ConversationHandler.END

    ctx.user_data.clear()

    await reply_plain(
        update.message,
        "SMS SENDER BOT\n\n"
        "যে বাংলাদেশি নম্বরে SMS পাঠাতে চাও সেটি লেখো।\n\n"
        "উদাহরণ:\n"
        "01712345678\n"
        "+8801712345678\n\n"
        "বাতিল করতে /cancel"
    )

    return NUMBER


# ==========================================
# GET NUMBER
# ==========================================

async def got_number(update, ctx):

    number = normalize(update.message.text)

    if not number:
        await reply_plain(
            update.message,
            "ভুল নম্বর!\n"
            "সঠিক নম্বর লেখো। যেমন 01712345678"
        )
        return NUMBER

    ctx.user_data["number"] = number

    await reply_plain(
        update.message,
        f"প্রাপক: {number}\n\n"
        "এখন SMS মেসেজ লেখো।"
    )

    return MESSAGE


# ==========================================
# GET MESSAGE
# ==========================================

async def got_message(update, ctx):

    number = ctx.user_data.get("number")
    message = (update.message.text or "").strip()

    if not number:
        await reply_plain(
            update.message,
            "নম্বর পাওয়া যায়নি। /start দাও।"
        )
        return ConversationHandler.END

    if not message:
        await reply_plain(
            update.message,
            "খালি মেসেজ পাঠানো যাবে না।"
        )
        return MESSAGE

    if len(message) > MAX_MESSAGE_LENGTH:
        await reply_plain(
            update.message,
            f"সর্বোচ্চ {MAX_MESSAGE_LENGTH} অক্ষর লেখা যাবে।"
        )
        return MESSAGE

    await do_send(
        update,
        number,
        message
    )

    ctx.user_data.clear()

    return ConversationHandler.END


# ==========================================
# QUICK SMS COMMAND
# ==========================================

async def quick(update, ctx):

    if not allowed(update):
        await reply_plain(
            update.message,
            "তুমি অনুমোদিত নও।"
        )
        return

    parts = update.message.text.split(maxsplit=2)

    if len(parts) < 3:
        await reply_plain(
            update.message,
            "ব্যবহার:\n/sms 01712345678 Hello"
        )
        return

    number = normalize(parts[1])
    message = parts[2].strip()

    if not number:
        await reply_plain(
            update.message,
            "ভুল বাংলাদেশি নম্বর।"
        )
        return

    if not message or len(message) > MAX_MESSAGE_LENGTH:
        await reply_plain(
            update.message,
            "মেসেজের দৈর্ঘ্য সঠিক নয়।"
        )
        return

    await do_send(
        update,
        number,
        message
    )


# ==========================================
# CANCEL COMMAND
# ==========================================

async def cancel(update, ctx):

    ctx.user_data.clear()

    await reply_plain(
        update.message,
        "বাতিল করা হয়েছে।\n"
        "আবার শুরু করতে /start"
    )

    return ConversationHandler.END


# ==========================================
# ERROR HANDLER
# ==========================================

async def error_handler(update, ctx):

    error = ctx.error

    if error:
        logger.error(
            "Telegram handler error: %s",
            type(error).__name__,
            exc_info=(
                type(error),
                error,
                error.__traceback__
            )
        )


# ==========================================
# MAIN
# ==========================================

def main():

    validate_config()
    init_db()

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .defaults(Defaults(parse_mode=None))
        .concurrent_updates(False)
        .build()
    )

    conversation = ConversationHandler(

        entry_points=[
            CommandHandler("start", start)
        ],

        states={

            NUMBER: [
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND,
                    got_number
                )
            ],

            MESSAGE: [
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND,
                    got_message
                )
            ]
        },

        fallbacks=[
            CommandHandler("cancel", cancel)
        ],

        allow_reentry=True
    )

    app.add_handler(conversation)
    app.add_handler(CommandHandler("sms", quick))
    app.add_error_handler(error_handler)

    print("================================")
    print("       SMS BOT STARTED")
    print("================================")
    print("SMS URL:", SMS_URL)
    print("Database:", DB_PATH)

    app.run_polling()


if __name__ == "__main__":
    main()
