"""Async TCP client for the Polyaire ZoneTouch 3 zone controller.

Implements the "ZoneTouch 3 Communication Protocol V1.0":

- Frame: 0x55 0x55 0x55 0xAA header, address (2), message id (1), type (1),
  data length (2, big-endian), data, CRC16-MODBUS (2, high byte first).
- Byte stuffing: after every three consecutive 0x55 bytes a 0x00 is inserted
  so the payload can never look like a frame header. Stuffed bytes are not
  counted in the data length. The spec says they are excluded from the CRC,
  but the worked example in the spec includes them, so both are accepted.
- Documented messages: group control (0x20), group status (0x21) and group
  names (0xFF 0x13).
- The extended message 0xFF 0xF0 is not documented; it is what the official
  app uses to fetch system information and the console temperature. The
  field offsets below were reverse engineered from captures.
- The console sends its replies to every connected client, not only to the one
  that asked, and sends some messages on its own: group status when a zone
  changes and console temperature (0x2B, not documented) when it changes. After
  a group control message the group status therefore arrives twice.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import IntEnum
import logging
import time

_LOGGER = logging.getLogger(__name__)

DEFAULT_PORT = 7030
DEFAULT_TIMEOUT = 5.0
# Zone names rarely change, so they are only re-read this often (seconds) to
# keep the number of requests sent to the console down.
NAMES_REFRESH_INTERVAL = 300.0

HEADER = b"\x55\x55\x55\xaa"
ADDRESS_CONTROL = b"\x80\xb0"
ADDRESS_EXTENDED = b"\x90\xb0"
MESSAGE_ID = 0x01

TYPE_CONTROL = 0xC0
TYPE_EXTENDED = 0x1F

SUBTYPE_GROUP_CONTROL = 0x20
SUBTYPE_GROUP_STATUS = 0x21
SUBTYPE_TEMPERATURE = 0x2B
EXTENDED_GROUP_NAMES = b"\xff\x13"
EXTENDED_SYSTEM_INFO = b"\xff\xf0"

# Group control byte 2: bits 8-6 select what happens to the open percentage.
SETTING_SET_PERCENTAGE = 0b100 << 5
# Group control byte 3: values outside 0-100 mean "keep current setting".
KEEP_PERCENTAGE = 0xFF

# Offsets into the 0xFF 0xF0 response data (reverse engineered).
_INFO_SYSTEM_ID = (2, 8)
_INFO_SYSTEM_NAME = (10, 16)
_INFO_PASSWORD = (28, 8)  # app password, in clear text; blank when not set
_INFO_INSTALLER = (36, 10)
_INFO_INSTALLER_PHONE = (46, 12)
_INFO_CONSOLE_TEMP = (58, 2)  # value is temperature * 10 + 500
# From here on the message has no fixed offsets. First come five strings, each
# preceded by its length: hardware, firmware, boot and console version, and the
# console's hardware ID.
_INFO_STRINGS = 60
_INFO_STRING_COUNT = 5

# Temperatures are sent as temperature * 10 + 500.
_TEMP_OFFSET = 500
# Group status bytes 5-6 hold this when the zone has no temperature sensor.
_ZONE_TEMP_NO_SENSOR = 500

RESPONSE_GROUP_STATUS = "group_status"
RESPONSE_GROUP_NAMES = "group_names"
RESPONSE_SYSTEM_INFO = "system_info"

_MAX_DATA_LENGTH = 4096
_MAX_HEADER_SEARCH = 256


class ZoneTouch3Error(Exception):
    """Base error for ZoneTouch 3 communication."""


class ZoneTouch3ConnectionError(ZoneTouch3Error):
    """Could not connect to or exchange data with the device."""


class ZoneTouch3ProtocolError(ZoneTouch3Error):
    """The device sent data that could not be understood."""


class PowerCommand(IntEnum):
    """Power bits (byte 2, bits 3-1) of a group control message."""

    KEEP = 0b000
    NEXT = 0b001
    OFF = 0b010
    ON = 0b011
    TURBO = 0b101


class PowerState(IntEnum):
    """Power bits (byte 1, bits 8-7) of a group status message."""

    OFF = 0b00
    ON = 0b01
    TURBO = 0b11


# What a zone's power is after a command; the others depend on what it was.
RESULTING_POWER = {
    PowerCommand.OFF: PowerState.OFF,
    PowerCommand.ON: PowerState.ON,
    PowerCommand.TURBO: PowerState.TURBO,
}


@dataclass
class ZoneStatus:
    """State of a single zone (group) as reported by the device."""

    number: int
    power: PowerState
    percentage: int  # what the zone is set to
    turbo_supported: bool
    spill_active: bool
    name: str = ""
    temperature: float | None = None  # None when the zone has no sensor
    # Where the damper is right now: follows ``percentage`` with a delay while
    # it moves, and goes to 0 when the zone is off.
    position: int | None = None

    @property
    def is_on(self) -> bool:
        return self.power is not PowerState.OFF


@dataclass
class SystemInfo:
    """Static system information and the console temperature."""

    system_id: str = ""
    name: str = ""
    installer: str = ""
    installer_phone: str = ""
    firmware_version: str = ""
    console_version: str = ""
    temperature: float | None = None


@dataclass
class ZoneTouchState:
    """Complete state of a ZoneTouch 3 system."""

    system: SystemInfo = field(default_factory=SystemInfo)
    zones: dict[int, ZoneStatus] = field(default_factory=dict)


def _crc16(data: bytes) -> bytes:
    """CRC16-MODBUS, transmitted high byte first."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc.to_bytes(2, "big")


