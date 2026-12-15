"""Search Console period comparison and organic traffic drop diagnosis.

Both tools are built on ``searchanalytics.query`` only (plus URL Inspection
for the drop diagnosis). Search Console has no server-side comparison, so
each period is queried separately and the rows are joined here on their
dimension values.
"""

from __future__ import annotations

from datetime import date, timedelta
from math import sqrt
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from adloop.config import AdLoopConfig

# Final (non-fresh) Search Console data trails by two to three days.
FINAL_DATA_LAG_DAYS = 3
MAX_ROWS_PER_REQUEST = 25_000
# A click change smaller than this (relative) is reported as flat.
FLAT_THRESHOLD = 0.05
# A step-down smaller than this (relative) is not reported as the drop date.
STEP_DOWN_THRESHOLD = 0.20
# Clicks in the window before and after a possible step: a whole week on each
# side, so a weekend never reads as a step.
STEP_WINDOW_DAYS = 7
# Click counts vary by about the square root of their size, so a change is
# only called real beyond this many times sqrt(before + after). The step is
# the largest of many candidate days, which makes a chance outlier likelier
# than in the single comparison of the two periods, hence the higher bar.
TREND_NOISE = 3
STEP_NOISE = 4
# A worse average position counts as a ranking loss from this relative change
# on (1.5 to 2.5 matters, 40 to 41 does not), and from half a position.
POSITION_LOSS_RATIO = 0.10
MIN_POSITION_LOSS = 0.5
# Search Console keeps 16 months of data.
HISTORY_DAYS = 486


# ---------------------------------------------------------------------------
# Query helpers
# ---------------------------------------------------------------------------


def _metrics(row: dict) -> dict[str, Any]:
    # Discover and Google News have no position; 0 would read as a value.
    position = row.get("position")
    return {
        "clicks": row.get("clicks", 0) or 0,
        "impressions": row.get("impressions", 0) or 0,
        "ctr": round((row.get("ctr", 0.0) or 0.0) * 100, 2),
        "position": round(position, 1) if position else None,
    }


_EMPTY = {"clicks": 0, "impressions": 0, "ctr": 0.0, "position": None}


def _body(start: str, end: str, *, dimensions: list[str], search_type: str,
          filters: list[dict] | None, data_state: str, row_limit: int) -> dict:
    body: dict[str, Any] = {
        "startDate": start,
        "endDate": end,
        "dimensions": dimensions,
        "type": search_type,
        "rowLimit": row_limit,
        "dataState": data_state,
    }
    if filters:
        body["dimensionFilterGroups"] = filters
    return body


def _totals(client, site_url: str, start: str, end: str, **kw) -> dict[str, Any]:
    body = _body(start, end, dimensions=[], row_limit=1, **kw)
    rows = client.searchanalytics().query(siteUrl=site_url, body=body).execute().get("rows", [])
    return _metrics(rows[0]) if rows else dict(_EMPTY)


def _rows(client, site_url: str, start: str, end: str, dimensions: list[str],
          row_limit: int, **kw) -> tuple[dict[tuple, dict], bool]:
    body = _body(start, end, dimensions=dimensions, row_limit=row_limit, **kw)
    rows = client.searchanalytics().query(siteUrl=site_url, body=body).execute().get("rows", [])
    return {tuple(r.get("keys", [])): _metrics(r) for r in rows}, len(rows) >= row_limit


def _pct(current: float, previous: float) -> float | None:
    if not previous:
        return None
    return round((current - previous) / previous * 100, 1)


def _change(current: dict, previous: dict) -> dict[str, Any]:
    pos_now, pos_before = current.get("position"), previous.get("position")
    return {
        "clicks_change": current["clicks"] - previous["clicks"],
        "clicks_change_pct": _pct(current["clicks"], previous["clicks"]),
        "impressions_change": current["impressions"] - previous["impressions"],
        "impressions_change_pct": _pct(current["impressions"], previous["impressions"]),
        "ctr_change_points": round(current["ctr"] - previous["ctr"], 2),
        # Positive = moved down the results page (worse).
        "position_change": (
            round(pos_now - pos_before, 1)
            if pos_now is not None and pos_before is not None
            else None
        ),
    }


