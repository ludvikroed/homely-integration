"""Tests for config entry setup and cleanup."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from contextlib import ExitStack
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util

from custom_components.homely import (
    _device_id_snapshot,
    _log_startup_device_payloads,
    _pending_import_locations,
    _redact_for_debug_logging,
    _schedule_pending_location_imports,
    async_migrate_entry,
    async_reload_entry,
    async_remove_config_entry_device,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.homely.const import (
    CONF_ENABLE_WEBSOCKET,
    CONF_HOME_ID,
    CONF_LOCATION_ID,
    CONF_PASSWORD,
    CONF_PENDING_IMPORT_LOCATIONS,
    CONF_POLL_WHEN_WEBSOCKET,
    CONF_SCAN_INTERVAL,
    CONF_USERNAME,
    DOMAIN,
)
from custom_components.homely.models import HomelyRuntimeData
from custom_components.homely.repairs import missing_devices_issue_id
from tests.common import (
    LOCATION_ID,
    SECOND_LOCATION_ID,
    async_fire_time_changed,
    build_config_entry,
)
from tests.test_api import _FakeResponse, _FakeSession


class _FakeHomelyWebSocket:
    """Minimal websocket stub for integration setup tests."""

    instances: list[_FakeHomelyWebSocket] = []
    connect_result = True
    connect_error: Exception | None = None
    initial_status = "Not initialized"
    initial_reason = None

    def __init__(
        self,
        location_id,
        token,
        on_data_update,
        status_update_callback=None,
        entry_id=None,
        partner_code=None,
    ) -> None:
        self.entry_id = entry_id
        self.location_id = location_id
        self.token = token
        self.partner_code = partner_code
        self.on_data_update = on_data_update
        self.status_update_callback = status_update_callback
        self.status = self.initial_status
        self.status_reason = self.initial_reason
        self.connected = False
        self.update_token_calls: list[str] = []
        self.sync_token_calls: list[str] = []
        self.request_reconnect_calls: list[str] = []
        self.disconnect = AsyncMock()
        type(self).instances.append(self)

    @classmethod
    def reset(cls) -> None:
        """Reset class state between tests."""
        cls.instances = []
        cls.connect_result = True
        cls.connect_error = None
        cls.initial_status = "Not initialized"
        cls.initial_reason = None

    async def connect(self) -> bool:
        """Return configured connection result."""
        if self.connect_error is not None:
            raise self.connect_error
        self.connected = self.connect_result
        if self.connected:
            self.status = "Connected"
            self.status_reason = None
        return self.connect_result

    def is_connected(self) -> bool:
        """Return connection state."""
        return self.connected

    def update_token(self, token: str) -> None:
        """Track token refreshes."""
        self.update_token_calls.append(token)
        self.token = token

    def sync_token(self, token: str) -> str:
        """Track token sync calls and mirror SDK reconnect semantics."""
        self.sync_token_calls.append(token)
        self.token = token
        return "no_reconnect" if self.connected else "reconnect_if_disconnected"

    def request_reconnect(self, reason: str = "manual request") -> None:
        """Track reconnect requests."""
        self.request_reconnect_calls.append(reason)


def test_debug_redaction_and_device_snapshot_cover_defensive_branches():
    """Small helper functions should handle sparse payloads predictably."""
    assert _redact_for_debug_logging([{"name": "Living room"}]) == [
        {"name": "**REDACTED**"}
    ]
    assert _redact_for_debug_logging(
        [
            {
                "gatewayId": "gw-1",
                "rootLocationId": "loc-1",
                "modelId": "model-1",
                "userId": "user-1",
            }
        ]
    ) == [
        {
            "gatewayId": "**REDACTED**",
            "rootLocationId": "**REDACTED**",
            "modelId": "**REDACTED**",
            "userId": "**REDACTED**",
        }
    ]
    assert _device_id_snapshot(None) == set()
    assert _device_id_snapshot({"devices": {}}) == set()


async def _setup_loaded_entry(
    hass,
    config_entry,
    token_response,
    location_response,
    location_data,
    updated_location_data,
    extra_patches=(),
):
    """Helper to load a Homely config entry with mocked API responses."""
    config_entry.add_to_hass(hass)
    with ExitStack() as stack:
        retry_delays: list[float] = []

        def _capture_retry_delay(_hass, delay, _action):
            retry_delays.append(delay)
            return lambda: None

        stack.enter_context(
            patch(
                "custom_components.homely.fetch_token_with_reason",
                AsyncMock(return_value=(token_response, None)),
            )
        )
        stack.enter_context(
            patch(
                "custom_components.homely.get_location_id",
                AsyncMock(return_value=location_response),
            )
        )
        stack.enter_context(
            patch(
                "custom_components.homely.get_data_with_status",
                AsyncMock(return_value=(updated_location_data, 200)),
            )
        )
        stack.enter_context(
            patch.object(
                hass.config_entries,
                "async_forward_entry_setups",
                AsyncMock(return_value=None),
            )
        )
        stack.enter_context(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket)
        )
        for extra_patch in extra_patches:
            stack.enter_context(extra_patch)
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()


async def test_async_setup_entry_loads_runtime_data(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Config entry setup should populate runtime_data and normalize location id."""
    config_entry = build_config_entry(
        data_overrides={CONF_LOCATION_ID: None},
        unique_id=None,
    )
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
        extra_patches=(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
        ),
    )

    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.unique_id == LOCATION_ID
    assert config_entry.data[CONF_LOCATION_ID] == LOCATION_ID

    runtime_data = config_entry.runtime_data
    assert runtime_data.location_id == LOCATION_ID
    assert runtime_data.last_data["name"] == "JF23"
    assert runtime_data.coordinator.data["alarmState"] == "ARMED_AWAY"
    assert runtime_data.last_successful_poll_at is not None
    assert runtime_data.coordinator.config_entry is config_entry


async def test_dynamic_discovery_registers_entities_and_cleans_up(
    hass, token_response, location_data, freezer
):
    """Late features register real entities, and unload cancels discovery."""
    config_entry = build_config_entry()
    config_entry.add_to_hass(hass)
    empty_data = deepcopy(location_data)
    empty_data["devices"] = []
    get_data = AsyncMock(return_value=(empty_data, 200))

    with (
        patch(
            "custom_components.homely.fetch_token_with_reason",
            AsyncMock(return_value=(token_response, None)),
        ),
        patch("custom_components.homely.get_data_with_status", get_data),
        patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
        patch.object(hass.config_entries, "async_reload", AsyncMock()) as reload,
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
        runtime_data = config_entry.runtime_data
        coordinator = runtime_data.coordinator
        registry = er.async_get(hass)

        device_id = "new-lock"
        provisional = deepcopy(empty_data)
        provisional["devices"] = [
            {
                "id": device_id,
                "name": "Front door",
                "modelName": "Unknown",
                "online": True,
                "features": {
                    "diagnostic": {
                        "states": {"networklinkaddress": {"value": "0000"}}
                    }
                },
            }
        ]
        get_data.return_value = (provisional, 200)
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert registry.async_get_entity_id(
            "binary_sensor", DOMAIN, f"{device_id}_online"
        )

        runtime_data.websocket.on_data_update(
            {
                "type": "device-state-changed",
                "data": {
                    "deviceId": device_id,
                    "changes": [
                        {"feature": "lock", "stateName": "state", "value": False},
                        {"feature": "battery", "stateName": "voltage", "value": 5.9},
                    ],
                },
            }
        )
        await hass.async_block_till_done()

        lock_id = registry.async_get_entity_id("lock", DOMAIN, f"{device_id}_lock")
        voltage_id = registry.async_get_entity_id(
            "sensor", DOMAIN, f"{device_id}_battery_voltage"
        )
        assert hass.states.get(lock_id).state == "unlocked"
        assert hass.states.get(voltage_id).state == "5.9"
        assert runtime_data.discovery_settle_refresh_unsub is not None
        reload.assert_not_awaited()

        assert await hass.config_entries.async_unload(config_entry.entry_id)
        assert runtime_data.discovery_settle_refresh_unsub is None
        assert not coordinator._listeners
        assert hass.states.get(lock_id).state == "unavailable"
        calls_before = get_data.await_count
        freezer.tick(31)
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()
        assert get_data.await_count == calls_before


async def test_dynamic_discovery_completes_partial_startup_snapshot(
    hass, token_response, location_data, freezer
):
    """A REST-only feature is discovered after an incomplete startup snapshot."""
    config_entry = build_config_entry()
    config_entry.add_to_hass(hass)
    full_data = deepcopy(location_data)
    lock_device = full_data["devices"][2]
    full_data["devices"] = [lock_device]
    partial_data = deepcopy(full_data)
    partial_data["devices"][0]["modelName"] = "Unknown"
    partial_data["devices"][0]["features"] = {}
    get_data = AsyncMock(side_effect=[(partial_data, 200), (full_data, 200)])

    with (
        patch(
            "custom_components.homely.fetch_token_with_reason",
            AsyncMock(return_value=(token_response, None)),
        ),
        patch("custom_components.homely.get_data_with_status", get_data),
        patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
        patch.object(hass.config_entries, "async_reload", AsyncMock()) as reload,
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
        registry = er.async_get(hass)
        unique_id = f"{lock_device['id']}_lock"
        assert registry.async_get_entity_id("lock", DOMAIN, unique_id) is None
        assert get_data.await_count == 1

        freezer.tick(31)
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()

        assert registry.async_get_entity_id("lock", DOMAIN, unique_id)
        assert get_data.await_count == 2
        assert config_entry.runtime_data.discovery_settle_refresh_unsub is None
        reload.assert_not_awaited()


async def test_async_setup_entry_fetches_home_snapshot_once(
    hass,
    token_response,
    location_response,
    updated_location_data,
):
    """The validated startup snapshot should seed the coordinator without a second poll."""
    config_entry = build_config_entry()
    config_entry.add_to_hass(hass)
    get_data_with_status = AsyncMock(return_value=(updated_location_data, 200))

    with (
        patch(
            "custom_components.homely.fetch_token_with_reason",
            AsyncMock(return_value=(token_response, None)),
        ),
        patch(
            "custom_components.homely.get_location_id",
            AsyncMock(return_value=location_response),
        ),
        patch(
            "custom_components.homely.get_data_with_status",
            get_data_with_status,
        ),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            AsyncMock(return_value=None),
        ),
        patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    get_data_with_status.assert_awaited_once()


async def test_async_setup_entry_reenables_integration_disabled_entities(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Entities disabled by older integration defaults should be restored."""
    config_entry = build_config_entry()
    config_entry.add_to_hass(hass)
    entity_registry = er.async_get(hass)
    entity_entry = entity_registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "6c120e85-e8d5-49ac-abc0-baa29f9243b7_error_code",
        suggested_object_id="yale_doorman_feilkode",
        config_entry=config_entry,
        disabled_by=er.RegistryEntryDisabler.INTEGRATION,
    )

    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "custom_components.homely.fetch_token_with_reason",
                AsyncMock(return_value=(token_response, None)),
            )
        )
        stack.enter_context(
            patch(
                "custom_components.homely.get_location_id",
                AsyncMock(return_value=location_response),
            )
        )
        stack.enter_context(
            patch(
                "custom_components.homely.get_data_with_status",
                AsyncMock(return_value=(updated_location_data, 200)),
            )
        )
        stack.enter_context(
            patch.object(
                hass.config_entries,
                "async_forward_entry_setups",
                AsyncMock(return_value=None),
            )
        )
        stack.enter_context(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket)
        )
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    refreshed = entity_registry.async_get(entity_entry.entity_id)
    assert refreshed is not None
    assert refreshed.disabled_by is None


async def test_async_setup_entry_keeps_user_disabled_entities_disabled(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Explicitly user-disabled Homely entities should stay disabled."""
    config_entry = build_config_entry()
    config_entry.add_to_hass(hass)
    entity_registry = er.async_get(hass)
    entity_entry = entity_registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "6c120e85-e8d5-49ac-abc0-baa29f9243b7_error_code",
        suggested_object_id="yale_doorman_feilkode",
        config_entry=config_entry,
        disabled_by=er.RegistryEntryDisabler.USER,
    )

    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "custom_components.homely.fetch_token_with_reason",
                AsyncMock(return_value=(token_response, None)),
            )
        )
        stack.enter_context(
            patch(
                "custom_components.homely.get_location_id",
                AsyncMock(return_value=location_response),
            )
        )
        stack.enter_context(
            patch(
                "custom_components.homely.get_data_with_status",
                AsyncMock(return_value=(updated_location_data, 200)),
            )
        )
        stack.enter_context(
            patch.object(
                hass.config_entries,
                "async_forward_entry_setups",
                AsyncMock(return_value=None),
            )
        )
        stack.enter_context(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket)
        )
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    refreshed = entity_registry.async_get(entity_entry.entity_id)
    assert refreshed is not None
    assert refreshed.disabled_by is er.RegistryEntryDisabler.USER


def test_pending_import_locations_ignores_invalid_items():
    """Pending import metadata should be sanitized before use."""
    entry = build_config_entry(
        data_overrides={
            CONF_PENDING_IMPORT_LOCATIONS: [
                {
                    CONF_LOCATION_ID: SECOND_LOCATION_ID,
                    "title": "Cabin",
                },
                {"title": "Missing id"},
                "bad-item",
            ]
        }
    )

    assert _pending_import_locations(entry) == [
        {
            CONF_LOCATION_ID: SECOND_LOCATION_ID,
            "title": "Cabin",
        }
    ]


