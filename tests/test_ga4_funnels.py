"""Tests for GA4 funnels and conversion attribution (Data API v1alpha)."""

from __future__ import annotations

import random
from fractions import Fraction
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from adloop.config import AdLoopConfig, GA4Config
from adloop.ga4 import attribution, funnels


@pytest.fixture
def config() -> AdLoopConfig:
    return AdLoopConfig(ga4=GA4Config(property_id="properties/123456"))


def _sub(dims, mets, rows):
    return SimpleNamespace(
        dimension_headers=[SimpleNamespace(name=d) for d in dims],
        metric_headers=[SimpleNamespace(name=m) for m in mets],
        rows=[
            SimpleNamespace(
                dimension_values=[SimpleNamespace(value=str(v)) for v in r[: len(dims)]],
                metric_values=[SimpleNamespace(value=str(v)) for v in r[len(dims):]],
            )
            for r in rows
        ],
        metadata=SimpleNamespace(sampling_metadatas=[]),
    )


_METS = ["activeUsers", "funnelStepCompletionRate", "funnelStepAbandonments", "funnelStepAbandonmentRate"]


def _funnel_response(table_rows, dims=("funnelStepName",), visualization=None):
    return SimpleNamespace(
        funnel_table=_sub(list(dims), _METS, table_rows),
        funnel_visualization=visualization or _sub([], [], []),
        property_quota=None,
    )


def _run_funnel(config, response, **kwargs):
    client = MagicMock()
    client.run_funnel_report.return_value = response
    with patch("adloop.ga4.client.get_data_alpha_client", return_value=client):
        result = funnels.run_ga4_funnel(config, property_id="123456", **kwargs)
    request = client.run_funnel_report.call_args.args[0] if client.run_funnel_report.called else None
    return result, request


SHOP = [
    ["1. view_item", 1000, 0.4, 600, 0.6],
    ["2. add_to_cart", 400, 0.5, 200, 0.5],
    ["3. purchase", 200, 0, 0, 0],
]


