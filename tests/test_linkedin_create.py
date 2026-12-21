"""LinkedIn Ads creation and lead forms (no network).

Request shapes follow what LinkedIn accepted on a live ad account in
December 2026: everything is created as a draft, lead forms go out with
option ids, and a form edit is one top-level $set of the whole content.
"""

from __future__ import annotations

import pytest

from adloop.config import AdLoopConfig, LinkedInAdsConfig, SafetyConfig
from adloop.linkedin_ads import create as C
from adloop.linkedin_ads import lead_forms as L
from adloop.linkedin_ads import write as W
from adloop.linkedin_ads.auth import LinkedInAdsApiError
from adloop.safety.preview import get_plan

ACCOUNT = "562166034"
META = {"ad_account_id": ACCOUNT, "name": "AdLoop", "currency": "EUR", "type": "BUSINESS",
        "owner": "urn:li:organization:147129196", "serving_statuses": []}
GEO = "urn:li:geo:101282230"


def _config() -> AdLoopConfig:
    return AdLoopConfig(
        linkedin_ads=LinkedInAdsConfig(client_id="cid", client_secret="secret-value", ad_account_id=ACCOUNT),
        safety=SafetyConfig(max_daily_budget=100.0),
    )


@pytest.fixture
def linkedin(monkeypatch):
    state = {
        "entities": {
            f"adAccounts/{ACCOUNT}/adCampaignGroups/11": {"id": 11, "name": "Group", "status": "ACTIVE"},
            f"adAccounts/{ACCOUNT}/adCampaigns/22": {"id": 22, "name": "Leads", "status": "DRAFT", "type": "SPONSORED_UPDATES",
                                                    "objectiveType": "LEAD_GENERATION"},
            f"adAccounts/{ACCOUNT}/adCampaigns/23": {"id": 23, "name": "Text", "status": "DRAFT", "type": "TEXT_AD",
                                                    "objectiveType": "WEBSITE_VISIT"},
            "leadForms/77": {
                "id": 77, "name": "Form", "state": "PUBLISHED", "owner": {"sponsoredAccount": f"urn:li:sponsoredAccount:{ACCOUNT}"},
                "creationLocale": {"country": "DE", "language": "de"},
                "content": {"headline": {"localized": {"de_DE": "Alt"}}, "questions": [{"questionId": 5, "name": "email", "predefinedField": "EMAIL"}],
                            "legalInfo": {"legalInfoId": 9, "privacyPolicyUrl": "https://example.com/privacy"}},
            },
        },
        "writes": [],
    }

    def li_get(config, path, params=None, **kw):
        if path not in state["entities"]:
            raise LinkedInAdsApiError("not found", status=404)
        return state["entities"][path]

    def li_write(config, path, body, **kw):
        state["writes"].append((path, body, kw.get("restli_method")))
        return {}, {"x-restli-id": "urn:li:sponsoredCampaign:999"}

    for module in (C, L, W):
        monkeypatch.setattr(module, "li_get", li_get, raising=False)
        monkeypatch.setattr(module, "li_write", li_write, raising=False)
        monkeypatch.setattr(module, "account_meta", lambda config, ad_account_id="": META, raising=False)
    monkeypatch.setattr("adloop.linkedin_ads.targeting.resolve_values", lambda config, values: ({GEO: "Germany"}, None))
    monkeypatch.setattr("adloop.linkedin_ads.planning.resolve_facet", lambda config, facet: {"locations": "locations", "languages": "interfaceLocales"}.get(facet, facet))
    monkeypatch.setattr("adloop.microsoft_ads.manage._common._check_url", lambda url, errors, warnings, field="": None)
    return state


def _apply(config, draft):
    assert "plan_id" in draft, draft
    plan = get_plan(draft["plan_id"])
    W.preflight(config, plan)
    return W.apply_plan(config, plan)


