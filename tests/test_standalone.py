"""Standalone tests (no Home Assistant install needed).

Runs e2e.py, api.py, notes.py and coordinator.py against a fake in-memory
v2 relay built with aiohttp.web. The few Home Assistant classes the
coordinator imports are replaced by minimal stubs.

    python3 -m pip install aiohttp cryptography pytest
    python3 -m pytest home-assistant/tests -q

``test_interop_real_server`` runs against the real Node server when the
``FN_SERVER`` environment variable points at one started with
``LOCAL_MODE=true`` (it is skipped otherwise), e.g.:

    PORT=18555 DATA_DIR=$(mktemp -d) LOCAL_MODE=true SMTP_HOST= node server/src/index.js
    FN_SERVER=http://127.0.0.1:18555 python3 -m pytest home-assistant/tests -q
"""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
import importlib
import json
import os
import pathlib
import re
import sys
import tempfile
import time
import types
from typing import Any, Generic, TypeVar
import uuid

import aiohttp
from aiohttp import web
import pytest

PKG_DIR = pathlib.Path(__file__).resolve().parents[1] / "custom_components" / "fleeting_notes"


# --------------------------------------------------------------------------- stubs
class Issues:
    created: list[str] = []
    deleted: list[str] = []


def _install_stubs() -> None:
    T = TypeVar("T")

    def mod(name: str, **attrs: Any) -> types.ModuleType:
        m = types.ModuleType(name)
        m.__dict__.update(attrs)
        sys.modules[name] = m
        return m

    class ConfigEntry(Generic[T]):
        pass

    class HomeAssistantError(Exception):
        pass

    class ConfigEntryAuthFailed(HomeAssistantError):
        pass

    class UpdateFailed(HomeAssistantError):
        pass

    class Store(Generic[T]):
        DATA: dict[str, Any] = {}
        FAIL = False

        def __init__(self, hass, version, key):
            self.key = key

        async def async_load(self):
            return Store.DATA.get(self.key)

        async def async_save(self, data):
            if Store.FAIL:
                raise OSError("disk full")
            Store.DATA[self.key] = json.loads(json.dumps(data))

        async def async_remove(self):
            Store.DATA.pop(self.key, None)

    class DataUpdateCoordinator(Generic[T]):
        def __init__(self, hass, logger, *, config_entry, name, update_interval):
            self.hass = hass
            self.config_entry = config_entry
            self.update_interval = update_interval
            self.data = None
            self.last_exception = None
            self.updates = 0

        async def async_refresh(self):
            try:
                self.data = await self._async_update_data()
                self.last_exception = None
            except Exception as err:  # noqa: BLE001
                self.last_exception = err

        def async_set_updated_data(self, data):
            self.data = data
            self.updates += 1

    def parse_datetime(s):
        return datetime.fromisoformat(s)

    def async_create_issue(hass, domain, issue_id, **kwargs):
        Issues.created.append(issue_id)

    def async_delete_issue(hass, domain, issue_id):
        Issues.deleted.append(issue_id)

    mod("homeassistant")
    mod("homeassistant.config_entries", ConfigEntry=ConfigEntry)
    mod("homeassistant.core", HomeAssistant=object, Event=object, CALLBACK_TYPE=object, callback=lambda f: f)
    mod("homeassistant.const", EVENT_STATE_CHANGED="state_changed", EVENT_CALL_SERVICE="call_service")
    mod(
        "homeassistant.exceptions",
        HomeAssistantError=HomeAssistantError,
        ConfigEntryAuthFailed=ConfigEntryAuthFailed,
    )
    issue_registry = mod(
        "homeassistant.helpers.issue_registry",
        async_create_issue=async_create_issue,
        async_delete_issue=async_delete_issue,
        IssueSeverity=types.SimpleNamespace(WARNING="warning", ERROR="error"),
    )
    entity_registry = mod(
        "homeassistant.helpers.entity_registry",
        async_get=lambda hass: types.SimpleNamespace(entities={}),
    )
    mod("homeassistant.helpers", issue_registry=issue_registry, entity_registry=entity_registry)
    mod("homeassistant.helpers.storage", Store=Store)
    mod(
        "homeassistant.helpers.update_coordinator",
        DataUpdateCoordinator=DataUpdateCoordinator,
        UpdateFailed=UpdateFailed,
    )
    dt = types.SimpleNamespace(
        utcnow=lambda: datetime.now(timezone.utc), parse_datetime=parse_datetime
    )
    mod("homeassistant.util", dt=dt)

    # Load the integration modules without executing __init__.py.
    pkg = types.ModuleType("fleeting_notes")
    pkg.__path__ = [str(PKG_DIR)]
    sys.modules["fleeting_notes"] = pkg


_install_stubs()
e2e = importlib.import_module("fleeting_notes.e2e")
api_mod = importlib.import_module("fleeting_notes.api")
notes_mod = importlib.import_module("fleeting_notes.notes")
photos_mod = importlib.import_module("fleeting_notes.photos")
coord_mod = importlib.import_module("fleeting_notes.coordinator")
Store = sys.modules["homeassistant.helpers.storage"].Store
HAError = sys.modules["homeassistant.exceptions"].HomeAssistantError
AuthFailed = sys.modules["homeassistant.exceptions"].ConfigEntryAuthFailed
UpdateFailed = sys.modules["homeassistant.helpers.update_coordinator"].UpdateFailed

TOKEN = "fnk_" + "a" * 48
K64 = e2e.b64url_encode(bytes(range(100, 132)))
CONN_KEY = f"{TOKEN}.{K64}"
CIPHER = e2e.NoteCipher(K64)
DAY = 86_400_000


