from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import sqlite3
from datetime import datetime
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)


BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"
DATA_DIR = Path(os.environ.get("DATA_DIR", str(BASE_DIR))).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_FILE = DATA_DIR / "orivela_orders.sqlite3"


def load_settings() -> tuple[str, int]:
    values: dict[str, str] = {}
    if ENV_FILE.exists():
        for raw_line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    token = os.environ.get("BOT_TOKEN", values.get("BOT_TOKEN", "")).strip()
    admin_raw = os.environ.get("ADMIN_ID", values.get("ADMIN_ID", "")).strip()
    if not token or not admin_raw.isdigit():
        raise RuntimeError(
            "Задайте переменные окружения BOT_TOKEN и ADMIN_ID на хостинге."
        )
    return token, int(admin_raw)


BOT_TOKEN, ADMIN_ID = load_settings()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    handlers=[logging.StreamHandler()],
)
logger = logging.getLogger("orivela")

router = Router()


TARIFFS = {
    "mini": {"name": "MINI", "photos": 5, "price": "390 ₽"},
    "standard": {"name": "STANDARD", "photos": 10, "price": "590 ₽"},
    "premium": {"name": "PREMIUM", "photos": 20, "price": "990 ₽"},
    "individual": {
        "name": "ИНДИВИДУАЛЬНЫЙ",
        "photos": None,
        "price": "после просмотра",
    },
}

STYLES = {
    "canon": "📸 Canon G7X",
    "signature": "✨ ORIVELA Signature",
    "silk": "🤍 ORIVELA Silk",
    "film": "🎞 Film",
    "golden": "🌅 Golden Hour",
    "oldmoney": "🖤 Old Money",
    "business": "💼 Business",
}

STYLE_DESCRIPTIONS = {
    "canon": "Мягкий свет, тёплые оттенки и эффект фотографии на дорогую камеру.",
    "signature": "Естественная фирменная обработка, чистые оттенки и деликатная ретушь.",
    "silk": "Кремовые оттенки, нежный свет и воздушная эстетика.",
    "film": "Плёночное зерно, приглушённые цвета и винтажная атмосфера.",
    "golden": "Тёплый золотистый свет и эффект съёмки во время заката.",
    "oldmoney": "Глубокие спокойные оттенки и сдержанная премиальная эстетика.",
    "business": "Аккуратный деловой портрет для резюме и рабочих профилей.",
}


class OrderFlow(StatesGroup):
    tariff = State()
    style = State()
    photos = State()
    wishes = State()
    confirm = State()


class ContactFlow(StatesGroup):
    message = State()


class AdminFlow(StatesGroup):
    reply = State()


def db_connect() -> sqlite3.Connection:
    connection = sqlite3.connect(DB_FILE)
    connection.row_factory = sqlite3.Row
    return connection


def init_db() -> None:
    with db_connect() as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                full_name TEXT NOT NULL,
                tariff TEXT NOT NULL,
                style TEXT NOT NULL,
                wishes TEXT NOT NULL,
                files_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'new',
                created_at TEXT NOT NULL
            )
            """
        )
        connection.commit()


def save_order(
    *,
    user_id: int,
    username: str | None,
    full_name: str,
    tariff: str,
    style: str,
    wishes: str,
    files: list[dict],
) -> int:
    with db_connect() as connection:
        cursor = connection.execute(
            """
            INSERT INTO orders
                (user_id, username, full_name, tariff, style, wishes, files_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                username,
                full_name,
                tariff,
                style,
                wishes,
                json.dumps(files, ensure_ascii=False),
                datetime.now().isoformat(timespec="seconds"),
            ),
        )
        connection.commit()
        return int(cursor.lastrowid)


def recent_orders(limit: int = 10) -> list[sqlite3.Row]:
    with db_connect() as connection:
        return list(
            connection.execute(
                "SELECT * FROM orders ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        )


def get_order(order_id: int) -> sqlite3.Row | None:
    with db_connect() as connection:
        return connection.execute(
            "SELECT * FROM orders WHERE id = ?", (order_id,)
        ).fetchone()


def finish_order(order_id: int) -> bool:
    with db_connect() as connection:
        cursor = connection.execute(
            "UPDATE orders SET status = 'done' WHERE id = ? AND status != 'done'",
            (order_id,),
        )
        connection.commit()
        return cursor.rowcount > 0


def keyboard(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=text, callback_data=data) for text, data in row]
            for row in rows
        ]
    )


