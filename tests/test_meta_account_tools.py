"""Meta change history, tracking audit, audiences, planning and recommendations (no network)."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import pytest

from adloop import server
from adloop.meta_ads import audiences, conversions, history, planning, recommendations
from adloop.meta_ads.auth import MetaAdsApiError
from tests.test_meta_ads import account, config, graph, graph_error, served  # noqa: F401 - fixtures

TODAY = date(2026, 12, 25)
INTEREST = {"type": "interests", "id": "6003526234370"}


@pytest.fixture(autouse=True)
def today(monkeypatch):
    for module in (history, conversions, planning):
        monkeypatch.setattr(module, "_today", lambda _zone: (TODAY, "Europe/Berlin"))


def rows(*items):
    return {"data": list(items)}


# ---------------------------------------------------------------------------
# Change history
# ---------------------------------------------------------------------------


def event(event_type="update_ad_set_budget", *, extra=None, **kw):
    return {"event_type": event_type, "translated_event_type": "Ad set budget updated",
            "event_time": "2026-12-24T23:30:00+0000", "actor_id": "7", "actor_name": "Kim Doe",
            "object_id": "20", "object_name": "Germany", "object_type": "CAMPAIGN",
            "extra_data": json.dumps(extra if extra is not None else {}), "tool": "Ads Manager", **kw}


def money(old, new, currency="EUR"):
    return {"old_value": old, "new_value": new, "currency": currency, "type": "payment_amount"}


def _changes(graph, config, *events, **kw):  # noqa: F811
    graph.on("act_100/activities", rows(*events))
    return history.get_meta_change_history(config, **kw)


def test_history_names_objects_in_todays_words_and_the_accounts_time(graph, config):  # noqa: F811
    result = _changes(graph, config, event(extra=money(1000, 2550)))
    (row,) = result["changes"]
    assert row["object"] == "ad_set" and row["time"] == "2026-12-25 00:30:00"
    assert (row["old_value"], row["new_value"]) == ("10.00 EUR", "25.50 EUR")
    assert row["changed_by"] == "Kim Doe" and row["by_meta"] is False and row["tool"] == "Ads Manager"


@pytest.mark.parametrize(("extra", "old", "new"), [
    (money(1000, 2000, "JPY"), "1000 JPY", "2000 JPY"),
    ({"old_value": "Active", "new_value": "Paused", "type": "run_status"}, "Active", "Paused"),
    ({"old_value": {"time_start": "Dec 27, 2026, 10:21 AM", "time_stop": "Dec 30, 2026, 10:21 AM"},
      "new_value": {"time_start": "Dec 27, 2026, 10:21 AM", "time_stop": None}, "type": "duration"},
     "Dec 27, 2026, 10:21 AM to Dec 30, 2026, 10:21 AM", "Dec 27, 2026, 10:21 AM to no end date"),
    ({"old_value": None, "new_value": True}, None, "on"),
    ({"new_value": {"type": "payment_amount", "currency": "EUR", "new_value": 1500,
                    "additional_value": "Lifetime budget"}}, None, "15.00 EUR (Lifetime budget)"),
    ({"old_value": [], "new_value": [{"content": "Age:", "children": ["25 - 60"]},
                                     {"content": "Location:", "children": ["Austria", "Germany"]}]},
     None, "Age: 25 - 60; Location: Austria, Germany"),
    ({"old_value": {"some": "shape"}, "new_value": {"other": 1}}, None, None),
    ({"image_url": "https://example.test/long"}, None, None),
])
def test_history_reads_the_value_shapes_it_knows_and_no_others(graph, config, extra, old, new):  # noqa: F811
    (row,) = _changes(graph, config, event(extra=extra))["changes"]
    assert (row["old_value"], row["new_value"]) == (old, new)


def test_history_survives_a_broken_extra_field(graph, config):  # noqa: F811
    (row,) = _changes(graph, config, event(extra_data="{not json"))["changes"]
    assert row["old_value"] is None and row["new_value"] is None


def test_history_window_covers_whole_days_in_the_accounts_time_zone(graph, config):  # noqa: F811
    result = _changes(graph, config, date_range_start="2026-12-01", date_range_end="2026-12-02")
    params = graph.params("act_100/activities")
    berlin = timezone(timedelta(hours=1))
    assert int(params["since"]) == int(datetime(2026, 12, 1, tzinfo=berlin).timestamp())
    assert int(params["until"]) == int(datetime(2026, 12, 3, tzinfo=berlin).timestamp()) - 1
    assert result["insights"] == ["No changes in this window."]


def test_history_defaults_to_the_30_days_ending_today(graph, config):  # noqa: F811
    assert _changes(graph, config)["date_range"] == {
        "start": "2026-11-26", "end": "2026-12-25", "time_zone": "Europe/Berlin"}


def test_history_of_a_campaign_takes_its_ad_sets_and_ads_along(graph, config):  # noqa: F811
    graph.on("10", {"id": "10", "account_id": "100"})
    graph.on("10/adsets", rows({"id": "20"}))
    graph.on("10/ads", rows({"id": "30"}, {"id": "31"}))
    _changes(graph, config, campaign_id="10", category="budget")
    params = graph.params("act_100/activities")
    assert params["oid"] == "10" and json.loads(params["extra_oids"]) == ["20", "30", "31"]
    assert params["category"] == "BUDGET"


def test_history_refuses_a_campaign_of_another_account(graph, config):  # noqa: F811
    graph.on("10", {"id": "10", "account_id": "999"})
    with pytest.raises(ValueError, match="does not belong"):
        history.get_meta_change_history(config, campaign_id="10")
    assert not [c for c in graph.calls if c["path"].endswith("activities")]


@pytest.mark.parametrize("kwargs", [
    {"category": "nonsense"}, {"campaign_id": "1", "ad_set_id": "2"}, {"campaign_id": "act_1"},
    {"date_range_end": "2026-12-26"}, {"date_range_start": "2026-12-02", "date_range_end": "2026-12-01"},
])
def test_history_refuses_bad_arguments(graph, config, kwargs):  # noqa: F811
    with pytest.raises(ValueError):
        history.get_meta_change_history(config, **kwargs)


def test_history_flags_edits_that_restart_learning_but_not_a_new_ad_set(graph, config):  # noqa: F811
    result = _changes(
        graph, config,
        event("update_ad_set_target_spec", extra={"old_value": [{"content": "Age:", "children": ["18 - 65"]}],
                                                  "new_value": [{"content": "Age:", "children": ["25 - 60"]}]}),
        event("update_ad_set_budget", extra=money(1000, 2000)),
        event("update_ad_set_target_spec", object_id="21", object_name="New one",
              extra={"old_value": [], "new_value": [{"content": "Age:", "children": ["25 - 60"]}]}),
        event("update_ad_set_budget", object_id="22", object_name="Long ago", extra=money(1, 2),
              event_time="2026-12-10T10:00:00+0000"),
    )
    (learning,) = [i for i in result["insights"] if "learning phase" in i]
    assert "Germany (targeting, budget)" in learning
    assert "New one" not in learning and "Long ago" not in learning


def test_history_counts_metas_own_actions_apart(graph, config):  # noqa: F811
    result = _changes(graph, config, event("ad_review_declined", actor_id="0", actor_name="Meta", object_type="ADGROUP",
                                           object_name="Banner"), event(extra=money(1, 2)))
    assert result["by_person"] == {"Meta": 1, "Kim Doe": 1}
    assert any("rejected 1 ad(s)" in i and "Banner" in i for i in result["insights"])


def test_history_says_when_there_is_more(graph, config):  # noqa: F811
    result = _changes(graph, config, event(), event(), event(), limit=2)
    assert result["truncated"] is True and result["total"] == 2 and "newest 2" in result["truncated_note"]


# ---------------------------------------------------------------------------
# Conversion tracking
# ---------------------------------------------------------------------------


def ago(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S+0000")


def ad_set(id="20", status="ACTIVE", goal="OFFSITE_CONVERSIONS", **promoted):
    return {"id": id, "name": f"Set {id}", "effective_status": status, "optimization_goal": goal,
            "promoted_object": promoted}


def _tracking(graph, config, *, pixels=(), customs=(), ad_sets=(), insights=None):  # noqa: F811
    graph.on("act_100/adspixels", rows(*pixels))
    graph.on("act_100/customconversions", rows(*customs))
    graph.on("act_100/adsets", rows(*ad_sets))
    graph.on("act_100/insights", rows(*([insights] if insights else [])))
    return conversions.get_meta_conversion_setup(config)


def test_tracking_without_a_pixel(graph, config):  # noqa: F811
    result = _tracking(graph, config)
    assert result["pixels"] == [] and "has no pixel" in result["insights"][0]


def test_tracking_that_works_raises_no_alarm(graph, config):  # noqa: F811
    result = _tracking(
        graph, config,
        pixels=[{"id": "5", "name": "Shop", "last_fired_time": ago(0), "data_use_setting": "advertising_and_analytics"}],
        ad_sets=[ad_set(pixel_id="5", custom_event_type="PURCHASE")],
        insights={"spend": "50", "actions": [{"action_type": "offsite_conversion.fb_pixel_purchase", "value": "3"},
                                             {"action_type": "like", "value": "9"}]},
    )
    assert result["insights"] == []
    assert result["credited_to_ads"]["website_events"] == {"offsite_conversion.fb_pixel_purchase": 3}
    (goal,) = result["optimized_events"]
    assert goal["event"] == "PURCHASE" and goal["pixel_name"] == "Shop" and goal["active_ad_sets"] == 1


def test_tracking_flags_a_silent_pixel_under_an_active_ad_set(graph, config):  # noqa: F811
    text = " | ".join(_tracking(
        graph, config, pixels=[{"id": "5", "name": "Shop", "last_fired_time": ago(20)}],
        ad_sets=[ad_set(pixel_id="5", custom_event_type="LEAD"),
                 ad_set("21", "PAUSED", pixel_id="5", custom_event_type="LEAD")],
        insights={"spend": "50"},
    )["insights"])
    assert "sent nothing in the last 7 days" in text and "1 active ad set(s) optimize for an event" in text
    assert "credited no website event" in text


def test_tracking_flags_what_was_never_recorded(graph, config):  # noqa: F811
    result = _tracking(
        graph, config, pixels=[{"id": "5", "name": "Shop"}, {"id": "6", "name": "Old", "data_use_setting": "analytics_only",
                                                             "last_fired_time": ago(1)}],
        customs=[{"id": "8", "name": "Thank you", "custom_event_type": "LEAD", "pixel": {"id": "5"}, "rule": "x" * 900},
                 {"id": "9", "name": "Archived", "is_archived": True}],
        ad_sets=[ad_set(custom_conversion_id="8")],
    )
    text = " | ".join(result["insights"])
    assert "never sent an event: Shop" in text and "never been recorded: Thank you." in text
    assert "analytics only" in text and "Old" in text
    assert result["optimized_events"][0]["custom_conversion"] == "Thank you"
    assert result["optimized_events"][0]["pixel_name"] == "Shop"  # the ad set names the custom conversion alone
    assert len(result["custom_conversions"][0]["rule"]) == 300


def test_tracking_names_a_pixel_the_account_does_not_list(graph, config):  # noqa: F811
    text = " | ".join(_tracking(graph, config, pixels=[{"id": "5", "name": "Shop", "last_fired_time": ago(0)}],
                                ad_sets=[ad_set(pixel_id="77", custom_event_type="LEAD")])["insights"])
    assert "a pixel this ad account does not list: 77" in text


def test_tracking_does_not_call_pixels_silent_when_meta_withholds_the_date(graph, config):  # noqa: F811
    def answer(params):
        if "last_fired_time" in params["fields"]:
            return graph_error(100, "(#100) Tried accessing nonexisting field (last_fired_time)")
        return rows({"id": "5", "name": "Shop"})

    graph.on("act_100/customconversions", rows())
    graph.on("act_100/adsets", rows(ad_set(pixel_id="5", custom_event_type="LEAD")))
    graph.on("act_100/insights", rows())
    graph.on("act_100/adspixels", answer)
    result = conversions.get_meta_conversion_setup(config)
    assert not any("never sent" in i or "without a signal" in i for i in result["insights"])
    assert "last_fired_time" in result["notes"][0]


# ---------------------------------------------------------------------------
# Audiences
# ---------------------------------------------------------------------------


def audience(id="1", subtype="WEBSITE", code=200, low=1000, high=1200, **kw):
    return {"id": id, "name": f"Audience {id}", "subtype": subtype, "approximate_count_lower_bound": low,
            "approximate_count_upper_bound": high, "delivery_status": {"code": code, "description": f"code {code}"},
            "operation_status": {"code": 200, "description": "Normal"}, "time_updated": 1796083200, **kw}


def _audiences(graph, config, custom=(), saved=(), ad_sets=()):  # noqa: F811
    graph.on("act_100/customaudiences", rows(*custom))
    graph.on("act_100/saved_audiences", rows(*saved))
    graph.on("act_100/adsets", rows(*ad_sets))
    return audiences.get_meta_audiences(config)


def test_audiences_show_where_they_are_used(graph, config):  # noqa: F811
    result = _audiences(graph, config, [audience("1"), audience("2"), audience("3"), audience("4")], ad_sets=[
        {"id": "20", "name": "A", "effective_status": "ACTIVE", "targeting": {
            "custom_audiences": [{"id": "1"}], "excluded_custom_audiences": [{"id": "2"}]}},
        {"id": "21", "name": "B", "effective_status": "PAUSED", "targeting": {
            "flexible_spec": [{"custom_audiences": [{"id": "3"}]}]}},
        {"id": "22", "name": "C", "effective_status": "ARCHIVED", "targeting": {"custom_audiences": [{"id": "4"}]}},
    ])
    first, second, third, fourth = result["custom_audiences"]
    assert first["included_by"][0]["name"] == "A" and second["excluded_by"][0]["ad_set_id"] == "20"
    assert third["included_by"][0]["effective_status"] == "PAUSED" and fourth["included_by"] == []
    assert first["size"] == {"from": 1000, "to": 1200} and first["type"] == "website visitors"
    assert first["updated"] == "2026-12-01" and first["last_update_status"] is None
    assert any("in no ad set: Audience 4" in i for i in result["insights"])


def test_an_unusable_audience_in_an_active_ad_set_comes_first(graph, config):  # noqa: F811
    result = _audiences(graph, config, [audience("1", code=300, low=-1, high=-1), audience("2", code=400)], ad_sets=[
        {"id": "20", "name": "A", "effective_status": "ACTIVE", "targeting": {"custom_audiences": [{"id": "1"}]}}])
    assert result["custom_audiences"][0]["usable"] is False and result["custom_audiences"][0]["size"] is None
    assert "set in active ad sets: Audience 1 (code 300)" in result["insights"][0]
    assert "cannot be used at the moment: Audience 2" in result["insights"][1]


def test_a_lookalike_names_its_country_share_and_source(graph, config):  # noqa: F811
    spec = {"country": "DE", "ratio": 0.03, "starting_ratio": 0.01, "origin": [{"id": "1", "name": "Buyers"}]}
    result = _audiences(graph, config, [audience("1", "LOOKALIKE", lookalike_spec=spec)])
    assert result["custom_audiences"][0]["lookalike"] == {
        "country": "DE", "share_of_country": "1 to 3 %", "based_on": ["Buyers"]}


def test_saved_audiences_come_with_a_readable_targeting(graph, config):  # noqa: F811
    result = _audiences(graph, config, saved=[
        {"id": "9", "name": "Core", "targeting": {"geo_locations": {"countries": ["DE"]}, "age_min": 25, "age_max": 60}}])
    assert "Locations: DE" in result["saved_audiences"][0]["targeting_summary"]
    assert "no custom audiences" in result["insights"][0]


# ---------------------------------------------------------------------------
# Targeting search
# ---------------------------------------------------------------------------


def test_search_returns_ids_with_their_place_in_the_tree(graph, config):  # noqa: F811
    graph.on("act_100/targetingsearch", rows({
        "id": "600", "name": "Running", "type": "interests", "path": ["Interests", " Sports", "Running"],
        "audience_size_lower_bound": 10, "audience_size_upper_bound": 20}))
    result = planning.search_meta_targeting(config, query="running", kind="interests", limit=5)
    assert result["results"] == [{"type": "interests", "id": "600", "name": "Running",
                                  "category": "Interests > Sports > Running",
                                  "people_worldwide": {"from": 10, "to": 20}, "description": None}]
    params = graph.params("act_100/targetingsearch")
    assert params["limit_type"] == "interests" and params["q"] == "running" and params["limit"] == "5"


def test_search_for_places_keeps_to_the_country(graph, config):  # noqa: F811
    graph.on("search", rows({"key": "1", "name": "Berlin", "type": "city", "country_code": "DE"},
                            {"key": "2", "name": "Berlin", "type": "city", "country_code": "US"}))
    result = planning.search_meta_targeting(config, query="Berlin", kind="cities", country="de")
    assert [r["key"] for r in result["results"]] == ["1"]
    params = graph.params("search")
    assert params["type"] == "adgeolocation" and json.loads(params["location_types"]) == ["city"]
    assert params["country_code"] == "DE"


def test_related_values_take_the_known_ones(graph, config):  # noqa: F811
    graph.on("act_100/targetingsuggestions", rows())
    result = planning.search_meta_targeting(config, related_to=[INTEREST], limit=100)
    params = graph.params("act_100/targetingsuggestions")
    assert json.loads(params["targeting_list"]) == [INTEREST] and params["limit"] == "45"
    assert "knows no value" in result["insights"][0]


@pytest.mark.parametrize("kwargs", [
    {}, {"query": "x", "kind": "people"}, {"query": "x", "country": "DE"}, {"query": "x", "kind": "cities", "country": "Germany"},
    {"kind": "cities", "related_to": [INTEREST]}, {"related_to": [{"type": "interests", "id": "abc"}]},
    {"related_to": [{"type": "names", "id": "1"}]},
])
def test_search_refuses_bad_arguments(graph, config, kwargs):  # noqa: F811
    with pytest.raises(ValueError):
        planning.search_meta_targeting(config, **kwargs)
    assert not graph.calls


# ---------------------------------------------------------------------------
# Audience estimate
# ---------------------------------------------------------------------------


def _size(graph, low=5000, high=6000, ready=True):  # noqa: F811
    graph.on("act_100/reachestimate", {"data": {"users_lower_bound": low, "users_upper_bound": high,
                                                "estimate_ready": ready}})
    graph.on("act_100/targetingsentencelines", {"targetingsentencelines": [
        {"content": "Age:", "children": ["25 - 60"]}]})
    graph.on("act_100/targetingvalidation", rows(INTEREST | {"valid": True}))


def test_estimate_sends_the_targeting_meta_expects(graph, config):  # noqa: F811
    _size(graph)
    result = planning.estimate_meta_audience(
        config, countries=["de"], locations=[{"type": "city", "key": "9", "radius_km": 25}], age_min=25, age_max=60,
        gender="women", languages=[5], detailed=[INTEREST, {"type": "education_statuses", "id": "3"}],
        also_match=[{"type": "behaviors", "id": "7"}], exclude_detailed=[{"type": "interests", "id": "8"}],
        custom_audiences=["11"], exclude_custom_audiences=["12"], platforms=["Instagram"])
    assert json.loads(graph.params("act_100/reachestimate")["targeting_spec"]) == {
        "age_min": 25, "age_max": 60,
        "geo_locations": {"countries": ["DE"], "cities": [{"key": "9", "radius": 25, "distance_unit": "kilometer"}]},
        "genders": [2], "locales": [5],
        "flexible_spec": [{"interests": [{"id": INTEREST["id"]}], "education_statuses": [3]},
                          {"behaviors": [{"id": "7"}]}],
        "exclusions": {"interests": [{"id": "8"}]},
        "custom_audiences": [{"id": "11"}], "excluded_custom_audiences": [{"id": "12"}],
        "publisher_platforms": ["instagram"],
    }
    assert result["people"] == {"from": 5000, "to": 6000}
    assert result["targeting_as_meta_reads_it"] == ["Age: 25 - 60"]
    assert all(c["method"] == "GET" for c in graph.calls)


def test_estimate_leaves_out_placements_nobody_chose(graph, config):  # noqa: F811
    """Meta's sentence then names old defaults without Instagram."""
    _size(graph)
    graph.on("act_100/targetingsentencelines", {"targetingsentencelines": [
        {"content": "Age:", "children": ["18 - 65+"]}, {"content": "Placements:", "children": ["on pages: Feed"]}]})
    chosen = planning.estimate_meta_audience(config, countries=["DE"], platforms=["facebook"])
    assert chosen["targeting_as_meta_reads_it"] == ["Age: 18 - 65+", "Placements: on pages: Feed"]
    assert planning.estimate_meta_audience(config, countries=["DE"])["targeting_as_meta_reads_it"] == ["Age: 18 - 65+"]