async def test_schedule_pending_location_imports_starts_import_flows_and_clears_data(
    hass,
):
    """Setup helper should queue missing locations and remove internal metadata."""
    entry = build_config_entry(
        data_overrides={
            CONF_PENDING_IMPORT_LOCATIONS: [
                {
                    CONF_LOCATION_ID: SECOND_LOCATION_ID,
                    "title": "Cabin",
                }
            ]
        }
    )
    entry.add_to_hass(hass)

    async_init = AsyncMock(return_value={"type": "create_entry"})
    create_task = MagicMock(side_effect=lambda coro: coro.close())

    with (
        patch.object(hass.config_entries.flow, "async_init", async_init),
        patch.object(hass, "async_create_task", create_task),
    ):
        _schedule_pending_location_imports(hass, entry)

    async_init.assert_called_once_with(
        DOMAIN,
        context={"source": "import"},
        data={
            CONF_USERNAME: entry.data[CONF_USERNAME],
            CONF_PASSWORD: entry.data[CONF_PASSWORD],
            CONF_LOCATION_ID: SECOND_LOCATION_ID,
            "title": "Cabin",
        },
    )
    create_task.assert_called_once()
    assert CONF_PENDING_IMPORT_LOCATIONS not in entry.data


async def test_schedule_pending_location_imports_skips_locations_already_added(
    hass,
):
    """Setup helper should not queue duplicates when another entry exists."""
    entry = build_config_entry(
        data_overrides={
            CONF_PENDING_IMPORT_LOCATIONS: [
                {
                    CONF_LOCATION_ID: SECOND_LOCATION_ID,
                    "title": "Cabin",
                }
            ]
        }
    )
    entry.add_to_hass(hass)
    build_config_entry(
        data_overrides={CONF_LOCATION_ID: SECOND_LOCATION_ID},
        unique_id=SECOND_LOCATION_ID,
    ).add_to_hass(hass)

    async_init = AsyncMock()
    create_task = MagicMock(side_effect=lambda coro: coro.close())

    with (
        patch.object(hass.config_entries.flow, "async_init", async_init),
        patch.object(hass, "async_create_task", create_task),
    ):
        _schedule_pending_location_imports(hass, entry)

    async_init.assert_not_called()
    create_task.assert_not_called()
    assert CONF_PENDING_IMPORT_LOCATIONS not in entry.data


async def test_async_setup_entry_invalid_auth_raises(hass):
    """Invalid credentials during setup should trigger reauthentication."""
    config_entry = build_config_entry()
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.homely.fetch_token_with_reason",
        AsyncMock(return_value=(None, "invalid_auth")),
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id) is False

    assert config_entry.state is not ConfigEntryState.LOADED


async def test_async_setup_entry_missing_credentials_raises_auth_failed(hass):
    """Missing stored credentials should fail immediately."""
    config_entry = build_config_entry(
        data_overrides={"username": None, "password": None},
    )

    try:
        await async_setup_entry(hass, config_entry)
    except ConfigEntryAuthFailed:
        pass
    else:
        raise AssertionError("Expected ConfigEntryAuthFailed")


async def test_async_setup_entry_missing_locations_raises_not_ready(
    hass, token_response
):
    """Missing location data should keep legacy entries from loading."""
    config_entry = build_config_entry(
        data_overrides={CONF_LOCATION_ID: None},
        unique_id=None,
    )
    config_entry.add_to_hass(hass)

    with (
        patch(
            "custom_components.homely.fetch_token_with_reason",
            AsyncMock(return_value=(token_response, None)),
        ),
        patch(
            "custom_components.homely.get_location_id",
            AsyncMock(return_value=None),
        ),
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id) is False

    assert config_entry.state is not ConfigEntryState.LOADED


async def test_async_setup_entry_missing_token_fields_raise_not_ready(hass):
    """Incomplete token payloads should fail setup cleanly."""
    config_entry = build_config_entry()

    with patch(
        "custom_components.homely.fetch_token_with_reason",
        AsyncMock(return_value=({"access_token": "access-only"}, None)),
    ):
        try:
            await async_setup_entry(hass, config_entry)
        except ConfigEntryNotReady:
            pass
        else:
            raise AssertionError("Expected ConfigEntryNotReady")


async def test_async_setup_entry_invalid_expires_in_raises_not_ready(hass):
    """Non-numeric expires_in should be rejected."""
    config_entry = build_config_entry()

    with patch(
        "custom_components.homely.fetch_token_with_reason",
        AsyncMock(
            return_value=(
                {
                    "access_token": "access-token",
                    "refresh_token": "refresh-token",
                    "expires_in": "bad",
                },
                None,
            )
        ),
    ):
        try:
            await async_setup_entry(hass, config_entry)
        except ConfigEntryNotReady:
            pass
        else:
            raise AssertionError("Expected ConfigEntryNotReady")


async def test_async_setup_entry_login_connection_failure_raises_not_ready(hass):
    """Non-auth login failures should surface as not-ready."""
    config_entry = build_config_entry()

    with patch(
        "custom_components.homely.fetch_token_with_reason",
        AsyncMock(return_value=(None, "cannot_connect")),
    ):
        try:
            await async_setup_entry(hass, config_entry)
        except ConfigEntryNotReady:
            pass
        else:
            raise AssertionError("Expected ConfigEntryNotReady")


async def test_async_setup_entry_missing_expires_in_raises_not_ready(hass):
    """Token payloads without expires_in should fail setup."""
    config_entry = build_config_entry()

    with patch(
        "custom_components.homely.fetch_token_with_reason",
        AsyncMock(
            return_value=(
                {
                    "access_token": "access-token",
                    "refresh_token": "refresh-token",
                },
                None,
            )
        ),
    ):
        try:
            await async_setup_entry(hass, config_entry)
        except ConfigEntryNotReady:
            pass
        else:
            raise AssertionError("Expected ConfigEntryNotReady")


async def test_async_setup_entry_invalid_home_mapping_raises_not_ready(
    hass,
    token_response,
    location_response,
):
    """Legacy entries with invalid home ids should fail setup."""
    config_entry = build_config_entry(
        data_overrides={CONF_LOCATION_ID: None},
        options={CONF_HOME_ID: 99},
        unique_id=None,
    )

    with (
        patch(
            "custom_components.homely.fetch_token_with_reason",
            AsyncMock(return_value=(token_response, None)),
        ),
        patch(
            "custom_components.homely.get_location_id",
            AsyncMock(return_value=location_response),
        ),
    ):
        try:
            await async_setup_entry(hass, config_entry)
        except ConfigEntryNotReady:
            pass
        else:
            raise AssertionError("Expected ConfigEntryNotReady")


async def test_async_setup_entry_uses_stored_location_without_account_lookup(
    hass,
    token_response,
    updated_location_data,
):
    """Modern entries should avoid a redundant account-location request."""
    config_entry = build_config_entry()
    config_entry.add_to_hass(hass)
    get_location_id = AsyncMock(
        return_value=[{"locationId": "other-location", "name": "Other"}]
    )

    with (
        patch(
            "custom_components.homely.fetch_token_with_reason",
            AsyncMock(return_value=(token_response, None)),
        ),
        patch(
            "custom_components.homely.get_location_id",
            get_location_id,
        ),
        patch(
            "custom_components.homely.get_data_with_status",
            AsyncMock(return_value=(updated_location_data, 200)),
        ),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            AsyncMock(return_value=None),
        ),
        patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    get_location_id.assert_not_awaited()


async def test_async_setup_entry_missing_location_payload_loads_websocket_only(
    hass,
    token_response,
    location_response,
):
    """Setup should load with empty data if startup API polling returns no data."""
    config_entry = build_config_entry()
    config_entry.add_to_hass(hass)

    with (
        patch(
            "custom_components.homely.fetch_token_with_reason",
            AsyncMock(return_value=(token_response, None)),
        ),
        patch(
            "custom_components.homely.get_location_id",
            AsyncMock(return_value=location_response),
        ),
        patch(
            "custom_components.homely.get_data_with_status",
            AsyncMock(return_value=(None, 500)),
        ),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            AsyncMock(return_value=None),
        ),
        patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
        patch(
            "custom_components.homely.register_websocket_health_watchdog",
            return_value=lambda: None,
        ),
        patch("custom_components.homely.schedule_api_error_retry"),
    ):
        assert await async_setup_entry(hass, config_entry)

    assert config_entry.runtime_data.last_data == {}
    assert config_entry.runtime_data.api_available is False
    await config_entry.runtime_data.coordinator.async_shutdown()


async def test_async_remove_config_entry_device_only_allows_stale_devices(
    hass, location_data
):
    """Only stale Homely devices should be removable from the device registry."""
    config_entry = build_config_entry()
    config_entry.runtime_data = HomelyRuntimeData(
        coordinator=SimpleNamespace(data=location_data),
        access_token="access-token",
        refresh_token="refresh-token",
        expires_at=0,
        location_id=LOCATION_ID,
        last_data=location_data,
    )

    location_device = SimpleNamespace(
        identifiers={(DOMAIN, f"location_{LOCATION_ID}")},
        id="location-device",
    )
    active_device = SimpleNamespace(
        identifiers={(DOMAIN, location_data["devices"][0]["id"])},
        id="active-device",
    )
    stale_device = SimpleNamespace(
        identifiers={(DOMAIN, "stale-device-id")},
        id="stale-device",
    )
    foreign_device = SimpleNamespace(
        identifiers={("other", "device")},
        id="foreign-device",
    )

    assert (
        await async_remove_config_entry_device(hass, config_entry, location_device)
        is False
    )
    assert (
        await async_remove_config_entry_device(hass, config_entry, active_device)
        is False
    )
    assert (
        await async_remove_config_entry_device(hass, config_entry, stale_device) is True
    )
    assert (
        await async_remove_config_entry_device(hass, config_entry, foreign_device)
        is False
    )


async def test_async_unload_entry_disconnects_websocket_and_cleans_up(
    hass, location_data
):
    """Unload should disconnect websocket clients and remove runtime state."""
    config_entry = build_config_entry()
    fake_websocket = AsyncMock()
    config_entry.runtime_data = HomelyRuntimeData(
        coordinator=SimpleNamespace(data=location_data),
        access_token="access-token",
        refresh_token="refresh-token",
        expires_at=0,
        location_id=LOCATION_ID,
        last_data=location_data,
        websocket=fake_websocket,
    )

    with patch.object(
        hass.config_entries,
        "async_unload_platforms",
        AsyncMock(return_value=True),
    ):
        assert await async_unload_entry(hass, config_entry) is True

    fake_websocket.disconnect.assert_awaited_once()
    assert config_entry.runtime_data is None


async def test_async_unload_entry_returns_false_without_cleanup(hass, location_data):
    """Failed platform unload should keep runtime data intact."""
    config_entry = build_config_entry()
    fake_websocket = AsyncMock()
    config_entry.runtime_data = HomelyRuntimeData(
        coordinator=SimpleNamespace(data=location_data),
        access_token="access-token",
        refresh_token="refresh-token",
        expires_at=0,
        location_id=LOCATION_ID,
        last_data=location_data,
        websocket=fake_websocket,
    )

    with patch.object(
        hass.config_entries,
        "async_unload_platforms",
        AsyncMock(return_value=False),
    ):
        assert await async_unload_entry(hass, config_entry) is False

    fake_websocket.disconnect.assert_not_awaited()
    assert config_entry.runtime_data is not None


async def test_async_migrate_entry_moves_options_out_of_data(hass):
    """Legacy entries should migrate option-like values into entry.options."""
    config_entry = build_config_entry(
        data_overrides={
            CONF_HOME_ID: 1,
            CONF_SCAN_INTERVAL: 30,
            CONF_ENABLE_WEBSOCKET: True,
        },
        options={},
        version=1,
        include_default_options=False,
    )
    config_entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, config_entry) is True
    assert config_entry.version == 2
    assert config_entry.data[CONF_LOCATION_ID] == LOCATION_ID
    assert CONF_HOME_ID not in config_entry.data
    assert config_entry.options[CONF_HOME_ID] == 1
    assert config_entry.options[CONF_SCAN_INTERVAL] == 30
    assert config_entry.options[CONF_ENABLE_WEBSOCKET] is True


async def test_async_migrate_entry_sets_unique_id_from_location_when_missing(hass):
    """Migration should promote the location id to unique_id when needed."""
    config_entry = build_config_entry(
        unique_id=None,
        version=1,
        include_default_options=False,
    )
    config_entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, config_entry) is True
    assert config_entry.unique_id == LOCATION_ID


def test_startup_debug_logging_redacts_private_device_fields(location_data, caplog):
    """Startup payload logging should redact identifiers, labels and lock access."""
    features = location_data["devices"][2]["features"]
    features["pins"] = {"states": {"LastPinUsed": {"value": "synthetic-pin"}}}
    location_data["devices"].append("synthetic-unstructured-pin")

    with caplog.at_level(logging.DEBUG):
        _log_startup_device_payloads(location_data, "entry-1", LOCATION_ID)

    joined = "\n".join(record.getMessage() for record in caplog.records)
    assert "Bevegelse stue" not in joined
    assert "Floor 2 - Living room" not in joined
    assert "0015BC001A10CD0A" not in joined
    assert "synthetic-pin" not in joined
    assert "synthetic-unstructured-pin" not in joined
    assert "**REDACTED**" in joined
    assert features["pins"]["states"]["LastPinUsed"]["value"] == "synthetic-pin"


async def test_coordinator_update_method_polls_when_websocket_connected(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Connected websocket should still allow the daily API poll."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
        extra_patches=(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
        ),
    )
    runtime_data = config_entry.runtime_data
    runtime_data.websocket = SimpleNamespace(
        is_connected=lambda: True,
        status="Connected",
        status_reason="ready",
        update_token=lambda token: None,
    )

    with patch(
        "custom_components.homely.get_data_with_status",
        AsyncMock(return_value=(updated_location_data, 200)),
    ) as get_data_with_status:
        result = await runtime_data.coordinator.update_method()

    assert result["alarmState"] == "ARMED_AWAY"
    get_data_with_status.assert_awaited_once()


