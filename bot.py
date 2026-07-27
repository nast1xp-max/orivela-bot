from __future__ import annotations

import asyncio
import contextlib
import html
import json
import logging
import mimetypes
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
)
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
)

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"


def load_env_file() -> dict[str, str]:
    values: dict[str, str] = {}
    if ENV_FILE.exists():
        for raw_line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    return values


ENV_VALUES = load_env_file()


def setting_value(name: str, default: str = "") -> str:
    return os.environ.get(name, ENV_VALUES.get(name, default)).strip()


DATA_DIR = Path(setting_value("DATA_DIR", str(BASE_DIR))).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_FILE = DATA_DIR / "orivela_orders.sqlite3"


def integer_setting(
    name: str,
    default: int,
    *,
    minimum: int,
    maximum: int,
) -> int:
    raw_value = setting_value(name, str(default))
    try:
        value = int(raw_value)
    except ValueError as exc:
        raise RuntimeError(f"Переменная {name} должна быть целым числом.") from exc
    if not minimum <= value <= maximum:
        raise RuntimeError(f"Переменная {name} должна быть от {minimum} до {maximum}.")
    return value


def load_settings() -> tuple[str, int]:
    token = setting_value("BOT_TOKEN")
    admin_raw = setting_value("ADMIN_ID")
    if not token or not admin_raw.isdigit():
        raise RuntimeError(
            "Задайте переменные BOT_TOKEN и ADMIN_ID на хостинге."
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
admin_upload_lock = asyncio.Lock()

SUPPORTED_IMAGE_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".heic",
    ".heif",
    ".tif",
    ".tiff",
    ".dng",
    ".cr2",
    ".cr3",
    ".nef",
    ".arw",
    ".rw2",
    ".orf",
    ".raf",
}


def is_supported_document(file_name: str | None, mime_type: str | None) -> bool:
    suffix = Path(file_name or "").suffix.lower()
    if suffix not in SUPPORTED_IMAGE_EXTENSIONS:
        return False
    guessed_type = mimetypes.guess_type(file_name or "")[0]
    return bool(
        (mime_type or "").startswith("image/")
        or (guessed_type or "").startswith("image/")
        or mime_type in {None, "", "application/octet-stream"}
    )


def safe_error_message(error: Exception) -> str:
    text = " ".join(str(error).split())
    return (text or error.__class__.__name__)[:500]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def stars_setting(name: str, default: int) -> int:
    return integer_setting(name, default, minimum=5, maximum=100_000)


