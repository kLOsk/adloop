"""GAQL (Google Ads Query Language) tool — run arbitrary queries."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from adloop.config import AdLoopConfig


# How much one custom query returns. An AI app can read only a small part of
# this, while an account with hundreds of thousands of ads or keywords would
# otherwise be held in memory several times over before anything is sent.
MAX_ROWS = 10_000
MAX_CHARS = 4_000_000


def iter_query(
    config: AdLoopConfig, customer_id: str, query: str
) -> Iterator[dict]:
    """Yield a GAQL query's results as flat dicts, one page in memory at a time."""
    from adloop.ads.client import get_ads_client, normalize_customer_id

    client = get_ads_client(config)
    service = client.get_service("GoogleAdsService")
    cid = normalize_customer_id(customer_id)

    fields = _parse_select_fields(query)

    for row in service.search(customer_id=cid, query=query):
        yield {field: _extract_field(row, field) for field in fields}


def execute_query(
    config: AdLoopConfig, customer_id: str, query: str
) -> list[dict]:
    """Execute a GAQL query and return every result as a list of flat dicts.

    Used by the individual read tools in ads/read.py, whose queries carry
    their own LIMIT where a list can grow long.
    """
    return list(iter_query(config, customer_id, query))


def run_gaql(
    config: AdLoopConfig,
    *,
    customer_id: str = "",
    query: str = "",
    format: str = "table",
) -> dict:
    """Execute an arbitrary GAQL query and return formatted results."""
    if not query:
        return {"error": "Query string is required."}

    try:
        rows, complete = _take(iter_query(config, customer_id, query))
    except Exception as e:
        return {"error": _parse_gaql_error(e, query), "query": query}

    if format == "table":
        result = _format_table(rows, query)
    elif format == "csv":
        result = _format_csv(rows, query)
    else:
        result = {"rows": rows, "row_count": len(rows), "query": query}
    if not complete:
        result["truncated"] = True
        result["note"] = (
            f"Only the first {len(rows)} rows: the query matches more than one answer can hold "
            f"(at most {MAX_ROWS} rows). Do not add these rows up as a total. Narrow it with WHERE "
            "(one campaign, metrics.impressions > 0, a shorter date range), select fewer fields, or "
            "use ORDER BY with LIMIT to get the rows that matter."
        )
    return result


def _take(rows: Iterable[dict]) -> tuple[list[dict], bool]:
    """The rows one answer holds, and whether that is all of them."""
    taken: list[dict] = []
    chars = 0
    for row in rows:
        if len(taken) >= MAX_ROWS or chars >= MAX_CHARS:
            return taken, False
        taken.append(row)
        chars += sum(_length(value) for value in row.values())
    return taken, True


def _length(value: object) -> int:
    if isinstance(value, list):
        return sum(_length(item) for item in value)
    return len(str(value))


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

_CHANGE_EVENT_HINT = (
    "change_event needs both ends of a period within the last 30 days, change_event.change_date_time "
    "BETWEEN 'YYYY-MM-DD' AND 'YYYY-MM-DD', and a LIMIT of at most 10000."
)

