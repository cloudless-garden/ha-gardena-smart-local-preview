# SPDX-FileCopyrightText: 2026 GARDENA GmbH
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for the GARDENA smart local integration setup."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Iterator
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from gardena_smart_local_api.client import AuthenticationError
from gardena_smart_local_api.devices import DeviceMap
from gardena_smart_local_api.devices.irrigation import Gen2WaterControl
from homeassistant.config_entries import (
    ConfigEntryDisabler,
    ConfigEntryState,
    ConfigSubentryData,
)
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.gardena_smart_local_preview import (
    _async_exclude_and_report_failure,
    _async_migrate_unique_id,
)
from custom_components.gardena_smart_local_preview.const import (
    CONF_KNOWN_DEVICES,
    CONF_PENDING_EXCLUSIONS,
    DOMAIN,
)
from custom_components.gardena_smart_local_preview.coordinator import (
    GardenaSmartLocalCoordinator,
)

PATCH_EXTRACT_HOSTNAME = (
    "custom_components.gardena_smart_local_preview.config_flow"
    ".async_extract_hostname_from_cert"
)


def _add_entry(hass: HomeAssistant, host: str, unique_id: str) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=unique_id,
        data={CONF_HOST: host, CONF_PORT: 8443, CONF_PASSWORD: ""},
    )
    entry.add_to_hass(hass)
    return entry


async def test_exclude_success_creates_no_issue(
    hass: HomeAssistant, issue_registry: ir.IssueRegistry
) -> None:
    """A confirmed exclusion does not warn the user."""
    coordinator = MagicMock()
    coordinator.async_exclude_device = AsyncMock(return_value=True)

    await _async_exclude_and_report_failure(hass, coordinator, "dev-1")

    coordinator.async_exclude_device.assert_awaited_once_with("dev-1")
    assert issue_registry.async_get_issue(DOMAIN, "exclude_failed_dev-1") is None


async def test_exclude_failure_creates_repair_issue(
    hass: HomeAssistant, issue_registry: ir.IssueRegistry
) -> None:
    """A gateway that does not confirm exclusion is surfaced to the user."""
    coordinator = MagicMock()
    coordinator.async_exclude_device = AsyncMock(return_value=False)

    await _async_exclude_and_report_failure(hass, coordinator, "dev-1")

    issue = issue_registry.async_get_issue(DOMAIN, "exclude_failed_dev-1")
    assert issue is not None
    assert issue.translation_key == "exclude_failed"
    assert issue.translation_placeholders == {"device_id": "dev-1"}


async def test_exclude_retry_success_clears_issue(
    hass: HomeAssistant, issue_registry: ir.IssueRegistry
) -> None:
    """Removing a still-paired device again resolves the earlier warning."""
    coordinator = MagicMock()
    coordinator.async_exclude_device = AsyncMock(return_value=False)
    await _async_exclude_and_report_failure(hass, coordinator, "dev-1")
    assert issue_registry.async_get_issue(DOMAIN, "exclude_failed_dev-1")

    coordinator.async_exclude_device = AsyncMock(return_value=True)
    await _async_exclude_and_report_failure(hass, coordinator, "dev-1")

    assert issue_registry.async_get_issue(DOMAIN, "exclude_failed_dev-1") is None


async def test_migrate_unique_id_replaces_host(hass: HomeAssistant) -> None:
    """An entry identified by its host moves to the gateway name."""
    entry = _add_entry(hass, "192.168.1.10", "192.168.1.10")

    with patch(PATCH_EXTRACT_HOSTNAME, return_value="GARDENA-123456"):
        await _async_migrate_unique_id(hass, entry)

    assert entry.unique_id == "GARDENA-123456"


async def test_migrate_unique_id_keeps_host_without_hostname(
    hass: HomeAssistant,
) -> None:
    """A gateway whose certificate has no name keeps the host as unique_id."""
    entry = _add_entry(hass, "192.168.1.10", "192.168.1.10")

    with patch(PATCH_EXTRACT_HOSTNAME, return_value=None):
        await _async_migrate_unique_id(hass, entry)

    assert entry.unique_id == "192.168.1.10"


async def test_migrate_unique_id_is_idempotent(hass: HomeAssistant) -> None:
    """An entry that already has the gateway name is left alone."""
    entry = _add_entry(hass, "192.168.1.10", "GARDENA-123456")

    with (
        patch(PATCH_EXTRACT_HOSTNAME, return_value="GARDENA-123456"),
        patch.object(hass.config_entries, "async_update_entry") as update_entry,
    ):
        await _async_migrate_unique_id(hass, entry)

    update_entry.assert_not_called()