def _beyond_noise(before: int, after: int, factor: float) -> bool:
    """Whether a fall in clicks is clearly larger than chance variation."""
    return before - after > factor * sqrt(before + after)


_UNKNOWN = {"clicks": None, "impressions": None, "ctr": None, "position": None}


def _change_outside(row: dict, limit: int, sign: int) -> dict[str, Any]:
    """The change of a row that only one period returned, the other being cut off.

    Rows come back by clicks, so the missing side had at most ``limit`` clicks
    (the last row fetched). The click change is therefore the least it can be,
    and nothing else is known.
    """
    return {
        "clicks_change": sign * max(0, row["clicks"] - limit),
        "clicks_change_pct": None,
        "impressions_change": None,
        "impressions_change_pct": None,
        "ctr_change_points": None,
        "position_change": None,
    }


def _joined(current: dict[tuple, dict], previous: dict[tuple, dict],
            dimensions: list[str], *, current_capped: bool = False,
            previous_capped: bool = False) -> list[dict]:
    """Both periods' rows on their dimension values.

    A row missing from a period that returned all its rows is new or lost. One
    missing from a period cut off at the row limit may well exist below it, so
    it is marked as outside the fetched rows and its values stay None.
    """
    limit_now = min((r["clicks"] for r in current.values()), default=0)
    limit_before = min((r["clicks"] for r in previous.values()), default=0)
    rows = []
    for keys in set(current) | set(previous):
        status, change = None, None
        now, before = current.get(keys), previous.get(keys)
        if before is None:
            if previous_capped:
                status, before = "outside_previous_rows", _UNKNOWN
                change = _change_outside(now, limit_before, 1)
            else:
                status, before = "new", _EMPTY
        elif now is None:
            if current_capped:
                status, now = "outside_current_rows", _UNKNOWN
                change = _change_outside(before, limit_now, -1)
            else:
                status, now = "lost", _EMPTY
        row: dict[str, Any] = dict(zip(dimensions, keys))
        row.update({
            "clicks": now["clicks"],
            "clicks_previous": before["clicks"],
            "impressions": now["impressions"],
            "impressions_previous": before["impressions"],
            "ctr": now["ctr"],
            "ctr_previous": before["ctr"],
            "position": now["position"],
            "position_previous": before["position"],
        })
        row.update(change or _change(now, before))
        if status:
            row["status"] = status
        rows.append(row)
    return rows


def _compare(client, site_url: str, current: tuple[str, str], previous: tuple[str, str],
             dimensions: list[str], limit: int, **kw) -> dict[str, Any]:
    """Join both periods on the dimension values and rank the click changes."""
    fetch = min(MAX_ROWS_PER_REQUEST, max(1000, limit * 40))
    now, now_capped = _rows(client, site_url, *current, dimensions, fetch, **kw)
    before, before_capped = _rows(client, site_url, *previous, dimensions, fetch, **kw)
    rows = _joined(now, before, dimensions,
                   current_capped=now_capped, previous_capped=before_capped)
    # Ranked by clicks, then impressions: on a small site most rows have no
    # clicks, and the impressions they gained or lost are the signal.
    def _move(r: dict) -> tuple[float, float]:
        return (r["clicks_change"], r["impressions_change"] or 0)

    losers = sorted((r for r in rows if _move(r) < (0, 0)), key=_move)
    gainers = sorted((r for r in rows if _move(r) > (0, 0)), key=_move, reverse=True)
    result: dict[str, Any] = {
        "dimensions": dimensions,
        "rows_compared": len(rows),
        "new_rows": sum(1 for r in rows if r.get("status") == "new"),
        "lost_rows": sum(1 for r in rows if r.get("status") == "lost"),
        "losers": losers[:limit],
        "gainers": gainers[:limit],
    }
    if now_capped or before_capped:
        result["rows_outside_fetch"] = sum(
            1 for r in rows if str(r.get("status")).startswith("outside_")
        )
        result["note"] = (
            f"At least one period has more than the {fetch} rows fetched (the top "
            "ones by clicks). A row that only the other period returned has status "
            "outside_current_rows or outside_previous_rows: it is not known to be "
            "new or lost, its values there are null and its clicks_change is the "
            "least it can be. Filter (dimension_filter_groups) to compare it exactly."
        )
    return result


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------


