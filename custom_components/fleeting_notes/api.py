"""Async client for the Fleeting Notes relay API (docs/API.md v2).

The server is a zero-knowledge relay: it only sees ciphertext. This module only
depends on aiohttp (no Home Assistant imports) so it can be tested standalone.
Inside Home Assistant the session comes from
``homeassistant.helpers.aiohttp_client.async_get_clientsession``.
"""

from __future__ import annotations

import asyncio
from typing import Any

import aiohttp

from .const import TARGET
from .e2e import NoteCipher, parse_connection_key

REQUEST_TIMEOUT = 60

# Keep requests well below the server limits (500 messages / 25 MB per request,
# 5000 ids per ack/status call).
SEND_BATCH = 200
IDS_BATCH = 1000


class FleetingNotesError(Exception):
    """Base error for the Fleeting Notes API."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class FleetingNotesConnectionError(FleetingNotesError):
    """Server could not be reached (network, timeout, 5xx)."""


class FleetingNotesAuthError(FleetingNotesError):
    """Connection key invalid or revoked (401)."""


class FleetingNotesAccessError(FleetingNotesError):
    """Account has no active access, or the free plan is used up (402)."""


class FleetingNotesConflictError(FleetingNotesError):
    """Encrypted with a different key than the account uses (409)."""


class FleetingNotesRateLimitError(FleetingNotesError):
    """Too many requests (429)."""


class FleetingNotesStorageFullError(FleetingNotesError):
    """Relay memory for the account is full (507)."""


class WrongTargetError(FleetingNotesError):
    """The key belongs to another connector kind (e.g. obsidian)."""


class KeyMismatchError(FleetingNotesError):
    """The encryption key in the connection key is not the account's key."""


class FleetingNotesApi:
    """Thin async wrapper around the /api/relay/* endpoints.

    ``token`` is the bare ``fnk_…`` connector token; the encryption key never
    reaches this class.
    """

    def __init__(
        self, session: aiohttp.ClientSession, base_url: str, token: str
    ) -> None:
        self._session = session
        self.base_url = normalize_url(base_url)
        self._key = token.strip()

    async def _request(self, method: str, path: str, *, json: Any = None) -> Any:
        url = f"{self.base_url}{path}"
        headers = {
            "Authorization": f"Bearer {self._key}",
            "Accept": "application/json",
        }
        try:
            async with self._session.request(
                method,
                url,
                json=json,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
            ) as resp:
                status = resp.status
                try:
                    data = await resp.json(content_type=None)
                except (aiohttp.ContentTypeError, ValueError):
                    data = None
        except asyncio.TimeoutError as err:
            raise FleetingNotesConnectionError(f"Timeout talking to {url}") from err
        except aiohttp.ClientError as err:
            raise FleetingNotesConnectionError(f"Error talking to {url}: {err}") from err

        if 200 <= status < 300:
            if data is None:
                raise FleetingNotesError(
                    f"Invalid JSON response from {url}", status=status
                )
            return data

        message = (
            data.get("error") if isinstance(data, dict) and data.get("error") else None
        ) or f"HTTP {status}"
        if status == 401:
            raise FleetingNotesAuthError(message, status)
        if status == 402:
            raise FleetingNotesAccessError(message, status)
        if status == 409:
            raise FleetingNotesConflictError(message, status)
        if status == 429:
            raise FleetingNotesRateLimitError(message, status)
        if status == 507:
            raise FleetingNotesStorageFullError(message, status)
        if status >= 500:
            raise FleetingNotesConnectionError(message, status)
        raise FleetingNotesError(message, status)

    async def whoami(self) -> dict[str, Any]:
        """Return {self, kind, label, email, kid} for this connector."""
        data = await self._request("GET", "/api/relay/whoami")
        if not isinstance(data, dict):
            raise FleetingNotesError("Malformed whoami response")
        return data

    async def peers(self) -> list[dict[str, Any]]:
        """Every other endpoint of the account: [{id, kind, label, lastSeenAt}]."""
        data = await self._request("GET", "/api/relay/peers")
        peers = data.get("peers") if isinstance(data, dict) else None
        if not isinstance(peers, list):
            raise FleetingNotesError("Malformed peers response")
        return [p for p in peers if isinstance(p, dict) and p.get("id")]

    async def send(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Send [{to, ref, kid, data}]; return [{id, recipients}] in the same order."""
        results: list[dict[str, Any]] = []
        for start in range(0, len(messages), SEND_BATCH):
            chunk = messages[start : start + SEND_BATCH]
            data = await self._request(
                "POST", "/api/relay/send", json={"messages": chunk}
            )
            got = data.get("results") if isinstance(data, dict) else None
            if not isinstance(got, list) or len(got) != len(chunk):
                raise FleetingNotesError("Malformed send response")
            results.extend(got)
        return results

    async def inbox(self) -> dict[str, Any]:
        """Return {messages: [{id, from, fromKind, ref, kid, data, at}], more}."""
        data = await self._request("GET", "/api/relay/inbox")
        if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
            raise FleetingNotesError("Malformed inbox response")
        return data

    async def ack(self, ids: list[str]) -> None:
        """Acknowledge received messages (the server then forgets them)."""
        for start in range(0, len(ids), IDS_BATCH):
            await self._request(
                "POST", "/api/relay/ack", json={"ids": ids[start : start + IDS_BATCH]}
            )

    async def status(self, ids: list[str]) -> dict[str, str]:
        """{id: "pending" | "done" | "unknown"} for messages this connector sent."""
        out: dict[str, str] = {}
        for start in range(0, len(ids), IDS_BATCH):
            data = await self._request(
                "POST", "/api/relay/status", json={"ids": ids[start : start + IDS_BATCH]}
            )
            got = data.get("status") if isinstance(data, dict) else None
            if not isinstance(got, dict):
                raise FleetingNotesError("Malformed status response")
            out.update(got)
        return out


async def validate_connection(
    session: aiohttp.ClientSession, base_url: str, connection_key: str
) -> tuple[dict[str, Any], str, str]:
    """Check a connection key against the server.

    Returns (whoami info, token, K base64url). Raises OldConnectionKeyError /
    InvalidConnectionKeyError (from .e2e), WrongTargetError, KeyMismatchError or
    an API error.
    """
    token, k64 = parse_connection_key(connection_key)
    cipher = NoteCipher(k64)
    info = await FleetingNotesApi(session, base_url, token).whoami()
    if info.get("kind") != TARGET:
        raise WrongTargetError(f"Key is for {info.get('kind')}")
    if info.get("kid") != cipher.kid:
        raise KeyMismatchError("Encryption key does not match the account")
    return info, token, k64


def normalize_url(url: str) -> str:
    """Strip whitespace and trailing slashes; default to https://."""
    url = (url or "").strip().rstrip("/")
    if url and "://" not in url:
        url = f"https://{url}"
    return url
