"""Async Modbus TCP transport for Deye loggers."""
from __future__ import annotations

import asyncio
import struct

from . import protocol as p
from .const import DEFAULT_PORT, DEFAULT_UNIT
from .transport_base import DeyeTransportError

DEFAULT_TIMEOUT = 10.0
MAX_READ_REGISTERS = 125
MAX_PDU_LENGTH = 253


class DeyeTcpTransport:
    """Persistent Modbus TCP session implementing the shared transport contract."""

    def __init__(
        self,
        host: str,
        port: int = DEFAULT_PORT,
        unit: int = DEFAULT_UNIT,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        if not host:
            raise ValueError("host is required")
        if not 1 <= port <= 65535:
            raise ValueError("port must be between 1 and 65535")
        if not 1 <= unit <= 247:
            raise ValueError("unit must be between 1 and 247")
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self._host = host
        self._port = port
        self._unit = unit
        self._timeout = timeout
        self._transaction_id = 0
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._request_lock = asyncio.Lock()

    async def __aenter__(self) -> DeyeTcpTransport:
        await self.connect()
        return self

    async def __aexit__(self, *_exc) -> None:
        await self.disconnect()

    async def connect(self) -> None:
        if self._writer is not None and not self._writer.is_closing():
            return
        try:
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(self._host, self._port), self._timeout
            )
        except (OSError, asyncio.TimeoutError) as exc:
            self._reader = self._writer = None
            raise DeyeTransportError(f"connect failed to {self._host}:{self._port}: {exc}") from exc

    async def disconnect(self) -> None:
        writer, self._writer = self._writer, None
        self._reader = None
        if writer is None:
            return
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass

    async def handshake(self) -> None:
        """Modbus TCP needs no application-level handshake."""

    async def read(self, address: int, count: int) -> list[int]:
        if not 0 <= address <= 0xFFFF or count <= 0 or address + count > 0x10000:
            raise ValueError("read address and count are out of range")
        result: list[int] = []
        while count:
            quantity = min(count, MAX_READ_REGISTERS)
            request = p.build_read(address, quantity)
            response = await self._request(request[1:-2], p.FUNC_READ)
            try:
                values = p.parse_read(self._as_rtu_reply(response))
            except p.ProtocolError as exc:
                await self.disconnect()
                raise DeyeTransportError(str(exc)) from exc
            if len(values) != quantity:
                await self.disconnect()
                raise DeyeTransportError(
                    f"read returned {len(values)} registers; expected {quantity}"
                )
            result.extend(values)
            address += quantity
            count -= quantity
        return result

    async def write(self, address: int, value: int) -> None:
        if not 0 <= address <= 0xFFFF or not 0 <= value <= 0xFFFF:
            raise ValueError("write address and value must be 16-bit unsigned integers")
        request = bytes((0x06, address >> 8, address & 0xFF, value >> 8, value & 0xFF))
        response = await self._request(request, 0x06)
        if response != request:
            await self.disconnect()
            raise DeyeTransportError(f"write echo mismatch for register 0x{address:04X}")

    async def write_block(self, address: int, values: list[int]) -> None:
        if not 0 <= address <= 0xFFFF or not values or address + len(values) > 0x10000:
            raise ValueError("write address or block length is out of range")
        if len(values) > 123 or any(not 0 <= value <= 0xFFFF for value in values):
            raise ValueError("block writes support 1 to 123 unsigned 16-bit values")
        try:
            request = p.build_write_block(address, values)
        except (ValueError, OverflowError) as exc:
            raise ValueError(str(exc)) from exc
        response = await self._request(request[1:-2], p.FUNC_WRITE)
        try:
            matched = p.parse_write_ack(self._as_rtu_reply(response), request)
        except p.ProtocolError as exc:
            await self.disconnect()
            raise DeyeTransportError(str(exc)) from exc
        if not matched:
            await self.disconnect()
            raise DeyeTransportError(f"block write echo mismatch at 0x{address:04X}")

    async def _request(self, pdu: bytes, function: int) -> bytes:
        if not pdu or len(pdu) > MAX_PDU_LENGTH:
            raise ValueError("Modbus PDU length is out of range")
        async with self._request_lock:
            await self.connect()
            self._transaction_id = (self._transaction_id + 1) & 0xFFFF
            transaction_id = self._transaction_id
            request = struct.pack(">HHHB", transaction_id, 0, len(pdu) + 1, self._unit) + pdu
            try:
                self._writer.write(request)
                await asyncio.wait_for(self._writer.drain(), self._timeout)
                header = await asyncio.wait_for(self._reader.readexactly(7), self._timeout)
                reply_transaction, protocol_id, length, unit = struct.unpack(">HHHB", header)
                if reply_transaction != transaction_id:
                    raise DeyeTransportError(
                        f"transaction id mismatch: expected {transaction_id}, got {reply_transaction}"
                    )
                if protocol_id != 0:
                    raise DeyeTransportError(f"invalid protocol id {protocol_id}")
                if not 2 <= length <= MAX_PDU_LENGTH + 1:
                    raise DeyeTransportError(f"invalid Modbus TCP length {length}")
                if unit != self._unit:
                    raise DeyeTransportError(
                        f"unit id mismatch: expected {self._unit}, got {unit}"
                    )
                response = await asyncio.wait_for(
                    self._reader.readexactly(length - 1), self._timeout
                )
                response_function = response[0]
                if response_function == (function | 0x80):
                    code = response[1] if len(response) > 1 else 0
                    raise DeyeTransportError(
                        f"Modbus exception for function 0x{function:02X}, code 0x{code:02X}"
                    )
                if response_function != function:
                    raise DeyeTransportError(
                        f"function mismatch: expected 0x{function:02X}, got 0x{response_function:02X}"
                    )
                return response
            except asyncio.CancelledError:
                await self.disconnect()
                raise
            except asyncio.TimeoutError as exc:
                await self.disconnect()
                raise DeyeTransportError("Modbus TCP request timed out") from exc
            except (OSError, asyncio.IncompleteReadError) as exc:
                await self.disconnect()
                raise DeyeTransportError(f"Modbus TCP connection failed: {exc}") from exc
            except DeyeTransportError:
                await self.disconnect()
                raise

    def _as_rtu_reply(self, pdu: bytes) -> str:
        frame = bytes((self._unit,)) + pdu
        return "+ok=" + (frame + p.crc16(frame)).hex()