_GAQL_ERROR_HINTS = {
    "CLOUD_PROJECT_NOT_APPROVED_FOR_PRODUCTION": (
        "The Google Cloud project that owns your OAuth client only has Test "
        "access, which cannot reach production Google Ads accounts. Apply for "
        "Explorer or Basic access on the project's Google Ads API Overview "
        "page: https://console.cloud.google.com/google/ads-apis/overview"
    ),
    # Pre-2026-09 wording: access levels moved from developer tokens to the
    # Cloud project, but older API versions still answer with these names.
    "DEVELOPER_TOKEN_NOT_APPROVED": (
        "Your project's Google Ads API access is at Test level, which cannot "
        "reach production accounts. Apply for Explorer or Basic access on the "
        "Google Cloud project's Google Ads API Overview page: "
        "https://console.cloud.google.com/google/ads-apis/overview"
    ),
    "DEVELOPER_TOKEN_INVALID": (
        "The configured `ads.developer_token` is invalid. Since September 2026 "
        "no token is needed at all: remove it from `~/.adloop/config.yaml`; "
        "access is granted to the Google Cloud project that owns your OAuth client."
    ),
    "EXPECTED_REFERENCED_FIELD_IN_SELECT_CLAUSE": (
        "A field used in WHERE or ORDER BY must also be in SELECT; add the one named here. "
        "Only segments.date and its week, month, quarter and year may filter without it. "
        "A segment in SELECT returns one row per value."
    ),
    "EXPECTED_FILTERS_ON_DATE_RANGE": (
        "Give both ends of the period: segments.date BETWEEN 'YYYY-MM-DD' AND 'YYYY-MM-DD'."
    ),
    "INVALID_VALUE_WITH_DURING_OPERATOR": (
        "DURING knows TODAY, YESTERDAY, LAST_7_DAYS, LAST_14_DAYS, LAST_30_DAYS, THIS_MONTH, "
        "LAST_MONTH, LAST_BUSINESS_WEEK and the THIS_WEEK_/LAST_WEEK_ literals. For any other "
        "period use segments.date BETWEEN 'YYYY-MM-DD' AND 'YYYY-MM-DD'."
    ),
    "UNRECOGNIZED_FIELD": "Check the field name: it may be misspelled or not available on this resource.",
    "BAD_FIELD_NAME": (
        "Name every field in full, like campaign.name, separated by commas; GAQL has no SELECT *."
    ),
    "BAD_RESOURCE_TYPE_IN_FROM_CLAUSE": "The resource name in FROM is wrong. Resource names are singular.",
    "BAD_ENUM_CONSTANT": "The value does not exist for this field.",
    "UNEXPECTED_INPUT": (
        "GAQL has only SELECT, FROM, WHERE, ORDER BY, LIMIT and PARAMETERS. There is no OR (use "
        "IN ('A', 'B')), GROUP BY, JOIN, subquery, alias or function such as SUM(): metrics are "
        "already added up for the selected fields. Leave out a semicolon at the end."
    ),
    "INVALID_RESOURCE_NAME": "The resource name in FROM is invalid. Check GAQL resource names.",
    "PROHIBITED_RESOURCE_TYPE_IN": (
        "The resource in FROM decides which others can be read with it. Use the most detailed one: "
        "FROM ad_group, ad_group_ad or keyword_view can also select campaign fields, FROM campaign "
        "cannot select theirs. The keyword behind a search term is segments.keyword.info.text."
    ),
    "PROHIBITED_SEGMENT_WITH_METRIC_IN": (
        "Leave out the metrics named here, or read them in a second query without the segment. "
        "Conversion action segments go only with conversion metrics."
    ),
    "PROHIBITED_FIELD_COMBINATION": (
        "Some fields can't be selected together. Metrics and certain resource fields "
        "may conflict. Try splitting into separate queries."
    ),
    "CHANGE_DATE_RANGE_INFINITE": _CHANGE_EVENT_HINT,
    "START_DATE_TOO_OLD": _CHANGE_EVENT_HINT,
    "LIMIT_NOT_SPECIFIED": _CHANGE_EVENT_HINT,
    "EXPECTED_FILTER_ON_A_SINGLE_DAY": (
        "click_view reads one day per query: segments.date = 'YYYY-MM-DD', at most 90 days ago."
    ),
    "QUERY_NOT_ALLOWED": "This query type is not supported for this resource or access level.",
    "INVALID_ARGUMENT": "Check your WHERE clause values — date formats, status strings, and IDs must be valid.",
}

# Names people expect that no spelling comparison leads to.
_FIELD_INSTEAD = {
    "metrics.roas": "metrics.conversions_value divided by metrics.cost_micros / 1,000,000",
    "metrics.cpa": "metrics.cost_per_conversion",
    "metrics.cpc": "metrics.average_cpc",
    "metrics.cpm": "metrics.average_cpm",
    "metrics.conversion_rate": "metrics.conversions_from_interactions_rate",
    "metrics.quality_score": "ad_group_criterion.quality_info.quality_score",
    "ad_group_criterion.quality_score": "ad_group_criterion.quality_info.quality_score",
    "campaign.budget": "campaign_budget.amount_micros",
    "campaign.budget_amount_micros": "campaign_budget.amount_micros",
    "campaign.type": "campaign.advertising_channel_type",
    "campaign.channel_type": "campaign.advertising_channel_type",
    "ad_group_ad.ad.headlines": "ad_group_ad.ad.responsive_search_ad.headlines",
    "ad_group_ad.ad.descriptions": "ad_group_ad.ad.responsive_search_ad.descriptions",
    "customer.name": "customer.descriptive_name",
    "search_term_view.query": "search_term_view.search_term",
    "segments.day": "segments.date",
    "keyword.text": "ad_group_criterion.keyword.text",
    "keyword_view.text": "ad_group_criterion.keyword.text",
    "keyword_view.keyword": "ad_group_criterion.keyword.text",
}


def _row_type() -> type:
    """The library's own list of what a query can select, for our API version."""
    from importlib import import_module

    from adloop.ads.client import GOOGLE_ADS_API_VERSION

    return import_module(
        f"google.ads.googleads.{GOOGLE_ADS_API_VERSION}.services.types.google_ads_service"
    ).GoogleAdsRow


