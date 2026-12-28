"""Diagnostics for the Polyaire ZoneTouch 3 integration.

The download includes the raw data of the last response of each kind, which
is what is needed to debug protocol parsing without digging through logs.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .coordinator import ZoneTouch3ConfigEntry
from .zonetouch3 import redact_response

TO_REDACT = {"system_id", "name", "installer", "installer_phone"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ZoneTouch3ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data
    state = coordinator.data

    return {
        "config": dict(entry.data),
        "last_update_success": coordinator.last_update_success,
        "system": async_redact_data(asdict(state.system), TO_REDACT),
        "zones": [
            async_redact_data(asdict(zone) | {"power": zone.power.name}, TO_REDACT)
            for _, zone in sorted(state.zones.items())
        ],
        "raw_responses": {
            kind: redact_response(kind, data).hex()
            for kind, data in sorted(coordinator.client.last_responses.items())
        },
    }
