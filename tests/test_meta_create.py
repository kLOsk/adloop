"""Creating Meta campaigns, ad sets and ads (no network).

Everything is created paused; the dry run sends the same request for Meta to
check only; what Meta would switch on by itself is switched off.
"""

from __future__ import annotations

import json
import struct
from datetime import timedelta

import pytest
import requests

from adloop.ads.write import confirm_and_apply
from adloop.meta_ads import create as C
from adloop.meta_ads import write as W
from adloop.meta_ads.pages import list_meta_pages
from adloop.safety.card_pictures import picture_rows
from adloop.safety.card_view import _effect, card_view
from adloop.safety.outcomes import PartialApplyError
from adloop.safety.preview import get_plan
from tests.test_meta_ads import account, config, graph, graph_error  # noqa: F401 - fixtures
from tests.test_meta_write import NOW, _apply, meta  # noqa: F401 - fixtures

SCOPES = ("ads_read", "ads_management", "pages_show_list", "pages_read_engagement")
LINK = "https://www.example.com/shop"


def created(path, new_id):
    """Meta's answer to a create: an id, or only "success" when asked to check."""
    def answer(params):
        return {"success": True} if "validate_only" in str(params.get("execution_options")) else {"id": new_id}
    return ("POST", path, answer)


@pytest.fixture
def ads(meta, monkeypatch):  # noqa: F811
    """An account with a page, a pixel, a campaign and an ad set to build on."""
    meta.on("me/permissions", {"data": [{"permission": p, "status": "granted"} for p in SCOPES]})
    meta.on("act_100", account(min_daily_budget="100", min_campaign_group_spend_cap="10000"))
    meta.on("act_100/promote_pages", {"data": [
        {"id": "700", "name": "Shop", "is_published": True, "connected_instagram_account": {"id": "900", "username": "shop"}},
        {"id": "701", "name": "Old", "is_published": False}]})
    meta.on("act_100/adspixels", {"data": [{"id": "800", "name": "Website", "last_fired_time": "2026-12-25T08:00:00+0000"}]})
    meta.on("act_100/targetingsentencelines", {"targetingsentencelines": [
        {"content": "Location:", "children": ["Germany"]}, {"content": "Placements:", "children": ["on pages: Feed"]}]})
    for path, new_id in (("campaigns", "11"), ("adsets", "21"), ("ads", "31")):
        method, route, answer = created(f"act_100/{path}", new_id)
        meta.on(route, answer, method)
        meta.on(new_id, {"id": new_id, "status": "PAUSED", "effective_status": "PAUSED"})
    meta.on("act_100/adimages", {"images": {"bytes": {"hash": "abc123"}}}, "POST")
    meta.campaign = {"id": "10", "account_id": "100", "name": "Winter", "status": "PAUSED", "objective": "OUTCOME_TRAFFIC",
                     "buying_type": "AUCTION", "special_ad_categories": []}
    meta.ad_set = {"id": "20", "account_id": "100", "name": "Germany", "status": "PAUSED", "billing_event": "IMPRESSIONS",
                   "optimization_goal": "LANDING_PAGE_VIEWS",
                   "campaign": {"id": "10", "name": "Winter", "status": "PAUSED", "objective": "OUTCOME_TRAFFIC"}}
    meta.on("10", lambda _p: dict(meta.campaign))
    meta.on("20", lambda _p: dict(meta.ad_set))
    monkeypatch.setattr(C, "_check_link", lambda link, field, errors, warnings: str(link or "").strip()
                        or errors.append(f"{field} is required.") or "")
    monkeypatch.setattr(C, "_image", lambda ref, label, errors, warnings: {
        "url": ref, "sha256": "x", "mime_type": "image/png", "width": 1080, "height": 1080})
    monkeypatch.setattr(C, "_image_bytes", lambda payload: b"png")
    monkeypatch.setattr(C, "_video", lambda *a: None)
    monkeypatch.setattr(C.time, "sleep", lambda _s: None)
    return meta


def sent(ads, index=-1):  # noqa: F811
    path, params = ads.sent()[index]
    return path, {k: json.loads(v) if v[:1] in "[{" else v for k, v in params.items()}


def ad_set(config, **kw):  # noqa: F811
    return C.draft_meta_ad_set(config, **{"campaign_id": "10", "name": "Berlin", "daily_budget": 10,
                                          "countries": ["US"], **kw})


