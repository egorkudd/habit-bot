"""«📊 Итоги» в Telegram (раздел 3.8): картинка дня по выбранной привычке с «◀ / ▶» и «Текстом», обзор-светофор
«Неделя» / «Месяц» / «3 месяца». Картинка меняется в том же сообщении — чат не засоряется."""

from __future__ import annotations

import html
import logging
from asyncio import Semaphore, to_thread
from contextlib import suppress
from datetime import date, timedelta
from time import perf_counter

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
)

from habit_bot.channels.telegram.render.stats import day_png, day_text, overview_png, overview_text
from habit_bot.channels.telegram.ui import trail
from habit_bot.channels.telegram.ui.callbacks import MenuCb
from habit_bot.channels.telegram.ui.layout import fit_rows, inline
from habit_bot.channels.telegram.ui.screens import Screens
from habit_bot.kernel.domain.formatting import format_day
from habit_bot.kernel.identity import Actor
from habit_bot.modules.stats.domain.periods import LABELS, Kind
from habit_bot.modules.stats.usecases import NUTRIENTS, Section, Stats
from habit_bot.platform.stats.data import DayStats, Overview

log = logging.getLogger(__name__)

KEY = "stats"
SETTINGS_KEY = "stats_settings"
NUTRIENTS_TITLE = ("📊 Итоги: КБЖУ. Какие строки еды показывать в «Неделе», «Месяце» и «3 месяцах»? Нажмите, "
                   "чтобы включить или выключить. Картинка дня еды всегда показывает все четыре.")
NO_SECTIONS = "📊 Итоги: пока нечего показать — включите разделы в настройках."


class StCb(CallbackData, prefix="st"):
    o: int
    t: int
    a: str
    v: str
    m: str = "p"  # вид: p — картинка, t — моноширинный текст


PICTURE, TEXT = "p", "t"
# Кнопка «📝 Текстом» спрятана по просьбе владельца (1.0.2); текстовый вид работает — True возвращает кнопку.
TEXT_BUTTON = False


def mode_of(callback_data: StCb) -> str:
    return TEXT if callback_data.m == TEXT else PICTURE


def _day_code(day: date) -> str:
    return f"{day:%y%m%d}"


def _parse_day(code: str, fallback: date) -> date:
    try:
        return date(2000 + int(code[:2]), int(code[2:4]), int(code[4:6]))
    except (ValueError, IndexError):
        return fallback