def _stuff(data: bytes) -> bytes:
    """Insert a 0x00 after every three consecutive 0x55 bytes."""
    out = bytearray()
    run = 0
    for byte in data:
        out.append(byte)
        run = run + 1 if byte == 0x55 else 0
        if run == 3:
            out.append(0x00)
            run = 0
    return bytes(out)


def build_message(address: bytes, msg_type: int, data: bytes) -> bytes:
    """Build a complete frame ready to send."""
    body = _stuff(
        address + bytes((MESSAGE_ID, msg_type)) + len(data).to_bytes(2, "big") + data
    )
    return HEADER + body + _crc16(body)


def _group_control_data(
    zone: int, power: PowerCommand, percentage: int | None
) -> bytes:
    """Build the data section of a group control (0x20) message."""
    setting = SETTING_SET_PERCENTAGE if percentage is not None else 0
    # The spec documents the repeat count before the repeat length, but real
    # firmware uses the opposite order (confirmed against a live system,
    # whose status messages are laid out the same way).
    return bytes(
        (
            SUBTYPE_GROUP_CONTROL, 0x00,  # sub type, keep 0
            0x00, 0x00,  # common data length
            0x00, 0x04,  # each repeat data length
            0x00, 0x01,  # repeat data count
            zone & 0x3F,
            setting | power,
            percentage if percentage is not None else KEEP_PERCENTAGE,
            0x00,
        )
    )


_STATUS_REQUEST = build_message(
    ADDRESS_CONTROL, TYPE_CONTROL, bytes((SUBTYPE_GROUP_STATUS, 0, 0, 0, 0, 0, 0, 0))
)
_NAMES_REQUEST = build_message(ADDRESS_EXTENDED, TYPE_EXTENDED, EXTENDED_GROUP_NAMES)
_INFO_REQUEST = build_message(ADDRESS_EXTENDED, TYPE_EXTENDED, EXTENDED_SYSTEM_INFO)


def _is_group_status(msg_type: int, data: bytes) -> bool:
    return msg_type == TYPE_CONTROL and data[:1] == bytes((SUBTYPE_GROUP_STATUS,))


def _is_group_names(msg_type: int, data: bytes) -> bool:
    return msg_type == TYPE_EXTENDED and data[:2] == EXTENDED_GROUP_NAMES


def _is_system_info(msg_type: int, data: bytes) -> bool:
    return msg_type == TYPE_EXTENDED and data[:2] == EXTENDED_SYSTEM_INFO


def _is_temperature(msg_type: int, data: bytes) -> bool:
    return msg_type == TYPE_CONTROL and data[:1] == bytes((SUBTYPE_TEMPERATURE,))