# --------------------------------------------------------------------------- fake server
class FakeServer:
    """In-memory implementation of the docs/API.md v2 relay (one account)."""

    def __init__(self, cipher: e2e.NoteCipher = CIPHER) -> None:
        self.cipher = cipher
        self.kid = cipher.kid
        self.endpoints: dict[str, dict[str, str]] = {
            "c:1": {"kind": "homeassistant", "label": "HA", "token": TOKEN},
            "d:1": {"kind": "app", "label": "Phone"},
            "c:2": {"kind": "obsidian", "label": "Vault"},
        }
        self.full = False
        self.no_access = False
        self.sends: list[dict] = []  # every message HA sent
        self._clock = 0
        self.restart()

    def restart(self) -> None:
        """Lose everything waiting, like a server restart."""
        self.msgs: dict[str, dict] = {}
        self.boxes: dict[str, list[str]] = {}
        self.latest: dict[tuple[str, str], str] = {}
        self.done: dict[str, str] = {}

    def now(self) -> int:
        # Strictly increasing; a plain time.time() can repeat within one
        # millisecond and make LWW assertions flaky.
        self._clock = max(int(time.time() * 1000), self._clock + 1)
        return self._clock

    # ---- relay logic (mirrors server/src/relay.js)
    def _unqueue(self, m: dict, ep: str) -> None:
        if m["id"] in self.boxes.get(ep, []):
            self.boxes[ep].remove(m["id"])
        m["pending"].discard(ep)
        if not m["pending"]:
            self.msgs.pop(m["id"], None)
            self.done[m["id"]] = m["from"]

    def relay_send(self, sender: str, messages: list[dict], force: bool = False) -> list[dict]:
        for m in messages if not force else []:
            if not re.fullmatch(r"[0-9a-f]{32}", m.get("ref", "")):
                raise web.HTTPBadRequest(text='{"error":"ref"}', content_type="application/json")
            if m.get("kid") != self.kid:
                raise web.HTTPConflict(text='{"error":"different key"}', content_type="application/json")
        if self.full:
            raise web.HTTPInsufficientStorage(
                text='{"error":"Too much is waiting"}', content_type="application/json"
            )
        others = [e for e in self.endpoints if e != sender]
        out = []
        for m in messages:
            if m["to"] == "all":
                to = others
            elif m["to"] == "targets":
                to = [e for e in others if self.endpoints[e]["kind"] != "app"]
            else:
                to = [e for e in others if e in m["to"]]
            mid = str(uuid.uuid4())
            if not to:
                out.append({"id": mid, "recipients": 0})
                continue
            old = self.msgs.get(self.latest.get((sender, m["ref"])))
            if old:
                for ep in to:
                    if ep in old["pending"]:
                        self._unqueue(old, ep)
            self.msgs[mid] = {
                "id": mid, "from": sender, "fromKind": self.endpoints[sender]["kind"],
                "ref": m["ref"], "kid": m["kid"], "data": m["data"], "at": self.now(),
                "pending": set(to),
            }
            for ep in to:
                self.boxes.setdefault(ep, []).append(mid)
            self.latest[(sender, m["ref"])] = mid
            out.append({"id": mid, "recipients": len(to)})
        return out

    def relay_ack(self, ep: str, ids: list[str]) -> None:
        for mid in ids:
            m = self.msgs.get(mid)
            if m and ep in m["pending"]:
                self._unqueue(m, ep)

    # ---- helpers acting as the other endpoints
    def app_send(self, note: dict, to: Any = "all", sender: str = "d:1",
                 cipher: e2e.NoteCipher | None = None) -> dict:
        c = cipher or self.cipher
        msg = {"to": to, "ref": c.ref(note["id"]), "kid": c.kid, "data": c.seal(note)}
        # force: a message under another key (the real server would have dropped it)
        return self.relay_send(sender, [msg], force=cipher is not None)[0]

    def mailbox(self, ep: str) -> list[dict]:
        return [self.cipher.open(self.msgs[mid]["data"]) for mid in self.boxes.get(ep, [])]

    def ack_all(self, ep: str) -> None:
        self.relay_ack(ep, list(self.boxes.get(ep, [])))

    def note(self, note_id: str, **fields) -> dict:
        ts = fields.pop("updatedAt", None) or self.now()
        n = {"id": note_id, "title": "", "type": "text", "body": "", "pinned": False,
             "mode": "sync", "createdAt": ts, "updatedAt": ts, "deleted": False}
        n.update(fields)
        return n

    # ---- HTTP
    def _auth(self, request) -> str:
        auth = request.headers.get("Authorization", "")
        for ep, info in self.endpoints.items():
            if info.get("token") and auth == f"Bearer {info['token']}":
                if self.no_access:
                    raise web.HTTPPaymentRequired(
                        text='{"error":"A subscription is needed"}', content_type="application/json"
                    )
                return ep
        raise web.HTTPUnauthorized(text='{"error":"bad key"}', content_type="application/json")

    async def h_whoami(self, request):
        ep = self._auth(request)
        info = self.endpoints[ep]
        return web.json_response({"self": ep, "kind": info["kind"], "label": info["label"],
                                  "email": "User@Example.com", "kid": self.kid})

    async def h_peers(self, request):
        ep = self._auth(request)
        peers = [{"id": e, "kind": i["kind"], "label": i["label"], "lastSeenAt": None}
                 for e, i in self.endpoints.items() if e != ep]
        return web.json_response({"self": ep, "peers": peers})

    async def h_send(self, request):
        ep = self._auth(request)
        body = await request.json()
        self.sends.extend(body["messages"])
        return web.json_response({"results": self.relay_send(ep, body["messages"])})

    async def h_inbox(self, request):
        ep = self._auth(request)
        out = []
        for mid in self.boxes.get(ep, []):
            m = self.msgs[mid]
            out.append({k: m[k] for k in ("id", "from", "fromKind", "ref", "kid", "data", "at")})
        return web.json_response({"messages": out, "more": False})

    async def h_ack(self, request):
        ep = self._auth(request)
        self.relay_ack(ep, (await request.json())["ids"])
        return web.json_response({"ok": True})

    async def h_status(self, request):
        ep = self._auth(request)
        out = {}
        for mid in (await request.json())["ids"]:
            if mid in self.msgs and self.msgs[mid]["from"] == ep:
                out[mid] = "pending"
            elif self.done.get(mid) == ep:
                out[mid] = "done"
            else:
                out[mid] = "unknown"
        return web.json_response({"status": out})

    def app(self) -> web.Application:
        app = web.Application(client_max_size=64 * 1024 * 1024)
        app.router.add_get("/api/relay/whoami", self.h_whoami)
        app.router.add_get("/api/relay/peers", self.h_peers)
        app.router.add_post("/api/relay/send", self.h_send)
        app.router.add_get("/api/relay/inbox", self.h_inbox)
        app.router.add_post("/api/relay/ack", self.h_ack)
        app.router.add_post("/api/relay/status", self.h_status)
        return app


class FakeBus:
    def __init__(self):
        self.events = []
        self.listeners = []

    def async_listen(self, event_type, listener, event_filter=None):
        entry = (event_type, listener, event_filter)
        self.listeners.append(entry)
        return lambda: self.listeners.remove(entry)

    def deliver(self, event_type, data):
        """Fire an event at the listeners, as Home Assistant would; returns how many ran."""
        event = types.SimpleNamespace(event_type=event_type, data=data)
        ran = 0
        for t, listener, flt in list(self.listeners):
            if t == event_type and (flt is None or flt(event)):
                listener(event)
                ran += 1
        return ran

    def async_fire(self, event, data):
        self.events.append((event, data))


class FakeEntry:
    entry_id = "entry1"
    title = "Fleeting Notes (user@example.com)"
    options: dict = {}

    def __init__(self):
        self.reauth = 0

    def async_start_reauth(self, hass):
        self.reauth += 1


@pytest.fixture
def run():
    Store.DATA.clear()
    Store.FAIL = False
    Issues.created.clear()
    Issues.deleted.clear()
    loop = asyncio.new_event_loop()
    yield loop.run_until_complete
    loop.close()


async def _setup(server: FakeServer, token: str = TOKEN):
    runner = web.AppRunner(server.app())
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    session = aiohttp.ClientSession()
    api = api_mod.FleetingNotesApi(session, f"http://127.0.0.1:{port}/", token)
    return runner, session, api


class FakeConfig:
    def __init__(self, config_dir: str) -> None:
        self.config_dir = config_dir

    def path(self, *parts: str) -> str:
        return os.path.join(self.config_dir, *parts)


async def _executor_job(func, *args):
    return await asyncio.get_running_loop().run_in_executor(None, func, *args)


class FakeStates:
    """hass.states: every entity is there and working unless a test says otherwise."""

    def __init__(self):
        self.overrides = {}

    def get(self, entity_id):
        state = self.overrides.get(entity_id, "1")
        return None if state is None else types.SimpleNamespace(entity_id=entity_id, state=state)


def _coordinator(api, k64: str = K64, config_dir: str | None = None):
    hass = types.SimpleNamespace(
        states=FakeStates(),
        bus=FakeBus(),
        config=FakeConfig(config_dir or tempfile.mkdtemp(prefix="fn-ha-")),
        async_add_executor_job=_executor_job,
    )
    entry = FakeEntry()
    coord = coord_mod.FleetingNotesCoordinator(hass, entry, api, e2e.NoteCipher(k64))
    return coord, hass


def _visible(coord) -> set[str]:
    return {n["id"] for n in coord.visible_notes}


# --------------------------------------------------------------------------- crypto
def test_crypto_test_vectors():
    """docs/API.md "Test vectors", exactly."""
    k64 = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8"
    assert e2e.b64url_decode(k64) == bytes(range(32))
    c = e2e.NoteCipher(k64)
    assert c.enc_key.hex() == "85904846251097ff6c81c6d1fcf774335a5831379d2d34855cec446fee08f3f0"
    assert c.kid == "b212d3d92ccb4aac"
    assert c.ref("n-1") == "8baa8589935b0426c38eec12eba0b434"
    note = {"id": "n-1", "title": "Hi", "type": "text", "body": "Hello", "pinned": False,
            "mode": "sync", "createdAt": 1, "updatedAt": 2, "deleted": False}
    plaintext = ('{"v":1,"note":{"id":"n-1","title":"Hi","type":"text","body":"Hello",'
                 '"pinned":false,"mode":"sync","createdAt":1,"updatedAt":2,"deleted":false}}')
    assert c.plaintext(note) == plaintext.encode()
    data = c.seal(note, iv=bytes([7] * 12))
    assert data == (
        "BwcHBwcHBwcHBwcH7-5DX2N2wcoJiTU19JizwXRaaujtdTX63BMOV0s4Qo3Z1v-k0cHucQbJO7dbOluc5zhcdGqw"
        "_eEn1JK4nQhA0k3wNgjvF4NWGNWtnMyyLyJEP8DiFRChGEszQ9xKU7kQKric4R3wphg8Eo9m9K1ribMXEmIrZkIRZ"
        "-Z8eonyHGkrDMHBbHwPBKVBj4Ef6ZKT1T6hklMNEiuu67-qjWk"
    )
    assert c.open(data) == note
    # random IVs round-trip; tampering and the wrong key are detected
    assert c.open(c.seal(note)) == note
    with pytest.raises(e2e.DecryptError):
        c.open(data[:-2] + ("A" if data[-2] != "A" else "B") + data[-1])
    with pytest.raises(e2e.DecryptError):
        CIPHER.open(data)
    with pytest.raises(e2e.DecryptError):
        c.open(c.seal({"title": "no id"}))


