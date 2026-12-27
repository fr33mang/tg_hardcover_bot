import asyncio
from dataclasses import replace
from urllib.parse import parse_qsl

import httpx
import pytest

from hardcover import oauth
from hardcover.oauth import (
    DeviceAuthorization,
    OAuthClient,
    OAuthError,
    OAuthUnavailable,
)

PAIR = {"access_token": "hc_at_1", "refresh_token": "hc_rt_1", "expires_in": 604800}


def make_client(*responses):
    """A client whose requests are answered in order; returns it with the list of sent forms."""
    queue, sent = list(responses), []

    def handler(request):
        sent.append((str(request.url), dict(parse_qsl(request.content.decode()))))
        answer = queue.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer[0], json=answer[1])

    return OAuthClient("cid", ["read:me", "read:library"], transport=httpx.MockTransport(handler)), sent


@pytest.fixture
def sleeps(monkeypatch):
    calls = []

    async def fake_sleep(seconds):
        calls.append(seconds)

    monkeypatch.setattr(oauth.asyncio, "sleep", fake_sleep)
    return calls


DEVICE = DeviceAuthorization("dc", "ABCD-1234", "https://hardcover.app/link", "https://hardcover.app/link?c", 900, 5)


def test_start_device_sends_client_and_scopes():
    client, sent = make_client(
        (200, {"device_code": "dc", "user_code": "ABCD-1234", "verification_uri": "https://hardcover.app/link"})
    )
    device = asyncio.run(client.start_device())
    assert sent == [(oauth.DEVICE_ENDPOINT, {"scope": "read:me read:library", "client_id": "cid"})]
    assert device.verification_uri_complete == "https://hardcover.app/link"


def test_polling_survives_pending_slow_down_and_outages(sleeps):
    client, _ = make_client(
        (400, {"error": "authorization_pending"}),
        (400, {"error": "slow_down"}),
        httpx.ConnectError("down"),
        (503, {}),
        (200, PAIR),
    )
    token = asyncio.run(client.wait_for_device(DEVICE))
    assert (token.access_token, token.refresh_token) == ("hc_at_1", "hc_rt_1")
    assert sleeps == [5, 5, 10, 15, 20]


def test_polling_stops_when_denied(sleeps):
    client, sent = make_client((400, {"error": "access_denied"}))
    with pytest.raises(OAuthError) as e:
        asyncio.run(client.wait_for_device(DEVICE))
    assert e.value.code == "access_denied" and len(sent) == 1


@pytest.mark.parametrize(
    "answer, revoked", [((200, PAIR), ["hc_rt_1"]), ((400, {"error": "authorization_pending"}), [])]
)
def test_cancelling_while_tokens_are_issued_revokes_them(answer, revoked):
    async def scenario():
        asked, release, tokens = asyncio.Event(), asyncio.Event(), []

        async def handler(request):
            if str(request.url) == oauth.REVOKE_ENDPOINT:
                tokens.append(dict(parse_qsl(request.content.decode()))["token"])
                return httpx.Response(200, json={})
            asked.set()
            await release.wait()
            return httpx.Response(answer[0], json=answer[1])

        client = OAuthClient("cid", [], transport=httpx.MockTransport(handler))
        waiting = asyncio.create_task(client.wait_for_device(replace(DEVICE, interval=0)))
        await asked.wait()
        waiting.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert tokens == revoked

    asyncio.run(scenario())


@pytest.mark.parametrize("answer", [(429, {}), (500, {}), httpx.ReadTimeout("slow")])
def test_outage_is_not_an_oauth_error(answer):
    client, _ = make_client(answer)
    with pytest.raises(OAuthUnavailable):
        asyncio.run(client.refresh("hc_rt_0"))
