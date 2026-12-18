import asyncio
import html
import logging
import shutil
import tempfile
import time
from datetime import datetime
from pathlib import Path

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatMemberStatus, ParseMode
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

import compiler
import config
from db import Database

log = logging.getLogger("bot")
db = Database(config.DB_PATH)
router = Router()
build_sem = asyncio.Semaphore(config.MAX_PARALLEL_BUILDS)
bg_tasks: set[asyncio.Task] = set()


# ═══════════════════════════ состояния ═══════════════════════════════════════
class CompileStates(StatesGroup):
    waiting_jni = State()
    waiting_pawn = State()


class PromoStates(StatesGroup):
    waiting_code = State()


class AdStates(StatesGroup):
    waiting_text = State()


# ═══════════════════════════ утилиты ═════════════════════════════════════════
def discounted(base: int, percent: int) -> int:
    return max(1, int(base * (100 - percent) / 100 + 0.5))


def fmt_date(ts: int) -> str:
    return datetime.fromtimestamp(ts, config.TZ).strftime("%d.%m.%Y %H:%M")


def spawn(coro) -> None:
    task = asyncio.create_task(coro)
    bg_tasks.add(task)
    task.add_done_callback(bg_tasks.discard)


async def is_subscribed(bot: Bot, user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(config.CHANNEL, user_id)
    except TelegramAPIError as e:
        log.error("Не удалось проверить подписку (бот должен быть админом канала): %s", e)
        return False
    if member.status in (ChatMemberStatus.CREATOR, ChatMemberStatus.ADMINISTRATOR,
                         ChatMemberStatus.MEMBER):
        return True
    return member.status == ChatMemberStatus.RESTRICTED and bool(getattr(member, "is_member", False))


async def show(cb: CallbackQuery, text: str, kb: InlineKeyboardMarkup | None = None) -> None:
    try:
        await cb.message.edit_text(text, reply_markup=kb, disable_web_page_preview=True)
    except TelegramBadRequest:
        await cb.message.answer(text, reply_markup=kb, disable_web_page_preview=True)
    await cb.answer()


# ═══════════════════════════ клавиатуры и тексты ═════════════════════════════
GATE_TEXT = (
    "👋 <b>Привет!</b>\n\n"
    f"Чтобы пользоваться ботом, подпишись на канал {config.CHANNEL} "
    "и нажми «Проверить подписку»."
)


def gate_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📢 Подписаться", url=config.CHANNEL_URL)],
        [InlineKeyboardButton(text="✅ Проверить подписку", callback_data="check_sub")],
    ])


MENU_TEXT = "🏠 <b>Главное меню</b>\n\nВыбери раздел 👇"


def menu_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="⭐ Отзыв", url=config.REVIEWS_URL)
    b.button(text="📁 Проект", callback_data="menu:project")
    b.button(text="🛠 Компиляция", callback_data="menu:compile")
    b.button(text="📣 Реклама", callback_data="menu:ads")
    b.button(text="🎁 Промокод", callback_data="menu:promo")
    b.adjust(2, 2, 1)
    return b.as_markup()


def back_kb(extra: list[list[InlineKeyboardButton]] | None = None) -> InlineKeyboardMarkup:
    rows = list(extra or [])
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="menu:main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def cancel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✖️ Отмена", callback_data="menu:main")]
    ])


async def compile_text(user_id: int) -> str:
    premium_until = await db.get_premium_until(user_id)
    if premium_until:
        quota = f"💎 Премиум активен до {fmt_date(premium_until)} — без лимита"
    else:
        used = await db.get_usage(user_id)
        quota = (f"🎲 Сегодня: {used}/{config.FREE_DAILY_LIMIT} сборок\n"
                 f"Безлимит — 💎 Премиум, {config.PREMIUM_PRICE}⭐")
    return (
        "🛠 <b>Компиляция</b>\n\n"
        "Собери свою нативную библиотеку прямо в Telegram — без установки NDK на ПК.\n\n"
        "🕹 <b>Компиляция JNI</b> — пришли папку jni архивом и получи готовую .so\n"
        "🕹 <b>Компиляция Pawno</b> — пришли .pwn (или zip с модом) и получи готовый .amx\n\n"
        "⚡ быстро  •  🔒 В изоляции  •  🆓 Бесплатно\n"
        f"{quota}"
    )


