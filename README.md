# Fleeting Notes for Home Assistant

> **Get the app: [www.fleeting-notes.com](https://www.fleeting-notes.com)**: open it on your phone and add it to
> your home screen. Then make a connection key in the app under *Settings*. Help: [fleeting-notes.com/docs](https://www.fleeting-notes.com/docs/#home-assistant).

Brings the notes you capture in the [Fleeting Notes](https://www.fleeting-notes.com) app into Home Assistant.

What you get:

- A **To-do list** called **Fleeting Notes** (`todo.fleeting_notes`) that holds all your notes. Pinned notes start with 📌 and voice notes show their length. You can add, edit and delete notes from Home Assistant. Tick notes off and use *Remove completed items* to remove them all at once (ticking off stays in Home Assistant; removing deletes them like any other delete).
- A **Count** sensor (the number of notes) and a **Last sync** sensor (a timestamp).
- An event called **`fleeting_notes_new_note`** for each new note, so automations can react to it (for example, read it out with TTS).
- Two services: `fleeting_notes.sync_now` and `fleeting_notes.create_note`.

## What you need

- **Home Assistant 2025.1 or newer**, with [HACS](https://hacs.xyz) to install the integration (or copy it in by hand, see *Installation*).
- **Internet access from Home Assistant**, outgoing only: it fetches notes from `www.fleeting-notes.com` over HTTPS every minute.
- **No Nabu Casa / Home Assistant Cloud** subscription, **no port forwarding** and **no remote access** set up: nothing connects *to* your Home Assistant. Your phone syncs from anywhere (home Wi-Fi or mobile data): the app and Home Assistant never talk directly; both use the relay. If Home Assistant can't reach the internet (a firewall or VLAN rule), nothing arrives, also not on your home network; notes wait on the relay for up to 7 days.
- The **Fleeting Notes app** with an account, to make the connection key.
- For the shopping list and to-do list sync: the built-in **Shopping List** integration (new installations have it) and/or a **Local To-do** list. Both are part of Home Assistant; no extra download.

## Privacy: end-to-end encrypted

Notes are **end-to-end encrypted** (AES-256-GCM). They are encrypted on the device that sends them and decrypted in Home Assistant, with a key the server never sees. The server is only a relay: it holds the encrypted messages **in memory** until every device has collected them, then deletes them. It **stores no notes**.

The connection key you paste into Home Assistant (`fnk_….…`) contains that encryption key (the part after the dot). Only the `fnk_…` part is sent to the server; the rest stays in Home Assistant. **Keep the connection key private**: anyone who has it can read your notes.

## Push vs sync notes

| Mode | Behaviour in Home Assistant |
|---|---|
| **push** (one-way) | Delivered to Home Assistant and acknowledged. Once every connected target has it, the app removes it, but Home Assistant **keeps its copy**. Edits and deletes in HA only change HA's copy. |
| **sync** (two-way) | Edits in HA are sent to your other devices, and their edits come to HA. The newest `updatedAt` wins. Deleting it in HA deletes it everywhere. |

Notes created in Home Assistant are always **sync** notes. If the body starts with `- `, the note is a bullet note.

Home Assistant keeps its own copy of the notes in `.storage/fleeting_notes.<entry_id>` (decrypted, like the rest of your Home Assistant data). The list still works when the server can't be reached. Changes you make while offline are queued and sent on the next successful sync; if the server restarted before a device collected them, they are sent again. Deleted notes are remembered for 90 days so an older copy can't bring them back.

Voice notes show their length, but the recording itself is not kept in Home Assistant. Photo notes show **📷 Photo**: Home Assistant never stores or shows the photo itself, so it stays end-to-end encrypted between the app and Obsidian.

## Network use, account and payments

- This integration talks to the Fleeting Notes server (default `https://www.fleeting-notes.com`, you can enter your own). It only sends and receives **end-to-end encrypted** messages; the server relays them in memory and never stores notes.
- You need a Fleeting Notes account in the app to make a connection key. What the server keeps (your email, your devices and connections with their last-seen time, connection keys in hashed form, sync times on the free plan, payment records for a paid plan) is described in the [privacy policy](https://www.fleeting-notes.com/privacy/).
- Receiving and sending notes in Home Assistant is free and never counted. The free plan of the app allows 2 syncs a week from the phone; a paid plan removes that limit.

## Installation

### Marketplace / HACS

[![Open in Home Assistant](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=deWasbeer&repository=fleeting-notes-ha&category=integration)

Until it is listed in the default catalog, add it as a custom repository:

1. In HACS, open ⋮ → **Custom repositories**.
2. Add `https://github.com/deWasbeer/fleeting-notes-ha` with the type **Integration**.
3. Install **Fleeting Notes** and restart Home Assistant.

### Manual

Copy `custom_components/fleeting_notes` to `<config>/custom_components/fleeting_notes`, then restart Home Assistant.

## Setup

1. In the Fleeting Notes app, open **Settings → Home Assistant** and tap **Generate connection key**. That gives a connection key (`fnk_<token>.<encryption key>`), shown only once.
2. In Home Assistant, go to **Settings → Devices & services → Add integration → Fleeting Notes**.
3. Paste the whole key, including the part after the dot. The integration always talks to `https://www.fleeting-notes.com`; there is nothing else to set up.

Click **Configure** on the integration to change the poll interval (the default is 60 seconds) or choose which lists the app's list notes mirror (see below). If you revoke the key, or make a new encryption key in the app, Home Assistant asks you to re-authenticate with a new connection key.

## Shopping list and to-do list

In the app, **Settings → Home Assistant → Sync my shopping list / Sync my to-do list** makes a pinned checklist note that this integration keeps equal to a Home Assistant to-do list:

- **Shopping list**: the list of the built-in Shopping List integration;
- **To-do**: a Local To-do list called "To-do" (or your only Local To-do list).

Pick other lists under **Configure**. Items are matched by text and changes are merged per item (an item added in the app and another one added in Home Assistant both stay). Home Assistant has the real list: a change made in Home Assistant goes out right away, the app fetches it when the list is opened, and where the same item was changed in both places at once, Home Assistant's change wins. The note keeps its name (renaming it elsewhere is undone) and is never deleted: deleting it in the app or deleting the file in Obsidian empties the list. Switching it off in the app leaves the Home Assistant list untouched. An empty note never empties a list (a note switched off and on again, an emptied file in Obsidian): Home Assistant's list wins and fills the note again; clear a list in Home Assistant itself. While a list is unavailable, nothing is read or changed. If a list can't be found, a notice appears under *Settings → System → Repairs*. These notes don't appear in `todo.fleeting_notes`.

Upgrading from 0.1.x: old keys (`fnk_…` without a dot) no longer work. Home Assistant asks you to re-authenticate; make a new connection key in the app. Your notes in Home Assistant are kept.

## Services

```yaml
# Sync now (receive new notes, send changes)
action: fleeting_notes.sync_now

# Create a two-way note (returns {id, title} when called with response_variable)
action: fleeting_notes.create_note
data:
  title: Buy coffee filters
  body: |
    - medium roast
    - paper filters
  pinned: false
```

## Event `fleeting_notes_new_note`

Data: `id`, `title`, `type` (`text` | `voice` | `bullet`), `mode` (`push` | `sync`), `body`, `pinned`, `config_entry_id`.

The event is not fired for sync notes that were created before the integration was set up (the backlog your other devices send to a new connection), so they are not all announced at once. Push notes waiting for delivery do fire it.

## Automation example: announce new notes

```yaml
automation:
  - alias: Announce new fleeting notes
    triggers:
      - trigger: event
        event_type: fleeting_notes_new_note
    conditions:
      - condition: template
        value_template: "{{ trigger.event.data.mode == 'push' }}"
    actions:
      - action: tts.speak
        target:
          entity_id: tts.home_assistant_cloud
        data:
          media_player_entity_id: media_player.kitchen
          message: >
            New {{ trigger.event.data.type }} note:
            {{ trigger.event.data.title }}
```

## Development

The tests below need only `aiohttp`, `cryptography` and `pytest`, not Home Assistant. They check the crypto test vectors from `docs/API.md` and run `api.py`, the merge logic and the coordinator against a fake in-memory relay.

```bash
pip install aiohttp cryptography pytest
pytest home-assistant/tests -q
```

An interop test runs against the real server when `FN_SERVER` is set (it is skipped otherwise):

```bash
PORT=18555 DATA_DIR=$(mktemp -d) LOCAL_MODE=true SMTP_HOST= node server/src/index.js &
FN_SERVER=http://127.0.0.1:18555 pytest home-assistant/tests -q
```