def test_parse_connection_key():
    assert e2e.parse_connection_key(f" {TOKEN}.{K64}\n") == (TOKEN, K64)
    with pytest.raises(e2e.OldConnectionKeyError):
        e2e.parse_connection_key(TOKEN)
    for bad in ("", "hello", f"{TOKEN}.", f"{TOKEN}.abc", f"fnk_zz.{K64}", f"{TOKEN}.{K64}x"):
        with pytest.raises(e2e.InvalidConnectionKeyError):
            e2e.parse_connection_key(bad)
    # the old key error is a connection key error too
    assert issubclass(e2e.OldConnectionKeyError, e2e.ConnectionKeyError)


# --------------------------------------------------------------------------- api
def test_api_and_validate_connection(run):
    async def go():
        server = FakeServer()
        runner, session, api = await _setup(server)
        try:
            info = await api.whoami()
            assert info["kind"] == "homeassistant" and info["kid"] == CIPHER.kid
            url = api.base_url
            got, token, k64 = await api_mod.validate_connection(session, url, CONN_KEY)
            assert (token, k64) == (TOKEN, K64)
            with pytest.raises(e2e.OldConnectionKeyError):
                await api_mod.validate_connection(session, url, TOKEN)
            other = e2e.b64url_encode(os.urandom(32))
            with pytest.raises(api_mod.KeyMismatchError):
                await api_mod.validate_connection(session, url, f"{TOKEN}.{other}")
            server.endpoints["c:1"]["kind"] = "obsidian"
            with pytest.raises(api_mod.WrongTargetError):
                await api_mod.validate_connection(session, url, CONN_KEY)
            server.endpoints["c:1"]["kind"] = "homeassistant"
            bad = api_mod.FleetingNotesApi(session, url, "fnk_" + "b" * 48)
            with pytest.raises(api_mod.FleetingNotesAuthError):
                await bad.whoami()
            dead = api_mod.FleetingNotesApi(session, "http://127.0.0.1:1", TOKEN)
            with pytest.raises(api_mod.FleetingNotesConnectionError):
                await dead.whoami()
            server.full = True
            with pytest.raises(api_mod.FleetingNotesStorageFullError):
                await api.send([CIPHER.message({"id": "x"}, "all")])
            server.full = False
            server.no_access = True
            with pytest.raises(api_mod.FleetingNotesAccessError):
                await api.inbox()
        finally:
            await session.close()
            await runner.cleanup()

    run(go())


# --------------------------------------------------------------------------- notes
def test_merge_rules():
    local = {
        "s1": {"id": "s1", "mode": "sync", "updatedAt": 10},
        "p1": {"id": "p1", "mode": "push", "updatedAt": 10, "title": "keep"},
        "s2": {"id": "s2", "mode": "sync", "updatedAt": 50, "title": "newer local"},
        "t1": {"id": "t1", "mode": "sync", "updatedAt": 60, "deleted": True},
        "same": {"id": "same", "mode": "push", "updatedAt": 5, "title": "local edit"},
    }
    remote = [
        {"id": "s1", "mode": "sync", "updatedAt": 20, "deleted": True},
        {"id": "p1", "mode": "push", "updatedAt": 20, "deleted": True},
        {"id": "s2", "mode": "sync", "updatedAt": 40, "title": "older remote"},
        {"id": "n1", "mode": "push", "updatedAt": 30, "title": "new", "type": "voice",
         "audio": "AAAA", "audioMime": "audio/webm", "audioDuration": 3},
        {"id": "gone", "mode": "sync", "updatedAt": 30, "deleted": True},
        {"id": "t1", "mode": "sync", "updatedAt": 55, "title": "older copy"},
        {"id": "same", "mode": "push", "updatedAt": 5, "title": "duplicate"},
        "junk",
        {"title": "no id"},
    ]
    r = notes_mod.merge_remote(local, remote)
    assert r.removed == ["s1"]
    assert local["s1"]["deleted"] is True  # tombstone kept
    assert local["p1"]["title"] == "keep" and not local["p1"].get("deleted")
    assert local["s2"]["title"] == "newer local"
    assert r.new == ["n1"]
    assert "audio" not in local["n1"] and local["n1"]["audioMime"] == "audio/webm"
    assert local["gone"]["deleted"] is True  # unknown tombstone stored, not announced
    assert local["t1"]["deleted"] is True  # older copy can't revive a deletion
    assert local["same"]["title"] == "local edit"  # same version twice: no-op
    assert r.updated == []
    # a newer live version does revive a tombstone
    r2 = notes_mod.merge_remote(local, [{"id": "t1", "mode": "sync", "updatedAt": 70}])
    assert r2.new == ["t1"] and not local["t1"]["deleted"]

    kept = notes_mod.prune_tombstones(
        {"a": {"deleted": True, "updatedAt": 0}, "b": {"deleted": True, "updatedAt": 0},
         "c": {"deleted": False, "updatedAt": 0}},
        now=100 * DAY, ttl=90 * DAY, keep={"b"},
    )
    assert kept == ["a"]


def test_formatting():
    n = {"title": "Idea", "pinned": True, "type": "voice", "body": "remark",
         "audioMime": "audio/webm", "audioDuration": 42}
    assert notes_mod.to_summary(n) == "📌 Idea"
    desc = notes_mod.to_description(n)
    assert desc == "remark\n\n🎙️ Voice note (0:42)"
    assert notes_mod.parse_description(desc) == "remark"
    assert notes_mod.parse_summary("📌 Idea") == ("Idea", True)
    assert notes_mod.parse_summary("Idea") == ("Idea", False)
    assert notes_mod.build_note("x", "- a\n- b")["type"] == "bullet"
    assert notes_mod.format_duration(3725) == "1:02:05"
    t = notes_mod.make_tombstone({"id": "x", "title": "secret", "body": "b", "mode": "sync",
                                  "createdAt": 1, "updatedAt": 2}, 3)
    assert t["deleted"] and t["title"] == "" and t["body"] == "" and t["updatedAt"] == 3


def test_photo_formatting():
    n = {"id": "p-1", "title": "", "type": "photo", "imageMime": "image/jpeg",
         "body": "Nice view\n\nsecond line", "pinned": False}
    line = notes_mod.PHOTO_LINE
    assert line.startswith("📷 Photo")
    assert notes_mod.to_summary(n) == "📷 Photo"
    assert notes_mod.to_summary({**n, "pinned": True}) == "📌 📷 Photo"
    assert notes_mod.to_summary({**n, "title": "Sunset"}) == "Sunset"
    desc = notes_mod.to_description(n)
    assert desc == f"Nice view\n\nsecond line\n\n{line}"
    assert "/local/" not in desc and "![" not in desc  # the photo is never shown or linked
    assert notes_mod.parse_description(desc) == "Nice view\n\nsecond line"
    bare = {**n, "body": ""}
    assert notes_mod.to_description(bare) == line
    assert notes_mod.parse_description(line) == ""
    # a link left by an early 0.3.0 build is dropped; the user's own image links are kept
    assert notes_mod.parse_description("![photo](/local/fleeting_notes/p-1.jpg)\n\nNew remark") == "New remark"
    own = "See ![x](https://example.com/a.png)"
    assert notes_mod.parse_description(own) == own
    # unchanged placeholder summary doesn't become a title
    assert notes_mod.title_from_summary(n, "📷 Photo") == ""
    assert notes_mod.title_from_summary(n, "Real title") == "Real title"
    assert notes_mod.title_from_summary({**n, "title": "T"}, "📷 Photo") == "📷 Photo"
    # outgoing photo notes keep type and imageMime, never the image
    out = notes_mod.outgoing({**n, "image": "AAAA"})
    assert out["type"] == "photo" and out["imageMime"] == "image/jpeg" and "image" not in out
    # merge: the image bytes are dropped
    local: dict = {}
    r = notes_mod.merge_remote(local, [{**n, "image": "AAAA", "updatedAt": 5}])
    assert r.new == ["p-1"]
    assert "image" not in local["p-1"] and local["p-1"]["imageMime"] == "image/jpeg"