def ad(config, **kw):  # noqa: F811
    return C.draft_meta_ad(config, **{"ad_set_id": "20", "name": "Blue", "page_id": "700", "message": "Hello",
                                      "headline": "Shop", "link": LINK, "image": "https://example.com/a.png", **kw})


# ---------------------------------------------------------------------------
# Campaigns
# ---------------------------------------------------------------------------


def test_a_campaign_is_created_paused_after_a_check_only_dry_run(ads, config):  # noqa: F811
    draft = C.draft_meta_campaign(config, name=" Spring  sale ", objective="traffic", daily_budget=20)
    assert ads.sent() == [] and draft["changes"]["status_on_create"] == "PAUSED"
    dry = confirm_and_apply(config, plan_id=draft["plan_id"], dry_run=True)
    assert dry["status"] == "DRY_RUN_SUCCESS" and "check-only" in dry["note"]
    path, checked = sent(ads)
    assert path == "act_100/campaigns" and checked.pop("execution_options") == ["validate_only"]
    done = confirm_and_apply(config, plan_id=draft["plan_id"], dry_run=False)
    path, body = sent(ads)
    assert body == checked == {
        "name": "Spring sale", "objective": "OUTCOME_TRAFFIC", "buying_type": "AUCTION", "status": "PAUSED",
        "special_ad_categories": [], "daily_budget": "2000", "bid_strategy": "LOWEST_COST_WITHOUT_CAP"}
    assert done["status"] == "APPLIED" and done["result"]["campaign_id"] == "11" and len(ads.sent()) == 2


def test_without_a_campaign_budget_the_ad_sets_do_not_share_theirs(ads, config):  # noqa: F811
    draft = C.draft_meta_campaign(config, name="A", objective="sales", spending_limit=150)
    _apply(config, draft)
    body = sent(ads)[1]
    assert (body["is_adset_budget_sharing_enabled"], body["spend_cap"]) == ("false", "15000")
    assert "daily_budget" not in body and "bid_strategy" not in body
    assert draft["changes"]["budget_level"].startswith("Ad sets")


def test_a_special_ad_category_is_declared_with_its_countries(ads, config):  # noqa: F811
    draft = C.draft_meta_campaign(config, name="Jobs", objective="traffic", special_ad_categories=["employment"],
                                  special_ad_countries=["de"])
    _apply(config, draft)
    body = sent(ads)[1]
    assert (body["special_ad_categories"], body["special_ad_category_country"]) == (["EMPLOYMENT"], ["DE"])
    plain = C.draft_meta_campaign(config, name="A", objective="traffic")
    assert plain["changes"]["special_ad_category"] == "None declared"
    assert any("housing, jobs" in w for w in plain["warnings"])


@pytest.mark.parametrize(("args", "text"), [
    ({"name": ""}, "name is required"),
    ({"objective": "app_promotion"}, "objective must be one of"),
    ({"bid_strategy": "cost_cap"}, "belongs to the ad sets"),
    ({"special_ad_categories": ["housing"]}, "needs special_ad_countries"),
    ({"special_ad_countries": ["DE"]}, "only goes with"),
    ({"daily_budget": -1}, "above 0"),
    ({"daily_budget": 500}, "exceeds maximum"),
    ({"daily_budget": 0.5}, "lowest daily budget"),
    ({"spending_limit": 50}, "lowest spending limit"),
])
def test_campaigns_refused_before_a_preview(ads, config, args, text):  # noqa: F811
    result = C.draft_meta_campaign(config, **{"name": "A", "objective": "traffic", **args})
    assert "plan_id" not in result and text in json.dumps(result)


def test_a_blocked_operation_and_a_reading_token_are_refused(ads, config):  # noqa: F811
    ads.on("me/permissions", {"data": [{"permission": "ads_read", "status": "granted"}]})
    for draft in (C.draft_meta_campaign(config, name="A", objective="traffic"), ad_set(config), ad(config)):
        assert draft["auth_error"] == "META_ADS_READ_ONLY_TOKEN"
    config.safety.blocked_operations = list(C.OPERATIONS)
    for draft in (C.draft_meta_campaign(config), C.draft_meta_ad_set(config), C.draft_meta_ad(config)):
        assert "blocked" in draft["error"]


