"""Creating Meta audiences and custom conversions (no network)."""

from __future__ import annotations

import json

import pytest

from adloop.ads.write import confirm_and_apply
from adloop.meta_ads import audience_write as A
from adloop.meta_ads import create as C
from tests.test_meta_ads import account, config, graph, graph_error  # noqa: F401 - fixtures
from tests.test_meta_create import ads, sent  # noqa: F401 - fixtures
from tests.test_meta_write import _apply, meta  # noqa: F401 - fixtures


@pytest.fixture
def ready(ads):  # noqa: F811
    ads.on("act_100/customaudiences", {"id": "61"}, "POST")
    ads.on("act_100/customconversions", {"id": "71"}, "POST")
    ads.on("act_100/customconversions", {"data": []})
    ads.on("60", {"id": "60", "account_id": "100", "name": "Buyers", "subtype": "WEBSITE",
                  "approximate_count_lower_bound": 1000, "approximate_count_upper_bound": 1200})
    return ads


def rule_of(ready):
    return sent(ready)[1]["rule"]


def test_website_visitors_by_address_and_event(ready, config):  # noqa: F811
    draft = A.draft_meta_audience(config, name="Cart", source="website", visited_urls=["/cart", "/checkout"],
                                  event="add_to_cart", days=14)
    assert draft["changes"]["pixel"] == "Website (800)" and draft["changes"]["period"] == "The last 14 days"
    assert "AddToCart" in draft["changes"]["who"] and "/cart or /checkout" in draft["changes"]["who"]
    dry = confirm_and_apply(config, plan_id=draft["plan_id"], dry_run=True)
    assert dry["status"] == "DRY_RUN_SUCCESS" and ready.sent() == []
    done = confirm_and_apply(config, plan_id=draft["plan_id"], dry_run=False)
    assert done["status"] == "APPLIED" and done["result"]["audience_id"] == "61", done
    path, body = sent(ready)
    inside = body["rule"]["inclusions"]["rules"][0]
    assert path == "act_100/customaudiences" and "subtype" not in body and body["prefill"] == "true"
    assert inside["event_sources"] == [{"type": "pixel", "id": "800"}] and inside["retention_seconds"] == 14 * 86400
    assert inside["filter"]["filters"] == [
        {"field": "event", "operator": "eq", "value": "AddToCart"},
        {"operator": "or", "filters": [{"field": "url", "operator": "i_contains", "value": "/cart"},
                                       {"field": "url", "operator": "i_contains", "value": "/checkout"}]}]


def test_every_visitor_and_the_people_around_page_and_profile(ready, config):  # noqa: F811
    _apply(config, A.draft_meta_audience(config, name="All", source="website"))
    assert rule_of(ready)["inclusions"]["rules"][0]["filter"]["filters"] == [
        {"field": "url", "operator": "i_contains", "value": ""}]
    draft = A.draft_meta_audience(config, name="Followers", source="page", page_id="700", activity="follows")
    assert draft["changes"]["period"] == "As long as they follow"
    _apply(config, draft)
    inside = rule_of(ready)["inclusions"]["rules"][0]
    assert inside["event_sources"] == [{"type": "page", "id": "700"}] and inside["retention_seconds"] == 0
    assert inside["filter"]["filters"][0]["value"] == "page_liked"
    _apply(config, A.draft_meta_audience(config, name="Insta", source="instagram", instagram_account_id="900", days=90))
    inside = rule_of(ready)["inclusions"]["rules"][0]
    assert inside["event_sources"][0]["type"] == "ig_business"
    assert inside["filter"]["filters"][0]["value"] == "ig_business_profile_all"


def test_a_lookalike_names_its_source_and_no_country(ready, config):  # noqa: F811
    draft = A.draft_meta_audience(config, name="Like buyers", source="lookalike", source_audience_id="60", percent=3,
                                  from_percent=1)
    assert draft["changes"]["based_on"] == "Buyers (60)" and "1 to 3 %" in draft["changes"]["who"]
    assert any("names no country" in w for w in draft["warnings"])
    _apply(config, draft)
    assert sent(ready)[1] == {"name": "Like buyers", "subtype": "LOOKALIKE", "origin_audience_id": "60",
                              "lookalike_spec": {"ratio": 0.03, "starting_ratio": 0.01}}


def test_missing_terms_come_with_their_address(ready, config):  # noqa: F811
    ready.on("act_100/customaudiences", graph_error(2663, "Terms of service has not been accepted", subcode=1870034), "POST")
    draft = A.draft_meta_audience(config, name="All", source="website")
    assert "Nobody has accepted Meta's Business Tools Terms" in draft["warnings"][0]
    done = confirm_and_apply(config, plan_id=draft["plan_id"], dry_run=False)
    assert "customaudiences/app/tos/?act=100" in json.dumps(done)
    # Customer lists have terms of their own, on another page.
    draft = A.draft_meta_audience(config, name="Like", source="lookalike", source_audience_id="60", percent=1)
    assert "Terms" not in json.dumps(draft["warnings"])
    done = confirm_and_apply(config, plan_id=draft["plan_id"], dry_run=False)
    assert "manage/customaudiences/tos/?act=100" in json.dumps(done)


