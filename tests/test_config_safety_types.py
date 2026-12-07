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


@pytest.mark.parametrize(
    "text",
    [
        "update_campaign, remove_entity",
        "update_campaign remove_entity",
        "update_campaign;remove_entity",
        '"update_campaign,remove_entity"',
        "[update_campaign, remove_entity]",
        "\n    - update_campaign\n    - remove_entity",
        "\n    - [update_campaign, remove_entity]",
        '\n    - "update_campaign, remove_entity"',
    ],
)
def test_blocked_operations_written_as_text_block_each_name(tmp_path, text):
    """Kept as one string, "update_campaign, remove_entity" matches no
    operation, so the list the user wrote would block nothing."""
    safety = _load(tmp_path, f"safety:\n  blocked_operations: {text}\n").safety
    assert safety.blocked_operations == ["update_campaign", "remove_entity"]
    for operation in ("update_campaign", "remove_entity"):
        with pytest.raises(SafetyViolation):
            check_blocked_operation(operation, safety)
    check_blocked_operation("update", safety)


def test_blocked_operations_as_a_mapping_blocks_its_keys(tmp_path):
    safety = _load(
        tmp_path, "safety:\n  blocked_operations:\n    update_campaign: true\n"
    ).safety
    assert safety.blocked_operations == ["update_campaign"]


@pytest.mark.parametrize("value", ["true", "5", "[1]", "[update_campaign, true]"])
def test_blocked_operations_that_are_not_names_are_refused_by_name(tmp_path, value):
    with pytest.raises(ValueError, match="safety.blocked_operations"):
        _load(tmp_path, f"safety:\n  blocked_operations: {value}\n")


def test_a_blank_section_reads_as_empty(tmp_path):
    config = _load(tmp_path, "safety:\nads:\nviews:\n")
    assert config.safety.require_dry_run is True
    assert config.safety.blocked_operations == []
    assert config.ads.customer_id == ""
    assert config.views.enabled is False


@pytest.mark.parametrize(
    "section",
    ["google", "ga4", "ads", "gsc", "gtm", "merchant", "pagespeed", "reddit",
     "microsoft_ads", "safety", "views"],
)
def test_every_blank_section_loads_like_a_missing_one(tmp_path, section):
    # A section whose keys are all commented out parses as None in YAML.
    blank = _load(tmp_path, f"{section}:\n")
    missing = _load(tmp_path, "")
    assert getattr(blank, section) == getattr(missing, section)


def test_a_section_that_is_not_a_mapping_is_refused_by_name(tmp_path):
    with pytest.raises(ValueError, match="^safety must be a section"):
        _load(tmp_path, "safety: [1]\n")