_RESPONSE_KINDS: dict[str, Callable[[int, bytes], bool]] = {
    RESPONSE_GROUP_STATUS: _is_group_status,
    RESPONSE_GROUP_NAMES: _is_group_names,
    RESPONSE_SYSTEM_INFO: _is_system_info,
}


class _FrameReader:
    """Reads a frame body from a stream, removing stuffed 0x00 bytes on the fly.

    ``raw`` collects the body exactly as transmitted (stuffed bytes included)
    because that is what the device calculates the CRC over.
    """

    def __init__(self, reader: asyncio.StreamReader) -> None:
        self._reader = reader
        self._run = 0
        self.raw = bytearray()  # everything read, including stuffed bytes

    async def read(self, count: int) -> bytes:
        out = bytearray()
        while len(out) < count:
            byte = (await self._reader.readexactly(1))[0]
            self.raw.append(byte)
            if self._run == 3:
                self._run = 0
                if byte == 0x00:
                    continue  # stuffed byte, drop it
            self._run = self._run + 1 if byte == 0x55 else 0
            out.append(byte)
        return bytes(out)

    async def read_crc(self) -> bytes:
        """Read the two CRC bytes that follow the body.

        The CRC is not byte-stuffed, so it must not go through ``read``: a
        body ending in 0x55 bytes would otherwise swallow a CRC byte. A body
        that ends in exactly three 0x55 bytes is still owed its stuffed 0x00,
        which is part of the body (and of ``raw``), not of the CRC.
        """
        crc = bytearray(await self._reader.readexactly(1))
        if self._run == 3 and crc[0] == 0x00:
            self.raw.append(crc[0])
            crc = bytearray(await self._reader.readexactly(1))
        self._run = 0
        crc.extend(await self._reader.readexactly(1))
        return bytes(crc)


async def _read_frame(reader: asyncio.StreamReader) -> tuple[bytes, int, bytes]:
    """Read one frame and return (address, message type, unstuffed data)."""
    window = bytearray()
    while bytes(window[-4:]) != HEADER:
        window.extend(await reader.readexactly(1))
        if len(window) > _MAX_HEADER_SEARCH:
            raise ZoneTouch3ProtocolError("Frame header not found in stream")

    frame = _FrameReader(reader)
    preamble = await frame.read(6)  # address(2) + id(1) + type(1) + length(2)
    address = preamble[:2]
    msg_type = preamble[3]
    length = int.from_bytes(preamble[4:6], "big")
    if length > _MAX_DATA_LENGTH:
        raise ZoneTouch3ProtocolError(f"Implausible data length {length}")

    data = await frame.read(length)
    crc = await frame.read_crc()
    raw_body = bytes(frame.raw)  # body as transmitted, without the CRC

    # The spec text says the CRC excludes stuffed bytes, but the spec's own
    # example includes them. Accept either.
    if crc not in (_crc16(raw_body), _crc16(preamble + data)):
        raise ZoneTouch3ProtocolError(
            f"CRC mismatch on frame: {(HEADER + raw_body).hex()} crc={crc.hex()}"
        )
    return address, msg_type, data


