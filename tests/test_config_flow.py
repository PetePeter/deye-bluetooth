"""WiFi config flow tests using the real TCP transport and a local socket server."""
from __future__ import annotations

import asyncio
import struct
from types import SimpleNamespace

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.deye_ble import async_setup_entry
from custom_components.deye_ble import coordinator as coordinator_module
from custom_components.deye_ble import config_flow as config_flow_module
from custom_components.deye_ble import wifi_config_flow
from custom_components.deye_ble.config_flow import (
    DeyeBleConfigFlow,
    DeyeBleOptionsFlowHandler,
)
from custom_components.deye_ble import models as register_models
from custom_components.deye_ble.const import (
    CONF_ADDRESS,
    CONF_HOST,
    CONF_INVERTER_SN,
    CONF_LOGGER_SN,
    CONF_MAC,
    CONF_PORT,
    CONF_TRANSPORT,
    CONF_UNIT,
    CONF_PROFILE,
    CONF_READ_ONLY,
    CONF_REASSERT,
    CONF_SCAN_INTERVAL,
    CONF_SLOW_INTERVAL,
    DEFAULT_PORT,
    DEFAULT_UNIT,
    DOMAIN,
    TRANSPORT_BLE,
    TRANSPORT_TCP,
)

LOGGER_SN = "D25618391540"
INVERTER_SN = "2507245326"


def _serial_words(serial: str) -> list[int]:
    raw = serial.encode("ascii").ljust(10, b"\0")
    return [int.from_bytes(raw[i:i + 2], "big") for i in range(0, 10, 2)]


async def _tcp_server(*, serial: str = INVERTER_SN, exception: bool = False):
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
    async def async_add_executor_job(func, *args):
        return await asyncio.to_thread(func, *args)

    flow.hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_entries=lambda domain: list(existing)),
        async_add_executor_job=async_add_executor_job,
    )
    async def set_unique_id(unique_id):
        flow.assigned_unique_id = unique_id

    flow.async_set_unique_id = set_unique_id
    flow._abort_if_unique_id_configured = lambda: None
    flow.async_create_entry = lambda **kwargs: {"type": "create_entry", **kwargs}
    return flow


class _Releases:
    """Counts coordinator link releases made before a TCP probe."""

    def __init__(self) -> None:
        self.count = 0

    async def release(self) -> None:
        self.count += 1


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
async def test_wifi_step_keeps_logger_identity_and_stores_inverter_serial():
    server, port = await _tcp_server()
    flow = _flow()
    async with server:
        result = await flow.async_step_wifi(_input(port))

    assert result["type"] == "create_entry"
    assert result["title"] == LOGGER_SN
    assert flow.assigned_unique_id == LOGGER_SN
    assert result["data"] == {
        CONF_TRANSPORT: TRANSPORT_TCP,
        CONF_HOST: "127.0.0.1",
        CONF_PORT: port,
        CONF_UNIT: DEFAULT_UNIT,
        CONF_LOGGER_SN: LOGGER_SN,
        CONF_INVERTER_SN: INVERTER_SN,
    }


def _dhcp_tracking_flow(entry, updated, reloads):
    class ConfigEntries:
        def async_entries(self, domain):
            assert domain == DOMAIN
            return [entry]

        def async_update_entry(self, target, *, data):
            target.data = data
            updated.append(data)

        def async_schedule_reload(self, entry_id):
            reloads.append(entry_id)

    flow = DeyeBleConfigFlow()
    flow.hass = SimpleNamespace(config_entries=ConfigEntries())
    return flow


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("served_serial", "moved"), [(INVERTER_SN, True), ("9999999999", False)]
)
async def test_dhcp_known_tcp_logger_follows_ip_only_when_inverter_matches(
    served_serial, moved
):
    """A MAC match moves the host only if the new IP answers as our inverter.

    Guards a range extender's MAC (learned via ARP) or an unrelated lease from
    hijacking a working or static host.
    """
    server, port = await _tcp_server(serial=served_serial)
    entry = SimpleNamespace(
        entry_id="tcp-dhcp-entry",
        title=LOGGER_SN,
        data={
            CONF_TRANSPORT: TRANSPORT_TCP,
            CONF_HOST: "192.0.2.8",
            CONF_PORT: port,
            CONF_MAC: "68:79:c4:aa:6b:2e",
            CONF_LOGGER_SN: LOGGER_SN,
            CONF_INVERTER_SN: INVERTER_SN,
        },
    )
    updated, reloads = [], []
    flow = _dhcp_tracking_flow(entry, updated, reloads)
    async with server:
        result = await flow.async_step_dhcp(SimpleNamespace(
            macaddress="68:79:C4:AA:6B:2E", ip="127.0.0.1"
        ))

    assert result["type"].value == "abort"
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == ("127.0.0.1" if moved else "192.0.2.8")
    assert reloads == ([entry.entry_id] if moved else [])