def main_menu() -> InlineKeyboardMarkup:
    return keyboard(
        [
            [("✨ Оформить заказ", "order:start")],
            [("🎨 Выбрать стиль", "menu:styles"), ("💰 Стоимость", "menu:prices")],
            [("❓ Частые вопросы", "menu:faq")],
            [("💬 Связаться с нами", "menu:contact")],
        ]
    )


def back_to_menu() -> InlineKeyboardMarkup:
    return keyboard([[("⬅️ Главное меню", "menu:main")]])


async def replace_message(
    callback: CallbackQuery, text: str, reply_markup: InlineKeyboardMarkup
) -> None:
    try:
        await callback.message.edit_text(text, reply_markup=reply_markup)
    except TelegramBadRequest:
        await callback.message.answer(text, reply_markup=reply_markup)
    await callback.answer()


WELCOME = """
<b>Добро пожаловать в ORIVELA 🤍</b>

Мы создаём эстетичную AI-обработку фотографий в выбранном вами стиле.

Здесь вы сможете:
✨ выбрать стиль обработки
💰 ознакомиться со стоимостью
📸 отправить фотографии
🤍 оформить заказ

Выберите нужный раздел в меню ниже.
""".strip()


@router.message(CommandStart())
async def command_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(WELCOME, reply_markup=main_menu())


@router.message(Command("myid"))
async def command_myid(message: Message) -> None:
    await message.answer(f"Ваш Telegram ID: <code>{message.from_user.id}</code>")


@router.message(Command("cancel"))
async def command_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Действие отменено.", reply_markup=main_menu())