def _parse(value: str, label: str) -> date:
    from adloop.gsc.reports import _resolve_date

    resolved = _resolve_date(value)
    try:
        return date.fromisoformat(resolved)
    except ValueError as exc:
        raise ValueError(
            f"{label} '{value}' is not a date: use YYYY-MM-DD, 'today', "
            "'yesterday' or 'NdaysAgo'."
        ) from exc


def _final_end() -> date:
    return date.today() - timedelta(days=FINAL_DATA_LAG_DAYS)


def _periods(date_range_start: str, date_range_end: str, compare_start: str,
             compare_end: str) -> tuple[tuple[date, date], tuple[date, date]]:
    end = _parse(date_range_end, "date_range_end") if date_range_end else _final_end()
    start = (
        _parse(date_range_start, "date_range_start")
        if date_range_start
        else end - timedelta(days=27)
    )
    if start > end:
        raise ValueError("date_range_start is after date_range_end.")
    if bool(compare_start) != bool(compare_end):
        raise ValueError("Pass both compare_start and compare_end, or neither.")
    if compare_start:
        prev_start = _parse(compare_start, "compare_start")
        prev_end = _parse(compare_end, "compare_end")
        if prev_start > prev_end:
            raise ValueError("compare_start is after compare_end.")
    else:
        length = (end - start).days + 1
        prev_end = start - timedelta(days=1)
        prev_start = prev_end - timedelta(days=length - 1)
    return (start, end), (prev_start, prev_end)


def _iso(period: tuple[date, date]) -> tuple[str, str]:
    return period[0].isoformat(), period[1].isoformat()


# ---------------------------------------------------------------------------
# Interpretation
# ---------------------------------------------------------------------------


def explain_totals(current: dict, previous: dict) -> list[str]:
    """Say what moved the clicks: demand/visibility, ranking or CTR."""
    change = _change(current, previous)
    pct = change["clicks_change_pct"]
    if pct is None:
        return ["The comparison period has no clicks, so there is no change to explain."]
    insights = []
    if abs(pct) < FLAT_THRESHOLD * 100:
        insights.append(f"Clicks are roughly flat ({pct:+.1f}%).")
        return insights
    direction = "fell" if pct < 0 else "rose"
    imp = change["impressions_change_pct"]
    pos = change["position_change"]
    ctr = change["ctr_change_points"]
    headline = f"Clicks {direction} {abs(pct):.1f}% ({previous['clicks']} → {current['clicks']})"
    if imp is not None:
        headline += f"; impressions {imp:+.1f}%"
    insights.append(headline + ".")
    # New impressions at low positions pull the average down, and CTR with it,
    # without any page losing rank.
    mix_shift = pos is not None and pos > 0 and imp is not None and imp > 0
    worse = (
        pos is not None
        and pos >= MIN_POSITION_LOSS
        and pos >= previous["position"] * POSITION_LOSS_RATIO
    )
    if pct < 0 and not mix_shift:
        if worse:
            insights.append(
                f"Average position worsened by {pos} (from {previous['position']} to "
                f"{current['position']}): a ranking loss is the likely driver. Find "
                "the pages and queries that lost position in the breakdowns."
            )
        elif imp is not None and imp <= -10:
            causes = (
                "fewer searches (seasonality, demand) or fewer pages shown "
                "(indexing, removed pages)"
            )
            insights.append(
                (
                    f"Impressions fell: {causes}. There is no average position "
                    "here to tell a ranking loss apart."
                    if pos is None
                    else f"Impressions fell while the average position held: {causes}, "
                    "rather than worse rankings."
                )
                + " Compare with the same weeks last year (364 days earlier) and "
                "inspect the pages that lost impressions."
            )
        elif ctr <= -0.5 and (imp is None or imp > -10):
            insights.append(
                f"CTR fell {abs(ctr)} points while impressions held: snippets, "
                "titles or new SERP features (AI overviews, ads, rich results of "
                "competitors) take the clicks."
            )
    if mix_shift:
        insights.append(
            "Average position is weighted by impressions: new impressions at low "
            "positions worsen it without any page losing rank. Impressions rose "
            "here, so that is more likely than a ranking loss; the breakdowns "
            "show whether a page or query did lose position."
        )
    return insights