@pytest.mark.asyncio
async def test_dhcp_known_tcp_logger_same_ip_aborts_without_reload():
    entry = SimpleNamespace(entry_id="tcp", data={
        CONF_TRANSPORT: TRANSPORT_TCP,
        CONF_HOST: "192.0.2.8",
        CONF_MAC: "68:79:c4:aa:6b:2e",
    })

    class ConfigEntries:
        def async_entries(self, _domain):
            return [entry]

        def async_update_entry(self, *_args, **_kwargs):
            raise AssertionError("same IP must not update the entry")

        def async_schedule_reload(self, *_args):
            raise AssertionError("same IP must not reload")

    flow = DeyeBleConfigFlow()
    flow.hass = SimpleNamespace(config_entries=ConfigEntries())
    result = await flow.async_step_dhcp(SimpleNamespace(
        macaddress="68:79:c4:aa:6b:2e", ip="192.0.2.8"
    ))

    assert result["reason"] == "already_configured"


@pytest.mark.asyncio
async def test_dhcp_ignores_ble_entries_with_matching_mac(monkeypatch):
    entry = SimpleNamespace(entry_id="ble", data={
        CONF_TRANSPORT: "ble",
        CONF_HOST: "192.0.2.8",
        CONF_MAC: "68:79:c4:aa:6b:2e",
    })

    class ConfigEntries:
        def async_entries(self, _domain):
            return [entry]

        def async_update_entry(self, *_args, **_kwargs):
            raise AssertionError("BLE entries must not be changed")

        def async_schedule_reload(self, *_args):
            raise AssertionError("BLE entries must not reload")

    async def validate(*_args, **_kwargs):
        raise AssertionError("known BLE MAC must not be probed")

    monkeypatch.setattr(config_flow_module, "async_validate_tcp_inverter", validate)
    flow = DeyeBleConfigFlow()
    flow.hass = SimpleNamespace(config_entries=ConfigEntries())
    result = await flow.async_step_dhcp(SimpleNamespace(
        macaddress="68:79:c4:aa:6b:2e", ip="192.0.2.9"
    ))

    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == "192.0.2.8"


@pytest.mark.asyncio
async def test_dhcp_unknown_modbus_device_requests_logger_serial(monkeypatch):
    calls = []

    async def validate(host, port, unit, *, timeout):
        calls.append((host, port, unit, timeout))
        return INVERTER_SN

    monkeypatch.setattr(config_flow_module, "async_validate_tcp_inverter", validate)
    flow = _flow()
    flow.context = {}
    flow.async_show_form = lambda **kwargs: {"type": "form", **kwargs}
    result = await flow.async_step_dhcp(SimpleNamespace(
        macaddress="68:79:c4:aa:6b:2e", ip="192.0.2.10"
    ))

    assert result["step_id"] == "dhcp_confirm"
    assert result["description_placeholders"] == {"name": "192.0.2.10"}
    assert calls == [("192.0.2.10", DEFAULT_PORT, DEFAULT_UNIT, 2)]

    created = await flow.async_step_dhcp_confirm({CONF_LOGGER_SN: LOGGER_SN})
    assert created["type"] == "create_entry"
    assert created["title"] == LOGGER_SN
    assert created["data"] == {
        CONF_TRANSPORT: TRANSPORT_TCP,
        CONF_HOST: "192.0.2.10",
        CONF_PORT: DEFAULT_PORT,
        CONF_UNIT: DEFAULT_UNIT,
        CONF_LOGGER_SN: LOGGER_SN,
        CONF_INVERTER_SN: INVERTER_SN,
        CONF_MAC: "68:79:c4:aa:6b:2e",
    }