class TestFunnel:
    def test_steps_are_computed_with_the_biggest_drop(self, config):
        result, request = _run_funnel(config, _funnel_response(SHOP), steps=["view_item", "add_to_cart", "purchase"])
        assert [s["users"] for s in result["steps"]] == [1000, 400, 200]
        assert result["started"] == 1000 and result["finished"] == 200
        assert result["overall_completion_rate"] == 0.2
        assert result["biggest_drop"] == {
            "after_step": "1. view_item", "before_step": "2. add_to_cart",
            "abandonment_rate": 0.6, "users_lost": 600,
        }
        assert "200 of 1,000 users (20.0%)" in result["insights"][0]
        assert request.funnel.is_open_funnel is False
        assert [s.filter_expression.funnel_event_filter.event_name for s in request.funnel.steps] == [
            "view_item", "add_to_cart", "purchase",
        ]

    def test_page_steps_match_the_url_and_timing_options_are_sent(self, config):
        _, request = _run_funnel(
            config, _funnel_response(SHOP),
            steps=[{"page": "/pricing", "name": "Pricing"}, {"event": "sign_up", "directly_followed": True, "within_minutes": 30}],
            open_funnel=True,
        )
        first, second = request.funnel.steps
        event_filter = first.filter_expression.funnel_event_filter
        assert first.name == "Pricing"
        assert event_filter.event_name == "page_view"
        param = event_filter.funnel_parameter_filter_expression.funnel_parameter_filter
        assert param.event_parameter_name == "page_location"
        assert param.string_filter.value == "/pricing"
        assert second.is_directly_followed_by is True
        assert second.within_duration_from_prior_step.total_seconds() == 1800
        assert request.funnel.is_open_funnel is True

    def test_breakdown_groups_rows_and_keeps_the_total(self, config):
        rows = [
            ["1. view_item", "RESERVED_TOTAL", 1000, 0.4, 600, 0.6],
            ["2. purchase", "RESERVED_TOTAL", 400, 0, 0, 0],
            ["1. view_item", "mobile", 700, 0.3, 490, 0.7],
            ["2. purchase", "mobile", 210, 0, 0, 0],
        ]
        result, request = _run_funnel(
            config, _funnel_response(rows, dims=("funnelStepName", "deviceCategory")),
            steps=["view_item", "purchase"], breakdown="deviceCategory",
        )
        assert result["started"] == 1000
        assert result["breakdown"]["groups"]["mobile"]["overall_completion_rate"] == 0.3
        assert request.funnel_breakdown.breakdown_dimension.name == "deviceCategory"

    def test_next_actions_come_from_the_visualization(self, config):
        # GA4 names the column funnelStepNextAction, not after the dimension asked for.
        visualization = _sub(
            ["funnelStepName", "funnelStepNextAction"], ["activeUsers"],
            [["1. view_item", "scroll", 300], ["1. view_item", "view_item_list", 120], ["1. view_item", "RESERVED_TOTAL", 600]],
        )
        result, request = _run_funnel(
            config, _funnel_response(SHOP, visualization=visualization),
            steps=["view_item", "add_to_cart", "purchase"], next_action="eventName",
        )
        assert result["next_actions"]["by_step"]["1. view_item"] == [
            {"value": "scroll", "users": 300}, {"value": "view_item_list", "users": 120},
        ]
        assert request.funnel_next_action.next_action_dimension.name == "eventName"

    def test_dimension_filter_is_carried_into_the_alpha_request(self, config):
        _, request = _run_funnel(
            config, _funnel_response(SHOP), steps=["view_item", "purchase"],
            dimension_filter=[{"any_of": [{"field": "deviceCategory", "value": "mobile"},
                                          {"field": "deviceCategory", "value": "tablet"}]}],
        )
        values = [e.filter.string_filter.value for e in request.dimension_filter.or_group.expressions]
        assert values == ["mobile", "tablet"]

    def test_nobody_at_step_one_says_what_to_check(self, config):
        result, _ = _run_funnel(config, _funnel_response([["1. viewitem", 0, 0, 0, 0], ["2. purchase", 0, 0, 0, 0]]),
                                steps=["viewitem", "purchase"])
        assert "get_tracking_events" in result["insights"][0]

    @pytest.mark.parametrize("steps, message", [
        (["only_one"], "2 to 10 steps"),
        ([f"e{i}" for i in range(11)], "2 to 10 steps"),
        (["a", {"event": "b", "page": "/x"}], "either 'event'"),
        (["a", {"evnt": "b"}], "unknown key"),
        ([{"event": "a", "directly_followed": True}, "b"], "from the second step"),
        (["a", {"event": "b", "within_minutes": 0}], "within_minutes"),
    ])
    def test_invalid_steps_are_refused_before_sending(self, config, steps, message):
        result, request = _run_funnel(config, _funnel_response(SHOP), steps=steps)
        assert message in " ".join(result["details"])
        assert request is None

    def test_api_errors_come_back_as_a_message(self, config):
        client = MagicMock()
        client.run_funnel_report.side_effect = RuntimeError("400 Field xyz is not a valid dimension")
        with patch("adloop.ga4.client.get_data_alpha_client", return_value=client):
            result = funnels.run_ga4_funnel(config, property_id="123456", steps=["a", "b"], breakdown="xyz")
        assert result == {"error": "GA4 funnel API (v1alpha) error: 400 Field xyz is not a valid dimension"}


def _report(dims, mets, rows):
    response = _sub(dims, mets, rows)
    response.row_count = len(rows)
    response.property_quota = None
    return response


def _alpha(*reports, conversions=()):
    client = MagicMock()
    client.run_report.side_effect = list(reports)
    client.get_metadata.return_value = SimpleNamespace(
        conversions=[SimpleNamespace(conversion_action=a, display_name=n) for a, n in conversions],
    )
    return client


