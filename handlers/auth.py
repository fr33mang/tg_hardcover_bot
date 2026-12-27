"""Sign-in with Hardcover (OAuth Device Authorization Grant), sign-out, /start and /help."""

import asyncio
import logging
import time
from collections import defaultdict
from dataclasses import dataclass

from aiogram import Bot, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, ReplyKeyboardRemove

from api import HardcoverAPI, Unauthorized
from commands import set_user_commands
from config import OAUTH
from db import get_language
from hardcover.oauth import DeviceAuthorization, OAuthError
from i18n import get_text
from keyboards import bot_link_keyboard, login_keyboard, main_keyboard
from session import get_api, revoke, sign_in, sign_out

router = Router()


@dataclass
class PendingLogin:
    device: DeviceAuthorization
    deadline: float
    prompt: Message
    task: asyncio.Task | None = None
    approved: bool = False  # the tokens are here, only storing them is left


# sign-ins waiting for approval on hardcover.app, one per user
_pending: dict[int, PendingLogin] = {}
_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)


async def begin_login(message: Message, user_id: int, state: FSMContext, lang: str) -> None:
    """Send the sign-in button and wait for the approval in the background."""
    if message.chat.type != "private":
        # whoever approves is signed in as `user_id`: in a group that could be somebody else
        me = await message.bot.me()
        await message.answer(get_text("login_private_only", lang), reply_markup=bot_link_keyboard(me.username, lang))
        return
    await state.clear()
    async with _locks[user_id]:
        login = _pending.get(user_id)
        if login and login.approved:
            return  # the greeting is on its way
        if login:
            # keep the code: the user may have approved it already and just not heard from us yet
            await _drop(login.prompt)
            prompt = await _send_prompt(message, login.device, login.deadline, lang)
            if _pending.get(user_id) is login:
                login.prompt = prompt
            else:  # finished while we were sending: this code is spent
                await _drop(prompt)
            return
        try:
            device = await OAUTH.start_device()
        except Exception:
            logging.exception("Could not start a sign-in for user %s", user_id)
            await message.answer(get_text("login_unavailable", lang))
            return
        deadline = time.monotonic() + device.expires_in
        login = PendingLogin(device, deadline, await _send_prompt(message, device, deadline, lang))
        _pending[user_id] = login
        login.task = asyncio.create_task(_finish_login(message.bot, message.chat.id, user_id, lang, login))


async def _send_prompt(message: Message, device: DeviceAuthorization, deadline: float, lang: str) -> Message:
    minutes = max(1, round((deadline - time.monotonic()) / 60))
    return await message.answer(
        get_text("login_prompt", lang, code=device.user_code, minutes=minutes),
        reply_markup=login_keyboard(device.verification_uri_complete, lang),
        disable_web_page_preview=True,
        protect_content=True,  # a forwarded prompt would sign its sender in to the reader's account
    )


async def cancel_login(user_id: int, even_approved: bool = False) -> bool:
    """Stop waiting for the approval; True if there was something to stop."""
    async with _locks[user_id]:
        login = _pending.get(user_id)
        if not login or (login.approved and not even_approved):
            return False
        login.task.cancel()
        await asyncio.gather(login.task, return_exceptions=True)
        _pending.pop(user_id, None)  # a task cancelled before its first step never got to clean up
        await _drop(login.prompt)
        return True


async def _finish_login(bot: Bot, chat_id: int, user_id: int, lang: str, login: PendingLogin) -> None:
    """Wait for the approval, then store the session and greet the user."""
    token = None
    try:
        token = await OAUTH.wait_for_device(login.device)
        login.approved = True
        username = None
        try:
            username = ((await HardcoverAPI(token.access_token).get_me()) or {}).get("username")
        except Exception:  # the session is good anyway, the name is only for the greeting
            logging.exception("Could not load the profile of user %s", user_id)
        lang = await get_language(user_id) or lang  # may have changed while we were waiting
        await sign_in(user_id, token, username, lang)
        text = get_text("auth_success", lang, username=username) if username else get_text("already_authorized", lang)
        keyboard = main_keyboard(lang)
    except asyncio.CancelledError:
        if token:
            await revoke(user_id, token)
        raise
    except Exception as e:
        lang = await get_language(user_id) or lang
        code = e.code if isinstance(e, OAuthError) else None
        key = {"access_denied": "login_denied", "expired_token": "login_expired"}.get(code, "login_unavailable")
        if key == "login_unavailable":
            logging.exception("Sign-in of user %s failed", user_id)
            if token:
                await revoke(user_id, token)
        text, keyboard = get_text(key, lang), None
    finally:
        if _pending.get(user_id) is login:
            del _pending[user_id]

    await _drop(login.prompt)
    await bot.send_message(chat_id, text, reply_markup=keyboard)
    await set_user_commands(bot, chat_id, lang)


async def log_out(message: Message, user_id: int, state: FSMContext, lang: str) -> None:
    await state.clear()
    await cancel_login(user_id, even_approved=True)
    revoked = await sign_out(user_id)
    text = get_text("logged_out" if revoked else "logged_out_not_revoked", lang)
    await message.answer(text, reply_markup=ReplyKeyboardRemove(), disable_web_page_preview=True)


async def _drop(message: Message) -> None:
    try:
        await message.delete()
    except Exception:
        pass


async def _is_signed_in(user_id: int) -> bool:
    """Ask Hardcover, not only our DB: the user may have revoked access on the site."""
    api = await get_api(user_id)
    if not api:
        return False
    try:
        await api.get_me()
    except Unauthorized:
        return False
    except Exception:
        logging.warning("Could not check the session of user %s", user_id)
    return True


@router.message(Command("login"))
async def cmd_login(message: Message, state: FSMContext, lang: str):
    await greet_or_login(message, message.from_user.id, state, lang)


@router.message(Command("start"))
async def cmd_start(message: Message, state: FSMContext, lang: str):
    await greet_or_login(message, message.from_user.id, state, lang)


@router.message(Command("help"))
async def cmd_help(message: Message, state: FSMContext, lang: str):
    await greet_or_login(message, message.from_user.id, state, lang, "help_authorized")


async def greet_or_login(
    message: Message, user_id: int, state: FSMContext, lang: str, key: str = "already_authorized"
) -> None:
    """Start a sign-in only for those who need one; to switch accounts, sign out first."""
    await set_user_commands(message.bot, message.chat.id, lang)
    if await _is_signed_in(user_id):
        await message.answer(get_text(key, lang), reply_markup=main_keyboard(lang))
        return
    await begin_login(message, user_id, state, lang)


@router.message(Command("logout"))
async def cmd_logout(message: Message, state: FSMContext, lang: str):
    await log_out(message, message.from_user.id, state, lang)