# ---------------------------------------------------------------------------
# Ad sets
# ---------------------------------------------------------------------------


def test_an_ad_set_is_sent_with_nothing_switched_on_by_itself(ads, config):  # noqa: F811
    draft = ad_set(config, platforms=["instagram"], end_date="2027-01-31")
    _apply(config, draft)
    path, body = sent(ads)
    assert path == "act_100/adsets" and body["targeting"] == {
        "age_min": 18, "age_max": 65, "geo_locations": {"countries": ["US"]}, "publisher_platforms": ["instagram"],
        "targeting_automation": {"advantage_audience": 0}}
    assert (body["status"], body["optimization_goal"], body["billing_event"], body["daily_budget"], body["bid_strategy"]
            ) == ("PAUSED", "LANDING_PAGE_VIEWS", "IMPRESSIONS", "1000", "LOWEST_COST_WITHOUT_CAP")
    assert body["end_time"] == "2027-01-31T23:59:59+0100" and "start_time" not in body and "dsa_payor" not in body
    changes = draft["changes"]
    assert (changes["targeting"], changes["placements"], changes["campaign"]) == ("Location: Germany", "Instagram", "Winter (10)")
    assert any("Winter' is PAUSED" in w for w in draft["warnings"])


def test_the_eu_needs_a_beneficiary_and_a_payer(ads, config):  # noqa: F811
    refused = ad_set(config, countries=["DE", "US"])
    assert "who benefits" in refused["details"][0]
    assert "together" in ad_set(config, beneficiary="Shop GmbH")["details"][0]
    city = ad_set(config, countries=[], locations=[{"type": "city", "key": "576134"}])
    assert any("people in the EU" in w for w in city["warnings"])
    draft = ad_set(config, countries=["DE"], beneficiary="Shop GmbH", payer="Agency")
    body = get_plan(draft["plan_id"]).apply_payload()["body"]
    assert (body["dsa_beneficiary"], body["dsa_payor"]) == ("Shop GmbH", "Agency")
    assert (draft["changes"]["beneficiary"], draft["changes"]["payer"]) == ("Shop GmbH", "Agency")
    ads.on("act_100", account(default_dsa_beneficiary="Default", default_dsa_payor="Default"))
    assert ad_set(config, countries=["DE"])["changes"]["payer"] == "Default"


def test_a_lifetime_budget_counts_per_day_against_the_cap(ads, config):  # noqa: F811
    draft = ad_set(config, daily_budget=None, lifetime_budget=200, start_date="2027-01-01", end_date="2027-01-10")
    assert draft["changes"]["daily_equivalent"] == 20.0
    body = get_plan(draft["plan_id"]).apply_payload()["body"]
    assert (body["lifetime_budget"], body["start_time"]) == (20000, "2027-01-01T00:00:00+0100")
    assert "exceeds maximum" in ad_set(config, daily_budget=None, lifetime_budget=2000, end_date="2026-12-30")["error"]
    config.safety.max_daily_budget = 10
    with pytest.raises(ValueError, match="exceeds maximum"):
        W.preflight(config, get_plan(draft["plan_id"]))


def test_conversion_goals_name_the_pixel_and_the_event(ads, config):  # noqa: F811
    ads.campaign["objective"] = "OUTCOME_SALES"
    draft = ad_set(config, conversion_event="purchase", attribution="7d_click_1d_view")
    body = get_plan(draft["plan_id"]).apply_payload()["body"]
    assert body["promoted_object"] == {"pixel_id": "800", "custom_event_type": "PURCHASE"}
    assert body["attribution_spec"] == [{"event_type": "CLICK_THROUGH", "window_days": 7},
                                        {"event_type": "VIEW_THROUGH", "window_days": 1}]
    assert draft["changes"]["pixel"] == "Website (800)" and "7 days after a click" in draft["changes"]["attribution"]
    assert "needs conversion_event" in ad_set(config)["details"][0]
    assert "has no pixel 5" in ad_set(config, conversion_event="purchase", pixel_id="5")["error"]
    assert "purchase" in ad_set(config, goal="value", conversion_event="lead")["details"][0]
    ads.on("act_100/adspixels", {"data": [{"id": "1", "name": "A", "last_fired_time": None}, {"id": "2", "name": "B"}]})
    assert "several pixels" in ad_set(config, conversion_event="purchase")["error"]
    ads.on("act_100/adspixels", {"data": []})
    assert "link_clicks still work" in ad_set(config, conversion_event="purchase")["error"]
    clicks = ad_set(config, goal="landing_page_views")
    assert "promoted_object" not in get_plan(clicks["plan_id"]).apply_payload()["body"]
    ads.on("act_100/adspixels", {"data": [{"id": "1", "name": "A", "last_fired_time": None}, {"id": "2", "name": "B"}]})
    for new in ("1", "2"):  # Meta leaves the field out for a pixel without any event
        silent = ad_set(config, conversion_event="purchase", pixel_id=new)
        assert any("never received" in w for w in silent["warnings"])


