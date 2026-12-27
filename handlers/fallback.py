"""Last router: buttons and commands nothing else handles, e.g. left over from an older version."""

from aiogram import F, Router
from aiogram.types import CallbackQuery, Message

from i18n import get_text

router = Router()


@router.callback_query()
async def unknown_button(callback: CallbackQuery, lang: str):
    await callback.answer(get_text("button_outdated", lang), show_alert=True)


@router.message(F.chat.type == "private", F.text.startswith("/"))
async def unknown_command(message: Message, lang: str):
    await message.answer(get_text("unknown_command", lang))