@router.callback_query(F.data == "menu:main")
async def callback_main(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await replace_message(callback, WELCOME, main_menu())


@router.callback_query(F.data == "menu:prices")
async def callback_prices(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    text = """
<b>Стоимость обработки в ORIVELA 🤍</b>

<b>MINI</b>
5 фотографий — 390 ₽

<b>STANDARD</b>
10 фотографий — 590 ₽

<b>PREMIUM</b>
20 фотографий — 990 ₽

Индивидуальный заказ рассчитывается после просмотра фотографий.
""".strip()
    markup = keyboard(
        [
            [("✨ Оформить заказ", "order:start")],
            [("⬅️ Главное меню", "menu:main")],
        ]
    )
    await replace_message(callback, text, markup)


@router.callback_query(F.data == "menu:styles")
async def callback_styles(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    lines = ["<b>СТИЛИ ОБРАБОТКИ ORIVELA 🤍</b>", ""]
    for key, label in STYLES.items():
        lines.append(f"<b>{label}</b>")
        lines.append(STYLE_DESCRIPTIONS[key])
        lines.append("")
    lines.append("Выбрать стиль можно во время оформления заказа.")
    markup = keyboard(
        [
            [("✨ Оформить заказ", "order:start")],
            [("⬅️ Главное меню", "menu:main")],
        ]
    )
    await replace_message(callback, "\n".join(lines), markup)


@router.callback_query(F.data == "menu:faq")
async def callback_faq(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    text = """
<b>ЧАСТЫЕ ВОПРОСЫ ORIVELA 🤍</b>

<b>Сколько занимает обработка?</b>
Обычно 1–3 дня после оплаты и согласования заказа.

<b>Какие форматы принимаются?</b>
JPG, PNG, HEIC и RAW.

<b>Можно ли заказать срочную обработку?</b>
Да, возможность и стоимость уточняются у администратора.

<b>Будет ли изменено лицо или фигура?</b>
Мы сохраняем естественную внешность и выполняем деликатную ретушь.

<b>Будут ли фотографии опубликованы?</b>
Без вашего согласия фотографии не публикуются.
""".strip()
    markup = keyboard(
        [
            [("✨ Оформить заказ", "order:start")],
            [("💬 Задать вопрос", "menu:contact")],
            [("⬅️ Главное меню", "menu:main")],
        ]
    )
    await replace_message(callback, text, markup)


@router.callback_query(F.data == "menu:contact")
async def callback_contact(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(ContactFlow.message)
    text = """
<b>Связаться с ORIVELA 🤍</b>

Напишите свой вопрос следующим сообщением. Администратор увидит его и ответит вам в этом чате.

Не отправляйте данные банковской карты, пароли и другую секретную информацию.
""".strip()
    await replace_message(callback, text, back_to_menu())


@router.message(ContactFlow.message)
async def receive_contact(message: Message, bot: Bot, state: FSMContext) -> None:
    user = message.from_user
    name = html.escape(user.full_name)
    username = f"@{html.escape(user.username)}" if user.username else "не указан"
    context = (
        f"<b>💬 Новый вопрос клиента</b>\n"
        f"Клиент: <a href=\"tg://user?id={user.id}\">{name}</a>\n"
        f"Username: {username}\n"
        f"ID: <code>{user.id}</code>"
    )
    reply_markup = keyboard(
        [[("✍️ Ответить клиенту", f"admin:reply:{user.id}")]]
    )
    try:
        await bot.send_message(ADMIN_ID, context, reply_markup=reply_markup)
        await bot.copy_message(ADMIN_ID, message.chat.id, message.message_id)
        await message.answer(
            "Спасибо 🤍 Сообщение передано администратору.",
            reply_markup=main_menu(),
        )
    except (TelegramBadRequest, TelegramForbiddenError):
        logger.exception("Не удалось передать вопрос администратору")
        await message.answer(
            "Не удалось передать сообщение. Попробуйте немного позже.",
            reply_markup=main_menu(),
        )
    await state.clear()


@router.callback_query(F.data == "order:start")
async def order_start(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(OrderFlow.tariff)
    text = """
<b>ОФОРМЛЕНИЕ ЗАКАЗА 🤍</b>

Шаг 1 из 4 — выберите тариф:

MINI — 5 фото / 390 ₽
STANDARD — 10 фото / 590 ₽
PREMIUM — 20 фото / 990 ₽
ИНДИВИДУАЛЬНЫЙ — цена после просмотра
""".strip()
    markup = keyboard(
        [
            [("MINI — 390 ₽", "tariff:mini")],
            [("STANDARD — 590 ₽", "tariff:standard")],
            [("PREMIUM — 990 ₽", "tariff:premium")],
            [("Индивидуальный заказ", "tariff:individual")],
            [("⬅️ Главное меню", "menu:main")],
        ]
    )
    await replace_message(callback, text, markup)


@router.callback_query(F.data.startswith("tariff:"))
async def choose_tariff(callback: CallbackQuery, state: FSMContext) -> None:
    tariff_key = callback.data.split(":", 1)[1]
    if tariff_key not in TARIFFS:
        await callback.answer("Неизвестный тариф", show_alert=True)
        return
    await state.update_data(tariff=tariff_key, files=[])
    await state.set_state(OrderFlow.style)
    markup = keyboard(
        [
            [("📸 Canon G7X", "style:canon")],
            [("✨ ORIVELA Signature", "style:signature")],
            [("🤍 ORIVELA Silk", "style:silk")],
            [("🎞 Film", "style:film"), ("🌅 Golden Hour", "style:golden")],
            [("🖤 Old Money", "style:oldmoney"), ("💼 Business", "style:business")],
            [("⬅️ Назад к тарифам", "order:start")],
        ]
    )
    await replace_message(
        callback,
        "<b>Шаг 2 из 4 — выберите стиль обработки 🤍</b>\n\n"
        "Если вы сомневаетесь, администратор поможет после просмотра фотографий.",
        markup,
    )


@router.callback_query(F.data.startswith("style:"))
async def choose_style(callback: CallbackQuery, state: FSMContext) -> None:
    style_key = callback.data.split(":", 1)[1]
    if style_key not in STYLES:
        await callback.answer("Неизвестный стиль", show_alert=True)
        return
    data = await state.get_data()
    if "tariff" not in data:
        await callback.answer("Сначала выберите тариф.", show_alert=True)
        return
    await state.update_data(style=style_key, files=[])
    await state.set_state(OrderFlow.photos)
    markup = keyboard(
        [
            [("✅ Фотографии отправлены", "order:photos_done")],
            [("⬅️ Назад к стилям", f"tariff:{data['tariff']}")],
        ]
    )
    text = """
<b>Шаг 3 из 4 — отправьте фотографии 📸</b>

Пришлите оригиналы прямо в этот чат — по одной или несколькими сообщениями.

• отправляйте фото в хорошем качестве;
• лучше присылать оригиналы, а не скриншоты;
• количество должно соответствовать тарифу;
• после загрузки нажмите «Фотографии отправлены».

Принимаются фото и файлы JPG, PNG, HEIC, RAW.
""".strip()
    await replace_message(callback, text, markup)


@router.message(OrderFlow.photos, F.photo)
async def receive_photo(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    files = list(data.get("files", []))
    if len(files) >= 30:
        await message.answer("Можно отправить не более 30 файлов в одном заказе.")
        return
    files.append({"type": "photo", "file_id": message.photo[-1].file_id})
    await state.update_data(files=files)
    await message.answer(f"Фото добавлено. Сейчас загружено: <b>{len(files)}</b>.")


@router.message(OrderFlow.photos, F.document)
async def receive_document(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    files = list(data.get("files", []))
    if len(files) >= 30:
        await message.answer("Можно отправить не более 30 файлов в одном заказе.")
        return
    document = message.document
    files.append(
        {
            "type": "document",
            "file_id": document.file_id,
            "file_name": document.file_name or "photo_file",
        }
    )
    await state.update_data(files=files)
    await message.answer(f"Файл добавлен. Сейчас загружено: <b>{len(files)}</b>.")


@router.message(OrderFlow.photos)
async def wrong_photo_content(message: Message) -> None:
    await message.answer(
        "На этом шаге отправьте фотографию или файл. "
        "Когда закончите, нажмите кнопку «Фотографии отправлены»."
    )


async def show_wishes(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(OrderFlow.wishes)
    text = """
<b>Шаг 4 из 4 — расскажите о пожеланиях ✨</b>

Напишите одним сообщением:
• какой результат хотите получить;
• какие цвета и настроение нравятся;
• нужна ли деликатная ретушь;
• есть ли пожелания к свету, фону или деталям;
• нужен ли заказ срочно.

Если пожеланий нет, нажмите кнопку ниже.
""".strip()
    markup = keyboard(
        [
            [("Без пожеланий", "order:no_wishes")],
            [("⬅️ Назад к фотографиям", "order:back_photos")],
        ]
    )
    await replace_message(callback, text, markup)


@router.callback_query(F.data == "order:photos_done")
async def photos_done(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    files = data.get("files", [])
    if not files:
        await callback.answer("Сначала отправьте хотя бы одну фотографию.", show_alert=True)
        return
    tariff = TARIFFS[data["tariff"]]
    expected = tariff["photos"]
    if expected is not None and len(files) != expected:
        markup = keyboard(
            [
                [("Продолжить с этим количеством", "order:photos_continue")],
                [("Добавить фотографии", "order:back_photos")],
            ]
        )
        await replace_message(
            callback,
            f"По тарифу <b>{tariff['name']}</b> нужно {expected} фото, "
            f"а сейчас загружено {len(files)}.\n\n"
            "Можно добавить фотографии или продолжить — администратор уточнит детали.",
            markup,
        )
        return
    await show_wishes(callback, state)


@router.callback_query(F.data == "order:photos_continue")
async def photos_continue(callback: CallbackQuery, state: FSMContext) -> None:
    await show_wishes(callback, state)


@router.callback_query(F.data == "order:back_photos")
async def back_to_photos(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    await state.set_state(OrderFlow.photos)
    count = len(data.get("files", []))
    markup = keyboard(
        [
            [("✅ Фотографии отправлены", "order:photos_done")],
            [("Начать загрузку заново", "order:clear_photos")],
        ]
    )
    await replace_message(
        callback,
        f"Продолжайте отправлять фотографии.\n\nСейчас загружено: <b>{count}</b>.",
        markup,
    )


@router.callback_query(F.data == "order:clear_photos")
async def clear_photos(callback: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(files=[])
    await state.set_state(OrderFlow.photos)
    markup = keyboard([[("✅ Фотографии отправлены", "order:photos_done")]])
    await replace_message(
        callback,
        "Список очищен. Теперь отправьте фотографии заново.",
        markup,
    )


async def show_confirmation(
    target: Message | CallbackQuery, state: FSMContext, wishes: str
) -> None:
    await state.update_data(wishes=wishes)
    await state.set_state(OrderFlow.confirm)
    data = await state.get_data()
    tariff = TARIFFS[data["tariff"]]
    style = STYLES[data["style"]]
    files_count = len(data.get("files", []))
    safe_wishes = html.escape(wishes)
    text = (
        "<b>Проверьте заказ 🤍</b>\n\n"
        f"Тариф: <b>{tariff['name']}</b> — {tariff['price']}\n"
        f"Стиль: <b>{style}</b>\n"
        f"Фотографий: <b>{files_count}</b>\n"
        f"Пожелания: {safe_wishes}\n\n"
        "После подтверждения администратор проверит фотографии "
        "и отправит реквизиты для оплаты."
    )
    markup = keyboard(
        [
            [("✅ Подтвердить заказ", "order:confirm")],
            [("⬅️ Изменить пожелания", "order:edit_wishes")],
            [("❌ Отменить", "menu:main")],
        ]
    )
    if isinstance(target, CallbackQuery):
        await replace_message(target, text, markup)
    else:
        await target.answer(text, reply_markup=markup)


@router.message(OrderFlow.wishes, F.text)
async def receive_wishes(message: Message, state: FSMContext) -> None:
    await show_confirmation(message, state, message.text.strip())


@router.message(OrderFlow.wishes)
async def wrong_wishes_content(message: Message) -> None:
    await message.answer("Пожалуйста, напишите пожелания текстом или нажмите «Без пожеланий».")


@router.callback_query(F.data == "order:no_wishes")
async def no_wishes(callback: CallbackQuery, state: FSMContext) -> None:
    await show_confirmation(callback, state, "Без особых пожеланий")


@router.callback_query(F.data == "order:edit_wishes")
async def edit_wishes(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(OrderFlow.wishes)
    await replace_message(
        callback,
        "Напишите новые пожелания одним сообщением.",
        keyboard([[("Без пожеланий", "order:no_wishes")]]),
    )


@router.callback_query(F.data == "order:confirm")
async def confirm_order(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    if data.get("submitting"):
        await callback.answer("Заказ уже отправляется.", show_alert=True)
        return
    required = {"tariff", "style", "files", "wishes"}
    if not required.issubset(data):
        await callback.answer("Данные заказа потеряны. Начните оформление заново.", show_alert=True)
        await state.clear()
        return
    await state.update_data(submitting=True)
    await callback.answer("Отправляю заказ…")

    user = callback.from_user
    tariff = TARIFFS[data["tariff"]]
    style = STYLES[data["style"]]
    files: list[dict] = data["files"]
    order_id = save_order(
        user_id=user.id,
        username=user.username,
        full_name=user.full_name,
        tariff=data["tariff"],
        style=data["style"],
        wishes=data["wishes"],
        files=files,
    )

    safe_name = html.escape(user.full_name)
    username = f"@{html.escape(user.username)}" if user.username else "не указан"
    admin_text = (
        f"<b>🤍 НОВЫЙ ЗАКАЗ ORIVELA №{order_id}</b>\n\n"
        f"Клиент: <a href=\"tg://user?id={user.id}\">{safe_name}</a>\n"
        f"Username: {username}\n"
        f"ID: <code>{user.id}</code>\n\n"
        f"Тариф: <b>{tariff['name']}</b> — {tariff['price']}\n"
        f"Стиль: <b>{style}</b>\n"
        f"Файлов: <b>{len(files)}</b>\n"
        f"Пожелания: {html.escape(data['wishes'])}"
    )
    admin_markup = keyboard(
        [
            [("✍️ Ответить клиенту", f"admin:reply:{user.id}")],
            [("✅ Заказ выполнен", f"admin:done:{order_id}")],
        ]
    )

    delivered = True
    try:
        await bot.send_message(ADMIN_ID, admin_text, reply_markup=admin_markup)
        for index, item in enumerate(files, start=1):
            caption = f"Заказ №{order_id} • файл {index}/{len(files)}"
            if item["type"] == "photo":
                await bot.send_photo(ADMIN_ID, item["file_id"], caption=caption)
            else:
                await bot.send_document(ADMIN_ID, item["file_id"], caption=caption)
            await asyncio.sleep(0.05)
    except (TelegramBadRequest, TelegramForbiddenError):
        delivered = False
        logger.exception("Не удалось доставить заказ №%s администратору", order_id)

    await state.clear()
    if delivered:
        text = (
            f"<b>Ваш заказ №{order_id} принят 🤍</b>\n\n"
            "Администратор проверит фотографии и свяжется с вами "
            "для подтверждения стоимости и оплаты.\n\n"
            "Обычный срок обработки — 1–3 дня после оплаты и согласования."
        )
    else:
        text = (
            f"Заказ №{order_id} сохранён, но уведомление администратору "
            "не доставлено. Пожалуйста, откройте «Связаться с нами» и повторите позже."
        )
    try:
        await callback.message.edit_text(text, reply_markup=main_menu())
    except TelegramBadRequest:
        await callback.message.answer(text, reply_markup=main_menu())


@router.callback_query(F.data.startswith("admin:reply:"))
async def admin_reply_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Эта кнопка доступна только администратору.", show_alert=True)
        return
    user_id = int(callback.data.rsplit(":", 1)[1])
    await state.set_state(AdminFlow.reply)
    await state.update_data(reply_user_id=user_id)
    await callback.message.answer(
        f"Напишите ответ клиенту <code>{user_id}</code> следующим сообщением. "
        "Можно отправить текст, фото или файл.\n\nДля отмены: /cancel"
    )
    await callback.answer()


@router.message(AdminFlow.reply)
async def admin_send_reply(message: Message, state: FSMContext, bot: Bot) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    data = await state.get_data()
    user_id = int(data["reply_user_id"])
    try:
        await bot.send_message(user_id, "<b>Ответ администратора ORIVELA 🤍</b>")
        await bot.copy_message(user_id, message.chat.id, message.message_id)
        await message.answer("Ответ отправлен клиенту.")
    except (TelegramBadRequest, TelegramForbiddenError):
        await message.answer("Не удалось отправить ответ: клиент заблокировал бота.")
    await state.clear()


@router.callback_query(F.data.startswith("admin:done:"))
async def admin_done(callback: CallbackQuery, bot: Bot) -> None:
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Эта кнопка доступна только администратору.", show_alert=True)
        return
    order_id = int(callback.data.rsplit(":", 1)[1])
    order = get_order(order_id)
    if order is None:
        await callback.answer("Заказ не найден.", show_alert=True)
        return
    changed = finish_order(order_id)
    if not changed:
        await callback.answer("Этот заказ уже отмечен выполненным.", show_alert=True)
        return
    try:
        await bot.send_message(
            int(order["user_id"]),
            f"<b>Заказ №{order_id} готов 🤍</b>\n\n"
            "Администратор ORIVELA скоро отправит результат в этот чат.",
        )
    except (TelegramBadRequest, TelegramForbiddenError):
        logger.warning("Не удалось уведомить клиента о готовности заказа №%s", order_id)
    await callback.answer("Заказ отмечен выполненным.")
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass


@router.message(Command("orders"))
async def admin_orders(message: Message) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    orders = recent_orders()
    if not orders:
        await message.answer("Заказов пока нет.")
        return
    lines = ["<b>Последние заказы ORIVELA</b>", ""]
    for order in orders:
        status = "✅ готов" if order["status"] == "done" else "🆕 новый"
        tariff = TARIFFS.get(order["tariff"], {"name": order["tariff"]})
        lines.append(
            f"№{order['id']} • {status} • {html.escape(order['full_name'])} "
            f"• {tariff['name']} • {order['created_at'].replace('T', ' ')}"
        )
    await message.answer("\n".join(lines))


@router.message()
async def fallback(message: Message) -> None:
    await message.answer(
        "Выберите нужный раздел в меню или отправьте /start.",
        reply_markup=main_menu(),
    )


async def on_startup(bot: Bot) -> None:
    init_db()
    await bot.set_my_commands(
        [
            BotCommand(command="start", description="Главное меню"),
            BotCommand(command="cancel", description="Отменить действие"),
            BotCommand(command="myid", description="Показать мой Telegram ID"),
        ]
    )
    info = await bot.get_me()
    logger.info("ORIVELA bot started: @%s", info.username)
    try:
        await bot.send_message(
            ADMIN_ID,
            "ORIVELA-бот запущен и готов принимать заказы 🤍\n\n"
            "Команда /orders покажет последние заказы.",
        )
    except (TelegramBadRequest, TelegramForbiddenError):
        logger.warning("Не удалось отправить сообщение администратору при запуске")


async def main() -> None:
    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dispatcher = Dispatcher()
    dispatcher.include_router(router)
    dispatcher.startup.register(on_startup)
    await bot.delete_webhook(drop_pending_updates=True)
    await dispatcher.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Бот остановлен.")