def test_awareness_goals_name_the_page(ads, config):  # noqa: F811
    ads.campaign["objective"] = "OUTCOME_AWARENESS"
    draft = ad_set(config, page_id="700")
    assert get_plan(draft["plan_id"]).apply_payload()["body"]["promoted_object"] == {"page_id": "700"}
    assert draft["changes"]["page"] == "Shop (700)"
    assert "needs page_id" in ad_set(config)["details"][0]
    assert "may not advertise" in ad_set(config, page_id="5")["error"]
    assert "not published" in ad_set(config, page_id="701")["error"]


def test_the_campaign_decides_where_budget_and_bid_sit(ads, config):  # noqa: F811
    assert "no budget of its own" in ad_set(config, daily_budget=None)["error"]
    assert "needs a bid" in ad_set(config, bid_strategy="bid_cap")["details"][0]
    assert "leave bid out" in ad_set(config, bid=2)["details"][0]
    capped = get_plan(ad_set(config, bid_strategy="cost_cap", bid=2)["plan_id"]).apply_payload()["body"]
    assert (capped["bid_strategy"], capped["bid_amount"]) == ("COST_CAP", 200)
    ads.campaign |= {"daily_budget": "2000", "bid_strategy": "COST_CAP"}
    assert "leave daily_budget" in ad_set(config)["error"]
    assert "leave bid_strategy out" in ad_set(config, daily_budget=None, bid_strategy="cost_cap")["error"]
    assert "needs a bid" in ad_set(config, daily_budget=None)["details"][0]
    draft = ad_set(config, daily_budget=None, bid=3)
    body = get_plan(draft["plan_id"]).apply_payload()["body"]
    assert body["bid_amount"] == 300 and not {"daily_budget", "bid_strategy"} & set(body)
    assert draft["changes"]["budget_level"].startswith("Campaign")
    ads.campaign |= {"daily_budget": "0"}
    with pytest.raises(ValueError, match="budget moved"):
        W.preflight(config, get_plan(draft["plan_id"]))


@pytest.mark.parametrize(("args", "text"), [
    ({"lifetime_budget": 100}, "not both"),
    ({"daily_budget": None, "lifetime_budget": 100}, "needs an end_date"),
    ({"end_date": "31.01.2027"}, "YYYY-MM-DD"),
    ({"end_date": "2026-12-24"}, "before the start"),
    ({"end_date": "2026-12-25"}, "at least 24 hours"),
    ({"start_date": "2026-12-01"}, "in the past"),
    ({"countries": []}, "at least one country"),
    ({"goal": "conversions"}, "goal must be one of"),
    ({"platforms": ["threads"]}, "add instagram"),
    ({"platforms": ["whatsapp"]}, "click-to-WhatsApp"),
    ({"platforms": ["audience_network"]}, "can't be used alone"),
    ({"advantage_audience": True, "age_min": 30}, "age_min can be at most 25"),
    ({"pixel_id": "800"}, "takes no pixel"),
    ({"page_id": "700"}, "takes no page_id"),
    ({"attribution": "1d_click"}, "conversion goals"),
])
def test_ad_sets_refused_before_a_preview(ads, config, args, text):  # noqa: F811
    result = ad_set(config, **args)
    assert "plan_id" not in result and text in json.dumps(result)


def test_a_special_category_and_old_objectives_limit_the_ad_set(ads, config):  # noqa: F811
    ads.campaign["special_ad_categories"] = ["HOUSING"]
    assert "age and gender" in ad_set(config, age_min=25)["details"][0]
    assert "plan_id" in ad_set(config)
    ads.campaign["objective"] = "LINK_CLICKS"
    assert "objective is LINK_CLICKS" in ad_set(config)["error"]
    ads.campaign["status"] = "ARCHIVED"
    assert "ARCHIVED" in ad_set(config)["error"]


