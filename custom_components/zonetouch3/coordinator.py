"""Data update coordinator for the Polyaire ZoneTouch 3 integration."""

from __future__ import annotations

from datetime import timedelta
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DOMAIN
from .zonetouch3 import (
    ZoneStatus,
    ZoneTouch3Client,
    ZoneTouch3Error,
    ZoneTouchState,
)

_LOGGER = logging.getLogger(__name__)

SCAN_INTERVAL = timedelta(seconds=10)
# The console is on Wi-Fi and now and then misses a poll. Entities keep their
# last state for this many polls in a row, because Home Assistant silently
# skips commands to entities that are unavailable.
TOLERATED_MISSED_POLLS = 2

type ZoneTouch3ConfigEntry = ConfigEntry[ZoneTouch3Coordinator]


class ZoneTouch3Coordinator(DataUpdateCoordinator[ZoneTouchState]):
    """Shares the state of the ZoneTouch 3 console with all entities.

    The console is polled, and what it reports on its own in between (a zone
    changed on the wall console, a new temperature) is passed on right away.
    """

    config_entry: ZoneTouch3ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ZoneTouch3ConfigEntry,
        client: ZoneTouch3Client,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=SCAN_INTERVAL,
        )
        self.client = client
        self._missed_polls = 0
        client.on_zones = self._handle_zones
        client.on_temperature = self._handle_temperature

    async def _async_update_data(self) -> ZoneTouchState:
        try:
            state = await self.client.async_get_state()
        except ZoneTouch3Error as err:
            self._missed_polls += 1
            if self.data is None or self._missed_polls > TOLERATED_MISSED_POLLS:
                raise UpdateFailed(
                    f"Error communicating with ZoneTouch 3: {err}"
                ) from err
            _LOGGER.debug("Missed poll %d: %s", self._missed_polls, err)
            return self.data
        self._missed_polls = 0
        return state

    def apply_zone_statuses(self, zones: dict[int, ZoneStatus]) -> None:
        """Merge the group status a control command returned into the data.

        The device answers every control command with a full group status
        message, so entities update immediately instead of waiting for the
        next poll.
        """
        self._merge_zones(zones)
        self._missed_polls = 0
        self.async_set_updated_data(self.data)

    def _merge_zones(self, zones: dict[int, ZoneStatus]) -> bool:
        """Update the known zones and return whether anything changed.

        Names are not part of a group status message and are carried over. New
        zones are left to the next poll, which also fetches their names.
        """
        changed = False
        for number, status in zones.items():
            existing = self.data.zones.get(number)
            if existing is None:
                continue
            status.name = existing.name
            if status != existing:
                self.data.zones[number] = status
                changed = True
        return changed

    # These update the entities directly instead of via async_set_updated_data,
    # which postpones the next poll: the console repeats its replies to other
    # clients to us, and a busy one could keep the poll from ever happening.

    @callback
    def _handle_zones(self, zones: dict[int, ZoneStatus]) -> None:
        if self.data is not None and self._merge_zones(zones):
            self.async_update_listeners()

    @callback
    def _handle_temperature(self, temperature: float) -> None:
        if self.data is not None and self.data.system.temperature != temperature:
            self.data.system.temperature = temperature
            self.async_update_listeners()