def _parse_group_status(data: bytes) -> dict[int, ZoneStatus]:
    """Parse a group status (0x21) message into per-zone status.

    The spec puts the repeat count in bytes 5-6 and the per-group data
    length in bytes 7-8, but real firmware sends them the other way around
    (e.g. 0x0008/0x0005 for five zones of eight bytes). Both orderings fit
    the payload size, so the two fields are disambiguated by checking under
    which interpretation the zone numbers are valid and unique.
    """
    if len(data) < 8:
        raise ZoneTouch3ProtocolError("Group status message too short")
    common_length = int.from_bytes(data[2:4], "big")
    field_a = int.from_bytes(data[4:6], "big")
    field_b = int.from_bytes(data[6:8], "big")
    start = 8 + common_length
    total = len(data) - start

    def plausible(count: int, each: int) -> bool:
        if not (0 < count <= 16 and each >= 2 and count * each == total):
            return False
        numbers = [data[start + i * each] & 0x3F for i in range(count)]
        return len(set(numbers)) == count and all(n <= 15 for n in numbers)

    if total == 0:
        return {}
    # The order real firmware uses is tried first: when both orderings fit
    # the payload size (e.g. five zones of eight bytes also divides into
    # eight records of five), unlucky data could otherwise pass the check
    # under the documented order and be parsed as the wrong zones.
    if plausible(field_b, field_a):  # order seen from real firmware
        count, each_length = field_b, field_a
    elif plausible(field_a, field_b):  # documented order: count, length
        count, each_length = field_a, field_b
    else:
        raise ZoneTouch3ProtocolError(
            f"Cannot interpret group status message: {data.hex()}"
        )

    zones: dict[int, ZoneStatus] = {}
    offset = start
    for _ in range(count):
        group = data[offset : offset + each_length]
        power_bits = (group[0] >> 6) & 0b11
        try:
            power = PowerState(power_bits)
        except ValueError:
            power = PowerState.OFF
        number = group[0] & 0x3F
        zones[number] = ZoneStatus(
            number=number,
            power=power,
            percentage=group[1] & 0x7F,
            turbo_supported=bool(group[6] >> 7) if each_length >= 7 else False,
            spill_active=bool((group[6] >> 1) & 1) if each_length >= 7 else False,
            temperature=_zone_temperature(group),
            # Not in the spec; seen moving between the old and the new
            # percentage in captures of a live system.
            position=group[3] & 0x7F if each_length >= 4 else None,
        )
        offset += each_length
    return zones


def _zone_temperature(group: bytes) -> float | None:
    """Temperature from bytes 5-6 of a group status record, if there is one.

    These bytes are not in the spec. On a system without zone sensors every
    zone reports 500; the scaling is assumed to match the console
    temperature in the system information message.
    """
    if len(group) < 6:
        return None
    raw = int.from_bytes(group[4:6], "big")
    if raw in (0, _ZONE_TEMP_NO_SENSOR):
        return None
    return (raw - _TEMP_OFFSET) / 10


def _parse_temperature(data: bytes) -> float | None:
    """Console temperature from an unsolicited 0x2B message."""
    # Header as in group status, then one record: 0x9F 0xFF, temperature (2).
    if len(data) < 12 or data[8] != 0x9F:
        return None
    return (int.from_bytes(data[10:12], "big") - _TEMP_OFFSET) / 10


def _decode_text(raw: bytes) -> str:
    return raw.split(b"\x00")[0].decode("utf-8", errors="replace").strip()


def _parse_group_names(data: bytes) -> dict[int, str]:
    """Parse a group names (0xFF 0x13) message into {zone number: name}."""
    if len(data) < 3:
        raise ZoneTouch3ProtocolError("Group names message too short")
    name_length = data[2]
    entry_length = 1 + name_length  # group number + name
    names: dict[int, str] = {}
    offset = 3
    while offset + entry_length <= len(data):
        names[data[offset]] = _decode_text(data[offset + 1 : offset + entry_length])
        offset += entry_length
    return names


def _info_strings(data: bytes) -> list[tuple[int, int]]:
    """(offset, length) of the length-prefixed strings in a system info message."""
    strings: list[tuple[int, int]] = []
    offset = _INFO_STRINGS
    while len(strings) < _INFO_STRING_COUNT and offset < len(data):
        length = data[offset]
        if offset + 1 + length > len(data):
            break
        strings.append((offset + 1, length))
        offset += 1 + length
    return strings


def _parse_system_info(data: bytes) -> SystemInfo:
    """Parse the undocumented system information (0xFF 0xF0) message."""

    def text(offset: int, length: int) -> str:
        return _decode_text(data[offset : offset + length])

    raw_temp_offset, raw_temp_length = _INFO_CONSOLE_TEMP
    raw_temp = int.from_bytes(
        data[raw_temp_offset : raw_temp_offset + raw_temp_length], "big"
    )
    strings = [text(*string) for string in _info_strings(data)]
    strings += [""] * (_INFO_STRING_COUNT - len(strings))
    _hardware, firmware, _boot, console, _console_id = strings
    return SystemInfo(
        system_id=text(*_INFO_SYSTEM_ID),
        name=text(*_INFO_SYSTEM_NAME),
        installer=text(*_INFO_INSTALLER),
        installer_phone=text(*_INFO_INSTALLER_PHONE),
        firmware_version=firmware,
        console_version=console,
        temperature=(raw_temp - _TEMP_OFFSET) / 10 if raw_temp else None,
    )


