"""Config flow for the Polyaire ZoneTouch 3 integration."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_PORT

from .const import DOMAIN, MODEL
from .zonetouch3 import (
    DEFAULT_PORT,
    ZoneTouch3Client,
    ZoneTouch3ConnectionError,
    ZoneTouch3Error,
    ZoneTouchState,
)

_LOGGER = logging.getLogger(__name__)

STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): str,
        vol.Required(CONF_PORT, default=DEFAULT_PORT): int,
    }
)


class ZoneTouch3ConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for ZoneTouch 3."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the console address and verify we can talk to it."""
        errors: dict[str, str] = {}
        if user_input is not None:
            state = await self._async_try_connect(user_input, errors)
            if state is not None:
                if state.system.system_id:
                    await self.async_set_unique_id(state.system.system_id)
                    # Adding a console that is already set up at a different
                    # address (e.g. after its IP changed) moves the existing
                    # entry to the new address instead of leaving it stale.
                    self._abort_if_unique_id_configured(updates=user_input)
                return self.async_create_entry(
                    title=state.system.name or MODEL, data=user_input
                )

        return self.async_show_form(
            step_id="user", data_schema=STEP_USER_SCHEMA, errors=errors
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the address of a console that is already set up."""
        errors: dict[str, str] = {}
        entry = self._get_reconfigure_entry()
        if user_input is not None:
            state = await self._async_try_connect(user_input, errors)
            if state is not None:
                # An entry has no unique ID if its console did not report one.
                if entry.unique_id is not None:
                    await self.async_set_unique_id(state.system.system_id)
                    self._abort_if_unique_id_mismatch(reason="wrong_console")
                return self.async_update_reload_and_abort(
                    entry, data_updates=user_input
                )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                STEP_USER_SCHEMA, user_input or entry.data
            ),
            errors=errors,
        )

    async def _async_try_connect(
        self, user_input: dict[str, Any], errors: dict[str, str]
    ) -> ZoneTouchState | None:
        """Read the state of the console, or fill in what went wrong."""
        client = ZoneTouch3Client(user_input[CONF_HOST], user_input[CONF_PORT])
        try:
            return await client.async_get_state()
        except ZoneTouch3ConnectionError as err:
            _LOGGER.error(
                "Cannot connect to ZoneTouch 3 at %s:%s: %s",
                user_input[CONF_HOST],
                user_input[CONF_PORT],
                err,
            )
            errors["base"] = "cannot_connect"
        except ZoneTouch3Error as err:
            _LOGGER.error(
                "Unexpected response from ZoneTouch 3 at %s:%s: %s",
                user_input[CONF_HOST],
                user_input[CONF_PORT],
                err,
            )
            errors["base"] = "invalid_response"
        except Exception:
            _LOGGER.exception("Unexpected error connecting to ZoneTouch 3")
            errors["base"] = "unknown"
        finally:
            await client.async_close()
        return None
