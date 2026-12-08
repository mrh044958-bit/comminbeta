import os
import logging
import sqlite3
import asyncio
from datetime import datetime, timezone
from html import escape

from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
DB_PATH = os.getenv("DATABASE_PATH", "bugs.db")

if not BOT_TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN. Проверьте файл .env")
if not ADMIN_ID:
    raise RuntimeError("Не задан ADMIN_ID. Укажите свой числовой Telegram ID в .env")

os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
log = logging.getLogger("bugbot")

def connect():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    """Create current tables and migrate databases created by earlier bot versions."""
    with connect() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL, username TEXT, full_name TEXT,
            report_text TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'new',
            created_at TEXT NOT NULL
        )""")

        c.execute("""CREATE TABLE IF NOT EXISTS attachments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            report_id INTEGER NOT NULL, file_id TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'photo'
        )""")

        # Earlier versions called this column message_type. Keep old history intact.
        c.execute("""CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL, report_id INTEGER,
            sender TEXT NOT NULL, kind TEXT,
            body TEXT, file_id TEXT, created_at TEXT NOT NULL
        )""")
        message_columns = {row["name"] for row in c.execute("PRAGMA table_info(messages)").fetchall()}
        if "kind" not in message_columns:
            c.execute("ALTER TABLE messages ADD COLUMN kind TEXT")
            message_columns.add("kind")
        if "message_type" in message_columns:
            c.execute("UPDATE messages SET kind = message_type WHERE kind IS NULL")

        c.execute("""CREATE TABLE IF NOT EXISTS admin_prompts (
            prompt_message_id INTEGER PRIMARY KEY,
            report_id INTEGER NOT NULL, user_id INTEGER NOT NULL
        )""")

        # Migrate photo references saved by the first version.
        old_photo_table = c.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='report_photos'"
        ).fetchone()
        if old_photo_table:
            c.execute("""INSERT INTO attachments (report_id, file_id, kind)
                         SELECT rp.report_id, rp.file_id, 'photo'
                         FROM report_photos rp
                         WHERE NOT EXISTS (
                             SELECT 1 FROM attachments a
                             WHERE a.report_id=rp.report_id AND a.file_id=rp.file_id
                         )""")

        # Preserve links between old clarification messages and reports.
        old_reply_table = c.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='admin_replies'"
        ).fetchone()
        if old_reply_table:
            c.execute("""INSERT OR IGNORE INTO admin_prompts
                         (prompt_message_id, report_id, user_id)
                         SELECT admin_message_id, report_id, user_id FROM admin_replies""")

def log_msg(user_id, report_id, sender, kind, body=None, file_id=None):
    """Write history compatibly with both old (message_type) and new (kind) schemas."""
    with connect() as c:
        columns = {row["name"] for row in c.execute("PRAGMA table_info(messages)").fetchall()}
        names = ["user_id", "report_id", "sender"]
        values = [user_id, report_id, sender]

        # Old databases have message_type NOT NULL; new databases use kind.
        if "message_type" in columns:
            names.append("message_type")
            values.append(kind)
        if "kind" in columns:
            names.append("kind")
            values.append(kind)

        for column, value in (
            ("body", body),
            ("file_id", file_id),
            ("created_at", datetime.now(timezone.utc).isoformat()),
        ):
            if column in columns:
                names.append(column)
                values.append(value)

        placeholders = ", ".join(["?"] * len(names))
        column_sql = ", ".join(names)
        c.execute(
            f"INSERT INTO messages ({column_sql}) VALUES ({placeholders})",
            tuple(values),
        )

class ReportFlow(StatesGroup):
    waiting_text = State()
    collecting = State()

class AdminFlow(StatesGroup):
    waiting_question = State()

bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())

def start_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📝 Как подать заявку", callback_data="how")]
    ])

def draft_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📨 Отправить заявку", callback_data="submit")]
    ])

def admin_kb(report_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❓ Запросить уточнение", callback_data=f"ask:{report_id}")],
        [InlineKeyboardButton(text="✅ Отметить исправленным", callback_data=f"done:{report_id}")]
    ])

@dp.message(Command("start", "star"))
async def start(message: Message, state: FSMContext):
    await state.clear()
    log_msg(message.from_user.id, None, "user", "command", message.text)
    await message.answer(
        "👋 <b>Добро пожаловать в бот баг-репортов!</b>\n\n"
        "Этот бот создан, чтобы вы могли сообщать о найденных ошибках. "
        "Каждая заявка будет передана разработчику, чтобы проблему можно было изучить и исправить.\n\n"
        "Нажмите кнопку ниже, чтобы узнать, как правильно оформить заявку.",
        reply_markup=start_kb()
    )

@dp.callback_query(F.data == "how")
async def how_to(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await state.clear()
    await state.set_state(ReportFlow.waiting_text)
    await callback.message.answer(
        "📋 <b>Как оформить баг-репорт</b>\n\n"
        "Опишите ошибку одним сообщением. По возможности приложите скриншот или видео.\n\n"
        "<b>Образец:</b>\n"
        "<code>1. Где найден баг: ...\n"
        "2. Что произошло: ...\n"
        "3. Как повторить: ...\n"
        "4. Как должно работать: ...\n"
        "5. Устройство/версия: ...</code>\n\n"
        "✍️ Отправьте заполненное описание одним сообщением. Затем можете прикрепить скриншоты отдельными сообщениями. Когда закончите, нажмите «Отправить заявку».",
        reply_markup=draft_kb()
    )

async def create_report(message: Message, state: FSMContext):
    body = (message.text or message.caption or "").strip()
    if len(body) < 5:
        await message.answer("Пожалуйста, опишите баг подробнее (минимум 5 символов).")
        return
    with connect() as c:
        cur = c.execute("""INSERT INTO reports
            (user_id, username, full_name, report_text, created_at)
            VALUES (?, ?, ?, ?, ?)""",
            (message.from_user.id, message.from_user.username, message.from_user.full_name,
             body, datetime.now(timezone.utc).isoformat()))
        report_id = cur.lastrowid
    await state.update_data(report_id=report_id)
    await state.set_state(ReportFlow.collecting)
    log_msg(message.from_user.id, report_id, "user", "text", body)
    await message.answer(
        f"✅ Описание добавлено в заявку <b>#{report_id}</b>.\n\n"
        "Теперь можете отправить скриншоты отдельными сообщениями. "
        "Если хотите добавить ещё текст, отправьте его сообщением. "
        "Когда закончите — нажмите кнопку ниже.",
        reply_markup=draft_kb()
    )

@dp.message(ReportFlow.waiting_text, F.text)
async def receive_first_text(message: Message, state: FSMContext):
    await create_report(message, state)

@dp.message(ReportFlow.waiting_text)
async def waiting_text_other(message: Message):
    await message.answer("Сначала отправьте текстовое описание бага одним сообщением.")

@dp.message(ReportFlow.collecting, F.photo)
async def receive_photo(message: Message, state: FSMContext):
    data = await state.get_data()
    report_id = data.get("report_id")
    if not report_id:
        await state.clear()
        await message.answer("Черновик заявки потерян. Начните заново командой /star.")
        return
    file_id = message.photo[-1].file_id
    with connect() as c:
        c.execute("INSERT INTO attachments (report_id, file_id, kind) VALUES (?, ?, 'photo')",
                  (report_id, file_id))
    log_msg(message.from_user.id, report_id, "user", "photo", file_id=file_id)
    await message.answer("📷 Скриншот добавлен. Можете отправить ещё или завершить заявку.")

@dp.message(ReportFlow.collecting, F.text)
async def append_text(message: Message, state: FSMContext):
    data = await state.get_data()
    report_id = data.get("report_id")
    if not report_id:
        await state.clear()
        await message.answer("Черновик заявки потерян. Начните заново командой /star.")
        return
    body = message.text.strip()
    with connect() as c:
        old = c.execute("SELECT report_text FROM reports WHERE id=?", (report_id,)).fetchone()
        combined = (old["report_text"] + "\n\nДополнение:\n" + body) if old else body
        c.execute("UPDATE reports SET report_text=? WHERE id=?", (combined, report_id))
    log_msg(message.from_user.id, report_id, "user", "text_addition", body)
    await message.answer("✍️ Дополнение добавлено. Можете прислать скриншот или отправить заявку.")

@dp.message(ReportFlow.collecting)
async def collecting_other(message: Message):
    await message.answer("Пришлите текстовое дополнение, скриншот или нажмите «Отправить заявку».")

@dp.callback_query(F.data == "submit")
async def submit(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    report_id = data.get("report_id")
    if not report_id:
        await callback.answer("Сначала отправьте текстовое описание бага.", show_alert=True)
        return
    with connect() as c:
        report = c.execute("SELECT * FROM reports WHERE id=?", (report_id,)).fetchone()
        photos = c.execute("SELECT file_id FROM attachments WHERE report_id=?", (report_id,)).fetchall()
        c.execute("UPDATE reports SET status='new' WHERE id=?", (report_id,))
    if not report:
        await callback.answer("Заявка не найдена. Начните заново: /star", show_alert=True)
        await state.clear()
        return
    username = "@" + report["username"] if report["username"] else "не указан"
    admin_text = (
        f"🐞 <b>Новая заявка #{report_id}</b>\n\n"
        f"<b>Автор:</b> {escape(report['full_name'] or 'Не указано')} ({escape(username)})\n"
        f"<b>ID:</b> <code>{report['user_id']}</code>\n"
        f"<b>Дата:</b> {escape(report['created_at'])}\n"
        f"<b>Скриншотов:</b> {len(photos)}\n\n"
        f"<b>Описание:</b>\n{escape(report['report_text'])}"
    )
    await bot.send_message(ADMIN_ID, admin_text, reply_markup=admin_kb(report_id))
    for photo in photos:
        await bot.send_photo(ADMIN_ID, photo["file_id"], caption=f"Скриншот к заявке #{report_id}")
    log_msg(callback.from_user.id, report_id, "user", "submitted", "Заявка отправлена")
    await callback.message.answer(
        f"🎉 Спасибо за помощь! Заявка <b>#{report_id}</b> передана разработчику.\n\n"
        "Благодаря вашему сообщению мы сможем найти и исправить ошибку. "
        "Если понадобятся подробности, разработчик напишет вам сюда."
    )
    await callback.answer("Заявка отправлена!")
    await state.clear()

@dp.callback_query(F.data.startswith("ask:"))
async def ask_user(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Кнопка доступна только администратору.", show_alert=True)
        return
    report_id = int(callback.data.split(":")[1])
    with connect() as c:
        report = c.execute("SELECT user_id FROM reports WHERE id=?", (report_id,)).fetchone()
    if not report:
        await callback.answer("Заявка не найдена.", show_alert=True)
        return
    await state.set_state(AdminFlow.waiting_question)
    await state.update_data(report_id=report_id, target_user=report["user_id"])
    await callback.message.answer(f"Напишите уточняющий вопрос для автора заявки #{report_id} одним сообщением.")
    await callback.answer()

@dp.message(AdminFlow.waiting_question, F.text)
async def send_question(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    data = await state.get_data()
    report_id, user_id = data["report_id"], data["target_user"]
    question = message.text.strip()
    try:
        sent = await bot.send_message(
            user_id,
            f"🛠 <b>Нужно уточнение по заявке #{report_id}</b>\n\n{escape(question)}\n\n"
            "Ответьте на это сообщение, чтобы дополнить заявку."
        )
        with connect() as c:
            c.execute("INSERT OR REPLACE INTO admin_prompts VALUES (?, ?, ?)",
                      (sent.message_id, report_id, user_id))
        log_msg(user_id, report_id, "admin", "question", question)
        await message.answer("✅ Запрос отправлен пользователю.")
    except Exception as e:
        await message.answer(f"Не удалось отправить сообщение: {escape(str(e))}")
    await state.clear()

@dp.callback_query(F.data.startswith("done:"))
async def mark_done(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Только для администратора.", show_alert=True)
        return
    report_id = int(callback.data.split(":")[1])
    with connect() as c:
        row = c.execute("SELECT user_id FROM reports WHERE id=?", (report_id,)).fetchone()
        c.execute("UPDATE reports SET status='fixed' WHERE id=?", (report_id,))
    if row:
        try:
            await bot.send_message(row["user_id"], f"✅ Заявка #{report_id} отмечена как исправленная. Спасибо за помощь!")
        except Exception:
            log.exception("Не удалось уведомить пользователя об исправлении")
    await callback.answer("Отмечено как исправленное.")
    await callback.message.answer(f"Заявка #{report_id}: статус изменён на «исправлено».")

@dp.message(F.reply_to_message)
async def handle_replies(message: Message):
    with connect() as c:
        row = c.execute("SELECT report_id, user_id FROM admin_prompts WHERE prompt_message_id=?",
                        (message.reply_to_message.message_id,)).fetchone()
    body = (message.text or message.caption or "").strip()
    if message.from_user.id == ADMIN_ID:
        if row:
            try:
                if message.photo:
                    await bot.send_photo(row["user_id"], message.photo[-1].file_id,
                                         caption=body or f"Ответ по заявке #{row['report_id']}")
                elif body:
                    await bot.send_message(row["user_id"],
                        f"💬 <b>Ответ разработчика по заявке #{row['report_id']}</b>\n\n{escape(body)}")
                log_msg(row["user_id"], row["report_id"], "admin", "reply", body)
                await message.answer("Ответ отправлен пользователю.")
            except Exception as e:
                await message.answer(f"Не удалось отправить ответ: {escape(str(e))}")
        return
    if row and row["user_id"] == message.from_user.id:
        if message.photo:
            fid = message.photo[-1].file_id
            await bot.send_photo(ADMIN_ID, fid, caption=f"📩 Дополнение к заявке #{row['report_id']}")
            log_msg(message.from_user.id, row["report_id"], "user", "photo", file_id=fid)
        elif body:
            await bot.send_message(ADMIN_ID,
                f"📩 <b>Уточнение по заявке #{row['report_id']}</b>\n\n"
                f"<b>От:</b> <code>{message.from_user.id}</code>\n{escape(body)}")
        log_msg(message.from_user.id, row["report_id"], "user", "clarification", body)
        await message.answer("Спасибо! Дополнительная информация передана разработчику.")

@dp.message()
async def fallback(message: Message):
    await message.answer("Чтобы отправить баг-репорт, используйте /star.")

async def main():
    init_db()
    log.info("Бот запущен. Не запускайте второй экземпляр с тем же токеном.")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