def compile_kb(premium: bool) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text="🕹 Компиляция JNI", callback_data="c:jni")],
        [InlineKeyboardButton(text="🕹 Компиляция Pawno", callback_data="c:pawn")],
    ]
    if not premium:
        rows.append([InlineKeyboardButton(
            text=f"💎 Премиум — {config.PREMIUM_PRICE}⭐", callback_data="buy:premium")])
    return back_kb(rows)


async def ads_text_and_kb(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    promo = await db.get_active_promo(user_id)
    pct = promo[1] if promo else 0
    lines = [f"⏱ {h} ч — {p} ⭐" for h, p in config.AD_TARIFFS.items()]
    text = (
        "📣 <b>Реклама</b>\n\n"
        f"⚡ Канал: {config.CHANNEL}\n\n"
        + "\n".join(lines) + "\n\n"
        "✅ Публикуется автоматически и закрепляется\n"
        "📢 Всем пользователям бота уходит уведомление\n"
        "Выбери срок размещения 👇"
    )
    if pct:
        text += f"\n\n🎁 Промокод {promo[0]}: −{pct}% на этот заказ"
    rows = []
    for h, p in config.AD_TARIFFS.items():
        label = f"⏱ {h} ч — {p} ⭐"
        if pct:
            label = f"⏱ {h} ч — {discounted(p, pct)} ⭐ (−{pct}%)"
        rows.append([InlineKeyboardButton(text=label, callback_data=f"ad:{h}")])
    return text, back_kb(rows)


async def promo_text_and_kb(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    promo = await db.get_active_promo(user_id)
    status = (f"✅ Активный промокод: <b>{html.escape(promo[0])}</b> (−{promo[1]}%)"
              if promo else "Активного промокода нет.")
    text = (
        "🎁 <b>Промокод</b>\n\n"
        "Есть промокод? Введи его и получи скидку на следующий платный заказ 🎁\n\n"
        f"{status}\n"
        "Один промокод — одна активация на человека"
    )
    return text, back_kb([[InlineKeyboardButton(text="✍️ Ввести промокод", callback_data="promo:enter")]])


# ═══════════════════════════ проверка подписки ═══════════════════════════════
class GateMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        if user is None or user.is_bot:
            return await handler(event, data)

        if isinstance(event, Message):
            if event.chat.type != "private":
                return None                      # группы игнорируем
            if event.successful_payment:         # оплату пропускаем всегда
                return await handler(event, data)
        if isinstance(event, CallbackQuery) and event.data == "check_sub":
            return await handler(event, data)
        if user.id in config.ADMIN_IDS:
            return await handler(event, data)

        if await is_subscribed(data["bot"], user.id):
            return await handler(event, data)

        if isinstance(event, CallbackQuery):
            await event.answer("Сначала подпишись на канал", show_alert=True)
            await event.message.answer(GATE_TEXT, reply_markup=gate_kb())
        else:
            await event.answer(GATE_TEXT, reply_markup=gate_kb())
        return None


# ═══════════════════════════ старт / меню ════════════════════════════════════
@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await db.add_user(message.from_user.id, message.from_user.username)
    await message.answer(MENU_TEXT, reply_markup=menu_kb())


@router.callback_query(F.data == "check_sub")
async def check_sub(cb: CallbackQuery, bot: Bot):
    if await is_subscribed(bot, cb.from_user.id) or cb.from_user.id in config.ADMIN_IDS:
        await db.add_user(cb.from_user.id, cb.from_user.username)
        await show(cb, MENU_TEXT, menu_kb())
    else:
        await cb.answer("Подписка не найдена. Подпишись и нажми снова.", show_alert=True)


@router.callback_query(F.data == "menu:main")
async def menu_main(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await show(cb, MENU_TEXT, menu_kb())


@router.callback_query(F.data == "menu:project")
async def menu_project(cb: CallbackQuery):
    text = (
        "📁 <b>Проект</b>\n\n"
        f"Оплати {config.PREMIUM_PRICE} ⭐ — юз: @{config.PROJECT_CONTACT}"
    )
    await show(cb, text, back_kb([[InlineKeyboardButton(
        text=f"💬 Написать @{config.PROJECT_CONTACT}", url=f"https://t.me/{config.PROJECT_CONTACT}")]]))


@router.callback_query(F.data == "menu:compile")
async def menu_compile(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    premium = bool(await db.get_premium_until(cb.from_user.id))
    await show(cb, await compile_text(cb.from_user.id), compile_kb(premium))


@router.callback_query(F.data == "menu:ads")
async def menu_ads(cb: CallbackQuery):
    text, kb = await ads_text_and_kb(cb.from_user.id)
    await show(cb, text, kb)


@router.callback_query(F.data == "menu:promo")
async def menu_promo(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await promo_text_and_kb(cb.from_user.id)
    await show(cb, text, kb)


# ═══════════════════════════ промокоды ═══════════════════════════════════════
@router.callback_query(F.data == "promo:enter")
async def promo_enter(cb: CallbackQuery, state: FSMContext):
    await state.set_state(PromoStates.waiting_code)
    await show(cb, "✍️ Отправь промокод одним сообщением.", cancel_kb())


@router.message(PromoStates.waiting_code, F.text)
async def promo_code(message: Message, state: FSMContext):
    status, percent = await db.redeem_promo(message.from_user.id, message.text)
    replies = {
        "ok": f"✅ Промокод активирован: скидка <b>{percent}%</b> на следующий платный заказ.",
        "not_found": "❌ Такого промокода нет.",
        "already_used": "⚠️ Ты уже активировал этот промокод.",
        "exhausted": "⚠️ Лимит активаций этого промокода исчерпан.",
        "has_active": "⚠️ У тебя уже есть активный промокод — сначала используй его.",
    }
    await state.clear()
    text, kb = await promo_text_and_kb(message.from_user.id)
    await message.answer(f"{replies[status]}\n\n{text}", reply_markup=kb)


# ═══════════════════════════ платежи (Telegram Stars) ════════════════════════
async def send_invoice(bot: Bot, user_id: int, kind: str, param: str, base: int,
                       title: str, description: str) -> None:
    promo = await db.get_active_promo(user_id)
    pct = promo[1] if promo else 0
    amount = discounted(base, pct)
    if pct:
        description += f"\n🎁 Промокод {promo[0]}: −{pct}%"
    await bot.send_invoice(
        chat_id=user_id,
        title=title,
        description=description,
        payload=f"{kind}:{param}:{1 if pct else 0}",
        currency="XTR",
        prices=[LabeledPrice(label=title, amount=amount)],
    )


@router.callback_query(F.data == "buy:premium")
async def buy_premium(cb: CallbackQuery, bot: Bot):
    if await db.get_premium_until(cb.from_user.id):
        await cb.answer("Премиум уже активен 💎", show_alert=True)
        return
    await send_invoice(
        bot, cb.from_user.id, "premium", "0", config.PREMIUM_PRICE,
        "💎 Премиум",
        f"Безлимитные сборки JNI и Pawno на {config.PREMIUM_DAYS} дн.",
    )
    await cb.answer()


@router.callback_query(F.data.startswith("ad:"))
async def buy_ad(cb: CallbackQuery, bot: Bot, state: FSMContext):
    hours = int(cb.data.split(":")[1])
    if hours not in config.AD_TARIFFS:
        await cb.answer("Неизвестный тариф", show_alert=True)
        return
    if await db.get_awaiting_ad(cb.from_user.id):
        await state.set_state(AdStates.waiting_text)
        await cb.message.answer("У тебя уже есть оплаченная реклама без текста — "
                                "пришли текст одним сообщением 👇")
        await cb.answer()
        return
    await send_invoice(
        bot, cb.from_user.id, "ad", str(hours), config.AD_TARIFFS[hours],
        f"📣 Реклама на {hours} ч",
        f"Пост в {config.CHANNEL} с закреплением и рассылка всем пользователям бота.",
    )
    await cb.answer()


@router.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    try:
        kind, param, promo_flag = q.invoice_payload.split(":")
        base = config.PREMIUM_PRICE if kind == "premium" else config.AD_TARIFFS[int(param)]
        pct = 0
        if promo_flag == "1":
            promo = await db.get_active_promo(q.from_user.id)
            if not promo:
                await q.answer(ok=False, error_message="Промокод уже использован или недоступен.")
                return
            pct = promo[1]
        if q.total_amount != discounted(base, pct):
            await q.answer(ok=False, error_message="Цена изменилась, создай счёт заново.")
            return
    except (ValueError, KeyError):
        await q.answer(ok=False, error_message="Некорректный счёт.")
        return
    await q.answer(ok=True)


@router.message(F.successful_payment)
async def on_paid(message: Message, state: FSMContext):
    pay = message.successful_payment
    uid = message.from_user.id
    kind, param, promo_flag = pay.invoice_payload.split(":")
    if promo_flag == "1":
        await db.consume_promo(uid)

    if kind == "premium":
        until = await db.grant_premium(uid, config.PREMIUM_DAYS)
        await message.answer(f"💎 <b>Премиум активирован</b> до {fmt_date(until)}. Спасибо!",
                             reply_markup=back_kb())
    elif kind == "ad":
        ad_id = await db.create_ad(uid, int(param), pay.total_amount, pay.telegram_payment_charge_id)
        if ad_id is None:
            return
        await state.set_state(AdStates.waiting_text)
        await message.answer(
            "✅ <b>Оплата прошла.</b>\n\n"
            f"Пришли текст рекламы одним сообщением (до {config.AD_MAX_CHARS} символов). "
            "После этого он сразу опубликуется и закрепится."
        )


# ═══════════════════════════ реклама: публикация ═════════════════════════════
async def broadcast(bot: Bot, body: str) -> None:
    sent = failed = 0
    for uid in await db.all_user_ids():
        try:
            await bot.send_message(uid, body, disable_web_page_preview=True)
            sent += 1
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after)
            try:
                await bot.send_message(uid, body, disable_web_page_preview=True)
                sent += 1
            except TelegramAPIError:
                failed += 1
        except (TelegramForbiddenError, TelegramBadRequest):
            failed += 1
        except TelegramAPIError:
            failed += 1
        await asyncio.sleep(0.05)       # ≈20 сообщений/сек, в пределах лимитов Telegram
    log.info("Рассылка рекламы: доставлено %s, не доставлено %s", sent, failed)


async def publish_ad(bot: Bot, message: Message, ad: dict, text: str) -> bool:
    text = text.strip()[: config.AD_MAX_CHARS]
    body = f"📢 <b>Реклама</b>\n\n{html.escape(text)}"
    try:
        posted = await bot.send_message(config.CHANNEL, body, disable_web_page_preview=True)
    except TelegramAPIError as e:
        log.error("Не удалось опубликовать рекламу: %s", e)
        await message.answer("⚠️ Не удалось опубликовать пост. Оплата сохранена — попробуй отправить "
                             f"текст ещё раз или напиши @{config.PROJECT_CONTACT}.")
        return False
    try:
        await bot.pin_chat_message(config.CHANNEL, posted.message_id, disable_notification=False)
    except TelegramAPIError as e:
        log.error("Не удалось закрепить пост (нужно право «Закреплять сообщения»): %s", e)

    expires = int(time.time()) + ad["hours"] * 3600
    await db.activate_ad(ad["id"], text, posted.message_id, expires)
    spawn(broadcast(bot, body))

    await message.answer(f"✅ Реклама опубликована и закреплена до {fmt_date(expires)}.\n"
                         "Рассылка пользователям запущена.", reply_markup=back_kb())
    for admin in config.ADMIN_IDS:
        try:
            await bot.send_message(
                admin,
                f"📣 Новая реклама #{ad['id']} от {message.from_user.id} "
                f"(@{message.from_user.username}), {ad['hours']} ч.\n"
                f"Удалить: /delad {ad['id']}",
            )
        except TelegramAPIError:
            pass
    return True


@router.message(AdStates.waiting_text, F.text)
async def ad_text_state(message: Message, state: FSMContext, bot: Bot):
    ad = await db.get_awaiting_ad(message.from_user.id)
    if not ad:
        await state.clear()
        return
    if await publish_ad(bot, message, ad, message.text):
        await state.clear()


async def ads_watcher(bot: Bot) -> None:
    """Раз в минуту открепляет рекламу, у которой истёк срок."""
    while True:
        try:
            for ad in await db.expired_ads():
                try:
                    await bot.unpin_chat_message(config.CHANNEL, ad["message_id"])
                except TelegramAPIError as e:
                    log.warning("Не удалось открепить #%s: %s", ad["id"], e)
                await db.set_ad_status(ad["id"], "done")
        except Exception:
            log.exception("ads_watcher")
        await asyncio.sleep(60)


# ═══════════════════════════ компиляция ══════════════════════════════════════
async def quota_ok(user_id: int) -> bool:
    if await db.get_premium_until(user_id):
        return True
    return await db.get_usage(user_id) < config.FREE_DAILY_LIMIT


@router.callback_query(F.data.in_({"c:jni", "c:pawn"}))
async def compile_choose(cb: CallbackQuery, state: FSMContext):
    if not await quota_ok(cb.from_user.id):
        await cb.answer(f"Лимит {config.FREE_DAILY_LIMIT} сборок на сегодня исчерпан. "
                        f"Безлимит — 💎 Премиум, {config.PREMIUM_PRICE}⭐", show_alert=True)
        return
    limit_mb = config.MAX_UPLOAD_BYTES // (1024 * 1024)
    if cb.data == "c:jni":
        await state.set_state(CompileStates.waiting_jni)
        text = (f"🕹 <b>Компиляция JNI</b>\n\nПришли .zip с папкой <code>jni</code> "
                f"(Android.mk, Application.mk, исходники). До {limit_mb} МБ.\n"
                "Если Application.mk нет — соберу под armeabi-v7a и arm64-v8a.")
    else:
        await state.set_state(CompileStates.waiting_pawn)
        text = (f"🕹 <b>Компиляция Pawno</b>\n\nПришли .pwn файл или .zip с модом "
                f"(include-файлы подхватятся из архива). До {limit_mb} МБ.")
    await show(cb, text, cancel_kb())


async def handle_build(message: Message, state: FSMContext, bot: Bot, mode: str) -> None:
    doc = message.document
    name = doc.file_name or ""
    lower = name.lower()

    if doc.file_size and doc.file_size > config.MAX_UPLOAD_BYTES:
        await message.answer(f"⚠️ Файл больше {config.MAX_UPLOAD_BYTES // (1024 * 1024)} МБ.")
        return
    allowed = (".zip",) if mode == "jni" else (".zip", ".pwn")
    if not lower.endswith(allowed):
        await message.answer("⚠️ Нужен файл формата " + " или ".join(allowed) + ".")
        return
    if not await quota_ok(message.from_user.id):
        await state.clear()
        await message.answer(f"⚠️ Лимит {config.FREE_DAILY_LIMIT} сборок на сегодня исчерпан.",
                             reply_markup=back_kb([[InlineKeyboardButton(
                                 text=f"💎 Премиум — {config.PREMIUM_PRICE}⭐",
                                 callback_data="buy:premium")]]))
        return

    await db.inc_usage(message.from_user.id)
    status = await message.answer("⏳ Собираю… это может занять до пары минут.")
    config.JOBS_DIR.mkdir(parents=True, exist_ok=True)
    workdir = Path(tempfile.mkdtemp(prefix="job_", dir=config.JOBS_DIR))
    try:
        archive = workdir / "upload.bin"
        await bot.download(doc, destination=archive)
        async with build_sem:
            if mode == "jni":
                result = await compiler.build_jni(archive, workdir)
            else:
                result = await compiler.build_pawn(archive, workdir, name)

        if result.ok:
            await message.answer_document(
                FSInputFile(result.path, filename=result.filename),
                caption="✅ <b>Готово!</b>",
            )
            if "warning" in result.log.lower():
                await message.answer(f"<pre>{html.escape(result.log[-1500:])}</pre>")
        else:
            await message.answer(f"❌ <b>Ошибка сборки</b>\n<pre>{html.escape(result.log[-2500:])}</pre>")
    except Exception:
        log.exception("Сбой сборки")
        await message.answer("❌ Внутренняя ошибка при сборке. Попробуй ещё раз.")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
        await state.clear()
        try:
            await status.delete()
        except TelegramAPIError:
            pass
    await message.answer(await compile_text(message.from_user.id),
                         reply_markup=compile_kb(bool(await db.get_premium_until(message.from_user.id))))


@router.message(CompileStates.waiting_jni, F.document)
async def got_jni(message: Message, state: FSMContext, bot: Bot):
    await handle_build(message, state, bot, "jni")


@router.message(CompileStates.waiting_pawn, F.document)
async def got_pawn(message: Message, state: FSMContext, bot: Bot):
    await handle_build(message, state, bot, "pawn")


@router.message(CompileStates.waiting_jni)
@router.message(CompileStates.waiting_pawn)
async def need_file(message: Message):
    await message.answer("Пришли файл документом (не фото и не текст).", reply_markup=cancel_kb())


# ═══════════════════════════ админ-команды ═══════════════════════════════════
def is_admin(message: Message) -> bool:
    return message.from_user.id in config.ADMIN_IDS


@router.message(Command("addpromo"))
async def cmd_addpromo(message: Message, command: CommandObject):
    if not is_admin(message):
        return
    parts = (command.args or "").split()
    try:
        code, percent = parts[0], int(parts[1])
        max_uses = int(parts[2]) if len(parts) > 2 else None
        assert 1 <= percent <= 99
    except (IndexError, ValueError, AssertionError):
        await message.answer("Формат: /addpromo КОД ПРОЦЕНТ [макс_активаций]\nПример: /addpromo NY2027 20 100")
        return
    await db.create_promo(code, percent, max_uses)
    await message.answer(f"✅ Промокод {html.escape(code.upper())}: −{percent}%"
                         + (f", лимит {max_uses}" if max_uses else ""))


@router.message(Command("delpromo"))
async def cmd_delpromo(message: Message, command: CommandObject):
    if not is_admin(message):
        return
    ok = await db.delete_promo((command.args or "").strip())
    await message.answer("🗑 Удалён." if ok else "Такого промокода нет.")


@router.message(Command("givepremium"))
async def cmd_givepremium(message: Message, command: CommandObject):
    if not is_admin(message):
        return
    try:
        uid, days = (int(x) for x in (command.args or "").split())
    except ValueError:
        await message.answer("Формат: /givepremium USER_ID ДНИ")
        return
    until = await db.grant_premium(uid, days)
    await message.answer(f"💎 Премиум для {uid} до {fmt_date(until)}")


@router.message(Command("delad"))
async def cmd_delad(message: Message, command: CommandObject, bot: Bot):
    if not is_admin(message):
        return
    try:
        ad = await db.get_ad(int((command.args or "").strip()))
    except ValueError:
        ad = None
    if not ad or not ad["message_id"]:
        await message.answer("Формат: /delad ID (реклама должна быть опубликована)")
        return
    try:
        await bot.delete_message(config.CHANNEL, ad["message_id"])
    except TelegramAPIError as e:
        await message.answer(f"Не удалось удалить пост: {e}")
        return
    await db.set_ad_status(ad["id"], "removed")
    await message.answer("🗑 Пост удалён.")


@router.message(Command("stats"))
async def cmd_stats(message: Message):
    if not is_admin(message):
        return
    s = await db.stats()
    await message.answer(
        "📊 <b>Статистика</b>\n"
        f"Пользователей: {s['users']}\n"
        f"Премиум активен: {s['premium']}\n"
        f"Реклама: {s['ads_live']} сейчас / {s['ads_total']} всего\n"
        f"Сборок сегодня: {s['builds_today']}"
    )


# ═══════════════════════════ запасной обработчик текста ══════════════════════
@router.message(F.text & ~F.text.startswith("/"))
async def fallback_text(message: Message, state: FSMContext, bot: Bot):
    """Оплаченная реклама переживает перезапуск бота: текст ищем в БД, а не только в FSM."""
    ad = await db.get_awaiting_ad(message.from_user.id)
    if ad:
        await publish_ad(bot, message, ad, message.text)
        return
    await message.answer(MENU_TEXT, reply_markup=menu_kb())


# ═══════════════════════════ запуск ══════════════════════════════════════════
async def main() -> None:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not config.BOT_TOKEN:
        raise SystemExit("Не задана переменная окружения BOT_TOKEN")

    await db.init()
    bot = Bot(config.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.message.outer_middleware(GateMiddleware())
    dp.callback_query.outer_middleware(GateMiddleware())
    dp.include_router(router)

    spawn(ads_watcher(bot))
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await db.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