def test_interests_meta_dropped_are_named(ads, config):  # noqa: F811
    ads.on("act_100/targetingvalidation", {"data": [{"type": "interests", "id": "6", "name": "Old", "valid": False}]})
    assert "interests 6 (Old)" in ad_set(config, detailed=[{"type": "interests", "id": "6"}])["error"]


# ---------------------------------------------------------------------------
# Ads
# ---------------------------------------------------------------------------


def test_an_image_ad_runs_as_previewed(ads, config):  # noqa: F811
    draft = ad(config, instagram_account_id="900", url_tags="?utm_source=meta")
    W.preflight(config, get_plan(draft["plan_id"]))
    path, checked = sent(ads)
    assert path == "act_100/ads" and checked["execution_options"] == ["validate_only"]
    assert "image_hash" not in json.dumps(checked) and len(ads.sent()) == 1  # The picture stays here until the apply.
    result = W.apply_plan(config, get_plan(draft["plan_id"]))
    body = sent(ads)[1]
    assert (body["status"], body["adset_id"]) == ("PAUSED", "20") and "conversion_domain" not in body
    off = {"enroll_status": "OPT_OUT"}
    assert body["creative"] == {
        "object_story_spec": {"page_id": "700", "instagram_user_id": "900", "link_data": {
            "link": LINK, "message": "Hello", "name": "Shop", "image_hash": "abc123",
            "call_to_action": {"type": "LEARN_MORE", "value": {"link": LINK}}}},
        "url_tags": "utm_source=meta",
        "degrees_of_freedom_spec": {"creative_features_spec": {
            "adapt_to_placement": off, "description_automation": off, "inline_comment": off}},
        "contextual_multi_ads": off}
    assert result["ad_id"] == "31" and result["status"] == "PAUSED"
    assert draft["changes"]["page"] == "Shop (700)" and draft["changes"]["automatic_changes_by_meta"] is False


def test_instagram_ads_run_under_the_account_linked_to_the_page(ads, config):  # noqa: F811
    def spec(draft):
        return C.creative_body(get_plan(draft["plan_id"]).apply_payload()["creative"])

    linked = ad(config)
    assert linked["changes"]["instagram_account"] == "shop (900)"
    assert spec(linked)["object_story_spec"]["instagram_user_id"] == "900"
    post = C.draft_meta_ad(config, name="Post", ad_set_id="20", existing_post="700_55")
    assert spec(post)["instagram_user_id"] == "900"
    ads.ad_set["targeting"] = {"publisher_platforms": ["facebook"]}
    assert "instagram_user_id" not in spec(ad(config))["object_story_spec"]
    # A page without an Instagram account.
    ads.on("act_100/promote_pages", {"data": [{"id": "700", "name": "Shop"}]})
    ads.ad_set["targeting"] = {}
    assert any("may not run on Instagram" in w for w in ad(config)["warnings"])
    ads.ad_set["targeting"] = {"publisher_platforms": ["instagram"]}
    assert "on Instagram only" in ad(config)["error"]
    assert ad(config, instagram_account_id="901")["changes"]["instagram_account"] == "901"


def test_a_carousel_keeps_its_order(ads, config):  # noqa: F811
    cards = [{"image": f"https://example.com/{i}.png", "headline": f"Card {i}"} for i in (1, 2)]
    cards[1]["link"] = "https://example.com/two"
    draft = ad(config, image="", headline="", carousel_cards=cards)
    _apply(config, draft)
    link_data = sent(ads)[1]["creative"]["object_story_spec"]["link_data"]
    assert [c["link"] for c in link_data["child_attachments"]] == [LINK, "https://example.com/two"]
    assert all(c["image_hash"] == "abc123" for c in link_data["child_attachments"])
    assert (link_data["multi_share_optimized"], link_data["multi_share_end_card"]) == (False, False)
    assert "2 to 10 cards" in json.dumps(ad(config, image="", headline="", carousel_cards=cards[:1]))
    assert "every card has its own" in json.dumps(ad(config, carousel_cards=cards))


