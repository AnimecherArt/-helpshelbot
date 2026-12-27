import logging
import json
import os
import sqlite3
from pathlib import Path

from dotenv import load_dotenv
from openai import AsyncOpenAI
from telegram import KeyboardButton, ReplyKeyboardMarkup, Update, WebAppInfo
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

load_dotenv()
logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=os.getenv("LOG_LEVEL", "INFO").upper())
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("shel_support")
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4.1-mini").strip()
DB_PATH = Path(os.getenv("BOT_DB_PATH", "support_bot.sqlite3"))
GIF_DIR = Path(os.getenv("BOT_GIF_DIR", str(Path(__file__).with_name("gifs"))))
WELCOME_GIF = Path(os.getenv("WELCOME_GIF_PATH", str(GIF_DIR / "start.gif")))
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://shel-mini-app.onrender.com").strip()
ADMIN_IDS = {int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()}
AI_CLIENT = AsyncOpenAI(api_key=OPENAI_API_KEY) if OPENAI_API_KEY else None
MENU_SUPPORT = "💬 Поддержка"
MENU_BUG = "🛠 Сообщить об ошибке"
BUG_SUBMIT = "✅ Отправить отчёт"
BUG_SKIP = "⏭ Без вложения"
main_menu_rows = [[MENU_SUPPORT], [MENU_BUG]]
if WEBAPP_URL.startswith("https://"):
    main_menu_rows.insert(0, [KeyboardButton("✨ SHEL — мини-приложение", web_app=WebAppInfo(url=WEBAPP_URL))])
MAIN_MENU = ReplyKeyboardMarkup(main_menu_rows, resize_keyboard=True, is_persistent=True)
BUG_MENU = ReplyKeyboardMarkup([[BUG_SUBMIT], [BUG_SKIP]], resize_keyboard=True)
SYSTEM_PROMPT = """Ты — ИИ-помощник Бюро помощи SHEL 😇. Отвечай по-русски, спокойно, доброжелательно и без осуждения. Помогай разобраться с вопросом или выбрать следующий небольшой шаг. Поддерживай человека в обычных целях и трудных ситуациях; используй эмодзи умеренно. Если тебя спрашивают, честно скажи, что ты ИИ. Не ставь диагнозы, не обещай результат и не заменяй врача или другого специалиста. Не проси адрес, телефон, пароли и лишние личные данные. Если человек говорит о непосредственной опасности для себя или другого, посоветуй обратиться в местную экстренную службу и к надёжному взрослому или близкому человеку, который может быть рядом. Не давай инструкций для причинения вреда. Пиши коротко и задавай максимум один уточняющий вопрос за раз."""


