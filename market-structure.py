from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone

import pandas as pd
import yfinance as yf
from openai import OpenAI

from shared.credentials import (
    allowed_universe,
    chatgpt_api_key,
    google_sheets_keyfile,
    investing_workbook_name,
    market_structure_enabled,
    market_structure_lookback_days,
    market_structure_max_abs_return_for_underreaction,
    market_structure_min_dollar_volume,
    market_structure_min_volume_ratio,
    market_structure_universe,
    openai_model,
    scope,
)
from shared.utils import append_record, coerce_list, get_or_create_worksheet, get_sheet_client, normalize_ticker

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
SIGNAL_LABELS = {
    "high_volume_underreaction": "high-volume underreaction",
    "high_volume_relative_strength": "high-volume relative strength",
    "high_volume_relative_weakness": "high-volume relative weakness",
}
VERDICT_RATIONALE_SUFFIX = {
    "watchlist": "which supports watchlist review.",
    "monitor": "which supports monitoring rather than promotion.",
    "reject": "which does not support escalation.",
}
DEFAULT_UNIVERSE = [
    "NVDA", "MSFT", "GOOGL", "META", "AMZN", "TSLA", "AMD", "AVGO", "PLTR",
    "LMT", "BA", "NOC", "XOM", "CVX", "SLB", "COIN", "JPM", "GS", "UNH", "PFE",
]


def require_env(name: str, value: str | None) -> str:
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def build_universe() -> list[str]:
    if market_structure_universe:
        return market_structure_universe
    if allowed_universe:
        return allowed_universe
    return DEFAULT_UNIVERSE


def fetch_history(ticker: str, period_days: int) -> pd.DataFrame:
    history = yf.Ticker(ticker).history(period=f"{max(period_days, 30)}d", interval="1d", auto_adjust=False)
    if history.empty:
        return history
    history = history.dropna(subset=["Close", "Volume"])
    return history


def compute_signal(ticker: str, benchmark_history: pd.DataFrame, lookback_days: int) -> dict | None:
    history = fetch_history(ticker, lookback_days + 25)
    if len(history) < 25 or benchmark_history.empty:
        return None

    recent = history.tail(25).copy()
    latest = recent.iloc[-1]
    prior_close = recent.iloc[-2]["Close"]
    avg_volume = float(recent.iloc[:-1]["Volume"].tail(20).mean())
    if avg_volume <= 0:
        return None

    volume_ratio = float(latest["Volume"]) / avg_volume
    daily_return_pct = ((float(latest["Close"]) / float(prior_close)) - 1.0) * 100.0
    dollar_volume = float(latest["Close"]) * float(latest["Volume"])

    benchmark_recent = benchmark_history.tail(25).copy()
    if len(benchmark_recent) < 2:
        return None
    benchmark_return_pct = ((float(benchmark_recent.iloc[-1]["Close"]) / float(benchmark_recent.iloc[-2]["Close"])) - 1.0) * 100.0
    relative_return_pct = daily_return_pct - benchmark_return_pct

    if volume_ratio < market_structure_min_volume_ratio or dollar_volume < market_structure_min_dollar_volume:
        return None

    if abs(daily_return_pct) <= market_structure_max_abs_return_for_underreaction:
        signal_type = "high_volume_underreaction"
    elif relative_return_pct >= 1.5 and daily_return_pct > 0:
        signal_type = "high_volume_relative_strength"
    elif relative_return_pct <= -1.5 and daily_return_pct < 0:
        signal_type = "high_volume_relative_weakness"
    else:
        return None

    return {
        "ticker": ticker,
        "signal_type": signal_type,
        "signal_label": SIGNAL_LABELS[signal_type],
        "close": round(float(latest["Close"]), 2),
        "daily_return_pct": round(daily_return_pct, 2),
        "benchmark_return_pct": round(benchmark_return_pct, 2),
        "relative_return_pct": round(relative_return_pct, 2),
        "volume_ratio": round(volume_ratio, 2),
        "dollar_volume": round(dollar_volume, 2),
        "as_of": latest.name.strftime("%Y-%m-%d"),
    }