def _field(path: list[str]):
    """The definition behind a dotted path, or None when a part does not exist."""
    message, found = _row_type(), None
    for part in path:
        fields = message.meta.fields if message is not None else {}
        found = fields.get(part) or fields.get(f"{part}_")
        if found is None:
            return None
        message = found.message
    return found


def _similar(name: str, names: Iterable[str], limit: int = 3) -> list[str]:
    """Existing names that are close to a wrong one, the closest first."""
    from difflib import get_close_matches

    # Every resource has a resource_name; nobody who asks for a name means it.
    known = [n.rstrip("_") for n in names if n != "resource_name"]
    typo = get_close_matches(name, known, n=1, cutoff=0.9)
    contains = sorted((n for n in known if n.startswith(f"{name}_") or n.endswith(f"_{name}")), key=len)
    close = get_close_matches(name, known, n=limit, cutoff=0.7)
    return typo or list(dict.fromkeys([*contains, *close]))[:limit]


def _instead_of(field: str) -> str:
    """'metrics.cost' -> 'metrics.cost_micros or ...', or '' when nothing is close."""
    if field in _FIELD_INSTEAD:
        return _FIELD_INSTEAD[field]
    *parents, name = field.split(".")
    if not parents:
        return ""
    itself, parent = _field([*parents, name]), _field(parents)
    if itself is not None and itself.message is not None:
        # It exists but holds fields of its own, like campaign.target_cpa.
        found = [f"{field}.{sub.rstrip('_')}" for sub in list(itself.message.meta.fields)[:4]]
    elif parent is None and len(parents) == 1:
        resources = _similar(parents[0], _row_type().meta.fields)
        found = [f"{resource}.{name}" for resource in resources if _field([resource, name]) is not None]
    elif parent is None or parent.message is None:
        found = []
    else:
        found = [".".join([*parents, match]) for match in _similar(name, parent.message.meta.fields)]
    return " or ".join(found)


def _specific_hint(code: str, message: str, query: str) -> str:
    """What to write instead, when the error and the query tell enough."""
    from datetime import date, timedelta

    quoted = re.findall(r"'([^']+)'", message)
    if code == "UNRECOGNIZED_FIELD":
        pairs = [(field, _instead_of(field)) for field in quoted]
        return "; ".join(f"instead of {field} use {found}" for field, found in pairs if found)
    if code == "BAD_RESOURCE_TYPE_IN_FROM_CLAUSE":
        match = re.search(r"\bFROM\s+(\w+)", query, re.IGNORECASE)
        found = _similar(match.group(1), _row_type().meta.fields) if match else []
        return f"did you mean FROM {' or '.join(found)}?" if found else ""
    if code == "BAD_ENUM_CONSTANT" and quoted:
        value = re.escape(quoted[0])
        match = re.search(rf"([\w.]+)\s*(?:!?=|(?:NOT\s+)?IN\s*\([^)]*?)\s*[\"']?{value}\b", query, re.IGNORECASE)
        definition = _field(match.group(1).split(".")) if match else None
        if definition is not None and definition.enum is not None:
            names = [item.name for item in definition.enum if item.name not in ("UNSPECIFIED", "UNKNOWN")]
            return f"{match.group(1)} takes {', '.join(names[:30])}"
    if code == "INVALID_VALUE_WITH_DURING_OPERATOR":
        match = re.search(r"LAST_(\d{1,4})_DAYS", message)
        if match:
            today = date.today()
            start = today - timedelta(days=int(match.group(1)))
            return f"for this period: BETWEEN '{start}' AND '{today - timedelta(days=1)}'"
    return ""


def _hint(detail: str, query: str = "") -> str:
    """The general rule behind an error, led by the exact replacement if known."""
    for code, rule in _GAQL_ERROR_HINTS.items():
        if code in detail:
            try:
                specific = _specific_hint(code, detail, query)
            except Exception:  # a hint must never hide Google's own message
                specific = ""
            if specific and code in ("UNRECOGNIZED_FIELD", "BAD_RESOURCE_TYPE_IN_FROM_CLAUSE", "BAD_ENUM_CONSTANT"):
                return specific
            return f"{specific}. {rule}" if specific else rule
    return ""


