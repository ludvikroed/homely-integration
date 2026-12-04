"""Discover Homely device entities without reloading the entry."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HassJob, HomeAssistant, callback
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later

from .logging_helpers import _ctx
from .models import HomelyConfigEntry, HomelyRuntimeData
from .runtime_state import current_runtime_data

_LOGGER = logging.getLogger(__name__)

# Homely keeps adding features for a few seconds after pairing. Refresh once
# this long after the first discovery in a burst to catch features that
# arrived without a websocket event; later discoveries do not reset the delay.
DISCOVERY_SETTLE_REFRESH_DELAY_SECONDS = 30

type DeviceEntityFactory = Callable[[dict[str, Any]], Iterable[Entity]]
type DeviceSignature = tuple[
    Any, frozenset[str], frozenset[tuple[str, str, bool, bool]]
]


def device_discovery_signature(device: dict[str, Any]) -> DeviceSignature:
    """Return what decides a device's entities, ignoring changing values.

    Keep feature presence, value-key presence and nullness separate: an empty
    metering feature supports a multiplier, and a null value supports a sensor.
    """
    features_seen: set[str] = set()
    states_seen: set[tuple[str, str, bool, bool]] = set()
    features = device.get("features")
    if isinstance(features, dict):
        for feature_name, feature in features.items():
            if not isinstance(feature, dict):
                continue
            features_seen.add(str(feature_name))
            states = feature.get("states")
            if not isinstance(states, dict):
                continue
            for state_name, state in states.items():
                has_value_key = isinstance(state, dict) and "value" in state
                has_value = isinstance(state, dict) and state.get("value") is not None
                states_seen.add(
                    (str(feature_name), str(state_name), has_value_key, has_value)
                )
    return device.get("modelName"), frozenset(features_seen), frozenset(states_seen)


def _is_active(entry: HomelyConfigEntry, runtime_data: HomelyRuntimeData) -> bool:
    """Return whether discovery may still act for this runtime."""
    return (
        current_runtime_data(entry) is runtime_data
        and entry.state is not ConfigEntryState.UNLOAD_IN_PROGRESS
    )


def schedule_discovery_settle_refresh(
    hass: HomeAssistant,
    entry: HomelyConfigEntry,
    runtime_data: HomelyRuntimeData,
) -> None:
    """Schedule one API refresh after new entities were discovered."""
    if runtime_data.discovery_settle_refresh_unsub is not None:
        return

    async def _async_settle_refresh(_now: Any) -> None:
        # Keep the slot taken while refreshing so entities found by this
        # refresh do not schedule another one. Not forced, so an active API
        # failure backoff still applies.
        try:
            if _is_active(entry, runtime_data):
                await runtime_data.coordinator.async_refresh()
        finally:
            runtime_data.discovery_settle_refresh_unsub = None

    # Cancelled in async_unload_entry.
    runtime_data.discovery_settle_refresh_unsub = async_call_later(
        hass,
        DISCOVERY_SETTLE_REFRESH_DELAY_SECONDS,
        HassJob(_async_settle_refresh, cancel_on_shutdown=True),
    )


@callback
def async_setup_dynamic_device_entities(
    hass: HomeAssistant,
    entry: HomelyConfigEntry,
    runtime_data: HomelyRuntimeData,
    async_add_entities: AddEntitiesCallback,
    entity_factory: DeviceEntityFactory,
    *,
    static_entities: Iterable[Entity] = (),
) -> None:
    """Add device entities now and whenever new ones become discoverable."""
    coordinator = runtime_data.coordinator
    known_unique_ids: set[str] = set()
    signatures: dict[str, DeviceSignature] = {}

    def _new_entities() -> list[Entity]:
        data = coordinator.data or runtime_data.last_data or {}
        devices = data.get("devices") if isinstance(data, dict) else None
        if not isinstance(devices, list):
            return []

        new_entities: list[Entity] = []
        for device in devices:
            if not isinstance(device, dict):
                continue
            device_id = str(device.get("id"))
            signature = device_discovery_signature(device)
            if signatures.get(device_id) == signature:
                continue
            signatures[device_id] = signature
            for entity in entity_factory(device):
                unique_id = entity.unique_id
                if unique_id is None or unique_id in known_unique_ids:
                    continue
                known_unique_ids.add(unique_id)
                new_entities.append(entity)
        return new_entities

    async_add_entities([*static_entities, *_new_entities()])

    @callback
    def _handle_coordinator_update() -> None:
        if not _is_active(entry, runtime_data):
            return
        new_entities = _new_entities()
        if not new_entities:
            return
        _LOGGER.info(
            "Adding newly discovered Homely entities %s count=%s",
            _ctx(entry.entry_id, runtime_data.location_id),
            len(new_entities),
        )
        async_add_entities(new_entities)
        schedule_discovery_settle_refresh(hass, entry, runtime_data)

    entry.async_on_unload(coordinator.async_add_listener(_handle_coordinator_update))
