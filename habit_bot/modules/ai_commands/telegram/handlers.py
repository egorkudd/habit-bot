"""Команды текстом в Telegram (раздел 3.10, 3.12): любой текст, который не ответ в текущем вводе, и «✍️ Текстом» →
карточка «Понял так» с «✅ Выполнить всё», «✏️ Исправить», «Убрать N», «✕ Отмена»; вопрос с вариантами кнопками;
итог с «↩️ Отменить всё» (10 минут). Режим заполнения — до 4000 символов, группы и постраничный просмотр."""

from __future__ import annotations

import html
import io
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import date

from aiogram import Bot, F, Router
from aiogram.filters import StateFilter
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from habit_bot.channels.telegram.dialogs.fsm import start_dialog
from habit_bot.channels.telegram.ui import trail
from habit_bot.channels.telegram.ui.callbacks import CancelCb, MenuCb
from habit_bot.channels.telegram.ui.layout import fit_rows, inline
from habit_bot.channels.telegram.ui.screens import Screens
from habit_bot.kernel.errors import AppError
from habit_bot.kernel.errors.catalog import user_message
from habit_bot.kernel.identity import Actor
from habit_bot.modules.ai_commands.domain.actions import MAX_IMPORT_BYTES
from habit_bot.modules.ai_commands.planner import GROUPS
from habit_bot.modules.ai_commands.usecases import FILL, IMPORT, TEXT, CommandView, TextCommands, summary

TEXT_KEY = "text"
FILL_KEY = "fill"
PAGE = 10
TEXT_PROMPT = ("✍️ Напишите обычным текстом, что записать или исправить. Например: «вчера на обед 2 бедра, а коктейль "
               "сегодня удали», «глаза сделал 2 раза», «пробежал 5,2 км за 28:40». Ничего не запишу без "
               "подтверждения.")
FILL_PROMPT = ("🤖 Вставьте текстом то, что у вас уже есть: рецепты с КБЖУ и ценой, цели КБЖУ с датами, набор "
               "зарядки, свои привычки, личные цели, прошлые записи — до 4000 символов за раз, длинное — несколькими "
               "импортами. Покажу, как понял, и запишу только после подтверждения.")
IMPORT_TITLE = ("📥 Импорт данных. Как загрузить?\n"
                "🤖 С ИИ — пишете как удобно, модель разбирает текст.\n"
                "📋 Готовые действия — список действий в JSON (без модели), например подготовленный заранее.")
IMPORT_PROMPT = ("📋 Пришлите готовые действия в JSON — сообщением (до 4096 знаков) или файлом .json / .txt "
                 f"(до {MAX_IMPORT_BYTES // 1000} КБ). Формат — README, раздел «Импорт». Покажу, как понял, и запишу "
                 "только после «✅ Выполнить всё».")
GROUPED = (FILL, IMPORT)  # длинные списки: группы и страницы по 10
FIX_PROMPT = "✏️ Напишите, что поправить, — разберу заново с учётом прошлого."
DayCard = Callable[[Actor, date], Awaitable[str]]


class AiCb(CallbackData, prefix="ai"):
    o: int
    t: int
    a: str
    v: str


class AiInput(StatesGroup):
    text = State()     # после «✍️ Текстом»
    fill = State()     # «📥 Импорт» → «🤖 С ИИ»
    importing = State()  # «📥 Импорт» → «📋 Готовые действия»
    correct = State()  # «✏️ Исправить»


def preview(lines: list[str], limit: int = PAGE) -> list[str]:
    """Короткий список для предпросмотра и отчёта, чтобы сохранить кнопки под сообщением."""
    shown = [line if len(line) <= 120 else f"{line[:119]}…" for line in lines[:limit]]
    if len(lines) > limit:
        shown.append(f"… и ещё {len(lines) - limit}.")
    return shown


def card_text(view: CommandView, page: int = 0) -> str:
    """«Понял так: 1. ➕ 24.10 Еда: …»; в заполнении — группы и страница по 10 пунктов."""
    lines = ["Понял так:"]
    ops = list(view.ops)
    if view.mode in GROUPED:  # раздел 3.12: карточка сгруппирована по видам — «Рецепты: 4 · Цели: 2»
        groups = Counter(GROUPS.get(op["group"], op["group"]) for op in ops)
        lines.append(" · ".join(f"{g}: {n}" for g, n in groups.items()))
        if len(ops) > PAGE:
            lines.append(f"Страница {page + 1} из {(len(ops) + PAGE - 1) // PAGE}")
    start = page * PAGE if view.mode in GROUPED else 0
    shown = ops[start: start + PAGE] if view.mode in GROUPED else ops
    numbered = [f"{i}. {op['line']}" for i, op in enumerate(shown, start + 1)]
    lines += preview(numbered) if view.mode in GROUPED else numbered
    if view.skipped:
        lines.append("")
        lines.append("Не выполню:")
        lines += preview([f"• {s}" for s in view.skipped], limit=8)
    return "\n".join(lines)