class TestAttribution:
    def test_one_model(self, config):
        client = _alpha(_report(["defaultChannelGroup"], ["allConversionsByConversionDate"],
                                [["Paid Search", 40], ["Organic Search", 60]]))
        with patch("adloop.ga4.client.get_data_alpha_client", return_value=client):
            result = attribution.run_ga4_attribution(
                config, property_id="123456", metrics=["allConversionsByConversionDate"], attribution_model="last_click",
            )
        request = client.run_report.call_args.args[0]
        assert request.conversion_spec.attribution_model.name == "LAST_CLICK"
        assert list(request.conversion_spec.conversion_actions) == []
        assert [r["defaultChannelGroup"] for r in result["rows"]] == ["Organic Search", "Paid Search"]
        assert result["conversions"] == "all"

    def test_key_event_names_are_resolved_to_conversion_actions(self, config):
        client = _alpha(_report(["defaultChannelGroup"], ["allConversionsByConversionDate"], []),
                        conversions=[("conversionActions/7", "purchase"), ("conversionActions/8", "sign_up")])
        with patch("adloop.ga4.client.get_data_alpha_client", return_value=client):
            attribution.run_ga4_attribution(config, property_id="123456", conversions=["purchase"],
                                            metrics=["allConversionsByConversionDate"])
        assert list(client.run_report.call_args.args[0].conversion_spec.conversion_actions) == ["conversionActions/7"]

        with patch("adloop.ga4.client.get_data_alpha_client", return_value=client):
            result = attribution.run_ga4_attribution(config, property_id="123456", conversions=["purchased"])
        assert "No conversion action called 'purchased'" in result["error"]
        assert result["conversions"] == ["purchase", "sign_up"]

    def test_compare_shows_where_credit_moves(self, config):
        dims, mets = ["defaultChannelGroup"], ["allConversionsByConversionDate"]
        client = _alpha(
            _report(dims, mets, [["Paid Search", 50], ["Organic Search", 30], ["Direct", 20]]),
            _report(dims, mets, [["Paid Search", 35], ["Organic Search", 30], ["Direct", 35]]),
        )
        with patch("adloop.ga4.client.get_data_alpha_client", return_value=client):
            result = attribution.run_ga4_attribution(config, property_id="123456", metrics=mets, attribution_model="COMPARE")
        models = [c.args[0].conversion_spec.attribution_model.name for c in client.run_report.call_args_list]
        assert models == ["DATA_DRIVEN", "LAST_CLICK"]
        top = result["rows"][0]
        assert top["defaultChannelGroup"] in ("Paid Search", "Direct")
        assert abs(top["credit_shift_points"]) == 15.0
        assert "Paid Search gets 15.0 points more of the credit" in " ".join(result["insights"])

    @pytest.mark.parametrize("kwargs, message", [
        ({"dimensions": ["sessionSource"]}, "not available in the attribution report"),
        ({"metrics": ["sessions"]}, "not available in the attribution report"),
        ({"attribution_model": "FIRST_CLICK"}, "DATA_DRIVEN, LAST_CLICK or COMPARE"),
    ])
    def test_validation(self, config, kwargs, message):
        result = attribution.run_ga4_attribution(config, property_id="123456", **kwargs)
        assert message in " ".join(result["details"])

    def test_property_without_the_feature_gets_the_fallback(self, config):
        client = MagicMock()
        client.run_report.side_effect = RuntimeError("403 This property is not eligible")
        with patch("adloop.ga4.client.get_data_alpha_client", return_value=client):
            result = attribution.run_ga4_attribution(config, property_id="123456")
        assert result["error"].endswith("403 This property is not eligible")
        assert "run_ga4_report with keyEvents" in result["hint"]


