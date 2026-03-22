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
    earnings_lookback_days,
    earnings_min_abs_reaction_pct,
    earnings_min_abs_surprise_pct,
    earnings_research_enabled,
    earnings_research_universe,
    google_sheets_keyfile,
    investing_workbook_name,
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
DEFAULT_UNIVERSE = [
    "NVDA", "MSFT", "GOOGL", "META", "AMZN", "TSLA", "AMD", "AVGO", "PLTR",
    "LMT", "BA", "NOC", "XOM", "CVX", "COIN", "JPM", "UNH",
]
VERDICT_RATIONALE_SUFFIX = {
    "watchlist": "which supports watchlist review.",
    "monitor": "which supports monitoring rather than promotion.",
    "reject": "which does not support escalation.",
}


def require_env(name: str, value: str | None) -> str:
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def build_universe() -> list[str]:
    if earnings_research_universe:
        return earnings_research_universe
    if allowed_universe:
        return allowed_universe
    return DEFAULT_UNIVERSE


def nearest_trading_index(index: pd.Index, target_ts: pd.Timestamp) -> int | None:
    target_ts = target_ts.tz_localize(None) if target_ts.tzinfo else target_ts
    normalized = pd.Timestamp(target_ts.date())
    for idx, value in enumerate(index):
        current = value.tz_localize(None) if getattr(value, 'tzinfo', None) else value
        if current.normalize() >= normalized:
            return idx
    return None


def compute_signal(ticker: str, lookback_days: int) -> dict | None:
    yf_ticker = yf.Ticker(ticker)
    try:
        earnings_df = yf_ticker.get_earnings_dates(limit=4)
    except Exception:
        return None
    if earnings_df is None or earnings_df.empty:
        return None

    cutoff = datetime.now(timezone.utc) - timedelta(days=lookback_days)
    history = yf_ticker.history(period=f"{max(lookback_days + 20, 90)}d", interval="1d", auto_adjust=False)
    if history.empty or len(history) < 25:
        return None
    history = history.dropna(subset=["Close", "Volume"])
    if history.empty:
        return None

    for event_ts, row in earnings_df.iterrows():
        event_dt = event_ts.to_pydatetime()
        if event_dt.tzinfo is None:
            event_dt = event_dt.replace(tzinfo=timezone.utc)
        if event_dt < cutoff:
            continue
        trade_idx = nearest_trading_index(history.index, pd.Timestamp(event_dt))
        if trade_idx is None or trade_idx == 0 or trade_idx + 3 >= len(history):
            continue

        prev_close = float(history.iloc[trade_idx - 1]["Close"])
        event_close = float(history.iloc[trade_idx]["Close"])
        third_close = float(history.iloc[trade_idx + 3]["Close"])
        avg_volume = float(history.iloc[max(0, trade_idx - 20):trade_idx]["Volume"].mean())
        if avg_volume <= 0:
            continue

        one_day_return_pct = ((event_close / prev_close) - 1.0) * 100.0
        three_day_return_pct = ((third_close / prev_close) - 1.0) * 100.0
        volume_ratio = float(history.iloc[trade_idx]["Volume"]) / avg_volume
        surprise_pct = row.get("Surprise(%)")
        surprise_pct = float(surprise_pct) if pd.notna(surprise_pct) else 0.0

        if abs(surprise_pct) < earnings_min_abs_surprise_pct and abs(one_day_return_pct) < earnings_min_abs_reaction_pct:
            continue

        signal_type = "post_earnings_strength" if one_day_return_pct >= 0 else "post_earnings_weakness"
        return {
            "ticker": ticker,
            "signal_type": signal_type,
            "signal_label": signal_type.replace('_', ' '),
            "earnings_date": history.index[trade_idx].strftime("%Y-%m-%d"),
            "eps_estimate": None if pd.isna(row.get("EPS Estimate")) else round(float(row.get("EPS Estimate")), 2),
            "reported_eps": None if pd.isna(row.get("Reported EPS")) else round(float(row.get("Reported EPS")), 2),
            "surprise_pct": round(surprise_pct, 2),
            "one_day_return_pct": round(one_day_return_pct, 2),
            "three_day_return_pct": round(three_day_return_pct, 2),
            "volume_ratio": round(volume_ratio, 2),
        }
    return None


