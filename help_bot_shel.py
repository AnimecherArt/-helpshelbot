import logging
import os
import sqlite3
import asyncio
import time
import hashlib
import hmac
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv
from openai import AsyncOpenAI
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, LabeledPrice, ReplyKeyboardMarkup, Update, WebAppInfo
from telegram.error import RetryAfter
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, PreCheckoutQueryHandler, filters

load_dotenv()
logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=os.getenv("LOG_LEVEL", "INFO").upper())
logger = logging.getLogger("shel_support")
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "9285625874:AAF6fkRpVUUrfnZs80co9MUNwhp2bqs8Gmo").strip()
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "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").strip()
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4.1-mini").strip()
DB_PATH = Path(os.getenv("BOT_DB_PATH", "support_bot.sqlite3"))
GIF_DIR = Path(os.getenv("BOT_GIF_DIR", str(Path(__file__).with_name("gifs"))))
WELCOME_GIF = Path(os.getenv("WELCOME_GIF_PATH", str(GIF_DIR / "start.gif")))
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://shel-mini-app-full.onrender.com").strip()
if not WEBAPP_URL.startswith("https://"):
    WEBAPP_URL = ""
ADMIN_IDS = {int(x.strip()) for x in os.getenv("ADMIN_IDS", "5774763173").split(",") if x.strip().isdigit()}
AI_CLIENT = AsyncOpenAI(api_key=OPENAI_API_KEY) if OPENAI_API_KEY else None
GIF_COOLDOWNS: dict[int, float] = {}
# Тарифы SHEL+: план -> (цена в Telegram Stars, название в счёте)
PLUS_PLANS = {
    "month": (100, "SHEL+ на 30 дней"),
    "year": (900, "SHEL+ на год"),
    "lifetime": (2500, "SHEL+ навсегда"),
}
MENU_SUPPORT = "💬 Поддержка"
MENU_BUG = "🛠 Сообщить об ошибке"
BUG_SUBMIT = "✅ Отправить отчёт"
BUG_SKIP = "⏭ Без вложения"
main_menu_rows = [[MENU_SUPPORT], [MENU_BUG]]
if WEBAPP_URL:
    main_menu_rows.insert(0, [KeyboardButton("✨ Открыть приложение SHEL", web_app=WebAppInfo(url=WEBAPP_URL))])
MAIN_MENU = ReplyKeyboardMarkup(main_menu_rows, resize_keyboard=True, is_persistent=True)
BUG_MENU = ReplyKeyboardMarkup([[BUG_SUBMIT], [BUG_SKIP]], resize_keyboard=True)
SYSTEM_PROMPT = """Ты — ИИ-помощник Бюро помощи SHEL 😇. Отвечай по-русски, спокойно, доброжелательно и без осуждения. Помогай разобраться с вопросом или выбрать следующий небольшой шаг. Поддерживай человека в обычных целях и трудных ситуациях; используй эмодзи умеренно. Если тебя спрашивают, честно скажи, что ты ИИ. Не ставь диагнозы, не обещай результат и не заменяй врача или другого специалиста. Не проси адрес, телефон, пароли и лишние личные данные. Если человек говорит о непосредственной опасности для себя или другого, посоветуй обратиться в местную экстренную службу и к надёжному взрослому или близкому человеку, который может быть рядом. Не давай инструкций для причинения вреда. Пиши коротко и задавай максимум один уточняющий вопрос за раз."""


async def reply_with_gif(message, filename: str | Path, text: str, **kwargs) -> None:
    gif_path = Path(filename)
    if not gif_path.is_absolute() and not gif_path.is_file():
        gif_path = GIF_DIR / gif_path
    if gif_path.is_file():
        chat_id = message.chat_id
        now = time.monotonic()
        if GIF_COOLDOWNS.get(chat_id, 0) <= now:
            try:
                with gif_path.open("rb") as animation:
                    await message.reply_animation(animation, caption=text, **kwargs)
                GIF_COOLDOWNS[chat_id] = time.monotonic() + 2
                return
            except RetryAfter as exc:
                GIF_COOLDOWNS[chat_id] = time.monotonic() + exc.retry_after
                logger.warning("Telegram rate-limited GIF %s; sending text instead (retry after %ss)", gif_path.name, exc.retry_after)
            except Exception as exc:
                logger.warning("Could not send GIF %s (%s): %s", gif_path.name, type(exc).__name__, str(exc)[:200])
    await message.reply_text(text, **kwargs)


async def send_gif(bot, chat_id: int, filename: str, text: str) -> None:
    gif_path = GIF_DIR / filename
    now = time.monotonic()
    if gif_path.is_file() and GIF_COOLDOWNS.get(chat_id, 0) <= now:
        try:
            with gif_path.open("rb") as animation:
                await bot.send_animation(chat_id, animation=animation, caption=text)
            GIF_COOLDOWNS[chat_id] = time.monotonic() + 2
            return
        except RetryAfter as exc:
            GIF_COOLDOWNS[chat_id] = time.monotonic() + exc.retry_after
            logger.warning("Telegram rate-limited GIF %s to chat %s; sending text instead (retry after %ss)", gif_path.name, chat_id, exc.retry_after)
        except Exception as exc:
            logger.warning("Could not send GIF %s to chat %s (%s): %s", gif_path.name, chat_id, type(exc).__name__, str(exc)[:200])
    await bot.send_message(chat_id, text)