@pytest.mark.asyncio
async def test_dhcp_unknown_non_modbus_device_aborts_quietly(monkeypatch):
    async def validate(*_args, **_kwargs):
        raise wifi_config_flow.TcpConfigError("no_modbus_reply")

    monkeypatch.setattr(config_flow_module, "async_validate_tcp_inverter", validate)
    flow = _flow()
    flow.context = {}
    result = await flow.async_step_dhcp(SimpleNamespace(
        macaddress="68:79:c4:aa:6b:2e", ip="192.0.2.11"
    ))

    assert result["type"].value == "abort"
    assert result["reason"] == "not_modbus"


@pytest.mark.asyncio
async def test_wifi_step_stores_learned_logger_mac(monkeypatch):
    async def lookup_mac(_hass, host):
        assert host == "127.0.0.1"
        return "68:79:c4:aa:6b:2e"

    monkeypatch.setattr(wifi_config_flow, "lookup_mac", lookup_mac)
    server, port = await _tcp_server()
    async with server:
        result = await _flow().async_step_wifi(_input(port))

    assert result["data"][CONF_MAC] == "68:79:c4:aa:6b:2e"


@pytest.mark.asyncio
async def test_lookup_mac_reads_arp_in_executor_and_normalizes_address(monkeypatch):
    arp = "IP address HW type Flags HW address Mask Device\n"
    arp += "192.0.2.8 0x1 0x2 68:79:C4:AA:6B:2E * eth0\n"
    jobs = []

    def read_text(_path, *, encoding):
        assert encoding == "utf-8"
        return arp

    async def add_executor_job(func):
        jobs.append(func)
        return func()

    monkeypatch.setattr(wifi_config_flow.Path, "read_text", read_text)
    hass = SimpleNamespace(async_add_executor_job=add_executor_job)

    assert await wifi_config_flow.lookup_mac(hass, "192.0.2.8") == "68:79:c4:aa:6b:2e"
    assert len(jobs) == 1


@pytest.mark.asyncio
async def test_lookup_mac_returns_none_when_arp_file_is_unavailable(monkeypatch):
    def read_text(_path, *, encoding):
        raise OSError("unavailable")

    async def add_executor_job(func):
        return func()

    monkeypatch.setattr(wifi_config_flow.Path, "read_text", read_text)
    hass = SimpleNamespace(async_add_executor_job=add_executor_job)

    assert await wifi_config_flow.lookup_mac(hass, "192.0.2.8") is None


@pytest.mark.asyncio
async def test_wifi_step_rejects_undecodable_inverter_serial():
    server, port = await _tcp_server(serial="BAD-SERIAL")
    async with server:
        result = await _flow().async_step_wifi(_input(port))
    assert result["type"].value == "form"
    assert result["errors"] == {"base": "invalid_sn"}


@pytest.mark.asyncio
async def test_wifi_step_rejects_invalid_logger_serial():
    server, port = await _tcp_server()
    async with server:
        result = await _flow().async_step_wifi(
            _input(port, **{CONF_LOGGER_SN: "bad-serial"})
        )
    assert result["errors"] == {CONF_LOGGER_SN: "invalid_logger_sn"}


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


@pytest.mark.asyncio
async def test_tcp_options_form_keeps_shared_options_and_offers_both_transports():
    entry = SimpleNamespace(
        entry_id="tcp-options-form",
        data={
            CONF_TRANSPORT: TRANSPORT_TCP,
            CONF_MAC: "68:79:c4:aa:6b:2e",
        },
        options={},
    )
    flow = DeyeBleOptionsFlowHandler()
    flow.__dict__["_config_entry"] = entry
    result = await flow.async_step_init()

    assert "68:79:c4:aa:6b:2e" in result["description_placeholders"]["mac"]

    field_names = {key.schema for key in result["data_schema"].schema}
    assert {
        CONF_TRANSPORT,
        CONF_READ_ONLY,
        CONF_SCAN_INTERVAL,
        CONF_SLOW_INTERVAL,
        CONF_REASSERT,
        CONF_PROFILE,
    } <= field_names
    assert not {
        "connection_mode",
        "live_interval",
        "cloud_sync_interval",
        "cloud_window",
    } & field_names
    assert CONF_MAC not in field_names

    transport_selector = next(
        selector
        for key, selector in result["data_schema"].schema.items()
        if key.schema == CONF_TRANSPORT
    )
    assert [option["value"] for option in transport_selector.config["options"]] == [
        TRANSPORT_BLE,
        TRANSPORT_TCP,
    ]