def _blank(out: bytearray, offset: int, length: int) -> None:
    end = min(offset + length, len(out))
    if end > offset:
        out[offset:end] = b"*" * (end - offset)


def _redact_system_info(data: bytes) -> bytes:
    out = bytearray(data)
    for field_ in (
        _INFO_SYSTEM_ID,
        _INFO_SYSTEM_NAME,
        _INFO_PASSWORD,
        _INFO_INSTALLER,
        _INFO_INSTALLER_PHONE,
    ):
        _blank(out, *field_)

    strings = _info_strings(data)
    if len(strings) < _INFO_STRING_COUNT:
        # Not laid out as expected, so there is no telling what is where.
        _blank(out, _INFO_STRINGS, len(out))
        return bytes(out)
    _blank(out, *strings[-1])  # console hardware ID

    # The zones follow: count, record length, name length, 0, then the records
    # with the name at the end of each. After them come the schedules and
    # favourites, whose names are chosen by the user too. Their layout is only
    # partly known, so blank anything there that looks like text.
    offset = sum(strings[-1])
    if offset + 4 <= len(data):
        count, each_length, name_length = data[offset : offset + 3]
        offset += 4
        for _ in range(count):
            offset += each_length
            _blank(out, max(offset - name_length, 0), name_length)
    run = offset
    for index in range(offset, len(data) + 1):
        if index == len(data) or data[index] < 0x20 or data[index] == 0x7F:
            if index - run >= 3:
                _blank(out, run, index - run)
            run = index + 1
    return bytes(out)


def _redact_group_names(data: bytes) -> bytes:
    out = bytearray(data)
    entry_length = 1 + (data[2] if len(data) > 2 else 0)
    for offset in range(3, len(out), entry_length):
        _blank(out, offset + 1, entry_length - 1)
    return bytes(out)


def redact_response(kind: str, data: bytes) -> bytes:
    """Blank passwords, names and identifiers in the data of a raw response.

    Used wherever a raw message leaves the integration (diagnostics and debug
    logs). The length and the documented fields that are not text stay as they
    were, so the result can still be used to debug parsing.
    """
    if kind == RESPONSE_SYSTEM_INFO:
        return _redact_system_info(data)
    if kind == RESPONSE_GROUP_NAMES:
        return _redact_group_names(data)
    return data


def _describe(err: BaseException, timeout: float) -> str:
    """Readable reason for a connection error; several of them have no text."""
    if isinstance(err, TimeoutError) and not str(err):
        return f"timed out after {timeout:g} seconds"
    if isinstance(err, asyncio.IncompleteReadError):
        return "connection closed by the console"
    return str(err) or type(err).__name__