def test_photo_dir_cleanup(tmp_path):
    d = tmp_path / "www" / "fleeting_notes"
    assert photos_mod.remove_photo_dir(str(d)) is False
    d.mkdir(parents=True)
    (d / "p-1.jpg").write_bytes(b"x")
    (tmp_path / "www" / "mine.png").write_bytes(b"y")  # the user's own files stay
    assert photos_mod.remove_photo_dir(str(d)) is True
    assert not d.exists() and (tmp_path / "www" / "mine.png").exists()


def test_coordinator_photo_notes(run, tmp_path):
    async def go():
        server = FakeServer()
        runner, session, api = await _setup(server)
        try:
            # files an early 0.3.0 build wrote are removed on start
            old = tmp_path / "www" / "fleeting_notes"
            old.mkdir(parents=True)
            (old / "x.jpg").write_bytes(b"old")
            coord, hass = _coordinator(api, config_dir=str(tmp_path))
            await coord.async_load_store()
            assert not old.exists()

            raw = os.urandom(5000)
            b64 = base64.b64encode(raw).decode()
            photo = server.note("ph-1", type="photo", imageMime="image/jpeg", image=b64,
                                body="Remarks")
            server.app_send(photo)
            await coord.async_refresh()
            assert coord.last_exception is None, coord.last_exception
            assert "image" not in coord.notes["ph-1"]
            assert b64[:40] not in json.dumps(Store.DATA)  # no image bytes stored
            assert not (tmp_path / "www").exists() or not any((tmp_path / "www").rglob("*.*"))
            desc = notes_mod.to_description(coord.notes["ph-1"])
            assert desc == f"Remarks\n\n{notes_mod.PHOTO_LINE}"

            # HA edits the remarks: goes out as a photo note without bytes
            server.ack_all("d:1")
            body = notes_mod.parse_description(desc.replace("Remarks", "Edited remarks"))
            await coord.async_update_note("ph-1", title="", body=body)
            sent = server.mailbox("d:1")[-1]
            assert sent["id"] == "ph-1" and sent["body"] == "Edited remarks"
            assert sent["type"] == "photo" and sent["imageMime"] == "image/jpeg"
            assert "image" not in sent
        finally:
            await session.close()
            await runner.cleanup()

    run(go())


# --------------------------------------------------------------------------- coordinator
def test_coordinator_full_flow(run):
    async def go():
        server = FakeServer()
        runner, session, api = await _setup(server)
        try:
            coord, hass = _coordinator(api)
            await coord.async_load_store()
            events = hass.bus.events

            # The app sends a backlog sync note and a voice push note.
            server.app_send(server.note("sync-1", title="Synced", createdAt=1000, updatedAt=1000))
            push1 = server.note("push-1", title="Pushed", mode="push", type="voice",
                                audio="AAECAw==", audioMime="audio/webm", audioDuration=5,
                                createdAt=1000, updatedAt=1000)
            server.app_send(push1, to="targets")
            await coord.async_refresh()
            assert coord.last_exception is None, coord.last_exception
            assert _visible(coord) == {"sync-1", "push-1"}
            assert "audio" not in coord.notes["push-1"]
            assert coord.notes["push-1"]["audioDuration"] == 5
            assert "AAECAw" not in json.dumps(Store.DATA)  # no audio bytes stored
            assert server.boxes["c:1"] == []  # acked
            # initial import: only the push note is announced
            assert [e[1]["id"] for e in events] == ["push-1"]
            # new peers (app + obsidian) are seeded with HA's live sync notes
            assert [n["id"] for n in server.mailbox("d:1")] == ["sync-1"]
            assert "sync-1" in [n["id"] for n in server.mailbox("c:2")]
            assert [s["to"] for s in coord.sent.values()] == [["c:2", "d:1"]]
            server.ack_all("d:1")
            server.ack_all("c:2")
            await coord.async_refresh()
            assert coord.sent == {}  # done -> stop tracking
            assert coord.last_sync is not None

            # the same push note delivered again changes nothing
            server.app_send(push1, to="targets")
            await coord.async_refresh()
            assert len(events) == 1

            # new sync note -> event
            server.app_send(server.note("sync-2", title="Later"))
            await coord.async_refresh()
            assert events[-1][1]["id"] == "sync-2" and events[-1][1]["mode"] == "sync"

            # create from HA -> encrypted to "all", tracked
            note = await coord.async_create_note("From HA", "- a", True)
            got = server.mailbox("d:1")[-1]
            assert got["id"] == note["id"]
            assert got["mode"] == "sync" and got["type"] == "bullet" and got["pinned"]
            assert server.mailbox("c:2")[-1]["id"] == note["id"]
            assert server.sends[-1]["to"] == "all"
            assert [s["id"] for s in coord.sent.values()] == [note["id"]]

            # update sync note -> sent; update push note -> local only
            sends = len(server.sends)
            await coord.async_update_note("sync-1", title="Edited")
            assert len(server.sends) == sends + 1
            assert server.mailbox("d:1")[-1]["title"] == "Edited"
            await coord.async_update_note("push-1", title="Local edit")
            assert len(server.sends) == sends + 1
            assert coord.notes["push-1"]["title"] == "Local edit"

            # delete: sync -> tombstone to everyone (replaces the waiting edit);
            # push -> local tombstone only
            await coord.async_delete_notes(["sync-1", "push-1"])
            assert len(server.sends) == sends + 2
            mine = [n for n in server.mailbox("d:1") if n["id"] == "sync-1"]
            assert len(mine) == 1 and mine[0]["deleted"] is True
            assert _visible(coord) == {"sync-2", note["id"]}
            assert coord.notes["sync-1"]["deleted"] and coord.notes["push-1"]["deleted"]
            # older copies can't bring them back
            server.app_send(push1, to="targets")
            server.app_send(server.note("sync-1", title="Synced", createdAt=1000, updatedAt=1000))
            await coord.async_refresh()
            assert coord.last_exception is None, coord.last_exception
            assert _visible(coord) == {"sync-2", note["id"]}

            # tombstone from elsewhere removes the note, keeps a local tombstone
            server.app_send(server.note("sync-2", deleted=True))
            await coord.async_refresh()
            assert "sync-2" not in _visible(coord) and coord.notes["sync-2"]["deleted"]

            # a newer edit from the app wins (LWW)
            server.ack_all("d:1")
            server.ack_all("c:2")
            remote = server.note(note["id"], title="App edit", body="x",
                                 createdAt=note["createdAt"])
            server.app_send(remote)
            await coord.async_refresh()
            assert coord.notes[note["id"]]["title"] == "App edit"

            # persisted state survives a "restart"
            coord2, _ = _coordinator(api)
            await coord2.async_load_store()
            assert coord2.notes == coord.notes
            assert coord2.sent == coord.sent and coord2.outbox == coord.outbox
            assert coord2.known_peers == {"d:1", "c:2"}
            assert coord2.setup_at == coord.setup_at

            # server restart: our waiting message is "unknown" -> sent again
            await coord.async_update_note(note["id"], title="Before restart")
            server.restart()
            await coord.async_refresh()
            assert coord.last_exception is None, coord.last_exception
            assert server.mailbox("d:1")[-1]["title"] == "Before restart"
            assert len(coord.sent) == 1

            # offline write is queued and flushed on the next poll
            real = api.base_url
            api.base_url = "http://127.0.0.1:1"
            await coord.async_update_note(note["id"], body="- offline edit")
            assert note["id"] in coord.outbox
            api.base_url = real
            await coord.async_refresh()
            assert not coord.outbox
            assert server.mailbox("d:1")[-1]["body"] == "- offline edit"

            # relay full (507): clear UpdateFailed, nothing lost
            server.full = True
            big = await coord.async_create_note("Big")
            assert big["id"] in coord.outbox
            await coord.async_refresh()
            assert isinstance(coord.last_exception, UpdateFailed)
            assert "full" in str(coord.last_exception)
            assert big["id"] in coord.outbox and big["id"] in _visible(coord)
            server.full = False
            await coord.async_refresh()
            assert coord.last_exception is None and not coord.outbox
            assert server.mailbox("d:1")[-1]["id"] == big["id"]

            # no access (402): clear UpdateFailed, notes kept
            server.no_access = True
            before = dict(coord.notes)
            await coord.async_refresh()
            assert isinstance(coord.last_exception, UpdateFailed)
            assert "access" in str(coord.last_exception)
            assert coord.notes == before
            server.no_access = False

            # a message under another key: not acked, one repair issue; others applied
            stranger = e2e.NoteCipher(e2e.b64url_encode(os.urandom(32)))
            server.app_send(server.note("alien"), cipher=stranger)
            broken = server.app_send(server.note("broken"))
            server.msgs[broken["id"]]["data"] = CIPHER.seal({"id": "broken"})[:-4] + "AAAA"
            server.app_send(server.note("good"))
            await coord.async_refresh()
            await coord.async_refresh()
            assert coord.last_exception is None, coord.last_exception
            assert "good" in _visible(coord)
            assert "alien" not in coord.notes and "broken" not in coord.notes
            assert len(server.boxes["c:1"]) == 2  # only the bad ones are left
            assert Issues.created == ["key_out_of_date_entry1"]
            server.ack_all("c:1")
            await coord.async_refresh()
            assert Issues.deleted == ["key_out_of_date_entry1"]

            # saving fails -> nothing acked; next poll applies it
            Store.FAIL = True
            server.app_send(server.note("save-1"))
            await coord.async_refresh()
            assert coord.last_exception is not None
            assert len(server.boxes["c:1"]) == 1
            Store.FAIL = False
            await coord.async_refresh()
            assert coord.last_exception is None and server.boxes["c:1"] == []
            assert Store.DATA["fleeting_notes.entry1"]["notes"]["save-1"]

            # a new peer gets every live sync note (no push notes, no tombstones)
            server.ack_all("d:1")
            server.ack_all("c:2")
            await coord.async_refresh()
            assert coord.sent == {}
            server.endpoints["c:3"] = {"kind": "obsidian", "label": "Laptop"}
            await coord.async_refresh()
            seeded = {n["id"] for n in server.mailbox("c:3")}
            live_sync = {n["id"] for n in coord.visible_notes if n["mode"] == "sync"}
            assert seeded == live_sync and "sync-2" not in seeded
            assert sorted(s["id"] for s in coord.sent.values() if s["to"] == ["c:3"]) == sorted(seeded)
            assert len(coord.sent) == len(seeded)
            # ...and a lost seed is re-sent to that peer only
            server.restart()
            await coord.async_refresh()
            assert {n["id"] for n in server.mailbox("c:3")} == live_sync
            assert not server.boxes.get("d:1")

            # tombstones are forgotten after ~90 days
            coord.notes["sync-2"]["updatedAt"] -= 91 * DAY
            await coord.async_refresh()
            assert "sync-2" not in coord.notes and "sync-1" in coord.notes

            # the account got a new encryption key -> re-authenticate
            server.kid = "0" * 16
            await coord.async_refresh()
            assert isinstance(coord.last_exception, AuthFailed)
            server.kid = CIPHER.kid

            # revoked key -> ConfigEntryAuthFailed; a write starts reauth
            api._key = "fnk_revoked"
            await coord.async_refresh()
            assert isinstance(coord.last_exception, AuthFailed)
            with pytest.raises(HAError):
                await coord.async_create_note("While revoked")
            assert coord.config_entry.reauth == 1
        finally:
            await session.close()
            await runner.cleanup()

    run(go())


