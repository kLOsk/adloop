"""New audiences for Meta ad sets and new content for ads (no network)."""

from __future__ import annotations

import json

import pytest

from adloop.ads.write import confirm_and_apply
from adloop.meta_ads import create as C
from adloop.meta_ads import edit as E
from adloop.meta_ads import write as W
from adloop.safety.card_view import card_view
from adloop.safety.preview import get_plan
from tests.test_meta_ads import config, graph, graph_error  # noqa: F401 - fixtures
from tests.test_meta_create import SCOPES, created
from tests.test_meta_write import _apply, ad, ad_set, meta  # noqa: F401 - fixtures

STORED = {
    "age_min": 25, "age_max": 60, "age_range": [25, 60],
    "geo_locations": {"countries": ["DE"], "location_types": ["home", "recent"]},
    "flexible_spec": [{"interests": [{"id": "6001", "name": "Marketing"}]}],
    "publisher_platforms": ["facebook", "instagram"], "facebook_positions": ["feed"], "instagram_positions": ["stream"],
    "brand_safety_content_filter_levels": ["FACEBOOK_STANDARD"],
    "targeting_automation": {"advantage_audience": 0, "individual_setting": {"age": 0}},
}
STORY = {"page_id": "700", "instagram_user_id": "900", "link_data": {
    "link": "https://shop.example/a", "message": "Old text", "name": "Old headline", "caption": "shop.example",
    "image_hash": "h1", "call_to_action": {"type": "LEARN_MORE", "value": {"link": "https://shop.example/a"}}}}


@pytest.fixture
def ready(meta, monkeypatch):  # noqa: F811
    """An ad set with an audience and an ad with one picture."""
    meta.on("me/permissions", {"data": [{"permission": p, "status": "granted"} for p in SCOPES]})
    meta.put(ad_set(targeting=json.loads(json.dumps(STORED)), dsa_beneficiary="Shop", dsa_payor="Shop"))
    change = meta.routes[("POST", "20")]

    def store(params):
        if "targeting" in params:
            meta.objects["20"]["targeting"] = json.loads(params.pop("targeting"))
        return change(params)

    meta.on("20", store, "POST")
    meta.put(ad(status="ACTIVE", preview_shareable_link="https://fb.me/x", creative={
        "id": "50", "object_story_spec": json.loads(json.dumps(STORY)), "url_tags": "utm_source=meta",
        "contextual_multi_ads": {"enroll_status": "OPT_OUT"}}))

    def swap(params):
        if "creative" in params:
            meta.objects["30"]["creative"] = {"id": json.loads(params["creative"])["creative_id"]}
        if "name" in params:
            meta.objects["30"]["name"] = params["name"]
        return {"success": True}

    meta.on("30", swap, "POST")
    meta.on("act_100/adcreatives", {"id": "51"}, "POST")
    method, route, answer = created("act_100/ads", "31")
    meta.on(route, answer, method)
    meta.on("act_100/targetingsentencelines", lambda p: {"targetingsentencelines": [
        {"content": "Ages:", "children": [str(json.loads(p["targeting_spec"]).get("age_min"))]}]})
    meta.on("act_100/targetingvalidation", {"data": [{"id": "6002", "name": "SEO", "type": "interests", "valid": True}]})
    monkeypatch.setattr(C, "_check_link", lambda link, field, errors, warnings: str(link or "").strip())
    monkeypatch.setattr(C, "_image", lambda ref, label, errors, warnings: {
        "url": ref, "sha256": "x", "mime_type": "image/png", "width": 1080, "height": 1080})
    monkeypatch.setattr(C, "_image_bytes", lambda payload: b"png")
    monkeypatch.setattr(C, "_upload_image", lambda config, account, payload: "h2")
    return meta


# ---------------------------------------------------------------------------
# Audience
# ---------------------------------------------------------------------------


def test_only_the_named_parts_of_an_audience_change(ready, config):  # noqa: F811
    draft = E.draft_meta_targeting_update(config, ad_set_id="20", age_min=30, countries=["DE", "AT"])
    assert draft["changes"]["current_targeting"] == "Ages: 25" and draft["changes"]["new_targeting"] == "Ages: 30"
    assert any("learning phase" in w for w in draft["warnings"]) and any("applies at once" in w for w in draft["warnings"])
    dry = confirm_and_apply(config, plan_id=draft["plan_id"], dry_run=True)
    assert dry["status"] == "DRY_RUN_SUCCESS" and ready.sent() == []

    done = confirm_and_apply(config, plan_id=draft["plan_id"], dry_run=False)
    assert done["status"] == "APPLIED" and done["result"]["confirmed"], done
    (path, body), = ready.sent()
    new = json.loads(body["targeting"])
    assert path == "20" and set(body) == {"targeting"}
    assert new == {**{k: v for k, v in STORED.items() if k != "age_range"}, "age_min": 30,
                   "geo_locations": {"countries": ["DE", "AT"], "location_types": ["home", "recent"]}}