class _Connection:
    """An open connection, read continuously by a background task."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        on_frame: Callable[[int, bytes], None],
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._on_frame = on_frame
        self._matches: Callable[[int, bytes], bool] | None = None
        self._response: asyncio.Future[bytes] | None = None
        self._error: Exception | None = None  # why reading stopped
        self._task = asyncio.create_task(self._read(), name="zonetouch3 reader")

    @property
    def is_open(self) -> bool:
        return self._error is None and not self._task.done()

    async def _read(self) -> None:
        try:
            while True:
                _, msg_type, data = await _read_frame(self._reader)
                # Before resolving the request, so that whoever is waiting for
                # it finds everything received up to now already processed.
                self._on_frame(msg_type, data)
                if (
                    self._response is not None
                    and not self._response.done()
                    and self._matches is not None
                    and self._matches(msg_type, data)
                ):
                    self._response.set_result(data)
        except (ZoneTouch3Error, asyncio.IncompleteReadError, OSError) as err:
            self._fail(err)

    def _fail(self, err: Exception) -> None:
        self._error = err
        if self._response is not None and not self._response.done():
            self._response.set_exception(err)

    async def request(
        self, request: bytes, matches: Callable[[int, bytes], bool], timeout: float
    ) -> bytes:
        """Send a request and return the data of the first matching message."""
        if self._error is not None:
            raise self._error
        self._matches = matches
        self._response = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(timeout):
                self._writer.write(request)
                await self._writer.drain()
                return await self._response
        finally:
            # Also marks an error nobody got to wait for as retrieved.
            if self._response.done() and not self._response.cancelled():
                self._response.exception()
            self._response = self._matches = None

    async def close(self, timeout: float) -> None:
        self._fail(ConnectionAbortedError("connection closed"))
        self._task.cancel()
        await asyncio.wait([self._task])
        # Bounded, because this can run while holding the client's lock: a
        # close that never completes would block every later poll and command.
        try:
            self._writer.close()
            await asyncio.wait_for(self._writer.wait_closed(), timeout)
        except TimeoutError:
            self._writer.transport.abort()
        except OSError:
            pass


class ZoneTouch3Client:
    """Client that keeps one TCP connection to the console open.

    The connection is opened when it is first needed and again whenever it was
    lost. Call ``async_close`` when done.
    """

    def __init__(
        self,
        host: str,
        port: int = DEFAULT_PORT,
        timeout: float = DEFAULT_TIMEOUT,
        names_refresh_interval: float = NAMES_REFRESH_INTERVAL,
    ) -> None:
        self._host = host
        self._port = port
        self._timeout = timeout
        self._lock = asyncio.Lock()
        self._connection: _Connection | None = None
        self._closed = False
        self._names_refresh_interval = names_refresh_interval
        self._names: dict[int, str] = {}
        self._names_zones: frozenset[int] | None = None  # zones the names are for
        self._names_expire = 0.0
        # Data section of the most recent message of each kind.
        self.last_responses: dict[str, bytes] = {}
        # Called with what the console reports without being asked. Zones come
        # without their names, which are not part of a group status message.
        self.on_zones: Callable[[dict[int, ZoneStatus]], None] | None = None
        self.on_temperature: Callable[[float], None] | None = None

    async def async_get_state(self) -> ZoneTouchState:
        """Fetch zone status and system information, plus zone names if due.

        Zone names are cached and only re-read when the set of zones changes
        or the cache is older than the refresh interval: the console stops
        responding when it is sent too many requests, and names rarely change.
        """
        return await self._run(self._get_state)

    async def _get_state(self, connection: _Connection) -> ZoneTouchState:
        await self._exchange(connection, _STATUS_REQUEST, _is_group_status)
        if self._names_due(self._latest_zones()):
            names = _parse_group_names(
                await self._exchange(connection, _NAMES_REQUEST, _is_group_names)
            )
            self._names = names
            self._names_zones = frozenset(self._latest_zones())
            self._names_expire = time.monotonic() + self._names_refresh_interval
        system = _parse_system_info(
            await self._exchange(connection, _INFO_REQUEST, _is_system_info)
        )

        # A zone may have changed while waiting for the other responses, so
        # use the latest status rather than the one that was asked for.
        zones = self._latest_zones()
        for number, name in self._names.items():
            if number in zones:
                zones[number].name = name
        return ZoneTouchState(system=system, zones=zones)

    def _latest_zones(self) -> dict[int, ZoneStatus]:
        return _parse_group_status(self.last_responses[RESPONSE_GROUP_STATUS])

    def _names_due(self, zones: dict[int, ZoneStatus]) -> bool:
        return (
            self._names_zones != frozenset(zones)
            or time.monotonic() >= self._names_expire
        )

    async def async_set_zone(
        self,
        zone: int,
        power: PowerCommand = PowerCommand.KEEP,
        percentage: int | None = None,
    ) -> dict[int, ZoneStatus]:
        """Control one zone and return the group status the device replies with."""
        if not 0 <= zone <= 15:
            raise ValueError(f"Zone number must be 0-15, got {zone}")
        if percentage is not None and not 0 <= percentage <= 100:
            raise ValueError(f"Percentage must be 0-100, got {percentage}")

        request = build_message(
            ADDRESS_CONTROL, TYPE_CONTROL, _group_control_data(zone, power, percentage)
        )

        # The console sends the status twice after each command, so the first
        # one to arrive now can still be about the previous command. Wait for
        # one that shows what was asked for.
        def is_carried_out(msg_type: int, data: bytes) -> bool:
            if not _is_group_status(msg_type, data):
                return False
            try:
                status = _parse_group_status(data).get(zone)
            except ZoneTouch3ProtocolError:
                return False
            return (
                status is not None
                and status.power is RESULTING_POWER.get(power, status.power)
                and percentage in (None, status.percentage)
            )

        matches = is_carried_out

        async def control(connection: _Connection) -> dict[int, ZoneStatus]:
            nonlocal matches
            # If that never comes, the console may have answered with something
            # else. By the second try nothing is left of earlier commands, so
            # then its answer counts, whatever it is.
            current, matches = matches, _is_group_status
            await self._exchange(connection, request, current)
            return self._latest_zones()

        # Sending a command again is harmless, except for the one that steps.
        return await self._run(control, retry=power is not PowerCommand.NEXT)

    async def async_close(self) -> None:
        """Close the connection for good."""
        self._closed = True
        await self._disconnect()

    async def _run[T](
        self,
        operation: Callable[[_Connection], Awaitable[T]],
        *,
        retry: bool = True,
    ) -> T:
        """Run an operation, once more on a new connection if it fails.

        A connection that broke since it was last used only shows when it is
        used again, and the console now and then does not answer.
        """
        async with self._lock:
            try:
                return await self._attempt(operation)
            except ZoneTouch3Error as err:
                if not retry or self._closed:
                    raise
                _LOGGER.debug("Trying again on a new connection: %s", err)
            return await self._attempt(operation)

    async def _attempt[T](
        self, operation: Callable[[_Connection], Awaitable[T]]
    ) -> T:
        try:
            if self._connection is None or not self._connection.is_open:
                await self._disconnect()
                self._connection = await self._connect()
            return await operation(self._connection)
        except ZoneTouch3Error:
            # Start clean next time, so that a late response to this request
            # is not taken for the response to another one.
            await self._disconnect()
            raise

    async def _connect(self) -> _Connection:
        if self._closed:
            raise ZoneTouch3ConnectionError("The client has been closed")
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self._host, self._port), self._timeout
            )
        except (OSError, TimeoutError) as err:
            raise ZoneTouch3ConnectionError(
                f"Could not connect to {self._host}:{self._port}: "
                f"{_describe(err, self._timeout)}"
            ) from err
        connection = _Connection(reader, writer, self._handle_frame)
        if self._closed:  # closed while connecting
            await connection.close(self._timeout)
            raise ZoneTouch3ConnectionError("The client has been closed")
        return connection

    async def _disconnect(self) -> None:
        connection, self._connection = self._connection, None
        if connection is not None:
            await connection.close(self._timeout)

    async def _exchange(
        self,
        connection: _Connection,
        request: bytes,
        matches: Callable[[int, bytes], bool],
    ) -> bytes:
        try:
            return await connection.request(request, matches, self._timeout)
        except (asyncio.IncompleteReadError, TimeoutError, OSError) as err:
            raise ZoneTouch3ConnectionError(
                f"Communication with {self._host}:{self._port} failed: "
                f"{_describe(err, self._timeout)}"
            ) from err

    def _handle_frame(self, msg_type: int, data: bytes) -> None:
        """Process a message from the console, whether it was asked for or not."""
        kind = None
        for candidate, matches in _RESPONSE_KINDS.items():
            if matches(msg_type, data):
                kind = candidate
        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug(
                "Received frame type 0x%02X data=%s",
                msg_type,
                (redact_response(kind, data) if kind else data).hex(),
            )
        if kind is not None:
            self.last_responses[kind] = data

        if kind == RESPONSE_GROUP_STATUS and self.on_zones is not None:
            try:
                zones = _parse_group_status(data)
            except ZoneTouch3ProtocolError as err:
                _LOGGER.debug("Ignoring group status: %s", err)
            else:
                self.on_zones(zones)
        elif _is_temperature(msg_type, data) and self.on_temperature is not None:
            temperature = _parse_temperature(data)
            if temperature is not None:
                self.on_temperature(temperature)
