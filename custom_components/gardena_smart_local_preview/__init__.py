# SPDX-FileCopyrightText: 2026 GARDENA GmbH
#
# SPDX-License-Identifier: Apache-2.0

import logging
from types import MappingProxyType

import aiohttp
import homeassistant.helpers.config_validation as cv
import voluptuous as vol
from gardena_smart_local_api.client import AuthenticationError
from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    SOURCE_IMPORT,
    ConfigEntry,
    ConfigEntryChange,
    ConfigSubentry,
)
from homeassistant.const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PORT,
    EVENT_HOMEASSISTANT_STOP,
    Platform,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from . import config_flow as config_flow
from .const import CONF_FINGERPRINT, DEFAULT_PORT, DOMAIN
from .coordinator import GardenaSmartLocalCoordinator

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.LAWN_MOWER,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.UPDATE,
    Platform.VALVE,
]
_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: vol.Schema(
            {
                vol.Required(CONF_HOST): cv.string,
                vol.Optional(CONF_PORT, default=DEFAULT_PORT): cv.port,
                vol.Optional(CONF_PASSWORD, default=""): cv.string,
            }
        )
    },
    extra=vol.ALLOW_EXTRA,
)


async def _async_exclude_and_report_failure(
    hass: HomeAssistant, coordinator: GardenaSmartLocalCoordinator, device_id: str
) -> None:
    """Exclude a device the user removed from Home Assistant.

    Home Assistant has already deleted the subentry by the time this runs, so
    a failed exclusion cannot block that removal. Warn the user instead: the
    device may still be paired on the gateway even though it is gone from HA.
    """
    if await coordinator.async_exclude_device(device_id):
        # A still-paired device comes back after a failed exclusion; removing
        # it again successfully resolves the earlier warning.
        ir.async_delete_issue(hass, DOMAIN, f"exclude_failed_{device_id}")
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"exclude_failed_{device_id}",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="exclude_failed",
        translation_placeholders={"device_id": device_id},
    )


async def _async_migrate_unique_id(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Move an entry that is still identified by its host to the gateway name.

    Entries created before the certificate carried the gateway name, or against
    firmware that did not have it yet, use the host as unique_id. Once the
    gateway reports its name, such an entry would no longer match its own
    discovery and could be added a second time.
    """
    certificate = await config_flow.async_read_certificate(
        entry.data[CONF_HOST], entry.data[CONF_PORT]
    )
    if certificate is None or certificate.hostname is None:
        return
    hostname = certificate.hostname
    if hostname == entry.unique_id:
        return

    issue_id = f"duplicate_gateway_{entry.entry_id}"
    for other in hass.config_entries.async_entries(DOMAIN):
        if other.entry_id != entry.entry_id and other.unique_id == hostname:
            ir.async_create_issue(
                hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="duplicate_gateway",
                translation_placeholders={"hostname": hostname},
            )
            return

    ir.async_delete_issue(hass, DOMAIN, issue_id)
    _LOGGER.info("Changing unique_id %s to %s", entry.unique_id, hostname)
    hass.config_entries.async_update_entry(entry, unique_id=hostname)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    if DOMAIN not in config:
        return True

    conf = config[DOMAIN]
    hass.async_create_task(
        hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_IMPORT},
            data={
                CONF_HOST: conf[CONF_HOST],
                CONF_PORT: conf[CONF_PORT],
                CONF_PASSWORD: conf[CONF_PASSWORD],
            },
        )
    )
    return True


async def _async_pin_certificate(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Trust the current certificate of a gateway set up before pinning.

    Entries created before the integration pinned the certificate, and entries
    imported from YAML, have no fingerprint yet.
    """
    if CONF_FINGERPRINT in entry.data:
        return
    certificate = await config_flow.async_read_certificate(
        entry.data[CONF_HOST], entry.data[CONF_PORT]
    )
    if certificate is None:
        raise ConfigEntryNotReady(
            f"Could not read the certificate of the GARDENA smart Gateway at "
            f"{entry.data[CONF_HOST]}:{entry.data[CONF_PORT]}"
        )
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_FINGERPRINT: certificate.fingerprint}
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    await _async_pin_certificate(hass, entry)
    coordinator = GardenaSmartLocalCoordinator(
        hass,
        entry,
        host=entry.data[CONF_HOST],
        port=entry.data[CONF_PORT],
        password=entry.data[CONF_PASSWORD],
        fingerprint=entry.data[CONF_FINGERPRINT],
    )
    try:
        await coordinator.async_connect()
    except Exception as err:
        await coordinator.async_disconnect()
        if isinstance(err, AuthenticationError):
            raise ConfigEntryAuthFailed(
                "The GARDENA smart Gateway rejected the configured password"
            ) from err
        if isinstance(err, aiohttp.ServerFingerprintMismatch):
            raise ConfigEntryError(
                "The certificate of the GARDENA smart Gateway changed. Reconfigure "
                "the integration to trust the new certificate"
            ) from err
        raise ConfigEntryNotReady(
            f"Could not connect to GARDENA smart Gateway at {coordinator.uri}"
        ) from err
    entry.runtime_data = coordinator

    await _async_migrate_unique_id(hass, entry)

    async def _stop(_event: object) -> None:
        await coordinator.async_disconnect()

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _stop))

    @callback
    def _ensure_device_subentries() -> None:
        if not coordinator.data:
            return
        device_ids_with_subentry = set()
        for subentry in entry.subentries.values():
            if "device_id" in subentry.data:
                device_ids_with_subentry.add(subentry.data["device_id"])
        for device in coordinator.data.values():
            if device.id not in device_ids_with_subentry:
                subentry = ConfigSubentry(
                    data=MappingProxyType({"device_id": device.id}),
                    subentry_type="device",
                    title=f"{device.model_definition.name} {device.serial_number}",
                    unique_id=device.id,
                )
                hass.config_entries.async_add_subentry(entry, subentry)
                _LOGGER.info("Created subentry for device %s", device.id)

    # Register before platform listeners, and run once immediately, so
    # subentries exist for already-discovered devices before platforms
    # look them up during their own setup.
    entry.async_on_unload(coordinator.async_add_listener(_ensure_device_subentries))
    _ensure_device_subentries()

    known_subentries: dict[str, str] = {
        sid: se.data["device_id"]
        for sid, se in entry.subentries.items()
        if "device_id" in se.data
    }

    @callback
    def _on_entry_updated(
        change_type: ConfigEntryChange, changed_entry: ConfigEntry
    ) -> None:
        if (
            change_type != ConfigEntryChange.UPDATED
            or changed_entry.entry_id != entry.entry_id
        ):
            return
        current_ids = set(entry.subentries.keys())
        for subentry_id, device_id in list(known_subentries.items()):
            if subentry_id not in current_ids:
                del known_subentries[subentry_id]
                hass.async_create_background_task(
                    _async_exclude_and_report_failure(hass, coordinator, device_id),
                    f"gardena_exclude_{device_id}",
                )
        for sid, se in entry.subentries.items():
            if sid not in known_subentries and "device_id" in se.data:
                known_subentries[sid] = se.data["device_id"]

    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_CONFIG_ENTRY_CHANGED, _on_entry_updated)
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    coordinator: GardenaSmartLocalCoordinator = entry.runtime_data
    await coordinator.async_disconnect()
    return True