async def test_coordinator_update_method_forced_refresh_bypasses_websocket_skip(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """A forced API refresh should bypass websocket polling suppression once."""
    config_entry = build_config_entry(
        options={
            CONF_ENABLE_WEBSOCKET: True,
            CONF_POLL_WHEN_WEBSOCKET: False,
        }
    )
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
        extra_patches=(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
        ),
    )
    runtime_data = config_entry.runtime_data
    runtime_data.websocket = SimpleNamespace(
        is_connected=lambda: True,
        status="Connected",
        status_reason="ready",
        update_token=lambda token: None,
    )
    runtime_data.force_api_refresh_once = True

    with patch(
        "custom_components.homely.get_data_with_status",
        AsyncMock(return_value=(updated_location_data, 200)),
    ) as get_data_with_status:
        result = await runtime_data.coordinator.update_method()

    assert result["alarmState"] == "ARMED_AWAY"
    assert runtime_data.force_api_refresh_once is False
    get_data_with_status.assert_awaited_once()


async def test_coordinator_update_method_requests_websocket_reconnect_when_disconnected(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Polling should nudge websocket reconnects when the socket looks disconnected."""
    config_entry = build_config_entry(
        options={
            CONF_ENABLE_WEBSOCKET: True,
            CONF_POLL_WHEN_WEBSOCKET: False,
        }
    )
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
        extra_patches=(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
        ),
    )
    runtime_data = config_entry.runtime_data
    websocket = SimpleNamespace(
        is_connected=lambda: False,
        status="Disconnected",
        status_reason="network error: boom",
        request_reconnect=MagicMock(),
        update_token=lambda token: None,
    )
    runtime_data.websocket = websocket

    with patch(
        "custom_components.homely.get_data_with_status",
        AsyncMock(return_value=(updated_location_data, 200)),
    ) as get_data_with_status:
        result = await runtime_data.coordinator.update_method()

    assert result["alarmState"] == "ARMED_AWAY"
    websocket.request_reconnect.assert_called_once_with(
        "poll detected disconnected websocket"
    )
    get_data_with_status.assert_awaited_once()


async def test_coordinator_update_method_requests_reconnect_for_stale_connecting_websocket(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Polling should still nudge reconnects when status is stale Connecting."""
    config_entry = build_config_entry(
        options={
            CONF_ENABLE_WEBSOCKET: True,
            CONF_POLL_WHEN_WEBSOCKET: False,
        }
    )
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
        extra_patches=(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
        ),
    )
    runtime_data = config_entry.runtime_data
    websocket = SimpleNamespace(
        is_connected=lambda: False,
        status="Connecting",
        status_reason="stuck connect",
        request_reconnect=MagicMock(),
        update_token=lambda token: None,
    )
    runtime_data.websocket = websocket

    with patch(
        "custom_components.homely.get_data_with_status",
        AsyncMock(return_value=(updated_location_data, 200)),
    ):
        result = await runtime_data.coordinator.update_method()

    assert result["alarmState"] == "ARMED_AWAY"
    websocket.request_reconnect.assert_called_once_with(
        "poll detected disconnected websocket"
    )


async def test_coordinator_update_method_does_not_reconnect_live_engineio_websocket(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Polling should not reconnect a websocket with a live Engine.IO transport."""
    config_entry = build_config_entry(
        options={
            CONF_ENABLE_WEBSOCKET: True,
            CONF_POLL_WHEN_WEBSOCKET: False,
        }
    )
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
        extra_patches=(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
        ),
    )
    runtime_data = config_entry.runtime_data
    websocket = SimpleNamespace(
        is_connected=lambda: False,
        status="Connected",
        status_reason="event received",
        socket=SimpleNamespace(
            connected=False,
            eio=SimpleNamespace(state="connected"),
        ),
        request_reconnect=MagicMock(),
        update_token=MagicMock(),
    )
    runtime_data.websocket = websocket

    result = await runtime_data.coordinator.update_method()

    assert result == runtime_data.last_data
    websocket.request_reconnect.assert_not_called()


async def test_coordinator_update_method_swallow_websocket_reconnect_request_errors(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Polling should keep working even if websocket reconnect nudges fail."""
    config_entry = build_config_entry(
        options={
            CONF_ENABLE_WEBSOCKET: True,
            CONF_POLL_WHEN_WEBSOCKET: False,
        }
    )
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data
    runtime_data.websocket = SimpleNamespace(
        is_connected=lambda: False,
        status="Disconnected",
        status_reason="network error: boom",
        request_reconnect=MagicMock(side_effect=RuntimeError("boom")),
        update_token=lambda token: None,
    )

    with patch(
        "custom_components.homely.get_data_with_status",
        AsyncMock(return_value=(updated_location_data, 200)),
    ):
        result = await runtime_data.coordinator.update_method()

    assert result["alarmState"] == "ARMED_AWAY"


async def test_async_setup_entry_registers_websocket_watchdog_only(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """The websocket watchdog should be registered without the removed 6-hour fallback."""
    tracked_intervals: list[timedelta] = []

    def _capture_interval(_hass, _action, interval):
        tracked_intervals.append(interval)
        return lambda: None

    config_entry = build_config_entry()

    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
        extra_patches=(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
            patch(
                "custom_components.homely.websocket_runtime.async_track_time_interval",
                side_effect=_capture_interval,
            ),
        ),
    )

    assert tracked_intervals == [timedelta(minutes=1)]


@pytest.mark.parametrize("legacy_cache", [False, True])
async def test_startup_persists_snapshot_without_lock_access_data(
    hass, token_response, location_response, location_data, legacy_cache
):
    """New snapshots and previously saved snapshots omit lock access data."""
    from homeassistant.helpers.storage import Store

    snapshot = deepcopy(location_data)
    lock_features = snapshot["devices"][2]["features"]
    lock_features["PiNs"] = {"states": {"LastPinUsed": {"value": "synthetic-pin"}}}
    lock_features["lock"]["states"]["LastTagScanned"] = {"value": "synthetic-tag"}
    store = Store(hass, 1, f"homely.{LOCATION_ID}")
    if legacy_cache:
        await store.async_save(snapshot)

    entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        entry,
        token_response,
        location_response,
        location_data,
        snapshot,
        extra_patches=(
            patch(
                "custom_components.homely.get_data_with_status",
                AsyncMock(return_value=({}, 503) if legacy_cache else (snapshot, 200)),
            ),
        ),
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    saved = await store.async_load()
    assert saved is not None
    features = saved["devices"][2]["features"]
    assert "PiNs" not in features
    assert "LastTagScanned" not in features["lock"]["states"]
    assert features["lock"]["states"]["state"] == lock_features["lock"]["states"]["state"]
    assert "PiNs" in lock_features


async def test_async_setup_entry_polls_initially_even_with_cached_snapshot(
    hass,
    token_response,
    location_response,
    location_data,
):
    """Startup should attempt the API poll even when cached data exists."""
    from homeassistant.helpers.storage import Store

    _FakeHomelyWebSocket.reset()

    # Seed the per-location store as if a previous run had polled successfully.
    store: Store = Store(hass, 1, f"homely.{LOCATION_ID}")
    await store.async_save(location_data)

    config_entry = build_config_entry()
    config_entry.add_to_hass(hass)

    retry_delays: list[float] = []

    def _capture_retry_delay(_hass, delay, _action):
        retry_delays.append(delay)
        return lambda: None

    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "custom_components.homely.fetch_token_with_reason",
                AsyncMock(return_value=(token_response, None)),
            )
        )
        stack.enter_context(
            patch(
                "custom_components.homely.get_location_id",
                AsyncMock(return_value=location_response),
            )
        )
        get_data_with_status = stack.enter_context(
            patch(
                "custom_components.homely.get_data_with_status",
                AsyncMock(return_value=({}, 429)),
            )
        )
        stack.enter_context(
            patch.object(
                hass.config_entries,
                "async_forward_entry_setups",
                AsyncMock(return_value=None),
            )
        )
        stack.enter_context(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket)
        )
        stack.enter_context(
            patch(
                "custom_components.homely.coordinator_runtime.async_call_later",
                side_effect=_capture_retry_delay,
            )
        )
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    # Startup still polls /home; cache is used only because this poll failed.
    get_data_with_status.assert_awaited_once()
    runtime_data = config_entry.runtime_data
    assert runtime_data.last_data["devices"]
    assert runtime_data.coordinator.data == runtime_data.last_data
    assert retry_delays == [180]
    assert runtime_data.next_api_retry_status_code == 429
    assert runtime_data.next_api_retry_delay_seconds == 180


async def test_async_setup_entry_does_not_wait_for_api_when_cache_exists(
    hass,
    token_response,
    location_data,
    updated_location_data,
):
    """Cached entries should load while startup API synchronization runs."""
    from homeassistant.helpers.storage import Store

    store: Store = Store(hass, 1, f"homely.{LOCATION_ID}")
    await store.async_save(location_data)
    config_entry = build_config_entry()
    config_entry.add_to_hass(hass)
    api_started = asyncio.Event()
    release_api = asyncio.Event()

    async def _delayed_api_result(*_args):
        api_started.set()
        await release_api.wait()
        return updated_location_data, 200

    with (
        patch(
            "custom_components.homely.fetch_token_with_reason",
            AsyncMock(return_value=(token_response, None)),
        ),
        patch(
            "custom_components.homely.get_data_with_status",
            AsyncMock(side_effect=_delayed_api_result),
        ),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            AsyncMock(return_value=None),
        ),
        patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
    ):
        assert await asyncio.wait_for(
            hass.config_entries.async_setup(config_entry.entry_id), timeout=1
        )
        await asyncio.wait_for(api_started.wait(), timeout=1)
        assert config_entry.state is ConfigEntryState.LOADED
        assert config_entry.runtime_data.coordinator.data["name"] == location_data["name"]

        release_api.set()
        await hass.async_block_till_done()

    assert config_entry.runtime_data.coordinator.data == updated_location_data


async def test_async_setup_entry_does_not_confirm_cached_device_removal_from_one_poll(
    hass,
    token_response,
    location_response,
    location_data,
):
    """A restart must not bypass the two-snapshot device removal guard."""
    from homeassistant.helpers.storage import Store

    stored_data = deepcopy(location_data)
    removed_device_id = stored_data["devices"][-1]["id"]
    store: Store = Store(hass, 1, f"homely.{LOCATION_ID}")
    await store.async_save(stored_data)

    live_data = deepcopy(location_data)
    live_data["devices"] = live_data["devices"][:-1]
    config_entry = build_config_entry()
    config_entry.add_to_hass(hass)

    with (
        patch(
            "custom_components.homely.fetch_token_with_reason",
            AsyncMock(return_value=(token_response, None)),
        ),
        patch(
            "custom_components.homely.get_location_id",
            AsyncMock(return_value=location_response),
        ),
        patch(
            "custom_components.homely.get_data_with_status",
            AsyncMock(return_value=(live_data, 200)),
        ),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            AsyncMock(return_value=None),
        ),
        patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    runtime_data = config_entry.runtime_data
    assert removed_device_id in _device_id_snapshot(runtime_data.last_data)
    assert runtime_data.pending_removed_device_ids == {removed_device_id}
    assert runtime_data.pending_removal_confirmations == 1


async def test_async_setup_entry_loads_without_initial_poll_when_api_broken(
    hass,
    token_response,
    location_response,
):
    """A broken /home API must not block setup when the websocket can carry alarm state."""
    _FakeHomelyWebSocket.reset()

    config_entry = build_config_entry(
        options={
            CONF_ENABLE_WEBSOCKET: True,
            CONF_POLL_WHEN_WEBSOCKET: True,
        }
    )
    config_entry.add_to_hass(hass)

    with ExitStack() as stack:
        retry_delays: list[float] = []

        def _capture_retry_delay(_hass, delay, _action):
            retry_delays.append(delay)
            return lambda: None

        stack.enter_context(
            patch(
                "custom_components.homely.fetch_token_with_reason",
                AsyncMock(return_value=(token_response, None)),
            )
        )
        stack.enter_context(
            patch(
                "custom_components.homely.get_location_id",
                AsyncMock(return_value=location_response),
            )
        )
        stack.enter_context(
            patch(
                "custom_components.homely.get_data_with_status",
                AsyncMock(return_value=(None, 500)),
            )
        )
        stack.enter_context(
            patch.object(
                hass.config_entries,
                "async_forward_entry_setups",
                AsyncMock(return_value=None),
            )
        )
        stack.enter_context(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket)
        )
        stack.enter_context(
            patch(
                "custom_components.homely.coordinator_runtime.async_call_later",
                side_effect=_capture_retry_delay,
            )
        )
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.LOADED
    runtime_data = config_entry.runtime_data
    # No usable data yet: entities are seeded empty and the alarm panel reports unknown.
    assert runtime_data.coordinator.data == {}
    assert runtime_data.coordinator.data is runtime_data.last_data
    # The initial poll failed, so the API is not confirmed reachable: the
    # "Cloud API connection" sensor must read disconnected from the start.
    assert runtime_data.api_available is False

    # A websocket alarm event populates alarm state without any API poll.
    ws = _FakeHomelyWebSocket.instances[0]
    ws.on_data_update(
        {"type": "alarm-state-changed", "data": {"alarmState": "ARMED_AWAY"}}
    )
    assert runtime_data.coordinator.data["alarmState"] == "ARMED_AWAY"


async def test_coordinator_poll_failure_keeps_data_when_websocket_connected(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """A failing /home poll must not drop entities while the websocket is connected."""
    _FakeHomelyWebSocket.reset()
    config_entry = build_config_entry(
        options={
            CONF_ENABLE_WEBSOCKET: True,
            CONF_POLL_WHEN_WEBSOCKET: True,
        }
    )
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
        extra_patches=(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
        ),
    )

    runtime_data = config_entry.runtime_data
    coordinator = runtime_data.coordinator
    ws = _FakeHomelyWebSocket.instances[0]
    ws.connected = True
    baseline = coordinator.data

    with patch(
        "custom_components.homely.get_data_with_status",
        AsyncMock(return_value=(None, 500)),
    ):
        await coordinator.async_refresh()

    assert coordinator.last_update_success is True
    assert coordinator.data == baseline
    assert runtime_data.api_available is False


