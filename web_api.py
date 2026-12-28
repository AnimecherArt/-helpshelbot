import hashlib
import hmac
import json
import logging
import os
import time
import asyncio
from pathlib import Path
from urllib.parse import parse_qsl

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
import httpx
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from openai import AsyncOpenAI
from pydantic import BaseModel, Field
from telegram import Bot, LabeledPrice
from telegram.error import RetryAfter

import help_bot_shel as bot_app

ROOT = Path(__file__).parent
WEB_ROOT = ROOT / "webapp"
GIF_ROOT = ROOT / "gifs"
BOT_TOKEN = bot_app.BOT_TOKEN
logger = logging.getLogger("shel_webapp")
app = FastAPI(title="SHEL Mini App API", docs_url=None, redoc_url=None)
ai_client = AsyncOpenAI(api_key=bot_app.OPENAI_API_KEY) if bot_app.OPENAI_API_KEY else None

LOCAL_API_URL = os.getenv("SHEL_LOCAL_API_URL", "").strip().rstrip("/")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://site.piratus.online", "https://shel-mini-app.onrender.com"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["X-Telegram-Init-Data", "X-SHEL-Language", "Content-Type"],
)


@app.middleware("http")
async def forward_to_local_api(request, call_next):
    if not LOCAL_API_URL:
        return await call_next(request)
    target = LOCAL_API_URL + request.url.path
    if request.url.query:
        target += "?" + request.url.query
    excluded = {"host", "connection", "content-length", "transfer-encoding", "accept-encoding"}
    headers = {key: value for key, value in request.headers.items() if key.lower() not in excluded}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(120.0)) as client:
            upstream = await client.request(
                request.method, target, headers=headers, content=await request.body()
            )
    except httpx.HTTPError as exc:
        logger.warning("Local API tunnel unavailable (%s)", type(exc).__name__)
        return JSONResponse(status_code=503, content={"detail": "SHEL API на ПК пока недоступен."})
    response_headers = {
        key: value for key, value in upstream.headers.items()
        if key.lower() not in {"connection", "content-length", "content-encoding", "transfer-encoding"}
    }
    return Response(content=upstream.content, status_code=upstream.status_code, headers=response_headers)




class ChatInput(BaseModel):
    text: str = Field(min_length=1, max_length=3500)
    mode: str = Field(default="normal", max_length=20)


class ApplicationInput(BaseModel):
    text: str = Field(min_length=10, max_length=3500)


class BroadcastInput(BaseModel):
    text: str = Field(min_length=1, max_length=3900)
    confirm: bool = False


class InvoiceInput(BaseModel):
    plan: str = Field(min_length=1, max_length=20)