def _parse_gaql_error(exc: Exception, query: str = "") -> str:
    """Extract a human-readable message from Google Ads gRPC errors.

    Prefers the structured ``failure.errors[]`` a GoogleAdsException
    carries — Google's own message names the exact field/clause at
    fault (e.g. PROHIBITED_FIELD_IN_SELECT_CLAUSE with the field name),
    which is far more actionable than a generic hint. Known error codes
    still get the hint appended as a suffix; with the ``query`` it can name
    the field or value to use instead.
    """
    failure = getattr(exc, "failure", None)
    errors = getattr(failure, "errors", None) if failure is not None else None
    if errors:
        parts = []
        for err in errors:
            code = str(getattr(err, "error_code", "") or "").strip()
            message = str(getattr(err, "message", "") or "").strip()
            parts.append(" — ".join(p for p in (code, message) if p))
        detail = " | ".join(p for p in parts if p)
        if detail:
            hint = _hint(detail, query)
            return f"{detail} (hint: {hint})" if hint else detail

    raw = str(exc)
    for code, hint in _GAQL_ERROR_HINTS.items():
        if code in raw:
            return f"{code}: {hint}"
    if len(raw) > 500:
        return raw[:500] + "..."
    return raw


def _parse_select_fields(query: str) -> list[str]:
    """Extract field names from the SELECT clause of a GAQL query."""
    match = re.search(r"SELECT\s+(.*?)\s+FROM", query, re.IGNORECASE | re.DOTALL)
    if not match:
        return []
    return [f.strip() for f in match.group(1).split(",") if f.strip()]


def _extract_field(row: object, field_path: str) -> object:
    """Walk a dotted field path on a proto-plus GoogleAdsRow."""
    obj = row
    for part in field_path.split("."):
        try:
            obj = getattr(obj, part)
        except AttributeError:
            return None
    return _to_python(obj)


def _to_python(obj: object) -> object:
    """Convert proto-plus / protobuf values to plain Python types."""
    if obj is None:
        return None
    if isinstance(obj, (str, float, bool)):
        return obj
    if isinstance(obj, int):
        # Proto-plus enums are int subclasses with a .name attribute
        if type(obj) is not int and hasattr(obj, "name"):
            return obj.name
        return obj
    # FieldMask (change_event.changed_fields): its JSON form is one
    # comma-joined camelCase string, which hides the snake_case paths the
    # rest of the API uses. Return the paths as they are.
    descriptor = getattr(obj, "DESCRIPTOR", None)
    if getattr(descriptor, "full_name", "") == "google.protobuf.FieldMask":
        return list(obj.paths)
    # Repeated fields (headlines, final_urls, etc.)
    try:
        return [_to_python(item) for item in obj]
    except TypeError:
        pass
    # AdTextAsset and similar message types
    if hasattr(obj, "text") and isinstance(getattr(obj, "text", None), str):
        return obj.text
    # Nested proto-plus messages (targeting settings, criteria, ...) —
    # serialize to a dict instead of collapsing to their str() repr.
    try:
        import proto

        if isinstance(obj, proto.Message):
            return type(obj).to_dict(
                obj, preserving_proto_field_name=True, use_integers_for_enums=False
            )
    except ImportError:
        pass
    if hasattr(obj, "DESCRIPTOR"):
        from google.protobuf.json_format import MessageToDict

        return MessageToDict(obj, preserving_proto_field_name=True)
    return str(obj)


# Wide enough for names and IDs; ad texts and URLs run past it.
_MAX_COLUMN_WIDTH = 60


def _format_table(rows: list[dict], query: str) -> dict:
    """Format query results as a text table, its columns aligned up to a width.

    A cell longer than that keeps its full text and only pushes its own row
    out: aligning to it would fill every other row with as many spaces.
    """
    if not rows:
        return {"table": "(no results)", "row_count": 0, "query": query}

    headers = list(rows[0].keys())
    widths = {h: len(h) for h in headers}

    str_rows = []
    for row in rows:
        sr = {}
        for h in headers:
            val = row.get(h)
            if isinstance(val, list):
                s = ", ".join(str(v) for v in val)
            else:
                s = str(val) if val is not None else ""
            sr[h] = s
            widths[h] = max(widths[h], min(len(s), _MAX_COLUMN_WIDTH))
        str_rows.append(sr)

    header_line = " | ".join(h.ljust(widths[h]) for h in headers)
    separator = "-+-".join("-" * widths[h] for h in headers)
    data_lines = [
        " | ".join(sr[h].ljust(widths[h]) for h in headers) for sr in str_rows
    ]

    table = "\n".join([header_line, separator, *data_lines])
    return {"table": table, "row_count": len(rows), "query": query}


def _format_csv(rows: list[dict], query: str) -> dict:
    """Format query results as CSV."""
    if not rows:
        return {"csv": "", "row_count": 0, "query": query}

    import csv
    import io

    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=rows[0].keys())
    writer.writeheader()
    for row in rows:
        writer.writerow({k: v if not isinstance(v, list) else "; ".join(str(i) for i in v) for k, v in row.items()})

    return {"csv": output.getvalue(), "row_count": len(rows), "query": query}
