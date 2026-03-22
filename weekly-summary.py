from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone

from openai import OpenAI

from shared.credentials import (
    chatgpt_api_key,
    google_sheets_keyfile,
    investing_workbook_name,
    openai_model,
    scope,
    weekly_summary_lookback_days,
)
from shared.utils import get_or_create_worksheet, get_sheet_client, load_recent_records

HEADERS = [
    'Timestamp',
    'Week Start',
    'Week End',
    'News Rows',
    'Gov Rows',
    'Market Structure Rows',
    'Earnings Rows',
    'Top Themes',
    'Top Tickers',
    'Watchlist Candidates',
    'Review Priorities',
    'Summary',
    'Model',
    'Raw JSON',
]


def require_env(name: str, value: str | None) -> str:
    if not value:
        raise RuntimeError(f'Missing required environment variable: {name}')
    return value


def parse_timestamp(value: str | None):
    if not value:
        return None
    for fmt in ('%Y-%m-%d %H:%M:%S UTC', '%Y-%m-%d %H:%M:%S'):
        try:
            dt = datetime.strptime(value, fmt)
            return dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def filter_recent(records: list[dict], days: int) -> list[dict]:
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    filtered = []
    for record in records:
        dt = parse_timestamp(record.get('Timestamp'))
        if dt and dt >= cutoff:
            filtered.append(record)
    return filtered


def compact_records(records: list[dict], source_name: str) -> list[dict]:
    compact = []
    for record in records[-75:]:
        compact.append({
            'source': source_name,
            'item': record.get('Source Item', ''),
            'ticker': record.get('Candidate Ticker', ''),
            'category': record.get('Primary Category', ''),
            'sentiment': record.get('Sentiment', ''),
            'verdict': record.get('Research Verdict', ''),
            'confidence': record.get('Confidence', ''),
            'rationale': record.get('Rationale', ''),
        })
    return compact


def build_prompt(news_records: list[dict], gov_records: list[dict], market_structure_records: list[dict], earnings_records: list[dict], days: int) -> str:
    payload = {
        'window_days': days,
        'news_records': compact_records(news_records, 'news'),
        'gov_records': compact_records(gov_records, 'government'),
        'market_structure_records': compact_records(market_structure_records, 'market_structure'),
        'earnings_records': compact_records(earnings_records, 'earnings'),
    }
    return f"""Return a single valid JSON object and no extra text.

Task: summarize the last {days} days of structured market research into a weekly watchlist briefing.
This is research only. Do not provide trade sizing or execution instructions.

Input data JSON:
{json.dumps(payload, sort_keys=True)}

Required JSON fields:
- summary: concise paragraph
- top_themes: array of up to 5 strings
- top_tickers: array of up to 8 ticker strings
- watchlist_candidates: array of up to 5 objects with keys ticker, theme, rationale, confidence
- review_priorities: array of up to 5 strings

Rules:
- Prefer names with repeated independent support across sources or repeated signals over time.
- Exclude weak, indirect, or duplicate ideas.
- Keep confidence between 0 and 1.
"""


def run_once(days: int | None = None) -> dict:
    openai_key = require_env('OPENAI_API_KEY', chatgpt_api_key)
    lookback_days = days or weekly_summary_lookback_days

    client = OpenAI(api_key=openai_key)
    sheet_client = get_sheet_client(google_sheets_keyfile, scope)
    workbook = sheet_client.open(investing_workbook_name)

    news_ws = get_or_create_worksheet(workbook, 'NewsResearch', [])
    gov_ws = get_or_create_worksheet(workbook, 'GovResearch', [])
    market_structure_ws = get_or_create_worksheet(workbook, 'MarketStructureResearch', [])
    earnings_ws = get_or_create_worksheet(workbook, 'EarningsResearch', [])
    summary_ws = get_or_create_worksheet(workbook, 'WeeklySummary', HEADERS)

    news_records = filter_recent(load_recent_records(news_ws, 500), lookback_days)
    gov_records = filter_recent(load_recent_records(gov_ws, 500), lookback_days)
    market_structure_records = filter_recent(load_recent_records(market_structure_ws, 500), lookback_days)
    earnings_records = filter_recent(load_recent_records(earnings_ws, 500), lookback_days)

    if not news_records and not gov_records and not market_structure_records and not earnings_records:
        payload = {
            'summary': 'No research records were logged in the selected lookback window.',
            'top_themes': [],
            'top_tickers': [],
            'watchlist_candidates': [],
            'review_priorities': ['Check cron runs and source APIs'],
        }
    else:
        response = client.chat.completions.create(
            model=openai_model,
            response_format={'type': 'json_object'},
            messages=[
                {'role': 'system', 'content': 'You are a conservative market research assistant. Return valid JSON only.'},
                {'role': 'user', 'content': build_prompt(news_records, gov_records, market_structure_records, earnings_records, lookback_days)},
            ],
            max_tokens=900,
        )
        payload = json.loads(response.choices[0].message.content)

    now = datetime.now(timezone.utc)
    week_start = (now - timedelta(days=lookback_days)).strftime('%Y-%m-%d')
    week_end = now.strftime('%Y-%m-%d')
    row = {
        'Timestamp': now.strftime('%Y-%m-%d %H:%M:%S UTC'),
        'Week Start': week_start,
        'Week End': week_end,
        'News Rows': len(news_records),
        'Gov Rows': len(gov_records),
        'Market Structure Rows': len(market_structure_records),
        'Earnings Rows': len(earnings_records),
        'Top Themes': ' | '.join(payload.get('top_themes', [])),
        'Top Tickers': ', '.join(payload.get('top_tickers', [])),
        'Watchlist Candidates': ' | '.join(
            f"{item.get('ticker', '')}: {item.get('theme', '')} ({item.get('confidence', '')})"
            for item in payload.get('watchlist_candidates', [])
        ),
        'Review Priorities': ' | '.join(payload.get('review_priorities', [])),
        'Summary': payload.get('summary', ''),
        'Model': openai_model,
        'Raw JSON': json.dumps(payload, sort_keys=True),
    }
    summary_ws.append_row([row.get(header, '') for header in HEADERS], value_input_option='USER_ENTERED')
    print(row)
    return row


def main() -> None:
    parser = argparse.ArgumentParser(description='Generate weekly watchlist summary from research tabs')
    parser.add_argument('--days', type=int, default=None, help='Override lookback days')
    args = parser.parse_args()
    run_once(args.days)


if __name__ == '__main__':
    main()