def authenticate(init_data: str | None) -> dict:
    if not BOT_TOKEN or not init_data:
        raise HTTPException(status_code=401, detail="Открой приложение через Telegram.")
    try:
        values = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = values.pop("hash")
        auth_date = int(values["auth_date"])
        user = json.loads(values["user"])
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        raise HTTPException(status_code=401, detail="Не удалось подтвердить аккаунт Telegram.")

    if abs(time.time() - auth_date) > 86400:
        raise HTTPException(status_code=401, detail="Сеанс Telegram устарел. Закрой и открой приложение ещё раз.")
    check_string = "\n".join(f"{key}={value}" for key, value in sorted(values.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_hash, received_hash):
        raise HTTPException(status_code=401, detail="Проверка Telegram не прошла.")
    if not isinstance(user, dict) or not isinstance(user.get("id"), int):
        raise HTTPException(status_code=401, detail="В данных Telegram нет пользователя.")
    return user


def full_name(user: dict) -> str:
    name = " ".join(str(user.get(k) or "") for k in ("first_name", "last_name")).strip()
    return (name or "Пользователь")[:120]


async def telegram_user(x_telegram_init_data: str | None = Header(default=None)) -> dict:
    return authenticate(x_telegram_init_data)


@app.on_event("startup")
async def startup() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN must be set for the Mini App API.")
    app.state.bot = Bot(token=BOT_TOKEN)
    await app.state.bot.initialize()
    bot_app.init_db()


@app.on_event("shutdown")
async def shutdown() -> None:
    await app.state.bot.shutdown()
    if ai_client is not None:
        await ai_client.close()


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(WEB_ROOT / "index.html", media_type="text/html")


@app.get("/gifs/{filename}")
async def gif_file(filename: str) -> FileResponse:
    if not filename.endswith(".gif") or Path(filename).name != filename:
        raise HTTPException(status_code=404, detail="GIF не найден.")
    path = GIF_ROOT / filename
    if not path.is_file():
        raise HTTPException(status_code=404, detail="GIF не найден.")
    return FileResponse(path, media_type="image/gif", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/api/commands")
async def commands(user: dict = Depends(telegram_user)) -> dict:
    items = [
        {"id": "support", "title": "Поддержка", "description": "Написать оператору или ИИ", "gif": "support.gif"},
        {"id": "bug", "title": "Сообщить об ошибке", "description": "Отправить описание ошибки", "gif": "bug.gif"},
        {"id": "apply", "title": "Заявка в команду", "description": "Заполнить анкету SHEL", "gif": "apply.gif"},
        {"id": "privacy", "title": "Приватность", "description": "Как бот использует данные", "gif": "privacy.gif"},
        {"id": "help", "title": "Команды SHEL", "description": "Показать возможности приложения", "gif": "help.gif"},
        {"id": "clear", "title": "Очистить переписку", "description": "Удалить историю чата", "gif": "clear.gif"},
        {"id": "myid", "title": "Мой Telegram ID", "description": "Показать ID аккаунта", "gif": "myid.gif"},
    ]
    if bot_app.is_personnel(user["id"]):
        items += [
            {"id": "online", "title": "Начать дежурство", "description": "Принимать новые обращения", "gif": "online.gif", "staff": True},
            {"id": "offline", "title": "Закончить дежурство", "description": "Остановить приём обращений", "gif": "offline.gif", "staff": True},
        ]
    if bot_app.is_admin(user["id"]):
        items += [
            {"id": "stats", "title": "Статистика", "description": "Пользователи и обращения", "gif": "history.gif", "admin": True},
            {"id": "broadcast", "title": "Рассылка", "description": "Сообщение пользователям SHEL", "gif": "broadcast.gif", "admin": True},
        ]
    return {"commands": items, "admin": bot_app.is_admin(user["id"])}


@app.get("/api/messages")
async def messages(after_id: int = 0, user: dict = Depends(telegram_user)) -> dict:
    conn = bot_app.connect_db()
    try:
        rows = conn.execute(
            "SELECT id, role, content, created_at, gif, sender FROM messages WHERE user_id = ? AND id > ? ORDER BY id LIMIT 100",
            (user["id"], after_id),
        ).fetchall()
    finally:
        conn.close()
    return {"messages": [dict(row) for row in rows]}


@app.post("/api/actions/{action}")
async def action(action: str, user: dict = Depends(telegram_user), x_shel_language: str = Header(default="ru")) -> dict:
    uid = user["id"]
    bot_app.mark_user_seen(uid, full_name(user))
    responses = {
        "support": ("Напиши, что случилось или с каким шагом нужна помощь. Сообщение увидит оператор; если команда не на связи — ИИ-помощник.", "support.gif"),
        "bug": ("Опиши проблему и шаг, на котором она возникла. Можно приложить скриншот в Telegram-чате.", "bug.gif"),
        "apply": ("Заполни анкету в разделе «В команду SHEL». Не указывай адрес, телефон или пароли.", "apply.gif"),
        "privacy": ("Бот сохраняет обращения и переписку для работы поддержки. Когда операторов нет, последние сообщения могут передаваться OpenAI для ответа ИИ. Не отправляй пароли или лишние личные данные.", "privacy.gif"),
        "myid": (f"Твой Telegram ID: {uid}", "myid.gif"),
        "help": ("Команды в приложении: Поддержка, Сообщить об ошибке, Заявка в команду, Приватность, Очистить переписку и Мой Telegram ID.", "help.gif"),
    }
    if action == "clear":
        conn = bot_app.connect_db()
        try:
            conn.execute("DELETE FROM messages WHERE user_id = ?", (uid,))
            conn.commit()
        finally:
            conn.close()
        return {"text": "Историю переписки удалил.", "gif": "clear.gif", "cleared": True}
    if action in {"online", "offline"}:
        operator = bot_app.staff_row(uid)
        if not operator:
            raise HTTPException(status_code=403, detail="Только для одобренных операторов.")
        conn = bot_app.connect_db()
        try:
            conn.execute("UPDATE staff SET online = ? WHERE user_id = ?", (1 if action == "online" else 0, uid))
            conn.commit()
        finally:
            conn.close()
        return {"text": "Ты на дежурстве SHEL." if action == "online" else "Ты больше не на дежурстве.",
                "gif": "online.gif" if action == "online" else "offline.gif"}
    if action not in responses:
        raise HTTPException(status_code=404, detail="Действие не найдено.")
    text, gif = responses[action]
    if x_shel_language == "en":
        english = {
            "support": "Write what happened or what step you need help with. An operator will see it; if the team is offline, the AI assistant will help.",
            "bug": "Describe the issue and the step where it happened. You can attach a screenshot in the Telegram chat.",
            "apply": "Fill in the form in the SHEL team section. Do not include your address, phone number, or passwords.",
            "privacy": "SHEL stores support conversations and reports so the team can help. If operators are offline, recent messages may be sent to OpenAI for an AI reply. Do not send passwords or unnecessary personal details.",
            "myid": f"Your Telegram ID: {uid}",
            "help": "App actions: Support, Report a bug, Apply to SHEL, Privacy, Clear chat, and My Telegram ID.",
        }
        text = english.get(action, text)
    return {"text": text, "gif": gif}


@app.get("/api/admin/stats")
async def admin_stats(user: dict = Depends(telegram_user)) -> dict:
    if not bot_app.is_admin(user["id"]):
        raise HTTPException(status_code=403, detail="Только для разработчиков.")
    conn = bot_app.connect_db()
    try:
        stats = {
            "users": conn.execute("SELECT COUNT(*) FROM users").fetchone()[0],
            "active_30_days": conn.execute("SELECT COUNT(*) FROM users WHERE last_seen >= datetime('now', '-30 days')").fetchone()[0],
            "open_tickets": conn.execute("SELECT COUNT(*) FROM tickets WHERE status = 'open'").fetchone()[0],
            "pending_applications": conn.execute("SELECT COUNT(*) FROM applications WHERE status = 'pending'").fetchone()[0],
            "online_staff": conn.execute("SELECT COUNT(*) FROM staff WHERE approved = 1 AND online = 1").fetchone()[0],
        }
    finally:
        conn.close()
    return {"stats": stats, "gif": "history.gif"}


@app.get("/api/premium/status")
async def premium_status(user: dict = Depends(telegram_user)) -> dict:
    conn = bot_app.connect_db()
    try:
        row = conn.execute("SELECT plan, expires_at, lifetime FROM shel_plus_subscriptions WHERE user_id = ?", (user["id"],)).fetchone()
    finally:
        conn.close()
    return {"active": bot_app.is_plus_active(user["id"]), "plan": row["plan"] if row else None,
            "expires_at": row["expires_at"] if row else None, "lifetime": bool(row["lifetime"]) if row else False}


@app.post("/api/payments/invoice")
async def create_plus_invoice(payload: InvoiceInput, user: dict = Depends(telegram_user)) -> dict:
    if payload.plan not in bot_app.PLUS_PLANS:
        raise HTTPException(status_code=400, detail="Такого тарифа нет.")
    amount, title = bot_app.PLUS_PLANS[payload.plan]
    invoice_payload = bot_app.signed_plus_payload(payload.plan, user["id"])
    try:
        link = await app.state.bot.create_invoice_link(
            title=title,
            description="Цифровой доступ к расширенным возможностям SHEL+.",
            payload=invoice_payload,
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label=title, amount=amount)],
        )
    except Exception as exc:
        logger.warning("Could not create SHEL+ invoice (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Не получилось создать счёт Telegram Stars. Попробуй позже.")
    return {"invoice_url": link, "amount": amount, "currency": "XTR"}