@pytest.mark.asyncio
async def test_tcp_to_ble_switch_uses_discovered_logger_and_preserves_entry(monkeypatch):
    from custom_components.deye_ble import config_flow as config_flow_module

    logger_mac = "68:79:c4:aa:6b:2e"
    ble_mac = "68:79:c4:aa:6b:2f"
    entry = SimpleNamespace(
        entry_id="existing-entry",
        unique_id=LOGGER_SN,
        data={
            CONF_TRANSPORT: TRANSPORT_TCP,
            CONF_HOST: "192.0.2.8",
            CONF_PORT: DEFAULT_PORT,
            CONF_UNIT: DEFAULT_UNIT,
            CONF_LOGGER_SN: LOGGER_SN,
            CONF_INVERTER_SN: INVERTER_SN,
            CONF_PROFILE: register_models.PROFILE_THREE_PHASE,
            CONF_MAC: logger_mac,
        },
        options={"read_only": True, "connection_mode": "standard"},
    )
    reloads = []
    updates = []

    class ConfigEntries:
        def async_update_entry(self, target, *, data=None, options=None):
            if data is not None:
                target.data = data
                updates.append(data)
            if options is not None:
                target.options = options

        def async_schedule_reload(self, entry_id):
            reloads.append(entry_id)

    discovered = SimpleNamespace(
        address=ble_mac,
        name=LOGGER_SN,
        service_uuids=[config_flow_module.SERVICE_UUID],
    )
    calls = []

    def discovered_info(hass, *, connectable):
        calls.append(connectable)
        return [discovered]

    monkeypatch.setattr(
        config_flow_module, "async_discovered_service_info", discovered_info
    )
    flow = DeyeBleOptionsFlowHandler()
    flow.__dict__["_config_entry"] = entry
    flow.hass = SimpleNamespace(config_entries=ConfigEntries())
    flow.async_create_entry = lambda data=None: {"type": "create_entry", "data": data}

    result = await flow.async_step_init({
        CONF_TRANSPORT: TRANSPORT_BLE,
        CONF_READ_ONLY: False,
        CONF_SCAN_INTERVAL: 45,
        CONF_SLOW_INTERVAL: 360,
        CONF_REASSERT: True,
        CONF_PROFILE: register_models.PROFILE_THREE_PHASE,
    })

    assert result == {
        "type": "create_entry",
        "data": {
            "read_only": False,
            "connection_mode": "standard",
            CONF_SCAN_INTERVAL: 45,
            CONF_SLOW_INTERVAL: 360,
            CONF_REASSERT: True,
        },
    }
    assert entry.entry_id == "existing-entry"
    assert entry.unique_id == LOGGER_SN
    assert entry.data == {
        CONF_TRANSPORT: TRANSPORT_BLE,
        CONF_LOGGER_SN: LOGGER_SN,
        CONF_INVERTER_SN: INVERTER_SN,
        CONF_PROFILE: register_models.PROFILE_THREE_PHASE,
        CONF_MAC: logger_mac,
        CONF_ADDRESS: ble_mac,
    }
    assert updates == [entry.data]
    assert reloads == [entry.entry_id]
    assert calls == [True]


@pytest.mark.asyncio
async def test_tcp_to_ble_switch_shows_help_when_logger_is_not_discovered(monkeypatch):
    from custom_components.deye_ble import config_flow as config_flow_module

    entry = SimpleNamespace(
        entry_id="tcp-entry",
        data={
            CONF_TRANSPORT: TRANSPORT_TCP,
            CONF_HOST: "192.0.2.8",
            CONF_LOGGER_SN: LOGGER_SN,
            CONF_PROFILE: register_models.PROFILE_THREE_PHASE,
        },
        options={},
    )

    class ConfigEntries:
        def async_update_entry(self, *_args, **_kwargs):
            raise AssertionError("missing BLE device must not update the entry")

        def async_schedule_reload(self, *_args):
            raise AssertionError("missing BLE device must not reload")

    monkeypatch.setattr(
        config_flow_module, "async_discovered_service_info", lambda *_args, **_kwargs: []
    )
    flow = DeyeBleOptionsFlowHandler()
    flow.__dict__["_config_entry"] = entry
    flow.hass = SimpleNamespace(config_entries=ConfigEntries())
    flow.async_show_form = lambda **kwargs: {"type": "form", **kwargs}
    result = await flow.async_step_init({
        CONF_TRANSPORT: TRANSPORT_BLE,
        CONF_PROFILE: register_models.PROFILE_THREE_PHASE,
    })

    assert result["step_id"] == "init"
    assert result["errors"] == {"base": "ble_not_found"}
    assert entry.data[CONF_TRANSPORT] == TRANSPORT_TCP


