"""End-to-end encryption for Fleeting Notes (docs/API.md "Encryption").

The account key ``K`` (32 bytes, base64url without padding) only lives on the
user's devices. The server sees the key ID (``kid``) and ciphertext, never ``K``
or a note. No Home Assistant imports, so this can be tested standalone.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

TOKEN_RE = re.compile(r"^fnk_[0-9a-f]{48}$")
K_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")


class ConnectionKeyError(ValueError):
    """The connection key can't be used."""


class OldConnectionKeyError(ConnectionKeyError):
    """A v1 key: just the fnk_ token, without the encryption key."""


class InvalidConnectionKeyError(ConnectionKeyError):
    """Incomplete or damaged connection key."""


class DecryptError(Exception):
    """A message could not be decrypted or parsed."""


def b64url_encode(data: bytes) -> str:
    """base64url without padding."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    """Decode base64url with or without padding."""
    text = text.strip()
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def parse_connection_key(key: str) -> tuple[str, str]:
    """Split ``fnk_<48 hex>.<K>`` into (token, K base64url).

    Only the token is ever sent to the server; K stays on this device.
    """
    key = "".join((key or "").split())  # pasted keys may contain line breaks
    token, dot, k64 = key.partition(".")
    if not dot:
        if TOKEN_RE.match(token):
            raise OldConnectionKeyError("Old (v1) connection key")
        raise InvalidConnectionKeyError("Not a connection key")
    if not TOKEN_RE.match(token) or not K_RE.match(k64):
        raise InvalidConnectionKeyError("Malformed connection key")
    if len(b64url_decode(k64)) != 32:
        raise InvalidConnectionKeyError("Encryption key must be 32 bytes")
    return token, k64


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


class NoteCipher:
    """Keys derived from K, plus sealing/opening of note messages."""

    def __init__(self, k64: str) -> None:
        raw = b64url_decode(k64)
        if len(raw) != 32:
            raise InvalidConnectionKeyError("Encryption key must be 32 bytes")
        self.enc_key = _hmac(raw, "fleeting-notes enc v1")
        self._ref_key = _hmac(raw, "fleeting-notes ref v1")
        self.kid = _hmac(raw, "fleeting-notes kid v1").hex()[:16]
        self._aes = AESGCM(self.enc_key)

    def ref(self, note_id: str) -> str:
        """Opaque per-note reference the server uses to replace older versions."""
        return _hmac(self._ref_key, note_id).hex()[:32]

    @staticmethod
    def plaintext(note: dict[str, Any]) -> bytes:
        """UTF-8 JSON ``{"v":1,"note":{…}}`` (compact, like JSON.stringify)."""
        return json.dumps(
            {"v": 1, "note": note}, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")

    def seal(self, note: dict[str, Any], iv: bytes | None = None) -> str:
        """Encrypt a note: base64url(iv ‖ AES-GCM ciphertext+tag)."""
        iv = os.urandom(12) if iv is None else iv
        return b64url_encode(iv + self._aes.encrypt(iv, self.plaintext(note), None))

    def open(self, data: str) -> dict[str, Any]:
        """Decrypt a message; raise DecryptError if it isn't a valid note."""
        try:
            raw = b64url_decode(data)
            plain = self._aes.decrypt(raw[:12], raw[12:], None)
            msg = json.loads(plain.decode("utf-8"))
        except Exception as err:  # noqa: BLE001 - InvalidTag, binascii, JSON
            raise DecryptError("Could not decrypt message") from err
        if not isinstance(msg, dict) or msg.get("v") != 1:
            raise DecryptError("Unknown message format")
        note = msg.get("note")
        if not isinstance(note, dict) or not isinstance(note.get("id"), str):
            raise DecryptError("Unknown message format")
        return note

    def message(self, note: dict[str, Any], to: Any) -> dict[str, Any]:
        """A relay send entry for a note."""
        return {
            "to": to,
            "ref": self.ref(note["id"]),
            "kid": self.kid,
            "data": self.seal(note),
        }
