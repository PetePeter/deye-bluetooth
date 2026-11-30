"""WiFi config flow tests using the real TCP transport and a local socket server."""
from __future__ import annotations

import asyncio
import struct
from types import SimpleNamespace

import pytest

from custom_components.deye_ble.config_flow import DeyeBleConfigFlow
from custom_components.deye_ble.const import (
    CONF_HOST,
    CONF_LOGGER_SN,
    CONF_PORT,
    CONF_TRANSPORT,
    CONF_UNIT,
    DEFAULT_PORT,
    DEFAULT_UNIT,
    TRANSPORT_TCP,
)

LOGGER_SN = "1234567890"


def _serial_words(serial: str) -> list[int]:
    raw = serial.encode("ascii").ljust(10, b"\0")
    return [int.from_bytes(raw[i:i + 2], "big") for i in range(0, 10, 2)]


async def _tcp_server(*, serial: str = LOGGER_SN, exception: bool = False):
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        header = await reader.readexactly(7)
        transaction, protocol_id, length, unit = struct.unpack(">HHHB", header)
        pdu = await reader.readexactly(length - 1)
        if exception:
            response = bytes((pdu[0] | 0x80, 2))
        else:
            words = _serial_words(serial)
            response = bytes((3, 10)) + b"".join(word.to_bytes(2, "big") for word in words)
        writer.write(struct.pack(">HHHB", transaction, protocol_id, len(response) + 1, unit) + response)
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


def _flow(existing=()):
    flow = DeyeBleConfigFlow()
    flow.hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_entries=lambda domain: list(existing))
    )
    flow.async_set_unique_id = _async_set_unique_id
    flow._abort_if_unique_id_configured = lambda: None
    flow.async_create_entry = lambda **kwargs: {"type": "create_entry", **kwargs}
    return flow


async def _async_set_unique_id(unique_id):
    return None


def _input(port: int, **overrides):
    return {
        CONF_HOST: "127.0.0.1",
        CONF_PORT: port,
        CONF_UNIT: DEFAULT_UNIT,
        CONF_LOGGER_SN: LOGGER_SN,
        **overrides,
    }


@pytest.mark.asyncio
async def test_user_step_offers_bluetooth_and_wifi():
    result = await DeyeBleConfigFlow().async_step_user()
    assert result["type"].value == "menu"
    assert result["menu_options"] == ["bluetooth_pick", "wifi"]


@pytest.mark.asyncio
async def test_wifi_step_validates_logger_and_creates_tcp_entry():
    server, port = await _tcp_server()
    async with server:
        result = await _flow().async_step_wifi(_input(port))

    assert result["type"] == "create_entry"
    assert result["title"] == LOGGER_SN
    assert result["data"] == {
        CONF_TRANSPORT: TRANSPORT_TCP,
        CONF_HOST: "127.0.0.1",
        CONF_PORT: port,
        CONF_UNIT: DEFAULT_UNIT,
        CONF_LOGGER_SN: LOGGER_SN,
    }


@pytest.mark.asyncio
async def test_wifi_step_rejects_serial_mismatch():
    server, port = await _tcp_server(serial="ABCDEFGHIJ")
    async with server:
        result = await _flow().async_step_wifi(_input(port))
    assert result["type"].value == "form"
    assert result["errors"] == {"base": "invalid_sn"}


@pytest.mark.asyncio
async def test_wifi_step_rejects_invalid_device_serial():
    server, port = await _tcp_server(serial="BAD-SERIAL")
    async with server:
        result = await _flow().async_step_wifi(_input(port))
    assert result["errors"] == {"base": "invalid_sn"}


@pytest.mark.asyncio
async def test_wifi_step_rejects_duplicate_serial_from_ble_entry():
    server, port = await _tcp_server()
    existing = [SimpleNamespace(data={CONF_LOGGER_SN: LOGGER_SN, "address": "aa:bb"})]
    async with server:
        result = await _flow(existing).async_step_wifi(_input(port))
    assert result["type"].value == "abort"
    assert result["reason"] == "already_configured"


@pytest.mark.asyncio
async def test_wifi_step_maps_modbus_exception_to_no_reply():
    server, port = await _tcp_server(exception=True)
    async with server:
        result = await _flow().async_step_wifi(_input(port))
    assert result["errors"] == {"base": "no_modbus_reply"}


@pytest.mark.asyncio
async def test_wifi_step_maps_connection_error():
    result = await _flow().async_step_wifi(
        _input(DEFAULT_PORT, **{CONF_HOST: "logger.invalid"})
    )
    assert result["errors"] == {"base": "cannot_connect"}


@pytest.mark.asyncio
async def test_wifi_step_rejects_blank_host():
    result = await _flow().async_step_wifi(
        _input(DEFAULT_PORT, **{CONF_HOST: "   "})
    )
    assert result["errors"] == {CONF_HOST: "invalid_host"}


@pytest.mark.asyncio
async def test_wifi_form_has_connection_fields_and_defaults():
    result = await DeyeBleConfigFlow().async_step_wifi()
    values = result["data_schema"]({CONF_HOST: "logger.local", CONF_LOGGER_SN: LOGGER_SN})
    assert values[CONF_PORT] == DEFAULT_PORT
    assert values[CONF_UNIT] == DEFAULT_UNIT
