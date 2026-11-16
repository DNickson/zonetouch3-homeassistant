"""Tests for the Home Assistant side of the integration.

These need pytest-homeassistant-custom-component (see requirements_test.txt)
and are skipped when it is not installed.
"""

from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.zonetouch3.const import DOMAIN
from custom_components.zonetouch3.diagnostics import (
    async_get_config_entry_diagnostics,
)

from .common import SYSTEM_ID, FakeConsole, zt

USER_INPUT = {CONF_HOST: "192.0.2.10", CONF_PORT: 7030}


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Let Home Assistant load the integration from custom_components."""


@pytest.fixture
def console(monkeypatch: pytest.MonkeyPatch) -> FakeConsole:
    console = FakeConsole()
    console.zones[2]["raw_temp"] = 712  # only "Master Bed" has a sensor
    monkeypatch.setattr(asyncio, "open_connection", console.open_connection)
    return console


async def setup_entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, data=USER_INPUT, unique_id=SYSTEM_ID)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def set_percentage(hass: HomeAssistant, entity_id: str, percentage: int) -> None:
    await hass.services.async_call(
        "fan",
        "set_percentage",
        {"entity_id": entity_id, "percentage": percentage},
        blocking=True,
    )


async def test_setup_creates_entities(hass: HomeAssistant, console: FakeConsole) -> None:
    await setup_entry(hass)

    fans = hass.states.async_entity_ids("fan")
    assert sorted(fans) == [
        "fan.test_house_guest",
        "fan.test_house_kitchen",
        "fan.test_house_living",
        "fan.test_house_master_bed",
        "fan.test_house_study",
    ]
    living = hass.states.get("fan.test_house_living")
    assert living.state == "on"
    assert living.attributes["percentage"] == 50
    assert living.attributes["percentage_step"] == 5

    assert hass.states.get("sensor.test_house_temperature").state == "23.5"
    assert hass.states.get("sensor.test_house_firmware_version").state == "ZT3_316"


async def test_zone_temperature_sensor_only_for_zones_with_a_sensor(
    hass: HomeAssistant, console: FakeConsole
) -> None:
    await setup_entry(hass)

    assert hass.states.get("sensor.test_house_master_bed_temperature").state == "21.2"
    assert hass.states.get("sensor.test_house_living_temperature") is None


@pytest.mark.parametrize(
    ("requested", "sent"), [(33, 35), (2, 5), (50, 50), (98, 100), (100, 100)]
)
async def test_percentage_is_rounded_to_console_steps(
    hass: HomeAssistant, console: FakeConsole, requested: int, sent: int
) -> None:
    await setup_entry(hass)
    await set_percentage(hass, "fan.test_house_kitchen", requested)

    assert len(console.controls) == 1
    assert console.controls[0][8:11] == bytes((1, 0x80 | zt.PowerCommand.ON, sent))
    # The console's reply updates the entity without waiting for a poll.
    assert hass.states.get("fan.test_house_kitchen").attributes["percentage"] == sent


async def test_turn_off_and_on(hass: HomeAssistant, console: FakeConsole) -> None:
    await setup_entry(hass)
    entity = {"entity_id": "fan.test_house_living"}

    await set_percentage(hass, "fan.test_house_living", 0)
    assert console.controls[-1][8:11] == bytes((0, zt.PowerCommand.OFF, 0xFF))
    assert hass.states.get("fan.test_house_living").state == "off"

    await hass.services.async_call("fan", "turn_on", entity, blocking=True)
    assert console.controls[-1][8:11] == bytes((0, zt.PowerCommand.ON, 0xFF))
    assert hass.states.get("fan.test_house_living").state == "on"

    await hass.services.async_call("fan", "turn_off", entity, blocking=True)
    assert hass.states.get("fan.test_house_living").state == "off"


async def test_config_flow_creates_entry(
    hass: HomeAssistant, console: FakeConsole
) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USER_INPUT
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Test House"
    assert result["data"] == USER_INPUT
    assert result["result"].unique_id == SYSTEM_ID


async def test_config_flow_updates_address_of_existing_entry(
    hass: HomeAssistant, console: FakeConsole
) -> None:
    entry = await setup_entry(hass)
    new_address = {CONF_HOST: "192.0.2.99", CONF_PORT: 7030}

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}, data=new_address
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data == new_address
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_config_flow_cannot_connect(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refuse(host: str, port: int):
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr(asyncio, "open_connection", refuse)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}, data=USER_INPUT
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}


async def test_diagnostics_redact_identifying_details(
    hass: HomeAssistant, console: FakeConsole
) -> None:
    entry = await setup_entry(hass)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert diagnostics["system"]["firmware_version"] == "ZT3_316"
    assert diagnostics["system"]["temperature"] == 23.5
    assert diagnostics["zones"][2] == {
        "number": 2,
        "name": "Master Bed",
        "power": "ON",
        "percentage": 50,
        "turbo_supported": False,
        "spill_active": False,
        "temperature": 21.2,
    }
    assert sorted(diagnostics["raw_responses"]) == [
        "group_names",
        "group_status",
        "system_info",
    ]
    assert diagnostics["raw_responses"]["group_status"].startswith("21000000" "0008" "0005")

    dumped = repr(diagnostics)
    for secret in ("12345678", "Test House", "Cool Air", "0400000000"):
        assert secret not in dumped
        assert secret.encode().hex() not in dumped