def build_stats_router(stats: Stats, screens: Screens) -> tuple[Router, Router]:
    router = Router(name="stats")
    nav = Router(name="stats.nav")
    png_slot = Semaphore(1)

    def btn(actor: Actor, text: str, action: str, value: str, mode: str = PICTURE) -> InlineKeyboardButton:
        return InlineKeyboardButton(text=text, callback_data=StCb(o=actor.user_id, t=0, a=action, v=value,
                                                                    m=mode).pack())

    def switch(actor: Actor, action: str, value: str, mode: str) -> list[InlineKeyboardButton]:
        """«📝 Текстом» ↔ «🖼 Картинкой» — тот же экран в другом виде, в том же месте чата. Пока кнопка спрятана,
        текстовый вид (открытый старой кнопкой) всё равно предлагает вернуться к картинке."""
        if mode == PICTURE and not TEXT_BUTTON:
            return []
        other = TEXT if mode == PICTURE else PICTURE
        return [btn(actor, "📝 Текстом" if other == TEXT else "🖼 Картинкой", action, value, other)]

    def day_markup(actor: Actor, key: str, day: date, sections: list[Section], mode: str) -> InlineKeyboardMarkup:
        code = _day_code(day)
        choice = [btn(actor, ("▸ " if s.key == key else "") + s.label, "sec",
                      f"{s.key}.{code}", mode) for s in sections]
        rows = fit_rows(choice, 3)
        move = [btn(actor, f"◀ {format_day(day - timedelta(days=1))}", "sec",
                    f"{key}.{_day_code(day - timedelta(days=1))}", mode)]
        if day < stats.today():
            move.append(btn(actor, f"{format_day(day + timedelta(days=1))} ▶", "sec",
                            f"{key}.{_day_code(day + timedelta(days=1))}", mode))
        rows.append(move)
        rows.append([btn(actor, LABELS[k], "per", f"{k.value}0", mode) for k in Kind])
        if toggle := switch(actor, "sec", f"{key}.{code}", mode):
            rows.append(toggle)
        return inline(rows)

    def period_markup(actor: Actor, kind: Kind, shift: int, mode: str) -> InlineKeyboardMarkup:
        move = [btn(actor, "◀", "per", f"{kind.value}{shift - 1}", mode)]
        if shift < 0:
            move.append(btn(actor, "▶", "per", f"{kind.value}{shift + 1}", mode))
        kinds = [btn(actor, ("▸ " if k is kind else "") + LABELS[k], "per", f"{k.value}0", mode) for k in Kind]
        return inline([move, kinds, [*switch(actor, "per", f"{kind.value}{shift}", mode),
                                     btn(actor, "📊 День", "sec", f"last.{_day_code(stats.today())}", mode)]])

    async def show(bot: Bot, chat_id: int, query: CallbackQuery | None, *, data: DayStats | Overview,
                   markup: InlineKeyboardMarkup, mode: str, started: float) -> None:
        """Картинка или моноширинный текст — в том же сообщении. Сообщение с картинкой Telegram не превращает в
        текстовое (и наоборот), поэтому при смене вида старое удаляется, а новое встаёт на его место."""
        message = query.message if query is not None else None
        old = message if isinstance(message, Message) else None
        prepared = perf_counter()
        png = b""
        if mode == TEXT:
            text = day_text(data) if isinstance(data, DayStats) else overview_text(data)
            body = f"<pre>{html.escape(text)}</pre>"  # заголовок — первая строка таблицы
            rendered = perf_counter()
            if old is not None and not old.photo:
                await bot.edit_message_text(body, chat_id=chat_id, message_id=old.message_id, parse_mode="HTML",
                                            reply_markup=markup)
            else:
                await replace(bot, chat_id, old)
                await bot.send_message(chat_id, body, parse_mode="HTML", reply_markup=markup)
        else:
            async with png_slot:
                if isinstance(data, DayStats):
                    png = await to_thread(day_png, data)
                else:
                    png = await to_thread(overview_png, data)
            rendered = perf_counter()
            photo = BufferedInputFile(png, filename="stats.png")
            caption = f"📊 {data.title}"
            if old is not None and old.photo:
                await bot.edit_message_media(InputMediaPhoto(media=photo, caption=caption), chat_id=chat_id,
                                             message_id=old.message_id, reply_markup=markup)
            else:
                await replace(bot, chat_id, old)
                await bot.send_photo(chat_id, photo, caption=caption, reply_markup=markup)
        log.info(
            "Статистика view=%s mode=%s prepare_ms=%.0f render_ms=%.0f telegram_ms=%.0f png_bytes=%d",
            "day" if isinstance(data, DayStats) else "overview", mode,
            (prepared - started) * 1000, (rendered - prepared) * 1000, (perf_counter() - rendered) * 1000, len(png),
        )

    async def replace(bot: Bot, chat_id: int, old: Message | None) -> None:
        trail.result()
        if old is not None:
            with suppress(TelegramBadRequest):  # уже удалено или старше 48 часов — новое сообщение всё равно придёт
                await bot.delete_message(chat_id, old.message_id)

    async def show_day(bot: Bot, chat_id: int, actor: Actor, query: CallbackQuery | None, key: str | None,
                       day: date, mode: str = PICTURE) -> None:
        started = perf_counter()
        chosen, sections = await stats.choose(actor, day)
        if key is not None and key in {s.key for s in sections}:
            chosen = key
            await stats.remember(actor, key)
        data = await stats.day(actor, chosen, day)
        if data is None:
            await screens.home(bot, chat_id, actor, NO_SECTIONS)
            return
        await show(bot, chat_id, query, data=data, markup=day_markup(actor, chosen, day, sections, mode), mode=mode,
                   started=started)

    def is_label(text: str | None) -> bool:
        entry = screens.menu.get(KEY)
        return entry is not None and text is not None and text.strip() == entry.label

    @nav.message(F.text.func(is_label))
    async def open_from_home(message: Message, bot: Bot, actor: Actor, state: FSMContext) -> None:
        await state.clear()  # переход в раздел закрывает незаконченный ввод
        await show_day(bot, message.chat.id, actor, None, None, stats.today())

    @nav.callback_query(MenuCb.filter(F.k == KEY))
    async def open_from_more(query: CallbackQuery, bot: Bot, actor: Actor, state: FSMContext) -> None:
        await screens.close_buttons(query)
        await state.clear()
        await show_day(bot, query.from_user.id, actor, None, None, stats.today())

    @router.callback_query(StCb.filter(F.a == "sec"))
    async def section(query: CallbackQuery, callback_data: StCb, bot: Bot, actor: Actor) -> None:
        key, _, code = callback_data.v.partition(".")
        day = min(_parse_day(code, stats.today()), stats.today())
        await query.answer()
        await show_day(bot, query.from_user.id, actor, query, None if key == "last" else key, day,
                       mode_of(callback_data))

    def period_of(value: str) -> tuple[Kind, int]:
        try:
            kind, shift = Kind(value[:1]), int(value[1:] or 0)
        except ValueError:
            return Kind.WEEK, 0
        return kind, min(shift, 0)

    @router.callback_query(StCb.filter(F.a == "per"))
    async def overview(query: CallbackQuery, callback_data: StCb, bot: Bot, actor: Actor) -> None:
        kind, shift = period_of(callback_data.v)
        mode = mode_of(callback_data)
        await query.answer()
        started = perf_counter()
        data = await stats.overview(actor, kind, shift)
        await show(bot, query.from_user.id, query, data=data, markup=period_markup(actor, kind, shift, mode),
                   mode=mode, started=started)

    # --- «⚙️ Настройки» → «📊 Итоги: КБЖУ»: какие строки еды показывать в обзоре (правки 1.0.2) ---
    async def nutrients_markup(actor: Actor) -> InlineKeyboardMarkup:
        chosen = await stats.nutrients(actor)
        buttons = [btn(actor, f"{'✅' if code in chosen else '☐'} {label}", "nut", code)
                   for code, label, _, _ in NUTRIENTS]
        return inline([buttons[:2], buttons[2:]])

    @router.callback_query(MenuCb.filter(F.k == SETTINGS_KEY))
    async def open_nutrients(query: CallbackQuery, bot: Bot, actor: Actor) -> None:
        await screens.close_buttons(query)
        await bot.send_message(query.from_user.id, NUTRIENTS_TITLE, reply_markup=await nutrients_markup(actor))

    @router.callback_query(StCb.filter(F.a == "nut"))
    async def toggle_nutrient(query: CallbackQuery, callback_data: StCb, actor: Actor) -> None:
        await stats.toggle_nutrient(actor, callback_data.v)
        await query.answer("Сохранено")
        if isinstance(query.message, Message):
            await query.message.edit_reply_markup(reply_markup=await nutrients_markup(actor))

    return nav, router


__all__ = ["StCb", "build_stats_router"]
