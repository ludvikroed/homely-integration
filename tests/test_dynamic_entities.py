"""Tests for dynamic Homely entity discovery without reloading the entry."""

from __future__ import annotations

import logging
from copy import deepcopy
from typing import Any
from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from custom_components.homely import binary_sensor, lock, number, sensor
from custom_components.homely.dynamic_entities import (
    DISCOVERY_SETTLE_REFRESH_DELAY_SECONDS,
    device_discovery_signature,
)
from custom_components.homely.models import HomelyRuntimeData
from custom_components.homely.ws_updates import apply_websocket_event_to_data
from tests.common import LOCATION_ID, build_config_entry, copy_location_data

LOCK_ID = "6c120e85-e8d5-49ac-abc0-baa29f9243b7"
CALL_LATER = "custom_components.homely.dynamic_entities.async_call_later"


def _just_paired_device() -> dict[str, Any]:
    """Return a device as Homely reports it seconds after pairing."""
    return {
        "id": LOCK_ID,
        "name": "Front door",
        "serialNumber": "0000000000000000",
        "location": "Floor 1 - Entrance",
        "online": True,
        "modelId": "model-id",
        "modelName": "Unknown",
        "features": {
            "diagnostic": {
                "states": {"networklinkaddress": {"value": "0000"}}
            }
        },
    }


def _ws_event(changes: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "type": "device-state-changed",
        "data": {"deviceId": LOCK_ID, "changes": changes},
    }


async def _setup_platforms(hass, data, refreshed=None):
    """Set up all device platforms against a real coordinator."""
    entry = build_config_entry()
    entry.add_to_hass(hass)
    coordinator = DataUpdateCoordinator(
        hass,
        logging.getLogger(__name__),
        name="homely-test",
        update_method=AsyncMock(return_value=refreshed),
        config_entry=entry,
    )
    coordinator.async_set_updated_data(data)
    runtime_data = HomelyRuntimeData(
        coordinator=coordinator,
        access_token="access",
        refresh_token="refresh",
        expires_at=0,
        location_id=LOCATION_ID,
        last_data=data,
    )
    entry.runtime_data = runtime_data
    added: list[Any] = []
    for platform in (sensor, binary_sensor, lock, number):
        await platform.async_setup_entry(hass, entry, added.extend)
    return entry, runtime_data, added


def _unique_ids(entities: list[Any]) -> list[str]:
    return [entity.unique_id for entity in entities]


async def test_late_features_are_added_from_websocket_and_settle_refresh(hass):
    """Features Homely adds after pairing appear without a reload or duplicates."""
    full_lock = deepcopy(copy_location_data()["devices"][2])
    full_lock["features"]["battery"] = {"states": {"voltage": {"value": 5.9}}}
    refreshed = {"name": "Home", "devices": [full_lock]}
    data = {"name": "Home", "devices": [_just_paired_device()]}
    entry, runtime_data, added = await _setup_platforms(hass, data, refreshed)
    ids = _unique_ids(added)
    assert {f"{LOCK_ID}_networklinkaddress", f"{LOCK_ID}_online"} <= set(ids)
    assert f"{LOCK_ID}_lock" not in ids

    with (
        patch(CALL_LATER, return_value=lambda: None) as call_later,
        patch.object(hass.config_entries, "async_reload", AsyncMock()) as reload,
    ):
        # Websocket path: late features land in the cache for a known device.
        apply_websocket_event_to_data(
            runtime_data.last_data,
            _ws_event(
                [
                    {"feature": "lock", "stateName": "soundvolume", "value": 2},
                    {"feature": "battery", "stateName": "voltage", "value": 5.9},
                ]
            ),
        )
        runtime_data.coordinator.async_update_listeners()
        ids = _unique_ids(added)
        assert f"{LOCK_ID}_soundvolume" in ids
        assert f"{LOCK_ID}_battery_voltage" in ids

        # A value-only websocket update adds nothing.
        count = len(added)
        apply_websocket_event_to_data(
            runtime_data.last_data,
            _ws_event([{"feature": "lock", "stateName": "soundvolume", "value": 3}]),
        )
        runtime_data.coordinator.async_update_listeners()
        assert len(added) == count

        # API path: the settle refresh brings the full lock payload.
        assert call_later.call_count == 1
        assert call_later.call_args.args[1] == DISCOVERY_SETTLE_REFRESH_DELAY_SECONDS
        await call_later.call_args.args[2].target(None)

        ids = _unique_ids(added)
        assert f"{LOCK_ID}_lock" in ids
        assert len(ids) == len(set(ids))
        # Entities found by the settle refresh must not schedule another one.
        assert call_later.call_count == 1
        reload.assert_not_awaited()

    assert runtime_data.discovery_settle_refresh_unsub is None