def test_estimate_refuses_values_meta_no_longer_offers(graph, config):  # noqa: F811
    _size(graph)
    graph.on("act_100/targetingvalidation", rows(INTEREST | {"valid": False, "name": "Gone"}))
    with pytest.raises(ValueError, match="6003526234370 \\(Gone\\)"):
        planning.estimate_meta_audience(config, countries=["DE"], detailed=[INTEREST])
    assert not [c for c in graph.calls if c["path"].endswith("reachestimate")]


def test_estimate_of_an_ad_set_uses_its_own_targeting(graph, config):  # noqa: F811
    _size(graph)
    targeting = {"geo_locations": {"countries": ["AT"]}, "flexible_spec": [{"interests": [{"id": "1", "name": "Golf"}]}],
                 "targeting_automation": {"advantage_audience": 0}}
    graph.on("20", {"id": "20", "name": "Austria", "account_id": "100", "targeting": targeting})
    result = planning.estimate_meta_audience(config, ad_set_id="20")
    assert json.loads(graph.params("act_100/reachestimate")["targeting_spec"]) == targeting
    assert result["ad_set_name"] == "Austria" and "Golf" in result["targeting_summary"]
    assert result["insights"] == []


def test_estimate_refuses_an_ad_set_of_another_account(graph, config):  # noqa: F811
    graph.on("20", {"id": "20", "account_id": "999", "targeting": {}})
    with pytest.raises(ValueError, match="does not belong"):
        planning.estimate_meta_audience(config, ad_set_id="20")


