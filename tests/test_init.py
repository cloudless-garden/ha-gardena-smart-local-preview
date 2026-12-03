# SPDX-FileCopyrightText: 2026 GARDENA GmbH
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for the GARDENA smart local integration setup."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
from gardena_smart_local_api.client import AuthenticationError
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.gardena_smart_local_preview import (
    _async_exclude_and_report_failure,
    _async_migrate_unique_id,
)
from custom_components.gardena_smart_local_preview.config_flow import (
    GatewayCertificate,
)
from custom_components.gardena_smart_local_preview.const import (
    CONF_FINGERPRINT,
    DOMAIN,
)

PATCH_READ_CERTIFICATE = (
    "custom_components.gardena_smart_local_preview.config_flow.async_read_certificate"
)
PATCH_CONNECT = (
    "custom_components.gardena_smart_local_preview"
    ".GardenaSmartLocalCoordinator.async_connect"
)
FINGERPRINT = "AA" * 32


def _certificate(hostname: str | None) -> GatewayCertificate:
    return GatewayCertificate(fingerprint=FINGERPRINT, hostname=hostname)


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

    with patch(PATCH_READ_CERTIFICATE, return_value=_certificate("GARDENA-123456")):
        await _async_migrate_unique_id(hass, entry)

    assert entry.unique_id == "GARDENA-123456"


async def test_migrate_unique_id_keeps_host_without_hostname(
    hass: HomeAssistant,
) -> None:
    """A gateway whose certificate has no name keeps the host as unique_id."""
    entry = _add_entry(hass, "192.168.1.10", "192.168.1.10")

    with patch(PATCH_READ_CERTIFICATE, return_value=_certificate(None)):
        await _async_migrate_unique_id(hass, entry)

    assert entry.unique_id == "192.168.1.10"


async def test_migrate_unique_id_is_idempotent(hass: HomeAssistant) -> None:
    """An entry that already has the gateway name is left alone."""
    entry = _add_entry(hass, "192.168.1.10", "GARDENA-123456")

    with (
        patch(PATCH_READ_CERTIFICATE, return_value=_certificate("GARDENA-123456")),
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

    with patch(PATCH_READ_CERTIFICATE, return_value=_certificate("GARDENA-123456")):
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
    with patch(PATCH_READ_CERTIFICATE, return_value=_certificate("GARDENA-123456")):
        await _async_migrate_unique_id(hass, duplicate)
    await hass.config_entries.async_remove(other.entry_id)

    with patch(PATCH_READ_CERTIFICATE, return_value=_certificate("GARDENA-123456")):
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
        data={
            CONF_HOST: "192.168.1.100",
            CONF_PORT: 8443,
            CONF_PASSWORD: "old",
            CONF_FINGERPRINT: FINGERPRINT,
        },
    )
    entry.add_to_hass(hass)

    with patch(PATCH_CONNECT, side_effect=AuthenticationError("rejected")):
        await hass.config_entries.async_setup(entry.entry_id)

    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == ["reauth"]


def _setup_entry(hass: HomeAssistant, fingerprint: str | None) -> MockConfigEntry:
    data = {CONF_HOST: "192.168.1.100", CONF_PORT: 8443, CONF_PASSWORD: ""}
    if fingerprint is not None:
        data[CONF_FINGERPRINT] = fingerprint
    entry = MockConfigEntry(domain=DOMAIN, unique_id="GARDENA-123456", data=data)
    entry.add_to_hass(hass)
    return entry


async def test_setup_pins_the_certificate_of_an_older_entry(
    hass: HomeAssistant,
) -> None:
    """An entry without a fingerprint trusts the certificate it sees first."""
    entry = _setup_entry(hass, fingerprint=None)

    with (
        patch(
            PATCH_READ_CERTIFICATE, return_value=_certificate("GARDENA-123456")
        ) as read_certificate,
        patch(PATCH_CONNECT, side_effect=AuthenticationError("rejected")),
    ):
        await hass.config_entries.async_setup(entry.entry_id)

    read_certificate.assert_called()
    assert entry.data[CONF_FINGERPRINT] == FINGERPRINT


async def test_setup_retries_without_a_readable_certificate(
    hass: HomeAssistant,
) -> None:
    """An older entry is not set up until its certificate can be pinned."""
    entry = _setup_entry(hass, fingerprint=None)

    with (
        patch(PATCH_READ_CERTIFICATE, return_value=None),
        patch(PATCH_CONNECT) as connect,
    ):
        await hass.config_entries.async_setup(entry.entry_id)

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert CONF_FINGERPRINT not in entry.data
    connect.assert_not_called()


async def test_setup_connects_with_the_pinned_fingerprint(
    hass: HomeAssistant,
) -> None:
    """The stored fingerprint reaches the client, and is not read again."""
    entry = _setup_entry(hass, fingerprint="BB" * 32)

    with (
        patch(PATCH_READ_CERTIFICATE, return_value=None),
        patch(
            "custom_components.gardena_smart_local_preview.GardenaSmartLocalCoordinator"
        ) as coordinator_class,
    ):
        coordinator_class.return_value.async_connect = AsyncMock(
            side_effect=AuthenticationError("rejected")
        )
        coordinator_class.return_value.async_disconnect = AsyncMock()
        await hass.config_entries.async_setup(entry.entry_id)

    assert coordinator_class.call_args.kwargs["fingerprint"] == "BB" * 32


async def test_setup_changed_certificate_needs_reconfiguration(
    hass: HomeAssistant,
) -> None:
    """A gateway with another certificate is not retried and not trusted."""
    entry = _setup_entry(hass, fingerprint=FINGERPRINT)

    with patch(
        PATCH_CONNECT,
        side_effect=aiohttp.ServerFingerprintMismatch(b"expected", b"got", "h", 8443),
    ):
        await hass.config_entries.async_setup(entry.entry_id)

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)