def test_attribution_without_rows_says_so(config):
    client = _alpha(_report(["defaultChannelGroup"], ["allConversionsByConversionDate"], []))
    with patch("adloop.ga4.client.get_data_alpha_client", return_value=client):
        result = attribution.run_ga4_attribution(config, property_id="123456", metrics=["allConversionsByConversionDate"])
    assert "attributed no conversions" in result["insights"][0]


CONVERSIONS, REVENUE = "allConversionsByConversionDate", "totalRevenueByConversionDate"
ORDERS = {
    "largest first": lambda rows: sorted(rows, key=lambda r: -r[1]),
    "smallest first": lambda rows: sorted(rows, key=lambda r: r[1]),
    "by name": lambda rows: sorted(rows),
}


def _compare(config, data_driven, last_click, *, mets=(CONVERSIONS,), order="largest first", meta=None, **kwargs):
    """Run COMPARE against a stand-in that answers the way Google documents runReport.

    At most ``limit`` rows come back, rowCount counts all of them, and rows
    whose metrics are all 0 are left out. Which rows a limit keeps is not
    documented when the request sets no order, so ``order`` picks one.
    """
    full = {"DATA_DRIVEN": data_driven, "LAST_CLICK": last_click}

    def run_report(request):
        model = request.conversion_spec.attribution_model.name
        rows = [r for r in ORDERS[order](full[model]) if any(r[1:])]
        response = _report(["source"], list(mets), rows[:request.limit])
        response.row_count = len(rows)
        response.metadata = SimpleNamespace(**{"sampling_metadatas": [], **(meta or {}).get(model, {})})
        return response

    client = MagicMock()
    client.run_report.side_effect = run_report
    with patch("adloop.ga4.client.get_data_alpha_client", return_value=client):
        result = attribution.run_ga4_attribution(
            config, property_id="123456", dimensions=["source"], metrics=list(mets), attribution_model="COMPARE", **kwargs,
        )
    assert "error" not in result, result
    assert client.run_report.call_count == 2
    return result


def _by_source(result):
    return {r["source"]: r for r in result["rows"]}