async def reply_with_gif(message, filename: str | Path, text: str, **kwargs) -> None:
    gif_path = Path(filename)
    if not gif_path.is_absolute() and not gif_path.is_file():
        gif_path = GIF_DIR / gif_path
    if gif_path.is_file():
        try:
            with gif_path.open("rb") as animation:
                await message.reply_animation(animation, caption=text, **kwargs)
            return
        except Exception:
            logger.exception("Could not send GIF %s", gif_path)
    await message.reply_text(text, **kwargs)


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
        CREATE TABLE IF NOT EXISTS applications (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, display_name TEXT NOT NULL, intro TEXT NOT NULL, motivation TEXT NOT NULL, schedule TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS tickets (user_id INTEGER PRIMARY KEY, status TEXT NOT NULL DEFAULT 'open', assigned_to INTEGER, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS bug_reports (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, display_name TEXT NOT NULL, problem TEXT NOT NULL, step TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS bug_attachments (id INTEGER PRIMARY KEY AUTOINCREMENT, report_id INTEGER NOT NULL, user_id INTEGER NOT NULL, message_id INTEGER NOT NULL, media_type TEXT NOT NULL, file_id TEXT NOT NULL);
        """)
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


def add_message(user_id: int, role: str, content: str) -> None:
    conn = connect_db()
    try:
        conn.execute("INSERT INTO messages (user_id, role, content) VALUES (?, ?, ?)", (user_id, role, content[:4000]))
        conn.commit()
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


async def notify_admins(context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    for admin_id in ADMIN_IDS:
        try:
            await context.bot.send_message(admin_id, text[:3900])
        except Exception:
            logger.exception("Could not notify admin %s", admin_id)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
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
        "<code>/help</code> — список команд")
    await reply_with_gif(update.effective_message, WELCOME_GIF, welcome, parse_mode="HTML", reply_markup=MAIN_MENU)


async def handle_web_app_data(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    try:
        payload = json.loads(message.web_app_data.data)
    except (AttributeError, json.JSONDecodeError, TypeError):
        await message.reply_text("Не получилось прочитать действие из мини-приложения.", reply_markup=MAIN_MENU)
        return

    action = payload.get("action") if isinstance(payload, dict) else None
    if action == "support":
        await support_action(update, context)
    elif action == "bug":
        await start_bug_report(update, context)
    elif action == "apply":
        await apply_command(update, context)
    elif action == "privacy":
        await privacy(update, context)
    else:
        await message.reply_text("Выбери действие в мини-приложении ещё раз.", reply_markup=MAIN_MENU)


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
    await reply_with_gif(update.effective_message, "report_sent.gif", "Отчёт об ошибке сохранён 💛 Спасибо, что помогаешь делать SHEL лучше.", reply_markup=MAIN_MENU)
    summary = f"Отчёт об ошибке SHEL #{report_id}\nОт: {user.full_name} (ID {user.id})\nЧто произошло: {data['problem']}\nНа каком шаге: {data['where']}\nВложений: {len(data['attachments'])}"
    for recipient in set(ADMIN_IDS) | set(online_staff_ids()):
        try:
            await context.bot.send_message(recipient, summary[:3900])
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
    await update.effective_message.reply_text(
        f"Анкета отправлена (номер {application_id}) 💛 Администратор рассмотрит её."
    )
    await notify_admins(
        context,
        f"Новая анкета в команду #{application_id}: {user.full_name} (ID {user.id}). Посмотреть: /applications",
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
    await update.effective_message.reply_text("Ты больше не на дежурстве.")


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
    await update.effective_message.reply_text(f"Подключился к обращению {user_id}. Теперь можешь просто написать ответ сюда.")
    try:
        await context.bot.send_message(user_id, "Оператор SHEL подключился к твоему обращению 😇")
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
        await update.effective_message.reply_text("История обращения пока пуста.")
        return
    lines = [("Пользователь" if x["role"] == "user" else "Ответ") + ": " + x["content"][:450] for x in messages]
    await update.effective_message.reply_text(("История обращения:\n\n" + "\n\n".join(lines))[:3900])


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
    add_message(user_id, "assistant", answer)
    try:
        await context.bot.send_message(user_id, answer[:4000])
        await update.effective_message.reply_text("Ответ отправлен.")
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
    add_message(user_id, "assistant", answer)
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
            await context.bot.send_message(user_id, "Оператор завершил обращение. Если нужна помощь, напиши снова — мы рядом 💛")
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
        await update.effective_message.reply_text("Новых заявок нет.")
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
    await context.bot.send_message(row["user_id"], "Твою заявку одобрили. Чтобы начать дежурство, отправь /online.")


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
    await context.bot.send_message(row["user_id"], "Спасибо за интерес к команде SHEL 💛")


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
        await message.reply_text("Можно приложить не больше пяти файлов. Нажми «Отправить отчёт».", reply_markup=BUG_MENU)
        return
    data["attachments"].append({"message_id": message.message_id, "type": media_type, "file_id": file_id})
    await message.reply_text(f"Файл прикреплён ({len(data['attachments'])}/5). Пришли ещё или отправь отчёт.", reply_markup=BUG_MENU)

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
            await message.reply_text("Прикрепи скриншот или видео, если есть. Когда закончишь, нажми «Отправить отчёт»; если вложений нет — «Без вложения».", reply_markup=BUG_MENU)
            return
        if text in {BUG_SUBMIT, BUG_SKIP, "Отправить отчёт", "Пропустить"}:
            await finish_bug_report(update, context)
            return
        await message.reply_text("Можешь приложить скриншот или видео, а затем нажать «Отправить отчёт». Если вложений нет, нажми «Без вложения».", reply_markup=BUG_MENU)
        return

    if await route_staff_message(update, context):
        return

    user_id = user.id
    add_message(user_id, "user", text)
    assigned_to = open_ticket(user_id)
    staff_ids = online_staff_ids()
    if staff_ids:
        await message.reply_text("Спасибо, сообщение передано оператору SHEL. Он ответит здесь 💛")
        recipients = [assigned_to] if assigned_to in staff_ids else staff_ids
        notice = f"Новое сообщение от {user.full_name} (ID {user_id}):\n{text[:3000]}\n\nЧтобы подключиться: /take {user_id}"
        for staff_id in recipients:
            try:
                await context.bot.send_message(staff_id, notice[:3900])
            except Exception:
                logger.exception("Could not notify operator %s", staff_id)
        return

    await reply_with_gif(message, "ai_helper.gif", "Сейчас операторов нет на связи. Я попробую ответить как ИИ-помощник SHEL 😇")
    answer = await ai_reply(user_id)
    if answer:
        add_message(user_id, "assistant", answer)
        await message.reply_text(answer)
    else:
        await message.reply_text("ИИ сейчас недоступен или ещё не настроен. Сообщение сохранено; когда оператор выйдет на связь, он сможет ответить.")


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
    app.add_handler(MessageHandler(filters.StatusUpdate.WEB_APP_DATA, handle_web_app_data))
    app.add_handler(MessageHandler(filters.PHOTO | filters.VIDEO | filters.ANIMATION | filters.Document.ALL, handle_bug_media))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    logger.info("SHEL support bot started")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()


