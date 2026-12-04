"""Shared transport contract and errors for Deye logger connections."""
from __future__ import annotations

from types import TracebackType
from typing import Protocol


class DeyeTransportError(Exception):
    """Connection failed, timed out, or the logger rejected a command."""


class DeyeDeviceNotFound(DeyeTransportError):
    """The configured device could not be resolved by its transport."""


class DeyeTransport(Protocol):
    """Async session interface implemented by each Deye transport."""

    async def connect(self) -> None: ...

    async def disconnect(self) -> None: ...

    async def handshake(self) -> None: ...

    async def read(self, address: int, count: int) -> list[int]: ...

    async def write(self, address: int, value: int) -> None: ...

    async def write_block(self, address: int, values: list[int]) -> None: ...

    async def __aenter__(self) -> DeyeTransport: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool | None: ...