def test_a_campaign_is_created_as_a_draft_with_safe_defaults(linkedin):
    config = _config()
    draft = C.draft_linkedin_campaign(config, campaign_group_id="11", name="Leads DE", objective="lead_generation",
                                      targeting={"locations": [GEO]}, language="de", daily_budget=20)
    assert draft["changes"]["status_on_create"] == "DRAFT"
    assert draft["changes"]["targeting"].startswith("Locations: Germany")

    result = _apply(config, draft)

    path, body, method = linkedin["writes"][0]
    assert (path, method) == (f"adAccounts/{ACCOUNT}/adCampaigns", "CREATE")
    assert body["status"] == "DRAFT" and body["politicalIntent"] == "NOT_POLITICAL"
    assert (body["objectiveType"], body["optimizationTargetType"], body["costType"]) == ("LEAD_GENERATION", "MAX_LEAD", "CPM")
    assert body["offsiteDeliveryEnabled"] is False and body["audienceExpansionEnabled"] is False
    assert body["associatedEntity"] == "urn:li:organization:147129196"
    assert body["locale"] == {"country": "DE", "language": "de"}
    groups = {next(iter(g["or"])): next(iter(g["or"].values())) for g in body["targetingCriteria"]["include"]["and"]}
    # One interface language (LinkedIn refuses several), and the card says
    # what that leaves out.
    assert groups["urn:li:adTargetingFacet:interfaceLocales"] == ["urn:li:locale:de_DE"]
    assert any("set to German" in w and "second campaign" in w for w in draft["warnings"])
    assert result["campaign_id"] == "999"
    # The card reads as words, not as API identifiers.
    assert (draft["changes"]["objective"], draft["changes"]["ad_format"], draft["changes"]["bidding"]) == (
        "Lead generation", "Single image", "Automated (most leads)")
    assert not any("_linkedin_" in w for w in draft["warnings"])


def test_campaign_combinations_linkedin_refuses_are_caught_in_the_draft(linkedin):
    config = _config()
    base = dict(campaign_group_id="11", name="x", targeting={"locations": [GEO]}, daily_budget=10)
    assert "manual bidding" in str(C.draft_linkedin_campaign(config, objective="website_visits", ad_format="text_ad", **base))
    assert "Text ads run with" in str(C.draft_linkedin_campaign(config, objective="lead_generation", ad_format="text_ad", bidding="manual", bid=2, **base))
    assert "needs a bid" in str(C.draft_linkedin_campaign(config, objective="website_visits", bidding="manual", **base))
    assert "exceeds" in str(C.draft_linkedin_campaign(config, objective="website_visits", **dict(base, daily_budget=500)))
    assert "location" in str(C.draft_linkedin_campaign(config, objective="website_visits", **dict(base, targeting={})))


def test_a_lead_ad_promotes_a_post_and_opens_the_form(linkedin):
    config = _config()
    draft = C.draft_linkedin_ad(config, campaign_id="22", post="https://www.linkedin.com/feed/update/urn:li:share:7538675255972663296",
                                lead_form_id="77", call_to_action="request_demo")
    _apply(config, draft)

    path, body, method = linkedin["writes"][0]
    assert (path, method) == (f"adAccounts/{ACCOUNT}/creatives", "CREATE")
    assert body["content"] == {"reference": "urn:li:share:7538675255972663296"}
    assert body["leadgenCallToAction"] == {"destination": "urn:li:adForm:77", "label": "REQUEST_DEMO"}
    assert body["intendedStatus"] == "DRAFT"


def test_an_activity_link_and_a_missing_form_are_refused(linkedin):
    config = _config()
    assert "activity" in str(C.draft_linkedin_ad(config, campaign_id="22", post="urn:li:activity:123", lead_form_id="77"))
    assert "lead_form_id" in str(C.draft_linkedin_ad(config, campaign_id="22", post="urn:li:share:1"))


def test_a_text_ad_checks_its_lengths(linkedin):
    config = _config()
    assert "at most 25" in str(C.draft_linkedin_ad(config, campaign_id="23", headline="x" * 26, description="ok", landing_page="https://example.com"))
    _apply(config, C.draft_linkedin_ad(config, campaign_id="23", headline="Google Ads per KI", description="Jede Änderung erst als Vorschau.",
                                        landing_page="https://example.com"))
    assert linkedin["writes"][0][1]["content"]["textAd"]["headline"] == "Google Ads per KI"


def test_a_group_total_budget_needs_an_end_date(linkedin):
    assert "end date" in str(C.draft_linkedin_campaign_group(_config(), name="G", total_budget=100))


