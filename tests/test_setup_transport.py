"""Config-entry transport selection tests."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

pytest.importorskip("homeassistant")

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.deye_ble import (
    _build_transport_factory,
    _learn_network_mac,
    _register_network_mac,
)
from custom_components.deye_ble.const import (
    CONF_ADDRESS,
    CONF_HOST,
    CONF_LOGGER_SN,
    CONF_MAC,
    CONF_PORT,
    CONF_TRANSPORT,
    CONF_UNIT,
    DEVICE_NAME,
    DOMAIN,
    TRANSPORT_BLE,
    TRANSPORT_TCP,
)

LOGGER_SN = "D25618391540"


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


@pytest.mark.asyncio
async def test_learn_network_mac_after_refresh_only_looks_up_missing_tcp_mac(monkeypatch):
    from custom_components.deye_ble import wifi_config_flow

    lookups = []

    async def lookup_mac(_hass, host):
        lookups.append(host)
        return "68:79:c4:aa:6b:2e"

    monkeypatch.setattr(wifi_config_flow, "lookup_mac", lookup_mac)
    entry = SimpleNamespace(
        data={
            CONF_TRANSPORT: TRANSPORT_TCP,
            CONF_HOST: "192.0.2.8",
            CONF_LOGGER_SN: LOGGER_SN,
        }
    )
    updates = []

    class ConfigEntries:
        def async_update_entry(self, target, *, data):
            target.data = data
            updates.append(data)

    hass = SimpleNamespace(config_entries=ConfigEntries())

    await _learn_network_mac(hass, entry)
    await _learn_network_mac(hass, entry)

    assert entry.data[CONF_MAC] == "68:79:c4:aa:6b:2e"
    assert lookups == ["192.0.2.8"]
    assert updates == [entry.data]


@pytest.mark.asyncio
async def test_register_network_mac_skips_ble_entry_without_mac(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    entry = SimpleNamespace(
        entry_id="ble-entry",
        domain=DOMAIN,
        title=LOGGER_SN,
        data={CONF_TRANSPORT: TRANSPORT_BLE, CONF_LOGGER_SN: LOGGER_SN},
    )
    hass.config_entries = SimpleNamespace(async_get_entry=lambda _entry_id: entry)
    await dr.async_get(hass).async_load()

    _register_network_mac(hass, entry)

    assert dr.async_get(hass).async_get_device(
        identifiers={(DOMAIN, LOGGER_SN)}
    ) is None
    await hass.async_stop()


@pytest.mark.asyncio
async def test_device_name_change_preserves_registered_entity_ids(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    devices = dr.async_get(hass)
    entities = er.async_get(hass)
    await devices.async_load()
    await entities.async_load()
    entry = SimpleNamespace(
        entry_id="name-stability-entry",
        domain=DOMAIN,
        pref_disable_new_entities=False,
    )
    hass.config_entries = SimpleNamespace(
        async_get_entry=lambda entry_id: entry if entry_id == entry.entry_id else None
    )
    identifiers = {(DOMAIN, LOGGER_SN)}
    old_device = devices.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers=identifiers,
        name="Deye Inverter (BLE)",
    )
    assert DEVICE_NAME == "Deye Inverter (Local)"
    old_entity = entities.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{LOGGER_SN}_battery_soc",
        suggested_object_id="deye_inverter_ble_battery_soc",
        config_entry=entry,
    )

    renamed_device = devices.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers=identifiers,
        name=DEVICE_NAME,
    )
    renamed_entity = entities.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{LOGGER_SN}_battery_soc",
        suggested_object_id="deye_inverter_local_battery_soc",
        config_entry=entry,
    )

    assert renamed_device.id == old_device.id
    assert renamed_device.name == DEVICE_NAME
    assert renamed_entity.entity_id == old_entity.entity_id
    await hass.async_stop()


@pytest.mark.asyncio
async def test_register_network_mac_adds_tcp_sta_connection(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    mac = "68:79:c4:aa:6b:2e"
    entry = SimpleNamespace(
        entry_id="tcp-entry",
        domain=DOMAIN,
        title=LOGGER_SN,
        data={
            CONF_TRANSPORT: TRANSPORT_TCP,
            CONF_LOGGER_SN: LOGGER_SN,
            CONF_MAC: mac,
        },
    )
    hass.config_entries = SimpleNamespace(async_get_entry=lambda _entry_id: entry)
    await dr.async_get(hass).async_load()

    _register_network_mac(hass, entry)

    device = dr.async_get(hass).async_get_device(
        identifiers={(DOMAIN, LOGGER_SN)}
    )
    assert device is not None
    assert device.connections == {(dr.CONNECTION_NETWORK_MAC, mac)}
    await hass.async_stop()
