"""The /login handler flow with Telegram and Hardcover faked."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from handlers import auth
from hardcover.oauth import DeviceAuthorization, OAuthError, OAuthToken

DEVICE = DeviceAuthorization("dc", "ABCD-1234", "https://hardcover.app/link", "https://hardcover.app/link?c=1", 900, 5)


@pytest.fixture
def login(monkeypatch):
    bot = AsyncMock()
    prompt = SimpleNamespace(chat=SimpleNamespace(id=1), delete=AsyncMock())
    message = SimpleNamespace(bot=bot, answer=AsyncMock(return_value=prompt))
    env = SimpleNamespace(bot=bot, prompt=prompt, message=message, sign_in=AsyncMock(), state=AsyncMock())
    env.oauth = SimpleNamespace(start_device=AsyncMock(return_value=DEVICE), wait_for_device=AsyncMock())
    monkeypatch.setattr(auth, "OAUTH", env.oauth)
    monkeypatch.setattr(auth, "sign_in", env.sign_in)
    monkeypatch.setattr(auth, "set_user_commands", AsyncMock())
    monkeypatch.setattr(auth.HardcoverAPI, "get_me", AsyncMock(return_value={"username": "reader"}))
    auth._pending.clear()
    return env


def test_approved(login):
    token = OAuthToken("at", "rt", 1)
    login.oauth.wait_for_device.return_value = token

    async def scenario():
        await auth.begin_login(login.message, 42, login.state, "en")
        await auth._pending[42]

    asyncio.run(scenario())
    text, kb = login.message.answer.call_args.args[0], login.message.answer.call_args.kwargs["reply_markup"]
    assert "ABCD-1234" in text and kb.inline_keyboard[0][0].url == DEVICE.verification_uri_complete
    login.sign_in.assert_awaited_once_with(42, "at", "reader", "en", oauth=token)
    assert "@reader" in login.bot.send_message.call_args.args[1]
    login.prompt.delete.assert_awaited_once()


def test_denied(login):
    login.oauth.wait_for_device.side_effect = OAuthError("access_denied")

    async def scenario():
        await auth.begin_login(login.message, 42, login.state, "en")
        await auth._pending[42]

    asyncio.run(scenario())
    login.sign_in.assert_not_awaited()
    assert "not approved" in login.bot.send_message.call_args.args[1]


def test_second_login_replaces_the_first(login):
    async def forever(_):
        await asyncio.sleep(3600)

    login.oauth.wait_for_device.side_effect = forever

    async def scenario():
        await auth.begin_login(login.message, 42, login.state, "en")
        first = auth._pending[42]
        await asyncio.sleep(0)
        await auth.begin_login(login.message, 42, login.state, "en")
        await asyncio.sleep(0.01)
        assert first.cancelled() and auth._pending[42] is not first
        auth.cancel_login(42)

    asyncio.run(scenario())


def test_without_client_id_asks_for_a_key(login, monkeypatch):
    monkeypatch.setattr(auth, "OAUTH", None)
    asyncio.run(auth.begin_login(login.message, 42, login.state, "en", "start_welcome"))
    login.state.set_state.assert_awaited_once_with(auth.AuthStates.waiting_for_token)
    assert "API key" in login.message.answer.call_args.args[0]
