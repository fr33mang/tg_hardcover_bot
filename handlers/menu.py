"""The reply keyboard (global navigation) and the settings screen behind ⚙️."""

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from callbacks import MoreCallback
from db import set_nav_context
from handlers.auth import greet_or_login, log_out
from handlers.import_csv import ImportStates
from handlers.language import language_keyboard
from handlers.shelves import render_library, render_shelf
from i18n import error_text, get_text
from keyboards import (
    MENU_LIBRARY,
    MENU_MORE,
    MENU_READING,
    MENU_SEARCH,
    menu_texts,
    more_keyboard,
)
from screen import show_screen
from session import get_api

router = Router()

READING_STATUS_ID = 2


@router.message(F.text.in_(menu_texts(MENU_READING)))
async def menu_reading(message: Message, state: FSMContext, lang: str):
    await state.clear()
    api = await get_api(message.from_user.id)
    if not api:
        await message.answer(get_text("auth_required", lang))
        return
    try:
        screen = await render_shelf(api, lang, READING_STATUS_ID, 0)
    except Exception as e:
        await message.answer(error_text(e, lang))
        return
    await set_nav_context(message.from_user.id, {"kind": "shelf", "id": READING_STATUS_ID, "offset": 0})
    if screen is None:
        await show_screen(get_text("reading_empty", lang), None, message=message)
        return
    await show_screen(*screen, message=message)


@router.message(F.text.in_(menu_texts(MENU_LIBRARY)))
async def menu_library(message: Message, state: FSMContext, lang: str):
    await state.clear()
    api = await get_api(message.from_user.id)
    if not api:
        await message.answer(get_text("auth_required", lang))
        return
    try:
        text, kb = await render_library(api, lang)
    except Exception as e:
        await message.answer(error_text(e, lang))
        return
    await set_nav_context(message.from_user.id, None)
    await show_screen(text, kb, message=message)


@router.message(F.text.in_(menu_texts(MENU_SEARCH)))
async def menu_search(message: Message, state: FSMContext, lang: str):
    await state.clear()
    await message.answer(get_text("search_prompt", lang))


@router.message(F.text.in_(menu_texts(MENU_MORE)))
async def menu_more(message: Message, state: FSMContext, lang: str):
    await state.clear()
    await show_screen(get_text("more_title", lang), more_keyboard(lang), message=message)


@router.callback_query(MoreCallback.filter(F.action == "language"))
async def more_language(callback: CallbackQuery, lang: str):
    await show_screen(get_text("language_choose", lang), language_keyboard(lang), callback=callback)
    await callback.answer()


@router.callback_query(MoreCallback.filter(F.action == "import"))
async def more_import(callback: CallbackQuery, state: FSMContext, lang: str):
    if not await get_api(callback.from_user.id):
        await callback.message.answer(get_text("auth_required", lang))
        await callback.answer()
        return
    await state.set_state(ImportStates.waiting_for_file)
    await callback.message.answer(get_text("import_prompt", lang))
    await callback.answer()


@router.callback_query(MoreCallback.filter(F.action == "login"))
async def more_login(callback: CallbackQuery, state: FSMContext, lang: str):
    await callback.answer()
    await greet_or_login(callback.message, callback.from_user.id, state, lang)


@router.callback_query(MoreCallback.filter(F.action == "logout"))
async def more_logout(callback: CallbackQuery, state: FSMContext, lang: str):
    await callback.answer()
    await log_out(callback.message, callback.from_user.id, state, lang)