async def test_migrate_unique_id_duplicate_creates_repair_issue(
    hass: HomeAssistant, issue_registry: ir.IssueRegistry
) -> None:
    """A second entry for the same gateway is reported instead of renamed."""
    _add_entry(hass, "192.168.1.10", "GARDENA-123456")
    duplicate = _add_entry(hass, "192.168.1.11", "192.168.1.11")

    with patch(PATCH_EXTRACT_HOSTNAME, return_value="GARDENA-123456"):
        await _async_migrate_unique_id(hass, duplicate)

    assert duplicate.unique_id == "192.168.1.11"
    issue = issue_registry.async_get_issue(
        DOMAIN, f"duplicate_gateway_{duplicate.entry_id}"
    )
    assert issue is not None
    assert issue.translation_key == "duplicate_gateway"
    assert issue.translation_placeholders == {"hostname": "GARDENA-123456"}


async def test_migrate_unique_id_clears_resolved_duplicate_issue(
    hass: HomeAssistant, issue_registry: ir.IssueRegistry
) -> None:
    """Removing the other entry lets the next setup migrate and clear the issue."""
    other = _add_entry(hass, "192.168.1.10", "GARDENA-123456")
    duplicate = _add_entry(hass, "192.168.1.11", "192.168.1.11")
    with patch(PATCH_EXTRACT_HOSTNAME, return_value="GARDENA-123456"):
        await _async_migrate_unique_id(hass, duplicate)
    await hass.config_entries.async_remove(other.entry_id)

    with patch(PATCH_EXTRACT_HOSTNAME, return_value="GARDENA-123456"):
        await _async_migrate_unique_id(hass, duplicate)

    assert duplicate.unique_id == "GARDENA-123456"
    assert (
        issue_registry.async_get_issue(
            DOMAIN, f"duplicate_gateway_{duplicate.entry_id}"
        )
        is None
    )


async def test_setup_rejected_password_starts_reauth(hass: HomeAssistant) -> None:
    """A gateway that answers 401 puts the entry into reauthentication."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: "192.168.1.100", CONF_PORT: 8443, CONF_PASSWORD: "old"},
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.gardena_smart_local_preview.GardenaSmartLocalCoordinator.async_connect",
        side_effect=AuthenticationError("rejected"),
    ):
        await hass.config_entries.async_setup(entry.entry_id)

    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == ["reauth"]


MOCK_DATA = {CONF_HOST: "192.168.1.100", CONF_PORT: 8443, CONF_PASSWORD: ""}


@pytest.fixture
def valve_device() -> MagicMock:
    """Return a single-valve device as the gateway discovery reports it."""
    device = MagicMock(spec=Gen2WaterControl)
    device.id = "dev-1"
    device.serial_number = "00000001"
    device.software_version = "1.0.0"
    device.hardware_version = "1.0"
    device.model_definition = MagicMock()
    device.model_definition.name = "Smart Water Control"
    device.model_definition.model_number = "1"
    device.valve_ids = [0]
    device.is_online = True
    device.is_valve_open.return_value = False
    return device


@pytest.fixture
def mock_exclude() -> AsyncMock:
    """Return the mock standing in for the gateway's device exclusion."""
    return AsyncMock(return_value=True)


@contextmanager
def _gateway(valve_device: MagicMock, mock_exclude: AsyncMock) -> Iterator[None]:
    """Stand in for a gateway that reports the valve device on connect."""

    async def _connect(self: GardenaSmartLocalCoordinator) -> None:
        self.async_set_updated_data(DeviceMap({valve_device.id: valve_device}))

    with (
        patch(PATCH_EXTRACT_HOSTNAME, return_value="GARDENA-123456"),
        patch.object(GardenaSmartLocalCoordinator, "async_connect", _connect),
        patch.object(GardenaSmartLocalCoordinator, "async_disconnect", AsyncMock()),
        patch.object(GardenaSmartLocalCoordinator, "connected", True),
        patch.object(
            GardenaSmartLocalCoordinator, "async_exclude_device", mock_exclude
        ),
    ):
        yield


def _subentry() -> ConfigSubentryData:
    return ConfigSubentryData(
        data={"device_id": "dev-1"},
        subentry_type="device",
        title="Smart Water Control 00000001",
        unique_id="dev-1",
    )


