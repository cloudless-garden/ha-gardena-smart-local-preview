# SPDX-FileCopyrightText: 2026 GARDENA GmbH
#
# SPDX-License-Identifier: Apache-2.0

import logging
from types import MappingProxyType

import homeassistant.helpers.config_validation as cv
import voluptuous as vol
from gardena_smart_local_api.client import AuthenticationError
from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    SOURCE_IMPORT,
    ConfigEntry,
    ConfigEntryChange,
    ConfigEntryState,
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
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from . import config_flow as config_flow
from .const import (
    CONF_KNOWN_DEVICES,
    CONF_PENDING_EXCLUSIONS,
    DEFAULT_PORT,
    DOMAIN,
)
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


def _device_ids(entry: ConfigEntry) -> list[str]:
    device_ids = []
    for subentry in entry.subentries.values():
        if "device_id" in subentry.data:
            device_ids.append(subentry.data["device_id"])
    return sorted(device_ids)


@callback
def _async_exclude_devices_removed_since_last_check(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Exclude the devices whose subentry is gone since the last check.

    The devices are stored in the entry, so a subentry deleted while the
    integration is not set up, for example because the entry is disabled,
    is noticed on the next setup.
    """
    known = entry.data.get(CONF_KNOWN_DEVICES, [])
    current = _device_ids(entry)
    if known == current:
        return
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_KNOWN_DEVICES: current}
    )
    for device_id in known:
        if device_id not in current:
            _async_exclude_removed_device(hass, entry, device_id)


@callback
def _async_exclude_removed_device(
    hass: HomeAssistant, entry: ConfigEntry, device_id: str
) -> None:
    # The removal is stored before anything is sent, so an exclusion that has
    # to wait for the gateway, or that an unload interrupts, runs on the next
    # setup. Until then the device must not get a new subentry from discovery.
    pending = entry.data.get(CONF_PENDING_EXCLUSIONS, [])
    if device_id not in pending:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_PENDING_EXCLUSIONS: [*pending, device_id]}
        )
    if entry.state is ConfigEntryState.LOADED:
        entry.async_create_background_task(
            hass,
            _async_exclude_pending_device(hass, entry, device_id),
            f"gardena_exclude_{device_id}",
        )


async def _async_exclude_pending_device(
    hass: HomeAssistant, entry: ConfigEntry, device_id: str
) -> None:
    coordinator: GardenaSmartLocalCoordinator = entry.runtime_data
    await _async_exclude_and_report_failure(hass, coordinator, device_id)
    # A failure is reported like any other one: the device is still paired,
    # so the next discovery brings back its subentry and the user can remove
    # it again.
    pending = list(entry.data.get(CONF_PENDING_EXCLUSIONS, []))
    if device_id in pending:
        pending.remove(device_id)
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_PENDING_EXCLUSIONS: pending}
        )


async def _async_exclude_pending_devices(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    for device_id in list(entry.data.get(CONF_PENDING_EXCLUSIONS, [])):
        await _async_exclude_pending_device(hass, entry, device_id)


async def _async_migrate_unique_id(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Move an entry that is still identified by its host to the gateway name.

    Entries created before the certificate carried the gateway name, or against
    firmware that did not have it yet, use the host as unique_id. Once the
    gateway reports its name, such an entry would no longer match its own
    discovery and could be added a second time.
    """
    hostname = await config_flow.async_extract_hostname_from_cert(
        entry.data[CONF_HOST], entry.data[CONF_PORT]
    )
    if hostname is None or hostname == entry.unique_id:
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
    @callback
    def _on_entry_changed(change_type: ConfigEntryChange, entry: ConfigEntry) -> None:
        if entry.domain != DOMAIN or change_type is ConfigEntryChange.REMOVED:
            return
        _async_exclude_devices_removed_since_last_check(hass, entry)

    async_dispatcher_connect(hass, SIGNAL_CONFIG_ENTRY_CHANGED, _on_entry_changed)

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


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    _async_exclude_devices_removed_since_last_check(hass, entry)
    coordinator = GardenaSmartLocalCoordinator(
        hass,
        entry,
        host=entry.data[CONF_HOST],
        port=entry.data[CONF_PORT],
        password=entry.data[CONF_PASSWORD],
    )
    try:
        await coordinator.async_connect()
    except Exception as err:
        await coordinator.async_disconnect()
        if isinstance(err, AuthenticationError):
            raise ConfigEntryAuthFailed(
                "The GARDENA smart Gateway rejected the configured password"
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
        pending = entry.data.get(CONF_PENDING_EXCLUSIONS, [])
        device_ids_with_subentry = set()
        for subentry in entry.subentries.values():
            if "device_id" in subentry.data:
                device_ids_with_subentry.add(subentry.data["device_id"])
        for device in coordinator.data.values():
            if device.id not in device_ids_with_subentry and device.id not in pending:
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

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    if entry.data.get(CONF_PENDING_EXCLUSIONS):
        entry.async_create_background_task(
            hass,
            _async_exclude_pending_devices(hass, entry),
            "gardena_exclude_pending",
        )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    coordinator: GardenaSmartLocalCoordinator = entry.runtime_data
    await coordinator.async_disconnect()
    return True
