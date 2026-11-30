"""Config flow for Deye BLE integration.

BLE discovery via service UUID 00000922-..., plus a manual confirmation
step where the user enters the logger serial number.  unique_id = logger SN.
"""
from __future__ import annotations

import logging

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.components.bluetooth import (
    BluetoothServiceInfo,
    async_discovered_service_info,
)
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
)

from .const import (
    CONF_ADDRESS,
    CONF_CLOUD_SYNC_INTERVAL,
    CONF_CLOUD_WINDOW,
    CONF_CONNECTION_MODE,
    CONF_LIVE_INTERVAL,
    CONF_LOGGER_SN,
    CONF_PROFILE,
    CONF_READ_ONLY,
    CONF_REASSERT,
    CONF_SCAN_INTERVAL,
    CONF_SLOW_INTERVAL,
    CONF_TRANSPORT,
    CONNECTION_MODE_LABELS,
    DEFAULT_CLOUD_SYNC_INTERVAL,
    DEFAULT_CLOUD_WINDOW,
    DEFAULT_CONNECTION_MODE,
    DEFAULT_LIVE_INTERVAL,
    DEFAULT_READ_ONLY,
    DEFAULT_REASSERT,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_SLOW_INTERVAL,
    PROFILE_AUTO,
    DOMAIN,
    TRANSPORT_BLE,
    TRANSPORT_TCP,
    MAX_CLOUD_SYNC_INTERVAL,
    MAX_CLOUD_WINDOW,
    MAX_LIVE_INTERVAL,
    MAX_SCAN_INTERVAL,
    MAX_SLOW_INTERVAL,
    MIN_CLOUD_SYNC_INTERVAL,
    MIN_CLOUD_WINDOW,
    MIN_LIVE_INTERVAL,
    MIN_SCAN_INTERVAL,
    MIN_SLOW_INTERVAL,
)
from . import models as r
from .helpers import apply_profile_choice, validate_logger_sn
from .wifi_config_flow import async_step_tcp_options, async_step_wifi

_LOGGER = logging.getLogger(__name__)

# Bluetooth service UUID for Deye loggers.
# The BLE device name is typically the logger serial number.
SERVICE_UUID = "00000922-0000-1000-8000-00805f9b34fb"


def _deye_devices(hass):
    """Discovered BLE devices advertising the Deye logger service UUID.

    ``async_discovered_service_info``'s second positional arg is ``connectable``
    (a bool), NOT a service-UUID filter — so we filter on service_uuids here.
    """
    return [
        info
        for info in async_discovered_service_info(hass)
        if SERVICE_UUID in info.service_uuids
    ]


class DeyeBleConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Deye BLE."""

    VERSION = 1

    @staticmethod
    def async_get_options_flow(config_entry):
        return DeyeBleOptionsFlowHandler()

    def __init__(self) -> None:
        self._discovered_address: str | None = None
        self._discovered_name: str | None = None

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfo
    ) -> ConfigFlowResult:
        """Handle Bluetooth discovery."""
        _LOGGER.debug("BLE discovery: %s", discovery_info.name)
        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()

        self._discovered_address = discovery_info.address
        self._discovered_name = discovery_info.name
        self.context["title_placeholders"] = {"name": discovery_info.name}

        return await self._finish_or_confirm()

    async def async_step_user(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        """Choose Bluetooth or WiFi setup."""
        return self.async_show_menu(
            step_id="user", menu_options=["bluetooth_pick", "wifi"]
        )

    async def async_step_bluetooth_pick(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        """Handle manual Bluetooth device selection."""
        if user_input is not None:
            # User selected a discovered device
            address = user_input[CONF_ADDRESS]
            for info in _deye_devices(self.hass):
                if info.address == address:
                    # The BLE MAC is the stable per-device identity for the
                    # config entry (HA Bluetooth convention). The logger SN is
                    # captured separately and drives the P4 entity unique_ids
                    # (<sn>_<key>) for drop-in parity with the cloud bridge.
                    await self.async_set_unique_id(address)
                    self._abort_if_unique_id_configured()
                    self._discovered_address = address
                    self._discovered_name = info.name
                    return await self._finish_or_confirm()

        # Build list of discovered BLE devices matching our service UUID.
        discovered = _deye_devices(self.hass)
        if not discovered:
            return self.async_abort(reason="no_devices_found")

        addresses = sorted({d.address for d in discovered})
        schema = vol.Schema({
            vol.Required(CONF_ADDRESS): vol.In(
                {a: format_mac(a) for a in addresses}
            ),
        })
        return self.async_show_form(
            step_id="bluetooth_pick",
            data_schema=schema,
        )

    async def async_step_wifi(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        """Configure a logger over Modbus TCP after verifying its serial."""
        return await async_step_wifi(self, user_input, _int_range)

    def _create_entry(self, sn: str) -> ConfigFlowResult:
        return self.async_create_entry(
            title=self._discovered_name or sn,
            data={
                CONF_ADDRESS: self._discovered_address,
                CONF_LOGGER_SN: sn,
            },
        )

    async def _finish_or_confirm(self) -> ConfigFlowResult:
        """Skip the SN step when the advertised name is already a valid serial.

        Deye loggers advertise their serial as the BLE name, so in the normal
        case the user has nothing to type. Fall back to the confirm form only
        when the advert name isn't a usable SN.
        """
        try:
            sn = validate_logger_sn(self._discovered_name or "")
        except ValueError:
            return await self.async_step_confirm()
        return self._create_entry(sn)

    async def async_step_confirm(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        """Confirm / enter logger serial number."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                sn = validate_logger_sn(user_input[CONF_LOGGER_SN])
            except ValueError as exc:
                errors[CONF_LOGGER_SN] = str(exc)
            else:
                return self._create_entry(sn)

        schema = vol.Schema({
            vol.Required(
                CONF_LOGGER_SN,
                default=self._discovered_name or "",
            ): str,
        })
        return self.async_show_form(
            step_id="confirm",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "name": self._discovered_name or "Unknown",
            },
        )


