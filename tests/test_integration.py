"""Tests for the Home Assistant side of the integration.

These need pytest-homeassistant-custom-component (see requirements_test.txt)
and are skipped when it is not installed.
"""

from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.const import (
    CONF_HOST,
    CONF_PORT,
    EVENT_HOMEASSISTANT_STOP,
    EVENT_STATE_CHANGED,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
)

from custom_components.zonetouch3.const import DOMAIN
from custom_components.zonetouch3.coordinator import TOLERATED_MISSED_POLLS
from custom_components.zonetouch3.diagnostics import (
    async_get_config_entry_diagnostics,
)

from .common import (
    SYSTEM_ID,
    ZONE_NAMES,
    FakeConsole,
    info_data,
    status_frame,
    temperature_frame,
    zone_record,
    zt,
)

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
    assert living.attributes["damper_position"] == 0

    assert hass.states.get("sensor.test_house_temperature").state == "23.5"
    assert hass.states.get("sensor.test_house_firmware_version").state == "2.0.0.2"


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


async def test_quick_presses_build_on_each_other(
    hass: HomeAssistant, console: FakeConsole
) -> None:
    """A dashboard button that steps the percentage starts from the state."""
    entity_id = "fan.test_house_living"
    entry = await setup_entry(hass)
    await entry.runtime_data.client._disconnect()
    console.gate = asyncio.Event()  # the console takes its time
    console.reply_delay = 0.01

    async def press() -> None:
        percentage = hass.states.get(entity_id).attributes["percentage"]
        await set_percentage(hass, entity_id, percentage - 10)

    presses = []
    for expected in (40, 30, 20):
        presses.append(hass.async_create_task(press()))
        await asyncio.sleep(0)
        assert hass.states.get(entity_id).attributes["percentage"] == expected
    changes = async_capture_events(hass, EVENT_STATE_CHANGED)
    console.gate.set()
    await asyncio.gather(*presses)
    await hass.async_block_till_done()

    assert [control[10] for control in console.controls] == [40, 30, 20]
    assert hass.states.get(entity_id).attributes["percentage"] == 20
    # The replies to the earlier presses do not show.
    assert {
        change.data["new_state"].attributes["percentage"]
        for change in changes
        if change.data["entity_id"] == entity_id
    } <= {20}


async def test_failed_command_is_reported_and_undone(
    hass: HomeAssistant, console: FakeConsole
) -> None:
    entry = await setup_entry(hass)
    await entry.runtime_data.client._disconnect()
    console.refuse = 2

    with pytest.raises(HomeAssistantError, match="Failed to control zone Living"):
        await set_percentage(hass, "fan.test_house_living", 20)
    state = hass.states.get("fan.test_house_living")
    assert (state.state, state.attributes["percentage"]) == ("on", 50)


async def test_turbo(hass: HomeAssistant, console: FakeConsole) -> None:
    console.zones[0]["flags"] = 0x80
    await setup_entry(hass)
    await hass.services.async_call(
        "fan",
        "set_preset_mode",
        {"entity_id": "fan.test_house_living", "preset_mode": "turbo"},
        blocking=True,
    )
    assert console.controls[-1][8:11] == bytes((0, zt.PowerCommand.TURBO, 0xFF))
    assert hass.states.get("fan.test_house_living").attributes["preset_mode"] == "turbo"


async def test_missed_polls(hass: HomeAssistant, console: FakeConsole) -> None:
    entry = await setup_entry(hass)
    coordinator = entry.runtime_data
    await coordinator.client._disconnect()

    console.refuse = 1000
    for _ in range(TOLERATED_MISSED_POLLS):
        await coordinator.async_refresh()
        assert hass.states.get("fan.test_house_living").state == "on"
    await coordinator.async_refresh()
    assert hass.states.get("fan.test_house_living").state == "unavailable"

    console.refuse = 0
    await coordinator.async_refresh()
    assert hass.states.get("fan.test_house_living").state == "on"

    # The count starts over.
    await coordinator.client._disconnect()
    console.refuse = 2
    await coordinator.async_refresh()
    assert hass.states.get("fan.test_house_living").state == "on"


