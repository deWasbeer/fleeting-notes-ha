"""Constants for the Fleeting Notes integration."""

from __future__ import annotations

DOMAIN = "fleeting_notes"

CONF_API_KEY = "api_key"  # the fnk_… token (sent to the server)
CONF_ENC_KEY = "enc_key"  # K, base64url (never sent, never logged)
CONF_SCAN_INTERVAL = "scan_interval"
# Which Home Assistant to-do list a linked list note mirrors (empty: found automatically).
CONF_SHOPPING_LIST = "shopping_list_entity"
CONF_TODO_LIST = "todo_list_entity"

# The one Fleeting Notes relay. Not configurable: there is no other server.
SERVER_URL = "https://www.fleeting-notes.com"
DEFAULT_SCAN_INTERVAL = 60  # seconds
MIN_SCAN_INTERVAL = 15
MAX_SCAN_INTERVAL = 86400

# The connector target this integration must be registered as on the server.
TARGET = "homeassistant"

STORAGE_VERSION = 1
STORE_FORMAT = 2  # v2 relay layout inside the version 1 store

# Keep local tombstones this long so an older copy can't bring a deleted note back.
TOMBSTONE_TTL_MS = 90 * 86_400_000

ISSUE_KEY_OUT_OF_DATE = "key_out_of_date"
ISSUE_KEY_LIST_MISSING = "list_missing"

EVENT_NEW_NOTE = "fleeting_notes_new_note"

SERVICE_SYNC_NOW = "sync_now"
SERVICE_CREATE_NOTE = "create_note"

ATTR_CONFIG_ENTRY_ID = "config_entry_id"
ATTR_TITLE = "title"
ATTR_BODY = "body"
ATTR_PINNED = "pinned"

PIN_PREFIX = "📌 "
VOICE_MARKER = "🎙️"
PHOTO_MARKER = "📷"
