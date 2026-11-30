"""Config-entry transport selection tests."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

pytest.importorskip("homeassistant")

from custom_components.deye_ble import _build_transport_factory
from custom_components.deye_ble.const import (
    CONF_ADDRESS,
    CONF_HOST,
    CONF_PORT,
    CONF_TRANSPORT,
    CONF_UNIT,
    TRANSPORT_TCP,
)


def test_legacy_entry_defaults_to_ble_factory(monkeypatch):
    from homeassistant.components import bluetooth

    device = SimpleNamespace(address="AA:BB:CC:DD:EE:FF", name="logger")
    monkeypatch.setattr(
        bluetooth,
        "async_ble_device_from_address",
        lambda hass, address, connectable: device,
    )
    entry = SimpleNamespace(data={CONF_ADDRESS: "AA:BB:CC:DD:EE:FF"})

    label, factory, persistent = _build_transport_factory(object(), entry, {})

    from custom_components.deye_ble.transport import DeyeBleTransport

    transport = factory()
    assert label == "AA:BB:CC:DD:EE:FF"
    assert isinstance(transport, DeyeBleTransport)
    assert transport._device is device
    assert persistent is False


def test_tcp_entry_builds_tcp_factory_and_host_port_label():
    entry = SimpleNamespace(data={
        CONF_TRANSPORT: TRANSPORT_TCP,
        CONF_HOST: "192.0.2.8",
        CONF_PORT: 1502,
        CONF_UNIT: 7,
    })

    label, factory, persistent = _build_transport_factory(object(), entry, {})

    from custom_components.deye_ble.tcp_transport import DeyeTcpTransport

    transport = factory()
    assert isinstance(transport, DeyeTcpTransport)
    assert (transport._host, transport._port, transport._unit) == ("192.0.2.8", 1502, 7)
    assert label == "192.0.2.8:1502"
    assert persistent is True


def test_unknown_transport_is_rejected():
    entry = SimpleNamespace(data={CONF_TRANSPORT: "unknown"})

    with pytest.raises(ValueError, match="unsupported Deye transport"):
        _build_transport_factory(object(), entry, {})
