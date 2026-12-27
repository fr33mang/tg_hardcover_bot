"""Sign-in and signed-out behaviour through the real dispatcher, with Telegram and Hardcover faked."""

import asyncio
import io
import json
import time
from datetime import datetime

import httpx
import pytest
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.methods import (
    AnswerCallbackQuery,
    AnswerInlineQuery,
    DeleteMessage,
    GetMe,
    SendMessage,
)
from aiogram.types import CallbackQuery, Chat, InlineQuery, Message, Update, User

import api
import bot as bot_module
import db
import session
from handlers import auth, import_csv
from handlers.book import ProgressStates
from hardcover.oauth import (
    DeviceAuthorization,
    OAuthError,
    OAuthToken,
    OAuthUnavailable,
)

USER, GROUP = 42, -100
WEEK = 7 * 24 * 3600
dispatcher = bot_module.build_dispatcher()


class FakeTelegram(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []
        self.ids = {}  # code -> ids of the prompts showing it
        self.on_send = None  # runs while a message is on its way

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, GetMe):
            return User(id=1, is_bot=True, first_name="bot", username="the_bot")
        if isinstance(method, SendMessage):
            if self.on_send:
                hook, self.on_send = self.on_send, None
                await hook()
            chat = Chat(id=method.chat_id, type="private" if method.chat_id > 0 else "supergroup")
            message_id = len(self.calls) + 1000
            if "CODE-1" in method.text:
                self.ids.setdefault("CODE-1", []).append(message_id)
            return Message(message_id=message_id, date=datetime.now(), chat=chat).as_(bot)
        return True

    async def stream_content(self, *a, **k):
        yield b""

    async def close(self):
        pass


class FakeHardcover:
    """OAuth endpoints plus the GraphQL API; `dead` holds the refresh tokens of revoked sessions."""

    def __init__(self):
        self.started, self.waits, self.revoked, self.dead = 0, {}, [], set()
        self.revoke_error = None
        self.revoke_gate = None
        self.refreshes = 0
        self.expired = set()  # access tokens to renew: rejected although their session is alive
        self.rejected = set()  # the same, but a refresh fails with an outage
        self.profile_gate = None
        self.on_query = None  # runs before a GraphQL request is answered
        self.hits = []
        self.parked = {}  # background task -> "may it go on?"

    async def start_device(self):
        self.started += 1
        code = f"CODE-{self.started}"
        self.waits[code] = asyncio.get_running_loop().create_future()
        return DeviceAuthorization(code, code, "https://hc/link", f"https://hc/link?{code}", 900, 5)

    async def wait_for_device(self, device):
        future = self.waits[device.user_code]
        self.parked[asyncio.current_task()] = future.done
        return await future

    def approve(self, n=1):
        self.waits[f"CODE-{n}"].set_result(token(n))

    async def refresh(self, refresh_token):
        self.refreshes += 1
        if refresh_token in self.dead:
            raise OAuthError("invalid_grant")
        if self.expired:
            return token(2)
        raise OAuthUnavailable("503")

    async def revoke(self, refresh_token):
        if self.revoke_error:
            raise self.revoke_error
        if self.revoke_gate:
            await self.revoke_gate.wait()
        self.revoked.append(refresh_token)

    async def graphql(self, request):
        if self.profile_gate:
            self.parked[asyncio.current_task()] = self.profile_gate.is_set
            await self.profile_gate.wait()
        query = json.loads(request.content)["query"]
        if self.on_query:
            await self.on_query(query)
        bearer = request.headers["Authorization"].removeprefix("Bearer ")
        if bearer in self.expired | self.rejected or bearer.replace("at", "rt") in self.dead:
            return httpx.Response(401, json={"error": "invalid_token"})
        if "search(" in query:
            return httpx.Response(200, json={"data": {"search": {"results": {"hits": self.hits, "found": 0}}}})
        return httpx.Response(200, json={"data": {"me": [{"username": "reader", "id": 1}]}})


def token(n=1, left=WEEK):
    return OAuthToken(f"at{n}", f"rt{n}", int(time.time()) + left)