def build_ai_router(commands: TextCommands, screens: Screens, day_card: Callable[[], DayCard | None],
                    save_recipe_button: Callable[[Actor, str, str], InlineKeyboardButton] | None = None,
                    ) -> tuple[Router, Router]:
    router = Router(name="ai_commands")

    def btn(actor: Actor, text: str, action: str, value: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(text=text, callback_data=AiCb(o=actor.user_id, t=0, a=action, v=value).pack())

    def card_markup(actor: Actor, view: CommandView, page: int = 0) -> InlineKeyboardMarkup:
        cid = view.public_id
        rows = [[btn(actor, "✅ Выполнить всё", "run", cid),
                 *([btn(actor, "✏️ Исправить", "fix", cid)] if view.mode != IMPORT else [])]]  # исправляет модель
        ops = list(view.ops)
        start = page * PAGE if view.mode in GROUPED else 0
        visible = ops[start: start + PAGE] if view.mode in GROUPED else ops
        drops = [btn(actor, f"{'Пропустить' if op.get('duplicate') else 'Убрать'} {i}", "drop", f"{cid}_{i}")
                 for i, op in enumerate(visible, start + 1)] if len(ops) > 1 else []
        rows += fit_rows(drops, 4)
        groups = list(dict.fromkeys(op["group"] for op in ops))
        if view.mode in GROUPED and (len(ops) > PAGE or len(groups) > 1):
            rows += fit_rows([btn(actor, f"Убрать «{GROUPS.get(g, g)}»", "dropg", f"{cid}_{g}") for g in groups])
            pages = (len(ops) + PAGE - 1) // PAGE
            nav = []
            if page > 0:
                nav.append(btn(actor, "◀ Назад", "page", f"{cid}_{page - 1}"))
            if page + 1 < pages:
                nav.append(btn(actor, "Дальше ▶", "page", f"{cid}_{page + 1}"))
            if nav:
                rows.append(nav)
        rows.append([btn(actor, "✕ Отмена", "cancel", cid)])
        return inline(rows)

    async def show(bot: Bot, chat_id: int, actor: Actor, view: CommandView) -> None:
        if view.question and not view.ops:
            options = view.question["options"]
            rows = fit_rows([btn(actor, o, "ans", f"{view.public_id}_{i}") for i, o in enumerate(options)])
            rows.append([btn(actor, "✕ Отмена", "cancel", view.public_id)])
            await bot.send_message(chat_id, view.question["text"], reply_markup=inline(rows))
            return
        if not view.ops:  # всё отброшено при проверке
            await bot.send_message(chat_id, card_text(view).replace("Понял так:\n", "", 1).strip())
            return
        await bot.send_message(chat_id, card_text(view), reply_markup=card_markup(actor, view))

    async def parse(bot: Bot, chat_id: int, actor: Actor, text: str, mode: str,
                    previous: str | None = None) -> None:
        try:
            view = await commands.parse(actor, text, mode=mode, previous=previous)
        except AppError as err:
            await bot.send_message(chat_id, err.user_text())
            return
        await show(bot, chat_id, actor, view)

    # --- «✍️ Текстом» (старая кнопка «Ещё»; фразы можно писать сразу) ---
    @router.callback_query(MenuCb.filter(F.k == TEXT_KEY))
    async def open_input(query: CallbackQuery, callback_data: MenuCb, bot: Bot, actor: Actor,
                         state: FSMContext) -> None:
        await screens.close_buttons(query)
        if not commands.available:
            await screens.home(bot, query.from_user.id, actor, user_message("LLM-OFF"))
            return
        token = await start_dialog(state, AiInput.text)
        cancel = InlineKeyboardButton(text="✕ Отмена", callback_data=CancelCb(o=actor.user_id, t=token).pack())
        await bot.send_message(query.from_user.id, TEXT_PROMPT, reply_markup=inline([[cancel]]))

    # --- «📥 Импорт»: с ИИ или готовые действия (правки 1.0.3) ---
    @router.callback_query(MenuCb.filter(F.k == FILL_KEY))
    async def open_import(query: CallbackQuery, bot: Bot, actor: Actor) -> None:
        await screens.close_buttons(query)
        await bot.send_message(query.from_user.id, IMPORT_TITLE, reply_markup=inline([
            [btn(actor, "🤖 С ИИ", "imp", "ai"), btn(actor, "📋 Готовые действия", "imp", "json")]]))

    @router.callback_query(AiCb.filter(F.a == "imp"))
    async def choose_import(query: CallbackQuery, callback_data: AiCb, bot: Bot, actor: Actor,
                            state: FSMContext) -> None:
        await screens.close_buttons(query)
        ai = callback_data.v == "ai"
        if ai and not commands.available:
            await screens.home(bot, query.from_user.id, actor, user_message("LLM-OFF"))
            return
        token = await start_dialog(state, AiInput.fill if ai else AiInput.importing)
        cancel = InlineKeyboardButton(text="✕ Отмена", callback_data=CancelCb(o=actor.user_id, t=token).pack())
        await bot.send_message(query.from_user.id, FILL_PROMPT if ai else IMPORT_PROMPT,
                               reply_markup=inline([[cancel]]))

    async def import_text(bot: Bot, chat_id: int, actor: Actor, state: FSMContext, payload: str) -> None:
        try:
            view = await commands.import_actions(actor, payload)
        except AppError as err:  # ввод остаётся: можно прислать исправленное
            await bot.send_message(chat_id, err.user_text())
            return
        await state.clear()
        await show(bot, chat_id, actor, view)

    @router.message(StateFilter(AiInput.importing), F.text)
    async def import_typed(message: Message, bot: Bot, actor: Actor, state: FSMContext) -> None:
        await import_text(bot, message.chat.id, actor, state, message.text or "")

    @router.message(StateFilter(AiInput.importing), F.document)
    async def import_file(message: Message, bot: Bot, actor: Actor, state: FSMContext) -> None:
        document = message.document
        assert document is not None
        if (document.file_size or 0) > MAX_IMPORT_BYTES:
            await bot.send_message(message.chat.id, AppError(
                "INPUT-IMPORT", reason=f"файл больше {MAX_IMPORT_BYTES // 1000} КБ — разбейте на части").user_text())
            return
        buffer = io.BytesIO()
        await bot.download(document, destination=buffer)
        try:
            payload = buffer.getvalue().decode("utf-8-sig")
        except UnicodeDecodeError:
            await bot.send_message(message.chat.id, AppError(
                "INPUT-IMPORT", reason="файл не текстовый (нужен UTF-8)").user_text())
            return
        await import_text(bot, message.chat.id, actor, state, payload)

    @router.message(StateFilter(AiInput.text, AiInput.fill), F.text)
    async def typed(message: Message, bot: Bot, actor: Actor, state: FSMContext, raw_state: str | None) -> None:
        mode = FILL if raw_state == AiInput.fill.state else TEXT
        await state.clear()
        await parse(bot, message.chat.id, actor, message.text or "", mode)

    # --- карточка ---
    async def own(query: CallbackQuery, bot: Bot, actor: Actor, command_id: str) -> CommandView | None:
        view = await commands.command(actor, command_id)
        if view is None or view.status != "pending":
            await screens.refuse_button(bot, query, actor, "UI-STALE")
            return None
        return view

    def split(value: str) -> tuple[str, str]:
        command_id, _, rest = value.partition("_")
        return command_id, rest

    @router.callback_query(AiCb.filter(F.a == "run"))
    async def run(query: CallbackQuery, callback_data: AiCb, bot: Bot, actor: Actor) -> None:
        if await own(query, bot, actor, callback_data.v) is None:
            return
        await screens.close_buttons(query)
        executed = await commands.execute(actor, callback_data.v)
        if executed is None:  # pragma: no cover — гонка двух одновременных нажатий: второе уже ничего не делает
            return
        done = executed.done
        lines = ["Готово:", *preview([f"{i}. {line}" for i, line in enumerate(done.lines, 1)])]
        if done.failed:
            lines += ["", "Не получилось:", *preview([f"• {f}" for f in done.failed], limit=8)]
        rows = [[btn(actor, "↩️ Отменить всё", "undo", callback_data.v)]]
        if save_recipe_button is not None:
            rows += [[save_recipe_button(actor, entry_id, name)] for entry_id, name in done.approx[:PAGE]]
        render = day_card()
        card = ""
        if render is not None and executed.days:
            card = "\n" + await render(actor, executed.days[-1])
        if query.message is not None:
            trail.discard(query.message.message_id)
        trail.result()
        await bot.send_message(query.from_user.id, html.escape("\n".join(lines)) + card, parse_mode="HTML",
                               reply_markup=inline(rows))

    @router.callback_query(AiCb.filter(F.a == "undo"))
    async def undo(query: CallbackQuery, callback_data: AiCb, bot: Bot, actor: Actor) -> None:
        count = await commands.undo_all(actor, callback_data.v)
        if count is None:
            await screens.close_buttons(query, toast="Отменить можно только в течение 10 минут")
            return
        await screens.close_buttons(query)
        trail.result()
        await bot.send_message(query.from_user.id, f"↩️ Отменено, данные как было (действий: {count}).")

    @router.callback_query(AiCb.filter(F.a.in_({"drop", "dropg"})))
    async def drop(query: CallbackQuery, callback_data: AiCb, bot: Bot, actor: Actor) -> None:
        command_id, rest = split(callback_data.v)
        view = await own(query, bot, actor, command_id)
        if view is None:
            return
        if callback_data.a == "drop":
            indexes = [int(rest)] if rest.isdigit() else []
        else:
            indexes = [i for i, op in enumerate(view.ops, 1) if op["group"] == rest]
        updated = await commands.drop(actor, command_id, indexes)
        await query.answer()
        if updated is None or not updated.ops:
            await screens.close_buttons(query)
            await screens.home(bot, query.from_user.id, actor, "Все пункты убраны — ничего не записано.")
            return
        if isinstance(query.message, Message):
            await query.message.edit_text(card_text(updated), reply_markup=card_markup(actor, updated))

    @router.callback_query(AiCb.filter(F.a == "page"))
    async def page(query: CallbackQuery, callback_data: AiCb, bot: Bot, actor: Actor) -> None:
        command_id, rest = split(callback_data.v)
        view = await own(query, bot, actor, command_id)
        if view is None:
            return
        await query.answer()
        number = int(rest) if rest.isdigit() else 0
        if isinstance(query.message, Message):
            await query.message.edit_text(card_text(view, number), reply_markup=card_markup(actor, view, number))

    @router.callback_query(AiCb.filter(F.a == "cancel"))
    async def cancel(query: CallbackQuery, callback_data: AiCb, bot: Bot, actor: Actor) -> None:
        await commands.cancel(actor, callback_data.v)
        await screens.close_buttons(query)
        trail.clean()
        await screens.home(bot, query.from_user.id, actor, "Отменено, ничего не записано.")

    @router.callback_query(AiCb.filter(F.a == "fix"))
    async def fix(query: CallbackQuery, callback_data: AiCb, bot: Bot, actor: Actor, state: FSMContext) -> None:
        if await own(query, bot, actor, callback_data.v) is None:
            return
        await screens.close_buttons(query)
        token = await start_dialog(state, AiInput.correct)
        await state.update_data(command=callback_data.v)
        cancel_button = InlineKeyboardButton(text="✕ Отмена", callback_data=CancelCb(o=actor.user_id, t=token).pack())
        await bot.send_message(query.from_user.id, FIX_PROMPT, reply_markup=inline([[cancel_button]]))

    @router.message(StateFilter(AiInput.correct), F.text)
    async def corrected(message: Message, bot: Bot, actor: Actor, state: FSMContext) -> None:
        command_id = (await state.get_data()).get("command", "")
        await state.clear()
        previous = await commands.command(actor, command_id)
        if previous is None:  # pragma: no cover — ввод уточнения без команды в состоянии
            raise AppError("UI-STALE")
        await commands.cancel(actor, command_id)
        await parse(bot, message.chat.id, actor, f"{previous.text}\nУточнение: {message.text or ''}", previous.mode,
                    previous=summary(previous.ops))

    @router.callback_query(AiCb.filter(F.a == "ans"))
    async def answer(query: CallbackQuery, callback_data: AiCb, bot: Bot, actor: Actor) -> None:
        command_id, rest = split(callback_data.v)
        view = await own(query, bot, actor, command_id)
        if view is None or not view.question:
            return
        options = view.question["options"]
        index = int(rest) if rest.isdigit() and int(rest) < len(options) else 0
        await screens.close_buttons(query)
        await commands.cancel(actor, command_id)
        await parse(bot, query.from_user.id, actor,
                    f"{view.text}\nОтвет на вопрос «{view.question['text']}»: {options[index]}", view.mode)

    # --- любой текст, который не ответ в текущем вводе: отдельный роутер, последним перед «Не понял» — сначала все
    # состояния ввода модулей. Без ключа модели не срабатывает — отвечает обычная подсказка с меню ---
    free = Router(name="ai_free_text")

    @free.message(F.text, F.func(lambda m: commands.available and not (m.text or "").startswith("/")))
    async def free_text(message: Message, bot: Bot, actor: Actor, state: FSMContext) -> None:
        await state.clear()
        await parse(bot, message.chat.id, actor, message.text or "", TEXT)

    return router, free


__all__ = ["AiCb", "build_ai_router", "card_text"]