def _step_down(daily: list[tuple[str, int]], window: int = STEP_WINDOW_DAYS) -> dict | None:
    """The day with the largest drop between the window before and after it.

    Only days whose drop is clearly larger than noise are candidates. None
    when no day qualifies, or when the series is too short to have a choice
    of days: then the only candidate is the boundary between the periods.
    """
    if not _can_date_step(daily, window):
        return None
    best = None
    for i in range(window, len(daily) - window + 1):
        before_clicks = sum(c for _, c in daily[i - window:i])
        after_clicks = sum(c for _, c in daily[i:i + window])
        if not _beyond_noise(before_clicks, after_clicks, STEP_NOISE):
            continue
        before = before_clicks / window
        after = after_clicks / window
        change = (after - before) / before
        if best is None or change < best["change"]:
            best = {"date": daily[i][0], "before": before, "after": after, "change": change}
    if best is None or best["change"] > -STEP_DOWN_THRESHOLD:
        return None
    return {
        "date": best["date"],
        "clicks_per_day_before": round(best["before"], 1),
        "clicks_per_day_after": round(best["after"], 1),
        "change_pct": round(best["change"] * 100, 1),
        "window_days": window,
    }


def _can_date_step(daily: list, window: int = STEP_WINDOW_DAYS) -> bool:
    return len(daily) > 2 * window


def _sum_notes(dimensions: list[str]) -> list[str]:
    """Why the rows of these breakdowns do not add up to the totals."""
    notes = []
    if "query" in dimensions:
        notes.append(
            "Rows by query leave out anonymized queries, so they sum to less than "
            "the totals, which include them."
        )
    if "page" in dimensions:
        notes.append(
            "Rows by page count an impression for every page shown; the totals, "
            "unless filtered by page, count one per search for the whole "
            "property. Page rows can therefore sum to more than the totals."
        )
    return notes


def _history_note(previous_start: date) -> list[str]:
    if previous_start >= date.today() - timedelta(days=HISTORY_DAYS):
        return []
    return [
        "Search Console keeps about 16 months of data and the comparison period "
        "starts before that: missing days there count as no clicks, not as a gain."
    ]


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


