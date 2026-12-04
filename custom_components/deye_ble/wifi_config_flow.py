"""WiFi setup validation for the Deye config flow."""
from __future__ import annotations

from pathlib import Path

import voluptuous as vol
from homeassistant.helpers.device_registry import format_mac

from . import codec
from .const import (
    CONF_ADDRESS,
    CONF_HOST,
    CONF_INVERTER_SN,
    CONF_LOGGER_SN,
    CONF_MAC,
    CONF_PORT,
    CONF_PROFILE,
    CONF_TRANSPORT,
    CONF_UNIT,
    DEFAULT_PORT,
    DEFAULT_UNIT,
    DOMAIN,
    PROFILE_AUTO,
    TRANSPORT_TCP,
)
from .helpers import (
    apply_profile_choice,
    int_range,
    parse_proc_arp,
    validate_logger_sn,
)
from .tcp_transport import DeyeTcpTransport
from .transport_base import DeyeTransportError


class TcpConfigError(Exception):
    """A user-facing TCP validation failure."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


async def lookup_mac(hass, ip: str) -> str | None:
    """Best-effort lookup of an IPv4 address in Home Assistant's ARP table."""
    try:
        text = await hass.async_add_executor_job(
            lambda: Path("/proc/net/arp").read_text(encoding="utf-8")
        )
    except OSError:
        return None
    if (mac := parse_proc_arp(text, ip)) is None:
        return None
    try:
        return format_mac(mac)
    except ValueError:
        return None


async def async_validate_tcp_inverter(
    host: str,
    port: int,
    unit: int,
    expected_inverter_sn: str | None = None,
    timeout: float | None = None,
) -> str:
    """Read a valid inverter serial and optionally match a known inverter."""
    host = host.strip()
    if not host:
        raise TcpConfigError("invalid_host")

    transport_args = {"port": port, "unit": unit}
    if timeout is not None:
        transport_args["timeout"] = timeout
    transport = DeyeTcpTransport(host, **transport_args)
    try:
        await transport.connect()
    except DeyeTransportError as exc:
        raise TcpConfigError("cannot_connect") from exc

    try:
        words = await transport.read(3, 5)
    except DeyeTransportError as exc:
        raise TcpConfigError("no_modbus_reply") from exc
    finally:
        await transport.disconnect()

    try:
        inverter_sn = validate_logger_sn(codec.serial({3: words}, 3) or "")
        if (
            expected_inverter_sn is not None
            and inverter_sn != validate_logger_sn(expected_inverter_sn)
        ):
            raise TcpConfigError("wrong_inverter")
    except ValueError as exc:
        raise TcpConfigError("invalid_sn") from exc
    return inverter_sn


def logger_sn_configured(hass, logger_sn: str) -> bool:
    """True when any entry (BLE or TCP) already owns this logger serial.

    BLE entries are keyed by the BLE MAC and TCP entries by the logger SN, so
    unique_id alone cannot catch the same logger added over the other path.
    """
    return any(
        entry.data.get(CONF_LOGGER_SN) == logger_sn
        for entry in hass.config_entries.async_entries(DOMAIN)
    )


def entry_inverter_sn(hass, entry) -> str | None:
    """The inverter serial an entry is known to talk to, if any."""
    if stored := entry.data.get(CONF_INVERTER_SN):
        return stored
    coordinator = getattr(hass, "data", {}).get(DOMAIN, {}).get(entry.entry_id)
    return (getattr(coordinator, "data", None) or {}).get("inverter_serial")


async def async_create_tcp_entry(
    flow, logger_sn: str, host: str, port: int, unit: int, inverter_sn: str, mac: str | None = None
):
    """Create a TCP entry after checking its logger identity is unused."""
    if logger_sn_configured(flow.hass, logger_sn):
        return flow.async_abort(reason="already_configured")
    await flow.async_set_unique_id(logger_sn)
    flow._abort_if_unique_id_configured()
    data = {
        CONF_TRANSPORT: TRANSPORT_TCP,
        CONF_HOST: host,
        CONF_PORT: port,
        CONF_UNIT: unit,
        CONF_LOGGER_SN: logger_sn,
        CONF_INVERTER_SN: inverter_sn,
    }
    if mac is not None:
        data[CONF_MAC] = mac
    return flow.async_create_entry(title=logger_sn, data=data)


