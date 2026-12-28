"""Asset drafts ask Google first: a refusal comes back instead of a preview (ads/early_check.py)."""

from __future__ import annotations

import json

import pytest
from google.ads.googleads.errors import GoogleAdsException
from google.ads.googleads.v25.errors.types import errors as E

from adloop.ads import assets, early_check, write
from adloop.config import AdLoopConfig, AdsConfig, SafetyConfig
from adloop.safety import preview as preview_store
from adloop.safety.preview import ChangePlan
from tests.test_policy import ad_error

CID = "1234567890"
CAMPAIGN = "555"


def limit_error(limit_type="CALLOUT_CAMPAIGN_ASSETS_PER_CAMPAIGN", limit=20, existing=20, enclosing=CAMPAIGN):
    return E.GoogleAdsError(
        error_code=E.ErrorCode(resource_count_limit_exceeded_error="RESOURCE_LIMIT"),
        message="The number of resources exceeds the limit.",
        details=E.ErrorDetails(resource_count_details=E.ResourceCountDetails(
            enclosing_id=enclosing, limit=limit, limit_type=limit_type, existing_count=existing)),
    )


def refusal(*errors):
    return GoogleAdsException(None, None, E.GoogleAdsFailure(errors=list(errors)), "req1")


@pytest.fixture(autouse=True)
def _plans():
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())
    yield
    preview_store.set_plan_store(preview_store.InMemoryPlanStore())


@pytest.fixture
def config(tmp_path) -> AdLoopConfig:
    return AdLoopConfig(
        ads=AdsConfig(customer_id=CID),
        safety=SafetyConfig(require_dry_run=False, log_file=str(tmp_path / "audit.log")),
    )


@pytest.fixture
def google(monkeypatch):
    """Answer the check with an error, or with None for "fine"; records the plans it was asked about."""
    asked: list[ChangePlan] = []

    def answer(error):
        def validate(_config, plan):
            asked.append(plan)
            if error is not None:
                raise error
            return {"validated_calls": 1, "skipped_calls": 0}
        monkeypatch.setattr(write, "_validate_with_google", validate)
        return asked

    monkeypatch.setattr(write, "_validate_urls", lambda urls, timeout=10: ({u: None for u in urls}, {}))
    return answer


def _callouts(config, **where):
    return assets.draft_callouts(config, customer_id=CID, callouts=["Free shipping"],
                                 **(where or {"campaign_id": CAMPAIGN}))


def _pending(config) -> list:
    return list(preview_store._active_store._plans.values())


def test_a_full_campaign_is_said_at_the_draft_with_the_limit_and_the_count(config, google):
    google(refusal(limit_error()))

    result = _callouts(config)

    assert "plan_id" not in result
    assert "no preview" in result["error"]
    assert result["details"] == [
        "Google allows at most 20 callouts per campaign; campaign 555 has 20. To make room, remove a link the "
        'user no longer wants first (remove_entity with entity_type="campaign_asset"), or add fewer.'
    ]
    assert not _pending(config)


def test_a_change_google_accepts_gets_its_preview_and_still_needs_the_test_run(config, google):
    asked = google(None)

    result = _callouts(config)

    assert result["status"] == "PENDING_CONFIRMATION"
    assert [plan.plan_id for plan in asked] == [result["plan_id"]]
    # Two-phase apply counts the user's own test run, never this check.
    assert preview_store.get_plan(result["plan_id"]).dry_run_result is None


def test_the_check_is_not_an_entry_in_the_change_log(config, google):
    google(refusal(limit_error()))
    _callouts(config)
    google(None)
    _callouts(config)
    from pathlib import Path

    assert not Path(config.safety.log_file).exists()


