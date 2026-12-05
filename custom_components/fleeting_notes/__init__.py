"""The Fleeting Notes integration."""

from __future__ import annotations

from datetime import timedelta

import voluptuous as vol

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import ConfigEntryAuthFailed, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from .api import FleetingNotesApi
from .const import (
    ATTR_BODY,
    ATTR_CONFIG_ENTRY_ID,
    ATTR_PINNED,
    ATTR_TITLE,
    CONF_API_KEY,
    CONF_ENC_KEY,
    CONF_SCAN_INTERVAL,
    SERVER_URL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    SERVICE_CREATE_NOTE,
    SERVICE_SYNC_NOW,
    STORAGE_VERSION,
)
from .coordinator import (
    FleetingNotesConfigEntry,
    FleetingNotesCoordinator,
    async_remove_photo_dir,
    storage_key,
)
from .e2e import ConnectionKeyError, NoteCipher

PLATFORMS: list[Platform] = [Platform.TODO, Platform.SENSOR]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

SYNC_NOW_SCHEMA = vol.Schema({vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string})
CREATE_NOTE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Required(ATTR_TITLE): cv.string,
        vol.Optional(ATTR_BODY, default=""): cv.string,
        vol.Optional(ATTR_PINNED, default=False): cv.boolean,
    }
)


def _loaded_entries(
    hass: HomeAssistant, entry_id: str | None
) -> list[FleetingNotesConfigEntry]:
    """Return the targeted (or all) loaded config entries."""
    if entry_id:
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="entry_not_found",
                translation_placeholders={"entry_id": entry_id},
            )
        entries = [entry]
    else:
        entries = hass.config_entries.async_entries(DOMAIN)
    loaded = [e for e in entries if e.state is ConfigEntryState.LOADED]
    if not loaded:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="not_loaded"
        )
    return loaded


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the integration services."""

    async def sync_now(call: ServiceCall) -> None:
        for entry in _loaded_entries(hass, call.data.get(ATTR_CONFIG_ENTRY_ID)):
            await entry.runtime_data.async_refresh()

    async def create_note(call: ServiceCall) -> ServiceResponse:
        entry = _loaded_entries(hass, call.data.get(ATTR_CONFIG_ENTRY_ID))[0]
        note = await entry.runtime_data.async_create_note(
            call.data[ATTR_TITLE], call.data[ATTR_BODY], call.data[ATTR_PINNED]
        )
        return {"id": note["id"], "title": note.get("title", "")}

    hass.services.async_register(DOMAIN, SERVICE_SYNC_NOW, sync_now, SYNC_NOW_SCHEMA)
    hass.services.async_register(
        DOMAIN,
        SERVICE_CREATE_NOTE,
        create_note,
        CREATE_NOTE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: FleetingNotesConfigEntry) -> bool:
    """Set up Fleeting Notes from a config entry."""
    # Entries made with a v1 key have no encryption key: ask for a new key.
    try:
        cipher = NoteCipher(entry.data.get(CONF_ENC_KEY) or "")
    except ConnectionKeyError as err:
        raise ConfigEntryAuthFailed(
            "This is an old connection key. Make a new one in the Fleeting Notes app."
        ) from err
    api = FleetingNotesApi(
        async_get_clientsession(hass),
        SERVER_URL,
        entry.data[CONF_API_KEY],
    )
    coordinator = FleetingNotesCoordinator(hass, entry, api, cipher)
    await coordinator.async_load_store()
    entry.runtime_data = coordinator

    # Notes are kept locally, so the integration stays usable while the server
    # is offline: do a non-blocking first refresh instead of raising NotReady.
    # An invalid key still triggers a re-authentication flow.
    await coordinator.async_refresh()

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    entry.async_on_unload(coordinator.async_watch_lists())
    return True


async def _async_options_updated(
    hass: HomeAssistant, entry: FleetingNotesConfigEntry
) -> None:
    """Apply a new poll interval without reloading."""
    entry.runtime_data.update_interval = timedelta(
        seconds=entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
    )
    await entry.runtime_data.async_request_refresh()


async def async_unload_entry(hass: HomeAssistant, entry: FleetingNotesConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: FleetingNotesConfigEntry) -> None:
    """Remove the local note copy when the integration is deleted."""
    store = Store(hass, STORAGE_VERSION, storage_key(entry.entry_id))
    stored = await store.async_load() or {}
    notes = stored.get("notes") or {}
    await async_remove_photo_dir(hass)
    await store.async_remove()
