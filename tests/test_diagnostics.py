"""Tests for diagnostics support."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from custom_components.homely.diagnostics import async_get_config_entry_diagnostics
from custom_components.homely.models import HomelyRuntimeData
from tests.common import LOCATION_ID, build_config_entry


async def test_diagnostics_redact_sensitive_data(hass, location_data):
    """Diagnostics should redact credentials and selected private identifiers."""
    location_data["devices"][0]["gatewayId"] = "gw-1"
    location_data["devices"][0]["rootLocationId"] = LOCATION_ID
    location_data["devices"][0]["modelId"] = "model-1"
    location_data["devices"][0]["userId"] = "user-1"
    config_entry = build_config_entry()
    config_entry.runtime_data = HomelyRuntimeData(
        coordinator=SimpleNamespace(data=location_data, last_update_success=True),
        access_token="access-token",
        refresh_token="refresh-token",
        expires_at=0,
        location_id=LOCATION_ID,
        last_data=location_data,
    )
    config_entry.runtime_data.last_successful_poll_monotonic = time.monotonic() - 20
    config_entry.runtime_data.last_websocket_event_monotonic = time.monotonic() - 3
    config_entry.runtime_data.last_websocket_event_type = "alarm-state-changed"
    config_entry.runtime_data.last_disconnect_reason = "network error: boom"

    diagnostics = await async_get_config_entry_diagnostics(hass, config_entry)

    assert diagnostics["entry"]["data"]["username"] == "**REDACTED**"
    assert diagnostics["entry"]["data"]["password"] == "**REDACTED**"
    assert diagnostics["runtime"]["location_id"] == "**REDACTED**"
    assert diagnostics["runtime"]["api_dump"]["locationId"] == "**REDACTED**"
    assert diagnostics["runtime"]["api_dump"]["name"] == "JF23"
    assert (
        diagnostics["runtime"]["api_dump"]["devices"][0]["id"]
        == "70b9db72-5c00-4316-9ffa-ac7bf60fcb47"
    )
    assert diagnostics["runtime"]["api_dump"]["devices"][0]["name"] == "Bevegelse stue"
    assert (
        diagnostics["runtime"]["api_dump"]["devices"][0]["location"]
        == "Floor 2 - Living room"
    )
    assert diagnostics["runtime"]["api_dump"]["devices"][0]["gatewayId"] == "gw-1"
    assert (
        diagnostics["runtime"]["api_dump"]["devices"][0]["rootLocationId"]
        == "**REDACTED**"
    )
    assert (
        diagnostics["runtime"]["api_dump"]["devices"][0]["serialNumber"]
        == "**REDACTED**"
    )
    assert diagnostics["runtime"]["api_dump"]["devices"][0]["modelId"] == "model-1"
    assert diagnostics["runtime"]["api_dump"]["devices"][0]["userId"] == "user-1"
    assert diagnostics["runtime"]["observability"]["last_websocket_event_type"] == (
        "alarm-state-changed"
    )
    assert (
        diagnostics["runtime"]["observability"]["last_disconnect_reason"]
        == "network error: boom"
    )
    assert (
        diagnostics["runtime"]["observability"]["websocket_watchdog_recovery_count_30m"]
        == 0
    )
    assert diagnostics["runtime"]["observability"]["cache_age_seconds"] is not None


async def test_diagnostics_falls_back_to_last_successful_api_dump(hass, location_data):
    """Diagnostics should still include the latest API dump when coordinator data is empty."""
    config_entry = build_config_entry()
    config_entry.runtime_data = HomelyRuntimeData(
        coordinator=SimpleNamespace(data=None, last_update_success=False),
        access_token="access-token",
        refresh_token="refresh-token",
        expires_at=0,
        location_id=LOCATION_ID,
        last_data=location_data,
    )

    diagnostics = await async_get_config_entry_diagnostics(hass, config_entry)

    assert diagnostics["runtime"]["api_dump"]["name"] == "JF23"
    assert diagnostics["runtime"]["api_dump"]["devices"][0]["name"] == "Bevegelse stue"


@pytest.mark.parametrize("use_cached_data", [False, True])
async def test_diagnostics_redact_lock_access_data(hass, location_data, use_cached_data):
    """Lock access data must not appear in either source of diagnostics."""
    features = location_data["devices"][2]["features"]
    features["pins"] = {"states": {"pinSlots": {"value": "synthetic-pin"}}}
    features["lock"]["states"]["lAsTtAgScAnNeD"] = {"value": "synthetic-tag"}
    config_entry = build_config_entry()
    config_entry.runtime_data = HomelyRuntimeData(
        coordinator=SimpleNamespace(
            data=None if use_cached_data else location_data,
            last_update_success=not use_cached_data,
        ),
        access_token="access-token",
        refresh_token="refresh-token",
        expires_at=0,
        location_id=LOCATION_ID,
        last_data=location_data,
    )

    diagnostics = await async_get_config_entry_diagnostics(hass, config_entry)

    redacted_features = diagnostics["runtime"]["api_dump"]["devices"][2]["features"]
    assert redacted_features["pins"] == "**REDACTED**"
    assert redacted_features["lock"]["states"]["lAsTtAgScAnNeD"] == "**REDACTED**"
    assert redacted_features["lock"]["states"]["state"]["value"] is True
    assert features["pins"]["states"]["pinSlots"]["value"] == "synthetic-pin"


async def test_diagnostics_redact_alarm_event_user_metadata(hass, location_data):
    """The person who armed or disarmed must not appear in diagnostics."""
    location_data["lastArmedBy"] = {
        "user_name": "Ola Nordmann",
        "user_id": "user-armed-1",
        "timestamp": "2026-01-01T10:00:00Z",
    }
    location_data["lastDisarmedBy"] = {"userName": "Kari Nordmann", "user_id": "u2"}
    config_entry = build_config_entry()
    config_entry.runtime_data = HomelyRuntimeData(
        coordinator=SimpleNamespace(data=location_data, last_update_success=True),
        access_token="access-token",
        refresh_token="refresh-token",
        expires_at=0,
        location_id=LOCATION_ID,
        last_data=location_data,
    )

    diagnostics = await async_get_config_entry_diagnostics(hass, config_entry)

    armed = diagnostics["runtime"]["api_dump"]["lastArmedBy"]
    disarmed = diagnostics["runtime"]["api_dump"]["lastDisarmedBy"]
    assert armed["user_name"] == "**REDACTED**"
    assert armed["user_id"] == "**REDACTED**"
    assert armed["timestamp"] == "2026-01-01T10:00:00Z"
    assert disarmed["userName"] == "**REDACTED**"
    assert disarmed["user_id"] == "**REDACTED**"
