"""Tests for the ZoneTouch 3 protocol client. These do not need Home Assistant."""

from __future__ import annotations

import asyncio

import pytest

from .common import (
    ZONE_NAMES,
    FakeConsole,
    info_data,
    names_data,
    status_data,
    status_frame,
    zone_record,
    zt,
)


def read_frame(stream: bytes, timeout: float = 1.0):
    """Feed bytes to a stream that stays open, like a socket, and read a frame."""

    async def run():
        reader = asyncio.StreamReader()
        reader.feed_data(stream)
        return await asyncio.wait_for(zt._read_frame(reader), timeout)

    return asyncio.run(run())


def control_frame(data: bytes) -> bytes:
    return zt.build_message(zt.ADDRESS_CONTROL, zt.TYPE_CONTROL, data)


@pytest.fixture
def console(monkeypatch: pytest.MonkeyPatch) -> FakeConsole:
    console = FakeConsole()
    monkeypatch.setattr(zt.asyncio, "open_connection", console.open_connection)
    return console


# --- framing -----------------------------------------------------------------


def test_crc16_modbus_check_value() -> None:
    assert zt._crc16(b"123456789") == bytes.fromhex("4b37")


def test_stuffing_inserts_zero_after_three_0x55() -> None:
    assert zt._stuff(bytes.fromhex("55555501")) == bytes.fromhex("5555550001")
    assert zt._stuff(b"\x55" * 6) == bytes.fromhex("5555550055555500")
    assert zt._stuff(bytes.fromhex("55550155")) == bytes.fromhex("55550155")


def test_requests_match_what_the_live_console_accepts() -> None:
    assert zt._STATUS_REQUEST.hex() == "555555aa80b001c000082100000000000000a431"
    assert zt._NAMES_REQUEST.hex() == "555555aa90b0011f0002ff1342cd"
    assert zt._INFO_REQUEST.hex() == "555555aa90b0011f0002fff0cb8c"


@pytest.mark.parametrize(
    "data",
    [
        bytes.fromhex("21000102"),
        bytes.fromhex("2155555507"),  # stuffed byte in the middle of the data
        bytes.fromhex("21555555"),  # stuffed byte between the data and the CRC
        bytes.fromhex("215555555555"),
    ],
)
def test_read_frame_round_trip(data: bytes) -> None:
    address, msg_type, read = read_frame(control_frame(data))
    assert (address, msg_type, read) == (zt.ADDRESS_CONTROL, zt.TYPE_CONTROL, data)


def test_read_frame_crc_is_not_destuffed() -> None:
    """Data ending 55 55 followed by a CRC of 55 00 must not lose the 00."""
    data = bytes.fromhex("2100cfad5555")
    frame = control_frame(data)
    assert frame.endswith(bytes.fromhex("5555" "5500"))
    assert read_frame(frame)[2] == data


def test_read_frame_accepts_crc_over_unstuffed_body() -> None:
    data = bytes.fromhex("2155555507")
    body = zt.ADDRESS_CONTROL + bytes((1, zt.TYPE_CONTROL, 0, len(data))) + data
    frame = zt.HEADER + zt._stuff(body) + zt._crc16(body)
    assert read_frame(frame)[2] == data


def test_read_frame_rejects_bad_crc() -> None:
    frame = bytearray(control_frame(bytes.fromhex("21000102")))
    frame[-1] ^= 0xFF
    with pytest.raises(zt.ZoneTouch3ProtocolError, match="CRC mismatch"):
        read_frame(bytes(frame))


def test_read_frame_skips_garbage_before_header() -> None:
    data = bytes.fromhex("21000102")
    assert read_frame(b"\x00\x55\xaa\x13" + control_frame(data))[2] == data


def test_read_frame_reads_consecutive_frames() -> None:
    first, second = bytes.fromhex("21555555"), bytes.fromhex("2101")

    async def run():
        reader = asyncio.StreamReader()
        reader.feed_data(control_frame(first) + control_frame(second))
        return [(await zt._read_frame(reader))[2] for _ in range(2)]

    assert asyncio.run(run()) == [first, second]


def test_read_frame_rejects_implausible_length() -> None:
    body = zt.ADDRESS_CONTROL + bytes((1, zt.TYPE_CONTROL)) + b"\xff\xff"
    with pytest.raises(zt.ZoneTouch3ProtocolError, match="Implausible"):
        read_frame(zt.HEADER + body)


# --- group status ------------------------------------------------------------


def five_zones() -> list[bytes]:
    return [
        zone_record(0, power=0b01, percentage=50, last=0x04),
        zone_record(1, power=0b00, percentage=100),
        zone_record(2, power=0b01, percentage=85),
        zone_record(3, power=0b11, percentage=30, flags=0x82),
        zone_record(4, power=0b00, percentage=0, raw_temp=735),
    ]


