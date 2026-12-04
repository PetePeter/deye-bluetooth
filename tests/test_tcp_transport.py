"""TCP transport tests against a local asyncio Modbus TCP server."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import struct

import pytest
import pytest_asyncio

from custom_components.deye_ble import protocol as p
from custom_components.deye_ble.tcp_transport import DeyeTcpTransport
from custom_components.deye_ble.transport_base import DeyeTransportError


def _adu(transaction_id: int, unit: int, pdu: bytes) -> bytes:
    return struct.pack(">HHHB", transaction_id, 0, len(pdu) + 1, unit) + pdu


async def _read_request(reader: asyncio.StreamReader) -> tuple[bytes, bytes]:
    header = await reader.readexactly(7)
    length = int.from_bytes(header[4:6], "big")
    pdu = await reader.readexactly(length - 1)
    return header, pdu


@pytest_asyncio.fixture
async def start_server():
    servers: list[asyncio.AbstractServer] = []
    clients: list[asyncio.StreamWriter] = []

    async def start(handler):
        async def track_client(reader, writer):
            clients.append(writer)
            await handler(reader, writer)

        server = await asyncio.start_server(track_client, "127.0.0.1", 0)
        servers.append(server)
        return server.sockets[0].getsockname()[1]

    yield start
    for writer in clients:
        writer.close()
    for writer in clients:
        with suppress(OSError):
            await writer.wait_closed()
    for server in servers:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_read_uses_modbus_tcp_and_parses_registers(start_server):
    seen = []

    async def handle(reader, writer):
        header, pdu = await _read_request(reader)
        seen.append((header, pdu))
        reply = bytes((pdu[0], 4, 0x00, 0x05, 0x12, 0x34))
        writer.write(_adu(int.from_bytes(header[:2], "big"), header[6], reply))
        await writer.drain()
        writer.close()

    port = await start_server(handle)
    transport = DeyeTcpTransport("127.0.0.1", port=port, unit=1, timeout=1)
    async with transport:
        assert await transport.read(3, 2) == [5, 0x1234]

    assert seen[0][1] == bytes.fromhex("0300030002")
    assert seen[0][0][2:7] == bytes.fromhex("0000000601")


@pytest.mark.asyncio
async def test_exception_response_reports_modbus_exception_code(start_server):
    async def handle(reader, writer):
        header, pdu = await _read_request(reader)
        writer.write(_adu(int.from_bytes(header[:2], "big"), header[6], bytes((pdu[0] | 0x80, 2))))
        await writer.drain()
        writer.close()

    port = await start_server(handle)
    transport = DeyeTcpTransport("127.0.0.1", port=port, timeout=1)
    with pytest.raises(DeyeTransportError, match="code 0x02"):
        await transport.read(0, 1)
    await transport.disconnect()


@pytest.mark.asyncio
async def test_single_write_uses_fc16_and_verifies_acknowledgement(start_server):
    seen = []

    async def handle(reader, writer):
        header, pdu = await _read_request(reader)
        seen.append(pdu)
        reply = pdu[:5]
        writer.write(_adu(int.from_bytes(header[:2], "big"), header[6], reply))
        await writer.drain()
        writer.close()

    port = await start_server(handle)
    transport = DeyeTcpTransport("127.0.0.1", port=port, timeout=1)
    await transport.write(0x1234, 0xABCD)
    await transport.disconnect()

    assert seen == [bytes.fromhex("101234000102abcd")]


@pytest.mark.asyncio
async def test_single_write_rejects_wrong_acknowledgement(start_server):
    async def handle(reader, writer):
        header, pdu = await _read_request(reader)
        wrong = pdu[:3] + b"\x00\x02"
        writer.write(_adu(int.from_bytes(header[:2], "big"), header[6], wrong))
        await writer.drain()
        writer.close()

    port = await start_server(handle)
    transport = DeyeTcpTransport("127.0.0.1", port=port, timeout=1)
    with pytest.raises(DeyeTransportError, match="echo"):
        await transport.write(0x1234, 0xABCD)
    await transport.disconnect()


@pytest.mark.asyncio
async def test_single_write_reports_fc16_exception(start_server):
    async def handle(reader, writer):
        header, pdu = await _read_request(reader)
        assert pdu[0] == 0x10
        writer.write(_adu(int.from_bytes(header[:2], "big"), header[6], bytes((0x90, 1))))
        await writer.drain()
        writer.close()

    port = await start_server(handle)
    transport = DeyeTcpTransport("127.0.0.1", port=port, timeout=1)
    with pytest.raises(DeyeTransportError, match="function 0x10, code 0x01"):
        await transport.write(0x1234, 0xABCD)
    await transport.disconnect()


@pytest.mark.asyncio
async def test_block_write_sends_one_fc16_frame(start_server):
    seen = []

    async def handle(reader, writer):
        header, pdu = await _read_request(reader)
        seen.append(pdu)
        writer.write(_adu(int.from_bytes(header[:2], "big"), header[6], pdu[:5]))
        await writer.drain()
        writer.close()

    port = await start_server(handle)
    transport = DeyeTcpTransport("127.0.0.1", port=port, timeout=1)
    await transport.write_block(0x3E, [0x07EA, 0x0001, 0x0002])
    await transport.disconnect()

    assert len(seen) == 1
    assert seen[0] == p.build_write_block(0x3E, [0x07EA, 1, 2])[1:-2]


@pytest.mark.asyncio
async def test_read_splits_requests_larger_than_modbus_limit(start_server):
    quantities = []

    async def handle(reader, writer):
        while True:
            try:
                header, pdu = await _read_request(reader)
            except asyncio.IncompleteReadError:
                break
            count = int.from_bytes(pdu[3:5], "big")
            quantities.append(count)
            values = b"\0\1" * count
            response = bytes((pdu[0], len(values))) + values
            writer.write(_adu(int.from_bytes(header[:2], "big"), header[6], response))
            await writer.drain()

    port = await start_server(handle)
    transport = DeyeTcpTransport("127.0.0.1", port=port, timeout=1)
    assert await transport.read(0, 126) == [1] * 126
    await transport.disconnect()

    assert quantities == [125, 1]


@pytest.mark.asyncio
async def test_response_transaction_id_mismatch_closes_connection(start_server):
    async def handle(reader, writer):
        header, pdu = await _read_request(reader)
        writer.write(_adu((int.from_bytes(header[:2], "big") + 1) & 0xFFFF, header[6], bytes((pdu[0], 2, 0, 1))))
        await writer.drain()
        writer.close()

    port = await start_server(handle)
    transport = DeyeTcpTransport("127.0.0.1", port=port, timeout=1)
    with pytest.raises(DeyeTransportError, match="transaction"):
        await transport.read(0, 1)
    await transport.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("protocol_id", "length", "unit", "function", "message"),
    [
        (1, 5, 1, 3, "protocol id"),
        (0, 1, 1, 3, "length"),
        (0, 5, 2, 3, "unit id"),
        (0, 5, 1, 4, "function mismatch"),
    ],
)
async def test_invalid_mbap_fields_are_rejected(
    start_server, protocol_id, length, unit, function, message,
):
    async def handle(reader, writer):
        header, _pdu = await _read_request(reader)
        reply = struct.pack(">HHHB", int.from_bytes(header[:2], "big"), protocol_id, length, unit)
        writer.write(reply + bytes((function, 2, 0, 1)))
        await writer.drain()
        writer.close()

    port = await start_server(handle)
    transport = DeyeTcpTransport("127.0.0.1", port=port, timeout=1)
    with pytest.raises(DeyeTransportError, match=message):
        await transport.read(0, 1)


@pytest.mark.asyncio
async def test_disconnect_is_idempotent_and_next_request_reconnects(start_server):
    transaction_ids = []

    async def handle(reader, writer):
        header, pdu = await _read_request(reader)
        transaction_ids.append(int.from_bytes(header[:2], "big"))
        reply = bytes((pdu[0], 2, 0, 1))
        writer.write(_adu(transaction_ids[-1], header[6], reply))
        await writer.drain()
        await reader.read()

    port = await start_server(handle)
    transport = DeyeTcpTransport("127.0.0.1", port=port, timeout=1)
    assert await transport.read(0, 1) == [1]
    await transport.disconnect()
    await transport.disconnect()
    assert await transport.read(0, 1) == [1]
    await transport.disconnect()

    assert transaction_ids == [1, 2]


@pytest.mark.asyncio
async def test_request_timeout_disconnects_and_disconnect_is_idempotent(start_server):
    async def handle(reader, _writer):
        await _read_request(reader)
        await reader.read()  # Keep the request unanswered until client teardown.

    port = await start_server(handle)
    transport = DeyeTcpTransport("127.0.0.1", port=port, timeout=0.02)
    with pytest.raises(DeyeTransportError, match="timed out"):
        await transport.read(0, 1)
    await transport.disconnect()
    await transport.disconnect()


@pytest.mark.asyncio
async def test_connect_refused_is_reported_as_transport_error():
    server = await asyncio.start_server(lambda _r, _w: None, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    server.close()
    await server.wait_closed()

    transport = DeyeTcpTransport("127.0.0.1", port=port, timeout=1)
    with pytest.raises(DeyeTransportError, match="connect failed"):
        await transport.connect()

