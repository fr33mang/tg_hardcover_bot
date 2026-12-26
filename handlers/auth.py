import asyncio
import logging

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message, ReplyKeyboardRemove

from api import HardcoverAPI
from callbacks import UseKeyCallback
from commands import set_user_commands
from config import HARDCOVER_SCOPES, OAUTH
from hardcover.oauth import DeviceAuthorization, OAuthError, OAuthUnavailable
from i18n import get_text
from keyboards import all_menu_texts, login_keyboard, main_keyboard, token_keyboard
from session import get_token, sign_in, sign_out

router = Router()


class AuthStates(StatesGroup):
    waiting_for_token = State()


async def _ask_for_token(message: Message, state: FSMContext, lang: str, text_key: str) -> None:
    """Explain how to get a key and wait for it: the next plain message is treated as the key."""
    await state.set_state(AuthStates.waiting_for_token)
    text = get_text(text_key, lang, scopes=" ".join(HARDCOVER_SCOPES))
    await message.answer(text, reply_markup=token_keyboard(lang), disable_web_page_preview=True)


# sign-ins waiting for approval on hardcover.app, one per user
_pending: dict[int, asyncio.Task] = {}


def cancel_login(user_id: int) -> None:
    task = _pending.pop(user_id, None)
    if task:
        task.cancel()


async def begin_login(
    message: Message, user_id: int, state: FSMContext, lang: str, key_text: str = "token_prompt"
) -> None:
    """Offer the OAuth button, or ask for an API key (with ``key_text``) if OAuth is not configured."""
    if not OAUTH:
        await _ask_for_token(message, state, lang, key_text)
        return
    await state.clear()
    cancel_login(user_id)
    try:
        device = await OAUTH.start_device()
    except (OAuthError, OAuthUnavailable):
        logging.exception("Could not start a sign-in for user %s", user_id)
        await message.answer(get_text("login_unavailable", lang))
        return
    prompt = await message.answer(
        get_text("login_prompt", lang, code=device.user_code, minutes=device.expires_in // 60),
        reply_markup=login_keyboard(device.verification_uri_complete, lang),
        disable_web_page_preview=True,
    )
    cancel_login(user_id)  # a double tap may have started another one while we were waiting
    task = asyncio.create_task(_finish_login(message.bot, prompt, user_id, lang, device))
    _pending[user_id] = task
    task.add_done_callback(lambda t: _pending.pop(user_id, None) if _pending.get(user_id) is t else None)


async def _finish_login(bot: Bot, prompt: Message, user_id: int, lang: str, device: DeviceAuthorization) -> None:
    """Wait for the approval in the background, then store the session and greet the user."""
    chat_id = prompt.chat.id
    try:
        token = await OAUTH.wait_for_device(device)
    except OAuthError as e:
        logging.info("Sign-in of user %s ended: %s", user_id, e)
        key = {"access_denied": "login_denied", "expired_token": "login_expired"}.get(e.code, "login_unavailable")
        await _drop(prompt)
        await bot.send_message(chat_id, get_text(key, lang))
        return
    except Exception:
        logging.exception("Sign-in of user %s failed", user_id)
        await _drop(prompt)
        await bot.send_message(chat_id, get_text("login_unavailable", lang))
        return

    username = None
    try:
        username = ((await HardcoverAPI(token.access_token).get_me()) or {}).get("username")
    except Exception:  # the session is good anyway, the name is only for the greeting
        logging.exception("Could not load the profile of user %s", user_id)
    await sign_in(user_id, token.access_token, username, lang, oauth=token)
    await _drop(prompt)
    text = get_text("auth_success", lang, username=username) if username else get_text("already_authorized", lang)
    await bot.send_message(chat_id, text, reply_markup=main_keyboard(lang))
    await set_user_commands(bot, chat_id, lang)


async def _drop(message: Message) -> None:
    try:
        await message.delete()
    except Exception:
        pass


@router.message(Command("login"))
async def cmd_login(message: Message, state: FSMContext, lang: str):
    await begin_login(message, message.from_user.id, state, lang)


@router.callback_query(UseKeyCallback.filter())
async def use_key(callback: CallbackQuery, state: FSMContext, lang: str):
    cancel_login(callback.from_user.id)
    await callback.answer()
    await _ask_for_token(callback.message, state, lang, "token_prompt")


@router.message(Command("start"))
async def cmd_start(message: Message, state: FSMContext, lang: str):
    if await get_token(message.from_user.id):
        await set_user_commands(message.bot, message.chat.id, lang)
        await message.answer(get_text("already_authorized", lang), reply_markup=main_keyboard(lang))
        return
    await begin_login(message, message.from_user.id, state, lang, "start_welcome")


@router.message(Command("help"))
async def cmd_help(message: Message, state: FSMContext, lang: str):
    if await get_token(message.from_user.id):
        await message.answer(get_text("help_authorized", lang), reply_markup=main_keyboard(lang))
        return
    await begin_login(message, message.from_user.id, state, lang, "start_welcome")


@router.message(Command("token"))
async def cmd_token(message: Message, command: CommandObject, state: FSMContext, lang: str):
    # both "/token <key>" and a bare "/token" followed by the key work
    if command.args:
        await _process_token(message, state, lang, command.args)
        return
    await _ask_for_token(message, state, lang, "token_prompt")


# a menu button tapped while we wait for a key is navigation, not a key
@router.message(AuthStates.waiting_for_token, F.text & ~F.text.startswith("/") & ~F.text.in_(all_menu_texts()))
async def token_message(message: Message, state: FSMContext, lang: str):
    await _process_token(message, state, lang, message.text)


async def _process_token(message: Message, state: FSMContext, lang: str, raw: str) -> None:
    token = raw.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()

    try:
        await message.delete()  # never leave the key in the chat history
    except Exception:
        pass

    if not token:
        await message.answer(get_text("token_empty", lang))
        return

    try:
        user = await HardcoverAPI(token).get_me()
    except Exception:
        logging.exception("Token check failed for user %s", message.from_user.id)
        await message.answer(get_text("token_invalid", lang), reply_markup=token_keyboard(lang))
        return
    if not user:
        await message.answer(get_text("token_invalid", lang), reply_markup=token_keyboard(lang))
        return

    await state.clear()
    username = user.get("username", "")
    cancel_login(message.from_user.id)
    await sign_in(message.from_user.id, token, username, lang)
    await set_user_commands(message.bot, message.chat.id, lang)
    await message.answer(get_text("auth_success", lang, username=username), reply_markup=main_keyboard(lang))


@router.message(Command("logout"))
async def cmd_logout(message: Message, state: FSMContext, lang: str):
    await state.clear()
    cancel_login(message.from_user.id)
    await sign_out(message.from_user.id)
    await message.answer(get_text("logged_out", lang), reply_markup=ReplyKeyboardRemove())