async def test_coordinator_transport_failure_uses_fresh_cache_without_websocket(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """A network failure should not discard a fresh snapshot when websocket is down."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data
    runtime_data.websocket = None
    baseline = runtime_data.last_data

    with patch(
        "custom_components.homely.get_data_with_status",
        AsyncMock(return_value=(None, None)),
    ):
        result = await runtime_data.coordinator.update_method()

    assert result is baseline
    assert runtime_data.api_available is False
    assert runtime_data.last_api_poll_status == "failed"
    assert runtime_data.next_api_retry_delay_seconds == 180


async def test_coordinator_invalid_success_payload_uses_cache_and_skips_topology_reload(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """HTTP 200 is not enough when the location payload omits its device list."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data
    runtime_data.websocket = None
    baseline = runtime_data.last_data

    with (
        patch(
            "custom_components.homely.get_data_with_status",
            AsyncMock(
                return_value=(
                    {"locationId": LOCATION_ID, "name": "Incomplete"},
                    200,
                )
            ),
        ),
        patch.object(
            hass.config_entries,
            "async_reload",
            AsyncMock(return_value=True),
        ) as async_reload,
    ):
        result = await runtime_data.coordinator.update_method()
        await hass.async_block_till_done()

    assert result is baseline
    assert runtime_data.last_api_poll_status_code == 200
    assert "invalid location payload" in (runtime_data.last_api_poll_detail or "")
    async_reload.assert_not_awaited()


async def test_async_setup_entry_websocket_watchdog_forces_api_poll(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """A watchdog-detected websocket failure should force an API poll once."""
    periodic_callbacks: list[tuple[timedelta, Callable[[object | None], None]]] = []

    def _capture_interval(_hass, action, _interval):
        periodic_callbacks.append((_interval, action))
        return lambda: None

    _FakeHomelyWebSocket.reset()
    config_entry = build_config_entry()

    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
        extra_patches=(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
            patch(
                "custom_components.homely.websocket_runtime.async_track_time_interval",
                side_effect=_capture_interval,
            ),
        ),
    )

    runtime_data = config_entry.runtime_data
    assert len(periodic_callbacks) == 1
    assert runtime_data.websocket is _FakeHomelyWebSocket.instances[0]
    watchdog_callback = next(
        action
        for interval, action in periodic_callbacks
        if interval == timedelta(minutes=1)
    )
    runtime_data.websocket.connected = False

    with patch(
        "custom_components.homely.get_data_with_status",
        AsyncMock(return_value=(updated_location_data, 200)),
    ) as get_data_with_status, patch(
        "custom_components.homely.websocket_runtime.asyncio.sleep",
        AsyncMock(return_value=None),
    ):
        watchdog_callback(None)
        await hass.async_block_till_done()

    get_data_with_status.assert_awaited_once()
    assert runtime_data.force_api_refresh_once is False


async def test_han_watchdog_refreshes_silent_meter_but_not_alarm_only(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Only a stale online HAN demand sensor should prompt an early /home poll."""
    callbacks = []

    def capture_interval(_hass, action, _interval):
        callbacks.append(action)
        return lambda: None

    _FakeHomelyWebSocket.reset()
    config_entry = build_config_entry(options={CONF_ENABLE_WEBSOCKET: True})
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
        extra_patches=(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
            patch(
                "custom_components.homely.websocket_runtime.async_track_time_interval",
                side_effect=capture_interval,
            ),
        ),
    )
    runtime_data = config_entry.runtime_data
    runtime_data.websocket.connected = True
    runtime_data.last_successful_poll_monotonic = time.monotonic() - 7200
    watchdog = callbacks[0]
    han_id = location_data["devices"][4]["id"]
    offline_snapshot = deepcopy(updated_location_data)
    offline_snapshot["devices"][4]["online"] = False

    with patch(
        "custom_components.homely.get_data_with_status",
        AsyncMock(return_value=(offline_snapshot, 200)),
    ) as get_data:
        runtime_data.last_data["devices"] = runtime_data.last_data["devices"][:4]
        watchdog(None)
        await hass.async_block_till_done()
        get_data.assert_not_awaited()

        runtime_data.last_data["devices"] = deepcopy(location_data["devices"])
        runtime_data.websocket.on_data_update(
            {
                "type": "device-state-changed",
                "data": {
                    "deviceId": han_id,
                    "change": {
                        "feature": "metering",
                        "stateName": "demand",
                        "value": 105,
                    },
                },
            }
        )
        assert han_id in runtime_data.han_demand_last_event_monotonic
        watchdog(None)
        await hass.async_block_till_done()
        get_data.assert_not_awaited()

        runtime_data.han_demand_last_event_monotonic[han_id] = time.monotonic() - 7200
        watchdog(None)
        await hass.async_block_till_done()
        get_data.assert_awaited_once()
        assert runtime_data.last_data["devices"][4]["online"] is False

        runtime_data.last_data["devices"][4]["online"] = True
        watchdog(None)
        await hass.async_block_till_done()
        get_data.assert_awaited_once()

        # Other device traffic must not make the silent meter look fresh.
        runtime_data.websocket.on_data_update(
            {
                "type": "device-state-changed",
                "data": {
                    "deviceId": location_data["devices"][0]["id"],
                    "change": {
                        "feature": "diagnostic",
                        "stateName": "networklinkstrength",
                        "value": 75,
                    },
                },
            }
        )
        runtime_data.han_refresh_last_attempt_monotonic -= 6 * 60 * 60 + 1
        runtime_data.last_successful_poll_monotonic -= 6 * 60 * 60 + 1
        watchdog(None)
        await hass.async_block_till_done()
        assert get_data.await_count == 2

        # If a queued task never starts (for example during unload), it must
        # not consume the cooldown or block the next eligible check.
        runtime_data.force_api_refresh_once = False
        runtime_data.han_refresh_last_attempt_monotonic = float("-inf")
        runtime_data.last_successful_poll_monotonic -= 6 * 60 * 60 + 1
        runtime_data.last_data["devices"][4]["online"] = True

        def drop_task(_hass, coroutine, _name):
            coroutine.close()

        with patch.object(
            config_entry, "async_create_background_task", side_effect=drop_task
        ) as create_task:
            watchdog(None)
            create_task.assert_called_once()
        assert runtime_data.han_refresh_last_attempt_monotonic == float("-inf")


async def test_han_watchdog_respects_offline_and_api_retry(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """A known offline HAN or pending API retry must not add more API traffic."""
    callbacks = []

    def capture_interval(_hass, action, _interval):
        callbacks.append(action)
        return lambda: None

    _FakeHomelyWebSocket.reset()
    config_entry = build_config_entry(options={CONF_ENABLE_WEBSOCKET: True})
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
        extra_patches=(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
            patch(
                "custom_components.homely.websocket_runtime.async_track_time_interval",
                side_effect=capture_interval,
            ),
        ),
    )
    runtime_data = config_entry.runtime_data
    runtime_data.websocket.connected = True
    runtime_data.last_successful_poll_monotonic = time.monotonic() - 7200
    watchdog = callbacks[0]
    han = runtime_data.last_data["devices"][4]

    with patch(
        "custom_components.homely.get_data_with_status",
        AsyncMock(return_value=(updated_location_data, 200)),
    ) as get_data:
        han["online"] = False
        watchdog(None)
        await hass.async_block_till_done()
        get_data.assert_not_awaited()

        han["online"] = True
        runtime_data.api_retry_unsub = lambda: None
        watchdog(None)
        await hass.async_block_till_done()
        get_data.assert_not_awaited()

        runtime_data.api_retry_unsub = None
        runtime_data.poll_backoff_until_monotonic = time.monotonic() + 300
        watchdog(None)
        await hass.async_block_till_done()
        get_data.assert_not_awaited()

        runtime_data.poll_backoff_until_monotonic = float("-inf")
        watchdog(None)
        await hass.async_block_till_done()
        get_data.assert_awaited_once()


async def test_async_setup_entry_websocket_watchdog_requests_fast_reconnect(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """The websocket watchdog should recover silent disconnects before the next poll."""
    periodic_callbacks: list[tuple[timedelta, Callable[[object | None], None]]] = []

    def _capture_interval(_hass, action, interval):
        periodic_callbacks.append((interval, action))
        return lambda: None

    _FakeHomelyWebSocket.reset()
    config_entry = build_config_entry(options={CONF_ENABLE_WEBSOCKET: True})

    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
        extra_patches=(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
            patch(
                "custom_components.homely.websocket_runtime.async_track_time_interval",
                side_effect=_capture_interval,
            ),
        ),
    )

    runtime_data = config_entry.runtime_data
    websocket = _FakeHomelyWebSocket.instances[0]
    runtime_data.coordinator.async_update_listeners = MagicMock()
    listener = MagicMock()
    runtime_data.ws_status_listeners.append(listener)

    websocket.connected = False
    websocket.status = "Connected"
    websocket.status_reason = None

    watchdog_callback = next(
        action
        for interval, action in periodic_callbacks
        if interval == timedelta(minutes=1)
    )
    with patch(
        "custom_components.homely.get_data_with_status",
        AsyncMock(return_value=(updated_location_data, 200)),
    ), patch(
        "custom_components.homely.websocket_runtime.asyncio.sleep",
        AsyncMock(return_value=None),
    ):
        watchdog_callback(None)
        await hass.async_block_till_done()

    reason = "watchdog detected disconnected websocket without disconnect callback"
    assert websocket.request_reconnect_calls[0] == reason
    assert runtime_data.last_disconnect_reason == reason
    assert runtime_data.ws_watchdog_last_reason == reason
    assert runtime_data.ws_watchdog_last_action_at is not None
    assert runtime_data.coordinator.async_update_listeners.call_count >= 1
    assert listener.call_count >= 1

    with patch(
        "custom_components.homely.get_data_with_status",
        AsyncMock(return_value=(updated_location_data, 200)),
    ), patch(
        "custom_components.homely.websocket_runtime.asyncio.sleep",
        AsyncMock(return_value=None),
    ):
        watchdog_callback(None)
        await hass.async_block_till_done()
    assert websocket.request_reconnect_calls.count(reason) == 1

    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()


async def test_coordinator_update_method_uses_cached_data_on_transient_error(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Transient HTTP errors should keep cached data instead of failing hard."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data

    with patch(
        "custom_components.homely.get_data_with_status",
        AsyncMock(return_value=(None, 503)),
    ):
        result = await runtime_data.coordinator.update_method()

    assert result == runtime_data.last_data


def test_poll_backoff_schedule_advances_and_resets():
    """Backoff should grow through the schedule, cap, and reset cleanly."""
    from custom_components.homely.coordinator_runtime import (
        _POLL_BACKOFF_SCHEDULE_SECONDS,
        _reset_poll_backoff,
        _schedule_poll_backoff,
    )

    runtime = SimpleNamespace(
        poll_backoff_level=0,
        poll_backoff_until_monotonic=float("-inf"),
    )

    delays = [
        _schedule_poll_backoff(runtime, now=1000.0)
        for _ in range(len(_POLL_BACKOFF_SCHEDULE_SECONDS) + 2)
    ]

    assert delays[: len(_POLL_BACKOFF_SCHEDULE_SECONDS)] == list(
        _POLL_BACKOFF_SCHEDULE_SECONDS
    )
    # Caps at the final (6 hour) delay instead of growing unbounded.
    assert delays[-1] == _POLL_BACKOFF_SCHEDULE_SECONDS[-1]
    assert (
        runtime.poll_backoff_until_monotonic
        == 1000.0 + _POLL_BACKOFF_SCHEDULE_SECONDS[-1]
    )

    _reset_poll_backoff(runtime)
    assert runtime.poll_backoff_level == 0
    assert runtime.poll_backoff_until_monotonic == float("-inf")


async def test_coordinator_backs_off_polling_after_failure_while_websocket_connected(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """A failed poll while the websocket is healthy should back off the next poll."""
    _FakeHomelyWebSocket.reset()
    config_entry = build_config_entry(
        options={CONF_ENABLE_WEBSOCKET: True, CONF_POLL_WHEN_WEBSOCKET: True}
    )
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
        extra_patches=(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
        ),
    )
    runtime_data = config_entry.runtime_data
    websocket = _FakeHomelyWebSocket.instances[0]
    websocket.connected = True  # healthy ws carries live data

    retry_delays: list[float] = []

    def _capture_retry_delay(_hass, delay, _action):
        retry_delays.append(delay)
        return lambda: None

    getter = AsyncMock(return_value=(None, 503))
    with (
        patch("custom_components.homely.get_data_with_status", getter),
        patch(
            "custom_components.homely.coordinator_runtime.async_call_later",
            side_effect=_capture_retry_delay,
        ),
    ):
        first = await runtime_data.coordinator.update_method()
        # Backoff window is now in the future, so the next poll skips the API.
        second = await runtime_data.coordinator.update_method()

    assert first == runtime_data.last_data
    assert second == runtime_data.last_data
    assert runtime_data.poll_backoff_level == 1  # only the first failure advanced it
    assert getter.await_count == 1  # the second poll did not hit the API
    assert retry_delays == [180]
    assert runtime_data.next_api_retry_status_code == 503
    assert runtime_data.next_api_retry_delay_seconds == 180

    # A forced refresh bypasses the backoff; a success resets it.
    runtime_data.force_api_refresh_once = True
    with patch(
        "custom_components.homely.get_data_with_status",
        AsyncMock(return_value=(updated_location_data, 200)),
    ):
        recovered = await runtime_data.coordinator.update_method()

    assert recovered["alarmState"] == "ARMED_AWAY"
    assert runtime_data.poll_backoff_level == 0
    assert runtime_data.poll_backoff_until_monotonic == float("-inf")
    assert runtime_data.next_api_retry_at is None
    assert runtime_data.next_api_retry_status_code is None
    assert runtime_data.next_api_retry_delay_seconds is None


async def test_coordinator_update_method_logs_unavailable_once_and_back_once(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
    caplog,
):
    """Transient API failures should log once until the API is reachable again."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data

    with caplog.at_level(logging.INFO):
        with patch(
            "custom_components.homely.get_data_with_status",
            AsyncMock(return_value=(None, 503)),
        ):
            first = await runtime_data.coordinator.update_method()
            second = await runtime_data.coordinator.update_method()

        with patch(
            "custom_components.homely.get_data_with_status",
            AsyncMock(return_value=(updated_location_data, 200)),
        ):
            runtime_data.force_api_refresh_once = True
            recovered = await runtime_data.coordinator.update_method()

    assert first == runtime_data.last_data
    assert second == runtime_data.last_data
    assert recovered["alarmState"] == "ARMED_AWAY"
    assert runtime_data.api_available is True

    info_messages = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.INFO
    ]
    assert (
        sum(
            "Polling API request failed with status=503" in message
            for message in info_messages
        )
        == 1
    )
    assert (
        sum("Homely API is reachable again" in message for message in info_messages)
        == 1
    )


async def test_websocket_debug_logging_redacts_event_payloads(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
    caplog,
):
    """Websocket debug logging should not leak raw names or device identifiers."""
    _FakeHomelyWebSocket.reset()
    config_entry = build_config_entry(options={CONF_ENABLE_WEBSOCKET: True})

    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
        extra_patches=(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
        ),
    )

    ws = _FakeHomelyWebSocket.instances[0]
    event = {
        "type": "device-state-changed",
        "data": {
            "deviceId": location_data["devices"][0]["id"],
            "name": location_data["devices"][0]["name"],
            "gatewayId": "gw-1",
            "rootLocationId": LOCATION_ID,
            "modelId": "model-1",
            "change": {
                "feature": "battery",
                "stateName": "low",
                "value": True,
            },
        },
    }

    with caplog.at_level(logging.DEBUG):
        ws.on_data_update(event)

    websocket_messages = [
        record.getMessage()
        for record in caplog.records
        if "WebSocket event payload" in record.getMessage()
        or "Applied websocket device update" in record.getMessage()
    ]
    joined = "\n".join(websocket_messages)
    assert location_data["devices"][0]["id"] not in joined
    assert location_data["devices"][0]["name"] not in joined
    assert LOCATION_ID not in joined
    assert "gw-1" not in joined
    assert "model-1" not in joined
    assert "**REDACTED**" in joined