def test_v1_store_migration(run):
    async def go():
        server = FakeServer()
        runner, session, api = await _setup(server)
        try:
            Store.DATA["fleeting_notes.entry1"] = {
                "since": 12345,
                "last_sync": "2026-01-01T00:00:00+00:00",
                "notes": {
                    "a": {"id": "a", "title": "A", "mode": "sync", "updatedAt": 5,
                          "createdAt": 5, "hasAudio": False, "type": "text"},
                    "p": {"id": "p", "title": "P", "mode": "push", "updatedAt": 5,
                          "createdAt": 5, "type": "voice", "hasAudio": True},
                },
                "pending": ["a", "missing"],
            }
            coord, hass = _coordinator(api)
            await coord.async_load_store()
            assert coord.outbox == {"a": "all"}
            await coord.async_refresh()
            assert coord.last_exception is None, coord.last_exception
            assert [n["id"] for n in server.mailbox("d:1")] == ["a"]
            assert "hasAudio" not in server.mailbox("d:1")[0]
            assert Store.DATA["fleeting_notes.entry1"]["format"] == 2
            assert hass.bus.events == []
        finally:
            await session.close()
            await runner.cleanup()

    run(go())


def _load_todo():
    """Import todo.py with minimal stubs for the HA to-do / entity classes."""
    if "fleeting_notes.todo" in sys.modules:
        return sys.modules["fleeting_notes.todo"]
    import dataclasses
    import enum

    class TodoItemStatus(enum.StrEnum):
        NEEDS_ACTION = "needs_action"
        COMPLETED = "completed"

    @dataclasses.dataclass
    class TodoItem:
        summary: str | None = None
        uid: str | None = None
        status: TodoItemStatus | None = None
        due: Any = None
        description: str | None = None

    class TodoListEntityFeature(enum.IntFlag):
        CREATE_TODO_ITEM = 1
        DELETE_TODO_ITEM = 2
        UPDATE_TODO_ITEM = 4
        SET_DESCRIPTION_ON_ITEM = 64

    class CoordinatorEntity(Generic[TypeVar("C")]):
        def __init__(self, coordinator):
            self.coordinator = coordinator

    def mod(name: str, **attrs: Any) -> None:
        m = types.ModuleType(name)
        m.__dict__.update(attrs)
        sys.modules[name] = m

    mod("homeassistant.components")
    mod("homeassistant.components.todo", TodoItem=TodoItem, TodoItemStatus=TodoItemStatus,
        TodoListEntity=object, TodoListEntityFeature=TodoListEntityFeature)
    mod("homeassistant.helpers.entity_platform", AddEntitiesCallback=object)
    mod("homeassistant.helpers.device_registry",
        DeviceEntryType=types.SimpleNamespace(SERVICE="service"), DeviceInfo=dict)
    sys.modules["homeassistant.helpers.update_coordinator"].CoordinatorEntity = CoordinatorEntity
    return importlib.import_module("fleeting_notes.todo")


def test_completed_merge_and_sort():
    out = notes_mod.outgoing({"id": "a", "title": "A", "completedAt": 5})
    assert "completedAt" not in out
    # completedAt from elsewhere is ignored; a newer version keeps HA's tick
    local = {"a": {"id": "a", "mode": "sync", "updatedAt": 10, "completedAt": 7}}
    r = notes_mod.merge_remote(local, [
        {"id": "a", "mode": "sync", "updatedAt": 20, "title": "edited"},
        {"id": "b", "mode": "sync", "updatedAt": 20, "completedAt": 9},
    ])
    assert r.updated == ["a"] and r.new == ["b"]
    assert local["a"]["completedAt"] == 7 and local["a"]["title"] == "edited"
    assert "completedAt" not in local["b"]
    # a tombstone drops it
    notes_mod.merge_remote(local, [{"id": "a", "mode": "sync", "updatedAt": 30, "deleted": True}])
    assert "completedAt" not in local["a"]
    # completed last, then pinned first, newest first
    ns = [{"id": "old", "createdAt": 1}, {"id": "done", "createdAt": 9, "pinned": True,
          "completedAt": 1}, {"id": "pin", "createdAt": 0, "pinned": True},
          {"id": "new", "createdAt": 5}]
    assert [n["id"] for n in sorted(ns, key=notes_mod.sort_key)] == ["pin", "new", "old", "done"]