@pytest.mark.asyncio
async def test_ble_to_tcp_switch_rejects_known_different_inverter():
    _released = _Releases()
    entry = SimpleNamespace(
        entry_id="ble-known-inverter",
        unique_id="aa:bb:cc:dd:ee:ff",
        data={CONF_ADDRESS: "aa:bb:cc:dd:ee:ff", CONF_LOGGER_SN: LOGGER_SN},
        options={},
    )
    reloads = []

    class ConfigEntries:
        def async_update_entry(self, target, *, data=None, options=None):
            if data is not None:
                target.data = data

        def async_schedule_reload(self, entry_id):
            reloads.append(entry_id)

    flow = DeyeBleOptionsFlowHandler()
    flow.__dict__["_config_entry"] = entry
    flow.hass = SimpleNamespace(
        config_entries=ConfigEntries(),
        data={DOMAIN: {entry.entry_id: SimpleNamespace(
            data={"inverter_serial": "9999999999"},
            async_release_link=_released.release,
        )}},
    )
    flow.async_create_entry = lambda data=None: {"type": "create_entry", "data": data}
    pending = await flow.async_step_init({
        CONF_TRANSPORT: TRANSPORT_TCP,
        CONF_PROFILE: register_models.PROFILE_THREE_PHASE,
    })

    server, port = await _tcp_server()
    async with server:
        result = await flow.async_step_tcp(_input(port))

    assert pending["step_id"] == "tcp"
    assert result["errors"] == {"base": "wrong_inverter"}
    assert _released.count == 1
    assert entry.data == {
        CONF_ADDRESS: "aa:bb:cc:dd:ee:ff",
        CONF_LOGGER_SN: LOGGER_SN,
    }
    assert reloads == []