@app.post("/api/admin/broadcast")
async def admin_broadcast(payload: BroadcastInput, user: dict = Depends(telegram_user)) -> dict:
    if not bot_app.is_admin(user["id"]):
        raise HTTPException(status_code=403, detail="Только для разработчиков.")
    recipients = bot_app.known_user_ids()
    text = payload.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Текст рассылки пустой.")
    if not payload.confirm:
        return {"preview": True, "recipients": len(recipients), "text": text, "gif": "broadcast.gif"}
    sent = failed = 0
    for recipient in recipients:
        try:
            await app.state.bot.send_message(recipient, text)
            sent += 1
        except RetryAfter as exc:
            await asyncio.sleep(exc.retry_after + 0.2)
            try:
                await app.state.bot.send_message(recipient, text)
                sent += 1
            except Exception:
                failed += 1
        except Exception:
            failed += 1
    return {"preview": False, "sent": sent, "failed": failed, "gif": "broadcast.gif"}


@app.post("/api/chat")
async def chat(payload: ChatInput, user: dict = Depends(telegram_user), x_shel_language: str = Header(default="ru")) -> dict:
    uid = user["id"]
    text = payload.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Напиши сообщение.")
    mode_instructions = {
        "calm": "Дай особенно спокойный, бережный ответ без давления.",
        "steps": "Предложи несколько коротких и выполнимых шагов.",
        "summary": "Ответь кратко, не более трёх предложений.",
    }
    if payload.mode != "normal" and (payload.mode not in mode_instructions or not bot_app.is_plus_active(uid)):
        raise HTTPException(status_code=403, detail="Режим доступен подписчикам SHEL+.")
    bot_app.mark_user_seen(uid, full_name(user))
    previous = bot_app.ticket_row(uid)
    user_message_id = bot_app.add_message(uid, "user", text)
    assigned_to = bot_app.open_ticket(uid)
    staff_ids = bot_app.online_staff_ids()

    if staff_ids:
        bot_app.add_message(uid, "assistant", "Сообщение передано оператору SHEL. Он ответит здесь 💛", "waiting.gif")
        recipients = [assigned_to] if assigned_to in staff_ids else staff_ids
        notice = f"Новое сообщение из Mini App от {user.get('first_name', 'пользователя')} (ID {uid}):\n{text[:3000]}\n\nПодключиться: /take {uid}"
        for staff_id in recipients:
            try:
                if previous is None or previous["status"] != "open":
                    await app.state.bot.send_message(staff_id, f"Новое обращение. Подключиться: /take {uid}")
                await app.state.bot.send_message(staff_id, notice[:3900])
            except Exception as exc:
                logger.warning("Could not notify operator %s (%s)", staff_id, type(exc).__name__)
        return {"status": "operator", "gif": "waiting.gif", "user_message_id": user_message_id}

    if ai_client is None:
        bot_app.add_message(uid, "assistant", "Сейчас операторы не на связи, а ИИ временно не настроен. Сообщение сохранено.", "maintenance.gif")
        return {"status": "maintenance", "gif": "maintenance.gif", "user_message_id": user_message_id}

    try:
        response = await ai_client.responses.create(
            model=bot_app.OPENAI_MODEL,
            instructions=(bot_app.SYSTEM_PROMPT + (" Answer in English." if x_shel_language == "en" else "")
                          + ("\n" + mode_instructions[payload.mode] if payload.mode != "normal" else "")),
            input=bot_app.recent_messages(uid),
            max_output_tokens=350,
        )
        answer = (response.output_text or "").strip()[:3900]
    except Exception as exc:
        logger.warning("Mini App AI request failed (%s)", type(exc).__name__)
        answer = "ИИ сейчас не смог ответить. Сообщение сохранено; оператор увидит его, когда выйдет на дежурство."
        bot_app.add_message(uid, "assistant", answer, "error.gif")
        return {"status": "error", "gif": "error.gif", "user_message_id": user_message_id}
    if not answer:
        answer = "Не получилось подготовить ответ. Попробуй написать ещё раз."
    bot_app.add_message(uid, "assistant", answer, "ai_helper.gif")
    return {"status": "answered", "gif": "ai_helper.gif", "user_message_id": user_message_id}