def test_todo_complete_and_clear(run):
    todo = _load_todo()
    Status = todo.TodoItemStatus

    async def go():
        server = FakeServer()
        runner, session, api = await _setup(server)
        try:
            coord, _ = _coordinator(api)
            coord.config_entry.data = {"server_url": "http://x"}
            await coord.async_load_store()
            server.app_send(server.note("sync-1", title="Synced", createdAt=1000, updatedAt=1000))
            server.app_send(server.note("push-1", title="Pushed", mode="push",
                                        createdAt=2000, updatedAt=2000), to="targets")
            server.app_send(server.note("open-1", title="Open", createdAt=500, updatedAt=500))
            await coord.async_refresh()
            assert coord.last_exception is None, coord.last_exception
            server.ack_all("d:1")
            server.ack_all("c:2")
            await coord.async_refresh()
            entity = todo.FleetingNotesTodoList(coord)
            items = {i.uid: i for i in entity.todo_items}
            assert all(i.status == Status.NEEDS_ACTION for i in items.values())

            # tick off: completed locally, nothing sent, updatedAt unchanged
            sends = len(server.sends)
            before = dict(coord.notes["sync-1"])
            for uid in ("sync-1", "push-1"):
                i = items[uid]
                await entity.async_update_todo_item(todo.TodoItem(
                    uid=uid, summary=i.summary, description=i.description,
                    status=Status.COMPLETED))
            assert len(server.sends) == sends
            assert coord.notes["sync-1"]["updatedAt"] == before["updatedAt"]
            assert coord.notes["sync-1"]["completedAt"]
            listed = entity.todo_items
            assert [i.uid for i in listed] == ["open-1", "push-1", "sync-1"]
            assert [i.status for i in listed] == [Status.NEEDS_ACTION, Status.COMPLETED,
                                                  Status.COMPLETED]
            # persisted
            assert Store.DATA["fleeting_notes.entry1"]["notes"]["sync-1"]["completedAt"]

            # an edit of a completed sync note is sent without the flag, stays completed
            await entity.async_update_todo_item(todo.TodoItem(
                uid="sync-1", summary="Synced edit", description=None, status=Status.COMPLETED))
            assert len(server.sends) == sends + 1
            sent = server.mailbox("d:1")[-1]
            assert sent["title"] == "Synced edit" and "completedAt" not in sent
            assert coord.notes["sync-1"]["completedAt"]
            # a newer version from elsewhere keeps it completed
            server.ack_all("d:1")
            server.ack_all("c:2")
            server.app_send(server.note("sync-1", title="App edit", createdAt=1000))
            await coord.async_refresh()
            assert coord.notes["sync-1"]["title"] == "App edit"
            assert {i.uid: i.status for i in entity.todo_items}["sync-1"] == Status.COMPLETED

            # untick
            await entity.async_update_todo_item(todo.TodoItem(
                uid="open-1", summary="Open", status=Status.COMPLETED))
            await entity.async_update_todo_item(todo.TodoItem(
                uid="open-1", summary="Open", status=Status.NEEDS_ACTION))
            assert "completedAt" not in coord.notes["open-1"]
            assert {i.uid: i.status for i in entity.todo_items}["open-1"] == Status.NEEDS_ACTION

            # "Remove completed items": deletes the completed uids
            sends = len(server.sends)
            done = [i.uid for i in entity.todo_items if i.status == Status.COMPLETED]
            assert sorted(done) == ["push-1", "sync-1"]
            await entity.async_delete_todo_items(done)
            assert [i.uid for i in entity.todo_items] == ["open-1"]
            assert coord.notes["push-1"]["deleted"] and coord.notes["sync-1"]["deleted"]
            assert len(server.sends) == sends + 1  # push note: only in HA
            tomb = server.mailbox("d:1")[-1]
            assert tomb["id"] == "sync-1" and tomb["deleted"] is True
            assert "completedAt" not in tomb
            assert all(n["id"] != "push-1" for n in server.mailbox("d:1"))

            # ticking an unknown or deleted note is an error
            with pytest.raises(HAError):
                await coord.async_set_completed("sync-1", True)
        finally:
            await session.close()
            await runner.cleanup()

    run(go())


# --------------------------------------------------------------------------- interop
FN_SERVER = os.environ.get("FN_SERVER")


@pytest.mark.skipif(not FN_SERVER, reason="set FN_SERVER to a LOCAL_MODE server to run")
def test_interop_real_server(run):
    """Act as the PWA (Python crypto) against the real Node server."""

    async def go():
        session = aiohttp.ClientSession()
        base = FN_SERVER.rstrip("/")

        async def call(method, path, body=None, device=None, token=None):
            headers = {}
            if device:
                headers["X-Device"] = device
            if token:
                headers["Authorization"] = f"Bearer {token}"
            async with session.request(method, base + path, json=body, headers=headers) as r:
                data = await r.json(content_type=None)
                assert r.status == 200, (path, r.status, data)
                return data

        try:
            k64 = e2e.b64url_encode(os.urandom(32))
            app_cipher = e2e.NoteCipher(k64)
            await call("PUT", "/api/me/key", {"kid": app_cipher.kid})
            dev = (await call("POST", "/api/devices", {"label": "Phone"}))["id"]
            await call("PUT", "/api/me/key", {"kid": app_cipher.kid}, device=dev)
            created = await call("POST", "/api/connectors",
                                 {"target": "homeassistant", "label": "HA"}, device=dev)
            token = created["key"]
            assert token.startswith("fnk_") and "." not in token

            # config flow checks
            info, tok, key = await api_mod.validate_connection(session, base, f"{token}.{k64}")
            assert info["kind"] == "homeassistant" and (tok, key) == (token, k64)
            with pytest.raises(e2e.OldConnectionKeyError):
                await api_mod.validate_connection(session, base, token)
            with pytest.raises(api_mod.KeyMismatchError):
                await api_mod.validate_connection(
                    session, base, f"{token}.{e2e.b64url_encode(os.urandom(32))}")

            api = api_mod.FleetingNotesApi(session, base, tok)
            coord, hass = _coordinator(api, key)
            await coord.async_load_store()

            # the app sends a sync note (all) and a voice push note (targets)
            ts = int(time.time() * 1000)
            sync = {"id": str(uuid.uuid4()), "title": "Shared", "type": "text", "body": "s",
                    "pinned": False, "mode": "sync", "createdAt": ts, "updatedAt": ts,
                    "deleted": False}
            push = {"id": str(uuid.uuid4()), "title": "Voice", "type": "voice", "body": "",
                    "pinned": True, "mode": "push", "createdAt": ts, "updatedAt": ts,
                    "deleted": False, "audioMime": "audio/webm", "audioDuration": 2,
                    "audio": "GkXfo59ChoEBQveBAULygQRC84EIQoKEd2VibQ=="}
            sent = (await call("POST", "/api/relay/send", {"messages": [
                app_cipher.message(sync, "all"), app_cipher.message(push, "targets")]},
                device=dev))["results"]
            assert [r["recipients"] for r in sent] == [1, 1]

            await coord.async_refresh()
            assert coord.last_exception is None, coord.last_exception
            assert _visible(coord) == {sync["id"], push["id"]}
            assert "audio" not in coord.notes[push["id"]]
            assert {e[1]["id"] for e in hass.bus.events} == {sync["id"], push["id"]}
            st = (await call("POST", "/api/relay/status",
                             {"ids": [r["id"] for r in sent]}, device=dev))["status"]
            assert set(st.values()) == {"done"}  # HA acked both

            # HA seeded the app (a new peer) with its sync note
            inbox = (await call("GET", "/api/relay/inbox", device=dev))["messages"]
            assert [app_cipher.open(m["data"])["id"] for m in inbox] == [sync["id"]]
            assert inbox[0]["fromKind"] == "homeassistant"
            await call("POST", "/api/relay/ack", {"ids": [m["id"] for m in inbox]}, device=dev)

            # a note created in HA reaches the app
            mine = await coord.async_create_note("From HA", "- one", False)
            inbox = (await call("GET", "/api/relay/inbox", device=dev))["messages"]
            got = [app_cipher.open(m["data"]) for m in inbox]
            assert [(n["id"], n["type"], n["mode"]) for n in got] == [
                (mine["id"], "bullet", "sync")]
            await call("POST", "/api/relay/ack", {"ids": [m["id"] for m in inbox]}, device=dev)
            await coord.async_refresh()
            assert coord.last_exception is None, coord.last_exception
            assert coord.sent == {}  # delivered -> no longer tracked

            # the app edits it, then deletes the shared note
            newer = dict(got[0], title="Edited in app", updatedAt=int(time.time() * 1000) + 5)
            gone = dict(sync, deleted=True, body="", updatedAt=int(time.time() * 1000) + 5)
            await call("POST", "/api/relay/send", {"messages": [
                app_cipher.message(newer, "all"), app_cipher.message(gone, "all")]}, device=dev)
            await coord.async_refresh()
            assert coord.notes[mine["id"]]["title"] == "Edited in app"
            assert _visible(coord) == {mine["id"], push["id"]}

            # HA deletes a note: the tombstone reaches the app
            await coord.async_delete_notes([mine["id"]])
            inbox = (await call("GET", "/api/relay/inbox", device=dev))["messages"]
            got = [app_cipher.open(m["data"]) for m in inbox]
            assert [(n["id"], n["deleted"]) for n in got] == [(mine["id"], True)]
            await call("POST", "/api/relay/ack", {"ids": [m["id"] for m in inbox]}, device=dev)

            # a new account key: whoami's kid changes -> reauth
            await call("PUT", "/api/me/key",
                       {"kid": e2e.NoteCipher(e2e.b64url_encode(os.urandom(32))).kid},
                       device=dev)
            await coord.async_refresh()
            assert isinstance(coord.last_exception, AuthFailed)
        finally:
            await session.close()

    run(go())