async def test_lock_added_when_state_value_arrives_later(hass):
    """A lock whose state starts as null is added once Homely reports a value."""
    device = _just_paired_device()
    device["features"]["lock"] = {"states": {"state": {"value": None}}}
    data = {"name": "Home", "devices": [device]}
    entry, runtime_data, added = await _setup_platforms(hass, data)
    assert f"{LOCK_ID}_lock" not in _unique_ids(added)

    with patch(CALL_LATER, return_value=lambda: None):
        apply_websocket_event_to_data(
            runtime_data.last_data,
            _ws_event([{"feature": "lock", "stateName": "state", "value": False}]),
        )
        runtime_data.coordinator.async_update_listeners()

    assert _unique_ids(added).count(f"{LOCK_ID}_lock") == 1


async def test_late_metering_adds_meter_multiplier_once(hass):
    """A HAN meter that gains metering gets one multiplier entity."""
    data = {"name": "Home", "devices": [_just_paired_device()]}
    entry, runtime_data, added = await _setup_platforms(hass, data)

    with patch(CALL_LATER, return_value=lambda: None):
        for value in (1.0, 2.0):
            apply_websocket_event_to_data(
                runtime_data.last_data,
                _ws_event(
                    [{"feature": "metering", "stateName": "demand", "value": value}]
                ),
            )
            runtime_data.coordinator.async_update_listeners()

    assert _unique_ids(added).count(f"{LOCK_ID}_meter_multiplier") == 1


async def test_empty_metering_feature_adds_multiplier(hass):
    """Metering supports a multiplier even before its first state arrives."""
    data = {"name": "Home", "devices": [_just_paired_device()]}
    entry, runtime_data, added = await _setup_platforms(hass, data)

    with patch(CALL_LATER, return_value=lambda: None):
        data["devices"][0]["features"]["metering"] = {"states": {}}
        runtime_data.coordinator.async_update_listeners()

    assert _unique_ids(added).count(f"{LOCK_ID}_meter_multiplier") == 1


async def test_state_gains_null_value_key(hass):
    """A present null value creates an unknown sensor; a missing key does not."""
    device = _just_paired_device()
    device["features"]["battery"] = {"states": {"voltage": {}}}
    entry, runtime_data, added = await _setup_platforms(
        hass, {"name": "Home", "devices": [device]}
    )
    assert f"{LOCK_ID}_battery_voltage" not in _unique_ids(added)

    with patch(CALL_LATER, return_value=lambda: None):
        device["features"]["battery"]["states"]["voltage"]["value"] = None
        runtime_data.coordinator.async_update_listeners()

    assert _unique_ids(added).count(f"{LOCK_ID}_battery_voltage") == 1


async def test_discovery_is_skipped_while_unloading(hass):
    """Updates during unload must not add entities or schedule a refresh."""
    data = {"name": "Home", "devices": []}
    entry, runtime_data, added = await _setup_platforms(hass, data)
    count = len(added)
    entry.mock_state(hass, ConfigEntryState.UNLOAD_IN_PROGRESS)

    with patch(CALL_LATER) as call_later:
        updated = {"name": "Home", "devices": [_just_paired_device()]}
        runtime_data.last_data = updated
        runtime_data.coordinator.async_set_updated_data(updated)

    assert len(added) == count
    call_later.assert_not_called()


def test_signature_ignores_value_changes_but_not_missing_values():
    """Only state layout and whether a value is set may trigger rediscovery."""
    device = _just_paired_device()
    before = device_discovery_signature(device)
    device["features"]["diagnostic"]["states"]["networklinkaddress"]["value"] = "1"
    assert device_discovery_signature(device) == before

    device["features"]["diagnostic"]["states"]["networklinkaddress"]["value"] = None
    assert device_discovery_signature(device) != before


async def test_alarm_device_class_follows_late_model_without_recreating_entity(hass):
    device = _just_paired_device()
    device["features"]["alarm"] = {"states": {"alarm": {"value": False}}}
    initial = {"name": "Home", "devices": [device]}
    _, runtime_data, added = await _setup_platforms(hass, initial)
    alarm = next(entity for entity in added if entity.unique_id == f"{LOCK_ID}_alarm")
    assert alarm.device_class == "door"

    updated = deepcopy(initial)
    updated["devices"][0]["modelName"] = "Alarm Motion Sensor 2"
    runtime_data.coordinator.async_set_updated_data(updated)

    assert alarm.device_class == "motion"
    assert _unique_ids(added).count(f"{LOCK_ID}_alarm") == 1
