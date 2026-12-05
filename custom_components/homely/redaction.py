"""Redaction helpers for Homely diagnostics and logs."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

REDACTED = "**REDACTED**"
# Lock access features and states, matched as dict keys or websocket fields.
_ACCESS_KEYS = {"pins", "tags", "lastpinused", "lasttagscanned"}


def _casefold(value: object) -> str | None:
    """Return a casefolded string for a textual key or field."""
    return value.casefold() if isinstance(value, str) else None


def is_lock_access_change(feature: object, state_name: object) -> bool:
    """Return whether a feature/state pair carries lock access data."""
    return _casefold(feature) in _ACCESS_KEYS or _casefold(state_name) in _ACCESS_KEYS


def redact_payload(value: Any, extra_keys: Collection[str] = ()) -> Any:
    """Return a copy with lock access data and extra keys redacted.

    Keys are matched case-insensitively. Extra keys must be casefolded.
    """
    if isinstance(value, dict):
        access_change = is_lock_access_change(
            value.get("feature"), value.get("stateName")
        )
        return {
            key: (
                REDACTED
                if (folded := _casefold(key)) in _ACCESS_KEYS
                or folded in extra_keys
                or (access_change and key == "value")
                else redact_payload(item, extra_keys)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_payload(item, extra_keys) for item in value]
    return value


def snapshot_without_lock_access(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Copy a snapshot, dropping access features and states before storage."""
    return {
        key: _without_lock_access(value)
        for key, value in snapshot.items()
        if _casefold(key) not in _ACCESS_KEYS
    }


def _without_lock_access(value: Any) -> Any:
    if isinstance(value, dict):
        return snapshot_without_lock_access(value)
    if isinstance(value, list):
        return [_without_lock_access(item) for item in value]
    return value
