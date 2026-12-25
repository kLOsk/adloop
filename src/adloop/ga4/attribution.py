"""GA4 conversion attribution: who gets credit for conversions, by model.

Data API v1alpha runReport with a ConversionSpec, the data behind GA4's
Advertising workspace. Google is still rolling it out ("may not be
available to your Google Analytics property"); a property without it gets
a plain explanation instead of a raw error. Conversions can be named by
their key event name; the IDs GA4 needs are looked up in its metadata.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

# The only fields the conversions report accepts (Google's Analytics MCP
# server documents the same lists; the API rejects others).
DIMENSIONS = (
    "campaignName", "continent", "country", "defaultChannelGroup", "deviceCategory", "medium",
    "platform", "primaryChannelGroup", "source", "sourceMedium", "sourcePlatform", "subcontinent",
)
METRICS = (
    "advertiserAdClicks", "advertiserAdCost", "advertiserAdCostPerAllConversionsByConversionDate",
    "advertiserAdCostPerAllConversionsByInteractionDate", "advertiserAdCostPerClick",
    "advertiserAdImpressions", "allConversionsByConversionDate", "allConversionsByInteractionDate",
    "returnOnAdSpendByConversionDate", "returnOnAdSpendByInteractionDate",
    "totalRevenueByConversionDate", "totalRevenueByInteractionDate",
)
DEFAULT_METRICS = ("allConversionsByConversionDate", "totalRevenueByConversionDate", "advertiserAdCost",
                   "returnOnAdSpendByConversionDate")
MODELS = ("DATA_DRIVEN", "LAST_CLICK", "COMPARE")
_CONVERSION_METRICS = ("allConversionsByConversionDate", "allConversionsByInteractionDate")
# Rows read per model for COMPARE, whatever limit the caller asked for: GA4's own
# default. Shares need every row, and without order_bys GA4 does not document
# which rows a smaller limit would return.
_COMPARE_ROWS = 10_000


def _api_error(exc: Exception) -> dict:
    message = (getattr(exc, "message", "") or str(exc)).splitlines()[0][:400]
    return {
        "error": f"GA4 refused the attribution report (Data API v1alpha): {message}",
        "hint": (
            "Google is still rolling the conversions report out and some properties do not have it "
            "yet. run_ga4_report with keyEvents by sessionDefaultChannelGroup gives the session-based "
            "view meanwhile."
        ),
    }


def conversion_actions(config: AdLoopConfig, pid: str) -> list[dict]:
    """The property's conversion actions: [{"conversion_action", "display_name"}]."""
    from adloop.ga4.client import get_data_alpha_client

    metadata = get_data_alpha_client(config).get_metadata(name=f"properties/{pid}/metadata")
    return [
        {"conversion_action": c.conversion_action, "display_name": c.display_name}
        for c in getattr(metadata, "conversions", [])
    ]


def _resolve(config: AdLoopConfig, pid: str, conversions: list[str]) -> tuple[list[str], dict | None]:
    wanted = [str(c).strip() for c in conversions if str(c).strip()]
    if not wanted or all(c.startswith("conversionActions/") for c in wanted):
        return wanted, None
    available = conversion_actions(config, pid)
    by_name = {a["display_name"]: a["conversion_action"] for a in available}
    resolved, unknown = [], []
    for name in wanted:
        if name.startswith("conversionActions/"):
            resolved.append(name)
        elif name in by_name:
            resolved.append(by_name[name])
        else:
            unknown.append(name)
    if unknown:
        return [], {
            "error": f"No conversion action called {', '.join(repr(u) for u in unknown)} on properties/{pid}.",
            "conversions": sorted(by_name),
        }
    return resolved, None


def _run(config: AdLoopConfig, pid: str, *, dimensions, metrics, start, end, actions, model, limit):
    from google.analytics.data_v1alpha import types as T

    from adloop.ga4.client import get_data_alpha_client
    from adloop.ga4.funnels import _number

    request = T.RunReportRequest(
        property=f"properties/{pid}",
        dimensions=[T.Dimension(name=d) for d in dimensions],
        metrics=[T.Metric(name=m) for m in metrics],
        date_ranges=[T.DateRange(start_date=start, end_date=end)],
        limit=limit,
        return_property_quota=True,
        conversion_spec=T.ConversionSpec(
            conversion_actions=actions, attribution_model=T.ConversionSpec.AttributionModel[model],
        ),
    )
    response = get_data_alpha_client(config).run_report(request)
    dims = [h.name for h in response.dimension_headers]
    mets = [h.name for h in response.metric_headers]
    rows = []
    for row in response.rows:
        entry = {dims[i]: v.value for i, v in enumerate(row.dimension_values)}
        entry.update({mets[i]: _number(v.value) for i, v in enumerate(row.metric_values)})
        rows.append(entry)
    rows.sort(key=lambda r: r.get(metrics[0], 0) if isinstance(r.get(metrics[0]), (int, float)) else 0, reverse=True)
    return rows, response