@pytest.mark.parametrize("error", [
    ConnectionError("no route"),
    RuntimeError("Quota exceeded"),
    refusal(E.GoogleAdsError(error_code=E.ErrorCode(quota_error="RESOURCE_EXHAUSTED"), message="Too many requests")),
    refusal(E.GoogleAdsError(error_code=E.ErrorCode(internal_error="TRANSIENT_ERROR"), message="Try again")),
    refusal(E.GoogleAdsError(
        error_code=E.ErrorCode(authorization_error="USER_PERMISSION_DENIED"), message="No permission")),
])
def test_a_check_that_could_not_be_made_keeps_the_preview(config, google, error):
    google(error)
    assert _callouts(config)["status"] == "PENDING_CONFIRMATION"


@pytest.mark.parametrize(("limit_type", "expected"), [
    ("SITELINK_AD_GROUP_ASSETS_PER_AD_GROUP", "at most 20 sitelinks per ad group; ad group 555 has 20"),
    ("CALLOUT_CUSTOMER_ASSETS_PER_CUSTOMER", "at most 20 callouts per account; this account has 20"),
    ("HOTEL_CALLOUT_CAMPAIGN_ASSETS_PER_CAMPAIGN", "at most 20 hotel callout assets per campaign"),
])
def test_the_limit_names_its_level(limit_type, expected, config, google):
    google(refusal(limit_error(limit_type)))
    assert expected in _callouts(config)["details"][0]


def test_a_limit_without_figures_keeps_googles_own_words(config, google):
    for error in (limit_error(limit=0), limit_error("PAGE_FEED_ASSET_SETS_PER_CUSTOMER")):
        google(refusal(error))
        assert "The number of resources exceeds the limit." in _callouts(config)["details"][0]


def test_every_other_refusal_of_the_change_comes_back_at_the_draft_too(config, google):
    google(refusal(E.GoogleAdsError(
        error_code=E.ErrorCode(mutate_error="RESOURCE_NOT_FOUND"), message="Resource was not found.")))
    assert "Resource was not found." in _callouts(config)["details"][0]

    google(refusal(ad_error(("SYMBOLS", ["Free >>> shipping"]))))
    result = _callouts(config)
    assert result["policy_findings"] == [{"policy": "SYMBOLS", "effect": "PROHIBITED", "text": "Free >>> shipping"}]
    assert "plan_id" not in result["policy_next_step"]
    json.dumps(result)


def test_linking_names_the_full_campaign(config, google):
    google(refusal(limit_error()))
    plan = ChangePlan(operation="link_assets", entity_type="campaign_asset", customer_id=CID, changes={
        "assets": [], "campaigns": [{"campaign_id": "1", "campaign_name": "Brand"},
                                    {"campaign_id": CAMPAIGN, "campaign_name": "Search | US"}]})
    assert "campaign 'Search | US' has 20" in early_check.refused_by_google(config, plan)["details"][0]


SITELINK = {"link_text": "Pricing", "final_url": "https://example.com/pricing"}


@pytest.mark.parametrize("draft", [
    lambda c: assets.draft_structured_snippets(
        c, customer_id=CID, campaign_id=CAMPAIGN,
        snippets=[{"header": "Services", "values": ["Setup", "Audit", "Training"]}]),
    lambda c: assets.draft_business_name_asset(c, customer_id=CID, campaign_id=CAMPAIGN, business_name="Acme"),
    lambda c: write.draft_sitelinks(c, customer_id=CID, campaign_id=CAMPAIGN, sitelinks=[SITELINK, SITELINK]),
])
def test_the_other_asset_drafts_ask_too(draft, config, google):
    google(None)
    assert draft(config)["status"] == "PENDING_CONFIRMATION"
    google(refusal(limit_error()))
    assert "no preview" in draft(config)["error"]


def test_every_draft_that_adds_a_linked_asset_asks_google_before_it_stores_the_plan():
    """Images are left out: the check would send every file twice."""
    import inspect

    for draft in (assets.draft_callouts, assets.draft_structured_snippets, assets.draft_business_name_asset,
                  assets.link_asset_to_customer, assets.draft_asset_links, assets.draft_call_asset,
                  assets.draft_promotion, assets.draft_price_asset, write.draft_sitelinks):
        source = inspect.getsource(draft)
        assert source.index("refused_by_google(config, plan)") < source.index("store_plan(plan)"), draft.__name__
