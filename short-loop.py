from __future__ import annotations

import argparse
import json
import os
import time
from datetime import datetime, timezone

from newsapi import NewsApiClient
from openai import OpenAI

from shared.credentials import (
    allowed_universe,
    chatgpt_api_key,
    google_sheets_keyfile,
    investing_workbook_name,
    news_headline_limit,
    newsapikey,
    openai_model,
    research_duplicate_lookback,
    scope,
)
from shared.utils import (
    append_record,
    coerce_list,
    get_or_create_worksheet,
    get_sheet_client,
    load_recent_records,
    normalize_ticker,
    parse_bool,
    send_email,
)

HEADERS = [
    "Timestamp",
    "Pipeline",
    "Source",
    "Source Item",
    "Mentioned Tickers",
    "Primary Category",
    "Sentiment",
    "Candidate Ticker",
    "Allowed Universe Match",
    "Research Verdict",
    "Confidence",
    "Time Horizon",
    "Needs Human Review",
    "Rationale",
    "Risks",
    "Duplicate Group",
    "Model",
    "Raw JSON",
]

VALID_CATEGORIES = [
    "AI",
    "Technology",
    "Financials",
    "Semis",
    "Defense",
    "Crypto",
    "Rates/Bonds",
    "Healthcare",
    "Consumer",
    "Energy",
    "Industrial",
    "Regulation/Policy",
    "Other",
]
VALID_CATEGORY_MAP = {category.lower(): category for category in VALID_CATEGORIES}
WATCHLIST_MIN_CONFIDENCE = 0.7


def require_env(name: str, value: str | None) -> str:
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def build_prompt(headline: str, recent_titles: list[str], recent_candidates: list[str]) -> str:
    allowed = ", ".join(allowed_universe) if allowed_universe else "No explicit allowed universe configured"
    return f"""Return a single valid JSON object and no extra text.

Task: classify this business headline for a human research queue.
This is a research pipeline, not a trading bot. Do not recommend buying or position sizing.

Headline: {headline}
Recent titles already logged: {recent_titles[-10:]}
Recent candidate tickers already logged: {recent_candidates[-10:]}
Allowed universe: {allowed}

Required JSON fields:
- category: one of {VALID_CATEGORIES}
- sentiment: one of [bullish, bearish, neutral, mixed]
- mentioned_tickers: array of ticker strings
- candidate_ticker: string or null
- research_verdict: one of [watchlist, monitor, reject]
- confidence: number from 0 to 1
- time_horizon: one of [short_term, medium_term, long_term, unclear]
- needs_human_review: boolean
- rationale: concise string
- risks: array of concise strings
- duplicate_group: concise dedupe key

Rules:
- If no clear liquid tradable instrument exists, candidate_ticker must be null.
- candidate_ticker must be one of mentioned_tickers. Do not map to proxy beneficiaries or adjacent companies.
- If an allowed universe is configured and the best candidate is not in it, candidate_ticker must be null.
- Use watchlist only when the headline supports a direct issuer-level catalyst and confidence is at least 0.7.
- Use monitor for interesting but indirect ideas.
- Use reject for weak, noisy, or indirect ideas.
"""


def normalize_record(headline: str, payload: dict) -> dict:
    mentioned = [normalize_ticker(item) for item in coerce_list(payload.get("mentioned_tickers"))]
    mentioned = [item for item in mentioned if item]
    mentioned = list(dict.fromkeys(mentioned))

    candidate = normalize_ticker(payload.get("candidate_ticker"))
    if candidate and candidate not in mentioned:
        candidate = ""

    allowed_match = "N/A"
    if allowed_universe:
        if candidate and candidate in allowed_universe:
            allowed_match = "YES"
        elif candidate:
            allowed_match = "NO"
            candidate = ""

    confidence = payload.get("confidence", 0)
    try:
        confidence = max(0.0, min(1.0, float(confidence)))
    except (TypeError, ValueError):
        confidence = 0.0

    verdict = str(payload.get("research_verdict", "reject")).strip().lower()
    if verdict not in {"watchlist", "monitor", "reject"}:
        verdict = "reject"

    sentiment = str(payload.get("sentiment", "neutral")).strip().lower()
    if sentiment not in {"bullish", "bearish", "neutral", "mixed"}:
        sentiment = "neutral"

    horizon = str(payload.get("time_horizon", "unclear")).strip().lower()
    if horizon not in {"short_term", "medium_term", "long_term", "unclear"}:
        horizon = "unclear"

    category = VALID_CATEGORY_MAP.get(str(payload.get("category", "Other")).strip().lower(), "Other")
    needs_human_review = bool(payload.get("needs_human_review", True))
    if verdict == "watchlist":
        if not candidate:
            verdict = "reject"
        elif confidence < WATCHLIST_MIN_CONFIDENCE or sentiment in {"bearish", "neutral", "mixed"}:
            verdict = "monitor"
            needs_human_review = True

    return {
        "Timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "Pipeline": "headline_research",
        "Source": "NewsAPI",
        "Source Item": headline,
        "Mentioned Tickers": ", ".join(mentioned),
        "Primary Category": category,
        "Sentiment": sentiment,
        "Candidate Ticker": candidate,
        "Allowed Universe Match": allowed_match,
        "Research Verdict": verdict,
        "Confidence": round(confidence, 3),
        "Time Horizon": horizon,
        "Needs Human Review": "TRUE" if needs_human_review else "FALSE",
        "Rationale": str(payload.get("rationale", "")).strip(),
        "Risks": " | ".join(coerce_list(payload.get("risks"))),
        "Duplicate Group": str(payload.get("duplicate_group", headline[:80])).strip(),
        "Model": openai_model,
        "Raw JSON": json.dumps(payload, sort_keys=True),
    }


