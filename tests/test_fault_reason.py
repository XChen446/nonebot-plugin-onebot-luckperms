import pytest

from nonebot_plugin_onebot_luckperms.faults import Fault, REASONS


def test_reason_accepts_only_whitelisted_tokens():
    assert Fault("unavailable", "apply", "command", reason="session_missing").reason == "session_missing"
    for bad in ("", "free text", "SESSION_MISSING", "arbitrary"):
        assert bad not in REASONS
        with pytest.raises(ValueError):
            Fault("unavailable", "apply", "command", reason=bad)


def test_reason_is_none_by_default_and_does_not_affect_category():
    plain = Fault("unavailable", "apply", "command")
    assert plain.reason is None
    withreason = Fault("unavailable", "apply", "command", reason="session_terminal")
    assert (withreason.category, withreason.phase, withreason.source) == ("unavailable", "apply", "command")


def test_reason_does_not_collide_with_bridge_code_vocabulary():
    """The two vocabularies are independent: a reason never authorizes or parses as a code."""
    from nonebot_plugin_onebot_luckperms.faults import BRIDGE_FAULT_CODES
    # Overlap is allowed only if intentional; assert we did not reuse wire semantics.
    assert "session_missing" not in BRIDGE_FAULT_CODES
    assert "session_terminal" not in BRIDGE_FAULT_CODES


def test_reason_survives_positional_compatibility():
    """Trailing fields keep the six established positional arguments working."""
    fault = Fault("http", "read", "rest", 404, None, 2, 5, 1.5, "preread_empty")
    assert (fault.status, fault.attempts, fault.requests, fault.retry_after, fault.reason) == (404, 2, 5, 1.5, "preread_empty")