@pytest.fixture
async def setup_entry(
    hass: HomeAssistant, valve_device: MagicMock, mock_exclude: AsyncMock
) -> AsyncGenerator[MockConfigEntry]:
    """Set up an entry whose gateway reports one valve device."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id="GARDENA-123456", data=MOCK_DATA)
    entry.add_to_hass(hass)
    with _gateway(valve_device, mock_exclude):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        yield entry


async def test_devices_with_a_subentry_are_stored(setup_entry: MockConfigEntry) -> None:
    """The entry remembers its devices, to notice removals while not set up."""
    assert setup_entry.data[CONF_KNOWN_DEVICES] == ["dev-1"]


async def test_removing_subentry_excludes_device(
    hass: HomeAssistant,
    setup_entry: MockConfigEntry,
    mock_exclude: AsyncMock,
    issue_registry: ir.IssueRegistry,
) -> None:
    """Removing the device subentry excludes the device from the gateway."""
    hass.config_entries.async_remove_subentry(
        setup_entry, next(iter(setup_entry.subentries))
    )
    await hass.async_block_till_done()

    mock_exclude.assert_awaited_once_with("dev-1")
    assert issue_registry.async_get_issue(DOMAIN, "exclude_failed_dev-1") is None
    assert setup_entry.data[CONF_PENDING_EXCLUSIONS] == []
    assert setup_entry.data[CONF_KNOWN_DEVICES] == []


async def test_removing_subentry_reports_failed_exclusion(
    hass: HomeAssistant,
    setup_entry: MockConfigEntry,
    mock_exclude: AsyncMock,
    issue_registry: ir.IssueRegistry,
) -> None:
    """A rejected exclusion leaves a repair issue and is not retried."""
    mock_exclude.return_value = False

    hass.config_entries.async_remove_subentry(
        setup_entry, next(iter(setup_entry.subentries))
    )
    await hass.async_block_till_done()

    assert issue_registry.async_get_issue(DOMAIN, "exclude_failed_dev-1") is not None
    assert setup_entry.data[CONF_PENDING_EXCLUSIONS] == []


async def test_device_removed_while_disabled_is_excluded_once_enabled(
    hass: HomeAssistant, valve_device: MagicMock, mock_exclude: AsyncMock
) -> None:
    """A subentry deleted before the integration is set up is still noticed."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="GARDENA-123456",
        data={**MOCK_DATA, CONF_KNOWN_DEVICES: ["dev-1"]},
        disabled_by=ConfigEntryDisabler.USER,
        subentries_data=[_subentry()],
    )
    entry.add_to_hass(hass)
    hass.config_entries.async_remove_subentry(entry, next(iter(entry.subentries)))

    with _gateway(valve_device, mock_exclude):
        await hass.config_entries.async_set_disabled_by(entry.entry_id, None)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    mock_exclude.assert_awaited_once_with("dev-1")
    assert not entry.subentries
    assert entry.data[CONF_KNOWN_DEVICES] == []
    assert entry.data[CONF_PENDING_EXCLUSIONS] == []


async def test_exclusion_interrupted_by_unload_stays_pending(
    hass: HomeAssistant, setup_entry: MockConfigEntry, mock_exclude: AsyncMock
) -> None:
    """The removal is stored before the gateway confirms the exclusion."""
    started = asyncio.Event()

    async def _exclude(_device_id: str) -> bool:
        started.set()
        await asyncio.Event().wait()
        return True

    mock_exclude.side_effect = _exclude
    hass.config_entries.async_remove_subentry(
        setup_entry, next(iter(setup_entry.subentries))
    )
    await started.wait()

    assert await hass.config_entries.async_unload(setup_entry.entry_id)
    await hass.async_block_till_done()

    assert setup_entry.data[CONF_PENDING_EXCLUSIONS] == ["dev-1"]


async def test_device_removed_while_offline_is_excluded_on_the_next_setup(
    hass: HomeAssistant, mock_exclude: AsyncMock
) -> None:
    """A subentry removed while the gateway is unreachable is not forgotten."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="GARDENA-123456",
        data=MOCK_DATA,
        subentries_data=[_subentry()],
    )
    entry.add_to_hass(hass)
    with (
        patch.object(
            GardenaSmartLocalCoordinator,
            "async_connect",
            AsyncMock(side_effect=TimeoutError("offline")),
        ),
        patch.object(GardenaSmartLocalCoordinator, "async_disconnect", AsyncMock()),
        patch.object(
            GardenaSmartLocalCoordinator, "async_exclude_device", mock_exclude
        ),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.SETUP_RETRY

        hass.config_entries.async_remove_subentry(entry, next(iter(entry.subentries)))
        await hass.async_block_till_done()

    mock_exclude.assert_not_awaited()
    assert entry.data[CONF_PENDING_EXCLUSIONS] == ["dev-1"]


async def test_pending_exclusion_runs_once_the_gateway_is_back(
    hass: HomeAssistant,
    valve_device: MagicMock,
    mock_exclude: AsyncMock,
    issue_registry: ir.IssueRegistry,
) -> None:
    """The device is excluded after connecting and gets no new subentry."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="GARDENA-123456",
        data={**MOCK_DATA, CONF_PENDING_EXCLUSIONS: ["dev-1"]},
    )
    entry.add_to_hass(hass)
    with _gateway(valve_device, mock_exclude):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    mock_exclude.assert_awaited_once_with("dev-1")
    assert entry.data[CONF_PENDING_EXCLUSIONS] == []
    assert issue_registry.async_get_issue(DOMAIN, "exclude_failed_dev-1") is None
    assert not entry.subentries


async def test_removing_the_entry_excludes_no_device(
    hass: HomeAssistant, setup_entry: MockConfigEntry, mock_exclude: AsyncMock
) -> None:
    """Deleting the whole gateway leaves its devices paired, unlike a subentry."""
    await hass.config_entries.async_remove(setup_entry.entry_id)
    await hass.async_block_till_done()

    mock_exclude.assert_not_awaited()