def compare_gsc_periods(
    config: AdLoopConfig,
    *,
    site_url: str = "",
    date_range_start: str = "",
    date_range_end: str = "",
    compare_start: str = "",
    compare_end: str = "",
    dimensions: list[str] | None = None,
    dimension_filter_groups: list[dict] | None = None,
    search_type: str = "web",
    limit: int = 25,
    data_state: str = "final",
) -> dict:
    """Compare two periods: totals and the rows that gained or lost clicks."""
    from adloop.gsc.client import get_gsc_client
    from adloop.gsc.common import resolve_site
    from adloop.gsc.reports import _normalize_dimension

    site_url, error = resolve_site(config, site_url)
    if error:
        return error
    data_state = (data_state or "final").strip().lower()
    if data_state not in ("final", "all"):
        return {"error": "data_state must be 'final' or 'all'."}
    dimensions = ["query"] if dimensions is None else [_normalize_dimension(d) for d in dimensions]
    if "hour" in dimensions:
        return {"error": "The hour dimension cannot be compared; use run_gsc_report with it."}
    if "date" in dimensions:
        return {
            "error": "Two periods share no dates, so the date dimension cannot be "
                     "compared; use run_gsc_report with it."
        }
    try:
        current, previous = _periods(date_range_start, date_range_end, compare_start, compare_end)
    except ValueError as exc:
        return {"error": str(exc)}
    limit = max(1, min(int(limit or 25), 500))

    client = get_gsc_client(config)
    kw = {"search_type": search_type, "filters": dimension_filter_groups, "data_state": data_state}
    now = _totals(client, site_url, *_iso(current), **kw)
    before = _totals(client, site_url, *_iso(previous), **kw)

    payload: dict[str, Any] = {
        "site_url": site_url,
        "search_type": search_type,
        "data_state": data_state,
        "current": {"start": current[0].isoformat(), "end": current[1].isoformat()},
        "previous": {"start": previous[0].isoformat(), "end": previous[1].isoformat()},
        "totals": {"current": now, "previous": before, "change": _change(now, before)},
    }
    if dimensions:
        payload["breakdown"] = _compare(
            client, site_url, _iso(current), _iso(previous), dimensions, limit, **kw
        )

    insights = explain_totals(now, before)
    notes: list[str] = []
    length_now = (current[1] - current[0]).days + 1
    length_before = (previous[1] - previous[0]).days + 1
    if length_now != length_before:
        notes.append(
            f"The periods differ in length ({length_now} vs {length_before} days); "
            "compare per-day values, not totals."
        )
    elif length_now % 7:
        notes.append(
            "The periods are not whole weeks, so weekday mix can move the numbers; "
            "multiples of 7 days compare like with like."
        )
    if data_state == "final" and current[1] > _final_end():
        notes.append(
            "The current period includes the last few days, whose final data is "
            "not complete yet; it reads lower than it will be."
        )
    notes += _sum_notes(dimensions) + _history_note(previous[0])
    payload["insights"] = insights
    if notes:
        payload["notes"] = notes
    return payload