@app.post("/api/application")
async def application(payload: ApplicationInput, user: dict = Depends(telegram_user), x_shel_language: str = Header(default="ru")) -> dict:
    uid = user["id"]
    name = full_name(user)
    bot_app.mark_user_seen(uid, name)
    conn = bot_app.connect_db()
    try:
        cur = conn.execute(
            "INSERT INTO applications (user_id, display_name, intro, motivation, schedule) VALUES (?, ?, ?, '', '')",
            (uid, name, payload.text.strip()),
        )
        application_id = cur.lastrowid
        conn.commit()
    finally:
        conn.close()
    notice = f"Новая анкета в команду #{application_id}: {name} (ID {uid}). Посмотреть: /applications"
    for admin_id in bot_app.ADMIN_IDS:
        try:
            await bot_app.send_gif(app.state.bot, admin_id, "new_application.gif", notice)
        except Exception as exc:
            logger.warning("Could not send application notice to developer %s (%s)", admin_id, type(exc).__name__)
    text = (f"Application #{application_id} was sent to the team for review." if x_shel_language == "en"
            else f"Анкета #{application_id} отправлена разработчикам. Статус: на рассмотрении.")
    bot_app.add_message(uid, "assistant", text, "in_review.gif")
    return {"text": text, "gif": "in_review.gif"}


