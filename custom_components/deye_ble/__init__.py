"""Deye Local (Bluetooth / WiFi) integration.

HA imports are deferred to function bodies so that the package can be imported
without homeassistant installed (unit tests for protocol/registers/coordinator).
"""
from __future__ import annotations

import logging

from .const import (
    BLE_ONLY_OPTIONS,
    CONF_ADDRESS,
    CONF_HOST,
    CONF_LOGGER_SN,
    CONF_MAC,
    CONF_PORT,
    CONF_PROFILE,
    CONF_UNIT,
    DEFAULT_PORT,
    DEFAULT_UNIT,
    DOMAIN,
    TRANSPORT_BLE,
)
from .helpers import entry_transport, is_tcp_entry

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[str] = [
    "binary_sensor", "button", "sensor", "number", "select", "switch", "time",
]


def register_sync_clock_service(hass, coordinator) -> None:
    """Register the clock service for one config entry."""
    async def _sync_clock_service(call):
        """Set the inverter RTC to HA's local time (see coordinator.async_sync_clock)."""
        # min_drift is optional and absent by default, so a human calling this
        # service always gets a sync. Only the automation passes a threshold.
        raw = call.data.get("min_drift")
        await coordinator.async_sync_clock_and_refresh(
            min_drift=None if raw is None else int(raw)
        )

    hass.services.async_register(DOMAIN, "sync_clock", _sync_clock_service)


def _build_transport_factory(hass, entry, console_uuids):
    """Build the transport factory, coordinator label, and persistence policy."""
    if is_tcp_entry(entry):
        host = entry.data[CONF_HOST]
        port = entry.data.get(CONF_PORT, DEFAULT_PORT)
        unit = entry.data.get(CONF_UNIT, DEFAULT_UNIT)

        def _make_tcp_transport():
            from .tcp_transport import DeyeTcpTransport

            return DeyeTcpTransport(host, port=port, unit=unit)

        return f"{host}:{port}", _make_tcp_transport, True

    if entry_transport(entry) != TRANSPORT_BLE:
        raise ValueError(f"unsupported Deye transport: {entry_transport(entry)}")

    address = entry.data[CONF_ADDRESS]

    def _make_ble_transport():
        from homeassistant.components.bluetooth import async_ble_device_from_address

        from .transport import DeyeBleTransport
        from .transport_base import DeyeDeviceNotFound

        ble_device = async_ble_device_from_address(hass, address, connectable=True)
        if ble_device is None:
            raise DeyeDeviceNotFound(f"BLE device {address} not found")
        return DeyeBleTransport(ble_device, **console_uuids)

    return address, _make_ble_transport, False


def _remove_ble_only_entities(hass, entry) -> None:
    """Drop the BLE link-option entities a WiFi entry no longer provides."""
    if not is_tcp_entry(entry):
        return
    from homeassistant.helpers import entity_registry as er

    registry = er.async_get(hass)
    sn = entry.data[CONF_LOGGER_SN]
    for platform in ("number", "select"):
        for option in BLE_ONLY_OPTIONS:
            if entity_id := registry.async_get_entity_id(platform, DOMAIN, f"{sn}_{option}"):
                registry.async_remove(entity_id)


def _register_network_mac(hass, entry) -> None:
    """Attach a TCP logger's learned STA MAC to its existing HA device."""
    if not is_tcp_entry(entry):
        return
    if not (mac := entry.data.get(CONF_MAC)):
        return
    from homeassistant.helpers import device_registry as dr

    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.data[CONF_LOGGER_SN])},
        connections={(dr.CONNECTION_NETWORK_MAC, mac)},
    )


async def _learn_network_mac(hass, entry) -> None:
    """Learn and persist a missing TCP logger MAC after its first poll."""
    if not is_tcp_entry(entry):
        return
    if CONF_MAC in entry.data:
        return

    from .wifi_config_flow import lookup_mac

    if mac := await lookup_mac(hass, entry.data[CONF_HOST]):
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_MAC: mac}
        )


async def async_setup_entry(hass, entry) -> bool:
    """Set up Deye BLE from a config entry."""
    from homeassistant.config_entries import ConfigEntry  # noqa: F811

    console_uuids: dict[str, str] = {}
    address, _make_transport, persistent_transport = _build_transport_factory(
        hass, entry, console_uuids
    )
    logger_sn = entry.data[CONF_LOGGER_SN]

    transport_type = entry_transport(entry)
    _LOGGER.info("Setting up Deye %s for %s (%s)", transport_type.upper(), logger_sn, address)

    from homeassistant.exceptions import ConfigEntryNotReady

    from .coordinator import DeyeBleCoordinator
    from .helpers import migrate_options

    if (migrated := migrate_options(entry.options)) is not None:
        hass.config_entries.async_update_entry(entry, options=migrated)

    from . import models as r

    coordinator = DeyeBleCoordinator(
        hass, address=address, transport_factory=_make_transport,
        profile=entry.data.get(CONF_PROFILE, r.PROFILE_THREE_PHASE),
        console_uuids=console_uuids,
        persistent_transport=persistent_transport,
    )
    await coordinator.async_apply_options(entry.options)

    # The register map is detected ONCE and cached in entry.data; re-adding the
    # device re-detects. Entries from before profiles existed detect here.
    if CONF_PROFILE not in entry.data:
        try:
            profile = await coordinator.async_detect_profile()
        except Exception as exc:  # noqa: BLE001 — HA retries setup later
            raise ConfigEntryNotReady(f"could not read the inverter type: {exc}") from exc
        _LOGGER.info("Detected %s register map for %s", profile, logger_sn)
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_PROFILE: profile}
        )

    await coordinator.async_config_entry_first_refresh()

    await _learn_network_mac(hass, entry)

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    _register_network_mac(hass, entry)
    _remove_ble_only_entities(hass, entry)

    async def _on_options_update(hass, entry):
        await coordinator.async_apply_options(entry.options)
        coordinator.async_update_listeners()  # option entities reflect the change

    entry.async_on_unload(entry.add_update_listener(_on_options_update))

    async def _dump_registers_service(call):
        """Diagnostic: sweep registers to /config/deye_register_dump.txt."""
        start = int(call.data.get("start", 0x0000))
        end = int(call.data.get("end", 0x0300))
        block = int(call.data.get("block", 16))
        text = await coordinator.async_dump_registers(start, end, block)
        path = hass.config.path("deye_register_dump.txt")
        await hass.async_add_executor_job(
            lambda: open(path, "w", encoding="utf-8").write(text)
        )
        _LOGGER.warning("Register dump written to %s (%d lines)", path, text.count("\n") + 1)

    hass.services.async_register(DOMAIN, "dump_registers", _dump_registers_service)

    register_sync_clock_service(hass, coordinator)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass, entry) -> bool:
    """Unload Deye BLE config entry."""
    if unload_ok := await hass.config_entries.async_unload_platforms(
        entry, PLATFORMS
    ):
        coordinator = hass.data[DOMAIN].pop(entry.entry_id, None)
        if coordinator is not None:
            await coordinator.async_close()  # release any held transport session
    return unload_ok