def run_once(
    limit: int | None = None,
    write_output: bool = True,
    print_records: bool = False,
) -> list[dict]:
    api_key = require_env("NEWSAPI_KEY", newsapikey)
    openai_key = require_env("OPENAI_API_KEY", chatgpt_api_key)

    news_client = NewsApiClient(api_key=api_key)
    openai_client = OpenAI(api_key=openai_key)
    sheet_client = get_sheet_client(google_sheets_keyfile, scope)
    workbook = sheet_client.open(investing_workbook_name)
    worksheet = get_or_create_worksheet(workbook, "NewsResearch", HEADERS)

    recent_records = load_recent_records(worksheet, research_duplicate_lookback)
    recent_titles = [str(r.get("Source Item", "")).strip() for r in recent_records if r.get("Source Item")]
    recent_candidates = [normalize_ticker(r.get("Candidate Ticker")) for r in recent_records if r.get("Candidate Ticker")]

    news = news_client.get_top_headlines(category="business", language="en", page_size=limit or news_headline_limit)
    articles = news.get("articles", [])

    appended = []
    for article in articles:
        headline = str(article.get("title", "")).strip()
        if not headline or headline in recent_titles:
            continue

        response = openai_client.chat.completions.create(
            model=openai_model,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": "You are a conservative market research assistant. Return valid JSON only."},
                {"role": "user", "content": build_prompt(headline, recent_titles, recent_candidates)},
            ],
            max_tokens=500,
        )
        payload = json.loads(response.choices[0].message.content)
        record = normalize_record(headline, payload)
        if write_output:
            append_record(worksheet, HEADERS, record)
        appended.append(record)
        if print_records:
            print(json.dumps(record, sort_keys=True))
        recent_titles.append(headline)
        if record["Candidate Ticker"]:
            recent_candidates.append(record["Candidate Ticker"])

    if appended and parse_bool(os.getenv("RESEARCH_EMAIL_ENABLED"), default=False):
        watchlist = [r for r in appended if r["Research Verdict"] == "watchlist"]
        if watchlist:
            body = "\n".join(
                f"- {item['Candidate Ticker'] or 'No ticker'} | {item['Source Item']} | {item['Rationale']}"
                for item in watchlist
            )
            send_email("Research Pipeline Watchlist", body)

    action = "Logged" if write_output else "Dry-run generated"
    print(f"{action} {len(appended)} headline research records")
    return appended


def main() -> None:
    parser = argparse.ArgumentParser(description="Structured headline research pipeline")
    parser.add_argument("--limit", type=int, default=None, help="Override headline limit")
    parser.add_argument("--loop-hours", type=float, default=0.0, help="Run continuously at this interval; default is single-run for cron")
    parser.add_argument("--no-write", action="store_true", help="Run classification without appending rows to Sheets")
    parser.add_argument("--print-records", action="store_true", help="Print generated records as JSON lines")
    args = parser.parse_args()

    if args.loop_hours and args.loop_hours > 0:
        while True:
            run_once(args.limit, write_output=not args.no_write, print_records=args.print_records)
            time.sleep(args.loop_hours * 60 * 60)
    else:
        run_once(args.limit, write_output=not args.no_write, print_records=args.print_records)


if __name__ == "__main__":
    main()
