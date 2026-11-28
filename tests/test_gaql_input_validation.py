"""Read tools must not put unchecked ids or dates into the GAQL text."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from adloop.ads import pmax, read
from adloop.config import AdLoopConfig, AdsConfig

BAD_IDS = ["1 OR 1=1", "123' OR '1'='1", "12 AND campaign.name LIKE '%x'"]


@pytest.fixture
def config() -> AdLoopConfig:
    return AdLoopConfig(ads=AdsConfig(customer_id="123-456-7890"))


@pytest.mark.parametrize("bad", BAD_IDS)
@pytest.mark.parametrize(
    "func",
    [read.get_negative_keywords, read.get_audience_performance, pmax.get_asset_performance],
)
def test_bad_campaign_id_never_reaches_gaql(config, func, bad):
    with patch("adloop.ads.gaql.execute_query") as run:
        result = func(config, customer_id="1234567890", campaign_id=bad)
    assert "numeric" in result["error"]
    run.assert_not_called()


@pytest.mark.parametrize("bad", BAD_IDS)
def test_detailed_asset_performance_rejects_bad_campaign_id(config, bad):
    with patch("adloop.ads.gaql.execute_query") as run:
        result = pmax.get_detailed_asset_performance(config, customer_id="1234567890", campaign_id=bad)
    assert "numeric" in result["error"]
    run.assert_not_called()


@pytest.mark.parametrize("bad", ["2024-01-01' OR '1", "last week", "2024-1-1"])
def test_bad_date_is_rejected(bad):
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        read._date_clause(bad, "2024-01-31")
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        read._date_clause("2024-01-01", bad)


def test_good_values_still_build_the_query(config):
    assert read._date_clause("2024-01-01", "2024-01-31") == (
        "AND segments.date BETWEEN '2024-01-01' AND '2024-01-31'"
    )
    assert read._date_clause("", "") == "AND segments.date DURING LAST_30_DAYS"
    with patch("adloop.ads.gaql.execute_query", return_value=[]) as run:
        read.get_negative_keywords(config, customer_id="1234567890", campaign_id="42")
    assert "campaign.id = 42" in run.call_args[0][2]