def test_an_empty_list_clears_a_part_and_platforms_take_their_places_along():
    new = E.new_targeting(STORED, {"detailed": [], "platforms": ["facebook"], "exclude_custom_audiences": ["77"],
                                   "gender": "women"})
    assert "flexible_spec" not in new and "instagram_positions" not in new and new["facebook_positions"] == ["feed"]
    assert new["excluded_custom_audiences"] == [{"id": "77"}] and new["genders"] == [2]
    assert "genders" not in E.new_targeting(new, {"gender": "all"})
    every = E.new_targeting(STORED, {"platforms": []})
    assert not [k for k in every if k.startswith(("publisher", "facebook", "instagram"))]
    assert STORED["flexible_spec"] and "exclusions" not in STORED


def test_an_audience_changed_since_the_draft_stops_the_apply(ready, config):  # noqa: F811
    draft = E.draft_meta_targeting_update(config, ad_set_id="20", age_min=30)
    ready.objects["20"]["targeting"]["age_max"] = 50
    with pytest.raises(ValueError, match="changed in Meta since the draft"):
        W.apply_plan(config, get_plan(draft["plan_id"]))
    assert ready.sent() == []


def test_a_part_meta_did_not_take_is_reported(ready, config):  # noqa: F811
    ready.on("20", {"success": True}, "POST")
    result = _apply(config, E.draft_meta_targeting_update(config, ad_set_id="20", age_min=30))
    assert "still shows something else" in result["warning"] and "confirmed" not in result


def test_a_new_eu_country_asks_who_the_ads_are_for(ready, config):  # noqa: F811
    ready.objects["20"] |= {"dsa_beneficiary": None, "dsa_payor": None}
    ready.on("act_100", {**ready.routes[("GET", "act_100")]})
    refused = E.draft_meta_targeting_update(config, ad_set_id="20", countries=["FR"])
    assert "beneficiary" in json.dumps(refused) and "plan_id" not in refused
    draft = E.draft_meta_targeting_update(config, ad_set_id="20", countries=["FR"], beneficiary="Shop", payer="Shop Ltd")
    _apply(config, draft)
    assert ready.sent()[0][1]["dsa_payor"] == "Shop Ltd" and draft["changes"]["payer"] == "Shop Ltd"


@pytest.mark.parametrize(("args", "text"), [
    ({}, "Nothing to change"),
    ({"age_min": 25, "age_max": 60}, "already has this audience"),
    ({"age_min": 70}, "between 13 and 65"),
    ({"countries": []}, "at least one country"),
    ({"advantage_audience": True}, "age_min can be at most"),
    ({"platforms": ["threads"]}, "hreads"),
    ({"ad_set_id": "99", "age_min": 30}, "has no ad set"),
])
def test_audience_changes_refused_before_a_preview(ready, config, args, text):  # noqa: F811
    ready.on("99", graph_error(100, subcode=33))
    result = E.draft_meta_targeting_update(config, **{"ad_set_id": "20", **args})
    assert "plan_id" not in result and text in json.dumps(result)


def test_a_special_ad_category_keeps_its_limits(ready, config):  # noqa: F811
    ready.objects["20"]["campaign"] = {"id": "10", "name": "Jobs", "status": "ACTIVE", "special_ad_categories": ["EMPLOYMENT"]}
    assert "can't be chosen" in json.dumps(E.draft_meta_targeting_update(config, ad_set_id="20", age_min=30))
    assert "plan_id" in E.draft_meta_targeting_update(config, ad_set_id="20", countries=["AT"])


# ---------------------------------------------------------------------------
# Ad content
# ---------------------------------------------------------------------------


def test_new_texts_become_a_new_creative_on_the_same_ad(ready, config):  # noqa: F811
    draft = E.draft_meta_ad_update(config, ad_id="30", message="New text", link="https://other.example/b")
    assert draft["changes"]["current_message"] == "Old text" and draft["changes"]["new_link"] == "https://other.example/b"
    assert any("Likes, comments and shares" in w for w in draft["warnings"])
    dry = confirm_and_apply(config, plan_id=draft["plan_id"], dry_run=True)
    assert dry["status"] == "DRY_RUN_SUCCESS" and "check-only" in dry["note"]
    path, checked = ready.sent()[0]
    assert path == "act_100/ads" and "validate_only" in checked["execution_options"] and checked["adset_id"] == "20"

    done = confirm_and_apply(config, plan_id=draft["plan_id"], dry_run=False)
    assert done["status"] == "APPLIED" and done["result"]["changed"] == ["link", "message"], done
    (_, creative), (target, swap) = ready.sent()[1:]
    story = json.loads(creative["object_story_spec"])
    assert story["link_data"] == {
        "link": "https://other.example/b", "message": "New text", "name": "Old headline", "image_hash": "h1",
        "call_to_action": {"type": "LEARN_MORE", "value": {"link": "https://other.example/b"}}}
    assert story["instagram_user_id"] == "900" and creative["url_tags"] == "utm_source=meta"
    assert target == "30" and json.loads(swap["creative"]) == {"creative_id": "51"}
    assert ready.objects["30"]["status"] == "ACTIVE" and done["result"]["preview_link"] == "https://fb.me/x"


