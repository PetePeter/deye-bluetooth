"""WiFi setup validation for the Deye config flow."""
from __future__ import annotations

import voluptuous as vol

from . import codec
from .const import (
    CONF_ADDRESS,
    CONF_HOST,
    CONF_LOGGER_SN,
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
from .helpers import apply_profile_choice, validate_logger_sn
from .tcp_transport import DeyeTcpTransport
from .transport_base import DeyeTransportError


class TcpConfigError(Exception):
    """A user-facing TCP setup validation failure."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


async def async_validate_tcp_logger(
    host: str, port: int, unit: int, expected_sn: str | None = None
) -> str:
    """Read and validate the logger serial over Modbus TCP."""
    host = host.strip()
    if not host:
        raise TcpConfigError("invalid_host")

    transport = DeyeTcpTransport(host, port=port, unit=unit)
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
        logger_sn = validate_logger_sn(codec.serial({3: words}, 3) or "")
        if expected_sn is not None and logger_sn != validate_logger_sn(expected_sn):
            raise ValueError("serial does not match the configured logger")
    except ValueError as exc:
        raise TcpConfigError("invalid_sn") from exc
    return logger_sn


async def async_step_wifi(flow, user_input, int_range):
    """Validate a WiFi logger and create its entry when its serial matches."""
    errors: dict[str, str] = {}
    if user_input is not None:
        host = user_input[CONF_HOST].strip()
        port = user_input[CONF_PORT]
        unit = user_input[CONF_UNIT]
        try:
            logger_sn = await async_validate_tcp_logger(
                host, port, unit, user_input[CONF_LOGGER_SN]
            )
        except TcpConfigError as exc:
            errors[CONF_HOST if exc.code == "invalid_host" else "base"] = exc.code
        else:
            if any(
                entry.data.get(CONF_LOGGER_SN) == logger_sn
                for entry in flow.hass.config_entries.async_entries(DOMAIN)
            ):
                return flow.async_abort(reason="already_configured")
            await flow.async_set_unique_id(logger_sn)
            flow._abort_if_unique_id_configured()
            return flow.async_create_entry(
                title=logger_sn,
                data={
                    CONF_TRANSPORT: TRANSPORT_TCP,
                    CONF_HOST: host,
                    CONF_PORT: port,
                    CONF_UNIT: unit,
                    CONF_LOGGER_SN: logger_sn,
                },
            )

    schema = vol.Schema({
        vol.Required(CONF_HOST): str,
        vol.Required(CONF_PORT, default=DEFAULT_PORT): int_range(1, 65535),
        vol.Required(CONF_UNIT, default=DEFAULT_UNIT): int_range(1, 247),
        vol.Required(CONF_LOGGER_SN): str,
    })
    return flow.async_show_form(step_id="wifi", data_schema=schema, errors=errors)


async def async_step_tcp_options(flow, user_input, int_range):
    """Edit TCP connection data on the existing config entry."""
    entry = flow.config_entry
    errors: dict[str, str] = {}
    if user_input is not None:
        try:
            await async_validate_tcp_logger(
                user_input[CONF_HOST],
                user_input[CONF_PORT],
                user_input[CONF_UNIT],
                entry.data[CONF_LOGGER_SN],
            )
        except TcpConfigError as exc:
            errors[CONF_HOST if exc.code == "invalid_host" else "base"] = exc.code
        else:
            new_data = {
                key: value for key, value in entry.data.items()
                if key != CONF_ADDRESS
            }
            new_data.update({
                CONF_TRANSPORT: TRANSPORT_TCP,
                CONF_HOST: user_input[CONF_HOST].strip(),
                CONF_PORT: user_input[CONF_PORT],
                CONF_UNIT: user_input[CONF_UNIT],
                CONF_LOGGER_SN: entry.data[CONF_LOGGER_SN],
            })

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