def diagnose_gsc_traffic_drop(
    config: AdLoopConfig,
    *,
    site_url: str = "",
    days: int = 28,
    search_type: str = "web",
    inspect_top: int = 3,
) -> dict:
    """Last ``days`` against the ``days`` before: where clicks were lost and why."""
    from adloop.gsc.client import get_gsc_client
    from adloop.gsc.common import http_status, is_creator_profile, resolve_site
    from adloop.gsc.inspection import ISSUE_LABELS, _inspect, summarize

    site_url, error = resolve_site(config, site_url)
    if error:
        return error
    days = max(7, min(int(days or 28), 180))
    inspect_top = max(0, min(int(inspect_top or 0), 10))
    # A creator profile has no pages of its own for URL Inspection.
    creator_profile = is_creator_profile(site_url)
    if creator_profile:
        inspect_top = 0

    end = _final_end()
    current = (end - timedelta(days=days - 1), end)
    previous = (current[0] - timedelta(days=days), current[0] - timedelta(days=1))
    kw = {"search_type": search_type, "filters": None, "data_state": "final"}

    client = get_gsc_client(config)
    now = _totals(client, site_url, *_iso(current), **kw)
    before = _totals(client, site_url, *_iso(previous), **kw)

    # Daily clicks over both periods; days without a row had no clicks.
    by_day, _ = _rows(client, site_url, previous[0].isoformat(), end.isoformat(),
                      ["date"], MAX_ROWS_PER_REQUEST, **kw)
    daily = []
    day = previous[0]
    while day <= end:
        daily.append((day.isoformat(), (by_day.get((day.isoformat(),)) or _EMPTY)["clicks"]))
        day += timedelta(days=1)

    periods = (_iso(current), _iso(previous))
    pages = _compare(client, site_url, *periods, ["page"], 10, **kw)
    queries = _compare(client, site_url, *periods, ["query"], 10, **kw)
    devices = _compare(client, site_url, *periods, ["device"], 5, **kw)
    countries = _compare(client, site_url, *periods, ["country"], 5, **kw)

    change = _change(now, before)
    insights = explain_totals(now, before)
    lost = -change["clicks_change"] if change["clicks_change"] < 0 else 0
    step = _step_down(daily) if lost else None

    if step:
        insights.insert(1, (
            f"The drop starts around {step['date']}: {step['clicks_per_day_before']} "
            f"clicks a day in the {step['window_days']} days before, "
            f"{step['clicks_per_day_after']} after ({step['change_pct']}%). Check "
            "what changed then: a deploy, a migration, a Tag Manager publish "
            "(list_gtm_versions), robots.txt or a Google update."
        ))
    elif lost and not _beyond_noise(before["clicks"], now["clicks"], TREND_NOISE):
        insights.insert(1, (
            f"At {before['clicks']} clicks in the earlier period, a change of "
            f"{lost} is within normal variation, not a trend. Impressions and "
            "positions say more at this volume; compare a longer period for clicks."
        ))
    elif lost and not _can_date_step(daily):
        insights.insert(1, (
            f"{days} days are too short to say when the drop started; use a "
            "longer period (days=14 or more) for that."
        ))
    elif lost:
        insights.insert(1, (
            "No single day stands out: the loss is gradual, which points to "
            "seasonality, demand or a slow ranking slide rather than a breakage."
        ))
    # Rows that lost clicks; losers also lists rows that only lost impressions.
    click_losers = [r for r in pages["losers"] if r["clicks_change"] < 0]
    if lost and click_losers:
        top = click_losers[:5]
        share = sum(-r["clicks_change"] for r in top) / lost * 100
        insights.append(
            f"The {len(top)} pages that lost most account for {share:.0f}% of the "
            "lost clicks" + (": the drop is concentrated, start there." if share >= 50
                             else "; the loss is spread across the site.")
        )
    for row in devices["losers"][:1]:
        if lost and -row["clicks_change"] / lost >= 0.7 and (row["clicks_change_pct"] or 0) <= -20:
            insights.append(
                f"Most of the loss is on {row['device']} ({row['clicks_change_pct']}%): "
                "check that device's experience (mobile rendering, speed with "
                "analyze_page_speed, interstitials)."
            )

    inspections: list[dict] = []
    if inspect_top and lost:
        for row in click_losers[:inspect_top]:
            url = row["page"]
            try:
                entry = summarize(url, _inspect(client, site_url, url, ""))
            except Exception as exc:  # noqa: BLE001 — the diagnosis stands without it
                inspections.append({"url": url, "error": str(exc)[:300]})
                if http_status(exc) == 429:  # quota: the next ones fail too
                    break
                continue
            inspections.append({
                "url": url,
                "verdict": entry["verdict"],
                "coverage_state": entry["coverage_state"],
                "last_crawl_time": entry["last_crawl_time"],
                "google_canonical": entry["google_canonical"],
                "issues": entry["issues"],
            })
        flagged = [i for i in inspections if i.get("issues")]
        for item in flagged:
            labels = "; ".join(ISSUE_LABELS[c] for c in item["issues"])
            insights.append(f"{item['url']} lost clicks and has an indexing issue: {labels}.")
        if inspections and not flagged and not any("error" in i for i in inspections):
            insights.append(
                "The top losing pages are indexed without issues: look at rankings "
                "and competition for their queries rather than technical blocks."
            )

    if not lost:
        insights.append(
            f"Clicks did not fall in the last {days} days compared with the "
            f"{days} before. For a longer view, compare_gsc_periods with the "
            "same weeks last year (364 days earlier)."
        )

    payload: dict[str, Any] = {
        "site_url": site_url,
        "search_type": search_type,
        "current": {"start": current[0].isoformat(), "end": current[1].isoformat()},
        "previous": {"start": previous[0].isoformat(), "end": previous[1].isoformat()},
        "totals": {"current": now, "previous": before, "change": change},
        "daily_clicks": [{"date": d, "clicks": c} for d, c in daily],
        "step_down": step,
        "pages": pages,
        "queries": queries,
        "devices": devices,
        "countries": countries,
        "insights": insights,
        "notes": [
            f"Both periods end {FINAL_DATA_LAG_DAYS} days ago, where Search "
            "Console's final data ends.",
            *_sum_notes(["query", "page"]),
        ],
    }
    if inspections:
        payload["inspections"] = inspections
    if creator_profile:
        payload["notes"].append(
            "This is a creator profile property: its pages are on the social "
            "platform, so URL Inspection does not apply and was skipped."
        )
    return payload