def test_a_new_video_is_processed_before_its_ad_is_created(ads, config):  # noqa: F811
    draft = ad(config, image="", video="https://example.com/a.mp4")
    dry = confirm_and_apply(config, plan_id=draft["plan_id"], dry_run=True)
    assert "video goes to Meta only" in dry["note"] and dry["checks"]["checked_by_meta"] is False and ads.sent() == []
    ads.on("act_100/advideos", {"id": "77"}, "POST")
    ads.on("77", [{"status": {"video_status": "processing"}}, {"status": {"video_status": "ready"}}])
    ads.on("77/thumbnails", {"data": [{"uri": "https://cdn/1"}, {"uri": "https://cdn/2", "is_preferred": True}]})
    W.apply_plan(config, get_plan(draft["plan_id"]))
    video = sent(ads)[1]["creative"]["object_story_spec"]["video_data"]
    assert (video["video_id"], video["image_url"], video["title"]) == ("77", "https://cdn/2", "Shop")


def test_a_video_from_the_library_is_checked_with_its_cover(ads, config):  # noqa: F811
    ads.on("77/thumbnails", {"data": [{"uri": "https://cdn/1"}]})
    draft = ad(config, image="", video_id="77")
    W.preflight(config, get_plan(draft["plan_id"]))
    checked = sent(ads)[1]["creative"]["object_story_spec"]["video_data"]
    assert (checked["video_id"], checked["image_url"]) == ("77", "https://cdn/1")
    with_cover = ad(config, video_id="77")
    _apply(config, with_cover)
    video = sent(ads)[1]["creative"]["object_story_spec"]["video_data"]
    assert video["image_hash"] == "abc123" and "image_url" not in video


@pytest.mark.parametrize(("status", "text"), [("processing", "still processing"), ("error", "could not process")])
def test_a_video_that_is_not_ready_is_not_uploaded_twice(ads, config, monkeypatch, status, text):  # noqa: F811
    monkeypatch.setattr(C, "_VIDEO_SECONDS", -1)
    draft = ad(config, image="", video="https://example.com/a.mp4")
    ads.on("act_100/advideos", {"id": "77"}, "POST")
    ads.on("77", {"status": {"video_status": status}})
    with pytest.raises(PartialApplyError, match=text) as err:
        W.apply_plan(config, get_plan(draft["plan_id"]))
    assert err.value.created == {"video_id": "77"} and not any(p == "act_100/ads" for p, _ in ads.sent())


def test_an_existing_post_brings_its_own_content(ads, config):  # noqa: F811
    post = {"name": "Post", "ad_set_id": "20", "existing_post": "700_55"}
    draft = C.draft_meta_ad(config, **post)
    _apply(config, draft)
    assert sent(ads)[1]["creative"]["object_story_id"] == "700_55"
    assert "leave message out" in json.dumps(C.draft_meta_ad(config, **post, message="Hi"))
    assert "another page" in json.dumps(C.draft_meta_ad(config, **post, page_id="701"))


def test_a_conversion_ad_names_the_domain(ads, config):  # noqa: F811
    ads.ad_set["optimization_goal"] = "OFFSITE_CONVERSIONS"
    assert get_plan(ad(config)["plan_id"]).apply_payload()["body"]["conversion_domain"] == "example.com"
    assert C._conversion_domain("https://a.shop.co.uk/x") == "shop.co.uk"


@pytest.mark.parametrize(("args", "text"), [
    ({"message": ""}, "message (the primary text) is required"),
    ({"link": ""}, "link is required"),
    ({"image": ""}, "Give image, video"),
    ({"call_to_action": "CLICK_ME"}, "call_to_action must be one of"),
    ({"page_id": "Shop"}, "page_id must be the numeric id"),
    ({"page_id": "5"}, "It may use: Shop (700)"),
    ({"url_tags": "summer"}, "key=value"),
    ({"existing_post": "https://facebook.com/x"}, "existing_post must be"),
])
def test_ads_refused_before_a_preview(ads, config, args, text):  # noqa: F811
    result = ad(config, **args)
    assert "plan_id" not in result and text in json.dumps(result)


def test_the_ad_set_decides_which_ads_fit(ads, config):  # noqa: F811
    ads.ad_set["optimization_goal"] = "THRUPLAY"
    assert "need a video" in ad(config)["error"]
    ads.ad_set["optimization_goal"] = "LEAD_GENERATION"
    assert "lead form" in ad(config)["error"]
    ads.ad_set |= {"optimization_goal": "REACH", "promoted_object": {"page_id": "701"}}
    assert "is for page 701" in ad(config)["error"]