async def test_websocket_debug_logging_redacts_lock_access_changes(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
    caplog,
):
    """Websocket logs should redact both incoming and previous access values."""
    _FakeHomelyWebSocket.reset()
    config_entry = build_config_entry(options={CONF_ENABLE_WEBSOCKET: True})
    lock_device = updated_location_data["devices"][2]
    lock_device["features"]["pins"] = {
        "states": {"pinSlots": {"value": "synthetic-old-pin"}}
    }
    lock_device["features"]["lock"]["states"]["LastTagScanned"] = {
        "value": "synthetic-old-tag"
    }
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    event = {
        "event": "event",
        "args": [
            {
                "type": "device-state-changed",
                "data": {
                    "deviceId": lock_device["id"],
                    "changes": [
                        {
                            "feature": "pins",
                            "stateName": "pinSlots",
                            "value": "synthetic-new-pin",
                        },
                        {
                            "feature": "lock",
                            "stateName": "LastTagScanned",
                            "value": "synthetic-new-tag",
                        },
                        {"feature": "battery", "stateName": "voltage", "value": 7.25},
                    ],
                },
            }
        ],
    }

    with caplog.at_level(logging.DEBUG):
        _FakeHomelyWebSocket.instances[0].on_data_update(event)

    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("custom_components.homely")
    ]
    raw = [m for m in messages if m.startswith("WebSocket event payload")]
    applied = [m for m in messages if m.startswith("Applied websocket device update")]
    assert raw
    assert len(applied) == 3
    for message in raw + applied:
        for marker in ("synthetic-old-", "synthetic-new-"):
            assert marker not in message
    assert any("value=7.25" in message for message in applied)
    states = config_entry.runtime_data.last_data["devices"][2]["features"]
    assert states["pins"]["states"]["pinSlots"]["value"] == "synthetic-new-pin"
    assert states["lock"]["states"]["LastTagScanned"]["value"] == "synthetic-new-tag"


def test_debug_redaction_is_case_insensitive():
    """Debug redaction should catch known identifier keys regardless of casing."""
    payload = {
        "GatewayID": "gw-1",
        "RootLocationID": LOCATION_ID,
        "ModelID": "model-1",
        "nested": {"UserID": "user-1"},
    }

    assert _redact_for_debug_logging(payload) == {
        "GatewayID": "**REDACTED**",
        "RootLocationID": "**REDACTED**",
        "ModelID": "**REDACTED**",
        "nested": {"UserID": "**REDACTED**"},
    }