def test_estimate_works_the_budget_out_from_the_accounts_own_prices(graph, config):  # noqa: F811
    _size(graph)
    graph.on("act_100/insights", rows({"spend": "100", "impressions": "20000", "inline_link_clicks": "50"}))
    result = planning.estimate_meta_audience(config, countries=["DE"], daily_budget=20)
    assert result["account_prices"]["cpm"] == 5.0 and result["account_prices"]["cost_per_link_click"] == 2.0
    assert result["budget"] == {"daily_budget": 20.0, "impressions_per_day": 4000, "link_clicks_per_day": 10.0}
    assert json.loads(graph.params("act_100/insights")["time_range"]) == {"since": "2026-09-26", "until": "2026-12-24"}


def test_estimate_without_own_prices_invents_none(graph, config):  # noqa: F811
    _size(graph)
    graph.on("act_100/insights", rows())
    result = planning.estimate_meta_audience(config, countries=["DE"], daily_budget=20)
    assert "budget" not in result and any("no prices of its own" in i for i in result["insights"])


@pytest.mark.parametrize(("size", "words"), [
    ({"low": 1000, "high": 1000}, "far smaller"),
    ({"low": -1, "high": -1}, "no size for this audience"),
    ({"ready": False}, "no size for this audience"),
])
def test_estimate_explains_a_size_that_says_little(graph, config, size, words):  # noqa: F811
    _size(graph, **size)
    assert any(words in i for i in planning.estimate_meta_audience(config, countries=["DE"])["insights"])