def _int_range(lo: int, hi: int):
    return vol.All(vol.Coerce(int), vol.Range(min=lo, max=hi))


class DeyeBleOptionsFlowHandler(config_entries.OptionsFlow):
    """Options: read-only lock, connection mode, poll tiers, reassert, profile.

    The same options back the CONFIG entities (switch/select/number), so the
    form and the dashboard always agree.
    """

    def __init__(self) -> None:
        self._pending_options: dict | None = None

    async def async_step_tcp(self, user_input: dict | None = None) -> ConfigFlowResult:
        """Configure or update Modbus TCP on the existing entry."""
        return await async_step_tcp_options(self, user_input, _int_range)

    async def async_step_init(self, user_input: dict | None = None) -> ConfigFlowResult:
        entry = self.config_entry
        current_transport = entry.data.get(CONF_TRANSPORT, TRANSPORT_BLE)

        if user_input is not None:
            transport = user_input.pop(CONF_TRANSPORT, current_transport)
            if transport == TRANSPORT_TCP:
                self._pending_options = user_input
                return await self.async_step_tcp()

            # The profile lives in entry.data (it picks the register map), not options.
            choice = user_input.pop(CONF_PROFILE)
            if (new_data := apply_profile_choice(entry.data, choice)) is not None:
                self.hass.config_entries.async_update_entry(entry, data=new_data)
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
            return self.async_create_entry(data={**entry.options, **user_input})

        current = entry.options

        def opt(key, default):
            return vol.Required(key, default=current.get(key, default))

        tcp = current_transport == TRANSPORT_TCP
        schema = vol.Schema({
            opt(CONF_TRANSPORT, current_transport): SelectSelector(
                SelectSelectorConfig(options=[
                    SelectOptionDict(value=TRANSPORT_TCP, label="WiFi (Modbus TCP)")
                ] if tcp else [
                    SelectOptionDict(value=TRANSPORT_BLE, label="Bluetooth (BLE)"),
                    SelectOptionDict(value=TRANSPORT_TCP, label="WiFi (Modbus TCP)"),
                ])
            ),
            opt(CONF_READ_ONLY, DEFAULT_READ_ONLY): bool,
            **({
                opt(CONF_CONNECTION_MODE, DEFAULT_CONNECTION_MODE): SelectSelector(
                    SelectSelectorConfig(options=[
                        SelectOptionDict(value=mode, label=label)
                        for mode, label in CONNECTION_MODE_LABELS.items()
                    ])
                ),
                opt(CONF_LIVE_INTERVAL, DEFAULT_LIVE_INTERVAL): _int_range(
                    MIN_LIVE_INTERVAL, MAX_LIVE_INTERVAL
                ),
                opt(CONF_CLOUD_SYNC_INTERVAL, DEFAULT_CLOUD_SYNC_INTERVAL): _int_range(
                    MIN_CLOUD_SYNC_INTERVAL, MAX_CLOUD_SYNC_INTERVAL
                ),
                opt(CONF_CLOUD_WINDOW, DEFAULT_CLOUD_WINDOW): _int_range(
                    MIN_CLOUD_WINDOW, MAX_CLOUD_WINDOW
                ),
            } if not tcp else {}),
            opt(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL): _int_range(
                MIN_SCAN_INTERVAL, MAX_SCAN_INTERVAL
            ),
            opt(CONF_SLOW_INTERVAL, DEFAULT_SLOW_INTERVAL): _int_range(
                MIN_SLOW_INTERVAL, MAX_SLOW_INTERVAL
            ),
            opt(CONF_REASSERT, DEFAULT_REASSERT): bool,
            vol.Required(
                CONF_PROFILE, default=entry.data.get(CONF_PROFILE, PROFILE_AUTO)
            ): SelectSelector(SelectSelectorConfig(options=[
                SelectOptionDict(value=PROFILE_AUTO, label="Auto-detect"),
                *(
                    SelectOptionDict(value=model_id, label=name)
                    for model_id, name in r.choices()
                ),
            ])),
        })
        return self.async_show_form(step_id="init", data_schema=schema)