class TestCompareWithMoreRowsThanTheLimit:
    DATA_DRIVEN = [["paid", 35], ["organic", 30], ["direct", 25], ["email", 10]]
    LAST_CLICK = [["paid", 40], ["organic", 15], ["direct", 25], ["email", 20]]

    @pytest.mark.parametrize("order", ORDERS)
    def test_shares_come_from_every_row(self, config, order):
        result = _compare(config, self.DATA_DRIVEN, self.LAST_CLICK, order=order, limit=3)
        assert [(r["source"], r["credit_shift_points"]) for r in result["rows"]] == [
            ("organic", 15.0), ("email", -10.0), ("paid", -5.0)]
        organic = result["rows"][0]
        assert (organic[f"{CONVERSIONS}_data_driven"], organic[f"{CONVERSIONS}_last_click"]) == (30, 15)
        assert (organic["credit_share_data_driven"], organic["credit_share_last_click"]) == (0.3, 0.15)
        assert result["insights"][0].startswith("organic gets 15.0 points more of the credit")
        assert (result["row_count"], result["total_row_count"], result["truncated"]) == (3, 4, True)
        assert "3 rows" in result["truncated_note"] and "out of 4" in result["truncated_note"]

    def test_insights_cover_rows_the_limit_leaves_out(self, config):
        result = _compare(config, self.DATA_DRIVEN, self.LAST_CLICK, limit=1)
        assert result["row_count"] == 1
        assert [i.split()[0] for i in result["insights"]] == ["organic", "email", "paid"]

    def test_nothing_is_called_truncated_when_every_row_fits(self, config):
        result = _compare(config, self.DATA_DRIVEN, self.LAST_CLICK, limit=4)
        assert (result["row_count"], result["total_row_count"]) == (4, 4)
        assert "truncated" not in result and "truncated_note" not in result

    @pytest.mark.parametrize("order", ORDERS)
    def test_equal_shifts_are_cut_by_size_then_name(self, config, order):
        rows = [["d", 10], ["c", 10], ["b", 10], ["big", 70]]
        result = _compare(config, rows, rows, order=order, limit=2)
        assert [r["source"] for r in result["rows"]] == ["big", "b"]
        assert "about the same share" in result["insights"][0]

    def test_a_channel_one_model_gives_nothing_is_a_real_zero(self, config):
        email = _by_source(_compare(config, [["paid", 60], ["email", 40]], [["paid", 100], ["email", 0]]))["email"]
        assert email[f"{CONVERSIONS}_last_click"] == 0
        assert (email["credit_share_last_click"], email["credit_shift_points"]) == (0, 40.0)

    @pytest.mark.parametrize("flag", ["data_loss_from_other_row", "subject_to_thresholding"])
    @pytest.mark.parametrize("model, column", [("LAST_CLICK", "last_click"), ("DATA_DRIVEN", "data_driven")])
    def test_a_row_ga4_grouped_or_withheld_is_unknown_not_zero(self, config, flag, model, column):
        more, fewer = [["paid", 60], ["email", 40]], [["paid", 60], ["(other)", 40]]
        reports = (more, fewer) if model == "LAST_CLICK" else (fewer, more)
        result = _compare(config, *reports, meta={model: {flag: True}})
        rows = _by_source(result)
        assert rows["email"][f"{CONVERSIONS}_{column}"] is None
        assert rows["email"][f"credit_share_{column}"] is None and rows["email"]["credit_shift_points"] is None
        assert rows["paid"]["credit_shift_points"] == 0
        # The other model's report is complete, so a row missing there is 0.
        other = "data_driven" if column == "last_click" else "last_click"
        assert rows["(other)"][f"{CONVERSIONS}_{other}"] == 0
        text = " ".join(result["insights"])
        assert "null means it returned no row there" in text and "about the same share" not in text

    def test_a_model_without_rows_has_no_shares(self, config):
        result = _compare(config, [["paid", 60], ["email", 40]], [])
        paid = _by_source(result)["paid"]
        assert paid[f"{CONVERSIONS}_last_click"] == 0
        assert (paid["credit_share_data_driven"], paid["credit_share_last_click"]) == (0.6, None)
        assert paid["credit_shift_points"] is None
        assert result["insights"] == [
            f"{CONVERSIONS} adds up to 0 under last click, so there is no credit to share out there."]

    def test_two_empty_reports(self, config):
        result = _compare(config, [], [])
        assert (result["rows"], result["row_count"], result["total_row_count"]) == ([], 0, 0)
        assert len(result["insights"]) == 1 and "attributed no conversions" in result["insights"][0]

    def test_more_rows_than_are_read_gives_no_shares(self, config):
        many = [[f"s{i:05}", 1] for i in range(10_001)]
        result = _compare(config, many, [["s00000", 5], ["s10000", 5]], order="by name", limit=5)
        assert result["row_count"] == 5 and result["total_row_count"] is None and result["truncated"] is True
        assert "credit shares are null" in result["truncated_note"] and "10,000 per model" in result["truncated_note"]
        assert {r["credit_shift_points"] for r in result["rows"]} == {None}
        unread = _by_source(result)["s10000"]
        assert unread[f"{CONVERSIONS}_data_driven"] is None and unread[f"{CONVERSIONS}_last_click"] == 5
        # A caller who asks for more rows than that gets them read.
        assert _compare(config, many, many, order="by name", limit=10_001)["total_row_count"] == 10_001

    def test_conversions_and_revenue_together(self, config):
        dd = [["paid", 100, 35], ["organic", 900, 30], ["direct", 50, 25], ["email", 0, 10]]
        lc = [["paid", 200, 40], ["organic", 700, 15], ["direct", 50, 25], ["email", 100, 20]]
        result = _compare(config, dd, lc, mets=(REVENUE, CONVERSIONS), order="smallest first", limit=3)
        assert result["compared_on"] == CONVERSIONS
        organic = result["rows"][0]
        assert (organic["source"], organic["credit_shift_points"]) == ("organic", 15.0)
        assert (organic[f"{REVENUE}_data_driven"], organic[f"{REVENUE}_last_click"]) == (900, 700)

        # Revenue alone: 900 of 1,050 against 700 of 1,050.
        result = _compare(config, [r[:2] for r in dd], [r[:2] for r in lc], mets=(REVENUE,), limit=1)
        assert (result["compared_on"], result["rows"][0]["credit_shift_points"]) == (REVENUE, 19.0)

    def test_notes_about_the_last_click_report_are_kept(self, config):
        sampled = [SimpleNamespace(samples_read_count=10, sampling_space_size=100)]
        result = _compare(config, self.DATA_DRIVEN, self.LAST_CLICK, meta={"LAST_CLICK": {"sampling_metadatas": sampled}})
        assert "GA4 sampled this report" in " ".join(result["insights"])

    @pytest.mark.parametrize("seed", range(10))
    def test_matches_shares_worked_out_from_the_full_data(self, config, seed):
        rng = random.Random(seed)
        for _ in range(20):
            names = [f"s{i}" for i in range(rng.randint(2, 40))]
            dd, lc = ({n: Fraction(rng.choice([0, rng.randint(1, 9999)]), 10) for n in names} for _ in range(2))
            dd["s0"] += 1  # both models give some credit
            lc["s0"] += 1
            limit = rng.randint(1, len(names))
            result = _compare(config, *([[n, float(v)] for n, v in credit.items()] for credit in (dd, lc)),
                              order=rng.choice(list(ORDERS)), limit=limit)

            shift = {n: 100 * (dd[n] / sum(dd.values()) - lc[n] / sum(lc.values())) for n in names if dd[n] or lc[n]}
            shown = _by_source(result)
            for n, row in shown.items():
                assert row[f"{CONVERSIONS}_data_driven"] == pytest.approx(float(dd[n]))
                assert row[f"{CONVERSIONS}_last_click"] == pytest.approx(float(lc[n]))
                assert row["credit_shift_points"] == pytest.approx(float(shift[n]), abs=0.0501)
            left_out = [abs(v) for n, v in shift.items() if n not in shown]
            assert min(abs(shift[n]) for n in shown) >= max(left_out, default=0) - Fraction(1, 10)
            assert result["row_count"] == len(shown) == min(limit, len(shift))
            assert result["total_row_count"] == len(shift)