@pytest.mark.parametrize("documented_order", [False, True])
def test_parse_group_status_either_field_order(documented_order: bool) -> None:
    zones = zt._parse_group_status(
        status_data(five_zones(), documented_order=documented_order)
    )
    assert sorted(zones) == [0, 1, 2, 3, 4]
    assert [zones[n].power for n in range(5)] == [
        zt.PowerState.ON,
        zt.PowerState.OFF,
        zt.PowerState.ON,
        zt.PowerState.TURBO,
        zt.PowerState.OFF,
    ]
    assert [zones[n].percentage for n in range(5)] == [50, 100, 85, 30, 0]
    assert [zones[n].is_on for n in range(5)] == [True, False, True, True, False]
    assert zones[3].turbo_supported and zones[3].spill_active
    assert not zones[0].turbo_supported and not zones[0].spill_active


def test_parse_group_status_zone_temperature() -> None:
    zones = zt._parse_group_status(status_data(five_zones()))
    assert zones[0].temperature is None  # 500 means no sensor
    assert zones[4].temperature == 23.5


def test_parse_group_status_prefers_firmware_order_when_ambiguous() -> None:
    """Five 8-byte records also divide into eight 5-byte records.

    These records are valid as 5x8, but the bytes that would be zone numbers
    under the documented order (every fifth byte) are also valid and unique.
    """
    records = [
        bytes((0x40, 0x55, 0, 0, 0x02, 0x01, 0, 4)),
        bytes((0x41, 50, 0x02, 0, 0x01, 0xF4, 0, 0x03)),
        bytes((0x42, 50, 0, 0, 0x04, 0xF4, 0, 0)),
        bytes((0x43, 0x05, 0, 0, 0x01, 0xF4, 0x06, 0)),
        bytes((0x44, 50, 0, 0x07, 0x01, 0xF4, 0, 0)),
    ]
    zones = zt._parse_group_status(status_data(records))
    assert sorted(zones) == [0, 1, 2, 3, 4]
    assert zones[0].percentage == 0x55


def test_parse_group_status_short_records() -> None:
    records = [bytes((0x40 | n, 40)) for n in range(3)]
    zones = zt._parse_group_status(status_data(records))
    assert [zones[n].percentage for n in range(3)] == [40, 40, 40]
    assert zones[0].temperature is None and not zones[0].turbo_supported


def test_parse_group_status_no_zones() -> None:
    assert zt._parse_group_status(status_data([])) == {}


@pytest.mark.parametrize(
    "data",
    [
        bytes.fromhex("21000000"),  # too short
        status_data(five_zones())[:-1],  # truncated
        status_data([zone_record(1), zone_record(1)]),  # duplicate zone number
        status_data([zone_record(40)]),  # zone number out of range
    ],
)
def test_parse_group_status_rejects_invalid(data: bytes) -> None:
    with pytest.raises(zt.ZoneTouch3ProtocolError):
        zt._parse_group_status(data)


# --- group names, system information, group control ----------------------------


def test_parse_group_names() -> None:
    assert zt._parse_group_names(names_data(ZONE_NAMES)) == ZONE_NAMES
    with pytest.raises(zt.ZoneTouch3ProtocolError):
        zt._parse_group_names(b"\xff\x13")


def test_parse_system_info() -> None:
    info = zt._parse_system_info(info_data())
    assert info == zt.SystemInfo(
        system_id="12345678",
        name="Test House",
        installer="Cool Air",
        installer_phone="0400000000",
        firmware_version="ZT3_316",
        console_version="ZT3_123",
        temperature=23.5,
    )


def test_parse_system_info_tolerates_short_message() -> None:
    assert zt._parse_system_info(b"\xff\xf0") == zt.SystemInfo()


def test_redact_system_info_blanks_identifying_fields_only() -> None:
    data = info_data()
    redacted = zt.redact_system_info(data)
    assert len(redacted) == len(data)
    for secret in (b"12345678", b"Test House", b"Cool Air", b"0400000000"):
        assert secret not in redacted
    info = zt._parse_system_info(redacted)
    assert (info.temperature, info.firmware_version) == (23.5, "ZT3_316")
    assert zt.redact_system_info(b"\xff\xf0\x01") == b"\xff\xf0*"


def test_group_control_data() -> None:
    assert zt._group_control_data(2, zt.PowerCommand.ON, 35) == bytes.fromhex(
        "20000000" "0004" "0001" "02" "83" "23" "00"
    )
    assert zt._group_control_data(4, zt.PowerCommand.OFF, None) == bytes.fromhex(
        "20000000" "0004" "0001" "04" "02" "ff" "00"
    )


# --- client ------------------------------------------------------------------