class World:
    def __init__(self, hardcover):
        self.hc, self.tg = hardcover, FakeTelegram()
        self.bot = Bot("1:test", session=self.tg, default=DefaultBotProperties(parse_mode="HTML"))
        self.n = 0

    async def _feed(self, **event):
        self.n += 1
        await dispatcher.feed_update(self.bot, Update(update_id=self.n, **event))
        await settle(self.hc)

    async def say(self, text, chat=USER, lang="en"):
        chat = Chat(id=chat, type="private" if chat > 0 else "supergroup")
        user = User(id=USER, is_bot=False, first_name="u", language_code=lang)
        await self._feed(
            message=Message(message_id=self.n + 1, date=datetime.now(), chat=chat, from_user=user, text=text)
        )

    async def tap(self, data, lang="en"):
        user = User(id=USER, is_bot=False, first_name="u", language_code=lang)
        msg = Message(message_id=5, date=datetime.now(), chat=Chat(id=USER, type="private"))
        await self._feed(
            callback_query=CallbackQuery(id="1", from_user=user, chat_instance="c", data=data, message=msg)
        )

    async def inline(self, query):
        user = User(id=USER, is_bot=False, first_name="u", language_code="en")
        await self._feed(inline_query=InlineQuery(id="1", from_user=user, query=query, offset=""))

    def sent(self, kind=SendMessage):
        return [c for c in self.tg.calls if isinstance(c, kind)]

    @property
    def last(self):
        return self.sent()[-1]


async def settle(hc):
    """Let background sign-ins run until each is finished or waits for the scenario to act."""

    def busy():
        logins = [t for t in asyncio.all_tasks() if t.get_coro().__name__ == "_finish_login"]
        return any(hc.parked.get(t, lambda: True)() for t in logins)

    async with asyncio.timeout(10):
        while busy():
            await asyncio.sleep(0.001)