MAX_FILES = 5
MAX_FILE_BYTES = 20 * 1024 * 1024  # больше бот не сможет скачать обратно из Telegram


def query(sql: str, params: tuple = ()) -> list[dict]:
    conn = bot_app.connect_db()
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def execute(sql: str, params: tuple = ()):
    conn = bot_app.connect_db()
    try:
        cur = conn.execute(sql, params)
        conn.commit()
        return cur
    finally:
        conn.close()


async def notify(chat_id: int, text: str, gif: str | None = None) -> bool:
    try:
        if gif:
            await bot_app.send_gif(app.state.bot, chat_id, gif, text[:1000])
        else:
            await app.state.bot.send_message(chat_id, text[:3900])
        return True
    except Exception as exc:
        logger.warning("Could not notify %s (%s)", chat_id, type(exc).__name__)
        return False


@app.post("/api/bug")
async def bug_report(
    problem: str = Form(min_length=3, max_length=1500),
    step: str = Form(min_length=3, max_length=1500),
    files: list[UploadFile] = File(default=[]),
    user: dict = Depends(telegram_user),
    x_shel_language: str = Header(default="ru"),
) -> dict:
    uid, name = user["id"], full_name(user)
    if len(files) > MAX_FILES:
        raise HTTPException(status_code=400, detail="Можно приложить не больше пяти файлов.")
    uploads = []
    for upload in files:
        kind = (upload.content_type or "").split("/")[0]
        if kind not in {"image", "video"}:
            raise HTTPException(status_code=400, detail="Можно приложить только фото или видео.")
        data = await upload.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES:
            raise HTTPException(status_code=413, detail="Файл больше 20 МБ.")
        uploads.append((upload.filename or "file", upload.content_type, data))

    bot_app.mark_user_seen(uid, name)
    report_id = execute(
        "INSERT INTO bug_reports (user_id, display_name, problem, step) VALUES (?, ?, ?, ?)",
        (uid, name, problem.strip(), step.strip()),
    ).lastrowid

    # Файл сначала уходит в чат самого пользователя: так мы получаем file_id,
    # а сотрудникам его можно переслать тем же copy_message, что и в боте.
    sent_ids, failed = [], 0
    bot = app.state.bot
    for filename, content_type, data in uploads:
        try:
            caption = f"Вложение к отчёту #{report_id}"
            if content_type in {"image/jpeg", "image/png", "image/webp"} and len(data) <= 10 * 1024 * 1024:
                message = await bot.send_photo(uid, data, caption=caption)
                media_type, file_id = "photo", message.photo[-1].file_id
            elif content_type == "video/mp4":
                message = await bot.send_video(uid, data, caption=caption)
                media_type, file_id = "video", (message.video or message.document).file_id
            else:
                message = await bot.send_document(uid, data, filename=filename, caption=caption)
                media = message.document or message.video or message.animation
                media_type, file_id = "document", media.file_id
            execute(
                "INSERT INTO bug_attachments (report_id, user_id, message_id, media_type, file_id) VALUES (?, ?, ?, ?, ?)",
                (report_id, uid, message.message_id, media_type, file_id),
            )
            sent_ids.append(message.message_id)
        except Exception as exc:
            failed += 1
            logger.warning("Could not store attachment for report %s (%s)", report_id, type(exc).__name__)

    summary = (f"Отчёт об ошибке SHEL #{report_id}\nОт: {name} (ID {uid})\nЧто произошло: {problem}\n"
               f"На каком шаге: {step}\nВложений: {len(sent_ids)}")
    for staff_id in set(bot_app.ADMIN_IDS) | set(bot_app.online_staff_ids()):
        if await notify(staff_id, summary, "new_bug.gif"):
            for message_id in sent_ids:
                try:
                    await bot.copy_message(staff_id, uid, message_id)
                except Exception as exc:
                    logger.warning("Could not copy attachment to %s (%s)", staff_id, type(exc).__name__)

    english = x_shel_language == "en"
    text = "Report sent. Thanks for helping make SHEL better 💛" if english else "Отчёт отправлен. Спасибо, что помогаешь сделать SHEL лучше 💛"
    if failed:
        text += (f"\nFiles not attached: {failed}." if english else f"\nНе удалось приложить файлов: {failed}. Отправь их в чат с ботом.")
    bot_app.add_message(uid, "assistant", text, "report_sent.gif")
    return {"text": text, "gif": "report_sent.gif"}