def test_a_lead_form_maps_questions_and_gives_options_ids(linkedin):
    config = _config()
    draft = L.draft_linkedin_lead_form(config, name="Form", headline="Demo", language="de", privacy_policy_url="https://example.com/privacy",
                                       questions=["first_name", "work_email", {"text": "Budget?", "options": ["klein", "groß"]}])
    _apply(config, draft)

    path, body, method = linkedin["writes"][0]
    assert (path, method) == ("leadForms", "CREATE")
    questions = body["content"]["questions"]
    assert [q.get("predefinedField") for q in questions] == ["FIRST_NAME", "WORK_EMAIL", None]
    assert questions[0]["question"] == {"localized": {"de_DE": "Vorname"}}
    assert [o["id"] for o in questions[2]["questionDetails"]["multipleChoiceQuestionDetails"]["options"]] == [1, 2]


def test_lead_form_inputs_linkedin_refuses_are_caught(linkedin):
    config = _config()
    assert "privacy_policy_url" in str(L.draft_linkedin_lead_form(config, name="F", headline="H", questions=["email"]))
    assert "Unknown question" in str(L.draft_linkedin_lead_form(config, name="F", headline="H", questions=["shoe_size"],
                                                                privacy_policy_url="https://example.com/p"))
    assert "at most 12" in str(L.draft_linkedin_lead_form(config, name="F", headline="H", privacy_policy_url="https://example.com/p",
                                                          questions=[{"text": f"Q{i}"} for i in range(13)]))


def test_a_form_edit_is_one_set_of_the_whole_content_without_read_only_ids(linkedin):
    config = _config()
    _apply(config, L.draft_linkedin_lead_form_update(config, lead_form_id="77", headline="Neu"))

    path, body, _ = linkedin["writes"][0]
    assert path == "leadForms/77"
    assert list(body["patch"]) == ["$set"]
    content = body["patch"]["$set"]["content"]
    assert content["headline"] == {"localized": {"de_DE": "Neu"}}
    assert "legalInfoId" not in content["legalInfo"] and "questionId" not in content["questions"][0]


def test_archiving_a_form_needs_a_double_confirmation(linkedin):
    draft = L.draft_linkedin_lead_form_update(_config(), lead_form_id="77", archive=True)
    assert draft["requires_double_confirm"] is True
    assert draft["changes"]["new_state"] == "ARCHIVED"


def test_a_new_campaign_with_only_a_total_budget_is_held_to_the_daily_cap(linkedin):
    from datetime import datetime, timedelta, timezone

    today = datetime.now(timezone.utc).date()
    base = dict(campaign_group_id="11", name="x", objective="website_visits", targeting={"locations": [GEO]},
                start_date=(today + timedelta(days=1)).isoformat(), end_date=(today + timedelta(days=10)).isoformat())
    assert "exceeds maximum 100.00" in C.draft_linkedin_campaign(_config(), total_budget=5000, **base)["error"]
    draft = C.draft_linkedin_campaign(_config(), total_budget=900, **base)
    assert draft["changes"]["daily_equivalent"] == 90.0
    # With a daily budget the total is a limit, not a rate.
    assert "plan_id" in C.draft_linkedin_campaign(_config(), total_budget=5000, daily_budget=50, **base)

    config = _config()
    config.safety.max_daily_budget = 50
    with pytest.raises(ValueError, match="exceeds maximum 50.00"):
        W.preflight(config, get_plan(draft["plan_id"]))


@pytest.mark.parametrize("status, retired", [(0, True), (503, True), (400, False)])
def test_a_create_without_an_answer_is_not_left_to_be_repeated(linkedin, monkeypatch, status, retired):
    from adloop.safety.outcomes import PartialApplyError

    config = _config()
    draft = C.draft_linkedin_campaign_group(config, name="G")

    def lost(*_args, **_kwargs):
        raise LinkedInAdsApiError("Could not reach LinkedIn for x (ReadTimeout); try again.", status=status)

    monkeypatch.setattr(W, "li_write", lost)
    with pytest.raises(PartialApplyError if retired else LinkedInAdsApiError) as err:
        W.apply_plan(config, get_plan(draft["plan_id"]))
    assert ("may or may not exist" in str(err.value) and "try again" not in str(err.value)) is retired