def test_estimate_explains_overlapping_places(graph, config):  # noqa: F811
    graph.on("act_100/reachestimate", graph_error(100, "Invalid parameter", error_user_msg="Remove a conflicting location to continue."))
    with pytest.raises(ValueError, match="overlap"):
        planning.estimate_meta_audience(config, countries=["DE"], locations=[{"type": "city", "key": "9"}])


def test_estimate_passes_other_errors_on(graph, config):  # noqa: F811
    graph.on("act_100/reachestimate", graph_error(17))
    with pytest.raises(MetaAdsApiError):
        planning.estimate_meta_audience(config, countries=["DE"])


@pytest.mark.parametrize("kwargs", [
    {}, {"countries": ["Germany"]}, {"countries": ["DE"], "age_min": 12}, {"countries": ["DE"], "age_min": 50, "age_max": 40},
    {"countries": ["DE"], "gender": "x"}, {"countries": ["DE"], "platforms": ["tiktok"]},
    {"locations": [{"type": "country", "key": "DE"}]}, {"locations": [{"type": "city"}]},
    {"locations": [{"type": "city", "key": "1", "radius_km": 5}]}, {"locations": [{"type": "zip", "key": "1", "radius_km": 20}]},
    {"countries": ["DE"], "detailed": ["Running"]}, {"countries": ["DE"], "daily_budget": 0},
    {"countries": ["DE"], "custom_audiences": ["me/adaccounts"]}, {"ad_set_id": "20", "countries": ["DE"]},
])
def test_estimate_refuses_bad_arguments(graph, config, kwargs):  # noqa: F811
    with pytest.raises(ValueError):
        planning.estimate_meta_audience(config, **kwargs)
    assert {c["path"] for c in graph.calls} <= {"act_100"}