@pytest.mark.asyncio
async def test_ble_options_switch_in_place_preserves_registry_entities_and_reloads_tcp(
    monkeypatch, tmp_path
):
    refresh_complete = []
    lookup_calls = []

    async def lookup_mac(_hass, host):
        assert host == "127.0.0.1"
        lookup_calls.append(bool(refresh_complete))
        return "68:79:c4:aa:6b:2e"

    monkeypatch.setattr(wifi_config_flow, "lookup_mac", lookup_mac)
    entry = SimpleNamespace(
        entry_id="stable-entry-id",
        domain=DOMAIN,
        title=LOGGER_SN,
        unique_id="aa:bb:cc:dd:ee:ff",
        data={CONF_ADDRESS: "aa:bb:cc:dd:ee:ff", CONF_LOGGER_SN: LOGGER_SN},
        options={},
        pref_disable_new_entities=False,
    )
    entry.add_update_listener = lambda listener: lambda: None
    entry.async_on_unload = lambda unload: None
    reloads = []

    class ConfigEntries:
        def async_get_entry(self, entry_id):
            return entry if entry_id == entry.entry_id else None

        def async_update_entry(self, target, *, data=None, options=None):
            if data is not None:
                target.data = data
            if options is not None:
                target.options = options

        def async_schedule_reload(self, entry_id):
            reloads.append(entry_id)

        async def async_forward_entry_setups(self, entry, platforms):
            return None

    manager = ConfigEntries()
    hass = HomeAssistant(str(tmp_path))
    hass.config_entries = manager
    flow = DeyeBleOptionsFlowHandler()
    flow.__dict__["_config_entry"] = entry
    flow.hass = hass
    flow.async_create_entry = lambda data=None: {"type": "create_entry", "data": data}

    registry = er.async_get(hass)
    await registry.async_load()
    devices = dr.async_get(hass)
    await devices.async_load()
    device_before = devices.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, LOGGER_SN)},
        manufacturer="Deye",
        model=LOGGER_SN,
    )
    unique_ids = [f"{LOGGER_SN}_battery_soc", f"{LOGGER_SN}_solar_power"]
    before = [
        registry.async_get_or_create(
            "sensor", DOMAIN, unique_id,
            suggested_object_id=unique_id.lower(), config_entry=entry,
        ).entity_id
        for unique_id in unique_ids
    ]
    before_entities = [
        (entity_id, registry.entities[entity_id].unique_id,
         registry.entities[entity_id].config_entry_id)
        for entity_id in before
    ]

    start = await flow.async_step_init({
        CONF_TRANSPORT: TRANSPORT_TCP,
        CONF_PROFILE: register_models.PROFILE_THREE_PHASE,
    })
    server, port = await _tcp_server()
    async with server:
        result = await flow.async_step_tcp(_input(port))

    # Simulate a legacy TCP entry with no MAC; setup should learn it only after
    # the first poll has succeeded.
    entry.data.pop(CONF_MAC)

    class FakeCoordinator:
        def __init__(self, hass, *, address, transport_factory, profile, console_uuids, persistent_transport):
            self.address = address
            self.transport_factory = transport_factory
            self.persistent_transport = persistent_transport

        async def async_apply_options(self, options):
            return None

        async def async_config_entry_first_refresh(self):
            refresh_complete.append(True)

        async def async_update_listeners(self):
            return None

    monkeypatch.setattr(coordinator_module, "DeyeBleCoordinator", FakeCoordinator)
    assert await async_setup_entry(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    after = [
        registry.async_get_or_create(
            "sensor", DOMAIN, unique_id,
            suggested_object_id=unique_id.lower(), config_entry=entry,
        ).entity_id
        for unique_id in unique_ids
    ]
    after_entities = [
        (entity_id, registry.entities[entity_id].unique_id,
         registry.entities[entity_id].config_entry_id)
        for entity_id in after
    ]
    await hass.async_stop()

    assert start["step_id"] == "tcp"
    assert result["type"] == "create_entry"
    assert entry.entry_id == "stable-entry-id"
    assert entry.unique_id == "aa:bb:cc:dd:ee:ff"
    assert entry.data[CONF_LOGGER_SN] == LOGGER_SN
    assert entry.data[CONF_INVERTER_SN] == INVERTER_SN
    assert entry.data[CONF_TRANSPORT] == TRANSPORT_TCP
    assert entry.data[CONF_MAC] == "68:79:c4:aa:6b:2e"
    assert lookup_calls == [False, True]
    assert reloads == ["stable-entry-id"]
    assert after == before
    assert after_entities == before_entities
    device = devices.async_get_device(
        identifiers={(DOMAIN, LOGGER_SN)}
    )
    assert device is not None
    assert device.id == device_before.id
    assert device.connections == {(dr.CONNECTION_NETWORK_MAC, "68:79:c4:aa:6b:2e")}

    transport = coordinator.transport_factory()
    assert (coordinator.address, transport._host, transport._port, transport._unit,
            coordinator.persistent_transport) == (
        f"127.0.0.1:{port}", "127.0.0.1", port, DEFAULT_UNIT, True
    )


@pytest.mark.asyncio
async def test_tcp_options_edit_revalidates_serial_and_updates_same_entry():
    entry = SimpleNamespace(
        entry_id="stable-tcp-entry",
        unique_id=LOGGER_SN,
        data={
            CONF_TRANSPORT: TRANSPORT_TCP,
            CONF_HOST: "old.local",
            CONF_PORT: DEFAULT_PORT,
            CONF_UNIT: DEFAULT_UNIT,
            CONF_LOGGER_SN: LOGGER_SN,
            CONF_INVERTER_SN: INVERTER_SN,
            CONF_MAC: "68:79:c4:aa:6b:2e",
        },
        options={"read_only": True},
        pref_disable_new_entities=False,
    )
    reloads = []

    class ConfigEntries:
        def async_update_entry(self, target, *, data=None, options=None):
            if data is not None:
                target.data = data
            if options is not None:
                target.options = options

        def async_schedule_reload(self, entry_id):
            reloads.append(entry_id)

    flow = DeyeBleOptionsFlowHandler()
    flow.__dict__["_config_entry"] = entry
    async def async_add_executor_job(func, *args):
        return await asyncio.to_thread(func, *args)

    flow.hass = SimpleNamespace(
        config_entries=ConfigEntries(),
        async_add_executor_job=async_add_executor_job,
    )
    flow.async_create_entry = lambda data=None: {"type": "create_entry", "data": data}
    initial = await flow.async_step_init()
    pending = await flow.async_step_init({
        CONF_TRANSPORT: TRANSPORT_TCP,
        CONF_READ_ONLY: False,
        CONF_SCAN_INTERVAL: 45,
        CONF_SLOW_INTERVAL: 360,
        CONF_REASSERT: True,
        CONF_PROFILE: register_models.PROFILE_THREE_PHASE,
    })
    server, port = await _tcp_server()
    async with server:
        result = await flow.async_step_tcp({
            CONF_HOST: "127.0.0.1",
            CONF_PORT: port,
            CONF_UNIT: DEFAULT_UNIT,
        })

    assert initial["step_id"] == "init"
    assert pending["step_id"] == "tcp"
    assert pending["data_schema"]({}) == {
        CONF_HOST: "old.local",
        CONF_PORT: DEFAULT_PORT,
        CONF_UNIT: DEFAULT_UNIT,
    }
    assert result["type"] == "create_entry"
    assert entry.data[CONF_HOST] == "127.0.0.1"
    assert entry.data[CONF_PORT] == port
    assert entry.data[CONF_MAC] == "68:79:c4:aa:6b:2e"
    assert entry.data[CONF_TRANSPORT] == TRANSPORT_TCP
    assert entry.data[CONF_LOGGER_SN] == LOGGER_SN
    assert entry.data[CONF_INVERTER_SN] == INVERTER_SN
    assert result["data"] == {
        CONF_READ_ONLY: False,
        CONF_SCAN_INTERVAL: 45,
        CONF_SLOW_INTERVAL: 360,
        CONF_REASSERT: True,
    }
    assert reloads == ["stable-tcp-entry"]

    server, bad_port = await _tcp_server(serial="ABCDEFGHIJ")
    async with server:
        failed = await flow.async_step_tcp({
            CONF_HOST: "127.0.0.1",
            CONF_PORT: bad_port,
            CONF_UNIT: DEFAULT_UNIT,
        })

    assert failed["type"].value == "form"
    assert failed["errors"] == {"base": "wrong_inverter"}
    assert entry.entry_id == "stable-tcp-entry"
    assert entry.unique_id == LOGGER_SN
    assert entry.data[CONF_HOST] == "127.0.0.1"
    assert reloads == ["stable-tcp-entry"]


@pytest.mark.asyncio
async def test_ble_discovery_of_a_logger_already_on_wifi_aborts():
    """BLE entries are keyed by BLE MAC, so unique_id alone misses this."""
    wifi_entry = SimpleNamespace(data={
        CONF_TRANSPORT: TRANSPORT_TCP, CONF_LOGGER_SN: LOGGER_SN,
    })
    flow = _flow([wifi_entry])
    flow.async_abort = lambda **kwargs: {"type": "abort", **kwargs}
    flow.context = {}

    result = await flow.async_step_bluetooth(SimpleNamespace(
        address="aa:bb:cc:dd:ee:ff", name=LOGGER_SN,
    ))

    assert result == {"type": "abort", "reason": "already_configured"}


@pytest.mark.parametrize(
    "existing",
    [
        {CONF_HOST: "127.0.0.1"},          # host typed without a learned MAC
        {CONF_INVERTER_SN: INVERTER_SN},   # same inverter, e.g. a BLE entry
    ],
)
@pytest.mark.asyncio
async def test_dhcp_does_not_offer_an_already_configured_logger(existing, monkeypatch):
    server, port = await _tcp_server()
    entry = SimpleNamespace(entry_id="known", data={CONF_LOGGER_SN: LOGGER_SN, **existing})
    flow = _flow([entry])
    flow.async_abort = lambda **kwargs: {"type": "abort", **kwargs}
    flow.context = {}
    original_validate = config_flow_module.async_validate_tcp_inverter

    async def validate(host, _port, unit, *args, **kwargs):
        return await original_validate(host, port, unit, *args, **kwargs)

    monkeypatch.setattr(config_flow_module, "async_validate_tcp_inverter", validate)
    async with server:
        result = await flow.async_step_dhcp(SimpleNamespace(
            macaddress="68:79:c4:aa:6b:2e", ip="127.0.0.1",
        ))

    assert result == {"type": "abort", "reason": "already_configured"}
