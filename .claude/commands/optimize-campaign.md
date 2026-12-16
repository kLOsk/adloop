---
description: Full optimization checklist for a Google Ads campaign
allowed-tools: ["mcp"]
---

Optimize a Google Ads campaign.

Request: $ARGUMENTS

Work through this checklist in order; earlier items have the bigger impact. Run the reads with `compact=true` and switch to full mode only when drafting a change for a specific campaign, ad group or keyword.

## 1. Diagnose

- `get_campaign_performance`: current metrics and impression share
- `attribution_check`: is tracking working?
- Significant spend and no conversions: stop here and fix tracking first (the diagnose-tracking command)
- `get_change_history` if performance moved recently

## 2. Search terms

- `get_search_terms`: terms that cost money without converting
- `get_negative_keywords` and `get_negative_keyword_lists`: what is already blocked
- Negatives grouped by theme: `add_to_negative_keyword_list` for an existing shared list, `propose_negative_keyword_list` for a new one, `add_negative_keywords` for this campaign only

## 3. Quality score

- `get_keyword_performance`: quality score per keyword
- Below 5: ad copy and landing page don't match the keyword; suggest specific changes

## 4. Ads

- `get_ad_performance`: which ads perform, and which are disapproved or limited
- CTR below 2 % across all ads: the headlines need rewriting
- Fewer than three ads per ad group: draft more with `draft_responsive_search_ad` (headlines at most 30 characters)

## 5. Bidding

- Manual CPC with BROAD match: move the keywords to PHRASE or EXACT, or switch to Smart Bidding
- Maximize conversions once there is enough conversion data
- A new or reactivated bid strategy, a change of what a portfolio covers or a significant goal change starts Google's learning period (up to seven days); budget, target, ad and targeting changes don't

## 6. Budget

- Daily budget at least five times the target cost per conversion (AdLoop's rule of thumb; Google suggests two to three times)
- Converting campaigns that lose impressions to budget can take more budget; on Maximize conversions without a target that signal is unreliable
- `estimate_budget` before a larger budget change

## Approve

- Show the full preview, including its warnings, and wait for the user's decision.
- Where the app shows AdLoop's approval card, the user applies the change there with Test run and Apply. Otherwise run `confirm_and_apply` with `dry_run=true` first, and with `dry_run=false` only after the user explicitly says to apply it.
- One change at a time: draft, approve, apply, then the next one.

Priority: tracking, then negatives, quality score, ads, bidding, budget.