def run_ga4_attribution(
    config: AdLoopConfig,
    *,
    property_id: str = "",
    dimensions: list[str] | None = None,
    metrics: list[str] | None = None,
    date_range_start: str = "28daysAgo",
    date_range_end: str = "today",
    conversions: list[str] | None = None,
    attribution_model: str = "DATA_DRIVEN",
    limit: int = 50,
) -> dict:
    """Conversions by channel, campaign or source under one model, or both compared."""
    from adloop.ga4.admin import check_property
    from adloop.ga4.reports import response_insights

    pid, error = check_property(property_id)
    errors = [error] if error else []
    dimensions = [d.strip() for d in (dimensions or ["defaultChannelGroup"]) if d.strip()]
    metrics = [m.strip() for m in (metrics or list(DEFAULT_METRICS)) if m.strip()]
    model = (attribution_model or "DATA_DRIVEN").strip().upper()
    if bad := [d for d in dimensions if d not in DIMENSIONS]:
        errors.append(f"dimensions {bad} are not available in the attribution report; use {', '.join(DIMENSIONS)}")
    if bad := [m for m in metrics if m not in METRICS]:
        errors.append(f"metrics {bad} are not available in the attribution report; use {', '.join(METRICS)}")
    if model not in MODELS:
        errors.append("attribution_model must be DATA_DRIVEN, LAST_CLICK or COMPARE (both, side by side)")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        errors.append("limit must be a positive integer")
    if errors:
        return {"error": "Validation failed", "details": errors}

    try:
        actions, problem = _resolve(config, pid, list(conversions or []))
        if problem:
            return problem
        kwargs = dict(dimensions=dimensions, metrics=metrics, start=date_range_start, end=date_range_end,
                      actions=actions, limit=limit)
        if model != "COMPARE":
            rows, response = _run(config, pid, model=model, **kwargs)
            result = _base(pid, dimensions, metrics, date_range_start, date_range_end, conversions)
            result.update({"attribution_model": model, "rows": rows, "row_count": len(rows)})
            result.update(_left_out(rows, response, limit))
            insights = response_insights(response)
        else:
            kwargs["limit"] = max(limit, _COMPARE_ROWS)
            data_driven = _run(config, pid, model="DATA_DRIVEN", **kwargs)
            last_click = _run(config, pid, model="LAST_CLICK", **kwargs)
            result = _base(pid, dimensions, metrics, date_range_start, date_range_end, conversions)
            result["attribution_model"] = "COMPARE"
            result.update(_compare(dimensions, metrics, data_driven, last_click, limit))
            notes = response_insights(data_driven[1]) + response_insights(last_click[1])
            insights = result.pop("insights", []) + list(dict.fromkeys(notes))
    except Exception as e:  # noqa: BLE001 - v1alpha and a gradual rollout: explain instead of raising
        return _api_error(e)

    if not result.get("rows"):
        insights.append(
            "GA4 attributed no conversions to these dimensions in this period. Check that key events "
            "fired (get_tracking_events) and widen the dates; attribution can lag a day or two."
        )
    if insights:
        result["insights"] = insights
    return result


def _base(pid, dimensions, metrics, start, end, conversions) -> dict:
    return {
        "property": f"properties/{pid}",
        "date_range": {"start": start, "end": end},
        "dimensions": dimensions,
        "metrics": metrics,
        "conversions": list(conversions or []) or "all",
    }


def _left_out(rows: list[dict], response, limit: int) -> dict:
    """How many rows GA4 has for one model, and a note when ``limit`` left some out.

    Fewer rows than ``limit`` are all there are, unless GA4 counts more. When
    ``limit`` rows came back and GA4 gives no total, or one smaller than that,
    the total and ``truncated`` are None: there may be more.
    """
    shown, total = len(rows), getattr(response, "row_count", 0) or 0
    if total > shown:
        return {"total_row_count": total, "truncated": True, "truncated_note": (
            f"These are {shown} of {total} rows, so adding them up can fall short of the total for the report. Google "
            "documents no order for them: a row left out can be larger than one shown. For the others, raise limit."
        )}
    if total < shown and shown >= limit:
        return {"total_row_count": None, "truncated": None, "truncated_note": (
            f"GA4 did not say how many rows there are. It returned {shown}, as many as limit allows, so there may "
            "be more, and adding these up can fall short of the total for the report. Raise limit to find out."
        )}
    return {"total_row_count": shown}


