"""Safety settings read from YAML keep their meaning when written as text."""

import pytest

from adloop.config import load_config
from adloop.safety.guards import SafetyViolation, check_blocked_operation, check_budget_cap


def _load(tmp_path, text):
    f = tmp_path / "config.yaml"
    f.write_text(text)
    return load_config(str(f))


@pytest.mark.parametrize("key", ["allow_chat_approval", "two_phase_apply", "require_dry_run"])
@pytest.mark.parametrize("word", ["false", "no", "off", "0"])
def test_text_false_is_false(tmp_path, key, word):
    assert getattr(_load(tmp_path, f'safety:\n  {key}: "{word}"\n').safety, key) is False


@pytest.mark.parametrize("key", ["allow_chat_approval", "two_phase_apply", "require_dry_run"])
def test_text_true_is_true(tmp_path, key):
    assert getattr(_load(tmp_path, f'safety:\n  {key}: "True"\n').safety, key) is True


def test_unrecognized_flag_value_keeps_the_stricter_setting(tmp_path):
    safety = _load(
        tmp_path,
        "safety:\n  allow_chat_approval: maybe\n  two_phase_apply: maybe\n"
        "  require_dry_run: maybe\n",
    ).safety
    assert safety.allow_chat_approval is False
    assert safety.two_phase_apply is True
    assert safety.require_dry_run is True


def test_blank_flag_uses_the_default(tmp_path):
    safety = _load(tmp_path, "safety:\n  allow_chat_approval:\n  two_phase_apply:\n").safety
    assert safety.allow_chat_approval is False
    assert safety.two_phase_apply is False


def test_blocked_operations_single_name(tmp_path):
    safety = _load(tmp_path, "safety:\n  blocked_operations: update_campaign\n").safety
    assert safety.blocked_operations == ["update_campaign"]
    check_blocked_operation("update", safety)
    with pytest.raises(SafetyViolation):
        check_blocked_operation("update_campaign", safety)


def test_blocked_operations_blank_is_empty(tmp_path):
    safety = _load(tmp_path, "safety:\n  blocked_operations:\n").safety
    assert safety.blocked_operations == []
    check_blocked_operation("update_campaign", safety)


def test_numeric_limits_given_as_text(tmp_path):
    safety = _load(
        tmp_path, 'safety:\n  max_daily_budget: "20"\n  max_bid_increase_pct: "50"\n'
    ).safety
    assert safety.max_daily_budget == 20.0
    assert safety.max_bid_increase_pct == 50
    assert isinstance(safety.max_bid_increase_pct, int)
    check_budget_cap(10.0, safety)
    with pytest.raises(SafetyViolation):
        check_budget_cap(25.0, safety)


@pytest.mark.parametrize(
    "value", ["lots", "true", "[1]", '"nan"', '"inf"', ".nan", ".inf", '"1e400"']
)
def test_unusable_limit_names_the_setting(tmp_path, value):
    with pytest.raises(ValueError, match="safety.max_daily_budget"):
        _load(tmp_path, f"safety:\n  max_daily_budget: {value}\n")