def _one_model(config, rows, *, model="DATA_DRIVEN", order="largest first", meta=None, row_count="all", **kwargs):
    """Run one model against a stand-in that returns at most ``limit`` rows and counts all of them.

    ``row_count`` replaces that count; "missing" leaves the field out.
    """
    def run_report(request):
        assert request.conversion_spec.attribution_model.name == model
        response = _report(["source"], [CONVERSIONS], ORDERS[order](rows)[:request.limit])
        response.metadata = SimpleNamespace(**{"sampling_metadatas": [], **(meta or {})})
        response.row_count = len(rows) if row_count == "all" else row_count
        if row_count == "missing":
            del response.row_count
        return response

    client = MagicMock()
    client.run_report.side_effect = run_report
    with patch("adloop.ga4.client.get_data_alpha_client", return_value=client):
        result = attribution.run_ga4_attribution(
            config, property_id="123456", dimensions=["source"], metrics=[CONVERSIONS], attribution_model=model, **kwargs,
        )
    assert "error" not in result, result
    assert client.run_report.call_count == 1
    assert client.run_report.call_args.args[0].limit == kwargs.get("limit", 50)
    assert result["row_count"] == len(result["rows"])
    return result


def _sources(count):
    """s001 has 1 conversion, s002 has 2, and so on."""
    return [[f"s{i:03}", i] for i in range(1, count + 1)]


