"""Shared helpers: protocol module import, sample payloads and a fake console."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
import sys

try:
    from custom_components.zonetouch3 import zonetouch3 as zt
except ModuleNotFoundError as err:
    if err.name != "homeassistant":
        raise
    # The protocol module itself does not need Home Assistant, but importing
    # it through the integration package does. Load it straight from the file
    # so the protocol tests can run with nothing but pytest installed.
    _path = (
        Path(__file__).parent.parent
        / "custom_components"
        / "zonetouch3"
        / "zonetouch3.py"
    )
    _spec = importlib.util.spec_from_file_location("zonetouch3_protocol", _path)
    zt = importlib.util.module_from_spec(_spec)
    sys.modules[_spec.name] = zt
    _spec.loader.exec_module(zt)

SYSTEM_ID = "12345678"
SYSTEM_NAME = "Test House"
ZONE_NAMES = {0: "Living", 1: "Kitchen", 2: "Master Bed", 3: "Study", 4: "Guest"}
NAME_LENGTH = 12
CONSOLE_ID = "00AA11BB22CC33DD"
SCHEDULE_NAME = "School run"


def zone_record(
    number: int,
    power: int = 0b01,
    percentage: int = 50,
    raw_temp: int = 500,
    flags: int = 0x00,
    last: int = 0x00,
    position: int = 0,
) -> bytes:
    """One 8-byte group status record as sent by real firmware."""
    return (
        bytes((power << 6 | number, percentage, 0x9C, position))
        + raw_temp.to_bytes(2, "big")
        + bytes((flags, last))
    )


def status_data(records: list[bytes], *, documented_order: bool = False) -> bytes:
    """Data section of a group status message.

    Real firmware sends the record length before the record count; the spec
    documents the opposite.
    """
    each = len(records[0]) if records else 0
    count = len(records)
    first, second = (count, each) if documented_order else (each, count)
    return (
        bytes((zt.SUBTYPE_GROUP_STATUS, 0, 0, 0))
        + first.to_bytes(2, "big")
        + second.to_bytes(2, "big")
        + b"".join(records)
    )


def names_data(names: dict[int, str]) -> bytes:
    """Data section of a group names message."""
    out = bytearray(zt.EXTENDED_GROUP_NAMES + bytes((NAME_LENGTH,)))
    for number, name in names.items():
        out.append(number)
        out.extend(name.encode().ljust(NAME_LENGTH, b"\x00"))
    return bytes(out)


def info_data(
    *,
    system_id: str = SYSTEM_ID,
    name: str = SYSTEM_NAME,
    password: str = "",
    installer: str = "Cool Air",
    phone: str = "0400000000",
    raw_temp: int = 735,
    hardware: str = "2.1.0.0",
    firmware: str = "2.0.0.2",
    console: str = "1.0.0.6",
    console_id: str = CONSOLE_ID,
) -> bytes:
    """Data section of a system information message, laid out like a real one."""
    out = bytearray(60)
    out[0:2] = zt.EXTENDED_SYSTEM_INFO

    def put(offset: int, value: bytes) -> None:
        out[offset : offset + len(value)] = value

    put(2, system_id.encode())
    put(10, name.encode())
    put(28, password.encode())
    put(36, installer.encode())
    put(46, phone.encode())
    put(58, raw_temp.to_bytes(2, "big"))
    for text in (hardware, firmware, "0.0.0.0", console, console_id):
        out.append(len(text))
        out.extend(text.encode())
    # Zones: count, record length, name length, 0, then the records.
    out.extend((len(ZONE_NAMES), 10 + NAME_LENGTH, NAME_LENGTH, 0))
    for number, zone in ZONE_NAMES.items():
        out.extend((0x40 | number, 50, 0, 50, 0, 0, 0, 0, 1 << number, 0))
        out.extend(zone.encode().ljust(NAME_LENGTH, b"\x00"))
    # Schedules, in the same way.
    out.extend((1, 24 + NAME_LENGTH, NAME_LENGTH, 0))
    out.extend((0, 0x7F, 0x13) + (0,) * 9 + (7, 35, 150, 150, 10, 35) + (0,) * 6)
    out.extend(SCHEDULE_NAME.encode().ljust(NAME_LENGTH, b"\x00"))
    return bytes(out)


def status_frame(records: list[bytes]) -> bytes:
    return zt.build_message(zt.ADDRESS_CONTROL, zt.TYPE_CONTROL, status_data(records))


def temperature_frame(raw_temp: int) -> bytes:
    """The message the console sends when its temperature changes."""
    data = bytes.fromhex("2b00000000040001" "9fff") + raw_temp.to_bytes(2, "big")
    return zt.build_message(b"\xb0\x80", zt.TYPE_CONTROL, data)


def _unstuff(data: bytes) -> bytes:
    out = bytearray()
    run = 0
    for byte in data:
        if run == 3:
            run = 0
            if byte == 0x00:
                continue
        run = run + 1 if byte == 0x55 else 0
        out.append(byte)
    return bytes(out)


class FakeConsole:
    """Stands in for the console by answering what is written to the socket.

    Patch ``asyncio.open_connection`` with ``open_connection``. It keeps zone
    state, so control commands change what later status requests return.
    """

    def __init__(self, zones: list[dict] | None = None) -> None:
        self.zones = zones or [{"number": n} for n in ZONE_NAMES]
        self.names = dict(ZONE_NAMES)
        self.info = info_data()
        self.requests: list[bytes] = []  # every frame written by the client
        self.connections = 0  # successful ones
        self.open: list[asyncio.StreamReader] = []  # connections open right now
        # Frames to send ahead of the response to a request, once.
        self.unsolicited: dict[bytes, list[bytes]] = {}
        self.refuse = 0  # number of connection attempts to refuse
        self.ignore = 0  # number of requests to leave unanswered
        # The real console sends the status twice after a command, and the
        # second one can arrive when the next command has already been sent.
        self.repeat: list[bytes] = []
        self.reply_delay = 0.0  # for the actual reply, not for the repeat
        self.max_percentage = 100  # higher ones are lowered to this
        self.gate: asyncio.Event | None = None  # holds back connecting
        self.hang_on_close = False
        self.aborted = 0

    def push(self, frame: bytes) -> None:
        """Send something to all clients without being asked."""
        for reader in self.open:
            reader.feed_data(frame)

    def drop(self) -> None:
        """Close all connections from the console's side."""
        for reader in self.open:
            reader.feed_eof()
        self.open.clear()

    def count(self, request: bytes) -> int:
        return self.requests.count(request)

    @property
    def controls(self) -> list[bytes]:
        """Data sections of the group control messages received."""
        known = (zt._STATUS_REQUEST, zt._NAMES_REQUEST, zt._INFO_REQUEST)
        return [
            _unstuff(request[4:-2])[6:]
            for request in self.requests
            if request not in known
        ]

    async def open_connection(self, host: str, port: int):
        if self.gate is not None:
            await self.gate.wait()
        if self.refuse:
            self.refuse -= 1
            raise ConnectionRefusedError("refused")
        self.connections += 1
        reader = asyncio.StreamReader()
        self.open.append(reader)
        return reader, _FakeWriter(self, reader)

    def _status(self) -> bytes:
        return status_frame([zone_record(**zone) for zone in self.zones])

    def respond(self, request: bytes) -> list[bytes]:
        self.requests.append(request)
        if self.ignore:
            self.ignore -= 1
            return []
        frames = self.unsolicited.pop(request, []) + self.repeat
        self.repeat = []
        if request == zt._STATUS_REQUEST:
            frames.append(self._status())
        elif request == zt._NAMES_REQUEST:
            frames.append(
                zt.build_message(
                    zt.ADDRESS_EXTENDED, zt.TYPE_EXTENDED, names_data(self.names)
                )
            )
        elif request == zt._INFO_REQUEST:
            frames.append(
                zt.build_message(zt.ADDRESS_EXTENDED, zt.TYPE_EXTENDED, self.info)
            )
        else:
            self._control(_unstuff(request[4:-2])[6:])
            frames.append(self._status())
            self.repeat = [self._status()]
        return frames

    def _control(self, data: bytes) -> None:
        assert data[0] == zt.SUBTYPE_GROUP_CONTROL
        number, command, percentage = data[8], data[9], data[10]
        zone = next(z for z in self.zones if z["number"] == number)
        power = command & 0b111
        if power == zt.PowerCommand.OFF:
            zone["power"] = 0b00
        elif power == zt.PowerCommand.ON:
            zone["power"] = 0b01
        elif power == zt.PowerCommand.TURBO:
            zone["power"] = 0b11
        if command & zt.SETTING_SET_PERCENTAGE and percentage <= 100:
            zone["percentage"] = min(percentage, self.max_percentage)


class _FakeTransport:
    def __init__(self, console: FakeConsole) -> None:
        self._console = console

    def abort(self) -> None:
        self._console.aborted += 1


class _FakeWriter:
    def __init__(self, console: FakeConsole, reader: asyncio.StreamReader) -> None:
        self._console = console
        self._reader = reader
        self.transport = _FakeTransport(console)

    def write(self, data: bytes) -> None:
        frames = self._console.respond(bytes(data))
        if frames and self._console.reply_delay:
            asyncio.get_running_loop().call_later(
                self._console.reply_delay, self._reader.feed_data, frames.pop()
            )
        for frame in frames:
            self._reader.feed_data(frame)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        if self._reader in self._console.open:
            self._console.open.remove(self._reader)

    async def wait_closed(self) -> None:
        if self._console.hang_on_close:
            await asyncio.Event().wait()