# ---------------------------------------------------------------- Кабинет персонала
# Вход по аккаунту Telegram: подпись initData проверяется на сервере,
# права берутся из ADMIN_IDS и таблицы staff — те же, что и у команд бота.

class DutyInput(BaseModel):
    online: bool


class ReplyInput(BaseModel):
    text: str = Field(min_length=1, max_length=4000)


def profile(user: dict) -> dict:
    uid = user["id"]
    admin = bot_app.is_admin(uid)
    if admin:
        execute("INSERT OR IGNORE INTO staff (user_id, display_name, approved, online) VALUES (?, ?, 1, 0)",
                (uid, full_name(user)))
    row = bot_app.staff_row(uid)
    return {"id": uid, "name": full_name(user), "role": "admin" if admin else "operator" if row else "user",
            "online": bool(row and row["online"])}


async def staff_user(user: dict = Depends(telegram_user)) -> dict:
    info = profile(user)
    if info["role"] == "user":
        raise HTTPException(status_code=403, detail="Только для персонала SHEL.")
    return {**user, **info}


async def duty_user(staff: dict = Depends(staff_user)) -> dict:
    if not staff["online"]:
        raise HTTPException(status_code=409, detail="Сначала начни дежурство.")
    return staff


async def admin_user(user: dict = Depends(telegram_user)) -> dict:
    if not bot_app.is_admin(user["id"]):
        raise HTTPException(status_code=403, detail="Только для администраторов.")
    return user


@app.get("/api/me")
async def me(user: dict = Depends(telegram_user)) -> dict:
    bot_app.mark_user_seen(user["id"], full_name(user))
    return profile(user)


