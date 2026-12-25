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
        return {"error": _parse_gaql_error(e), "query": query}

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
        "Fields used in ORDER BY or HAVING must also appear in the SELECT clause. "
        "Add the missing field to your SELECT."
    ),
    "UNRECOGNIZED_FIELD": "Check the field name — it may be misspelled or not available on this resource.",
    "INVALID_RESOURCE_NAME": "The resource name in FROM is invalid. Check GAQL resource names.",
    "PROHIBITED_FIELD_COMBINATION": (
        "Some fields can't be selected together. Metrics and certain resource fields "
        "may conflict. Try splitting into separate queries."
    ),
    "QUERY_NOT_ALLOWED": "This query type is not supported for this resource or access level.",
    "INVALID_ARGUMENT": "Check your WHERE clause values — date formats, status strings, and IDs must be valid.",
}


def _parse_gaql_error(exc: Exception) -> str:
    """Extract a human-readable message from Google Ads gRPC errors.

    Prefers the structured ``failure.errors[]`` a GoogleAdsException
    carries — Google's own message names the exact field/clause at
    fault (e.g. PROHIBITED_FIELD_IN_SELECT_CLAUSE with the field name),
    which is far more actionable than a generic hint. Known error codes
    still get the hint appended as a suffix.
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
            for known, hint in _GAQL_ERROR_HINTS.items():
                if known in detail:
                    return f"{detail} (hint: {hint})"
            return detail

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
