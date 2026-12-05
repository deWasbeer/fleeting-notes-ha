"""Config flow for Fleeting Notes."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import (
    FleetingNotesAccessError,
    FleetingNotesAuthError,
    FleetingNotesConnectionError,
    FleetingNotesError,
    KeyMismatchError,
    WrongTargetError,
    validate_connection,
)
from .const import (
    CONF_API_KEY,
    CONF_ENC_KEY,
    CONF_SCAN_INTERVAL,
    CONF_SHOPPING_LIST,
    CONF_TODO_LIST,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
    SERVER_URL,
    TARGET,
)
from .e2e import InvalidConnectionKeyError, OldConnectionKeyError

_LOGGER = logging.getLogger(__name__)

KEY_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


def _unique_id(info: Mapping[str, Any]) -> str:
    return f"{str(info.get('email', '')).lower()}_{TARGET}"


class FleetingNotesConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Fleeting Notes."""

    VERSION = 1
    MINOR_VERSION = 1

    async def _async_try(
        self, url: str, key: str, errors: dict[str, str]
    ) -> tuple[dict[str, Any], dict[str, str]] | None:
        """Validate the connection key; return (whoami info, entry data) or None.

        Only the fnk_ token is sent to the server; the encryption key after the
        dot stays in the config entry and is never logged.
        """
        try:
            info, token, k64 = await validate_connection(
                async_get_clientsession(self.hass), url, key
            )
            return info, {CONF_API_KEY: token, CONF_ENC_KEY: k64}
        except OldConnectionKeyError:
            errors["base"] = "old_key"
        except InvalidConnectionKeyError:
            errors["base"] = "invalid_key"
        except KeyMismatchError:
            errors["base"] = "key_mismatch"
        except FleetingNotesAuthError:
            errors["base"] = "invalid_auth"
        except FleetingNotesAccessError:
            errors["base"] = "no_access"
        except FleetingNotesConnectionError:
            errors["base"] = "cannot_connect"
        except WrongTargetError:
            errors["base"] = "wrong_target"
        except FleetingNotesError:
            errors["base"] = "cannot_connect"
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Unexpected error validating Fleeting Notes key")
            errors["base"] = "unknown"
        return None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the connection key."""
        errors: dict[str, str] = {}
        if user_input is not None:
            found = await self._async_try(SERVER_URL, user_input[CONF_API_KEY], errors)
            if found is not None:
                info, key_data = found
                await self.async_set_unique_id(_unique_id(info))
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=f"Fleeting Notes ({info.get('email')})",
                    data=key_data,
                )

        schema = vol.Schema({vol.Required(CONF_API_KEY): KEY_SELECTOR})
        return self.async_show_form(
            step_id="user",
            data_schema=schema,
            errors=errors,
            description_placeholders={"url": SERVER_URL},
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Key revoked or invalid: ask for a new one."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Enter a new connection key."""
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        if user_input is not None:
            found = await self._async_try(SERVER_URL, user_input[CONF_API_KEY], errors)
            if found is not None:
                info, key_data = found
                await self.async_set_unique_id(_unique_id(info))
                self._abort_if_unique_id_mismatch(reason="wrong_account")
                return self.async_update_reload_and_abort(
                    entry, data_updates=key_data
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_API_KEY): KEY_SELECTOR}),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow."""
        return FleetingNotesOptionsFlow()


class FleetingNotesOptionsFlow(OptionsFlow):
    """Poll interval, and which to-do lists the app's list notes mirror."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the options."""
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        current = self.config_entry.options.get(
            CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
        )
        schema = vol.Schema(
            {
                vol.Required(CONF_SCAN_INTERVAL, default=current): vol.All(
                    vol.Coerce(int),
                    vol.Range(min=MIN_SCAN_INTERVAL, max=MAX_SCAN_INTERVAL),
                ),
                # Empty: found by itself (the Shopping List integration; a Local
                # To-do list called "To-do", or the only Local To-do list).
                **{
                    vol.Optional(
                        key,
                        description={"suggested_value": self.config_entry.options.get(key)},
                    ): EntitySelector(EntitySelectorConfig(domain="todo"))
                    for key in (CONF_SHOPPING_LIST, CONF_TODO_LIST)
                },
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