@app.post("/api/staff/login")
async def staff_login(staff: dict = Depends(staff_user)) -> dict:
    return {key: staff[key] for key in ("id", "name", "role", "online")}


@app.post("/api/staff/duty")
async def staff_duty(payload: DutyInput, staff: dict = Depends(staff_user)) -> dict:
    execute("UPDATE staff SET online = ? WHERE user_id = ?", (int(payload.online), staff["id"]))
    return {"online": payload.online}


@app.get("/api/staff/tickets")
async def staff_tickets(staff: dict = Depends(staff_user)) -> dict:
    rows = query("""
        SELECT t.user_id, t.assigned_to, t.updated_at, u.name,
               s.display_name AS assigned_name, s.online AS assigned_online,
               (SELECT content FROM messages m WHERE m.user_id = t.user_id ORDER BY id DESC LIMIT 1) AS last_text,
               (SELECT role FROM messages m WHERE m.user_id = t.user_id ORDER BY id DESC LIMIT 1) AS last_role
        FROM tickets t
        LEFT JOIN users u ON u.user_id = t.user_id
        LEFT JOIN staff s ON s.user_id = t.assigned_to
        WHERE t.status = 'open'
        ORDER BY t.updated_at DESC LIMIT 200""")
    for row in rows:
        row["mine"] = row["assigned_to"] == staff["id"]
        # Как и команды /history в боте: переписку видно только на дежурстве
        if not staff["online"]:
            row["last_text"] = None
    return {"tickets": rows, "online": staff["online"]}


def open_ticket_or_404(user_id: int):
    ticket = bot_app.ticket_row(user_id)
    if not ticket or ticket["status"] != "open":
        raise HTTPException(status_code=404, detail="Открытое обращение не найдено.")
    return ticket


def ensure_free(ticket, staff_id: int) -> None:
    assigned = ticket["assigned_to"]
    if assigned and assigned != staff_id:
        other = bot_app.staff_row(assigned)
        if other and other["online"]:
            raise HTTPException(status_code=409, detail="Это обращение уже взял другой оператор.")


@app.get("/api/staff/tickets/{user_id}/messages")
async def staff_history(user_id: int, after_id: int = 0, staff: dict = Depends(duty_user)) -> dict:
    rows = query(
        "SELECT * FROM (SELECT id, role, content, created_at, gif, sender FROM messages "
        "WHERE user_id = ? AND id > ? ORDER BY id DESC LIMIT 100) ORDER BY id",
        (user_id, after_id),
    )
    ticket = bot_app.ticket_row(user_id)
    assigned = ticket["assigned_to"] if ticket else None
    return {"messages": rows, "open": bool(ticket and ticket["status"] == "open"), "mine": assigned == staff["id"]}


@app.post("/api/staff/tickets/{user_id}/take")
async def staff_take(user_id: int, staff: dict = Depends(duty_user)) -> dict:
    ensure_free(open_ticket_or_404(user_id), staff["id"])
    bot_app.assign_ticket(user_id, staff["id"])
    text = "Оператор SHEL подключился к твоему обращению 😇"
    bot_app.add_message(user_id, "assistant", text, "operator_joined.gif", sender="operator")
    await notify(user_id, text, "operator_joined.gif")
    return {"ok": True}


@app.post("/api/staff/tickets/{user_id}/reply")
async def staff_reply(user_id: int, payload: ReplyInput, staff: dict = Depends(duty_user)) -> dict:
    answer = payload.text.strip()
    if not answer:
        raise HTTPException(status_code=400, detail="Пустой ответ.")
    ensure_free(open_ticket_or_404(user_id), staff["id"])
    bot_app.assign_ticket(user_id, staff["id"])
    bot_app.add_message(user_id, "assistant", answer, sender="operator")
    # Ответ уже виден в приложении; в чат Telegram дублируем, как делал бот
    return {"delivered": await notify(user_id, answer)}