def test_a_token_without_pages_is_told_and_an_unreadable_page_list_is_left_to_meta(ads, config):  # noqa: F811
    refused = graph_error(200, "Permissions error", status=403)
    ads.on("act_100/promote_pages", refused)
    # Without pages_manage_ads the sign-in's own pages are listed instead.
    ads.on("me/accounts", {"data": [{"id": "700", "name": "Shop"}]})
    assert ad(config, instagram_account_id="900")["changes"]["page"] == "Shop (700)"
    ads.on("act_100/connected_instagram_accounts", {"data": []})
    assert "Meta checks" in list_meta_pages(config)["insights"][0]
    other = ad(config, page_id="705", instagram_account_id="900")
    assert other["changes"]["page"] == "705" and any("couldn't look up the page" in w for w in other["warnings"])
    # Meta also answers with an empty list instead of an error.
    ads.on("act_100/promote_pages", {"data": []})
    assert ad(config, instagram_account_id="900")["changes"]["page"] == "Shop (700)"
    ads.on("me/accounts", {"data": []})
    assert "reaches no Facebook page" in list_meta_pages(config)["insights"][0]
    ads.on("me/accounts", refused)
    draft = ad(config)
    assert draft["changes"]["page"] == "700" and any("couldn't look up the page" in w for w in draft["warnings"])
    ads.on("me/permissions", {"data": [{"permission": "ads_management", "status": "granted"}]})
    assert ad(config)["auth_error"] == "META_ADS_NO_PAGE_ACCESS"


def _png(width, height):
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sIIBBBBB", 13, b"IHDR", width, height, 8, 2, 0, 0, 0) + b"0000"


def test_images_are_checked_now_and_must_not_change_later(tmp_path):
    path = tmp_path / "a.png"
    path.write_bytes(_png(1080, 1080))
    errors, warnings = [], []
    payload = C._image(str(path), "image", errors, warnings)
    assert errors == warnings == [] and C._image_bytes(payload) == path.read_bytes()
    assert C._image_text(payload).endswith("a.png (PNG, 1080x1080)")
    path.write_bytes(_png(400, 400))
    with pytest.raises(ValueError, match="changed since the preview"):
        C._image_bytes(payload)
    C._image(str(path), "image", errors, warnings)
    assert errors == [] and "only 400 pixels wide" in warnings[0]
    assert C._image(str(tmp_path / "none.png"), "Card 1 image", errors, warnings) is None and errors[0].startswith("Card 1 image")


def test_a_hosted_server_reads_no_local_files(monkeypatch):
    monkeypatch.setattr("adloop.runtime.deployment_mode", lambda: "server")
    errors = []
    assert C._image("/etc/hosts", "image", errors, []) is None and "public image URL" in errors[0]


# ---------------------------------------------------------------------------
# When Meta refuses, or does not answer
# ---------------------------------------------------------------------------


def test_metas_refusal_in_the_dry_run_comes_with_what_to_do(ads, config):  # noqa: F811
    draft = ad(config)
    ads.on("act_100/ads", graph_error(100, "Invalid parameter", subcode=1885183), "POST")
    dry = confirm_and_apply(config, plan_id=draft["plan_id"], dry_run=True)
    assert dry["status"] == "DRY_RUN_FAILED" and "switch the Meta app behind this token to Live" in dry["error"]


def test_a_check_that_creates_something_is_reported_and_ends_the_plan(ads, config):  # noqa: F811
    draft = C.draft_meta_campaign(config, name="A", objective="traffic")
    ads.on("act_100/campaigns", {"id": "11"}, "POST")
    dry = confirm_and_apply(config, plan_id=draft["plan_id"], dry_run=True)
    assert dry["status"] == "PARTIAL_APPLY" and dry["created"] == {"id": "11"}
    assert "error" in confirm_and_apply(config, plan_id=draft["plan_id"], dry_run=False) and len(ads.sent()) == 1