def _all_read(rows: list[dict], response) -> bool:
    return (getattr(response, "row_count", 0) or 0) <= len(rows)


def _missing(rows: list[dict], response) -> int | None:
    """What a row that GA4 did not return stands for: 0, or None when that is not known.

    GA4 leaves out rows whose metrics are all 0. A row can also be missing
    because it was not read, went into "(other)" or was withheld.
    """
    meta = getattr(response, "metadata", None)
    hidden = getattr(meta, "data_loss_from_other_row", False) or getattr(meta, "subject_to_thresholding", False)
    return 0 if _all_read(rows, response) and not hidden else None


def _compare(dimensions, metrics, data_driven: tuple, last_click: tuple, limit: int) -> dict:
    """Join both models per dimension value and show how credit moves.

    Each model is what _run returned: (rows, response). Shares are taken over
    every row; only then is the list cut to ``limit``.
    """
    key_metric = next((m for m in _CONVERSION_METRICS if m in metrics), metrics[0])
    key = lambda row: tuple(row.get(d, "") for d in dimensions)  # noqa: E731
    dd = {key(r): r for r in data_driven[0]}
    lc = {key(r): r for r in last_click[0]}
    missing_dd, missing_lc = _missing(*data_driven), _missing(*last_click)
    all_read = _all_read(*data_driven) and _all_read(*last_click)
    total_dd = sum(r.get(key_metric, 0) or 0 for r in data_driven[0])
    total_lc = sum(r.get(key_metric, 0) or 0 for r in last_click[0])

    def share(value, total):
        return value / total if all_read and total and value is not None else None

    rows = []
    for k in list(dd) + [k for k in lc if k not in dd]:
        a, b = dd.get(k, {}), lc.get(k, {})
        row = {d: k[i] for i, d in enumerate(dimensions)}
        for m in metrics:
            row[f"{m}_data_driven"] = a.get(m, missing_dd)
            row[f"{m}_last_click"] = b.get(m, missing_lc)
        share_dd = share(row[f"{key_metric}_data_driven"], total_dd)
        share_lc = share(row[f"{key_metric}_last_click"], total_lc)
        known = share_dd is not None and share_lc is not None
        row["credit_share_data_driven"] = None if share_dd is None else round(share_dd, 4)
        row["credit_share_last_click"] = None if share_lc is None else round(share_lc, 4)
        row["credit_shift_points"] = round((share_dd - share_lc) * 100, 1) if known else None
        rows.append(row)

    def rank(row):
        """Largest shift first, unknown shifts last, then by size and name, never by GA4's row order."""
        shift = row["credit_shift_points"]
        size = max(row[f"{key_metric}_data_driven"] or 0, row[f"{key_metric}_last_click"] or 0)
        return shift is None, -abs(shift or 0), -size, tuple(row[d] for d in dimensions)

    rows.sort(key=rank)

    insights = []
    label = lambda r: " / ".join(str(r[d]) for d in dimensions)  # noqa: E731
    for row in rows[:3]:
        shift = row["credit_shift_points"]
        if shift is not None and abs(shift) >= 1:
            direction = "more" if shift > 0 else "less"
            insights.append(
                f"{label(row)} gets {abs(shift):.1f} points {direction} of the credit under data-driven "
                f"attribution ({row['credit_share_data_driven']:.0%}) than under last click "
                f"({row['credit_share_last_click']:.0%})."
            )
    if not insights and rows and all(r["credit_shift_points"] is not None for r in rows):
        insights.append("Both models give every row about the same share of the credit (within one point).")
    if rows and all_read:
        for name, total, missing in (("data-driven", total_dd, missing_dd), ("last click", total_lc, missing_lc)):
            if not total:
                insights.append(f"{key_metric} adds up to 0 under {name}, so there is no credit to share out there.")
            if missing is None:
                insights.append(
                    f"GA4 grouped or withheld some rows under {name}: null means it returned no row there, "
                    "which is not the same as 0."
                )

    result = {"compared_on": key_metric, "rows": rows[:limit], "row_count": len(rows[:limit]),
              # How many rows there are is not known when GA4 holds more than were read.
              "total_row_count": len(rows) if all_read else None, "insights": insights}
    if not all_read:
        result.update(truncated=True, truncated_note=(
            f"GA4 has more rows than were read ({max(limit, _COMPARE_ROWS):,} per model), so credit shares are "
            "null, and so is a value whose row was not read. Fewer dimensions or a shorter date range give fewer rows."
        ))
    elif len(rows) > limit:
        result.update(truncated=True, truncated_note=(
            f"These are the {limit} rows whose share of the credit differs most, out of {len(rows)}. Shares and "
            "insights cover all of them. For the others, raise limit."
        ))
    return result