def connect_db() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    conn = connect_db()
    try:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS staff (user_id INTEGER PRIMARY KEY, display_name TEXT NOT NULL, approved INTEGER NOT NULL DEFAULT 1, online INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, first_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, last_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS shel_plus_subscriptions (user_id INTEGER PRIMARY KEY, plan TEXT NOT NULL, expires_at TEXT, lifetime INTEGER NOT NULL DEFAULT 0, last_charge_id TEXT, auto_renew INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS shel_plus_payments (charge_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, payload TEXT NOT NULL, amount INTEGER NOT NULL, currency TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS applications (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, display_name TEXT NOT NULL, intro TEXT NOT NULL, motivation TEXT NOT NULL, schedule TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS tickets (user_id INTEGER PRIMARY KEY, status TEXT NOT NULL DEFAULT 'open', assigned_to INTEGER, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS bug_reports (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, display_name TEXT NOT NULL, problem TEXT NOT NULL, step TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS bug_attachments (id INTEGER PRIMARY KEY AUTOINCREMENT, report_id INTEGER NOT NULL, user_id INTEGER NOT NULL, message_id INTEGER NOT NULL, media_type TEXT NOT NULL, file_id TEXT NOT NULL);
        INSERT OR IGNORE INTO users (user_id)
            SELECT user_id FROM messages UNION SELECT user_id FROM applications
            UNION SELECT user_id FROM bug_reports UNION SELECT user_id FROM tickets;
        """)
        message_columns = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
        if "gif" not in message_columns:
            try:
                conn.execute("ALTER TABLE messages ADD COLUMN gif TEXT")
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise
        for table, column in (("messages", "sender"), ("users", "name")):
            if column not in {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}:
                try:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
                except sqlite3.OperationalError as exc:
                    if "duplicate column name" not in str(exc).lower():
                        raise
        conn.commit()
    finally:
        conn.close()


def staff_row(user_id: int):
    conn = connect_db()
    try:
        return conn.execute("SELECT * FROM staff WHERE user_id = ? AND approved = 1", (user_id,)).fetchone()
    finally:
        conn.close()


def online_staff_ids() -> list[int]:
    conn = connect_db()
    try:
        return [r[0] for r in conn.execute("SELECT user_id FROM staff WHERE approved = 1 AND online = 1").fetchall()]
    finally:
        conn.close()


def add_message(user_id: int, role: str, content: str, gif: str | None = None, sender: str | None = None) -> int:
    conn = connect_db()
    try:
        cur = conn.execute("INSERT INTO messages (user_id, role, content, gif, sender) VALUES (?, ?, ?, ?, ?)", (user_id, role, content[:4000], gif, sender))
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def recent_messages(user_id: int, limit: int = 12) -> list[dict[str, str]]:
    conn = connect_db()
    try:
        rows = conn.execute("SELECT role, content FROM messages WHERE user_id = ? ORDER BY id DESC LIMIT ?", (user_id, limit)).fetchall()
        return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]
    finally:
        conn.close()


def open_ticket(user_id: int) -> int | None:
    conn = connect_db()
    try:
        row = conn.execute("SELECT assigned_to FROM tickets WHERE user_id = ?", (user_id,)).fetchone()
        assigned = row["assigned_to"] if row else None
        if row:
            conn.execute("UPDATE tickets SET status = 'open', updated_at = CURRENT_TIMESTAMP WHERE user_id = ?", (user_id,))
        else:
            conn.execute("INSERT INTO tickets (user_id, status) VALUES (?, 'open')", (user_id,))
        conn.commit()
        return assigned
    finally:
        conn.close()


def assign_ticket(user_id: int, staff_id: int | None) -> None:
    conn = connect_db()
    try:
        conn.execute("UPDATE tickets SET assigned_to = ?, status = 'open', updated_at = CURRENT_TIMESTAMP WHERE user_id = ?", (staff_id, user_id))
        conn.commit()
    finally:
        conn.close()


def ticket_row(user_id: int):
    conn = connect_db()
    try:
        return conn.execute("SELECT * FROM tickets WHERE user_id = ?", (user_id,)).fetchone()
    finally:
        conn.close()


def assigned_open_tickets(staff_id: int) -> list[int]:
    conn = connect_db()
    try:
        return [r[0] for r in conn.execute("SELECT user_id FROM tickets WHERE assigned_to = ? AND status = 'open'", (staff_id,)).fetchall()]
    finally:
        conn.close()


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def is_personnel(user_id: int) -> bool:
    return is_admin(user_id) or staff_row(user_id) is not None


def known_user_ids() -> list[int]:
    conn = connect_db()
    try:
        rows = conn.execute("SELECT user_id FROM users").fetchall()
        return [int(row[0]) for row in rows]
    finally:
        conn.close()


def user_has_activity(user_id: int) -> bool:
    return user_id in set(known_user_ids())


def mark_user_seen(user_id: int, name: str | None = None) -> None:
    conn = connect_db()
    try:
        conn.execute("""
            INSERT INTO users (user_id, name) VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET last_seen = CURRENT_TIMESTAMP, name = COALESCE(excluded.name, users.name)
        """, (user_id, name[:120] if name else None))
        conn.commit()
    finally:
        conn.close()


def is_plus_active(user_id: int) -> bool:
    conn = connect_db()
    try:
        row = conn.execute("SELECT lifetime, expires_at FROM shel_plus_subscriptions WHERE user_id = ?", (user_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        return False
    if row["lifetime"]:
        return True
    if not row["expires_at"]:
        return False
    try:
        expiry = datetime.fromisoformat(row["expires_at"])
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        return expiry > datetime.now(timezone.utc)
    except ValueError:
        return False


def signed_plus_payload(plan: str, user_id: int) -> str:
    timestamp = int(time.time())
    data = f"shelplus|{plan}|{user_id}|{timestamp}"
    signature = hmac.new(BOT_TOKEN.encode(), data.encode(), hashlib.sha256).hexdigest()[:24]
    return f"{data}|{signature}"


def verify_plus_payload(payload: str, user_id: int) -> str | None:
    try:
        prefix, plan, payload_user, timestamp_text, signature = payload.split("|")
        timestamp = int(timestamp_text)
        data = f"{prefix}|{plan}|{payload_user}|{timestamp_text}"
        expected = hmac.new(BOT_TOKEN.encode(), data.encode(), hashlib.sha256).hexdigest()[:24]
        if prefix != "shelplus" or plan not in PLUS_PLANS or int(payload_user) != user_id:
            return None
        if abs(time.time() - timestamp) > 30 * 86400 or not hmac.compare_digest(expected, signature):
            return None
        return plan
    except (ValueError, TypeError):
        return None


async def pre_checkout(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.pre_checkout_query
    plan = verify_plus_payload(query.invoice_payload, query.from_user.id)
    valid = plan is not None and query.currency == "XTR" and query.total_amount == PLUS_PLANS[plan][0]
    await query.answer(ok=valid, error_message=None if valid else "Заказ не прошёл проверку. Открой раздел SHEL+ и создай новый счёт.")


async def successful_payment(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    payment = update.effective_message.successful_payment
    plan = verify_plus_payload(payment.invoice_payload, user_id)
    if plan is None or payment.currency != "XTR" or payment.total_amount != PLUS_PLANS[plan][0]:
        logger.error("Rejected unverified SHEL+ payment for user %s", user_id)
        await update.effective_message.reply_text("Не удалось подтвердить покупку SHEL+. Напиши /paysupport.")
        return

    now = datetime.now(timezone.utc)
    duration = {"month": timedelta(days=30), "year": timedelta(days=365)}.get(plan)
    conn = connect_db()
    try:
        inserted = conn.execute(
            "INSERT OR IGNORE INTO shel_plus_payments (charge_id, user_id, payload, amount, currency) VALUES (?, ?, ?, ?, ?)",
            (payment.telegram_payment_charge_id, user_id, payment.invoice_payload, payment.total_amount, payment.currency),
        ).rowcount
        if not inserted:
            return
        current = conn.execute("SELECT lifetime, expires_at FROM shel_plus_subscriptions WHERE user_id = ?", (user_id,)).fetchone()
        if plan == "lifetime" or (current and current["lifetime"]):
            lifetime, expiry = 1, None
        else:
            start_from = now
            if current and current["expires_at"]:
                try:
                    old_expiry = datetime.fromisoformat(current["expires_at"])
                    if old_expiry.tzinfo is None:
                        old_expiry = old_expiry.replace(tzinfo=timezone.utc)
                    start_from = max(now, old_expiry)
                except ValueError:
                    pass
            lifetime, expiry = 0, (start_from + duration).isoformat()
        conn.execute("""
            INSERT INTO shel_plus_subscriptions (user_id, plan, expires_at, lifetime, last_charge_id, auto_renew)
            VALUES (?, ?, ?, ?, ?, 0)
            ON CONFLICT(user_id) DO UPDATE SET plan = excluded.plan, expires_at = excluded.expires_at,
                lifetime = excluded.lifetime, last_charge_id = excluded.last_charge_id,
                auto_renew = 0, updated_at = CURRENT_TIMESTAMP
        """, (user_id, plan, expiry, lifetime, payment.telegram_payment_charge_id))
        conn.commit()
    finally:
        conn.close()
    message = "SHEL+ навсегда активирован ✨" if plan == "lifetime" else f"SHEL+ активирован на {'30 дней' if plan == 'month' else '365 дней'} ✨"
    add_message(user_id, "assistant", message, "accepted.gif")
    await send_gif(context.bot, user_id, "accepted.gif", message)


async def payment_support(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await notify_admins(context, f"Запрос по оплате SHEL+ от пользователя ID {update.effective_user.id}.")
    await reply_with_gif(update.effective_message, "support.gif", "По вопросам покупки или возврата SHEL+ напиши команде SHEL в этом чате. Укажи ID платежа из сообщения Telegram, если он есть.")


async def notify_admins(context: ContextTypes.DEFAULT_TYPE, text: str, gif: str | None = None) -> None:
    for admin_id in ADMIN_IDS:
        try:
            if gif:
                await send_gif(context.bot, admin_id, gif, text[:1000])
            else:
                await context.bot.send_message(admin_id, text[:3900])
        except Exception:
            logger.exception("Could not notify admin %s", admin_id)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    returning_user = user_has_activity(user_id)
    mark_user_seen(user_id, update.effective_user.full_name)
    welcome_gif = WELCOME_GIF
    today = datetime.now()
    if (today.month, today.day) in {(12, 31), (1, 1)}:
        welcome_gif = GIF_DIR / "new_year.gif"
    elif returning_user:
        welcome_gif = GIF_DIR / "welcome_back.gif"
    welcome = ("✨ <b>Добро пожаловать в SHEL</b> ✨\n"
        "<i>Бюро помощи рядом</i> 😇\n\n"
        "Нужна подсказка или что-то пошло не так? Выбери, с чего начать:\n\n"
        "💬 <b>Поддержка</b>\nЗадай вопрос — оператор или ИИ-помощник постарается помочь.\n\n"
        "🛠 <b>Сообщить об ошибке</b>\nРасскажи, что случилось, и при желании добавь скриншот.\n\n"
        "<b>📎 Команды</b>\n"
        "<code>/start</code> — открыть это меню\n"
        "<code>/support</code> — обратиться в поддержку\n"
        "<code>/bug</code> — сообщить об ошибке\n"
        "<code>/apply</code> — заявка в команду\n"
        "<code>/cancel</code> — отменить текущую форму\n"
        "<code>/privacy</code> — о данных и приватности\n"
        "<code>/clear</code> — удалить историю переписки\n"
        "<code>/myid</code> — узнать свой Telegram ID\n"
        "<code>/paysupport</code> — помощь с покупкой SHEL+\n"
        "<code>/help</code> — список команд")
    await reply_with_gif(update.effective_message, welcome_gif, welcome, parse_mode="HTML", reply_markup=MAIN_MENU)
    if WEBAPP_URL:
        app_button = InlineKeyboardMarkup([[InlineKeyboardButton(
            "✨ Открыть мини-приложение SHEL", web_app=WebAppInfo(url=WEBAPP_URL)
        )]])
        await update.effective_message.reply_text(
            "Быстрые действия и настройки — в мини-приложении:", reply_markup=app_button
        )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    is_staff_help = bool(context.args and context.args[0].lower() == "adm")
    if is_staff_help and is_personnel(update.effective_user.id):
        text = ("🛠 <b>Панель команды SHEL</b>\n"
            "<i>Инструменты для работы с обращениями</i>\n\n"
            "<b>Дежурство и чаты</b>\n"
            "<code>/online</code> — начать дежурство\n"
            "<code>/offline</code> — закончить дежурство\n"
            "<code>/take ID</code> — подключиться к обращению\n"
            "После подключения можно просто написать ответ пользователю.\n"
            "<code>/reply ID текст</code> — ответить по ID\n"
            "<code>/history ID</code> — посмотреть переписку\n"
            "<code>/close ID</code> — закрыть обращение\n\n"
            "<b>Администрирование</b>\n"
            "<code>/applications</code> — посмотреть заявки\n"
            "<code>/approve НОМЕР</code> — одобрить заявку\n"
            "<code>/reject НОМЕР</code> — отклонить заявку")
        if is_admin(update.effective_user.id):
            text += ("\n<code>/stats</code> — статистика пользователей и обращений"
                     "\n<code>/broadcast</code> — подготовить рассылку пользователям")
    else:
        text = ("📎 <b>Команды SHEL</b> 😇\n\n"
            "<b>Помощь</b>\n"
            "<code>/start</code> — открыть приветствие и меню\n"
            "<code>/support</code> — обратиться в поддержку\n"
            "<code>/bug</code> — сообщить об ошибке\n\n"
            "<b>Аккаунт и настройки</b>\n"
            "<code>/apply</code> — отправить заявку в команду\n"
            "<code>/cancel</code> — отменить текущую форму\n"
            "<code>/privacy</code> — о данных и приватности\n"
            "<code>/clear</code> — удалить историю переписки\n"
            "<code>/myid</code> — узнать свой Telegram ID\n\n"
            "<code>/paysupport</code> — помощь с покупкой SHEL+\n\n"
            "<code>/help</code> — показать этот список")
    await reply_with_gif(update.effective_message, "help.gif", text, parse_mode="HTML")


async def my_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await reply_with_gif(update.effective_message, "myid.gif", f"Твой Telegram ID: {update.effective_user.id}")


async def privacy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await reply_with_gif(update.effective_message, "privacy.gif", "Бот сохраняет переписку и отчёты в локальной SQLite базе. Когда операторов нет, последние сообщения передаются OpenAI для ответа ИИ. Операторы видят сообщения поддержки и приложенные к отчётам файлы. Не отправляй пароли или лишние личные данные. /clear удаляет историю переписки из базы бота.")


async def clear_history(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    conn = connect_db()
    try:
        conn.execute("DELETE FROM messages WHERE user_id = ?", (update.effective_user.id,))
        conn.commit()
    finally:
        conn.close()
    await reply_with_gif(update.effective_message, "clear.gif", "Историю переписки удалил из базы бота.")


async def support_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await reply_with_gif(update.effective_message, "support.gif", "<b>Служба поддержки SHEL 😇</b>\n\nОпиши, что случилось или с каким шагом нужна помощь. Если оператор на дежурстве, он ответит здесь. Если команда пока не на связи, сначала поможет ИИ-помощник.", parse_mode="HTML", reply_markup=MAIN_MENU)


async def start_bug_report(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data["bug_report"] = {"step": 0, "attachments": []}
    await reply_with_gif(update.effective_message, "bug.gif", "<b>Сообщить об ошибке 🛠️</b>\n\nПомоги нам быстрее всё починить.\n\n1/2. Что именно произошло?", parse_mode="HTML", reply_markup=MAIN_MENU)


async def finish_bug_report(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    data = context.user_data.pop("bug_report", None)
    if not data:
        await update.effective_message.reply_text("Сначала нажми «Сообщить об ошибке».", reply_markup=MAIN_MENU)
        return
    user = update.effective_user
    conn = connect_db()
    try:
        cur = conn.execute("INSERT INTO bug_reports (user_id, display_name, problem, step) VALUES (?, ?, ?, ?)", (user.id, user.full_name[:120], data["problem"], data["where"]))
        report_id = cur.lastrowid
        for item in data["attachments"]:
            conn.execute("INSERT INTO bug_attachments (report_id, user_id, message_id, media_type, file_id) VALUES (?, ?, ?, ?, ?)", (report_id, user.id, item["message_id"], item["type"], item["file_id"]))
        conn.commit()
    finally:
        conn.close()
    await reply_with_gif(update.effective_message, "report_sent.gif", "Отчёт об ошибке сохранён. Спасибо, что помогаешь делать SHEL лучше 💛", reply_markup=MAIN_MENU)
    summary = f"Отчёт об ошибке SHEL #{report_id}\nОт: {user.full_name} (ID {user.id})\nЧто произошло: {data['problem']}\nНа каком шаге: {data['where']}\nВложений: {len(data['attachments'])}"
    for recipient in set(ADMIN_IDS) | set(online_staff_ids()):
        try:
            await send_gif(context.bot, recipient, "new_bug.gif", summary[:1000])
            for item in data["attachments"]:
                await context.bot.copy_message(recipient, user.id, item["message_id"])
        except Exception:
            logger.exception("Could not deliver bug report %s to %s", report_id, recipient)


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    for key in ("application_step", "application_answers", "application_pending", "bug_report"):
        context.user_data.pop(key, None)
    await reply_with_gif(update.effective_message, "cancel.gif", "Действие отменено.", reply_markup=MAIN_MENU)


async def apply_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data["application_pending"] = True
    form = (
        "<b>Набор в команду SHEL 😇</b>\n\n"
        "Важно сразу: позиции <b>без оплаты</b> — это волонтёрский / идейный проект. "
        "Зато вас ждут живое комьюнити, практика, тёплая атмосфера и возможность реально помогать игрокам.\n\n"
        "Скопируйте анкету ниже, заполните пункты и отправьте одним сообщением:\n\n"
        "1. Имя / ник\n"
        "2. Возраст (сколько лет)\n"
        "3. Часовой пояс\n"
        "4. Желаемая роль в SHEL (поддержка, модерация)\n"
        "5. Сколько времени в день/неделю готовы уделять (без оплаты)\n"
        "6. Опыт (если был)\n"
        "7. Как вы обычно решаете конфликтные ситуации в чате\n"
        "8. Почему именно SHEL и что вам близко в проекте\n"
        "9. Есть ли микрофон / возможность созвонов (если нужно)\n"
        "10. Контакт для связи (тег в ТГ / ссылка на профиль)\n\n"
        "Для связи укажи только Telegram-тег или ссылку на профиль; не присылай телефон, адрес или пароли."
    )
    await reply_with_gif(update.effective_message, "apply.gif", form, parse_mode="HTML")


async def process_application(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    if not context.user_data.get("application_pending"):
        return False
    answer = update.effective_message.text.strip()
    user = update.effective_user
    conn = connect_db()
    try:
        cur = conn.execute(
            "INSERT INTO applications (user_id, display_name, intro, motivation, schedule) VALUES (?, ?, ?, ?, ?)",
            (user.id, user.full_name[:120], answer[:3500], "", ""),
        )
        application_id = cur.lastrowid
        conn.commit()
    finally:
        conn.close()
    context.user_data.pop("application_pending", None)
    await reply_with_gif(update.effective_message, "sent.gif", f"Анкета отправлена (номер {application_id}) 💛 Администратор рассмотрит её.")
    await notify_admins(
        context,
        f"Новая анкета в команду #{application_id}: {user.full_name} (ID {user.id}). Посмотреть: /applications",
        gif="new_application.gif",
    )
    return True

async def online_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    operator_id = update.effective_user.id
    if not staff_row(operator_id):
        await update.effective_message.reply_text("Команда доступна одобренным операторам.")
        return
    conn = connect_db()
    try:
        conn.execute("UPDATE staff SET online = 1 WHERE user_id = ?", (operator_id,))
        conn.commit()
        queue = conn.execute("SELECT user_id FROM tickets WHERE status = 'open' AND assigned_to IS NULL").fetchall()
    finally:
        conn.close()
    queue_text = "\nОткрытые обращения: " + ", ".join(str(r[0]) for r in queue) if queue else ""
    await reply_with_gif(update.effective_message, "online.gif", "Ты на дежурстве SHEL 😇 Новые обращения будут приходить сюда." + queue_text)


async def offline_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    operator_id = update.effective_user.id
    if not staff_row(operator_id):
        await update.effective_message.reply_text("Команда доступна одобренным операторам.")
        return
    conn = connect_db()
    try:
        conn.execute("UPDATE staff SET online = 0 WHERE user_id = ?", (operator_id,))
        conn.commit()
    finally:
        conn.close()
    context.user_data.pop("active_user_id", None)
    await reply_with_gif(update.effective_message, "offline.gif", "Ты больше не на дежурстве.")


async def take_ticket(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    operator_id = update.effective_user.id
    operator = staff_row(operator_id)
    if not operator or not operator["online"]:
        await update.effective_message.reply_text("Сначала включи дежурство командой /online.")
        return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Использование: /take ID")
        return
    user_id = int(context.args[0])
    ticket = ticket_row(user_id)
    if not ticket or ticket["status"] != "open":
        await update.effective_message.reply_text("Открытое обращение с таким ID не найдено.")
        return
    assigned = ticket["assigned_to"]
    if assigned and assigned != operator_id:
        previous = staff_row(assigned)
        if previous and previous["online"]:
            await update.effective_message.reply_text("Это обращение уже взял другой оператор.")
            return
    assign_ticket(user_id, operator_id)
    context.user_data["active_user_id"] = user_id
    await reply_with_gif(update.effective_message, "take.gif", f"Подключился к обращению {user_id}. Теперь можешь просто написать ответ сюда.")
    try:
        await send_gif(context.bot, user_id, "operator_joined.gif", "Оператор SHEL подключился к твоему обращению 😇")
    except Exception:
        logger.exception("Could not notify user %s", user_id)


async def history_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    operator = staff_row(update.effective_user.id)
    if not operator or not operator["online"]:
        await update.effective_message.reply_text("Сначала включи дежурство командой /online.")
        return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Использование: /history ID")
        return
    messages = recent_messages(int(context.args[0]), limit=30)
    if not messages:
        await reply_with_gif(update.effective_message, "no_tickets.gif", "История обращения пока пуста.")
        return
    lines = [("Пользователь" if x["role"] == "user" else "Ответ") + ": " + x["content"][:450] for x in messages]
    await reply_with_gif(update.effective_message, "history.gif", ("История обращения:\n\n" + "\n\n".join(lines))[:3900])


async def reply_to_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    operator_id = update.effective_user.id
    operator = staff_row(operator_id)
    if not operator or not operator["online"]:
        await update.effective_message.reply_text("Сначала включи дежурство через /online.")
        return
    parts = update.effective_message.text.split(maxsplit=2)
    if len(parts) < 3 or not parts[1].isdigit():
        await update.effective_message.reply_text("Использование: /reply ID текст")
        return
    user_id, answer = int(parts[1]), parts[2].strip()
    ticket = ticket_row(user_id)
    if not ticket or ticket["status"] != "open":
        await update.effective_message.reply_text("Сначала возьми открытое обращение через /take ID.")
        return
    assigned = ticket["assigned_to"]
    assigned_staff = staff_row(assigned) if assigned else None
    if assigned and assigned != operator_id and assigned_staff and assigned_staff["online"]:
        await update.effective_message.reply_text("Это обращение уже взял другой оператор.")
        return
    assign_ticket(user_id, operator_id)
    context.user_data["active_user_id"] = user_id
    add_message(user_id, "assistant", answer, sender="operator")
    try:
        await context.bot.send_message(user_id, answer[:4000])
        await reply_with_gif(update.effective_message, "thanks.gif", "Ответ отправлен пользователю.")
    except Exception:
        logger.exception("Could not send operator reply to %s", user_id)
        await update.effective_message.reply_text("Не удалось доставить ответ пользователю.")


async def route_staff_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    operator_id = update.effective_user.id
    operator = staff_row(operator_id)
    if not operator or not operator["online"]:
        return False
    user_id = context.user_data.get("active_user_id")
    if not user_id:
        candidates = assigned_open_tickets(operator_id)
        if len(candidates) == 1:
            user_id = candidates[0]
        else:
            await update.effective_message.reply_text("Чтобы подключиться к чату, сначала отправь /take ID.")
            return True
    ticket = ticket_row(user_id)
    if not ticket or ticket["status"] != "open" or ticket["assigned_to"] != operator_id:
        context.user_data.pop("active_user_id", None)
        await update.effective_message.reply_text("Обращение уже закрыто или передано. Используй /take ID.")
        return True
    answer = update.effective_message.text.strip()
    add_message(user_id, "assistant", answer, sender="operator")
    try:
        await context.bot.send_message(user_id, answer[:4000])
        await update.effective_message.reply_text("Ответ доставлен 💛")
    except Exception:
        logger.exception("Could not deliver staff message to %s", user_id)
        await update.effective_message.reply_text("Не получилось доставить ответ. Проверь доступность чата.")
    return True


async def close_ticket(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    operator_id = update.effective_user.id
    if not staff_row(operator_id):
        await update.effective_message.reply_text("Команда доступна операторам.")
        return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Использование: /close ID")
        return
    user_id = int(context.args[0])
    conn = connect_db()
    try:
        cur = conn.execute("UPDATE tickets SET status = 'closed', assigned_to = NULL, updated_at = CURRENT_TIMESTAMP WHERE user_id = ?", (user_id,))
        conn.commit()
    finally:
        conn.close()
    if cur.rowcount:
        if context.user_data.get("active_user_id") == user_id:
            context.user_data.pop("active_user_id", None)
        await update.effective_message.reply_text("Обращение закрыто.")
        try:
            await send_gif(context.bot, user_id, "ticket_closed.gif", "Оператор завершил обращение. Если нужна помощь, напиши снова — мы рядом 💛")
        except Exception:
            logger.exception("Could not notify user %s about closure", user_id)
    else:
        await update.effective_message.reply_text("Обращение не найдено.")


async def applications_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("Команда доступна администраторам.")
        return
    conn = connect_db()
    try:
        rows = conn.execute(
            "SELECT id, user_id, display_name, intro, motivation, schedule FROM applications "
            "WHERE status = 'pending' ORDER BY id"
        ).fetchall()
    finally:
        conn.close()
    if not rows:
        await reply_with_gif(update.effective_message, "no_tickets.gif", "Новых заявок нет.")
        return
    for row in rows:
        details = row["intro"]
        if row["motivation"] or row["schedule"]:
            details += f"\n\nДополнительно: {row['motivation']}\nКогда на связи: {row['schedule']}"
        text = (
            f"Анкета #{row['id']} от {row['display_name']} (ID {row['user_id']})\n\n"
            f"{details}\n\nОдобрить: /approve {row['id']}\nОтклонить: /reject {row['id']}"
        )
        await update.effective_message.reply_text(text[:3900])

async def approve_application(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("Команда доступна администраторам.")
        return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Использование: /approve НОМЕР_ЗАЯВКИ")
        return
    application_id = int(context.args[0])
    conn = connect_db()
    try:
        row = conn.execute("SELECT user_id, display_name FROM applications WHERE id = ? AND status = 'pending'", (application_id,)).fetchone()
        if row:
            conn.execute("INSERT INTO staff (user_id, display_name, approved, online) VALUES (?, ?, 1, 0) ON CONFLICT(user_id) DO UPDATE SET display_name = excluded.display_name, approved = 1, online = 0", (row["user_id"], row["display_name"]))
            conn.execute("UPDATE applications SET status = 'approved' WHERE id = ?", (application_id,))
            conn.commit()
    finally:
        conn.close()
    if not row:
        await update.effective_message.reply_text("Открытая заявка с таким номером не найдена.")
        return
    await update.effective_message.reply_text(f"Заявка #{application_id} одобрена.")
    user_text = "Твою заявку одобрили. Чтобы начать дежурство, отправь /online."
    add_message(row["user_id"], "assistant", user_text, "accepted.gif")
    await send_gif(context.bot, row["user_id"], "accepted.gif", user_text)


async def reject_application(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("Команда доступна администраторам.")
        return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Использование: /reject НОМЕР_ЗАЯВКИ")
        return
    application_id = int(context.args[0])
    conn = connect_db()
    try:
        row = conn.execute("SELECT user_id FROM applications WHERE id = ? AND status = 'pending'", (application_id,)).fetchone()
        if row:
            conn.execute("UPDATE applications SET status = 'rejected' WHERE id = ?", (application_id,))
            conn.commit()
    finally:
        conn.close()
    if not row:
        await update.effective_message.reply_text("Открытая заявка с таким номером не найдена.")
        return
    await update.effective_message.reply_text(f"Заявка #{application_id} отклонена.")
    user_text = "Спасибо за интерес к команде SHEL 💛"
    add_message(row["user_id"], "assistant", user_text, "declined.gif")
    await send_gif(context.bot, row["user_id"], "declined.gif", user_text)


async def statistics_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("Команда доступна только разработчикам.")
        return
    conn = connect_db()
    try:
        total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        recent_users = conn.execute("SELECT COUNT(*) FROM users WHERE last_seen >= datetime('now', '-30 days')").fetchone()[0]
        open_tickets = conn.execute("SELECT COUNT(*) FROM tickets WHERE status = 'open'").fetchone()[0]
        pending_apps = conn.execute("SELECT COUNT(*) FROM applications WHERE status = 'pending'").fetchone()[0]
        active_staff = conn.execute("SELECT COUNT(*) FROM staff WHERE approved = 1 AND online = 1").fetchone()[0]
    finally:
        conn.close()
    await reply_with_gif(
        update.effective_message,
        "history.gif",
        "📊 Статистика SHEL\n\n"
        f"Пользователей всего: {total_users}\n"
        f"Активны за 30 дней: {recent_users}\n"
        f"Открытых обращений: {open_tickets}\n"
        f"Заявок на рассмотрении: {pending_apps}\n"
        f"Операторов на дежурстве: {active_staff}",
    )


async def broadcast_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("Команда доступна только разработчикам.")
        return
    mode = context.args[0].lower() if context.args else ""
    if mode == "cancel":
        context.user_data.pop("broadcast_waiting_text", None)
        context.user_data.pop("broadcast_draft", None)
        await update.effective_message.reply_text("Рассылку отменил.")
        return
    if mode == "confirm":
        draft = context.user_data.pop("broadcast_draft", None)
        if not draft:
            await update.effective_message.reply_text("Сначала подготовь текст: отправь /broadcast, затем пришли сообщение.")
            return
        recipients = known_user_ids()
        sent = failed = 0
        await update.effective_message.reply_text(f"Начинаю рассылку для {len(recipients)} пользователей.")
        for user_id in recipients:
            try:
                await context.bot.send_message(user_id, draft[:3900])
                sent += 1
                await asyncio.sleep(0.05)
            except RetryAfter as exc:
                logger.warning("Broadcast rate-limited for user %s; retrying after %ss", user_id, exc.retry_after)
                try:
                    await asyncio.sleep(exc.retry_after + 0.2)
                    await context.bot.send_message(user_id, draft[:3900])
                    sent += 1
                except Exception as retry_exc:
                    failed += 1
                    logger.warning("Broadcast retry failed for user %s (%s): %s", user_id, type(retry_exc).__name__, str(retry_exc)[:200])
            except Exception:
                failed += 1
                logger.warning("Broadcast delivery failed for user %s", user_id)
        await reply_with_gif(
            update.effective_message,
            "update.gif",
            f"Рассылка закончена. Доставлено: {sent}; не доставлено: {failed}.",
        )
        return
    if mode:
        await update.effective_message.reply_text("Используй /broadcast, /broadcast confirm или /broadcast cancel.")
        return
    context.user_data["broadcast_waiting_text"] = True
    context.user_data.pop("broadcast_draft", None)
    await update.effective_message.reply_text("Пришли одним сообщением текст рассылки. Перед отправкой бот покажет предпросмотр и попросит подтверждение.")


async def collect_broadcast_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    if not context.user_data.get("broadcast_waiting_text") or not is_admin(update.effective_user.id):
        return False
    text = (update.effective_message.text or "").strip()
    if not text:
        await update.effective_message.reply_text("Пришли текст рассылки обычным текстовым сообщением.")
        return True
    context.user_data.pop("broadcast_waiting_text", None)
    context.user_data["broadcast_draft"] = text[:3900]
    count = len(known_user_ids())
    await update.effective_message.reply_text(
        f"Предпросмотр рассылки для {count} пользователей:\n\n{text[:3000]}\n\n"
        "Отправить: /broadcast confirm\nОтменить: /broadcast cancel"
    )
    return True


async def handle_bug_media(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    data = context.user_data.get("bug_report")
    if not data or data.get("step") != 2:
        await update.effective_message.reply_text("Чтобы приложить файл к отчёту, сначала нажми «Сообщить об ошибке».", reply_markup=MAIN_MENU)
        return
    message = update.effective_message
    if message.photo:
        media_type, file_id = "photo", message.photo[-1].file_id
    elif message.video:
        media_type, file_id = "video", message.video.file_id
    elif message.animation:
        media_type, file_id = "animation", message.animation.file_id
    elif message.document:
        media_type, file_id = "document", message.document.file_id
    else:
        await message.reply_text("Поддерживаются фото и видео. Можно нажать «Без вложения».", reply_markup=BUG_MENU)
        return
    if len(data["attachments"]) >= 5:
        await reply_with_gif(message, "file_limit.gif", "Можно приложить не больше пяти файлов. Нажми «Отправить отчёт».", reply_markup=BUG_MENU)
        return
    data["attachments"].append({"message_id": message.message_id, "type": media_type, "file_id": file_id})
    await reply_with_gif(message, "file_added.gif", f"Файл прикреплён ({len(data['attachments'])}/5). Пришли ещё или отправь отчёт.", reply_markup=BUG_MENU)

async def ai_reply(user_id: int) -> str | None:
    if AI_CLIENT is None:
        return None
    try:
        response = await AI_CLIENT.responses.create(model=OPENAI_MODEL, instructions=SYSTEM_PROMPT, input=recent_messages(user_id), max_output_tokens=350)
        answer = (response.output_text or "").strip()
        return answer[:3900] if answer else None
    except Exception as exc:
        status_code = getattr(exc, "status_code", None)
        error_text = str(exc).replace("\n", " ")[:400]
        logger.error(
            "OpenAI request failed for user %s (status=%s, type=%s): %s",
            user_id,
            status_code if status_code is not None else "connection/client",
            type(exc).__name__,
            error_text,
        )
        return None


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    text = (message.text or "").strip()
    if not text:
        return
    if await collect_broadcast_text(update, context):
        return
    mark_user_seen(user.id, user.full_name)
    if await process_application(update, context):
        return
    if text in {MENU_SUPPORT, "Поддержка"}:
        await support_action(update, context)
        return
    if text in {MENU_BUG, "Сообщить об ошибке"}:
        await start_bug_report(update, context)
        return

    bug_data = context.user_data.get("bug_report")
    if bug_data:
        if bug_data["step"] == 0:
            bug_data["problem"] = text[:1500]
            bug_data["step"] = 1
            await message.reply_text("2/2. На каком шаге возникла проблема?")
            return
        if bug_data["step"] == 1:
            bug_data["where"] = text[:1500]
            bug_data["step"] = 2
            await reply_with_gif(message, "attach.gif", "Прикрепи скриншот или видео, если есть. Когда закончишь, нажми «Отправить отчёт»; если вложений нет — «Без вложения».", reply_markup=BUG_MENU)
            return
        if text in {BUG_SUBMIT, BUG_SKIP, "Отправить отчёт", "Пропустить"}:
            await finish_bug_report(update, context)
            return
        await message.reply_text("Можешь приложить скриншот или видео, а затем нажать «Отправить отчёт». Если вложений нет, нажми «Без вложения».", reply_markup=BUG_MENU)
        return

    if await route_staff_message(update, context):
        return

    user_id = user.id
    previous_ticket = ticket_row(user_id)
    is_new_ticket = previous_ticket is None or previous_ticket["status"] != "open"
    add_message(user_id, "user", text)
    assigned_to = open_ticket(user_id)
    staff_ids = online_staff_ids()
    if staff_ids:
        await reply_with_gif(message, "waiting.gif", "Спасибо, сообщение передано оператору SHEL. Он ответит здесь 💛")
        recipients = [assigned_to] if assigned_to in staff_ids else staff_ids
        notice = f"Новое сообщение от {user.full_name} (ID {user_id}):\n{text[:3000]}\n\nЧтобы подключиться: /take {user_id}"
        for staff_id in recipients:
            try:
                if is_new_ticket:
                    await send_gif(context.bot, staff_id, "new_ticket.gif", f"Новое обращение от {user.full_name}. Чтобы подключиться: /take {user_id}")
                await context.bot.send_message(staff_id, notice[:3900])
            except Exception:
                logger.exception("Could not notify operator %s", staff_id)
        return

    if AI_CLIENT is None:
        await reply_with_gif(message, "maintenance.gif", "Сейчас операторы не на связи, а ИИ временно не настроен. Сообщение сохранено; оператор увидит его, когда выйдет на дежурство.")
        return
    ai_gif = "ai_typing.gif" if context.user_data.get("ai_intro_sent") else "ai_helper.gif"
    context.user_data["ai_intro_sent"] = True
    await reply_with_gif(message, ai_gif, "Операторов пока нет на связи. ИИ-помощник SHEL готовит ответ 😇")
    answer = await ai_reply(user_id)
    if answer:
        add_message(user_id, "assistant", answer, "ai_helper.gif")
        await message.reply_text(answer)
    else:
        await reply_with_gif(message, "error.gif", "ИИ сейчас не смог ответить. Сообщение сохранено; когда оператор выйдет на связь, он сможет ответить.")


async def unknown_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await reply_with_gif(update.effective_message, "unknown.gif", "Такой команды не нашёл. Посмотри список доступных команд: /help")


async def post_init(application: Application) -> None:
    init_db()
    conn = connect_db()
    try:
        conn.execute("UPDATE staff SET online = 0")
        for admin_id in ADMIN_IDS:
            conn.execute(
                "INSERT OR IGNORE INTO staff (user_id, display_name, approved, online) VALUES (?, ?, 1, 0)",
                (admin_id, f"Администратор {admin_id}"),
            )
        conn.commit()
    finally:
        conn.close()
    if not ADMIN_IDS:
        logger.warning("ADMIN_IDS is empty; staff applications cannot be approved.")
    if not OPENAI_API_KEY:
        logger.warning("OPENAI_API_KEY is empty; AI fallback is disabled.")


def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("Укажи новый TELEGRAM_BOT_TOKEN в файле .env или переменных окружения.")
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("myid", my_id))
    app.add_handler(CommandHandler("privacy", privacy))
    app.add_handler(CommandHandler("clear", clear_history))
    app.add_handler(CommandHandler("support", support_action))
    app.add_handler(CommandHandler("bug", start_bug_report))
    app.add_handler(CommandHandler("apply", apply_command))
    app.add_handler(CommandHandler("cancel", cancel_command))
    app.add_handler(CommandHandler("online", online_command))
    app.add_handler(CommandHandler("offline", offline_command))
    app.add_handler(CommandHandler("take", take_ticket))
    app.add_handler(CommandHandler("history", history_command))
    app.add_handler(CommandHandler("reply", reply_to_user))
    app.add_handler(CommandHandler("close", close_ticket))
    app.add_handler(CommandHandler("applications", applications_command))
    app.add_handler(CommandHandler("approve", approve_application))
    app.add_handler(CommandHandler("reject", reject_application))
    app.add_handler(CommandHandler("stats", statistics_command))
    app.add_handler(CommandHandler("broadcast", broadcast_command))
    app.add_handler(CommandHandler("paysupport", payment_support))
    app.add_handler(PreCheckoutQueryHandler(pre_checkout))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, successful_payment))
    app.add_handler(MessageHandler(filters.COMMAND, unknown_command))
    app.add_handler(MessageHandler(filters.PHOTO | filters.VIDEO | filters.ANIMATION | filters.Document.ALL, handle_bug_media))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    logger.info("SHEL support bot started")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()