# --------------------------------------------------------------------------- linked lists
lists_mod = importlib.import_module("fleeting_notes.lists")
ha_lists_mod = importlib.import_module("fleeting_notes.ha_lists")


class FakeLists(ha_lists_mod.HaLists):
    """A Home Assistant to-do list in memory, behind the real apply() logic."""

    def __init__(self, items=None, entity_id="todo.shopping_list"):
        self.entity_id = entity_id
        self.data = [{"uid": str(uuid.uuid4()), "text": t, "done": d} for t, d in (items or [])]
        self.calls = []

    def entity_for(self, kind):
        return self.entity_id if kind == "shopping" else None

    async def items(self, entity_id):
        return [dict(i) for i in self.data]

    def ha_add(self, text, done=False):  # a change made in Home Assistant itself
        self.data.append({"uid": str(uuid.uuid4()), "text": text, "done": done})

    def ha_set(self, text, done):
        next(i for i in self.data if i["text"] == text)["done"] = done

    def ha_remove(self, text):
        self.data.remove(next(i for i in self.data if i["text"] == text))

    @property
    def pairs(self):
        return [(i["text"], i["done"]) for i in self.data]

    async def apply(self, entity_id, ops):
        async def call(service, data):
            self.calls.append((service, data))
            if service == "add_item":
                self.ha_add(data["item"])
            elif service == "remove_item":
                for ref in data["item"]:
                    self.data = [i for i in self.data if ref not in (i["uid"], i["text"])]
            elif service == "update_item":
                item = next(i for i in self.data if data["item"] in (i["uid"], i["text"]))
                item["done"] = data["status"] == "completed"

        real = self.hass_call
        self.hass_call = call
        try:
            await ha_lists_mod.HaLists.apply(self, entity_id, ops)
        finally:
            self.hass_call = real

    hass_call = None


def test_list_parse_render_roundtrip():
    L = lists_mod
    body = "- [ ] milk\n- [x] bread\n- eggs\n\n* [X] jam"
    assert L.parse_items(body) == [("milk", False), ("bread", True), ("eggs", False), ("jam", True)]
    assert L.render_items(L.parse_items(body)) == "- [ ] milk\n- [x] bread\n- [ ] eggs\n- [x] jam"


def test_list_diff_per_item():
    L = lists_mod
    ops = L.diff([("milk", False), ("bread", False)], [("bread", True), ("eggs", False)])
    assert ops.remove == [("milk", False)] and ops.status == [("bread", True)] and ops.add == [("eggs", False)]
    assert not L.diff([("milk", False)], [("Milk", False)])  # same item, other case


def test_list_pick_base_nearest_and_baseat():
    L = lists_mod
    hist = {}
    L.remember(hist, 1, [("milk", False)])
    L.remember(hist, 2, [("milk", False), ("bread", False)])
    # an edit made on version 1 (adds eggs) is closest to version 1
    assert L.pick_base(hist, {}, [("milk", False), ("eggs", False)]) == [("milk", False)]
    assert L.pick_base(hist, {"baseAt": 2}, [("x", False)]) == [("milk", False), ("bread", False)]
    for i in range(3, 50):
        L.remember(hist, i, [])
    assert len(hist) == L.HISTORY_SIZE


def _linked(coord, body, updated_at, **extra):
    coord.list_inbox.setdefault("ha-list-shopping", []).append(
        {"id": "ha-list-shopping", "title": "Shopping list", "type": "bullet", "mode": "sync",
         "body": body, "pinned": True, "createdAt": 1, "updatedAt": updated_at, "deleted": False, **extra})


def test_list_first_link_keeps_ha_items_and_sends_the_list():
    async def run():
        coord, _ = _coordinator(None)
        coord.lists = FakeLists([("milk", False), ("bread", True)])
        _linked(coord, "", 1000)
        await coord._sync_lists()
        note = coord.notes["ha-list-shopping"]
        assert note["body"] == "- [ ] milk\n- [x] bread" and note["pinned"] and note["mode"] == "sync"
        assert coord.outbox == {"ha-list-shopping": "all"}
        assert "ha-list-shopping" not in _visible(coord)  # not in HA's Fleeting Notes list
    asyncio.run(run())


def test_list_concurrent_edits_both_survive():
    async def run():
        coord, _ = _coordinator(None)
        fake = coord.lists = FakeLists([("milk", False)])
        _linked(coord, "", 1000)
        await coord._sync_lists()
        v1 = coord.notes["ha-list-shopping"]["updatedAt"]
        fake.ha_add("bread")                       # added in Home Assistant
        await coord._sync_lists()                  # -> new version with bread
        assert coord.notes["ha-list-shopping"]["body"] == "- [ ] milk\n- [ ] bread"
        # meanwhile the app (still on v1) ticked milk and added eggs
        _linked(coord, "- [x] milk\n- [ ] eggs", v1 + 1, baseAt=v1)
        await coord._sync_lists()
        assert fake.pairs == [("milk", True), ("bread", False), ("eggs", False)]
        assert coord.notes["ha-list-shopping"]["body"] == "- [x] milk\n- [ ] bread\n- [ ] eggs"
        # Obsidian removes bread from the newest version (says which version it edited)
        newest = coord.notes["ha-list-shopping"]["updatedAt"]
        _linked(coord, "- [x] milk\n- [ ] eggs", newest + 1, baseAt=newest)
        await coord._sync_lists()
        assert fake.pairs == [("milk", True), ("eggs", False)]
        # an older client without baseAt: the closest known version is taken as its base
        newest = coord.notes["ha-list-shopping"]["updatedAt"]
        fake.ha_add("jam")
        await coord._sync_lists()
        _linked(coord, "- [x] milk\n- [ ] eggs\n- [ ] tea", newest + 5)
        await coord._sync_lists()
        assert fake.pairs == [("milk", True), ("eggs", False), ("jam", False), ("tea", False)]
    asyncio.run(run())


def test_list_switched_off_leaves_ha_list_alone():
    async def run():
        coord, _ = _coordinator(None)
        fake = coord.lists = FakeLists([("milk", False)])
        _linked(coord, "", 1000)
        await coord._sync_lists()
        ts = coord.notes["ha-list-shopping"]["updatedAt"]
        coord_mod.merge_remote(coord.notes, [{"id": "ha-list-shopping", "deleted": True, "mode": "sync", "updatedAt": ts + 1}])
        await coord._sync_lists()
        assert fake.pairs == [("milk", False)] and not fake.calls
        assert "ha-list-shopping" not in coord.list_history
    asyncio.run(run())


