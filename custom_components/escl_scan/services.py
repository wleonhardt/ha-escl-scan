"""Domain services: escl_scan.start / escl_scan.cancel.

Registered once per hass (not per entry) so automations can call them
without a REST command + long-lived token. The handlers resolve the
coordinator on each call, like the HTTP views do.
"""
from __future__ import annotations

from typing import Any

from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, UnknownUser
import voluptuous as vol

from .const import DOMAIN
from .coordinator import ScanBusyError, ScanCoordinator

SERVICE_START = "start"
SERVICE_CANCEL = "cancel"
SERVICE_SCAN_BACKS = "scan_backs"

ATTR_SOURCE = "source"
ATTR_DPI = "dpi"
ATTR_COLOR = "color"
ATTR_DUPLEX = "duplex"
ATTR_SCAN_ID = "scan_id"
ATTR_REVERSE_BACK_ORDER = "reverse_back_order"

def _dimension(value):
    if type(value) is not int:
        raise vol.Invalid("dimensions must be whole numbers in 1/300 inch units")
    return value


START_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_SOURCE): vol.In(["Platen", "Feeder"]),
        vol.Optional(ATTR_DPI): vol.All(vol.Coerce(int), vol.Range(min=50, max=1200)),
        vol.Optional(ATTR_COLOR): vol.In(["color", "gray"]),
        vol.Optional(ATTR_DUPLEX): bool,
        vol.Optional("page_size"): vol.In(["full", "letter", "a4", "custom"]),
        vol.Optional("width"): vol.All(_dimension, vol.Range(min=1, max=60000)),
        vol.Optional("height"): vol.All(_dimension, vol.Range(min=1, max=60000)),
    }
)
CANCEL_SCHEMA = vol.Schema({vol.Optional(ATTR_SCAN_ID): str})
SCAN_BACKS_SCHEMA = vol.Schema({
    vol.Optional(ATTR_SCAN_ID): str,
    vol.Optional(ATTR_REVERSE_BACK_ORDER): bool,
})


async def _coordinator(hass: HomeAssistant, call: ServiceCall) -> ScanCoordinator:
    """Resolve the scanner. Calls without a user, such as automations, are trusted."""
    from . import _current_coordinator, check_permission  # avoid an import cycle at module load

    coord = _current_coordinator(hass)
    if coord is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="not_configured"
        )
    if call.context.user_id is not None:
        user = await hass.auth.async_get_user(call.context.user_id)
        if user is None:
            raise UnknownUser(context=call.context, permission=POLICY_CONTROL)
        check_permission(hass, user, coord, POLICY_CONTROL)
    return coord


@callback
def async_register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, SERVICE_START):
        return

    async def _start(call: ServiceCall) -> ServiceResponse:
        coord = await _coordinator(hass, call)
        try:
            scan = await coord.start_scan(
                source=call.data.get(ATTR_SOURCE),
                dpi=call.data.get(ATTR_DPI),
                color=call.data.get(ATTR_COLOR),
                duplex=call.data.get(ATTR_DUPLEX),
                page_size=call.data.get("page_size", "full"),
                width=call.data.get("width"), height=call.data.get("height"),
            )
        except ScanBusyError as exc:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="scan_busy"
            ) from exc
        except Exception as exc:
            raise HomeAssistantError(f"scan kickoff failed: {exc}") from exc
        result: dict[str, Any] = scan.to_dict()
        return result if call.return_response else None

    async def _cancel(call: ServiceCall) -> None:
        coord = await _coordinator(hass, call)
        scan_id = call.data.get(ATTR_SCAN_ID)
        scan = coord.get(scan_id) if scan_id else coord.current
        if scan is None or scan.is_terminal():
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="no_active_scan"
            )
        if not await coord.async_cancel(scan.scan_id):
            raise ServiceValidationError("scan is already finishing or terminal")

    async def _scan_backs(call: ServiceCall) -> ServiceResponse:
        coord = await _coordinator(hass, call)
        scan_id = call.data.get(ATTR_SCAN_ID)
        scan = coord.get(scan_id) if scan_id else coord.current
        if scan is None:
            raise ServiceValidationError("no scan is waiting for back sides")
        try:
            resumed = await coord.async_scan_backs(
                scan.scan_id, reverse_back_order=call.data.get(ATTR_REVERSE_BACK_ORDER, False),
            )
        except ValueError as exc:
            raise ServiceValidationError(str(exc)) from exc
        except Exception as exc:
            raise HomeAssistantError("could not check the scanner; try again") from exc
        return resumed.to_dict() if call.return_response else None

    hass.services.async_register(
        DOMAIN, SERVICE_START, _start, schema=START_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(DOMAIN, SERVICE_CANCEL, _cancel, schema=CANCEL_SCHEMA)
    hass.services.async_register(
        DOMAIN, SERVICE_SCAN_BACKS, _scan_backs, schema=SCAN_BACKS_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
