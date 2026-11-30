"""WiFi setup validation for the Deye config flow."""
from __future__ import annotations

import voluptuous as vol

from . import codec
from .const import (
    CONF_HOST,
    CONF_LOGGER_SN,
    CONF_PORT,
    CONF_TRANSPORT,
    CONF_UNIT,
    DEFAULT_PORT,
    DEFAULT_UNIT,
    DOMAIN,
    TRANSPORT_TCP,
)
from .helpers import validate_logger_sn
from .tcp_transport import DeyeTcpTransport
from .transport_base import DeyeTransportError


async def async_step_wifi(flow, user_input, int_range):
    """Validate a WiFi logger and create its entry when its serial matches."""
    errors: dict[str, str] = {}
    if user_input is not None:
        host = user_input[CONF_HOST].strip()
        port = user_input[CONF_PORT]
        unit = user_input[CONF_UNIT]
        try:
            requested_sn = validate_logger_sn(user_input[CONF_LOGGER_SN])
        except ValueError:
            requested_sn = None

        if not host:
            errors[CONF_HOST] = "invalid_host"
        else:
            transport = DeyeTcpTransport(host, port=port, unit=unit)
            try:
                await transport.connect()
            except DeyeTransportError:
                errors["base"] = "cannot_connect"
            else:
                try:
                    words = await transport.read(3, 5)
                except DeyeTransportError:
                    errors["base"] = "no_modbus_reply"
                finally:
                    await transport.disconnect()

            if not errors:
                logger_sn = None
                try:
                    logger_sn = validate_logger_sn(codec.serial({3: words}, 3) or "")
                except ValueError:
                    errors["base"] = "invalid_sn"
                else:
                    if requested_sn != logger_sn:
                        errors["base"] = "invalid_sn"
                        logger_sn = None

                if logger_sn is not None and not errors:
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