def test_get_state(console: FakeConsole) -> None:
    console.zones[2]["raw_temp"] = 712
    state = asyncio.run(zt.ZoneTouch3Client("console").async_get_state())

    assert {n: z.name for n, z in state.zones.items()} == ZONE_NAMES
    assert state.zones[2].temperature == 21.2
    assert state.system.name == "Test House"
    assert state.system.temperature == 23.5
    assert console.requests == [
        zt._STATUS_REQUEST,
        zt._NAMES_REQUEST,
        zt._INFO_REQUEST,
    ]
    assert console.connections == 1


def test_zone_names_are_cached_between_polls(console: FakeConsole) -> None:
    async def run():
        client = zt.ZoneTouch3Client("console")
        await client.async_get_state()
        console.names[0] = "Renamed"
        return await client.async_get_state()

    state = asyncio.run(run())
    assert console.count(zt._STATUS_REQUEST) == 2
    assert console.count(zt._INFO_REQUEST) == 2
    assert console.count(zt._NAMES_REQUEST) == 1
    assert state.zones[0].name == "Living"  # cached names are still applied


def test_zone_names_are_refreshed_when_due(console: FakeConsole) -> None:
    async def run():
        client = zt.ZoneTouch3Client("console", names_refresh_interval=0)
        await client.async_get_state()
        console.names[0] = "Renamed"
        return await client.async_get_state()

    state = asyncio.run(run())
    assert console.count(zt._NAMES_REQUEST) == 2
    assert state.zones[0].name == "Renamed"


def test_zone_names_are_refreshed_when_zones_change(console: FakeConsole) -> None:
    async def run():
        client = zt.ZoneTouch3Client("console")
        await client.async_get_state()
        console.zones.append({"number": 5})
        console.names[5] = "Garage"
        return await client.async_get_state()

    state = asyncio.run(run())
    assert console.count(zt._NAMES_REQUEST) == 2
    assert state.zones[5].name == "Garage"


def test_unsolicited_frames_are_skipped(console: FakeConsole) -> None:
    async def run():
        client = zt.ZoneTouch3Client("console")
        await client.async_get_state()
        # A status push arrives just before the system information response.
        console.unsolicited = [status_frame([zone_record(0)])] * 3
        return await client.async_get_state()

    assert asyncio.run(run()).system.name == "Test House"


def test_set_zone(console: FakeConsole) -> None:
    client = zt.ZoneTouch3Client("console")
    zones = asyncio.run(client.async_set_zone(2, zt.PowerCommand.OFF))
    assert zones[2].power is zt.PowerState.OFF

    zones = asyncio.run(client.async_set_zone(2, zt.PowerCommand.ON, 35))
    assert (zones[2].power, zones[2].percentage) == (zt.PowerState.ON, 35)
    assert console.controls[-1][8:11] == bytes((2, 0x83, 35))
    assert console.connections == 2


@pytest.mark.parametrize(("zone", "percentage"), [(16, None), (-1, None), (0, 101)])
def test_set_zone_validates_arguments(
    console: FakeConsole, zone: int, percentage: int | None
) -> None:
    with pytest.raises(ValueError):
        asyncio.run(
            zt.ZoneTouch3Client("console").async_set_zone(
                zone, zt.PowerCommand.ON, percentage
            )
        )
    assert console.requests == []


def test_last_responses_are_kept_for_diagnostics(console: FakeConsole) -> None:
    client = zt.ZoneTouch3Client("console")
    asyncio.run(client.async_get_state())
    assert client.last_responses == {
        zt.RESPONSE_GROUP_STATUS: status_data(
            [zone_record(n) for n in ZONE_NAMES]
        ),
        zt.RESPONSE_GROUP_NAMES: names_data(ZONE_NAMES),
        zt.RESPONSE_SYSTEM_INFO: info_data(),
    }


def test_connection_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse(host: str, port: int):
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr(zt.asyncio, "open_connection", refuse)
    with pytest.raises(zt.ZoneTouch3ConnectionError, match="Could not connect"):
        asyncio.run(zt.ZoneTouch3Client("console").async_get_state())


def test_no_response_times_out(console: FakeConsole) -> None:
    console.silent = True
    with pytest.raises(zt.ZoneTouch3ConnectionError):
        asyncio.run(zt.ZoneTouch3Client("console", timeout=0.05).async_get_state())


def test_hung_close_does_not_block_later_requests(console: FakeConsole) -> None:
    console.hang_on_close = True

    async def run():
        client = zt.ZoneTouch3Client("console", timeout=0.05)
        await client.async_get_state()
        return await asyncio.wait_for(client.async_get_state(), 1)

    assert asyncio.run(run()).system.name == "Test House"
    assert console.aborted == 2