def test_accepted_terms_are_not_mentioned(ready, config):  # noqa: F811
    ready.on("act_100", {**account(), "tos_accepted": {"custom_audience_tos": 1, "web_custom_audience_tos": 1}})
    assert "Terms" not in json.dumps(A.draft_meta_audience(config, name="All", source="website")["warnings"])


@pytest.mark.parametrize(("args", "text"), [
    ({"name": ""}, "name is required"),
    ({"source": "customers"}, "source must be one of"),
    ({"days": 200}, "days must be 1 to 180"),
    ({"event": "sneeze"}, "event must be one of"),
    ({"visited_urls": ["/"]}, "one character"),
    ({"page_id": "700"}, "doesn't go with"),
    ({"source": "page"}, "needs page_id"),
    ({"source": "page", "page_id": "700", "activity": "follows", "days": 30}, "days doesn't go with"),
    ({"source": "lookalike"}, "needs source_audience_id"),
    ({"source": "lookalike", "source_audience_id": "60", "percent": 30}, "from 1 to 20"),
    ({"source": "lookalike", "source_audience_id": "60", "percent": 2, "from_percent": 2}, "below it"),
    ({"source": "lookalike", "source_audience_id": "62"}, "has no audience"),
    ({"source": "lookalike", "source_audience_id": "63"}, "is a lookalike itself"),
    ({"source": "lookalike", "source_audience_id": "64"}, "at least 100 people"),
])
def test_audiences_refused_before_a_preview(ready, config, args, text):  # noqa: F811
    ready.on("62", {"id": "62", "account_id": "999", "name": "Foreign"})
    ready.on("63", {"id": "63", "account_id": "100", "name": "Like", "subtype": "LOOKALIKE"})
    ready.on("64", {"id": "64", "account_id": "100", "name": "Few", "approximate_count_upper_bound": 20})
    result = A.draft_meta_audience(config, **{"name": "A", "source": "website", **args})
    assert "plan_id" not in result and text in json.dumps(result)


def test_without_a_pixel_there_are_no_visitors(ready, config):  # noqa: F811
    ready.on("act_100/adspixels", {"data": []})
    assert "needs a Meta pixel" in A.draft_meta_audience(config, name="A", source="website")["error"]
    assert "counts events of a Meta pixel" in A.draft_meta_custom_conversion(config, name="A", visited_urls=["/thanks"])["error"]


def test_a_custom_conversion_and_an_ad_set_that_works_toward_it(ready, config):  # noqa: F811
    draft = A.draft_meta_custom_conversion(config, name="Thanks", visited_urls=["/thanks"], category="lead", value=12.5)
    assert draft["changes"]["counts"] == "A page view on pages whose address contains /thanks"
    assert _apply(config, draft)["custom_conversion_id"] == "71"
    path, body = sent(ready)
    assert path == "act_100/customconversions" and body["event_source_id"] == "800" and body["custom_event_type"] == "LEAD"
    assert body["rule"] == {"and": [{"event": {"eq": "PageView"}}, {"or": [{"url": {"i_contains": "/thanks"}}]}]}
    assert body["default_conversion_value"] == "12.5"

    ready.on("act_100/customconversions", {"data": [
        {"id": "71", "name": "Thanks", "custom_event_type": "LEAD", "event_source_id": "800"}]})
    ready.campaign["objective"] = "OUTCOME_SALES"
    draft = C.draft_meta_ad_set(config, campaign_id="10", name="Berlin", daily_budget=10, countries=["US"],
                                goal="conversions", custom_conversion_id="71")
    assert draft["changes"]["custom_conversion"] == "Thanks (71)" and "conversion_event" not in draft["changes"]
    _apply(config, draft)
    # Meta refuses it next to pixel_id or custom_event_type.
    assert sent(ready)[1]["promoted_object"] == {"custom_conversion_id": "71"}
    both = C.draft_meta_ad_set(config, campaign_id="10", name="B", daily_budget=10, countries=["US"], goal="conversions",
                               custom_conversion_id="71", conversion_event="lead")
    assert "brings its own pixel" in json.dumps(both)


@pytest.mark.parametrize(("args", "text"), [
    ({"visited_urls": []}, "Give visited_urls"),
    ({"category": "nonsense"}, "category must be one of"),
    ({"value": -1}, "above 0"),
    ({"name": "used"}, "already has a custom conversion named"),
])
def test_custom_conversions_refused_before_a_preview(ready, config, args, text):  # noqa: F811
    ready.on("act_100/customconversions", {"data": [{"id": "70", "name": "Used"}]})
    result = A.draft_meta_custom_conversion(config, **{"name": "A", "visited_urls": ["/thanks"], **args})
    assert "plan_id" not in result and text in json.dumps(result)
