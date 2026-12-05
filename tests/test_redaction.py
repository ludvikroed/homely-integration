"""Tests for lock access redaction."""

import pytest

from custom_components.homely.redaction import REDACTED, redact_payload


@pytest.mark.parametrize("malformed", [[], {"unexpected": True}])
def test_redact_payload_tolerates_non_string_change_fields(malformed):
    """An invalid field must not prevent redaction of a recognized access field."""
    payload = [
        {"feature": malformed, "stateName": "LastPinUsed", "value": "synthetic-pin"},
        {"feature": "Tags", "stateName": malformed, "value": "synthetic-tag"},
        {"feature": malformed, "stateName": malformed, "value": 7.25},
    ]

    redacted = redact_payload(payload)

    assert [change["value"] for change in redacted] == [REDACTED, REDACTED, 7.25]
    assert payload[0]["value"] == "synthetic-pin"
