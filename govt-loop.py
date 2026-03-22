from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timezone

import requests
from openai import OpenAI

from shared.credentials import (
    allowed_universe,
    chatgpt_api_key,
    google_sheets_keyfile,
    investing_workbook_name,
    openai_model,
    quiver_api_key,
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


def get_recent_congress_trades(api_key: str, limit: int = 12) -> list[dict]:
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    senate = requests.get("https://api.quiverquant.com/beta/live/senatetrading", headers=headers, timeout=30)
    house = requests.get("https://api.quiverquant.com/beta/live/housetrading", headers=headers, timeout=30)
    senate.raise_for_status()
    house.raise_for_status()

    senate_data = senate.json()
    house_data = house.json()
    for trade in senate_data:
        trade["Trader"] = trade.get("Senator", "Unknown")
    for trade in house_data:
        trade["Trader"] = trade.get("Representative", "Unknown")

    combined = senate_data + house_data
    combined.sort(key=lambda item: item.get("Date", ""), reverse=True)
    return [item for item in combined if item.get("Ticker")][:limit]


def get_recent_contracts(api_key: str, limit: int = 20) -> list[dict]:
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    response = requests.get("https://api.quiverquant.com/beta/live/govcontracts", headers=headers, timeout=30)
    response.raise_for_status()
    contracts = response.json()
    if not contracts:
        return []

    latest_year = max(item.get("Year", 0) for item in contracts)
    latest_quarter = max(item.get("Qtr", 0) for item in contracts if item.get("Year") == latest_year)
    latest = [item for item in contracts if item.get("Year") == latest_year and item.get("Qtr") == latest_quarter]
    latest.sort(key=lambda item: float(item.get("Amount", 0) or 0), reverse=True)
    return latest[:limit]


def build_prompt(trades: list[dict], contracts: list[dict], recent_candidates: list[str]) -> str:
    allowed = ", ".join(allowed_universe) if allowed_universe else "No explicit allowed universe configured"
    trades_blob = "\n".join(
        f"{item.get('Date', '')[:10]} | {item.get('Trader', 'Unknown')} | {item.get('Transaction', '')} | {normalize_ticker(item.get('Ticker'))}"
        for item in trades
    )
    contracts_blob = "\n".join(
        f"Q{item.get('Qtr')} {item.get('Year')} | {normalize_ticker(item.get('Ticker'))} | ${item.get('Amount')} | {item.get('Category', 'Unknown')}"
        for item in contracts
    )

    return f"""Return a single valid JSON object and no extra text.

Task: convert congressional trade and government contract data into a conservative human research queue.
This is research only. No buy calls, no position sizing.

Recent candidates already logged: {recent_candidates[-10:]}
Allowed universe: {allowed}

Recent congressional trades:
{trades_blob}

Recent government contracts:
{contracts_blob}

Required JSON object fields:
- category: one of {VALID_CATEGORIES}
- sentiment: one of [bullish, bearish, neutral, mixed]
- duplicate_group: concise dedupe key
- ideas: array of up to 3 idea objects

Each idea object must contain:
- category: one of {VALID_CATEGORIES}
- mentioned_tickers: array of ticker strings
- candidate_ticker: string or null
- research_verdict: one of [watchlist, monitor, reject]
- confidence: number from 0 to 1
- time_horizon: one of [short_term, medium_term, long_term, unclear]
- needs_human_review: boolean
- rationale: concise string tied directly to the trade/contract evidence
- risks: array of concise strings

Rules:
- If there is no direct evidence chain, use monitor or reject.
- candidate_ticker must be one of mentioned_tickers. Do not map to proxy beneficiaries or adjacent companies.
- If an allowed universe is configured and the candidate is outside it, set candidate_ticker to null.
- Use watchlist only when the trade or contract evidence supports a direct issuer-level signal and confidence is at least 0.7.
- Avoid duplicate recent candidates unless evidence is materially new.
"""


def normalize_record(source_item: str, category: str, sentiment: str, idea: dict, raw_payload: dict) -> dict:
    mentioned = [normalize_ticker(item) for item in coerce_list(idea.get("mentioned_tickers"))]
    mentioned = [item for item in mentioned if item]
    mentioned = list(dict.fromkeys(mentioned))

    candidate = normalize_ticker(idea.get("candidate_ticker"))
    if candidate and candidate not in mentioned:
        candidate = ""

    allowed_match = "N/A"
    if allowed_universe:
        if candidate and candidate in allowed_universe:
            allowed_match = "YES"
        elif candidate:
            allowed_match = "NO"
            candidate = ""

    verdict = str(idea.get("research_verdict", "reject")).strip().lower()
    if verdict not in {"watchlist", "monitor", "reject"}:
        verdict = "reject"

    try:
        confidence = max(0.0, min(1.0, float(idea.get("confidence", 0))))
    except (TypeError, ValueError):
        confidence = 0.0

    horizon = str(idea.get("time_horizon", "unclear")).strip().lower()
    if horizon not in {"short_term", "medium_term", "long_term", "unclear"}:
        horizon = "unclear"

    idea_category = str(idea.get("category", category or "Other")).strip()
    clean_category = VALID_CATEGORY_MAP.get(idea_category.lower(), "Other")
    clean_sentiment = sentiment if sentiment in {"bullish", "bearish", "neutral", "mixed"} else "neutral"
    needs_human_review = bool(idea.get("needs_human_review", True))
    if verdict == "watchlist":
        if not candidate:
            verdict = "reject"
        elif confidence < WATCHLIST_MIN_CONFIDENCE or clean_sentiment in {"bearish", "neutral", "mixed"}:
            verdict = "monitor"
            needs_human_review = True

    return {
        "Timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "Pipeline": "government_research",
        "Source": "QuiverQuant",
        "Source Item": source_item,
        "Mentioned Tickers": ", ".join(mentioned),
        "Primary Category": clean_category,
        "Sentiment": clean_sentiment,
        "Candidate Ticker": candidate,
        "Allowed Universe Match": allowed_match,
        "Research Verdict": verdict,
        "Confidence": round(confidence, 3),
        "Time Horizon": horizon,
        "Needs Human Review": "TRUE" if needs_human_review else "FALSE",
        "Rationale": str(idea.get("rationale", "")).strip(),
        "Risks": " | ".join(coerce_list(idea.get("risks"))),
        "Duplicate Group": str(raw_payload.get("duplicate_group", "govt-signals")).strip(),
        "Model": openai_model,
        "Raw JSON": json.dumps({"idea": idea, "root": raw_payload}, sort_keys=True),
    }


def run_once(write_output: bool = True, print_records: bool = False) -> list[dict]:
    openai_key = require_env("OPENAI_API_KEY", chatgpt_api_key)
    quiver_key = require_env("QUIVER_API_KEY", quiver_api_key)

    trades = get_recent_congress_trades(quiver_key)
    contracts = get_recent_contracts(quiver_key)

    openai_client = OpenAI(api_key=openai_key)
    sheet_client = get_sheet_client(google_sheets_keyfile, scope)
    workbook = sheet_client.open(investing_workbook_name)
    worksheet = get_or_create_worksheet(workbook, "GovResearch", HEADERS)

    recent_records = load_recent_records(worksheet, research_duplicate_lookback)
    recent_candidates = [normalize_ticker(r.get("Candidate Ticker")) for r in recent_records if r.get("Candidate Ticker")]

    response = openai_client.chat.completions.create(
        model=openai_model,
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": "You are a conservative market research assistant. Return valid JSON only."},
            {"role": "user", "content": build_prompt(trades, contracts, recent_candidates)},
        ],
        max_tokens=800,
    )
    payload = json.loads(response.choices[0].message.content)

    category = str(payload.get("category", "Government/Policy")).strip()
    sentiment = str(payload.get("sentiment", "neutral")).strip().lower()
    if sentiment not in {"bullish", "bearish", "neutral", "mixed"}:
        sentiment = "neutral"

    source_item = f"{trades[0].get('Date', '')[:10] if trades else 'n/a'} government snapshot"
    ideas = payload.get("ideas", []) if isinstance(payload.get("ideas"), list) else []
    if not ideas:
        ideas = [{
            "mentioned_tickers": [],
            "candidate_ticker": None,
            "research_verdict": "reject",
            "confidence": 0.0,
            "time_horizon": "unclear",
            "needs_human_review": True,
            "rationale": "No direct, differentiated research idea emerged from the current snapshot.",
            "risks": ["Weak or indirect evidence chain"],
        }]

    appended = []
    for idea in ideas[:3]:
        record = normalize_record(source_item, category, sentiment, idea, payload)
        if write_output:
            append_record(worksheet, HEADERS, record)
        appended.append(record)
        if print_records:
            print(json.dumps(record, sort_keys=True))

    if appended and parse_bool(os.getenv("RESEARCH_EMAIL_ENABLED"), default=False):
        watchlist = [r for r in appended if r["Research Verdict"] == "watchlist"]
        if watchlist:
            body = "\n".join(
                f"- {item['Candidate Ticker'] or 'No ticker'} | {item['Rationale']}"
                for item in watchlist
            )
            send_email("Government Research Watchlist", body)

    action = "Logged" if write_output else "Dry-run generated"
    print(f"{action} {len(appended)} government research records")
    return appended


def main() -> None:
    parser = argparse.ArgumentParser(description="Structured government-signal research pipeline")
    parser.add_argument("--no-write", action="store_true", help="Run classification without appending rows to Sheets")
    parser.add_argument("--print-records", action="store_true", help="Print generated records as JSON lines")
    args = parser.parse_args()
    run_once(write_output=not args.no_write, print_records=args.print_records)


if __name__ == "__main__":
    main()