def test_a_new_picture_replaces_the_old_one(ready, config):  # noqa: F811
    draft = E.draft_meta_ad_update(config, ad_id="30", image="https://example.com/b.png", call_to_action="SHOP_NOW")
    assert "b.png" in draft["changes"]["new_image"]
    _apply(config, draft)
    data = json.loads(next(b for p, b in ready.sent() if p == "act_100/adcreatives")["object_story_spec"])["link_data"]
    assert data["image_hash"] == "h2" and data["call_to_action"]["type"] == "SHOP_NOW" and data["caption"] == "shop.example"


def test_a_video_keeps_its_fields_under_metas_names():
    video = {"object_story_spec": {"page_id": "700", "video_data": {
        "video_id": "9", "message": "Old", "title": "T", "image_url": "https://x/y.jpg", "image_hash": "h1",
        "call_to_action": {"type": "SIGN_UP", "value": {"link": "https://shop.example/a"}}}}}
    data = E.new_creative(video, {"headline": "New", "description": "D", "link": "https://shop.example/b"})
    data = data["object_story_spec"]["video_data"]
    assert (data["title"], data["link_description"], data["message"]) == ("New", "D", "Old")
    assert data["call_to_action"] == {"type": "SIGN_UP", "value": {"link": "https://shop.example/b"}}
    assert "link" not in data and "image_url" not in data


def test_only_a_new_name_needs_no_new_content(ready, config):  # noqa: F811
    draft = E.draft_meta_ad_update(config, ad_id="30", name="Blue 2", message="Old text")
    assert "new_message" not in draft["changes"]
    _apply(config, draft)
    assert ready.sent() == [("30", {"name": "Blue 2"})]


def test_content_meta_refuses_leaves_the_ad_as_it_is(ready, config):  # noqa: F811
    ready.on("act_100/adcreatives", graph_error(100, "Invalid parameter", error_user_msg="Bad link."), "POST")
    draft = E.draft_meta_ad_update(config, ad_id="30", message="New text")
    with pytest.raises(ValueError, match="Bad link.*The ad is unchanged"):
        W.apply_plan(config, get_plan(draft["plan_id"]))


def test_ads_that_can_not_be_rewritten(ready, config):  # noqa: F811
    ready.objects["30"]["creative"] = {"id": "50", "object_story_id": "700_1"}
    assert "only as a whole" in E.draft_meta_ad_update(config, ad_id="30", message="New")["error"]
    cards = json.loads(json.dumps(STORY))
    cards["link_data"]["child_attachments"] = [{"link": "https://shop.example/a"}] * 2
    ready.objects["30"]["creative"] = {"id": "50", "object_story_spec": cards}
    assert "carousel" in E.draft_meta_ad_update(config, ad_id="30", headline="New")["error"]
    assert "plan_id" in E.draft_meta_ad_update(config, ad_id="30", message="New")
    assert "Nothing to change" in json.dumps(E.draft_meta_ad_update(config, ad_id="30"))


def test_the_card_pairs_old_and_new(ready, config):  # noqa: F811
    draft = E.draft_meta_ad_update(config, ad_id="30", message="New text")
    view = card_view(draft["changes"], operation="meta_update_ad", entity_type="ad")
    row = next(r for r in view["rows"] if r["label"] == "Message")
    assert "Old text" in json.dumps(row) and "New text" in json.dumps(row) and view["title"] == "Update ad"


def test_the_card_shows_the_new_picture(ready, config):  # noqa: F811
    from adloop.safety.card_pictures import picture_rows
    from adloop.safety.preview import get_plan

    draft = E.draft_meta_ad_update(config, ad_id="30", image="https://example.com/b.png")
    row, = picture_rows(get_plan(draft["plan_id"]))
    assert row["kind"] == "pictures" and row["pictures"][0]["label"] == "New picture"
    words = E.draft_meta_ad_update(config, ad_id="30", message="New text")
    assert picture_rows(get_plan(words["plan_id"])) == []