async def test_setup_is_retried_when_the_console_is_offline(
    hass: HomeAssistant, console: FakeConsole
) -> None:
    console.refuse = 2
    entry = MockConfigEntry(domain=DOMAIN, data=USER_INPUT, unique_id=SYSTEM_ID)
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_changes_on_the_console_show_without_a_poll(
    hass: HomeAssistant, console: FakeConsole
) -> None:
    entry = await setup_entry(hass)
    next_poll = entry.runtime_data._unsub_refresh
    records = [zone_record(n) for n in ZONE_NAMES]
    records[0] = zone_record(0, percentage=80, position=65)
    console.push(status_frame(records))
    console.push(temperature_frame(684))
    await asyncio.sleep(0.01)

    living = hass.states.get("fan.test_house_living")
    assert living.name == "Test House Living"
    assert living.attributes["percentage"] == 80
    assert living.attributes["damper_position"] == 65
    assert hass.states.get("sensor.test_house_temperature").state == "18.4"
    # Pushes must not keep postponing the poll.
    assert entry.runtime_data._unsub_refresh is next_poll


async def test_new_zones_and_sensors_are_added(
    hass: HomeAssistant, console: FakeConsole
) -> None:
    entry = await setup_entry(hass)
    console.zones.append({"number": 5})
    console.names[5] = "Garage"
    console.zones[0]["raw_temp"] = 705

    # A push alone does not carry the name the entity should get.
    console.push(console._status())
    await asyncio.sleep(0.01)
    assert len(hass.states.async_entity_ids("fan")) == 5

    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("fan.test_house_garage").state == "on"
    assert hass.states.get("sensor.test_house_living_temperature").state == "20.5"
    assert len(hass.states.async_entity_ids("fan")) == 6


async def test_connection_is_closed_on_unload_and_on_stop(
    hass: HomeAssistant, console: FakeConsole
) -> None:
    entry = await setup_entry(hass)
    assert len(console.open) == 1
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert console.open == []

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert len(console.open) == 1
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert console.open == []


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
    assert len(console.open) == 1  # the entry's; the flow closed its own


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


async def test_reconfigure(hass: HomeAssistant, console: FakeConsole) -> None:
    entry = await setup_entry(hass)
    new_address = {CONF_HOST: "192.0.2.99", CONF_PORT: 7031}

    async def reconfigure():
        result = await entry.start_reconfigure_flow(hass)
        assert (result["type"], result["errors"]) == (FlowResultType.FORM, {})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], new_address
        )
        await hass.async_block_till_done()
        return result

    console.info = info_data(system_id="87654321")
    result = await reconfigure()
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "wrong_console")
    assert entry.data == USER_INPUT

    console.info = info_data()
    console.refuse = 2
    result = await reconfigure()
    assert result["errors"] == {"base": "cannot_connect"}
    hass.config_entries.flow.async_abort(result["flow_id"])

    result = await reconfigure()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data == new_address
    assert entry.state is ConfigEntryState.LOADED
    assert len(console.open) == 1


async def test_diagnostics_redact_identifying_details(
    hass: HomeAssistant, console: FakeConsole
) -> None:
    console.info = info_data(password="hunter22")
    entry = await setup_entry(hass)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert diagnostics["system"]["firmware_version"] == "2.0.0.2"
    assert diagnostics["system"]["temperature"] == 23.5
    assert diagnostics["zones"][2] == {
        "number": 2,
        "name": "**REDACTED**",
        "power": "ON",
        "percentage": 50,
        "turbo_supported": False,
        "spill_active": False,
        "temperature": 21.2,
        "position": 0,
    }
    assert sorted(diagnostics["raw_responses"]) == [
        "group_names",
        "group_status",
        "system_info",
    ]
    assert diagnostics["raw_responses"]["group_status"].startswith("21000000" "0008" "0005")

    dumped = repr(diagnostics)
    for secret in (
        "12345678",
        "Test House",
        "hunter22",
        "Cool Air",
        "0400000000",
        *ZONE_NAMES.values(),
    ):
        assert secret not in dumped
        assert secret.encode().hex() not in dumped