async def async_step_wifi(flow, user_input):
    """Create a WiFi entry after validating its ID and inverter reply."""
    errors: dict[str, str] = {}
    if user_input is not None:
        host = user_input[CONF_HOST].strip()
        port = user_input[CONF_PORT]
        unit = user_input[CONF_UNIT]
        try:
            logger_sn = validate_logger_sn(user_input[CONF_LOGGER_SN])
        except ValueError:
            errors[CONF_LOGGER_SN] = "invalid_logger_sn"
        else:
            try:
                inverter_sn = await async_validate_tcp_inverter(host, port, unit)
            except TcpConfigError as exc:
                errors[CONF_HOST if exc.code == "invalid_host" else "base"] = exc.code
            else:
                mac = await lookup_mac(flow.hass, host)
                return await async_create_tcp_entry(
                    flow, logger_sn, host, port, unit, inverter_sn, mac
                )

    schema = vol.Schema({
        vol.Required(CONF_HOST): str,
        vol.Required(CONF_PORT, default=DEFAULT_PORT): int_range(1, 65535),
        vol.Required(CONF_UNIT, default=DEFAULT_UNIT): int_range(1, 247),
        vol.Required(CONF_LOGGER_SN): str,
    })
    return flow.async_show_form(step_id="wifi", data_schema=schema, errors=errors)


async def async_step_tcp_options(flow, user_input):
    """Edit TCP connection data on the existing config entry."""
    entry = flow.config_entry
    errors: dict[str, str] = {}
    if user_input is not None:
        host = user_input[CONF_HOST].strip()
        expected_inverter_sn = entry_inverter_sn(flow.hass, entry)
        # The logger takes one Modbus TCP client: free our own held link
        # before probing, or the probe is refused. The entry reloads after.
        if coordinator := getattr(flow.hass, "data", {}).get(DOMAIN, {}).get(entry.entry_id):
            await coordinator.async_release_link()
        try:
            inverter_sn = await async_validate_tcp_inverter(
                host,
                user_input[CONF_PORT],
                user_input[CONF_UNIT],
                expected_inverter_sn,
            )
        except TcpConfigError as exc:
            errors[CONF_HOST if exc.code == "invalid_host" else "base"] = exc.code
        else:
            mac = await lookup_mac(flow.hass, host)
            new_data = {
                key: value for key, value in entry.data.items()
                if key != CONF_ADDRESS
            }
            new_data.update({
                CONF_TRANSPORT: TRANSPORT_TCP,
                CONF_HOST: host,
                CONF_PORT: user_input[CONF_PORT],
                CONF_UNIT: user_input[CONF_UNIT],
                CONF_LOGGER_SN: entry.data[CONF_LOGGER_SN],
                CONF_INVERTER_SN: inverter_sn,
            })
            if mac is not None:
                new_data[CONF_MAC] = mac

            pending_options = getattr(flow, "_pending_options", None)
            options = dict(entry.options)
            if pending_options is not None:
                pending_options = dict(pending_options)
                pending_options.pop(CONF_TRANSPORT, None)
                choice = pending_options.pop(
                    CONF_PROFILE, entry.data.get(CONF_PROFILE, PROFILE_AUTO)
                )
                if (profile_data := apply_profile_choice(new_data, choice)) is not None:
                    new_data = profile_data
                options.update(pending_options)

            flow.hass.config_entries.async_update_entry(entry, data=new_data)
            flow.hass.config_entries.async_schedule_reload(entry.entry_id)
            return flow.async_create_entry(data=options)

    host = entry.data.get(CONF_HOST)
    host_field = (
        vol.Required(CONF_HOST)
        if host is None
        else vol.Required(CONF_HOST, default=host)
    )
    schema = vol.Schema({
        host_field: str,
        vol.Required(
            CONF_PORT, default=entry.data.get(CONF_PORT, DEFAULT_PORT)
        ): int_range(1, 65535),
        vol.Required(
            CONF_UNIT, default=entry.data.get(CONF_UNIT, DEFAULT_UNIT)
        ): int_range(1, 247),
    })
    return flow.async_show_form(step_id="tcp", data_schema=schema, errors=errors)