@pytest.fixture
def play(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_PATH", str(tmp_path / "bot.db"))
    for cache in (db._lang_cache, session._locks, session._retry_at, session._generation, auth._locks, auth._pending):
        cache.clear()

    def run(scenario):
        hc = FakeHardcover()
        monkeypatch.setattr(auth, "OAUTH", hc)
        monkeypatch.setattr(session, "OAUTH", hc)
        real = httpx.AsyncClient
        monkeypatch.setattr(api.httpx, "AsyncClient", lambda **k: real(transport=httpx.MockTransport(hc.graphql), **k))

        async def main():
            await db.init_db()
            await dispatcher.storage.close()
            world = World(hc)
            await world_reset(world)
            await scenario(world)

        asyncio.run(main())
        monkeypatch.setattr(api.httpx, "AsyncClient", real)

    return run


async def world_reset(world):
    await dispatcher.fsm.get_context(world.bot, USER, USER).clear()


def test_sign_in(play):
    async def scenario(w):
        await w.say("/start")
        prompt = w.last
        assert "CODE-1" in prompt.text and prompt.protect_content
        assert prompt.reply_markup.inline_keyboard[0][0].url == "https://hc/link?CODE-1"
        w.hc.approve()
        await settle(w.hc)
        assert "@reader" in w.last.text and await session.get_token(USER) == "at1"
        assert not auth._pending and w.sent(DeleteMessage)

    play(scenario)


@pytest.mark.parametrize("code, words", [("access_denied", "not approved"), ("expired_token", "timed out")])
def test_sign_in_refused(play, code, words):
    async def scenario(w):
        await w.say("/login")
        w.hc.waits["CODE-1"].set_exception(OAuthError(code))
        await settle(w.hc)
        assert words in w.last.text and await session.get_token(USER) is None and not auth._pending

    play(scenario)


@pytest.mark.parametrize("command", ["/login", "/start", "/help"])
def test_no_sign_in_from_a_group(play, command):
    async def scenario(w):
        await w.say(command, chat=GROUP)
        assert w.hc.started == 0 and "private chat" in w.last.text
        assert w.last.reply_markup.inline_keyboard[0][0].url == "https://t.me/the_bot?start=login"

    play(scenario)


def test_asking_again_keeps_the_same_code(play):
    async def scenario(w):
        await asyncio.gather(w.say("/start"), w.say("/start"))
        await w.say("/login")
        assert w.hc.started == 1 and "CODE-1" in w.last.text
        assert len(w.sent(DeleteMessage)) == 2  # older prompts are gone
        w.hc.approve()
        await settle(w.hc)
        assert await session.get_token(USER) == "at1"

    play(scenario)


def test_start_while_the_sign_in_is_finishing(play):
    async def scenario(w):
        await w.say("/start")
        w.hc.profile_gate = asyncio.Event()
        w.hc.approve()
        await settle(w.hc)
        await w.say("/start")
        w.hc.profile_gate.set()
        await settle(w.hc)
        assert w.hc.started == 1 and await session.get_token(USER) == "at1" and "@reader" in w.last.text

    play(scenario)


def test_logout_while_the_sign_in_is_finishing(play):
    async def scenario(w):
        await w.say("/start")
        w.hc.profile_gate = asyncio.Event()
        w.hc.approve()
        await settle(w.hc)
        await w.say("/logout")
        w.hc.profile_gate.set()
        await settle(w.hc)
        assert w.hc.revoked == ["rt1"] and await session.get_token(USER) is None
        assert "Signed out" in w.last.text

    play(scenario)


def test_cancel_stops_a_pending_sign_in(play):
    async def scenario(w):
        await w.say("/login")
        await w.say("/cancel")
        assert w.last.text == "Cancelled." and not auth._pending
        await w.say("/cancel")
        assert "othing" in w.last.text or "o active" in w.last.text

    play(scenario)


def test_language_changed_during_sign_in_wins(play):
    async def scenario(w):
        await w.say("/start", lang="es")
        await w.tap("lang:en", lang="es")
        w.hc.approve()
        await settle(w.hc)
        assert "Signed in as" in w.last.text and await db.get_language(USER) == "en"

    play(scenario)


@pytest.mark.parametrize("revoked", [False, True])
@pytest.mark.parametrize("ask", [lambda w: w.say("/login"), lambda w: w.tap("more:login")], ids=["command", "button"])
def test_login_starts_only_without_a_live_session(play, ask, revoked):
    async def scenario(w):
        await session.sign_in(USER, token(9), "reader", "en")
        if revoked:
            w.hc.dead.add("rt9")
        await ask(w)
        assert w.hc.started == revoked and ("CODE-1" if revoked else "already signed in") in w.last.text

    play(scenario)


def test_signing_in_again_ends_the_previous_session(play):
    async def scenario(w):
        await w.say("/login")
        await session.sign_in(USER, token(9), "reader", "en")
        w.hc.approve()
        await settle(w.hc)
        assert w.hc.revoked == ["rt9"] and await session.get_token(USER) == "at1"

    play(scenario)


def test_logout_admits_when_revoking_failed(play):
    async def scenario(w):
        await session.sign_in(USER, token(), "reader", "en")
        w.hc.revoke_error = OAuthUnavailable("503")
        await w.say("/logout")
        assert "authorized-apps" in w.last.text and await session.get_token(USER) is None

    play(scenario)


def test_signed_out_user_is_always_answered(play):
    async def scenario(w):
        await w.say("dune")
        assert "/login" in w.last.text
        await w.say("/token")
        assert "/help" in w.last.text
        await w.tap("more:token")
        assert "outdated" in w.sent(AnswerCallbackQuery)[-1].text
        n = len(w.sent())
        await w.say("just chatting", chat=GROUP)
        assert len(w.sent()) == n

    play(scenario)


@pytest.mark.parametrize("action", ["/library", "dune"])
def test_access_revoked_on_the_site(play, action):
    async def scenario(w):
        await session.sign_in(USER, token(), "reader", "en")
        w.hc.dead.add("rt1")
        await w.say(action)
        assert w.last.text == "Please sign in first: /login" and await session.get_token(USER) is None

    play(scenario)


def test_rejected_token_is_renewed_and_the_request_repeated(play):
    async def scenario(w):
        await session.sign_in(USER, token(), "reader", "en")
        w.hc.expired.add("at1")
        await w.say("dune")
        assert w.last.text == "No books found." and await session.get_token(USER) == "at2"

    play(scenario)


def test_start_and_inline_after_access_was_revoked(play):
    async def scenario(w):
        await session.sign_in(USER, token(), "reader", "en")
        w.hc.dead.add("rt1")
        await w.inline("dune")
        assert w.sent(AnswerInlineQuery)[-1].switch_pm_parameter == "start"
        await session.sign_in(USER, token(), "reader", "en")
        await w.say("/start")
        assert "CODE-1" in w.last.text

    play(scenario)


def test_outage_during_a_refresh_is_not_a_sign_out(play):
    async def scenario(w):
        await session.sign_in(USER, token(left=-1), "reader", "en")
        w.hc.rejected.add("at1")
        await w.say("dune")
        assert "unavailable" in w.last.text and w.hc.refreshes == 1
        await w.say("/start")
        assert "already signed in" in w.last.text and w.hc.started == 0
        assert await db.get_oauth_token(USER) is not None

    play(scenario)


def test_a_client_never_moves_to_another_account(play):
    async def scenario(w):
        await session.sign_in(USER, token(1), "reader", "en")
        importing = await session.get_api(USER)
        await session.sign_in(USER, token(2), "other", "en")
        w.hc.dead.add("rt1")
        with pytest.raises(api.Unauthorized):
            await importing.get_me()
        assert importing.token == "at1" and await session.get_token(USER) == "at2"

    play(scenario)


def test_no_spent_prompt_after_the_greeting(play):
    async def scenario(w):
        await w.say("/start")

        async def approve_meanwhile():
            w.hc.approve()
            await settle(w.hc)

        w.tg.on_send = approve_meanwhile
        await w.say("/start")
        prompts = [m for m in w.sent() if "CODE-1" in m.text]
        assert len(prompts) == 2 and any("@reader" in m.text for m in w.sent())
        assert {m.message_id for m in w.sent(DeleteMessage)} == set(w.tg.ids["CODE-1"])

    play(scenario)


def test_logout_during_the_greeting_still_ends_the_replaced_session(play):
    async def scenario(w):
        await w.say("/login")
        await session.sign_in(USER, token(9), "reader", "en")
        w.hc.revoke_gate = asyncio.Event()
        w.hc.approve()
        while await session.get_token(USER) != "at1":
            await asyncio.sleep(0.001)
        logout = asyncio.create_task(w.say("/logout"))
        await asyncio.sleep(0.05)
        w.hc.revoke_gate.set()
        await logout
        await asyncio.gather(*session._background)
        assert set(w.hc.revoked) == {"rt1", "rt9"} and await session.get_token(USER) is None

    play(scenario)


def test_page_number_from_a_signed_out_user_is_answered(play):
    async def scenario(w):
        state = dispatcher.fsm.get_context(w.bot, USER, USER)
        await state.set_state(ProgressStates.waiting_for_page)
        await state.update_data(book_id=1, prompt_id=1)
        await w.say("240")
        assert "/login" in w.last.text

    play(scenario)


def test_parallel_requests_spend_one_refresh_token(play):
    async def scenario(w):
        await session.sign_in(USER, token(1), "reader", "en")
        client = await session.get_api(USER)
        w.hc.expired.add("at1")
        requests = []

        async def second_answer_comes_after_the_renewal(_query):
            requests.append(1)
            if len(requests) == 2:
                while client.token == "at1":
                    await asyncio.sleep(0.001)

        w.hc.on_query = second_answer_comes_after_the_renewal
        await asyncio.gather(client.get_me(), client.get_me())
        assert w.hc.refreshes == 1 and client.token == "at2"

    play(scenario)


def test_import_from_the_menu_needs_a_sign_in(play):
    async def scenario(w):
        await w.tap("more:import")
        assert w.last.text == "Please sign in first: /login"
        assert await dispatcher.fsm.get_context(w.bot, USER, USER).get_state() is None

    play(scenario)


async def run_import(w, isbn=b""):
    """Import two books; returns the last status text."""
    csv = b"Title,Author,ISBN,ISBN13,My Rating,Exclusive Shelf\nDune,Herbert,,%s,5,read\nEmma,Austen,,,4,read\n" % isbn
    texts = []

    class Status:
        async def edit_text(self, text):
            texts.append(text)

    class Upload:
        from_user = User(id=USER, is_bot=False, first_name="u")
        document = type("D", (), {"file_name": "x.csv", "file_id": "1"})

        class bot:
            async def get_file(_id):
                return type("F", (), {"file_path": "p"})

            async def download_file(_path):
                return io.BytesIO(csv)

        async def answer(self, *_a, **_k):
            return Status()

    await import_csv.process_import_file(Upload(), dispatcher.fsm.get_context(w.bot, USER, USER), "en")
    return texts[-1]


@pytest.mark.parametrize("outage", [False, True])
@pytest.mark.parametrize("breaks_at", ["isbn", "search", "add"])
def test_import_stops_when_the_session_fails(play, breaks_at, outage):
    async def scenario(w):
        await session.sign_in(USER, token(), "reader", "en")
        w.hc.hits = [{"document": {"id": 1}}]
        queries = []

        async def fail(query):
            queries.append(query)
            step = "search" if "search(" in query else "isbn" if "editions(" in query else "add"
            if step == breaks_at:
                w.hc.rejected.add("at1") if outage else w.hc.dead.add("rt1")

        w.hc.on_query = fail
        text = await run_import(w, b"9780441013593" if breaks_at == "isbn" else b"")
        assert ("unavailable" if outage else "session ended") in text and "Added 0 of 2" in text
        assert len(queries) == (2 if breaks_at == "add" else 1)

    play(scenario)


def test_import_stops_at_logout_even_if_the_token_still_works(play):
    async def scenario(w):
        await session.sign_in(USER, token(), "reader", "en")
        w.hc.hits, w.hc.revoke_error = [{"document": {"id": 1}}], OAuthUnavailable("down")
        queries = []

        async def log_out(query):
            queries.append(query)
            assert not await session.sign_out(USER)

        w.hc.on_query = log_out
        assert "session ended" in await run_import(w) and len(queries) == 1

    play(scenario)