TARIFFS = {
    "one_photo": {
        "name": "1 ФОТО",
        "photos": 1,
        "stars": stars_setting("ONE_PHOTO_STARS", 5),
    },
    "five_photos": {
        "name": "5 ФОТО",
        "photos": 5,
        "stars": stars_setting("FIVE_PHOTOS_STARS", 25),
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
    "canon": "Яркий глянцевый кадр со вспышкой, чистыми оттенками и сочными цветами.",
    "signature": "Мягкий журнальный свет, кремово-шоколадные оттенки и благородная глубина.",
    "silk": "Молочные оттенки, мягкий рассеянный свет и воздушная эстетика.",
    "film": "Плёночное зерно, приглушённые цвета и винтажная атмосфера.",
    "golden": "Медово-золотистый закатный свет и мягкое сияние кожи.",
    "oldmoney": "Бежево-коричневые оттенки, благородные тени и тихая роскошь.",
    "business": "Чистый свет, нейтральные оттенки и профессиональный контраст.",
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
    results = State()


TERMS_TEXT = """
<b>Условия оплаты ORIVELA 🤍</b>

1. ORIVELA оказывает цифровую услугу художественной обработки фотографий в выбранном стиле.
2. Итоговая сумма в Telegram Stars показывается до оплаты. Стоимость Stars в обычной валюте зависит от региона, устройства и способа их покупки.
3. После оплаты фотографии передаются администратору ORIVELA. Для выполнения выбранной обработки администратор может использовать сервисы обработки изображений, включая ChatGPT/OpenAI, исключительно для выполнения заказа.
4. Обработка запускается администратором вручную. Готовые фотографии отправляются клиенту через этого бота после проверки.
5. Срок зависит от количества фотографий, очереди заказов и времени ручной обработки.
6. Клиент подтверждает, что вправе передавать присланные фотографии для обработки. Без отдельного согласия фотографии не публикуются.
7. После успешной выдачи бот удаляет из своей базы ссылки на исходники и готовые фотографии заказа.
8. Вопросы по оплате и запросы на возврат рассматриваются через /paysupport с учётом стадии выполнения заказа и применимых правил.

Telegram не отвечает за разрешение споров по покупкам у бота — по таким вопросам обращайтесь непосредственно в поддержку ORIVELA.

Нажимая «Принимаю условия», вы подтверждаете согласие с этими условиями и просите начать выполнение услуги после оплаты.
""".strip()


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
                payment_status TEXT NOT NULL DEFAULT 'pending',
                stars_amount INTEGER,
                terms_accepted_at TEXT,
                telegram_payment_charge_id TEXT,
                paid_at TEXT,
                result_files_json TEXT NOT NULL DEFAULT '[]',
                processing_attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                processing_started_at TEXT,
                processed_at TEXT,
                approved_at TEXT,
                delivered_at TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        existing_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(orders)").fetchall()
        }
        migrations = {
            "payment_status": "TEXT NOT NULL DEFAULT 'pending'",
            "stars_amount": "INTEGER",
            "terms_accepted_at": "TEXT",
            "telegram_payment_charge_id": "TEXT",
            "paid_at": "TEXT",
            "result_files_json": "TEXT NOT NULL DEFAULT '[]'",
            "processing_attempts": "INTEGER NOT NULL DEFAULT 0",
            "last_error": "TEXT",
            "processing_started_at": "TEXT",
            "processed_at": "TEXT",
            "approved_at": "TEXT",
            "delivered_at": "TEXT",
        }
        for column_name, definition in migrations.items():
            if column_name not in existing_columns:
                connection.execute(
                    f"ALTER TABLE orders ADD COLUMN {column_name} {definition}"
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
    stars_amount: int | None,
) -> int:
    with db_connect() as connection:
        cursor = connection.execute(
            """
            INSERT INTO orders
                (
                    user_id, username, full_name, tariff, style, wishes,
                    files_json, stars_amount, created_at
                )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                username,
                full_name,
                tariff,
                style,
                wishes,
                json.dumps(files, ensure_ascii=False),
                stars_amount,
                now_iso(),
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


def accept_order_terms(order_id: int, user_id: int) -> bool:
    with db_connect() as connection:
        cursor = connection.execute(
            """
            UPDATE orders
            SET terms_accepted_at = COALESCE(terms_accepted_at, ?)
            WHERE id = ? AND user_id = ? AND payment_status != 'paid'
            """,
            (now_iso(), order_id, user_id),
        )
        connection.commit()
        return cursor.rowcount > 0


def mark_order_paid(
    *,
    order_id: int,
    user_id: int,
    telegram_payment_charge_id: str,
) -> bool:
    with db_connect() as connection:
        cursor = connection.execute(
            """
            UPDATE orders
            SET
                payment_status = 'paid',
                status = 'awaiting_result',
                telegram_payment_charge_id = ?,
                paid_at = ?
            WHERE id = ? AND user_id = ? AND payment_status != 'paid'
            """,
            (
                telegram_payment_charge_id,
                now_iso(),
                order_id,
                user_id,
            ),
        )
        connection.commit()
        return cursor.rowcount > 0


def migrate_legacy_order_statuses() -> int:
    with db_connect() as connection:
        connection.execute(
            """
            UPDATE orders
            SET
                status = CASE
                    WHEN status IN ('review', 'approved', 'delivering')
                         AND result_files_json != '[]'
                    THEN 'ready'
                    ELSE 'awaiting_result'
                END,
                last_error = NULL
            WHERE payment_status = 'paid'
              AND status IN (
                  'new', 'queued', 'processing', 'review',
                  'approved', 'delivering', 'failed'
              )
            """
        )
        row = connection.execute(
            """
            SELECT COUNT(*) AS count
            FROM orders
            WHERE payment_status = 'paid'
              AND status IN ('awaiting_result', 'ready')
            """
        ).fetchone()
        connection.commit()
        return int(row["count"])


def save_uploaded_results(order_id: int, results: list[dict]) -> bool:
    order = get_order(order_id)
    if order is None or len(results) != expected_result_count(order):
        return False
    with db_connect() as connection:
        cursor = connection.execute(
            """
            UPDATE orders
            SET
                status = 'ready',
                result_files_json = ?,
                processing_attempts = processing_attempts + 1,
                processed_at = ?,
                approved_at = ?,
                delivered_at = NULL,
                last_error = NULL
            WHERE id = ?
              AND payment_status = 'paid'
              AND status IN ('awaiting_result', 'ready')
            """,
            (
                json.dumps(results, ensure_ascii=False),
                now_iso(),
                now_iso(),
                order_id,
            ),
        )
        connection.commit()
        return cursor.rowcount > 0


def begin_order_delivery(order_id: int) -> bool:
    with db_connect() as connection:
        cursor = connection.execute(
            """
            UPDATE orders
            SET status = 'delivering', last_error = NULL
            WHERE id = ? AND payment_status = 'paid' AND status = 'ready'
            """,
            (order_id,),
        )
        connection.commit()
        return cursor.rowcount > 0


def restore_ready_order(order_id: int, error_message: str) -> None:
    with db_connect() as connection:
        connection.execute(
            """
            UPDATE orders
            SET status = 'ready', last_error = ?
            WHERE id = ? AND status = 'delivering'
            """,
            (error_message, order_id),
        )
        connection.commit()


def complete_order(order_id: int) -> bool:
    with db_connect() as connection:
        cursor = connection.execute(
            """
            UPDATE orders
            SET
                status = 'done',
                delivered_at = ?,
                files_json = '[]',
                result_files_json = '[]',
                last_error = NULL
            WHERE id = ? AND status = 'delivering'
            """,
            (now_iso(), order_id),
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


def tariff_price_text(tariff: dict) -> str:
    return f"{tariff['stars']} ⭐"


def payment_keyboard(order_id: int) -> InlineKeyboardMarkup:
    return keyboard(
        [
            [("📄 Условия оплаты", f"payment:terms:{order_id}")],
            [("✅ Принимаю условия", f"payment:accept:{order_id}")],
            [("⬅️ Главное меню", "menu:main")],
        ]
    )


def invoice_payload(order_id: int, user_id: int, stars_amount: int) -> str:
    return f"orivela:{order_id}:{user_id}:{stars_amount}"


def parse_invoice_payload(payload: str) -> tuple[int, int, int] | None:
    parts = payload.split(":")
    if len(parts) != 4 or parts[0] != "orivela":
        return None
    try:
        order_id, user_id, stars_amount = map(int, parts[1:])
    except ValueError:
        return None
    if order_id <= 0 or user_id <= 0 or stars_amount <= 0:
        return None
    return order_id, user_id, stars_amount


STATUS_LABELS = {
    "new": "⏳ ждёт оплату",
    "awaiting_result": "🎨 ждёт готовые фото",
    "ready": "✅ готов к отправке",
    "delivering": "📤 отправляется",
    "done": "🤍 выдан",
    "queued": "🎨 ждёт готовые фото",
    "processing": "🎨 ждёт готовые фото",
    "review": "✅ готов к отправке",
    "approved": "✅ готов к отправке",
    "failed": "🎨 ждёт готовые фото",
}


def expected_result_count(order: sqlite3.Row) -> int:
    tariff = TARIFFS.get(order["tariff"])
    if tariff is None:
        raise ValueError("Неизвестный тариф заказа.")
    return int(tariff["photos"])


def parse_result_files(order: sqlite3.Row) -> list[dict]:
    results = json.loads(order["result_files_json"] or "[]")
    if not isinstance(results, list) or not results:
        raise ValueError("Для заказа не загружены готовые фотографии.")
    if len(results) != expected_result_count(order):
        raise ValueError("Количество готовых фотографий не совпадает с тарифом.")
    for item in results:
        if not isinstance(item, dict):
            raise ValueError("Повреждена запись готовой фотографии.")
        if not item.get("file_id") and not item.get("path"):
            raise ValueError("У готовой фотографии отсутствует ссылка на файл.")
    return results


def manual_order_keyboard(order: sqlite3.Row) -> InlineKeyboardMarkup | None:
    order_id = int(order["id"])
    if order["payment_status"] != "paid":
        return keyboard(
            [[("⭐ Напомнить об оплате", f"admin:payment:{order_id}")]]
        )
    if order["status"] == "done":
        return None
    rows: list[list[tuple[str, str]]] = [
        [("📥 Показать исходники", f"admin:sources:{order_id}")],
        [("📤 Загрузить готовые фото", f"admin:upload:{order_id}")],
    ]
    if order["status"] == "ready":
        rows.insert(0, [("✅ Отправить клиенту", f"admin:send:{order_id}")])
        rows.insert(1, [("👀 Показать готовые фото", f"admin:preview:{order_id}")])
    rows.append([("✍️ Ответить клиенту", f"admin:reply:{order['user_id']}")])
    return keyboard(rows)


def upload_keyboard(order_id: int) -> InlineKeyboardMarkup:
    return keyboard(
        [
            [("✅ Готовые фото загружены", f"admin:upload_done:{order_id}")],
            [("❌ Отменить загрузку", f"admin:upload_cancel:{order_id}")],
        ]
    )


def ready_keyboard(order_id: int) -> InlineKeyboardMarkup:
    return keyboard(
        [
            [("✅ Отправить клиенту", f"admin:send:{order_id}")],
            [("👀 Показать готовые фото", f"admin:preview:{order_id}")],
            [("🔄 Загрузить заново", f"admin:upload:{order_id}")],
            [("📥 Показать исходники", f"admin:sources:{order_id}")],
        ]
    )


async def send_stored_file(
    bot: Bot,
    item: dict,
    chat_id: int,
    *,
    caption: str,
) -> None:
    if item.get("type") == "photo":
        await bot.send_photo(
            chat_id,
            item["file_id"],
            caption=caption,
        )
        return
    if item.get("file_id"):
        await bot.send_document(
            chat_id,
            item["file_id"],
            caption=caption,
        )
        return
    if item.get("path"):
        path = (DATA_DIR / str(item["path"])).resolve()
        if path != DATA_DIR and DATA_DIR not in path.parents:
            raise ValueError("Недопустимый путь результата в базе данных.")
        if not path.is_file():
            raise FileNotFoundError(f"Файл результата не найден: {path.name}")
        await bot.send_document(
            chat_id,
            FSInputFile(path, filename=item.get("file_name") or path.name),
            caption=caption,
        )
        return
    raise ValueError("В записи фотографии отсутствует Telegram file_id.")


async def send_order_sources(bot: Bot, order: sqlite3.Row) -> None:
    files = json.loads(order["files_json"] or "[]")
    if not files:
        raise ValueError("Исходники заказа уже удалены или недоступны.")
    style = STYLES.get(order["style"], order["style"])
    wishes = html.escape(order["wishes"])
    for index, item in enumerate(files, start=1):
        await send_stored_file(
            bot,
            item,
            ADMIN_ID,
            caption=(
                f"Исходник заказа №{order['id']} • {index}/{len(files)}\n"
                f"Стиль: {style}\nПожелания: {wishes}"
            ),
        )


async def send_result_preview(bot: Bot, order: sqlite3.Row) -> None:
    results = parse_result_files(order)
    style = STYLES.get(order["style"], order["style"])
    for index, item in enumerate(results, start=1):
        await send_stored_file(
            bot,
            item,
            ADMIN_ID,
            caption=(
                f"Готовое фото заказа №{order['id']} • {index}/{len(results)}\n"
                f"Стиль: {style}"
            ),
        )


async def send_order_invoice(bot: Bot, order: sqlite3.Row) -> None:
    stars_amount = order["stars_amount"]
    if stars_amount is None:
        raise ValueError("У заказа не указана цена в Stars.")
    tariff = TARIFFS.get(order["tariff"], {"name": order["tariff"], "photos": None})
    photos = tariff.get("photos")
    details = (
        f"{photos} фотографий, заказ №{order['id']}"
        if photos is not None
        else f"Обработка фотографий, заказ №{order['id']}"
    )
    await bot.send_invoice(
        chat_id=int(order["user_id"]),
        title=f"ORIVELA • {tariff['name']}",
        description=details,
        payload=invoice_payload(
            int(order["id"]), int(order["user_id"]), int(stars_amount)
        ),
        currency="XTR",
        prices=[
            LabeledPrice(
                label=f"Обработка ORIVELA №{order['id']}",
                amount=int(stars_amount),
            )
        ],
        provider_token="",
        start_parameter=f"orivela_order_{order['id']}",
        protect_content=True,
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


@router.message(Command("terms"))
async def command_terms(message: Message) -> None:
    await message.answer(TERMS_TEXT, reply_markup=main_menu())


@router.message(Command("paysupport", "support"))
async def command_payment_support(message: Message, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(ContactFlow.message)
    await message.answer(
        "<b>Поддержка по оплате ORIVELA 🤍</b>\n\n"
        "Опишите проблему следующим сообщением. Укажите номер заказа, "
        "но не отправляйте данные банковской карты, пароли и коды подтверждения.\n\n"
        "Telegram не рассматривает споры по покупкам у бота — сообщение "
        "будет передано непосредственно администратору ORIVELA.",
        reply_markup=back_to_menu(),
    )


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
    text = f"""
<b>Стоимость обработки в ORIVELA 🤍</b>

<b>1 фотография — {TARIFFS["one_photo"]["stars"]} ⭐</b>
<b>5 фотографий — {TARIFFS["five_photos"]["stars"]} ⭐</b>

Оплата проходит внутри Telegram. Точная стоимость Stars в рублях зависит от региона, устройства и способа покупки.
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
После оплаты заказ получает администратор и обрабатывает его вручную. Срок зависит от количества фотографий и очереди.

<b>Как проходит оплата?</b>
Через защищённый счёт Telegram Stars внутри бота. После успешной оплаты бот сразу пришлёт подтверждение.

<b>Какие форматы принимаются?</b>
JPG, JPEG, PNG, WEBP, HEIC, TIFF и основные форматы RAW.

<b>Кто проверяет результат?</b>
Администратор ORIVELA самостоятельно обрабатывает и проверяет фотографии, а затем загружает готовый результат в бот.

<b>Будет ли изменено лицо или фигура?</b>
Задача обработки — сохранить внешность, черты лица, фигуру, позу и фон. Каждый результат дополнительно проходит ручную проверку.

<b>Будут ли фотографии опубликованы?</b>
Без вашего согласия фотографии не публикуются. После выдачи бот удаляет из базы ссылки на файлы заказа.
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
        f'Клиент: <a href="tg://user?id={user.id}">{name}</a>\n'
        f"Username: {username}\n"
        f"ID: <code>{user.id}</code>"
    )
    reply_markup = keyboard([[("✍️ Ответить клиенту", f"admin:reply:{user.id}")]])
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
    text = f"""
<b>ОФОРМЛЕНИЕ ЗАКАЗА 🤍</b>

Шаг 1 из 4 — выберите тариф:

1 фото — {TARIFFS["one_photo"]["stars"]} ⭐
5 фото — {TARIFFS["five_photos"]["stars"]} ⭐
""".strip()
    markup = keyboard(
        [
            [(f"1 фото — {TARIFFS['one_photo']['stars']} ⭐", "tariff:one_photo")],
            [
                (
                    f"5 фото — {TARIFFS['five_photos']['stars']} ⭐",
                    "tariff:five_photos",
                )
            ],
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
    tariff = TARIFFS.get(data.get("tariff", ""))
    if tariff is None:
        await state.clear()
        await message.answer("Данные заказа потеряны. Начните заново: /start")
        return
    expected = int(tariff["photos"])
    if len(files) >= expected:
        await message.answer(
            f"Для тарифа «{tariff['name']}» уже загружено нужное количество: "
            f"<b>{expected}</b>. Нажмите «Фотографии отправлены»."
        )
        return
    files.append({"type": "photo", "file_id": message.photo[-1].file_id})
    await state.update_data(files=files)
    await message.answer(f"Фото добавлено: <b>{len(files)}/{expected}</b>.")


@router.message(OrderFlow.photos, F.document)
async def receive_document(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    files = list(data.get("files", []))
    tariff = TARIFFS.get(data.get("tariff", ""))
    if tariff is None:
        await state.clear()
        await message.answer("Данные заказа потеряны. Начните заново: /start")
        return
    expected = int(tariff["photos"])
    if len(files) >= expected:
        await message.answer(
            f"Для тарифа «{tariff['name']}» уже загружено нужное количество: "
            f"<b>{expected}</b>. Нажмите «Фотографии отправлены»."
        )
        return
    document = message.document
    if not is_supported_document(document.file_name, document.mime_type):
        await message.answer(
            "Этот файл не похож на поддерживаемую фотографию. "
            "Пришлите JPG, JPEG, PNG, WEBP, HEIC, TIFF или RAW."
        )
        return
    files.append(
        {
            "type": "document",
            "file_id": document.file_id,
            "file_name": document.file_name or "photo_file",
            "mime_type": document.mime_type,
        }
    )
    await state.update_data(files=files)
    await message.answer(f"Файл добавлен: <b>{len(files)}/{expected}</b>.")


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
        await callback.answer(
            "Сначала отправьте хотя бы одну фотографию.", show_alert=True
        )
        return
    tariff = TARIFFS[data["tariff"]]
    expected = tariff["photos"]
    if expected is not None and len(files) != expected:
        await replace_message(
            callback,
            f"По тарифу <b>{tariff['name']}</b> нужно {expected} фото, "
            f"а сейчас загружено {len(files)}.\n\n"
            "Добавьте недостающие фотографии или начните загрузку заново.",
            keyboard(
                [
                    [("Добавить фотографии", "order:back_photos")],
                    [("Начать загрузку заново", "order:clear_photos")],
                ]
            ),
        )
        return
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
        f"Тариф: <b>{tariff['name']}</b> — {tariff_price_text(tariff)}\n"
        f"Стиль: <b>{style}</b>\n"
        f"Фотографий: <b>{files_count}</b>\n"
        f"Пожелания: {safe_wishes}\n\n"
    )
    text += (
        "После подтверждения останется принять условия и оплатить "
        "заказ через Telegram Stars."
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
    await message.answer(
        "Пожалуйста, напишите пожелания текстом или нажмите «Без пожеланий»."
    )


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
        await callback.answer(
            "Данные заказа потеряны. Начните оформление заново.", show_alert=True
        )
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
        stars_amount=tariff["stars"],
    )

    safe_name = html.escape(user.full_name)
    username = f"@{html.escape(user.username)}" if user.username else "не указан"
    admin_text = (
        f"<b>🤍 НОВЫЙ ЗАКАЗ ORIVELA №{order_id}</b>\n\n"
        f'Клиент: <a href="tg://user?id={user.id}">{safe_name}</a>\n'
        f"Username: {username}\n"
        f"ID: <code>{user.id}</code>\n\n"
        f"Тариф: <b>{tariff['name']}</b> — {tariff_price_text(tariff)}\n"
        f"Стиль: <b>{style}</b>\n"
        f"Файлов: <b>{len(files)}</b>\n"
        f"Пожелания: {html.escape(data['wishes'])}\n"
        "Оплата: <b>⏳ ожидается</b>"
    )
    admin_rows = [[("✍️ Ответить клиенту", f"admin:reply:{user.id}")]]
    admin_rows.append([("⭐ Напомнить об оплате", f"admin:payment:{order_id}")])
    admin_markup = keyboard(admin_rows)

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
            f"<b>Заказ №{order_id} сформирован 🤍</b>\n\n"
            f"К оплате: <b>{tariff['stars']} ⭐</b>\n\n"
            "Перед выставлением счёта ознакомьтесь с условиями. "
            "Нажимая «Принимаю условия», вы подтверждаете согласие "
            "и переходите к оплате."
        )
        result_markup = payment_keyboard(order_id)
    else:
        text = (
            f"Заказ №{order_id} сохранён, но уведомление администратору "
            "не доставлено. Пожалуйста, откройте «Связаться с нами» и повторите позже."
        )
        result_markup = main_menu()
    try:
        await callback.message.edit_text(text, reply_markup=result_markup)
    except TelegramBadRequest:
        await callback.message.answer(text, reply_markup=result_markup)


@router.callback_query(F.data.startswith("payment:terms:"))
async def show_payment_terms(callback: CallbackQuery) -> None:
    order_id = int(callback.data.rsplit(":", 1)[1])
    order = get_order(order_id)
    if order is None or int(order["user_id"]) != callback.from_user.id:
        await callback.answer("Заказ не найден.", show_alert=True)
        return
    if order["payment_status"] == "paid":
        await callback.answer("Этот заказ уже оплачен.", show_alert=True)
        return
    if order["stars_amount"] is None:
        await callback.answer("У заказа не указана цена.", show_alert=True)
        return
    text = f"{TERMS_TEXT}\n\n<b>Заказ №{order_id}: {order['stars_amount']} ⭐</b>"
    markup = keyboard(
        [
            [("✅ Принимаю условия", f"payment:accept:{order_id}")],
            [("⬅️ Главное меню", "menu:main")],
        ]
    )
    await replace_message(callback, text, markup)


@router.callback_query(F.data.startswith("payment:accept:"))
async def accept_terms_and_pay(callback: CallbackQuery, bot: Bot) -> None:
    order_id = int(callback.data.rsplit(":", 1)[1])
    order = get_order(order_id)
    if order is None or int(order["user_id"]) != callback.from_user.id:
        await callback.answer("Заказ не найден.", show_alert=True)
        return
    if order["payment_status"] == "paid":
        await callback.answer("Этот заказ уже оплачен.", show_alert=True)
        return
    if order["stars_amount"] is None:
        await callback.answer("У заказа не указана цена.", show_alert=True)
        return
    if not accept_order_terms(order_id, callback.from_user.id):
        await callback.answer(
            "Не удалось подтвердить условия. Попробуйте ещё раз.",
            show_alert=True,
        )
        return
    order = get_order(order_id)
    await callback.answer("Формирую счёт…")
    try:
        await send_order_invoice(bot, order)
    except TelegramAPIError:
        logger.exception("Не удалось отправить счёт по заказу №%s", order_id)
        await callback.message.answer(
            "Не удалось сформировать счёт. Попробуйте ещё раз немного позже "
            "или обратитесь в /paysupport.",
            reply_markup=payment_keyboard(order_id),
        )
        return

    text = (
        f"<b>Счёт по заказу №{order_id} отправлен ниже 🤍</b>\n\n"
        f"Сумма: <b>{order['stars_amount']} ⭐</b>\n"
        "Нажмите кнопку оплаты в сообщении со счётом. "
        "После успешной операции бот сразу пришлёт подтверждение."
    )
    markup = keyboard(
        [
            [("🔁 Отправить счёт ещё раз", f"payment:accept:{order_id}")],
            [("🛟 Поддержка по оплате", "menu:contact")],
            [("⬅️ Главное меню", "menu:main")],
        ]
    )
    try:
        await callback.message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest:
        await callback.message.answer(text, reply_markup=markup)


@router.pre_checkout_query()
async def approve_pre_checkout(query: PreCheckoutQuery) -> None:
    parsed = parse_invoice_payload(query.invoice_payload)
    if parsed is None:
        await query.answer(
            ok=False,
            error_message="Счёт повреждён. Запросите новый счёт в боте.",
        )
        return
    order_id, user_id, stars_amount = parsed
    order = get_order(order_id)
    valid = (
        order is not None
        and int(order["user_id"]) == query.from_user.id == user_id
        and order["payment_status"] != "paid"
        and order["terms_accepted_at"] is not None
        and order["stars_amount"] is not None
        and int(order["stars_amount"]) == stars_amount == query.total_amount
        and query.currency == "XTR"
    )
    if not valid:
        await query.answer(
            ok=False,
            error_message=(
                "Данные или стоимость заказа изменились. "
                "Вернитесь в бот и запросите новый счёт."
            ),
        )
        return
    await query.answer(ok=True)


@router.message(F.successful_payment)
async def successful_payment(message: Message, bot: Bot) -> None:
    payment = message.successful_payment
    parsed = parse_invoice_payload(payment.invoice_payload)
    if parsed is None:
        logger.error("Получена оплата с неизвестным payload")
        await message.answer(
            "Оплата получена, но заказ не удалось определить автоматически. "
            "Напишите в /paysupport."
        )
        return
    order_id, user_id, stars_amount = parsed
    order = get_order(order_id)
    valid = (
        order is not None
        and message.from_user.id == user_id == int(order["user_id"])
        and payment.currency == "XTR"
        and payment.total_amount == stars_amount
        and order["stars_amount"] is not None
        and int(order["stars_amount"]) == stars_amount
    )
    if not valid:
        logger.error("Несоответствие данных успешной оплаты заказа №%s", order_id)
        await bot.send_message(
            ADMIN_ID,
            f"<b>⚠️ Требуется проверка оплаты</b>\n\n"
            f"Заказ: №{order_id}\n"
            f"Клиент: <code>{message.from_user.id}</code>\n"
            f"Сумма: {payment.total_amount} {html.escape(payment.currency)}\n"
            f"Charge ID: <code>{html.escape(payment.telegram_payment_charge_id)}</code>",
        )
        await message.answer(
            "Оплата получена, но её нужно проверить вручную. "
            "Администратор уже уведомлён."
        )
        return

    changed = mark_order_paid(
        order_id=order_id,
        user_id=user_id,
        telegram_payment_charge_id=payment.telegram_payment_charge_id,
    )
    if not changed:
        await message.answer(
            f"Оплата заказа №{order_id} уже учтена 🤍",
            reply_markup=main_menu(),
        )
        return

    tariff = TARIFFS.get(order["tariff"], {"name": order["tariff"]})
    await message.answer(
        f"<b>Оплата заказа №{order_id} прошла успешно ✅</b>\n\n"
        f"Получено: <b>{stars_amount} ⭐</b>\n"
        "Заказ передан администратору ORIVELA на обработку. "
        "Когда фотографии будут готовы, бот автоматически отправит их в этот чат.",
        reply_markup=main_menu(),
    )
    paid_order = get_order(order_id)
    admin_markup = manual_order_keyboard(paid_order) if paid_order else None
    try:
        await bot.send_message(
            ADMIN_ID,
            f"<b>✅ ЗАКАЗ ORIVELA №{order_id} ОПЛАЧЕН</b>\n\n"
            f'Клиент: <a href="tg://user?id={user_id}">'
            f"{html.escape(order['full_name'])}</a>\n"
            f"Тариф: <b>{tariff['name']}</b>\n"
            f"Получено: <b>{stars_amount} ⭐</b>\n"
            "Статус: <b>🎨 ждёт готовые фото</b>\n\n"
            "Обработайте исходники в ChatGPT, затем нажмите "
            "«Загрузить готовые фото».\n\n"
            f"Charge ID для возможного возврата:\n"
            f"<code>{html.escape(payment.telegram_payment_charge_id)}</code>",
            reply_markup=admin_markup,
        )
    except TelegramAPIError:
        logger.exception(
            "Оплата заказа №%s сохранена, но администратор не уведомлён",
            order_id,
        )


@router.callback_query(F.data.startswith("admin:payment:"))
async def admin_payment_reminder(callback: CallbackQuery, bot: Bot) -> None:
    if callback.from_user.id != ADMIN_ID:
        await callback.answer(
            "Эта кнопка доступна только администратору.", show_alert=True
        )
        return
    order_id = int(callback.data.rsplit(":", 1)[1])
    order = get_order(order_id)
    if order is None:
        await callback.answer("Заказ не найден.", show_alert=True)
        return
    if order["payment_status"] == "paid":
        await callback.answer("Заказ уже оплачен.", show_alert=True)
        return
    if order["stars_amount"] is None:
        await callback.answer("У заказа не указана цена.", show_alert=True)
        return
    try:
        await bot.send_message(
            int(order["user_id"]),
            f"<b>Оплата заказа ORIVELA №{order_id} 🤍</b>\n\n"
            f"К оплате: <b>{order['stars_amount']} ⭐</b>\n\n"
            "Ознакомьтесь с условиями и подтвердите согласие — "
            "после этого бот выставит защищённый счёт Telegram Stars.",
            reply_markup=payment_keyboard(order_id),
        )
    except TelegramAPIError:
        logger.exception("Не удалось напомнить об оплате заказа №%s", order_id)
        await callback.answer(
            "Не удалось отправить сообщение клиенту.", show_alert=True
        )
        return
    await callback.answer("Напоминание отправлено клиенту.")


@router.callback_query(F.data.startswith("admin:reply:"))
async def admin_reply_start(callback: CallbackQuery, state: FSMContext) -> None:
    if callback.from_user.id != ADMIN_ID:
        await callback.answer(
            "Эта кнопка доступна только администратору.", show_alert=True
        )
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


@router.callback_query(F.data.startswith("admin:sources:"))
async def admin_show_sources(callback: CallbackQuery, bot: Bot) -> None:
    if callback.from_user.id != ADMIN_ID:
        await callback.answer(
            "Эта кнопка доступна только администратору.", show_alert=True
        )
        return
    order_id = int(callback.data.rsplit(":", 1)[1])
    order = get_order(order_id)
    if order is None:
        await callback.answer("Заказ не найден.", show_alert=True)
        return
    await callback.answer("Отправляю исходники…")
    try:
        await send_order_sources(bot, order)
    except (KeyError, ValueError, json.JSONDecodeError, TelegramAPIError) as exc:
        await callback.message.answer(
            f"Не удалось показать исходники заказа №{order_id}: "
            f"<code>{html.escape(safe_error_message(exc))}</code>"
        )


@router.callback_query(F.data.startswith("admin:preview:"))
async def admin_show_result_preview(callback: CallbackQuery, bot: Bot) -> None:
    if callback.from_user.id != ADMIN_ID:
        await callback.answer(
            "Эта кнопка доступна только администратору.", show_alert=True
        )
        return
    order_id = int(callback.data.rsplit(":", 1)[1])
    order = get_order(order_id)
    if order is None:
        await callback.answer("Заказ не найден.", show_alert=True)
        return
    await callback.answer("Отправляю готовые фото…")
    try:
        await send_result_preview(bot, order)
    except (
        FileNotFoundError,
        KeyError,
        ValueError,
        json.JSONDecodeError,
        TelegramAPIError,
    ) as exc:
        await callback.message.answer(
            f"Не удалось показать результат заказа №{order_id}: "
            f"<code>{html.escape(safe_error_message(exc))}</code>"
        )


@router.callback_query(F.data.startswith("admin:upload:"))
async def admin_upload_start(
    callback: CallbackQuery,
    state: FSMContext,
) -> None:
    if callback.from_user.id != ADMIN_ID:
        await callback.answer(
            "Эта кнопка доступна только администратору.", show_alert=True
        )
        return
    order_id = int(callback.data.rsplit(":", 1)[1])
    order = get_order(order_id)
    if order is None:
        await callback.answer("Заказ не найден.", show_alert=True)
        return
    if order["payment_status"] != "paid":
        await callback.answer("Сначала клиент должен оплатить заказ.", show_alert=True)
        return
    if order["status"] in {"done", "delivering"}:
        await callback.answer(
            "Этот заказ уже отправлен или отправляется.", show_alert=True
        )
        return

    expected = expected_result_count(order)
    await state.set_state(AdminFlow.results)
    await state.set_data(
        {
            "upload_order_id": order_id,
            "upload_expected": expected,
            "upload_files": [],
        }
    )
    await callback.message.answer(
        f"<b>Загрузка результата заказа №{order_id}</b>\n\n"
        f"Пришлите ровно <b>{expected}</b> готовых фото по одному.\n"
        "Лучше отправлять как <b>файл</b>, чтобы Telegram не снижал качество.\n\n"
        "Когда всё загрузите, нажмите кнопку ниже. Старый результат, если он "
        "есть, сохранится до завершения новой загрузки.",
        reply_markup=upload_keyboard(order_id),
    )
    await callback.answer()


async def add_admin_result_file(
    message: Message,
    state: FSMContext,
    item: dict,
) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    async with admin_upload_lock:
        data = await state.get_data()
        order_id = data.get("upload_order_id")
        expected = int(data.get("upload_expected", 0))
        if not order_id or expected <= 0:
            await state.clear()
            await message.answer(
                "Сессия загрузки потеряна. Откройте заказ командой /order НОМЕР."
            )
            return
        order = get_order(int(order_id))
        if (
            order is None
            or order["payment_status"] != "paid"
            or order["status"] in {"done", "delivering"}
        ):
            await state.clear()
            await message.answer("Этот заказ больше нельзя изменять.")
            return

        files = list(data.get("upload_files", []))
        if len(files) >= expected:
            await message.answer(
                f"Для заказа №{order_id} уже загружено {expected}/{expected}. "
                "Нажмите «Готовые фото загружены» или отмените загрузку.",
                reply_markup=upload_keyboard(int(order_id)),
            )
            return
        files.append(item)
        await state.update_data(upload_files=files)
        if len(files) == expected:
            text = (
                f"Загружено <b>{len(files)}/{expected}</b> ✅\n\n"
                "Теперь нажмите «Готовые фото загружены». "
                "Клиенту пока ничего не отправлено."
            )
        else:
            text = (
                f"Загружено <b>{len(files)}/{expected}</b>. "
                "Пришлите следующее фото."
            )
    await message.answer(text, reply_markup=upload_keyboard(int(order_id)))


@router.message(AdminFlow.results, F.photo)
async def admin_receive_result_photo(message: Message, state: FSMContext) -> None:
    await add_admin_result_file(
        message,
        state,
        {
            "type": "photo",
            "file_id": message.photo[-1].file_id,
            "file_name": f"ORIVELA_{message.message_id}.jpg",
            "mime_type": "image/jpeg",
        },
    )


@router.message(AdminFlow.results, F.document)
async def admin_receive_result_document(message: Message, state: FSMContext) -> None:
    document = message.document
    if not is_supported_document(document.file_name, document.mime_type):
        await message.answer(
            "Пришлите изображение в формате JPG, PNG, WEBP, HEIC, TIFF или RAW."
        )
        return
    await add_admin_result_file(
        message,
        state,
        {
            "type": "document",
            "file_id": document.file_id,
            "file_name": document.file_name or f"ORIVELA_{message.message_id}",
            "mime_type": document.mime_type,
        },
    )


@router.message(AdminFlow.results)
async def admin_wrong_result_content(message: Message) -> None:
    if message.from_user.id == ADMIN_ID:
        await message.answer(
            "Сейчас ожидается готовая фотография. Отправьте её как фото или файл."
        )


@router.callback_query(F.data.startswith("admin:upload_done:"))
async def admin_upload_finish(
    callback: CallbackQuery,
    state: FSMContext,
) -> None:
    if callback.from_user.id != ADMIN_ID:
        await callback.answer(
            "Эта кнопка доступна только администратору.", show_alert=True
        )
        return
    order_id = int(callback.data.rsplit(":", 1)[1])
    async with admin_upload_lock:
        data = await state.get_data()
        if data.get("upload_order_id") != order_id:
            await callback.answer(
                "Сессия загрузки не найдена. "
                "Нажмите «Загрузить готовые фото» ещё раз.",
                show_alert=True,
            )
            return
        files = list(data.get("upload_files", []))
        expected = int(data.get("upload_expected", 0))
        if len(files) != expected:
            await callback.answer(
                f"Загружено {len(files)} из {expected}. Добавьте недостающие фото.",
                show_alert=True,
            )
            return
        if not save_uploaded_results(order_id, files):
            await callback.answer(
                "Не удалось сохранить результат: проверьте статус заказа.",
                show_alert=True,
            )
            return
        await state.clear()
    await callback.answer("Готовые фото сохранены.")
    await callback.message.answer(
        f"<b>Заказ №{order_id} готов к отправке ✅</b>\n\n"
        f"Сохранено фотографий: <b>{len(files)}</b>. "
        "Нажмите «Показать готовые фото» для проверки или сразу "
        "«Отправить клиенту».",
        reply_markup=ready_keyboard(order_id),
    )


@router.callback_query(F.data.startswith("admin:upload_cancel:"))
async def admin_upload_cancel(
    callback: CallbackQuery,
    state: FSMContext,
) -> None:
    if callback.from_user.id != ADMIN_ID:
        await callback.answer(
            "Эта кнопка доступна только администратору.", show_alert=True
        )
        return
    order_id = int(callback.data.rsplit(":", 1)[1])
    async with admin_upload_lock:
        data = await state.get_data()
        if data.get("upload_order_id") == order_id:
            await state.clear()
    await callback.answer("Загрузка отменена.")
    await callback.message.answer(
        f"Загрузка для заказа №{order_id} отменена. "
        "Ранее сохранённый результат не изменён."
    )


@router.callback_query(F.data.startswith("admin:send:"))
async def admin_send_result(
    callback: CallbackQuery,
    bot: Bot,
) -> None:
    if callback.from_user.id != ADMIN_ID:
        await callback.answer(
            "Эта кнопка доступна только администратору.", show_alert=True
        )
        return
    order_id = int(callback.data.rsplit(":", 1)[1])
    order = get_order(order_id)
    if order is None:
        await callback.answer("Заказ не найден.", show_alert=True)
        return
    if order["status"] == "done":
        await callback.answer("Этот заказ уже отправлен клиенту.", show_alert=True)
        return
    try:
        results = parse_result_files(order)
    except (ValueError, json.JSONDecodeError) as exc:
        await callback.answer(safe_error_message(exc), show_alert=True)
        return
    if not begin_order_delivery(order_id):
        await callback.answer(
            "Сначала загрузите полный комплект готовых фотографий.",
            show_alert=True,
        )
        return

    try:
        await callback.answer("Отправляю готовые фотографии…")
        await bot.send_message(
            int(order["user_id"]),
            f"<b>Ваш заказ №{order_id} готов 🤍</b>\n\n"
            "Отправляем фотографии в исходном качестве:",
        )
        for index, item in enumerate(results, start=1):
            await send_stored_file(
                bot,
                item,
                int(order["user_id"]),
                caption=f"ORIVELA • {index}/{len(results)}",
            )
        await bot.send_message(
            int(order["user_id"]),
            "Спасибо, что выбрали ORIVELA 🤍\n\n"
            "Если захотите поделиться впечатлением, просто ответьте на это сообщение.",
            reply_markup=main_menu(),
        )
        if not complete_order(order_id):
            raise RuntimeError("Не удалось зафиксировать выдачу заказа.")
    except Exception as exc:
        error_message = safe_error_message(exc)
        logger.exception("Не удалось выдать заказ №%s", order_id)
        restore_ready_order(order_id, error_message)
        await callback.message.answer(
            f"Не удалось полностью отправить заказ №{order_id}. "
            "Файлы сохранены; нажмите «Отправить клиенту» ещё раз.\n\n"
            f"<code>{html.escape(error_message)}</code>",
            reply_markup=ready_keyboard(order_id),
        )
        return

    with contextlib.suppress(TelegramBadRequest):
        await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer(
        f"Заказ №{order_id} отправлен клиенту, ссылки на файлы очищены ✅"
    )


@router.callback_query(F.data.startswith("admin:done:"))
async def admin_done(callback: CallbackQuery) -> None:
    if callback.from_user.id != ADMIN_ID:
        await callback.answer(
            "Эта кнопка доступна только администратору.", show_alert=True
        )
        return
    order_id = int(callback.data.rsplit(":", 1)[1])
    order = get_order(order_id)
    if order is None:
        await callback.answer("Заказ не найден.", show_alert=True)
        return
    await callback.answer(
        "Это старая кнопка. Откройте заказ командой /order НОМЕР.",
        show_alert=True,
    )


@router.message(Command("order"))
async def admin_order(message: Message, bot: Bot) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Использование: <code>/order 123</code>")
        return
    order_id = int(parts[1])
    order = get_order(order_id)
    if order is None:
        await message.answer("Заказ не найден.")
        return

    status = STATUS_LABELS.get(order["status"], order["status"])
    style = STYLES.get(order["style"], order["style"])
    tariff = TARIFFS.get(order["tariff"], {"name": order["tariff"]})
    text = (
        f"<b>Заказ ORIVELA №{order_id}</b>\n\n"
        f"Клиент: {html.escape(order['full_name'])}\n"
        f"Тариф: <b>{tariff['name']}</b>\n"
        f"Стиль: <b>{style}</b>\n"
        f"Статус: <b>{status}</b>\n"
        f"Загрузок результата: {order['processing_attempts']}"
    )
    if order["last_error"]:
        text += f"\nОшибка: <code>{html.escape(order['last_error'])}</code>"
    if order["status"] == "ready":
        try:
            text += f"\nГотовых фото: <b>{len(parse_result_files(order))}</b>"
        except (ValueError, json.JSONDecodeError) as exc:
            text += f"\nОшибка комплекта: <code>{html.escape(safe_error_message(exc))}</code>"
    await message.answer(text, reply_markup=manual_order_keyboard(order))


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
        status = STATUS_LABELS.get(order["status"], order["status"])
        if order["payment_status"] != "paid":
            status = "⏳ ждёт оплату"
        tariff = TARIFFS.get(order["tariff"], {"name": order["tariff"]})
        lines.append(
            f"№{order['id']} • {status} • {html.escape(order['full_name'])} "
            f"• {tariff['name']} • {order['created_at'].replace('T', ' ')}"
        )
    lines.append("")
    lines.append("Управление заказом: <code>/order НОМЕР</code>")
    await message.answer("\n".join(lines))


@router.message()
async def fallback(message: Message) -> None:
    await message.answer(
        "Выберите нужный раздел в меню или отправьте /start.",
        reply_markup=main_menu(),
    )


async def on_startup(bot: Bot) -> None:
    init_db()
    pending_orders = migrate_legacy_order_statuses()
    await bot.set_my_commands(
        [
            BotCommand(command="start", description="Главное меню"),
            BotCommand(command="cancel", description="Отменить действие"),
            BotCommand(command="terms", description="Условия оплаты"),
            BotCommand(command="paysupport", description="Поддержка по оплате"),
            BotCommand(command="myid", description="Показать мой Telegram ID"),
        ]
    )
    info = await bot.get_me()
    logger.info("ORIVELA bot started: @%s", info.username)
    try:
        await bot.send_message(
            ADMIN_ID,
            "ORIVELA-бот запущен и готов принимать заказы 🤍\n\n"
            "Оплата через Telegram Stars включена.\n"
            "Режим обработки: ручная загрузка готовых фото, "
            "OpenAI API не требуется.\n"
            f"Оплаченных заказов в работе: {pending_orders}.\n\n"
            "Команда /orders покажет последние заказы, "
            "/order НОМЕР — управление одним заказом.",
        )
    except (TelegramBadRequest, TelegramForbiddenError):
        logger.warning("Не удалось отправить сообщение администратору при запуске")


async def on_shutdown(bot: Bot) -> None:
    await bot.session.close()


async def main() -> None:
    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dispatcher = Dispatcher()
    dispatcher.include_router(router)
    dispatcher.startup.register(on_startup)
    dispatcher.shutdown.register(on_shutdown)
    await bot.delete_webhook(drop_pending_updates=False)
    await dispatcher.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Бот остановлен.")