# ---------------------------------------------------------------------------
# Recommendations
# ---------------------------------------------------------------------------


def test_recommendations_name_what_they_apply_to(graph, config):  # noqa: F811
    graph.on("act_100", lambda p: {"opportunity_score": 76} if p["fields"] == "opportunity_score" else account())
    graph.on("act_100/recommendations", rows({"recommendations": [
        {"type": "MUSIC", "object_ids": ["30"], "url": "https://adsmanager.facebook.com/x",
         "recommendation_content": {"body": "Add music.", "lift_estimate": "1 ad", "opportunity_score_lift": "4"}},
        {"type": "BUDGET", "object_ids": [20], "recommendation_content": {"opportunity_score_lift": "12"}},
    ]}))
    graph.on("act_100/ads", rows({"id": "30", "name": "Banner"}))
    graph.on("act_100/adsets", rows({"id": "20", "name": "Germany"}))
    result = recommendations.get_meta_recommendations(config)
    assert result["opportunity_score"] == 76 and result["total"] == 2
    assert [r["type"] for r in result["recommendations"]] == ["BUDGET", "MUSIC"]
    assert result["recommendations"][0]["applies_to"] == [{"id": "20", "name": "Germany"}]
    assert result["recommendations"][1]["applies_to"] == [{"id": "30", "name": "Banner"}]
    assert not [c for c in graph.calls if c["path"] == "act_100/campaigns"]
    assert "not how well its ads perform" in result["note"]