@app.post("/api/staff/tickets/{user_id}/close")
async def staff_close(user_id: int, staff: dict = Depends(staff_user)) -> dict:
    cur = execute("UPDATE tickets SET status = 'closed', assigned_to = NULL, updated_at = CURRENT_TIMESTAMP "
                  "WHERE user_id = ? AND status = 'open'", (user_id,))
    if not cur.rowcount:
        raise HTTPException(status_code=404, detail="Открытое обращение не найдено.")
    text = "Оператор завершил обращение. Если нужна помощь, напиши снова — мы рядом 💛"
    bot_app.add_message(user_id, "assistant", text, "ticket_closed.gif", sender="operator")
    await notify(user_id, text, "ticket_closed.gif")
    return {"ok": True}


def require_report_access(staff: dict) -> None:
    if staff["role"] != "admin" and not staff["online"]:
        raise HTTPException(status_code=409, detail="Сначала начни дежурство.")


@app.get("/api/staff/bugs")
async def staff_bugs(staff: dict = Depends(staff_user)) -> dict:
    require_report_access(staff)
    bugs = query("SELECT id, user_id, display_name, problem, step, created_at FROM bug_reports ORDER BY id DESC LIMIT 50")
    for bug in bugs:
        bug["attachments"] = query("SELECT id, media_type FROM bug_attachments WHERE report_id = ? ORDER BY id", (bug["id"],))
    return {"bugs": bugs}


@app.get("/api/staff/attachments/{attachment_id}")
async def staff_attachment(attachment_id: int, staff: dict = Depends(staff_user)) -> Response:
    require_report_access(staff)
    rows = query("SELECT file_id, media_type FROM bug_attachments WHERE id = ?", (attachment_id,))
    if not rows:
        raise HTTPException(status_code=404, detail="Вложение не найдено.")
    try:
        telegram_file = await app.state.bot.get_file(rows[0]["file_id"])
        data = bytes(await telegram_file.download_as_bytearray())
    except Exception as exc:
        logger.warning("Could not download attachment %s (%s)", attachment_id, type(exc).__name__)
        raise HTTPException(status_code=502, detail="Telegram не отдал файл.")
    suffix = Path(telegram_file.file_path or "").suffix.lower()
    media = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp",
             ".gif": "image/gif", ".mp4": "video/mp4", ".mov": "video/quicktime"}.get(suffix, "application/octet-stream")
    return Response(data, media_type=media, headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=600"})


@app.get("/api/admin/applications")
async def admin_applications(user: dict = Depends(admin_user)) -> dict:
    return {"applications": query(
        "SELECT id, user_id, display_name, intro, motivation, schedule, created_at FROM applications "
        "WHERE status = 'pending' ORDER BY id")}


@app.post("/api/admin/applications/{application_id}/{decision}")
async def admin_decide(application_id: int, decision: str, user: dict = Depends(admin_user)) -> dict:
    if decision not in {"approve", "reject"}:
        raise HTTPException(status_code=404, detail="Действие не найдено.")
    conn = bot_app.connect_db()
    try:
        row = conn.execute("SELECT user_id, display_name FROM applications WHERE id = ? AND status = 'pending'",
                           (application_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Заявка уже рассмотрена или не найдена.")
        if decision == "approve":
            conn.execute("INSERT INTO staff (user_id, display_name, approved, online) VALUES (?, ?, 1, 0) "
                         "ON CONFLICT(user_id) DO UPDATE SET display_name = excluded.display_name, approved = 1, online = 0",
                         (row["user_id"], row["display_name"]))
        conn.execute("UPDATE applications SET status = ? WHERE id = ?",
                     ("approved" if decision == "approve" else "rejected", application_id))
        conn.commit()
    finally:
        conn.close()
    if decision == "approve":
        text, gif = "Твою заявку одобрили. Открой приложение SHEL → «Вход для персонала».", "accepted.gif"
    else:
        text, gif = "Спасибо за интерес к команде SHEL 💛", "declined.gif"
    bot_app.add_message(row["user_id"], "assistant", text, gif)
    await notify(row["user_id"], text, gif)
    return {"ok": True}


# Frontend assets are optional; the Mini App serves its inline bundle from index.html.