def build_prompt(signal: dict) -> str:
    return f"""Return a single valid JSON object and no extra text.

Task: classify this earnings reaction for a conservative human research queue.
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
- rationale: concise sentence fragment tied directly to the surprise_pct, one_day_return_pct, three_day_return_pct, and volume_ratio values
- risks: array of concise strings
- duplicate_group: concise dedupe key

Rules:
- candidate_ticker must be one of mentioned_tickers.
- The rationale must explicitly include surprise_pct, one_day_return_pct, three_day_return_pct, and volume_ratio.
- Use watchlist only for direct issuer-level earnings reactions with conservative confidence.
- Use monitor for interesting but incomplete reactions.
- Use reject for weak or ambiguous earnings signals.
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

    try:
        confidence = max(0.0, min(1.0, float(payload.get("confidence", 0))))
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
            f"{signal['ticker']} posted {signal['signal_label']} with surprise_pct {signal['surprise_pct']}%, "
            f"one_day_return_pct {signal['one_day_return_pct']}%, three_day_return_pct {signal['three_day_return_pct']}%, "
            f"and volume_ratio {signal['volume_ratio']}x, {VERDICT_RATIONALE_SUFFIX[verdict]}"
        )

    return {
        "Timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "Pipeline": "earnings_research",
        "Source": "yfinance",
        "Source Item": (
            f"{signal['ticker']} | earnings {signal['earnings_date']} | surprise {signal['surprise_pct']}% | "
            f"1d {signal['one_day_return_pct']}% | 3d {signal['three_day_return_pct']}%"
        ),
        "Mentioned Tickers": ", ".join(mentioned or [signal['ticker']]),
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
        "Duplicate Group": str(payload.get("duplicate_group", f"earnings-{signal['ticker']}-{signal['earnings_date']}"))[:80].strip(),
        "Model": openai_model,
        "Raw JSON": json.dumps({"signal": signal, "payload": payload}, sort_keys=True),
    }


def run_once(limit: int | None = None, lookback_days: int | None = None, write_output: bool = True, print_records: bool = False) -> list[dict]:
    if not earnings_research_enabled:
        print("Earnings research disabled")
        return []

    openai_key = require_env("OPENAI_API_KEY", chatgpt_api_key)
    client = OpenAI(api_key=openai_key)
    sheet_client = get_sheet_client(google_sheets_keyfile, scope)
    workbook = sheet_client.open(investing_workbook_name)
    worksheet = get_or_create_worksheet(workbook, "EarningsResearch", HEADERS)

    tickers = build_universe()
    if limit:
        tickers = tickers[:limit]

    appended = []
    for ticker in tickers:
        signal = compute_signal(ticker, lookback_days or earnings_lookback_days)
        if not signal:
            continue
        response = client.chat.completions.create(
            model=openai_model,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": "You are a conservative earnings research assistant. Return valid JSON only."},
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
    print(f"{action} {len(appended)} earnings research records")
    return appended


def main() -> None:
    parser = argparse.ArgumentParser(description="Structured earnings-reaction research pipeline")
    parser.add_argument("--limit", type=int, default=None, help="Limit the number of tickers scanned")
    parser.add_argument("--days", type=int, default=None, help="Override lookback days")
    parser.add_argument("--no-write", action="store_true", help="Run classification without appending rows to Sheets")
    parser.add_argument("--print-records", action="store_true", help="Print generated records as JSON lines")
    args = parser.parse_args()
    run_once(limit=args.limit, lookback_days=args.days, write_output=not args.no_write, print_records=args.print_records)


if __name__ == "__main__":
    main()
