"""Runtime models for the Homely integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from time import monotonic
from typing import Any, cast

from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .websocket import HomelyWebSocket


@dataclass
class HomelyRuntimeData:
    """Runtime state for a loaded Homely config entry."""

    coordinator: DataUpdateCoordinator[dict[str, Any]]
    access_token: str
    refresh_token: str
    expires_at: float
    location_id: str
    last_data: dict[str, Any]
    websocket: HomelyWebSocket | None = None
    ws_status: str = "Not initialized"
    ws_status_reason: str | None = None
    last_disconnect_reason: str | None = None
    ws_status_listeners: list[Callable[[], None]] = field(default_factory=list)
    # "Last time X happened" debounce timestamps. Default to -inf (never), not
    # 0.0: a `monotonic() - ts < threshold` debounce treats 0.0 as "happened at
    # boot", which falsely fires when the machine's uptime is below the
    # threshold (e.g. a fresh CI runner or an appliance starting HA right after
    # boot), wrongly suppressing the first reconnect/refresh/warning.
    ws_disconnect_refresh_monotonic: float = float("-inf")
    # Failed initial/reconnect attempts schedule bounded REST snapshots so a
    # websocket outage cannot leave entity state stale until the daily poll.
    ws_outage_poll_backoff_level: int = 0
    ws_outage_poll_pending: bool = False
    ws_watchdog_reconnect_monotonic: float = float("-inf")
    ws_watchdog_last_warning_monotonic: float = float("-inf")
    ws_watchdog_last_reason: str | None = None
    ws_watchdog_last_action_at: datetime | None = None
    ws_watchdog_recovery_history_monotonic: list[float] = field(default_factory=list)
    # Last time a websocket event for a device missing from the cached snapshot
    # forced an early /home poll (new devices should not wait for the daily poll).
    ws_unknown_device_refresh_monotonic: float = float("-inf")
    # None until a poll actually succeeds; seeded setups must not fake one.
    last_successful_poll_monotonic: float | None = None
    last_data_activity_monotonic: float = field(default_factory=monotonic)
    last_successful_poll_at: datetime | None = None
    last_api_poll_status: str = "not_run"
    last_api_poll_status_code: int | None = None
    last_api_poll_detail: str | None = None
    last_api_poll_at: datetime | None = None
    next_api_retry_at: datetime | None = None
    next_api_retry_status_code: int | None = None
    next_api_retry_delay_seconds: int | None = None
    api_retry_unsub: Callable[[], None] | None = None
    last_websocket_event_monotonic: float | None = None
    last_websocket_event_at: datetime | None = None
    last_websocket_event_type: str | None = None
    last_ws_event_details: dict[str, Any] | None = None
    han_demand_last_event_monotonic: dict[str, float] = field(default_factory=dict)
    han_refresh_last_attempt_monotonic: float = float("-inf")
    last_armed_by: str | None = None
    last_armed_user_id: str | None = None
    last_armed_at: str | None = None
    last_armed_device_id: str | None = None
    last_disarmed_by: str | None = None
    last_disarmed_user_id: str | None = None
    last_disarmed_at: str | None = None
    last_disarmed_device_id: str | None = None
    api_available: bool = True
    # Exponential backoff for REST polling while the websocket carries live
    # data. Avoids hammering a rate-limited/broken API (HTTP 429/439) every
    # scan interval. -inf means "no backoff active".
    poll_backoff_until_monotonic: float = float("-inf")
    poll_backoff_level: int = 0
    tracked_device_ids: set[str] = field(default_factory=set)
    pending_removed_device_ids: set[str] = field(default_factory=set)
    pending_removal_confirmations: int = 0
    # One coalesced API refresh shortly after new entities were discovered, to
    # catch features Homely adds after pairing without a websocket event.
    discovery_settle_refresh_unsub: Callable[[], None] | None = None
    force_api_refresh_once: bool = False
    partner_code: int | str | None = None
    # Options the entry was loaded with, minus meter multipliers. A change that
    # only touches multipliers is applied live and must not trigger a reload.
    reload_options: dict[str, Any] = field(default_factory=dict)


type HomelyConfigEntry = ConfigEntry[HomelyRuntimeData]


def get_entry_runtime_data(entry: HomelyConfigEntry) -> HomelyRuntimeData:
    """Return runtime data for a loaded config entry."""
    runtime_data = getattr(entry, "runtime_data", None)
    if runtime_data is None:
        raise ValueError(f"Config entry {entry.entry_id} is not loaded")
    return cast(HomelyRuntimeData, runtime_data)
