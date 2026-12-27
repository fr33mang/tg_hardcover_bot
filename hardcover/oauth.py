"""OAuth for Hardcover: the Device Authorization Grant (RFC 8628), refresh and revocation.

Docs: https://docs.hardcover.app/api/oauth
"""

import asyncio
import logging
import time
from dataclasses import dataclass

import httpx

DEVICE_ENDPOINT = "https://api.hardcover.app/oauth2/device"
TOKEN_ENDPOINT = "https://api.hardcover.app/oauth2/token"
REVOKE_ENDPOINT = "https://api.hardcover.app/oauth2/revoke"

DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"


class OAuthError(Exception):
    """The server refused; `code` is the OAuth error (access_denied, expired_token, invalid_grant...)."""

    def __init__(self, code: str, description: str = ""):
        super().__init__(f"{code}: {description}" if description else code)
        self.code = code


class OAuthUnavailable(Exception):
    """No usable answer (network, 429, 5xx): says nothing about the tokens, try again later."""


@dataclass(frozen=True)
class OAuthToken:
    access_token: str
    refresh_token: str
    expires_at: int  # unix time


@dataclass(frozen=True)
class DeviceAuthorization:
    device_code: str
    user_code: str
    verification_uri: str
    verification_uri_complete: str
    expires_in: int
    interval: int


class OAuthClient:
    """A public client (no secret), registered with the Device Authorization Grant enabled."""

    def __init__(
        self,
        client_id: str,
        scopes: list[str],
        user_agent: str = "hardcover-python",
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.client_id = client_id
        self.scopes = scopes
        self._user_agent = user_agent
        self._transport = transport

    async def start_device(self) -> DeviceAuthorization:
        body = await self._post(DEVICE_ENDPOINT, {"scope": " ".join(self.scopes)})
        return DeviceAuthorization(
            device_code=body["device_code"],
            user_code=body["user_code"],
            verification_uri=body["verification_uri"],
            verification_uri_complete=body.get("verification_uri_complete") or body["verification_uri"],
            expires_in=int(body.get("expires_in", 900)),
            interval=int(body.get("interval", 5)),
        )

    async def wait_for_device(self, device: DeviceAuthorization) -> OAuthToken:
        """Poll until the user approves. Raises OAuthError when they deny or the code expires.

        If cancelled just as the tokens are being issued, it revokes them: nobody else will ever know them.
        """
        deadline = time.monotonic() + device.expires_in
        interval = device.interval
        while time.monotonic() + interval < deadline:
            await asyncio.sleep(interval)
            poll = asyncio.create_task(
                self._post(TOKEN_ENDPOINT, {"grant_type": DEVICE_GRANT, "device_code": device.device_code})
            )
            try:
                body = await asyncio.shield(poll)
            except asyncio.CancelledError:
                await self._discard(poll)
                raise
            except OAuthUnavailable:
                interval += 5
            except OAuthError as e:
                if e.code == "slow_down":
                    interval += 5
                elif e.code != "authorization_pending":
                    raise
            else:
                return _token(body)
        raise OAuthError("expired_token")

    async def _discard(self, poll: asyncio.Task) -> None:
        try:
            token = _token(await poll)
        except (OAuthError, OAuthUnavailable):
            return  # not approved: there is nothing to revoke
        try:
            await self.revoke(token.refresh_token)
        except (OAuthError, OAuthUnavailable) as e:
            logging.warning("Could not revoke the session of a cancelled sign-in: %s", e)

    async def refresh(self, refresh_token: str) -> OAuthToken:
        """Swap a refresh token for a new pair.

        Refresh tokens are single-use: replaying a spent one revokes the whole session. Callers must
        serialize refreshes per user and store the new pair before anything else.
        """
        return _token(await self._post(TOKEN_ENDPOINT, {"grant_type": "refresh_token", "refresh_token": refresh_token}))

    async def revoke(self, refresh_token: str) -> None:
        """End the session: the access token issued with this refresh token dies too."""
        await self._post(REVOKE_ENDPOINT, {"token": refresh_token, "token_type_hint": "refresh_token"}, timeout=10)

    async def _post(self, url: str, data: dict, timeout: float = 30) -> dict:
        try:
            async with httpx.AsyncClient(
                timeout=timeout, transport=self._transport, headers={"User-Agent": self._user_agent}
            ) as client:
                response = await client.post(url, data={**data, "client_id": self.client_id})
        except httpx.TransportError as e:
            raise OAuthUnavailable(str(e) or type(e).__name__) from e
        if response.status_code == 429 or response.status_code >= 500:
            raise OAuthUnavailable(f"HTTP {response.status_code}")
        try:
            body = response.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        if response.is_error:
            raise OAuthError(
                str(body.get("error") or f"http_{response.status_code}"), body.get("error_description", "")
            )
        return body


def _token(body: dict) -> OAuthToken:
    return OAuthToken(
        access_token=body["access_token"],
        refresh_token=body["refresh_token"],
        expires_at=int(time.time()) + int(body["expires_in"]),
    )