def build_prompt(signal: dict) -> str:
    return f"""Return a single valid JSON object and no extra text.

Task: classify this market-structure anomaly for a conservative human research queue.
This is research only. Do not suggest trade size, entry, or exit.

Input JSON:
{json.dumps(signal, sort_keys=True)}

Required JSON fields:
- category: one of {VALID_CATEGORIES}
- sentiment: one of [bullish, bearish, neutral, mixed]
- mentioned_tickers: array of ticker strings
- candidate_ticker: string or null
- research_verdict: one of [watchlist, monitor, reject]
- confidence: number from 0 to 1
- time_horizon: one of [short_term, medium_term, long_term, unclear]
- needs_human_review: boolean
- rationale: concise string tied directly to the anomaly metrics
- risks: array of concise strings
- duplicate_group: concise dedupe key

Rules:
- candidate_ticker must be one of mentioned_tickers.
- The rationale must be a concise sentence fragment, not a full conclusion.
- The rationale must explicitly include the human-readable signal_label, volume_ratio, daily_return_pct, and relative_return_pct values from the input.
- Write the rationale in natural language using this pattern: "<TICKER> shows <signal_label> with volume at <volume_ratio>x normal, a <daily_return_pct>% move, and <relative_return_pct>% relative performance versus SPY"
- Do not add the final recommendation clause; that will be attached separately.
- Do not use generic phrases like "potential market mispricing" or "warrants further examination".
- Use watchlist only for direct, liquid, issuer-level anomalies with conservative confidence.
- Use monitor for interesting but incomplete tape signals.
- Use reject for weak or ambiguous anomalies.
"""


def normalize_record(signal: dict, payload: dict) -> dict:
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

    rationale_text = str(payload.get("rationale", "")).strip().rstrip('. ')
    if rationale_text:
        rationale_text = f"{rationale_text}, {VERDICT_RATIONALE_SUFFIX[verdict]}"
    else:
        rationale_text = (
            f"{signal['ticker']} shows {signal['signal_label']} with volume at {signal['volume_ratio']}x normal, "
            f"a {signal['daily_return_pct']}% move, and {signal['relative_return_pct']}% relative performance versus SPY, "
            f"{VERDICT_RATIONALE_SUFFIX[verdict]}"
        )

    source_item = (
        f"{signal['ticker']} | {signal['signal_type']} | vol {signal['volume_ratio']}x | "
        f"ret {signal['daily_return_pct']}% vs SPY {signal['benchmark_return_pct']}%"
    )

    return {
        "Timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "Pipeline": "market_structure",
        "Source": "yfinance",
        "Source Item": source_item,
        "Mentioned Tickers": ", ".join(mentioned or [signal["ticker"]]),
        "Primary Category": category,
        "Sentiment": sentiment,
        "Candidate Ticker": candidate,
        "Allowed Universe Match": allowed_match,
        "Research Verdict": verdict,
        "Confidence": round(confidence, 3),
        "Time Horizon": horizon,
        "Needs Human Review": "TRUE" if needs_human_review else "FALSE",
        "Rationale": rationale_text,
        "Risks": " | ".join(coerce_list(payload.get("risks"))),
        "Duplicate Group": str(payload.get("duplicate_group", f"market-structure-{signal['ticker']}"))[:80].strip(),
        "Model": openai_model,
        "Raw JSON": json.dumps({"signal": signal, "payload": payload}, sort_keys=True),
    }


def run_once(
    limit: int | None = None,
    lookback_days: int | None = None,
    write_output: bool = True,
    print_records: bool = False,
) -> list[dict]:
    if not market_structure_enabled:
        print("Market structure research disabled")
        return []

    openai_key = require_env("OPENAI_API_KEY", chatgpt_api_key)
    client = OpenAI(api_key=openai_key)
    sheet_client = get_sheet_client(google_sheets_keyfile, scope)
    workbook = sheet_client.open(investing_workbook_name)
    worksheet = get_or_create_worksheet(workbook, "MarketStructureResearch", HEADERS)

    benchmark_history = fetch_history("SPY", (lookback_days or market_structure_lookback_days) + 25)
    tickers = build_universe()
    if limit:
        tickers = tickers[:limit]

    appended = []
    for ticker in tickers:
        signal = compute_signal(ticker, benchmark_history, lookback_days or market_structure_lookback_days)
        if not signal:
            continue
        response = client.chat.completions.create(
            model=openai_model,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": "You are a conservative market structure research assistant. Return valid JSON only."},
                {"role": "user", "content": build_prompt(signal)},
            ],
            max_tokens=500,
        )
        payload = json.loads(response.choices[0].message.content)
        record = normalize_record(signal, payload)
        if write_output:
            append_record(worksheet, HEADERS, record)
        appended.append(record)
        if print_records:
            print(json.dumps(record, sort_keys=True))

    action = "Logged" if write_output else "Dry-run generated"
    print(f"{action} {len(appended)} market-structure research records")
    return appended


def main() -> None:
    parser = argparse.ArgumentParser(description="Structured market-structure anomaly research pipeline")
    parser.add_argument("--limit", type=int, default=None, help="Limit the number of tickers scanned")
    parser.add_argument("--days", type=int, default=None, help="Override lookback days")
    parser.add_argument("--no-write", action="store_true", help="Run classification without appending rows to Sheets")
    parser.add_argument("--print-records", action="store_true", help="Print generated records as JSON lines")
    args = parser.parse_args()
    run_once(
        limit=args.limit,
        lookback_days=args.days,
        write_output=not args.no_write,
        print_records=args.print_records,
    )


if __name__ == "__main__":
    main()
