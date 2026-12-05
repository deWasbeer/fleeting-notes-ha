"""DataUpdateCoordinator for Fleeting Notes.

The server is a zero-knowledge relay (docs/API.md v2): it only passes on
end-to-end encrypted messages and keeps nothing once every recipient has
acknowledged them. Home Assistant therefore owns its own copy of the notes,
stored with ``homeassistant.helpers.storage.Store`` together with what still
has to be sent and the ids of sent messages that are not delivered yet.

Each poll follows the "Client algorithm" from docs/API.md:

1. status of the messages we sent (done -> forget, unknown -> send again);
2. inbox -> decrypt -> apply (LWW) -> save -> ack;
3. seed peers we haven't seen before with our live sync notes;
4. send everything changed locally (sync notes and tombstones -> ``"all"``).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_CALL_SERVICE, EVENT_STATE_CHANGED
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    FleetingNotesAccessError,
    FleetingNotesApi,
    FleetingNotesAuthError,
    FleetingNotesConflictError,
    FleetingNotesError,
    FleetingNotesStorageFullError,
)
from .const import (
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    EVENT_NEW_NOTE,
    ISSUE_KEY_LIST_MISSING,
    ISSUE_KEY_OUT_OF_DATE,
    STORAGE_VERSION,
    STORE_FORMAT,
    TOMBSTONE_TTL_MS,
)
from .e2e import DecryptError, NoteCipher
from .ha_lists import HaLists, to_items
from .lists import (
    LIST_NOTES,
    LIST_TITLES,
    Ops,
    diff,
    first_link_ops,
    parse_items,
    pick_base,
    remember,
    render_items,
)
from .notes import (
    COMPLETED_FIELD,
    build_note,
    clean_incoming,
    make_tombstone,
    merge_remote,
    next_updated_at,
    now_ms,
    outgoing,
    prune_tombstones,
)
from .photos import PHOTO_SUBDIR, remove_photo_dir

_LOGGER = logging.getLogger(__name__)

type FleetingNotesConfigEntry = ConfigEntry[FleetingNotesCoordinator]

# A send target: "all" or a list of endpoint ids (seeding a new peer).
Target = str | list[str]

MAX_INBOX_ROUNDS = 20


def storage_key(entry_id: str) -> str:
    """Storage key for a config entry."""
    return f"{DOMAIN}.{entry_id}"


def photo_dir(hass: HomeAssistant) -> str:
    """``<config>/www/fleeting_notes`` (only written by an early 0.3.0 build)."""
    return hass.config.path(*PHOTO_SUBDIR)


async def async_remove_photo_dir(hass: HomeAssistant) -> None:
    """Delete photos an early 0.3.0 build wrote. Errors are logged, never raised."""
    try:
        if await hass.async_add_executor_job(remove_photo_dir, photo_dir(hass)):
            _LOGGER.info("Fleeting Notes: removed the old photo folder %s", photo_dir(hass))
    except OSError as err:
        _LOGGER.warning("Fleeting Notes: could not remove the old photo folder: %s", err)


def _merge_target(current: Target | None, extra: Target) -> Target:
    if current == "all" or extra == "all":
        return "all"
    return sorted(set(current or []) | set(extra))


class FleetingNotesCoordinator(DataUpdateCoordinator[dict[str, dict[str, Any]]]):
    """Polls the relay and keeps the local note store."""

    config_entry: FleetingNotesConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: FleetingNotesConfigEntry,
        api: FleetingNotesApi,
        cipher: NoteCipher,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(
                seconds=entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
            ),
        )
        self.api = api
        self.cipher = cipher
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, storage_key(entry.entry_id)
        )
        self._lock = asyncio.Lock()
        # id -> note, including tombstones (deleted: true) for TOMBSTONE_TTL_MS.
        self.notes: dict[str, dict[str, Any]] = {}
        # note id -> target: changed locally, still to be sent.
        self.outbox: dict[str, Target] = {}
        # message id -> {"id": note id, "to": target}: sent, not yet delivered.
        self.sent: dict[str, dict[str, Any]] = {}
        self.known_peers: set[str] = set()
        # Sync notes created before this moment are the backlog: not announced.
        self.setup_at: int = 0
        self.last_sync: datetime | None = None
        self._key_issue = False
        # Linked list notes (lists.py): versions this HA has seen, per note id
        # ({updatedAt: [[text, done], …]}), and received edits still to apply.
        self.list_history: dict[str, dict[str, list]] = {}
        self.list_inbox: dict[str, list[dict[str, Any]]] = {}
        self.lists = HaLists(hass, entry)
        self._list_issues: set[str] = set()
        self._watched: set[str] = set()  # the to-do lists linked notes mirror
        self.data = self.notes

    # ------------------------------------------------------------------ store

    async def async_load_store(self) -> None:
        """Load the persisted state (migrating a v1 store if needed)."""
        await async_remove_photo_dir(self.hass)
        stored = await self._store.async_load() or {}
        self.notes.clear()
        self.notes.update(stored.get("notes") or {})
        if stored.get("format") == STORE_FORMAT:
            self.outbox = dict(stored.get("outbox") or {})
            self.sent = dict(stored.get("sent") or {})
            self.known_peers = set(stored.get("peers") or [])
            self.setup_at = int(stored.get("setup_at") or 0)
            lists = stored.get("lists") or {}
            self.list_history = dict(lists.get("history") or {})
            self.list_inbox = dict(lists.get("inbox") or {})
        else:
            # v1: notes + "pending" (sync notes whose upload failed). The old
            # server copy is gone; re-send pending edits and seed every peer.
            self.outbox = {
                note_id: "all"
                for note_id in stored.get("pending") or []
                if note_id in self.notes
            }
            self.sent = {}
            self.known_peers = set()
        if not self.setup_at:
            self.setup_at = now_ms()
        last = stored.get("last_sync")
        self.last_sync = dt_util.parse_datetime(last) if last else None
        self.data = self.notes

    async def _async_save(self) -> None:
        await self._store.async_save(
            {
                "format": STORE_FORMAT,
                "setup_at": self.setup_at,
                "last_sync": self.last_sync.isoformat() if self.last_sync else None,
                "notes": self.notes,
                "outbox": self.outbox,
                "sent": self.sent,
                "peers": sorted(self.known_peers),
                "lists": {"history": self.list_history, "inbox": self.list_inbox},
            }
        )

    @property
    def visible_notes(self) -> list[dict[str, Any]]:
        """Notes that are not tombstones (linked list notes live in their own HA list)."""
        return [n for n in self.notes.values() if not n.get("deleted") and n["id"] not in LIST_NOTES]

    # ------------------------------------------------------------------ poll

    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        try:
            async with self._lock:
                await self._check_key()
                await self._check_status()
                await self._receive()
                await self._sync_lists()
                await self._seed_peers()
                await self._flush_outbox()
                prune_tombstones(
                    self.notes, now_ms(), TOMBSTONE_TTL_MS, self._tracked_ids()
                )
                self.last_sync = dt_util.utcnow()
                await self._async_save()
        except FleetingNotesAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except FleetingNotesAccessError as err:
            raise UpdateFailed(
                f"No active Fleeting Notes access (notes are kept and sent later): {err}"
            ) from err
        except FleetingNotesStorageFullError as err:
            raise UpdateFailed(
                "The Fleeting Notes relay is full for this account; your changes "
                f"are kept and sent once there is room: {err}"
            ) from err
        except FleetingNotesConflictError as err:
            raise UpdateFailed(
                f"Fleeting Notes refused the message (encryption key mismatch): {err}"
            ) from err
        except FleetingNotesError as err:
            raise UpdateFailed(f"Error syncing Fleeting Notes: {err}") from err
        return self.notes

    async def _check_key(self) -> None:
        """The account's key ID must still be the one of our key."""
        info = await self.api.whoami()
        if info.get("kid") != self.cipher.kid:
            raise ConfigEntryAuthFailed(
                "The encryption key of this connection is out of date. "
                "Make a new connection key in the Fleeting Notes app."
            )

    def _tracked_ids(self) -> set[str]:
        return set(self.outbox) | {s.get("id") for s in self.sent.values()}

    def _queue(self, note_id: str, to: Target) -> None:
        note = self.notes.get(note_id)
        if note is None or note.get("mode") == "push":
            return  # Home Assistant never sends push notes
        self.outbox[note_id] = _merge_target(self.outbox.get(note_id), to)

    async def _check_status(self) -> None:
        """Step 1: forget delivered messages, re-send the ones the server lost."""
        if not self.sent:
            return
        status = await self.api.status(list(self.sent))
        changed = False
        for msg_id, state in status.items():
            if msg_id not in self.sent or state == "pending":
                continue
            tracked = self.sent.pop(msg_id)
            changed = True
            if state == "unknown":
                _LOGGER.debug("Message for note %s was lost, sending again", tracked.get("id"))
                self._queue(tracked.get("id"), tracked.get("to") or "all")
        if changed:
            await self._async_save()

    async def _receive(self) -> None:
        """Step 2: fetch, decrypt, apply, save, then ack."""
        bad = 0
        for _ in range(MAX_INBOX_ROUNDS):
            response = await self.api.inbox()
            received: list[dict[str, Any]] = []
            ack_ids: list[str] = []
            for msg in response["messages"]:
                if not isinstance(msg, dict) or not msg.get("id"):
                    continue
                if msg.get("kid") != self.cipher.kid:
                    bad += 1
                    continue
                try:
                    opened = self.cipher.open(str(msg.get("data") or ""))
                except DecryptError:
                    bad += 1
                    continue
                if (
                    isinstance(opened, dict)
                    and opened.get("id") in LIST_NOTES
                    and opened.get("deleted")
                    and msg.get("fromKind") != "app"
                ):
                    # A linked list is never deleted elsewhere (a deleted file in Obsidian):
                    # that empties it. Only the app's Settings switches the link off.
                    opened = {**opened, "deleted": False, "body": "", "cleared": True}
                received.append(opened)
                ack_ids.append(msg["id"])
            if not ack_ids:
                break
            # Edits of a linked list note are merged item by item (_sync_lists),
            # not "newest wins". Tombstones (the link was switched off) go the normal way.
            for note in received:
                if isinstance(note, dict) and note.get("id") in LIST_NOTES and not note.get("deleted"):
                    self.list_inbox.setdefault(note["id"], []).append(clean_incoming(note))
            received = [
                n for n in received
                if not (isinstance(n, dict) and n.get("id") in LIST_NOTES and not n.get("deleted"))
            ]
            result = merge_remote(self.notes, received)
            for note_id in result.new + result.updated + result.removed:
                # A newer version from elsewhere won; no need to send ours.
                if self.outbox.get(note_id) == "all":
                    del self.outbox[note_id]
            # Persist before acknowledging: once acked the server forgets it.
            await self._async_save()
            self._announce(result.new)
            await self.api.ack(ack_ids)
            if result.changed:
                _LOGGER.debug(
                    "Fleeting Notes: %d new, %d updated, %d removed",
                    len(result.new),
                    len(result.updated),
                    len(result.removed),
                )
            if not response.get("more"):
                break
        self._report_bad_messages(bad)

    @callback
    def async_watch_lists(self) -> CALLBACK_TYPE:
        """A change made in a linked Home Assistant list is sent right away, not at the next poll.

        Home Assistant is where these lists live: the app fetches them when a list is opened,
        so the version on the relay should be the current one.
        """

        @callback
        def state_changed(event: Event) -> bool:
            return event.data.get("entity_id") in self._watched

        @callback
        def service_called(event: Event) -> bool:
            if event.data.get("domain") != "todo" or not self._watched:
                return False
            ids = (event.data.get("service_data") or {}).get("entity_id")
            ids = {ids} if isinstance(ids, str) else set(ids or [])
            return bool(ids & self._watched)

        @callback
        def shopping_list_changed(event: Event) -> bool:
            return bool(self._watched)

        @callback
        def changed(event: Event) -> None:
            self.hass.async_create_task(self.async_request_refresh())

        unsubs = [
            self.hass.bus.async_listen(EVENT_STATE_CHANGED, changed, event_filter=state_changed),
            self.hass.bus.async_listen(EVENT_CALL_SERVICE, changed, event_filter=service_called),
            self.hass.bus.async_listen("shopping_list_updated", changed, event_filter=shopping_list_changed),
        ]

        @callback
        def unsub() -> None:
            for u in unsubs:
                u()

        return unsub

    async def _sync_lists(self) -> None:
        """Keep each linked list note and its Home Assistant to-do list the same."""
        self._watched = set()
        for note_id, kind in LIST_NOTES.items():
            note = self.notes.get(note_id)
            inbox = self.list_inbox.get(note_id) or []
            if note is not None and note.get("deleted"):
                # Switched off: forget the link, leave Home Assistant's list alone.
                inbox = [n for n in inbox if n["updatedAt"] > int(note.get("updatedAt") or 0)]
                if not inbox:
                    self.list_inbox.pop(note_id, None)
                    self.list_history.pop(note_id, None)
                    continue
            if note is None and not inbox:
                continue
            entity_id = self.lists.entity_for(kind)
            self._report_list_missing(kind, entity_id is None)
            if entity_id is None:
                continue  # keep the edits until the list exists
            self._watched.add(entity_id)
            state = self.hass.states.get(entity_id)
            if state is None or state.state in ("unavailable", "unknown"):
                # A list that can't be read looks empty: never mirror (or edit) it now.
                continue
            history = self.list_history.setdefault(note_id, {})
            resend = False  # send Home Assistant's version even if it equals the newest note
            latest = None if note is None or note.get("deleted") else note
            try:
                for incoming in sorted(inbox, key=lambda n: n["updatedAt"]):
                    new = parse_items(incoming.get("body"))
                    if latest is None or incoming["updatedAt"] > int(latest.get("updatedAt") or 0):
                        latest = incoming
                    if not new:
                        if incoming.get("cleared"):
                            # "Delete" on the list (app, Obsidian): empty it.
                            current = to_items(await self.lists.items(entity_id))
                            if current:
                                await self.lists.apply(entity_id, Ops(remove=current))
                            resend = True
                        # Otherwise an empty note never empties the list (a note re-created
                        # empty, an emptied file): Home Assistant's list wins and is sent back.
                        continue
                    base = pick_base(history, incoming, new)
                    if base is None:
                        current = to_items(await self.lists.items(entity_id))
                        ops = first_link_ops(current, new)
                    else:
                        ops = diff(base, new)
                    if ops:
                        await self.lists.apply(entity_id, ops)
                    remember(history, incoming["updatedAt"], new)
                merged = to_items(await self.lists.items(entity_id))
            except HomeAssistantError as err:
                _LOGGER.warning("Fleeting Notes: could not update %s (%s); trying again later", entity_id, err)
                continue
            self.list_inbox.pop(note_id, None)
            if latest is None:
                continue
            body = render_items(merged)
            latest = {k: v for k, v in latest.items() if k not in ("cleared", "unlinked")}
            if latest.get("body") == body and latest.get("title") == LIST_TITLES[kind] and not resend:
                self.notes[note_id] = latest
                remember(history, int(latest["updatedAt"]), merged)
                continue
            # Home Assistant's list differs from the newest note: that is the new version.
            note = {
                **{k: v for k, v in latest.items() if k != "baseAt"},
                "source": "homeassistant",  # the app takes an empty list only from here
                "title": LIST_TITLES[kind],  # a linked list keeps its name
                "type": "bullet",
                "mode": "sync",
                "deleted": False,
                "body": body,
                "updatedAt": next_updated_at(latest),
            }
            self.notes[note_id] = note
            remember(history, note["updatedAt"], merged)
            self._queue(note_id, "all")

    def _report_list_missing(self, kind: str, missing: bool) -> None:
        issue_id = f"{ISSUE_KEY_LIST_MISSING}_{kind}_{self.config_entry.entry_id}"
        if missing and issue_id not in self._list_issues:
            self._list_issues.add(issue_id)
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=f"{ISSUE_KEY_LIST_MISSING}_{kind}",
            )
        elif not missing and issue_id in self._list_issues:
            self._list_issues.discard(issue_id)
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    def _announce(self, note_ids: list[str]) -> None:
        for note_id in note_ids:
            note = self.notes.get(note_id)
            if note is None or note.get("deleted"):
                continue
            # Don't announce the backlog of sync notes on the first import.
            if note.get("mode") != "push" and int(note.get("createdAt") or 0) < self.setup_at:
                continue
            self.hass.bus.async_fire(
                EVENT_NEW_NOTE,
                {
                    "config_entry_id": self.config_entry.entry_id,
                    "id": note_id,
                    "title": note.get("title") or "",
                    "type": note.get("type"),
                    "mode": note.get("mode"),
                    "body": note.get("body") or "",
                    "pinned": bool(note.get("pinned")),
                },
            )

    def _report_bad_messages(self, bad: int) -> None:
        issue_id = f"{ISSUE_KEY_OUT_OF_DATE}_{self.config_entry.entry_id}"
        if bad and not self._key_issue:
            self._key_issue = True
            _LOGGER.warning(
                "Fleeting Notes: %d message(s) could not be decrypted with this "
                "connection's key; they are left on the server. Make a new "
                "connection key in the Fleeting Notes app",
                bad,
            )
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_KEY_OUT_OF_DATE,
                translation_placeholders={"title": self.config_entry.title},
            )
        elif not bad and self._key_issue:
            self._key_issue = False
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    async def _seed_peers(self) -> None:
        """Step 4 (queued before sending): give new peers our live sync notes."""
        peers = {p["id"] for p in await self.api.peers()}
        new = sorted(peers - self.known_peers)
        if new:
            for note in self.notes.values():
                if note.get("mode") == "sync" and not note.get("deleted"):
                    self._queue(note["id"], new)
        self.known_peers = peers

    async def _flush_outbox(self) -> None:
        """Step 3: encrypt and send every note changed locally."""
        items: list[tuple[str, Target]] = []
        messages: list[dict[str, Any]] = []
        for note_id, to in list(self.outbox.items()):
            note = self.notes.get(note_id)
            if note is None or note.get("mode") == "push":
                del self.outbox[note_id]
                continue
            items.append((note_id, to))
            messages.append(self.cipher.message(outgoing(note), to))
        if not messages:
            return
        results = await self.api.send(messages)
        for (note_id, to), res in zip(items, results, strict=True):
            self.outbox.pop(note_id, None)
            if not isinstance(res, dict) or not res.get("id"):
                continue
            if not res.get("recipients"):
                continue  # nobody to deliver to; new peers get seeded later
            if to == "all":
                # The server replaced the older version; stop tracking it.
                for msg_id in [
                    m for m, s in self.sent.items() if s.get("id") == note_id and s.get("to") == "all"
                ]:
                    del self.sent[msg_id]
            self.sent[res["id"]] = {"id": note_id, "to": to}
        await self._async_save()

    # ------------------------------------------------------------------ writes

    async def _async_send_now(self) -> None:
        """Try to send the outbox right away; keep it queued if that fails.

        Caller holds the lock.
        """
        try:
            await self._flush_outbox()
        except FleetingNotesAuthError as err:
            await self._async_save()
            self.config_entry.async_start_reauth(self.hass)
            raise HomeAssistantError(f"Fleeting Notes: {err}") from err
        except FleetingNotesError as err:
            _LOGGER.info("Fleeting Notes: change queued, sending later (%s)", err)
        await self._async_save()

    async def _async_write(self, note: dict[str, Any]) -> None:
        async with self._lock:
            self.notes[note["id"]] = note
            self._queue(note["id"], "all")
            try:
                await self._async_send_now()
            finally:
                self.async_set_updated_data(self.notes)

    async def async_create_note(
        self, title: str, body: str = "", pinned: bool = False
    ) -> dict[str, Any]:
        """Create a new sync note."""
        note = build_note(title, body, pinned)
        await self._async_write(note)
        return self.notes.get(note["id"], note)

    async def async_update_note(
        self,
        note_id: str,
        *,
        title: str | None = None,
        body: str | None = None,
        pinned: bool | None = None,
    ) -> None:
        """Edit a note. Push notes are only edited locally."""
        current = self.notes.get(note_id)
        if current is None or current.get("deleted"):
            raise HomeAssistantError(f"Unknown note {note_id}")
        note = dict(current)
        if title is not None:
            note["title"] = title
        if body is not None:
            note["body"] = body
            if note.get("type") in ("text", "bullet"):
                note["type"] = "bullet" if body.startswith("- ") else "text"
        if pinned is not None:
            note["pinned"] = pinned
        if note == current:
            return
        note["updatedAt"] = next_updated_at(current)

        if note.get("mode") == "push":
            async with self._lock:
                self.notes[note_id] = note
                await self._async_save()
            self.async_set_updated_data(self.notes)
            return
        await self._async_write(note)

    async def async_set_completed(self, note_id: str, completed: bool) -> None:
        """Tick a note off (or back on) in Home Assistant's to-do list.

        Local only: the note keeps its updatedAt and nothing is sent. Removing
        completed notes ("Remove completed items") goes through async_delete_notes.
        """
        current = self.notes.get(note_id)
        if current is None or current.get("deleted"):
            raise HomeAssistantError(f"Unknown note {note_id}")
        if bool(current.get(COMPLETED_FIELD)) == completed:
            return
        note = dict(current)
        if completed:
            note[COMPLETED_FIELD] = now_ms()
        else:
            note.pop(COMPLETED_FIELD, None)
        async with self._lock:
            self.notes[note_id] = note
            await self._async_save()
        self.async_set_updated_data(self.notes)

    async def async_delete_notes(self, note_ids: list[str]) -> None:
        """Delete notes: sync notes everywhere, push notes only in HA.

        Both leave a local tombstone so an older copy can't bring them back.
        """
        async with self._lock:
            for note_id in note_ids:
                current = self.notes.get(note_id)
                if current is None or current.get("deleted"):
                    continue
                self.notes[note_id] = make_tombstone(current, next_updated_at(current))
                self._queue(note_id, "all")  # no-op for push notes
            try:
                await self._async_send_now()
            finally:
                self.async_set_updated_data(self.notes)

    async def async_remove_store(self) -> None:
        """Delete the persisted data (config entry removed)."""
        await async_remove_photo_dir(self.hass)
        await self._store.async_remove()
