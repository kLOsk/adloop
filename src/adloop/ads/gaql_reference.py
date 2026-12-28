"""The GAQL quick reference that the ``get_gaql_reference`` tool returns.

The same text is the "GAQL Quick Reference" section of the orchestration
rules (``.cursor/rules/adloop.mdc``); a test keeps the two identical. Rules
files reach only the apps that load them, and some app directories refuse
plugin text with query fields in it (``campaign.id`` reads as a web address
to their checks). The server can always return the reference.
"""

from __future__ import annotations

DOCS_URL = "https://developers.google.com/google-ads/api/docs/query/overview"

GAQL_REFERENCE = """\
## GAQL Quick Reference

GAQL (Google Ads Query Language) is SQL-like but with specific resource names and field paths.

### Basic Syntax

```sql
SELECT field1, field2, ...
FROM resource
WHERE condition
ORDER BY field [ASC|DESC]
LIMIT n
```

### Common Resources

| Resource | Use For |
|----------|---------|
| `campaign` | Campaign-level data |
| `ad_group` | Ad group-level data |
| `ad_group_ad` | Ad-level data (includes ad copy) |
| `keyword_view` | Keyword performance |
| `search_term_view` | Search terms report |
| `ad_group_criterion` | Keywords and targeting criteria |
| `campaign_budget` | Budget information |
| `bidding_strategy` | Bidding strategy details |
| `customer_client` | List accounts under an MCC (uses login_customer_id) |
| `asset_group` | PMax asset group data (ad strength, status) |
| `asset_group_asset` | PMax per-asset performance labels |
| `asset_group_top_combination_view` | PMax top asset combinations |
| `recommendation` | Google's auto-generated recommendations |
| `ad_group_audience_view` | Audience segment performance |

### Common Fields

**Campaign fields:**
- `campaign.id`, `campaign.name`, `campaign.status`
- `campaign.advertising_channel_type` (SEARCH, DISPLAY, SHOPPING, VIDEO)
- `campaign.bidding_strategy_type`

**Ad Group fields:**
- `ad_group.id`, `ad_group.name`, `ad_group.status`
- `ad_group.cpc_bid_micros` (bid in micros — divide by 1,000,000 for actual value)

**Ad fields:**
- `ad_group_ad.ad.responsive_search_ad.headlines`
- `ad_group_ad.ad.responsive_search_ad.descriptions`
- `ad_group_ad.ad.final_urls`
- `ad_group_ad.status`

**Keyword fields:**
- `ad_group_criterion.keyword.text`
- `ad_group_criterion.keyword.match_type` (EXACT, PHRASE, BROAD)
- `ad_group_criterion.quality_info.quality_score`
- `ad_group_criterion.final_urls` — the keyword's own landing page, empty when the ad's applies (cannot be filtered with IS NOT NULL)

**Metrics (available on most resources):**
- `metrics.impressions`, `metrics.clicks`, `metrics.cost_micros`
- `metrics.conversions`, `metrics.conversions_value`
- `metrics.ctr`, `metrics.average_cpc`
- `metrics.search_impression_share`, `metrics.search_budget_lost_impression_share`, `metrics.search_rank_lost_impression_share` (fractions; Search and Shopping campaigns only)

**Segments (for time-based breakdowns):**
- `segments.date` — daily breakdown
- `segments.device` — MOBILE, DESKTOP, TABLET
- `segments.ad_network_type` — SEARCH, CONTENT, YOUTUBE

### Date Ranges

```sql
WHERE segments.date DURING LAST_7_DAYS
WHERE segments.date DURING LAST_30_DAYS
WHERE segments.date DURING THIS_MONTH
WHERE segments.date DURING LAST_MONTH
WHERE segments.date BETWEEN '2026-01-01' AND '2026-01-31'
```

### Important GAQL Rules

- You CANNOT use `SELECT *` — every field must be named explicitly
- **Fields used in ORDER BY must appear in SELECT.** `ORDER BY metrics.cost_micros` will fail unless `metrics.cost_micros` is in your SELECT clause. This is the most common GAQL error.
- Metrics can be used in WHERE clauses (e.g., `WHERE metrics.clicks > 5`). The real constraint is field compatibility — certain resource attribute fields cannot be selected alongside specific metrics or segments in the same query. When a query fails, check field compatibility for the resource.
- `cost_micros` values are in micros — divide by 1,000,000 for the actual currency amount. The dedicated read tools (get_campaign_performance, etc.) already compute `metrics.cost` and `metrics.cpa` for you. Only `run_gaql` returns raw micros.
- When selecting `segments.date`, results are broken down by day
- Status values are strings: `'ENABLED'`, `'PAUSED'`, `'REMOVED'`
- `search_term_view` always requires a date segment in WHERE

### Example Queries

**Top campaigns by spend:**
```sql
SELECT campaign.name, campaign.status, metrics.cost_micros, metrics.clicks, metrics.conversions
FROM campaign
WHERE segments.date DURING LAST_30_DAYS AND campaign.status = 'ENABLED'
ORDER BY metrics.cost_micros DESC
LIMIT 10
```

**Keywords with low quality score:**
```sql
SELECT ad_group_criterion.keyword.text, ad_group_criterion.quality_info.quality_score,
       metrics.impressions, metrics.clicks, metrics.cost_micros
FROM keyword_view
WHERE segments.date DURING LAST_30_DAYS
  AND ad_group_criterion.quality_info.quality_score < 5
ORDER BY metrics.cost_micros DESC
```

**Search terms that cost money but don't convert:**
```sql
SELECT search_term_view.search_term, metrics.clicks, metrics.cost_micros, metrics.conversions
FROM search_term_view
WHERE segments.date DURING LAST_30_DAYS AND metrics.clicks > 5 AND metrics.conversions = 0
ORDER BY metrics.cost_micros DESC
LIMIT 20
```

**Ad groups in a specific campaign:**
```sql
SELECT ad_group.id, ad_group.name, ad_group.status
FROM ad_group
WHERE campaign.id = 12345678
```

**Locations a campaign targets or excludes** (`negative` true = excluded; the value is `geoTargetConstants/<ID>`):
```sql
SELECT campaign_criterion.location.geo_target_constant, campaign_criterion.negative
FROM campaign_criterion
WHERE campaign.id = 12345678 AND campaign_criterion.type = 'LOCATION'
```

**Radius targets of a campaign** (a separate criterion type: the query above does not return them):
```sql
SELECT campaign_criterion.proximity.radius, campaign_criterion.proximity.radius_units, campaign_criterion.proximity.address.city_name, campaign_criterion.proximity.address.postal_code
FROM campaign_criterion
WHERE campaign.id = 12345678 AND campaign_criterion.type = 'PROXIMITY'
```

**Languages a campaign targets** (the value is `languageConstants/<ID>`):
```sql
SELECT campaign_criterion.language.language_constant
FROM campaign_criterion
WHERE campaign.id = 12345678 AND campaign_criterion.type = 'LANGUAGE'
```

**Language IDs by code** (Google accepts a wrong language ID silently, so look it up):
```sql
SELECT language_constant.id, language_constant.code, language_constant.name
FROM language_constant
WHERE language_constant.code IN ('en', 'de')
```
"""


def gaql_reference() -> dict:
    """The reference as a tool result."""
    return {"reference": GAQL_REFERENCE, "docs": DOCS_URL}