def test_recommendations_survive_a_failed_name_lookup(graph, config):  # noqa: F811
    graph.on("act_100/recommendations", rows({"recommendations": [{"type": "MUSIC", "object_ids": ["30"]}]}))
    graph.on("act_100/ads", graph_error(17))
    result = recommendations.get_meta_recommendations(config)
    assert result["recommendations"][0]["applies_to"] == [{"id": "30", "name": None}]
    assert not [c for c in graph.calls if c["path"] == "act_100/adsets"]


def test_recommendations_come_without_a_score_where_meta_has_none(graph, config):  # noqa: F811
    graph.on("act_100", lambda p: graph_error(100, "nonexisting field (opportunity_score)")
             if p["fields"] == "opportunity_score" else account())
    graph.on("act_100/recommendations", rows())
    result = recommendations.get_meta_recommendations(config)
    assert result["opportunity_score"] is None and "no recommendations" in result["insights"][0]


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------


def test_the_server_passes_arguments_on(served):  # noqa: F811
    _size(served)
    result = server.estimate_meta_audience(countries=["DE"], age_min=30, detailed=[INTEREST])
    assert result["targeting"]["age_min"] == 30 and result["people"]["from"] == 5000
    served.on("20", {"id": "20", "account_id": "100", "targeting": {"geo_locations": {"countries": ["DE"]}}})
    assert server.estimate_meta_audience(ad_set_id="20")["ad_set_id"] == "20"
    served.on("act_100/activities", rows(event(extra=money(1, 2))))
    assert server.get_meta_change_history(category="budget", limit=5)["total"] == 1
    served.on("search", rows({"key": 5, "name": "German"}))
    assert server.search_meta_targeting(query="German", kind="languages")["results"][0]["key"] == 5
