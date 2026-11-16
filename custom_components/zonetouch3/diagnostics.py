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
from .zonetouch3 import RESPONSE_SYSTEM_INFO, redact_system_info

TO_REDACT = {"system_id", "name", "installer", "installer_phone"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ZoneTouch3ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data
    state = coordinator.data

    raw_responses = dict(coordinator.client.last_responses)
    if RESPONSE_SYSTEM_INFO in raw_responses:
        raw_responses[RESPONSE_SYSTEM_INFO] = redact_system_info(
            raw_responses[RESPONSE_SYSTEM_INFO]
        )

    return {
        "config": dict(entry.data),
        "last_update_success": coordinator.last_update_success,
        "system": async_redact_data(asdict(state.system), TO_REDACT),
        "zones": [
            {
                "number": zone.number,
                "name": zone.name,
                "power": zone.power.name,
                "percentage": zone.percentage,
                "turbo_supported": zone.turbo_supported,
                "spill_active": zone.spill_active,
                "temperature": zone.temperature,
            }
            for _, zone in sorted(state.zones.items())
        ],
        "raw_responses": {
            kind: data.hex() for kind, data in sorted(raw_responses.items())
        },
    }