async def test_coordinator_update_method_tracks_new_devices_without_reload(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """New devices are added dynamically by the platforms, not by reloading."""
    config_entry = build_config_entry()
    changed_data = deepcopy(updated_location_data)
    changed_data["devices"].append(
        {
            "id": "new-device-id",
            "name": "Ny sensor",
            "modelName": "Alarm Motion Sensor 2",
            "online": True,
            "features": {},
        }
    )
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data

    with patch.object(
        hass.config_entries,
        "async_reload",
        AsyncMock(return_value=True),
    ) as async_reload, patch(
        "custom_components.homely.get_data_with_status",
        AsyncMock(return_value=(changed_data, 200)),
    ):
        result = await runtime_data.coordinator.update_method()
        await hass.async_block_till_done()

    assert result["devices"][-1]["id"] == "new-device-id"
    assert "new-device-id" in runtime_data.tracked_device_ids
    assert "new-device-id" in _device_id_snapshot(runtime_data.last_data)
    async_reload.assert_not_awaited()


async def test_coordinator_requires_two_snapshots_before_device_removal(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """A single incomplete device list must not remove existing devices."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data
    removed_device = updated_location_data["devices"][-1]
    device_registry = dr.async_get(hass)
    registry_device = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={(DOMAIN, removed_device["id"])},
        name=removed_device["name"],
    )
    issue_registry = ir.async_get(hass)
    issue_id = missing_devices_issue_id(config_entry.entry_id)
    missing_device_data = deepcopy(updated_location_data)
    missing_device_data["devices"] = missing_device_data["devices"][:-1]

    get_data = AsyncMock(
        side_effect=[
            (deepcopy(missing_device_data), 200),
            (deepcopy(missing_device_data), 200),
        ]
    )
    with (
        patch(
            "custom_components.homely.get_data_with_status",
            get_data,
        ),
        patch.object(
            hass.config_entries,
            "async_reload",
            AsyncMock(return_value=True),
        ) as async_reload,
    ):
        first = await runtime_data.coordinator.update_method()
        assert removed_device["id"] in _device_id_snapshot(first)
        assert runtime_data.pending_removed_device_ids == {removed_device["id"]}
        async_reload.assert_not_awaited()
        assert issue_registry.async_get_issue(DOMAIN, issue_id) is None

        second = await runtime_data.coordinator.update_method()
        await hass.async_block_till_done()

    assert removed_device["id"] not in _device_id_snapshot(second)
    assert runtime_data.pending_removed_device_ids == set()
    async_reload.assert_not_awaited()
    issue = issue_registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.translation_key == "missing_devices"
    assert issue.translation_placeholders == {
        "count": "1",
        "devices": f"- {removed_device['name']}",
        "home": config_entry.title,
    }

    device_registry.async_remove_device(registry_device.id)
    await hass.async_block_till_done()
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


async def test_coordinator_update_method_refresh_invalid_auth_starts_reauth(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Explicit credential rejection should start reauth despite fresh cache."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data
    runtime_data.expires_at = 0

    with (
        patch(
            "custom_components.homely.fetch_refresh_token", AsyncMock(return_value=None)
        ),
        patch(
            "custom_components.homely.fetch_token_with_reason",
            AsyncMock(return_value=(None, "invalid_auth")),
        ),
        patch.object(config_entry, "async_start_reauth") as async_start_reauth,
    ):
        await runtime_data.coordinator.async_refresh()

    async_start_reauth.assert_called_once()
    assert async_start_reauth.call_args.args[0] is hass
    assert runtime_data.coordinator.last_update_success is False


async def test_coordinator_update_method_refresh_invalid_auth_with_stale_cache_starts_reauth(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Permanent credential rejection should also start reauth with stale cache."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data
    runtime_data.expires_at = 0
    runtime_data.websocket = None
    runtime_data.last_data_activity_monotonic = time.monotonic() - (8 * 24 * 60 * 60)

    with (
        patch(
            "custom_components.homely.fetch_refresh_token", AsyncMock(return_value=None)
        ),
        patch(
            "custom_components.homely.fetch_token_with_reason",
            AsyncMock(return_value=(None, "invalid_auth")),
        ),
    ):
        try:
            await runtime_data.coordinator.update_method()
        except ConfigEntryAuthFailed as err:
            assert "credentials were rejected" in str(err)
        else:
            raise AssertionError("Expected ConfigEntryAuthFailed")


async def test_coordinator_update_method_refreshes_via_full_login_and_updates_websocket(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Fallback full login should refresh runtime tokens and websocket token."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data
    runtime_data.expires_at = 0
    websocket = SimpleNamespace(
        is_connected=lambda: False,
        status="Disconnected",
        status_reason="stale token",
        sync_token=MagicMock(return_value="reconnect_if_disconnected"),
    )
    runtime_data.websocket = websocket
    new_tokens = {
        "access_token": "new-access-token",
        "refresh_token": "new-refresh-token",
        "expires_in": 3600,
    }

    with (
        patch(
            "custom_components.homely.fetch_refresh_token", AsyncMock(return_value=None)
        ),
        patch(
            "custom_components.homely.fetch_token_with_reason",
            AsyncMock(return_value=(new_tokens, None)),
        ),
        patch(
            "custom_components.homely.get_data_with_status",
            AsyncMock(return_value=(updated_location_data, 200)),
        ),
    ):
        previous_poll_at = runtime_data.last_successful_poll_at
        result = await runtime_data.coordinator.update_method()

    assert result["alarmState"] == "ARMED_AWAY"
    assert runtime_data.access_token == "new-access-token"
    assert runtime_data.refresh_token == "new-refresh-token"
    assert runtime_data.last_successful_poll_at is not None
    assert (
        previous_poll_at is None
        or runtime_data.last_successful_poll_at >= previous_poll_at
    )
    websocket.sync_token.assert_called_once_with("new-access-token")


async def test_coordinator_update_method_refresh_fallback_non_auth_failure_uses_cache(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
    caplog,
):
    """Fallback login failures should keep cached data during transient outages."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data
    runtime_data.expires_at = 0
    runtime_data.websocket = SimpleNamespace(
        is_connected=lambda: True,
        status="Connected",
        status_reason="ready",
        update_token=MagicMock(),
        disconnect=AsyncMock(),
    )
    runtime_data.last_data_activity_monotonic = time.monotonic() - 7200

    with (
        caplog.at_level(logging.DEBUG), patch(
            "custom_components.homely.fetch_refresh_token",
            AsyncMock(return_value=None),
        ),
        patch(
            "custom_components.homely.fetch_token_with_reason",
            AsyncMock(return_value=(None, "cannot_connect")),
        ),
    ):
        result = await runtime_data.coordinator.update_method()

    assert result == runtime_data.last_data
    assert runtime_data.api_available is False
    assert runtime_data.ws_status == "Connected"
    assert runtime_data.ws_status_reason == "ready"
    joined = "\n".join(record.getMessage() for record in caplog.records)
    assert "Fallback full login returned no usable token" in joined
    assert "kind=homely_unavailable" in joined
    assert "login_reason=cannot_connect" in joined
    assert "websocket_connected=True" in joined


async def test_coordinator_update_method_refresh_exception_uses_cache(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
    caplog,
):
    """Refresh request exceptions should keep cached data during network issues."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data
    runtime_data.expires_at = 0

    with caplog.at_level(logging.DEBUG), patch(
        "custom_components.homely.fetch_refresh_token",
        AsyncMock(side_effect=RuntimeError("network down")),
    ):
        result = await runtime_data.coordinator.update_method()

    assert result == runtime_data.last_data
    assert runtime_data.api_available is False
    assert "Token refresh request raised during background refresh" in "\n".join(
        record.getMessage() for record in caplog.records
    )


async def test_coordinator_update_method_keeps_old_cache_without_websocket(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """API failures should keep old cached data even when websocket is down."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data
    runtime_data.expires_at = 0
    runtime_data.websocket = None
    runtime_data.last_data_activity_monotonic = time.monotonic() - (8 * 24 * 60 * 60)

    with (
        patch(
            "custom_components.homely.fetch_refresh_token", AsyncMock(return_value=None)
        ),
        patch(
            "custom_components.homely.fetch_token_with_reason",
            AsyncMock(return_value=(None, "cannot_connect")),
        ),
    ):
        result = await runtime_data.coordinator.update_method()

    assert result == runtime_data.last_data
    assert runtime_data.api_available is False


async def test_coordinator_update_method_invalid_refresh_payload_keeps_old_cache(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Invalid refresh payloads should retain the last valid cached snapshot."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data
    runtime_data.expires_at = 0
    runtime_data.websocket = None
    runtime_data.last_data_activity_monotonic = time.monotonic() - (8 * 24 * 60 * 60)

    with (
        patch(
            "custom_components.homely.fetch_refresh_token",
            AsyncMock(return_value={"access_token": "access-only"}),
        ),
        patch(
            "custom_components.homely.fetch_token_with_reason",
            AsyncMock(return_value=(None, "cannot_connect")),
        ),
    ):
        result = await runtime_data.coordinator.update_method()

    assert result == runtime_data.last_data
    assert runtime_data.api_available is False


async def test_coordinator_update_method_full_login_missing_fields_raises_update_failed(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Fallback login without required fields should fail."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data
    runtime_data.expires_at = 0

    with (
        patch(
            "custom_components.homely.fetch_refresh_token", AsyncMock(return_value=None)
        ),
        patch(
            "custom_components.homely.fetch_token_with_reason",
            AsyncMock(return_value=({"access_token": "new-access-token"}, None)),
        ),
    ):
        try:
            await runtime_data.coordinator.update_method()
        except UpdateFailed:
            pass
        else:
            raise AssertionError("Expected UpdateFailed")


async def test_coordinator_update_method_refresh_response_missing_fields_falls_back_to_full_login(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Broken refresh responses should retry full login instead of failing hard."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data
    runtime_data.expires_at = 0
    websocket = SimpleNamespace(
        is_connected=lambda: False,
        status="Disconnected",
        status_reason="stale token",
        sync_token=MagicMock(return_value="reconnect_if_disconnected"),
    )
    runtime_data.websocket = websocket
    new_tokens = {
        "access_token": "new-access-token",
        "refresh_token": "new-refresh-token",
        "expires_in": 3600,
    }

    with (
        patch(
            "custom_components.homely.fetch_refresh_token",
            AsyncMock(return_value={"access_token": "access-only"}),
        ),
        patch(
            "custom_components.homely.fetch_token_with_reason",
            AsyncMock(return_value=(new_tokens, None)),
        ),
        patch(
            "custom_components.homely.get_data_with_status",
            AsyncMock(return_value=(updated_location_data, 200)),
        ),
    ):
        result = await runtime_data.coordinator.update_method()

    assert result["alarmState"] == "ARMED_AWAY"
    assert runtime_data.access_token == "new-access-token"
    assert runtime_data.refresh_token == "new-refresh-token"
    websocket.sync_token.assert_called_once_with("new-access-token")


async def test_coordinator_update_method_refresh_response_invalid_expires_uses_cache(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
    caplog,
):
    """Invalid refresh expiry should use the same cache fallback as other refresh failures."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data
    runtime_data.expires_at = 0
    runtime_data.websocket = SimpleNamespace(
        is_connected=lambda: True,
        status="Connected",
        status_reason="ready",
        update_token=MagicMock(),
    )

    with (
        caplog.at_level(logging.WARNING), patch(
            "custom_components.homely.fetch_refresh_token",
            AsyncMock(
                return_value={
                    "access_token": "new-access-token",
                    "refresh_token": "new-refresh-token",
                    "expires_in": "bad",
                }
            ),
        ),
        patch(
            "custom_components.homely.fetch_token_with_reason",
            AsyncMock(return_value=(None, "cannot_connect")),
        ),
    ):
        result = await runtime_data.coordinator.update_method()

    assert result == runtime_data.last_data
    assert runtime_data.api_available is False
    joined = "\n".join(record.getMessage() for record in caplog.records)
    assert "Token refresh returned invalid expires_in; trying full login" in joined
    assert "kind=malformed_auth_response" in joined
    assert "invalid_expires_in" in joined
    assert "Please open a GitHub issue if this keeps happening." in joined


async def test_coordinator_update_method_logs_safe_refresh_failure_details(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
    caplog,
):
    """Refresh failure logs should omit response content."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data
    runtime_data.expires_at = 0
    runtime_data.websocket = SimpleNamespace(
        is_connected=lambda: True,
        status="Connected",
        status_reason="ready",
        update_token=MagicMock(),
        disconnect=AsyncMock(),
    )
    session = _FakeSession(
        post_response=_FakeResponse(
            status=200, json_data={"access_token": "synthetic-refresh-response-value"}
        )
    )

    with (
        caplog.at_level(logging.WARNING),
        patch("custom_components.homely.api.async_get_clientsession", return_value=session),
        patch(
            "custom_components.homely.fetch_token_with_reason",
            AsyncMock(return_value=(None, "cannot_connect")),
        ),
    ):
        result = await runtime_data.coordinator.update_method()

    assert result == runtime_data.last_data
    joined = "\n".join(record.getMessage() for record in caplog.records)
    assert "kind=malformed_auth_response" in joined
    assert "reason=invalid_payload" in joined
    assert "status=200" in joined
    assert "body_preview=" not in joined
    assert "synthetic-refresh-response-value" not in joined
    assert "Please open a GitHub issue if this keeps happening." in joined


async def test_coordinator_update_method_refreshes_token_in_place(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """A successful refresh response should update runtime tokens directly."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data
    runtime_data.expires_at = 0
    websocket = SimpleNamespace(
        is_connected=lambda: False,
        status="Disconnected",
        status_reason="expired token",
        sync_token=MagicMock(return_value="reconnect_if_disconnected"),
    )
    runtime_data.websocket = websocket

    with (
        patch(
            "custom_components.homely.fetch_refresh_token",
            AsyncMock(
                return_value={
                    "access_token": "refreshed-access-token",
                    "refresh_token": "refreshed-refresh-token",
                    "expires_in": 1800,
                }
            ),
        ),
        patch(
            "custom_components.homely.get_data_with_status",
            AsyncMock(return_value=(updated_location_data, 200)),
        ),
    ):
        result = await runtime_data.coordinator.update_method()

    assert result["alarmState"] == "ARMED_AWAY"
    assert runtime_data.access_token == "refreshed-access-token"
    assert runtime_data.refresh_token == "refreshed-refresh-token"
    websocket.sync_token.assert_called_once_with("refreshed-access-token")


async def test_coordinator_update_method_refreshes_connected_websocket_without_reconnect(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Healthy websocket sessions should not be nudged during token refresh."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data
    runtime_data.expires_at = 0
    websocket = SimpleNamespace(
        is_connected=lambda: True,
        status="Connected",
        status_reason="ready",
        sync_token=MagicMock(return_value="no_reconnect"),
    )
    runtime_data.websocket = websocket

    with (
        patch(
            "custom_components.homely.fetch_refresh_token",
            AsyncMock(
                return_value={
                    "access_token": "connected-access-token",
                    "refresh_token": "connected-refresh-token",
                    "expires_in": 1800,
                }
            ),
        ),
        patch(
            "custom_components.homely.get_data_with_status",
            AsyncMock(return_value=(updated_location_data, 200)),
        ),
    ):
        result = await runtime_data.coordinator.update_method()

    assert result["alarmState"] == "ARMED_AWAY"
    assert runtime_data.access_token == "connected-access-token"
    assert runtime_data.refresh_token == "connected-refresh-token"
    websocket.sync_token.assert_called_once_with("connected-access-token")


async def test_coordinator_update_method_refreshes_engineio_connected_websocket_without_reconnect(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Token refresh should not nudge reconnect if the Engine.IO transport is alive."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data
    runtime_data.expires_at = 0
    websocket = SimpleNamespace(
        is_connected=lambda: False,
        status="Connected",
        status_reason="event received",
        socket=SimpleNamespace(
            connected=False,
            eio=SimpleNamespace(state="connected"),
        ),
        sync_token=MagicMock(return_value="no_reconnect"),
    )
    runtime_data.websocket = websocket

    with (
        patch(
            "custom_components.homely.fetch_refresh_token",
            AsyncMock(
                return_value={
                    "access_token": "engineio-access-token",
                    "refresh_token": "engineio-refresh-token",
                    "expires_in": 1800,
                }
            ),
        ),
        patch(
            "custom_components.homely.get_data_with_status",
            AsyncMock(return_value=(updated_location_data, 200)),
        ),
    ):
        result = await runtime_data.coordinator.update_method()

    assert result["alarmState"] == "ARMED_AWAY"
    assert runtime_data.access_token == "engineio-access-token"
    assert runtime_data.refresh_token == "engineio-refresh-token"
    websocket.sync_token.assert_called_once_with("engineio-access-token")


async def test_coordinator_update_method_refreshes_token_with_legacy_websocket_api(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Legacy websocket clients without reconnect kwargs should still be updated."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data
    runtime_data.expires_at = 0

    class _LegacyWebSocket:
        def __init__(self) -> None:
            self.tokens: list[str] = []
            self.status = "Disconnected"
            self.status_reason = "expired token"

        def is_connected(self) -> bool:
            return False

        def update_token(self, token: str) -> None:
            self.tokens.append(token)

    websocket = _LegacyWebSocket()
    runtime_data.websocket = websocket

    with (
        patch(
            "custom_components.homely.fetch_refresh_token",
            AsyncMock(
                return_value={
                    "access_token": "legacy-access-token",
                    "refresh_token": "legacy-refresh-token",
                    "expires_in": 1800,
                }
            ),
        ),
        patch(
            "custom_components.homely.get_data_with_status",
            AsyncMock(return_value=(updated_location_data, 200)),
        ),
    ):
        result = await runtime_data.coordinator.update_method()

    assert result["alarmState"] == "ARMED_AWAY"
    assert websocket.tokens == ["legacy-access-token"]


async def test_coordinator_update_method_full_login_invalid_expires_raises_update_failed(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Fallback login with invalid expiry should fail."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data
    runtime_data.expires_at = 0

    with (
        patch(
            "custom_components.homely.fetch_refresh_token", AsyncMock(return_value=None)
        ),
        patch(
            "custom_components.homely.fetch_token_with_reason",
            AsyncMock(
                return_value=(
                    {
                        "access_token": "new-access-token",
                        "refresh_token": "new-refresh-token",
                        "expires_in": "bad",
                    },
                    None,
                )
            ),
        ),
    ):
        try:
            await runtime_data.coordinator.update_method()
        except UpdateFailed:
            pass
        else:
            raise AssertionError("Expected UpdateFailed")


async def test_coordinator_update_method_http_401_retries_full_login_before_reauth(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Polling auth rejections should retry stored credentials before reauth."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data

    with (
        patch(
            "custom_components.homely.get_data_with_status",
            AsyncMock(
                side_effect=[
                    (None, 401),
                    (updated_location_data, 200),
                ]
            ),
        ) as get_data_with_status,
        patch(
            "custom_components.homely.fetch_token_with_reason",
            AsyncMock(
                return_value=(
                    {
                        "access_token": "fresh-access-token",
                        "refresh_token": "fresh-refresh-token",
                        "expires_in": 1800,
                    },
                    None,
                )
            ),
        ) as fetch_token_with_reason,
    ):
        result = await runtime_data.coordinator.update_method()

    assert result["alarmState"] == "ARMED_AWAY"
    assert runtime_data.access_token == "fresh-access-token"
    assert runtime_data.refresh_token == "fresh-refresh-token"
    fetch_token_with_reason.assert_awaited_once()
    assert get_data_with_status.await_count == 2


async def test_coordinator_update_method_http_401_updates_connected_websocket_token_in_place(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """A 401 retry should update a healthy websocket token without reconnecting it."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data
    websocket = SimpleNamespace(
        is_connected=lambda: True,
        status="Connected",
        status_reason="ready",
        sync_token=MagicMock(return_value="no_reconnect"),
    )
    runtime_data.websocket = websocket

    with (
        patch(
            "custom_components.homely.get_data_with_status",
            AsyncMock(
                side_effect=[
                    (None, 401),
                    (updated_location_data, 200),
                ]
            ),
        ),
        patch(
            "custom_components.homely.fetch_token_with_reason",
            AsyncMock(
                return_value=(
                    {
                        "access_token": "fresh-access-token",
                        "refresh_token": "fresh-refresh-token",
                        "expires_in": 1800,
                    },
                    None,
                )
            ),
        ),
    ):
        result = await runtime_data.coordinator.update_method()

    assert result["alarmState"] == "ARMED_AWAY"
    websocket.sync_token.assert_called_once_with("fresh-access-token")


async def test_coordinator_update_method_http_401_invalid_login_starts_reauth(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """A rejected access token and stored password should start reauth."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data

    with (
        patch(
            "custom_components.homely.get_data_with_status",
            AsyncMock(return_value=(None, 401)),
        ),
        patch(
            "custom_components.homely.fetch_token_with_reason",
            AsyncMock(return_value=(None, "invalid_auth")),
        ),
    ):
        try:
            await runtime_data.coordinator.update_method()
        except ConfigEntryAuthFailed as err:
            assert "credentials were rejected" in str(err)
        else:
            raise AssertionError("Expected ConfigEntryAuthFailed")


async def test_coordinator_update_method_http_401_uses_cache_when_full_login_cannot_connect(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Polling auth rejections should keep cached data on temporary login outages."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data

    with (
        patch(
            "custom_components.homely.get_data_with_status",
            AsyncMock(return_value=(None, 401)),
        ),
        patch(
            "custom_components.homely.fetch_token_with_reason",
            AsyncMock(return_value=(None, "cannot_connect")),
        ),
    ):
        result = await runtime_data.coordinator.update_method()

    assert result == runtime_data.last_data


async def test_coordinator_update_method_uses_cache_on_unexpected_poll_exception(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Unexpected polling exceptions should fall back to cached data when possible."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data

    with patch(
        "custom_components.homely.get_data_with_status",
        AsyncMock(side_effect=RuntimeError("boom")),
    ):
        result = await runtime_data.coordinator.update_method()

    assert result == runtime_data.last_data
    assert runtime_data.api_available is False


async def test_coordinator_update_method_wraps_unexpected_poll_exception_without_cache(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Unexpected polling exceptions should still fail if no cache exists."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data
    runtime_data.last_data = {}

    with patch(
        "custom_components.homely.get_data_with_status",
        AsyncMock(side_effect=RuntimeError("boom")),
    ):
        try:
            await runtime_data.coordinator.update_method()
        except UpdateFailed as err:
            assert "boom" in str(err)
        else:
            raise AssertionError("Expected UpdateFailed")


async def test_coordinator_update_method_re_raises_update_failed(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Existing UpdateFailed exceptions should pass through unchanged."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data

    with patch(
        "custom_components.homely.get_data_with_status",
        AsyncMock(side_effect=UpdateFailed("already wrapped")),
    ):
        try:
            await runtime_data.coordinator.update_method()
        except UpdateFailed as err:
            assert str(err) == "already wrapped"
        else:
            raise AssertionError("Expected UpdateFailed")


async def test_coordinator_update_method_non_transient_empty_response_uses_ws_cache(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Non-transient empty API responses should keep websocket-maintained data."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data

    with patch(
        "custom_components.homely.get_data_with_status",
        AsyncMock(return_value=(None, 418)),
    ):
        result = await runtime_data.coordinator.update_method()

    assert result == runtime_data.last_data
    assert runtime_data.api_available is False


async def test_coordinator_update_method_keeps_cached_alarm_if_api_omits_it(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Polling should preserve websocket-updated alarm state when API omits it."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data
    runtime_data.last_data["alarmState"] = "ARM_PENDING"
    runtime_data.last_data["lastArmedBy"] = {"user_name": "Ola Nordmann"}
    runtime_data.last_data["lastDisarmedBy"] = {"user_name": "Ingrid Blichfeldt"}
    payload = deepcopy(updated_location_data)
    payload.pop("alarmState", None)
    payload["features"]["alarm"]["states"]["alarm"].pop("value", None)

    with patch(
        "custom_components.homely.get_data_with_status",
        AsyncMock(return_value=(payload, 200)),
    ):
        result = await runtime_data.coordinator.update_method()

    assert result["alarmState"] == "ARM_PENDING"
    assert result["features"]["alarm"]["states"]["alarm"]["value"] == "ARM_PENDING"
    assert result["lastArmedBy"] == {"user_name": "Ola Nordmann"}
    assert result["lastDisarmedBy"] == {"user_name": "Ingrid Blichfeldt"}


async def test_async_reload_entry_calls_reload(hass):
    """Options reload helper should delegate to Home Assistant."""
    config_entry = build_config_entry()

    with patch.object(
        hass.config_entries,
        "async_reload",
        AsyncMock(return_value=True),
    ) as async_reload:
        await async_reload_entry(hass, config_entry)

    async_reload.assert_awaited_once_with(config_entry.entry_id)


async def test_async_setup_entry_websocket_callbacks_update_runtime_and_listeners(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Websocket init should wire status callbacks, listeners and event updates."""
    _FakeHomelyWebSocket.reset()
    config_entry = build_config_entry(
        options={
            CONF_ENABLE_WEBSOCKET: True,
            CONF_POLL_WHEN_WEBSOCKET: False,
        }
    )

    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
        extra_patches=(
            patch(
                "custom_components.homely.HomelyWebSocket",
                _FakeHomelyWebSocket,
            ),
        ),
    )

    runtime_data = config_entry.runtime_data
    ws = _FakeHomelyWebSocket.instances[0]
    runtime_data.coordinator.async_update_listeners = MagicMock()
    runtime_data.coordinator.async_request_refresh = AsyncMock(return_value=None)
    listener = MagicMock()
    runtime_data.ws_status_listeners.append(listener)
    ws.connected = False

    with (
        patch.object(hass.loop, "call_soon_threadsafe", side_effect=lambda cb: cb()),
        patch(
            "custom_components.homely.websocket_runtime.asyncio.sleep",
            AsyncMock(return_value=None),
        ),
    ):
        # A failed initial connection gets one bounded fallback poll so entity
        # state cannot remain stale until the daily refresh.
        ws.status_update_callback("Connecting", None)
        ws.status_update_callback("Disconnected", "connect timeout")
        await hass.async_block_till_done()
        runtime_data.coordinator.async_request_refresh.assert_awaited_once()
        assert runtime_data.ws_outage_poll_pending is False
        runtime_data.coordinator.async_request_refresh.reset_mock()

        ws.status_update_callback("Connected", "event received")
        listener.reset_mock()
        ws.status_update_callback("Disconnected", "network error: boom")
        await hass.async_block_till_done()
    await hass.async_block_till_done()

    assert runtime_data.ws_status == "Disconnected"
    assert runtime_data.ws_status_reason == "network error: boom"
    assert runtime_data.last_disconnect_reason == "network error: boom"
    assert "status callback observed disconnect" in ws.request_reconnect_calls
    listener.assert_called_once()
    runtime_data.coordinator.async_update_listeners.assert_called()
    runtime_data.coordinator.async_request_refresh.assert_awaited_once()

    with patch.object(hass.loop, "call_soon_threadsafe", side_effect=lambda cb: cb()):
        ws.status_update_callback("Connected", "event received")
    await hass.async_block_till_done()

    assert runtime_data.ws_status == "Connected"
    assert runtime_data.ws_status_reason == "event received"
    assert runtime_data.last_disconnect_reason == "network error: boom"

    runtime_data.last_data_activity_monotonic = 0
    runtime_data.last_websocket_event_at = None
    runtime_data.last_websocket_event_type = None

    ws.on_data_update(
        {
            "type": "alarm-state-changed",
            "data": {
                "alarmState": "ARMED_AWAY",
                "userName": "Ola Nordmann",
                "userId": "user-armed-1",
            },
        }
    )
    assert runtime_data.last_data["alarmState"] == "ARMED_AWAY"
    assert runtime_data.last_data_activity_monotonic > 0
    assert runtime_data.last_websocket_event_at is not None
    assert runtime_data.last_websocket_event_type == "alarm-state-changed"
    assert runtime_data.last_armed_by == "Ola Nordmann"
    assert runtime_data.last_armed_user_id == "user-armed-1"

    ws.on_data_update(
        {
            "type": "device-state-changed",
            "data": {
                "deviceId": runtime_data.last_data["devices"][0]["id"],
                "change": {
                    "feature": "battery",
                    "stateName": "low",
                    "value": True,
                },
            },
        }
    )
    assert (
        runtime_data.last_data["devices"][0]["features"]["battery"]["states"]["low"][
            "value"
        ]
        is True
    )
    assert runtime_data.last_websocket_event_type == "device-state-changed"

    runtime_data.coordinator.async_request_refresh.reset_mock()
    ws.on_data_update(
        {
            "type": "device-state-changed",
            "data": {
                "deviceId": runtime_data.last_data["devices"][2]["id"],
                "change": {
                    "feature": "lock",
                    "stateName": "soundvolume",
                    "value": 2,
                },
            },
        }
    )
    await hass.async_block_till_done()
    assert runtime_data.force_api_refresh_once is True
    runtime_data.coordinator.async_request_refresh.assert_awaited_once()

    previous_listener_calls = runtime_data.coordinator.async_update_listeners.call_count
    ws.on_data_update({"type": "disconnect"})
    ws.on_data_update({"type": "unsupported-event"})
    assert runtime_data.last_websocket_event_type == "unsupported-event"
    assert (
        runtime_data.coordinator.async_update_listeners.call_count
        == previous_listener_calls + 1
    )


async def test_async_setup_entry_websocket_handles_connect_failure_and_internet_event(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Failed websocket init should still register reconnect handling."""
    _FakeHomelyWebSocket.reset()
    _FakeHomelyWebSocket.connect_result = False
    config_entry = build_config_entry(options={CONF_ENABLE_WEBSOCKET: True})

    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
        extra_patches=(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
        ),
    )

    ws = _FakeHomelyWebSocket.instances[0]
    assert config_entry.runtime_data.websocket is ws

    hass.bus.async_fire("internet_available")
    await hass.async_block_till_done()

    assert ws.request_reconnect_calls == ["internet_available event"]


async def test_websocket_never_connected_schedules_bounded_api_fallback(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """A websocket that never connects must not leave data stale for a day."""
    _FakeHomelyWebSocket.reset()
    config_entry = build_config_entry(options={CONF_ENABLE_WEBSOCKET: True})

    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
        extra_patches=(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
        ),
    )

    runtime_data = config_entry.runtime_data
    ws = _FakeHomelyWebSocket.instances[0]
    scheduled_delays: list[int] = []

    async def _record_fallback(**kwargs) -> None:
        scheduled_delays.append(kwargs["delay_seconds"])
        kwargs["expected_runtime"].ws_outage_poll_pending = False

    with (
        patch.object(hass.loop, "call_soon_threadsafe", side_effect=lambda cb: cb()),
        patch(
            "custom_components.homely.websocket_runtime._delayed_api_refresh_if_websocket_still_down",
            side_effect=_record_fallback,
        ),
    ):
        for _ in range(7):
            ws.status_update_callback("Connecting", None)
            ws.status_update_callback("Disconnected", "connect timeout")
            await hass.async_block_till_done()

        ws.status_update_callback("Connected", "event received")
        ws.status_update_callback("Connecting", None)
        ws.status_update_callback("Disconnected", "connect timeout")
        await hass.async_block_till_done()

        runtime_data.api_retry_unsub = MagicMock()
        ws.status_update_callback("Connecting", None)
        ws.status_update_callback("Disconnected", "connect timeout")
        await hass.async_block_till_done()

    assert scheduled_delays == [180, 600, 1800, 3600, 7200, 21600, 21600, 180]
    assert runtime_data.ws_status == "Disconnected"
    runtime_data.api_retry_unsub = None


async def test_websocket_outage_schedules_only_one_pending_api_fallback(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Reconnect churn must not create overlapping REST fallback tasks."""
    _FakeHomelyWebSocket.reset()
    config_entry = build_config_entry(options={CONF_ENABLE_WEBSOCKET: True})

    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
        extra_patches=(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
        ),
    )

    runtime_data = config_entry.runtime_data
    ws = _FakeHomelyWebSocket.instances[0]
    fallback_started = asyncio.Event()
    release_fallback = asyncio.Event()
    fallback_calls = 0

    async def _hold_fallback(**_kwargs) -> None:
        nonlocal fallback_calls
        fallback_calls += 1
        fallback_started.set()
        await release_fallback.wait()

    with (
        patch.object(hass.loop, "call_soon_threadsafe", side_effect=lambda cb: cb()),
        patch(
            "custom_components.homely.websocket_runtime._delayed_api_refresh_if_websocket_still_down",
            side_effect=_hold_fallback,
        ),
    ):
        ws.status_update_callback("Connecting", None)
        ws.status_update_callback("Disconnected", "connect timeout")
        await fallback_started.wait()

        ws.status_update_callback("Connecting", None)
        ws.status_update_callback("Disconnected", "connect timeout")
        await hass.async_block_till_done()

        assert fallback_calls == 1
        assert runtime_data.ws_outage_poll_pending is True
        release_fallback.set()
        await hass.async_block_till_done()


async def test_async_setup_entry_websocket_status_callback_tolerates_listener_failures(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Broken listeners and coordinator callbacks should not break status updates."""
    _FakeHomelyWebSocket.reset()
    config_entry = build_config_entry(options={CONF_ENABLE_WEBSOCKET: True})

    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
        extra_patches=(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
        ),
    )

    runtime_data = config_entry.runtime_data
    ws = _FakeHomelyWebSocket.instances[0]
    runtime_data.ws_status_listeners.append(
        MagicMock(side_effect=RuntimeError("bad listener"))
    )
    runtime_data.coordinator.async_update_listeners = MagicMock(
        side_effect=RuntimeError("bad coordinator")
    )

    with patch.object(hass.loop, "call_soon_threadsafe", side_effect=lambda cb: cb()):
        ws.status_update_callback("Connected", "event received")
    assert runtime_data.ws_status == "Connected"
    assert runtime_data.ws_status_reason == "event received"


async def test_async_setup_entry_websocket_disconnect_refresh_request_failure_is_swallowed(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Refresh request creation failures after disconnect should not bubble."""
    _FakeHomelyWebSocket.reset()
    config_entry = build_config_entry(
        options={
            CONF_ENABLE_WEBSOCKET: True,
            CONF_POLL_WHEN_WEBSOCKET: False,
        }
    )

    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
        extra_patches=(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
        ),
    )

    runtime_data = config_entry.runtime_data
    ws = _FakeHomelyWebSocket.instances[0]
    runtime_data.coordinator.async_update_listeners = MagicMock()
    runtime_data.coordinator.async_request_refresh = MagicMock(
        side_effect=RuntimeError("refresh boom")
    )
    with patch.object(hass.loop, "call_soon_threadsafe", side_effect=lambda cb: cb()):
        ws.status_update_callback("Disconnected", "network error: boom")


async def test_async_setup_entry_websocket_status_callback_tolerates_dispatch_failure(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Failures scheduling status updates should be swallowed."""
    _FakeHomelyWebSocket.reset()
    config_entry = build_config_entry(options={CONF_ENABLE_WEBSOCKET: True})

    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
        extra_patches=(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
        ),
    )

    ws = _FakeHomelyWebSocket.instances[0]
    with patch.object(
        hass.loop, "call_soon_threadsafe", side_effect=RuntimeError("schedule failed")
    ):
        ws.status_update_callback("Connected", "event received")


async def test_async_setup_entry_websocket_callback_handles_apply_failures(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Unexpected websocket event processing errors should be swallowed."""
    _FakeHomelyWebSocket.reset()
    config_entry = build_config_entry(options={CONF_ENABLE_WEBSOCKET: True})

    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
        extra_patches=(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
        ),
    )

    ws = _FakeHomelyWebSocket.instances[0]
    with patch(
        "custom_components.homely.apply_websocket_event_to_data",
        side_effect=RuntimeError("boom"),
    ):
        ws.on_data_update(
            {"type": "device-state-changed", "data": {"deviceId": "dev-1"}}
        )


async def test_async_setup_entry_websocket_callback_handles_no_direct_device_changes(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Device websocket events without concrete changes should still be safe."""
    _FakeHomelyWebSocket.reset()
    config_entry = build_config_entry(options={CONF_ENABLE_WEBSOCKET: True})

    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
        extra_patches=(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
        ),
    )

    runtime_data = config_entry.runtime_data
    runtime_data.coordinator.async_update_listeners = MagicMock()
    runtime_data.coordinator.async_request_refresh = AsyncMock(return_value=None)
    ws = _FakeHomelyWebSocket.instances[0]
    with patch(
        "custom_components.homely.apply_websocket_event_to_data",
        return_value={
            "event_type": "device-state-changed",
            "changes": [],
            "device_id": "missing-device",
        },
    ):
        ws.on_data_update({"type": "device-state-changed"})
        await hass.async_block_till_done()

    runtime_data.coordinator.async_update_listeners.assert_called_once()
    assert runtime_data.last_websocket_event_type == "device-state-changed"
    assert runtime_data.last_websocket_event_at is not None
    # Homely streams events for devices added in the app before the daily poll
    # would discover them: pull a fresh snapshot right away, but only once per
    # debounce window.
    assert runtime_data.force_api_refresh_once is True
    runtime_data.coordinator.async_request_refresh.assert_awaited_once()

    runtime_data.force_api_refresh_once = False
    with patch(
        "custom_components.homely.apply_websocket_event_to_data",
        return_value={
            "event_type": "device-state-changed",
            "changes": [],
            "device_id": "missing-device",
        },
    ):
        ws.on_data_update({"type": "device-state-changed"})
        await hass.async_block_till_done()
    runtime_data.coordinator.async_request_refresh.assert_awaited_once()
    assert runtime_data.force_api_refresh_once is False


async def test_async_setup_entry_ignores_stale_websocket_callbacks_after_runtime_replacement(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Old websocket callbacks should not mutate a replacement runtime object."""
    _FakeHomelyWebSocket.reset()
    config_entry = build_config_entry(options={CONF_ENABLE_WEBSOCKET: True})

    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
        extra_patches=(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
        ),
    )

    original_runtime = config_entry.runtime_data
    replacement_runtime = HomelyRuntimeData(
        coordinator=original_runtime.coordinator,
        access_token=original_runtime.access_token,
        refresh_token=original_runtime.refresh_token,
        expires_at=original_runtime.expires_at,
        location_id=original_runtime.location_id,
        last_data=deepcopy(original_runtime.last_data),
        tracked_device_ids=set(original_runtime.tracked_device_ids),
    )
    config_entry.runtime_data = replacement_runtime

    ws = _FakeHomelyWebSocket.instances[0]
    with patch(
        "custom_components.homely.apply_websocket_event_to_data",
        return_value={
            "event_type": "alarm-state-changed",
            "updated": True,
            "alarm_state": "TRIGGERED",
        },
    ) as apply_event:
        ws.on_data_update({"type": "alarm-state-changed"})
        await hass.async_block_till_done()

    ws.status_update_callback("Disconnected", "stale callback")
    await hass.async_block_till_done()

    apply_event.assert_not_called()
    assert replacement_runtime.last_data == original_runtime.last_data
    assert replacement_runtime.ws_status == "Not initialized"


async def test_async_setup_entry_websocket_constructor_errors_are_swallowed(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Websocket init should survive constructor-level failures."""
    config_entry = build_config_entry(options={CONF_ENABLE_WEBSOCKET: True})

    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
        extra_patches=(
            patch(
                "custom_components.homely.HomelyWebSocket",
                side_effect=RuntimeError("boom"),
            ),
        ),
    )

    assert config_entry.runtime_data.websocket is None


async def test_async_setup_entry_websocket_key_error_is_swallowed(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """KeyError during websocket init should be swallowed."""
    config_entry = build_config_entry(options={CONF_ENABLE_WEBSOCKET: True})

    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
        extra_patches=(
            patch(
                "custom_components.homely.HomelyWebSocket",
                side_effect=KeyError("missing"),
            ),
        ),
    )

    assert config_entry.runtime_data.websocket is None


async def test_async_setup_entry_tolerates_internet_listener_registration_error(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Setup should still succeed if the internet event listener cannot be registered."""
    _FakeHomelyWebSocket.reset()
    config_entry = build_config_entry(options={CONF_ENABLE_WEBSOCKET: True})

    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
        extra_patches=(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
            patch.object(
                type(hass.bus), "async_listen", side_effect=RuntimeError("no bus")
            ),
        ),
    )

    assert config_entry.state is ConfigEntryState.LOADED


async def test_async_setup_entry_internet_available_callback_swallows_reconnect_errors(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Reconnect callback failures from the internet event should be swallowed."""
    _FakeHomelyWebSocket.reset()
    config_entry = build_config_entry(options={CONF_ENABLE_WEBSOCKET: True})

    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
        extra_patches=(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
        ),
    )

    ws = _FakeHomelyWebSocket.instances[0]
    ws.request_reconnect = MagicMock(side_effect=RuntimeError("boom"))
    hass.bus.async_fire("internet_available")
    await hass.async_block_till_done()


async def test_async_setup_entry_internet_available_callback_does_not_depend_on_is_connected(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Internet recovery should still request reconnects if connection probes are broken."""
    _FakeHomelyWebSocket.reset()
    config_entry = build_config_entry(options={CONF_ENABLE_WEBSOCKET: True})

    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
        extra_patches=(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket),
        ),
    )

    ws = _FakeHomelyWebSocket.instances[0]

    def _broken_is_connected() -> bool:
        raise RuntimeError("boom")

    ws.is_connected = _broken_is_connected
    hass.bus.async_fire("internet_available")
    await hass.async_block_till_done()

    assert "internet_available event" in ws.request_reconnect_calls


async def test_coordinator_update_method_tracks_devices_after_empty_setup_without_reload(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Devices arriving after an empty setup are tracked without reloading the entry."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data
    # Simulate a websocket-only/empty bootstrap where platforms saw no devices.
    runtime_data.tracked_device_ids = set()

    with patch.object(
        hass.config_entries,
        "async_reload",
        AsyncMock(return_value=True),
    ) as async_reload, patch(
        "custom_components.homely.get_data_with_status",
        AsyncMock(return_value=(updated_location_data, 200)),
    ):
        await runtime_data.coordinator.update_method()
        await hass.async_block_till_done()

    async_reload.assert_not_awaited()
    assert runtime_data.tracked_device_ids


async def test_seeded_setup_does_not_fake_a_successful_poll(
    hass,
    token_response,
    location_response,
    location_data,
):
    """Cache-seeded setups must leave last-successful-poll unset until a real poll."""
    from homeassistant.helpers.storage import Store

    _FakeHomelyWebSocket.reset()

    store: Store = Store(hass, 1, f"homely.{LOCATION_ID}")
    await store.async_save(location_data)

    config_entry = build_config_entry(
        options={
            CONF_ENABLE_WEBSOCKET: True,
            CONF_POLL_WHEN_WEBSOCKET: False,
        }
    )
    config_entry.add_to_hass(hass)

    retry_delays: list[float] = []

    def _capture_retry_delay(_hass, delay, _action):
        retry_delays.append(delay)
        return lambda: None

    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "custom_components.homely.fetch_token_with_reason",
                AsyncMock(return_value=(token_response, None)),
            )
        )
        stack.enter_context(
            patch(
                "custom_components.homely.get_location_id",
                AsyncMock(return_value=location_response),
            )
        )
        stack.enter_context(
            patch(
                "custom_components.homely.get_data_with_status",
                AsyncMock(return_value=({}, 429)),
            )
        )
        stack.enter_context(
            patch.object(
                hass.config_entries,
                "async_forward_entry_setups",
                AsyncMock(return_value=None),
            )
        )
        stack.enter_context(
            patch("custom_components.homely.HomelyWebSocket", _FakeHomelyWebSocket)
        )
        stack.enter_context(
            patch(
                "custom_components.homely.coordinator_runtime.async_call_later",
                side_effect=_capture_retry_delay,
            )
        )
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    runtime_data = config_entry.runtime_data
    assert runtime_data.last_successful_poll_at is None
    assert runtime_data.last_successful_poll_monotonic is None
    # Cache grace still works from the data-activity baseline.
    assert runtime_data.last_data_activity_monotonic > 0
    assert retry_delays == [180]
    assert runtime_data.next_api_retry_status_code == 429
    assert runtime_data.next_api_retry_delay_seconds == 180


async def test_coordinator_listener_uses_delayed_store_save(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Successful-update listener must delay-save instead of writing per event."""
    from homeassistant.helpers.storage import Store

    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data

    with (
        patch.object(Store, "async_delay_save") as delay_save,
        patch.object(Store, "async_save", AsyncMock()) as immediate_save,
    ):
        runtime_data.coordinator.async_update_listeners()
        await hass.async_block_till_done()

    assert delay_save.call_count == 1
    immediate_save.assert_not_awaited()
    # The delayed-save callback must return the freshest runtime data.
    data_func = delay_save.call_args.args[0]
    lock_features = runtime_data.last_data["devices"][2]["features"]
    lock_features["tags"] = {"states": {"LastTagScanned": {"value": "synthetic-tag"}}}
    saved = data_func()
    assert "tags" not in saved["devices"][2]["features"]
    assert "tags" in lock_features


async def test_coordinator_listener_coalesces_delayed_saves(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """A burst of websocket events schedules one store write, not one per event."""
    from homeassistant.helpers.storage import Store

    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data

    with patch.object(Store, "async_delay_save") as delay_save:
        for _ in range(5):
            runtime_data.coordinator.async_update_listeners()
        await hass.async_block_till_done()

    # Store.async_delay_save pushes its write forward on every call, so calling
    # it per event would postpone the write for as long as events keep coming.
    assert delay_save.call_count == 1


async def test_coordinator_update_method_uses_cache_on_unlisted_server_error(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """Any 5xx response keeps the cached snapshot instead of failing the update."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data

    with patch(
        "custom_components.homely.get_data_with_status",
        AsyncMock(return_value=(None, 520)),
    ):
        result = await runtime_data.coordinator.update_method()

    assert result == runtime_data.last_data
    assert runtime_data.last_api_poll_status == "failed"
    assert runtime_data.last_api_poll_status_code == 520
    assert runtime_data.api_available is False


async def test_coordinator_update_method_records_failure_without_cache(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """A failed poll with no cache still records the failure and schedules a retry."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data
    runtime_data.last_data = {}
    # No websocket to fall back on either.
    runtime_data.websocket = None

    retry_delays: list[float] = []

    def _capture_retry_delay(_hass, delay, _action):
        retry_delays.append(delay)
        return lambda: None

    with (
        patch(
            "custom_components.homely.get_data_with_status",
            AsyncMock(return_value=(None, 503)),
        ),
        patch(
            "custom_components.homely.coordinator_runtime.async_call_later",
            side_effect=_capture_retry_delay,
        ),
    ):
        try:
            await runtime_data.coordinator.update_method()
        except UpdateFailed:
            pass
        else:
            raise AssertionError("Expected UpdateFailed")

    assert runtime_data.last_api_poll_status == "failed"
    assert runtime_data.last_api_poll_status_code == 503
    assert runtime_data.api_available is False
    assert retry_delays == [180]
    assert runtime_data.next_api_retry_at is not None


async def test_coordinator_update_method_validates_payload_after_credential_retry(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """A payload fetched after re-authenticating is validated like any other."""
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data
    cached = deepcopy(runtime_data.last_data)
    wrong_location = deepcopy(updated_location_data)
    wrong_location["locationId"] = SECOND_LOCATION_ID

    with (
        patch(
            "custom_components.homely.get_data_with_status",
            AsyncMock(side_effect=[(None, 401), (wrong_location, 200)]),
        ),
        patch(
            "custom_components.homely.fetch_token_with_reason",
            AsyncMock(return_value=(token_response, None)),
        ),
    ):
        result = await runtime_data.coordinator.update_method()

    assert result == cached
    assert runtime_data.last_data == cached
    assert runtime_data.last_api_poll_status == "failed"
    assert "invalid location payload" in str(runtime_data.last_api_poll_detail)


async def test_async_remove_entry_removes_cached_snapshot(hass):
    """Removing the config entry also removes its cached location snapshot."""
    from homeassistant.helpers.storage import Store

    from custom_components.homely import async_remove_entry

    config_entry = build_config_entry()
    config_entry.add_to_hass(hass)

    with patch.object(Store, "async_remove", AsyncMock()) as remove:
        await async_remove_entry(hass, config_entry)

    remove.assert_awaited_once()


async def test_websocket_disconnect_with_expired_token_refreshes_immediately(
    hass,
    token_response,
    location_response,
    location_data,
    updated_location_data,
):
    """A reconnect cannot succeed with a stale token, so the fallback poll runs at once."""
    _FakeHomelyWebSocket.reset()
    config_entry = build_config_entry()
    await _setup_loaded_entry(
        hass,
        config_entry,
        token_response,
        location_response,
        location_data,
        updated_location_data,
    )
    runtime_data = config_entry.runtime_data
    ws = _FakeHomelyWebSocket.instances[0]
    ws.connected = False
    fallback_delays: list[int] = []

    async def _record_fallback(**kwargs) -> None:
        fallback_delays.append(kwargs["delay_seconds"])

    with (
        patch.object(hass.loop, "call_soon_threadsafe", side_effect=lambda cb: cb()),
        patch(
            "custom_components.homely.websocket_runtime._delayed_api_refresh_if_websocket_still_down",
            side_effect=_record_fallback,
        ),
    ):
        runtime_data.expires_at = time.time() + 3600
        ws.status_update_callback("Connected", "event received")
        ws.status_update_callback("Disconnected", "network error: boom")
        await hass.async_block_till_done()
        assert fallback_delays == [30]

        runtime_data.ws_disconnect_refresh_monotonic = float("-inf")
        runtime_data.expires_at = time.time() - 1
        ws.status_update_callback("Connected", "event received")
        ws.status_update_callback("Disconnected", "network error: boom")
        await hass.async_block_till_done()
        assert fallback_delays == [30, 0]