def test_list_missing_creates_issue():
    async def run():
        coord, _ = _coordinator(None)
        coord.lists = FakeLists(entity_id=None)
        coord.lists.entity_for = lambda kind: None
        _linked(coord, "- [ ] milk", 1000)
        await coord._sync_lists()
        assert any(i.startswith("list_missing_shopping") for i in Issues.created)
        assert coord.list_inbox["ha-list-shopping"]  # kept until the list exists
    asyncio.run(run())


def test_list_empty_note_never_empties_a_filled_list():
    async def run():
        coord, _ = _coordinator(None)
        fake = coord.lists = FakeLists([("milk", False), ("bread", True)])
        _linked(coord, "- [ ] milk\n- [x] bread", 1000)
        await coord._sync_lists()
        v1 = coord.notes["ha-list-shopping"]["updatedAt"]
        coord.outbox.clear()
        # the note comes back empty (re-created in the app, emptied file in Obsidian)
        _linked(coord, "", v1 + 10, baseAt=v1)
        _linked(coord, "\n  \n", v1 + 20)
        await coord._sync_lists()
        assert fake.pairs == [("milk", False), ("bread", True)] and not fake.calls
        # Home Assistant's list is sent again, newer than the empty note, marked as its own
        note = coord.notes["ha-list-shopping"]
        assert note["body"] == "- [ ] milk\n- [x] bread" and note["updatedAt"] > v1 + 20
        assert note["source"] == "homeassistant" and "baseAt" not in note
        assert coord.outbox == {"ha-list-shopping": "all"}
        # the empty version is not remembered as a base for later edits
        assert all(items for items in coord.list_history["ha-list-shopping"].values())
        # a real edit afterwards still works
        _linked(coord, "- [ ] milk\n- [x] bread\n- [ ] eggs", note["updatedAt"] + 1, baseAt=note["updatedAt"])
        await coord._sync_lists()
        assert fake.pairs == [("milk", False), ("bread", True), ("eggs", False)]
    asyncio.run(run())


def test_list_unavailable_is_left_alone():
    async def run():
        coord, hass = _coordinator(None)
        fake = coord.lists = FakeLists([("milk", False)])
        _linked(coord, "- [ ] milk", 1000)
        await coord._sync_lists()
        coord.outbox.clear()
        before = dict(coord.notes["ha-list-shopping"])
        for state in ("unavailable", "unknown", None):
            hass.states.overrides["todo.shopping_list"] = state
            fake.data = []  # an unreadable list looks empty
            _linked(coord, "- [ ] milk\n- [ ] eggs", 2000)
            await coord._sync_lists()
            assert coord.notes["ha-list-shopping"] == before and not coord.outbox
            assert coord.list_inbox["ha-list-shopping"]  # the edit waits for the list
            coord.list_inbox.clear()
    asyncio.run(run())


def test_list_ha_wins_conflicts_on_the_same_item():
    async def run():
        coord, _ = _coordinator(None)
        fake = coord.lists = FakeLists([("milk", False), ("bread", False), ("jam", False)])
        _linked(coord, "", 1000)
        await coord._sync_lists()
        v1 = coord.notes["ha-list-shopping"]["updatedAt"]
        # meanwhile in Home Assistant: milk ticked, bread removed, eggs added
        fake.ha_set("milk", True); fake.ha_remove("bread"); fake.ha_add("eggs")
        # the app, still on v1: removed milk, ticked bread, added eggs too, unticked nothing
        _linked(coord, "- [x] bread\n- [ ] jam\n- [ ] eggs", v1 + 1, baseAt=v1)
        await coord._sync_lists()
        # milk stays (HA changed it), bread stays gone, eggs once
        assert fake.pairs == [("milk", True), ("jam", False), ("eggs", False)]
        assert coord.notes["ha-list-shopping"]["body"] == "- [x] milk\n- [ ] jam\n- [ ] eggs"
    asyncio.run(run())


def test_list_change_in_ha_is_sent_right_away():
    async def run():
        coord, hass = _coordinator(None)
        coord.lists = FakeLists([("milk", False)])
        refreshes = []

        async def request_refresh():
            refreshes.append(1)

        coord.async_request_refresh = request_refresh
        hass.async_create_task = lambda c: asyncio.ensure_future(c)
        unsub = coord.async_watch_lists()
        # nothing linked yet: changes in Home Assistant don't wake us
        assert not hass.bus.deliver("state_changed", {"entity_id": "todo.shopping_list"})
        _linked(coord, "", 1000)
        await coord._sync_lists()
        assert hass.bus.deliver("state_changed", {"entity_id": "todo.shopping_list"}) == 1
        assert not hass.bus.deliver("state_changed", {"entity_id": "light.kitchen"})
        assert hass.bus.deliver("call_service", {"domain": "todo", "service": "add_item", "service_data": {"entity_id": ["todo.shopping_list"], "item": "x"}}) == 1
        assert not hass.bus.deliver("call_service", {"domain": "light", "service": "turn_on", "service_data": {"entity_id": "todo.shopping_list"}})
        assert hass.bus.deliver("shopping_list_updated", {}) == 1
        await asyncio.sleep(0)
        assert len(refreshes) == 3
        unsub()
        assert not hass.bus.listeners
    asyncio.run(run())


class InboxApi:
    """Just enough relay for _receive: one batch of messages, then an empty inbox."""

    def __init__(self, notes_from):
        self.batch = [
            {"id": f"m{i}", "kid": CIPHER.kid, "fromKind": kind, "data": CIPHER.seal(note)}
            for i, (note, kind) in enumerate(notes_from)
        ]

    async def inbox(self):
        batch, self.batch = self.batch, []
        return {"messages": batch, "more": False}

    async def ack(self, ids):
        pass


def _filled(coord):
    _linked(coord, "", 1000)


def test_list_delete_empties_it_and_keeps_the_name():
    async def run():
        coord, _ = _coordinator(None)
        fake = coord.lists = FakeLists([("milk", False), ("bread", True)])
        _filled(coord)
        await coord._sync_lists()
        v1 = coord.notes["ha-list-shopping"]["updatedAt"]
        coord.outbox.clear()
        # "Empty list" in the app: an empty version that says so
        _linked(coord, "", v1 + 1, cleared=True)
        await coord._sync_lists()
        assert fake.pairs == []
        note = coord.notes["ha-list-shopping"]
        assert note["body"] == "" and not note["deleted"] and "cleared" not in note
        assert coord.outbox == {"ha-list-shopping": "all"}  # sent, so Obsidian has its file back
        # renamed elsewhere (Obsidian file renamed): the name comes back
        fake.ha_add("eggs")
        _linked(coord, "- [ ] eggs", note["updatedAt"] + 1, title="Groceries")
        await coord._sync_lists()
        assert coord.notes["ha-list-shopping"]["title"] == "Shopping list"
        assert fake.pairs == [("eggs", False)]
    asyncio.run(run())


def test_list_deleted_in_obsidian_is_emptied_switched_off_in_app_is_unlinked():
    async def run():
        coord, _ = _coordinator(None)
        fake = coord.lists = FakeLists([("milk", False)])
        _filled(coord)
        await coord._sync_lists()
        ts = coord.notes["ha-list-shopping"]["updatedAt"]
        tomb = {"id": "ha-list-shopping", "title": "Shopping list", "type": "bullet", "body": "", "pinned": False,
                "mode": "sync", "createdAt": 1, "updatedAt": ts + 1, "deleted": True}
        # the file deleted in Obsidian: the list is emptied, the link stays
        coord.api = InboxApi([(tomb, "obsidian")])
        await coord._receive()
        await coord._sync_lists()
        assert fake.pairs == []
        assert not coord.notes["ha-list-shopping"]["deleted"]
        assert "todo.shopping_list" in coord._watched
        # switched off in the app (also an older app without "unlinked"): unlinked, list left alone
        fake.ha_add("tea")
        ts = coord.notes["ha-list-shopping"]["updatedAt"]
        coord.api = InboxApi([({**tomb, "updatedAt": ts + 1}, "app")])
        await coord._receive()
        await coord._sync_lists()
        assert fake.pairs == [("tea", False)]
        assert coord.notes["ha-list-shopping"]["deleted"] and "ha-list-shopping" not in coord.list_history
    asyncio.run(run())