@pytest.mark.parametrize("found", [True, False])
def test_a_lost_answer_is_looked_up_and_never_repeated(ads, config, found):  # noqa: F811
    draft = ad_set(config)
    ads.on("act_100/adsets", requests.Timeout(), "POST")
    stamp = (NOW + timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%S+0000")
    old = {"id": "19", "name": "Berlin", "created_time": "2026-12-01T00:00:00+0000"}
    ads.on("10/adsets", {"data": [old, *([{"id": "21", "name": "Berlin", "created_time": stamp}] if found else [])]})
    done = confirm_and_apply(config, plan_id=draft["plan_id"], dry_run=False)
    if found:
        assert done["status"] == "APPLIED" and done["result"]["ad_set_id"] == "21"
    else:
        assert done["status"] == "UNKNOWN_OUTCOME" and "get_meta_ad_sets for 'Berlin'" in done["error"]
        assert "error" in confirm_and_apply(config, plan_id=draft["plan_id"], dry_run=False)
    assert len(ads.sent()) == 1


# ---------------------------------------------------------------------------
# Pages and the card
# ---------------------------------------------------------------------------


def test_pages_name_their_instagram_account(ads, config):  # noqa: F811
    ads.on("act_100/connected_instagram_accounts", {"data": [{"id": "900", "username": "shop"}]})
    result = list_meta_pages(config)
    assert result["pages"][0]["instagram_name"] == "shop" and "Old" in result["insights"][0]
    assert result["instagram_accounts"] == [{"instagram_account_id": "900", "name": "shop"}]
    ads.on("act_100/connected_instagram_accounts", graph_error(200, status=403))
    ads.on("act_100/promote_pages", [graph_error(10, status=403), {"data": [{"id": "700", "name": "Shop"}]}])
    result = list_meta_pages(config)
    assert result["total"] == 1 and "instagram_accounts" not in result
    # Meta takes an account linked only to the page, but doesn't name it (seen 25 Dec 2026).
    assert "Accounts > Instagram accounts" in result["insights"][-1]


@pytest.mark.parametrize("operation", C.OPERATIONS)
def test_the_card_says_that_nothing_runs_yet(operation):
    english, german = _effect(operation, "", {})
    assert "created paused" in english and "pausiert angelegt" in german


def test_the_card_names_metas_own_switches(ads, config):  # noqa: F811
    labels = {r["label"]: r.get("text") for r in card_view(ad(config)["changes"], operation="meta_create_ad")["rows"]}
    assert labels["Automatic changes by Meta"] == "No" and labels["Page"] == "Shop (700)" and labels["Headline"] == "Shop"
    labels = {r["label"] for r in card_view(ad_set(config)["changes"], operation="meta_create_ad_set")["rows"]}
    assert {"Advantage+ audience", "Targeting", "Daily budget"} <= labels


# ---------------------------------------------------------------------------
# The ad on its approval card
# ---------------------------------------------------------------------------


def _shown_ad(draft):
    return picture_rows(get_plan(draft["plan_id"]))


def test_the_card_shows_the_ad_with_its_page_and_picture(ads, config):  # noqa: F811
    row, = _shown_ad(ad(config, call_to_action="LEARN_MORE", description="Free returns"))
    assert row == {
        "label": "Example", "kind": "feed", "text": "Hello · Shop · Free returns", "name": "Shop", "message": "Hello",
        "pictures": [{"n": 0, "ratio": 1.0, "size": "1080x1080"}], "url": "example.com", "headline": "Shop",
        "description": "Free returns", "button": "Learn more"}


def test_the_card_shows_a_carousels_cards_and_a_video_without_a_picture(ads, config):  # noqa: F811
    cards = [{"image": f"https://example.com/{i}.png", "headline": f"Card {i}"} for i in (1, 2, 3)]
    row, = _shown_ad(ad(config, image="", headline="", carousel_cards=cards))
    assert [(p["n"], p["headline"]) for p in row["pictures"]] == [(0, "Card 1"), (1, "Card 2"), (2, "Card 3")]
    film, = _shown_ad(ad(config, image="", video_url="https://example.com/a.mp4"))
    assert film["video"] == 1 and "pictures" not in film


def test_an_existing_post_has_no_example(ads, config):  # noqa: F811
    ads.on("700_55", {"id": "700_55", "is_eligible_for_promotion": True})
    draft = C.draft_meta_ad(config, name="Post", ad_set_id="20", existing_post="700_55")
    assert "plan_id" in draft, draft
    assert _shown_ad(draft) == []