class TestOneModelWithMoreRowsThanTheLimit:
    # 120 sources have 120 * 121 / 2 = 7,260 conversions. The largest 50 (71 to 120)
    # have 4,775 of them, the smallest 50 (1 to 50) only 1,275.
    @pytest.mark.parametrize("model", ["DATA_DRIVEN", "LAST_CLICK"])
    @pytest.mark.parametrize("order, shown", [("largest first", 4775), ("smallest first", 1275)])
    def test_the_cut_is_reported(self, config, model, order, shown):
        result = _one_model(config, _sources(120), model=model, order=order)
        assert sum(r[CONVERSIONS] for r in result["rows"]) == shown
        assert (result["row_count"], result["total_row_count"], result["truncated"]) == (50, 120, True)
        note = result["truncated_note"]
        assert "50 of 120 rows" in note and "can fall short of the total" in note
        assert "a row left out can be larger than one shown" in note and "raise limit" in note

    @pytest.mark.parametrize("count", [0, 1, 49, 50])
    def test_nothing_is_called_truncated_when_every_row_fits(self, config, count):
        result = _one_model(config, _sources(count))
        assert (result["row_count"], result["total_row_count"]) == (count, count)
        assert "truncated" not in result and "truncated_note" not in result

    def test_one_row_above_the_limit(self, config):
        result = _one_model(config, _sources(51))
        assert (result["row_count"], result["total_row_count"], result["truncated"]) == (50, 51, True)
        assert "50 of 51 rows" in result["truncated_note"]

    # GA4 gives no usable total: none at all, or fewer than the rows it returned.
    @pytest.mark.parametrize("row_count", ["missing", None, 0, 49])
    @pytest.mark.parametrize("count", [50, 120])
    def test_a_full_page_without_a_total_may_be_cut(self, config, row_count, count):
        result = _one_model(config, _sources(count), row_count=row_count)
        assert result["row_count"] == 50
        assert result["total_row_count"] is None and result["truncated"] is None
        note = result["truncated_note"]
        assert "did not say how many rows" in note and "returned 50" in note and "there may be more" in note
        assert "can fall short of the total" in note

    # GA4 returned fewer rows than it was allowed to, so these are all of them,
    # also when its own count is lower than the rows it returned.
    @pytest.mark.parametrize("row_count", ["missing", None, 0, 48])
    def test_fewer_rows_than_the_limit_are_complete_without_a_total(self, config, row_count):
        result = _one_model(config, _sources(49), row_count=row_count)
        assert (result["row_count"], result["total_row_count"]) == (49, 49)
        assert "truncated" not in result and "truncated_note" not in result

    def test_a_total_above_the_rows_is_reported_also_below_the_limit(self, config):
        result = _one_model(config, _sources(49), row_count=60)
        assert (result["row_count"], result["total_row_count"], result["truncated"]) == (49, 60, True)
        assert "49 of 60 rows" in result["truncated_note"]

    @pytest.mark.parametrize("row_count", ["missing", None, 0])
    def test_no_rows_and_no_total(self, config, row_count):
        result = _one_model(config, [], row_count=row_count)
        assert (result["rows"], result["row_count"], result["total_row_count"]) == ([], 0, 0)
        assert "truncated" not in result
        assert "attributed no conversions" in result["insights"][0]

    def test_withheld_rows_are_not_rows_the_limit_left_out(self, config):
        withheld = {"subject_to_thresholding": True}
        result = _one_model(config, _sources(3), meta=withheld)
        assert result["total_row_count"] == 3 and "truncated" not in result
        assert "rows with very few users are withheld" in result["insights"][0]
        result = _one_model(config, _sources(120), meta=withheld)
        assert result["truncated"] is True and "rows with very few users are withheld" in result["insights"][0]
