from __future__ import annotations

import argparse
import json
import re
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timezone

import gspread
from openai import OpenAI

from shared.credentials import (
    chatgpt_api_key,
    google_sheets_keyfile,
    investing_workbook_name,
    openai_model,
    scope,
)
from shared.utils import get_or_create_worksheet, get_sheet_client

HEADERS = [
    'Timestamp',
    'Row Count',
    'Raw Distinct Tickers',
    'Clean Distinct Tickers',
    'Invalid Ticker Rows',
    'Raw Top Categories',
    'Clean Top Categories',
    'Top Themes',
    'Top Tickers',
    'Action Breakdown',
    'Sentiment Breakdown',
    'Outcome Breakdown',
    'Average % Change',
    'Median % Change',
    'Bearish Buy Count',
    'Bullish Sell Count',
    'Top Categories By Avg % Change',
    'Top Themes By Avg % Change',
    'Top Tickers By Avg % Change',
    'AI Summary',
    'AI Lessons',
    'AI False Positive Patterns',
    'AI Promising Patterns',
    'Model',
    'Raw JSON',
]

INVALID_TICKERS = {
    '', 'UNKNOWN', 'IGNORE', 'WATCH', 'BUY', 'SELL', 'HOLD', 'N/A', 'NA', 'NONE', 'NULL', '...', '.', '-'
}
CATEGORY_MAP = {
    'ai': 'AI',
    'pharma': 'Pharma',
    'crypto': 'Crypto',
    'energy': 'Energy',
    'defense': 'Defense',
    'technology': 'Technology',
    'financials': 'Financials',
    'semis': 'Semis',
    'semiconductors': 'Semis',
    'insider signals': 'Insider Signals',
    'other': 'Other',
}

THEME_KEYWORDS = {
    'Technology': ['software', 'cloud', 'saas', 'enterprise software', 'microsoft', 'google', 'meta', 'amazon'],
    'Financials': ['bank', 'banking', 'lender', 'credit', 'payments', 'visa', 'mastercard', 'jpmorgan', 'goldman', 'morgan stanley'],
    'AI': ['ai', 'artificial intelligence', 'openai', 'chatgpt', 'model', 'llm', 'scale ai'],
    'Semis': ['semiconductor', 'chip', 'chips', 'foundry', 'fab', 'nvidia', 'intel', 'tsmc', 'broadcom', 'amd'],
    'Crypto': ['crypto', 'bitcoin', 'btc', 'ethereum', 'eth', 'stablecoin', 'coinbase', 'token'],
    'Defense': ['defense', 'military', 'pentagon', 'missile', 'weapon', 'war', 'lockheed', 'raytheon'],
    'Energy': ['oil', 'gas', 'energy', 'petroleum', 'refinery', 'exxon', 'chevron', 'opep'],
    'Rates/Bonds': ['treasury', 'bond', 'yield', 'fed', 'interest rate', 'rates', 'fixed income'],
    'Healthcare': ['pharma', 'drug', 'biotech', 'vaccine', 'hospital', 'medicare', 'healthcare', 'pfizer'],
    'Consumer': ['consumer', 'retail', 'grocery', 'walmart', 'costco', 'amazon', 'target', 'kroger'],
    'Regulation/Policy': ['regulation', 'senate', 'house', 'supreme court', 'law', 'policy', 'administration', 'bill'],
    'Industrial': ['industrial', 'manufacturing', 'factory', 'boeing', 'aircraft', 'steel', 'materials'],
}


def require_env(name: str, value: str | None) -> str:
    if not value:
        raise RuntimeError(f'Missing required environment variable: {name}')
    return value


def normalize_ticker(value: str | None) -> str:
    if not value:
        return ''
    ticker = str(value).split('(')[0].strip().upper()
    ticker = re.sub(r'[^A-Z0-9.-]', '', ticker)
    return ticker


def clean_ticker(value: str | None) -> str:
    ticker = normalize_ticker(value)
    if ticker in INVALID_TICKERS:
        return ''
    if len(ticker) > 6 and '.' not in ticker and '-' not in ticker:
        return ''
    if not re.fullmatch(r'[A-Z0-9.-]{1,6}', ticker):
        return ''
    return ticker


def clean_category(value: str | None) -> str:
    if not value:
        return 'Unknown'
    text = str(value).strip()
    lowered = text.lower()
    if lowered in CATEGORY_MAP:
        return CATEGORY_MAP[lowered]
    if len(text) > 50 or ' - ' in text or lowered.endswith('.com') or lowered.endswith('.org') or lowered.endswith('.net'):
        return 'Headline/Misfiled'
    if text.istitle() and len(text.split()) <= 3:
        return text
    if re.search(r'[!?]', text):
        return 'Headline/Misfiled'
    return text[:40]


def extract_themes(headline: str | None, why: str | None) -> list[str]:
    blob = f"{headline or ''} {why or ''}".lower()
    themes = []
    for theme, keywords in THEME_KEYWORDS.items():
        if any(keyword in blob for keyword in keywords):
            themes.append(theme)
    if not themes:
        themes.append('General/Other')
    return themes


def parse_pct(value) -> float | None:
    if value is None:
        return None
    text = str(value).strip().replace('%', '').replace(',', '')
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def compact_counter(counter: Counter, limit: int = 10) -> list[dict]:
    return [{'label': key, 'count': count} for key, count in counter.most_common(limit)]


def compact_avg(mapping: dict[str, list[float]], limit: int = 10, min_count: int = 5) -> list[dict]:
    scored = []
    for label, values in mapping.items():
        clean = [value for value in values if value is not None]
        if len(clean) < min_count:
            continue
        scored.append({
            'label': label,
            'count': len(clean),
            'avg_pct_change': round(sum(clean) / len(clean), 2),
            'median_pct_change': round(statistics.median(clean), 2),
        })
    scored.sort(key=lambda item: item['avg_pct_change'], reverse=True)
    return scored[:limit]


def build_payload(rows: list[dict]) -> dict:
    raw_categories = Counter()
    clean_categories = Counter()
    raw_tickers = Counter()
    clean_tickers = Counter()
    themes = Counter()
    actions = Counter()
    sentiments = Counter()
    outcomes = Counter()
    pct_changes = []
    bearish_buy_count = 0
    bullish_sell_count = 0
    category_perf = defaultdict(list)
    ticker_perf = defaultdict(list)
    theme_perf = defaultdict(list)
    invalid_ticker_rows = 0

    for row in rows:
        raw_category = str(row.get('Category', '')).strip() or 'Unknown'
        clean_category = clean_category = clean_category_fn(raw_category)
        raw_ticker = normalize_ticker(row.get('Ticker')) or 'UNKNOWN'
        clean_ticker_value = clean_ticker(row.get('Ticker'))
        row_themes = extract_themes(row.get('Headline'), row.get('Why'))
        action = str(row.get('Suggested Action', '')).strip().lower() or 'unknown'
        sentiment = str(row.get('Sentiment', '')).strip().lower() or 'unknown'
        outcome = str(row.get('Status (Win/Loss/Neutral)', '')).strip().lower() or 'unknown'
        pct_change = parse_pct(row.get('% Change'))

        raw_categories[raw_category] += 1
        clean_categories[clean_category] += 1
        raw_tickers[raw_ticker] += 1
        if clean_ticker_value:
            clean_tickers[clean_ticker_value] += 1
        else:
            invalid_ticker_rows += 1
        for theme in row_themes:
            themes[theme] += 1
        actions[action] += 1
        sentiments[sentiment] += 1
        outcomes[outcome] += 1
        if pct_change is not None:
            pct_changes.append(pct_change)
            category_perf[clean_category].append(pct_change)
            for theme in row_themes:
                theme_perf[theme].append(pct_change)
            if clean_ticker_value:
                ticker_perf[clean_ticker_value].append(pct_change)
        if sentiment == 'bearish' and action == 'buy':
            bearish_buy_count += 1
        if sentiment == 'bullish' and action == 'sell':
            bullish_sell_count += 1

    avg_pct = round(sum(pct_changes) / len(pct_changes), 2) if pct_changes else ''
    median_pct = round(statistics.median(pct_changes), 2) if pct_changes else ''

    return {
        'row_count': len(rows),
        'raw_distinct_tickers': len([ticker for ticker in raw_tickers if ticker and ticker != 'UNKNOWN']),
        'clean_distinct_tickers': len(clean_tickers),
        'invalid_ticker_rows': invalid_ticker_rows,
        'raw_top_categories': compact_counter(raw_categories),
        'clean_top_categories': compact_counter(clean_categories),
        'top_themes': compact_counter(themes),
        'top_tickers': compact_counter(clean_tickers),
        'action_breakdown': compact_counter(actions),
        'sentiment_breakdown': compact_counter(sentiments),
        'outcome_breakdown': compact_counter(outcomes),
        'average_pct_change': avg_pct,
        'median_pct_change': median_pct,
        'bearish_buy_count': bearish_buy_count,
        'bullish_sell_count': bullish_sell_count,
        'top_categories_by_avg_pct_change': compact_avg(category_perf),
        'top_themes_by_avg_pct_change': compact_avg(theme_perf),
        'top_tickers_by_avg_pct_change': compact_avg(ticker_perf),
    }


def clean_category_fn(value: str | None) -> str:
    return clean_category(value)


def build_prompt(payload: dict) -> str:
    return f"""Return a single valid JSON object and no extra text.

Task: analyze a cleaned retrospective summary of a legacy archive of AI-generated investment ideas.
This is retrospective research. Do not claim this proves tradable edge.

Input JSON:
{json.dumps(payload, sort_keys=True)}

Required JSON fields:
- summary: concise paragraph
- lessons: array of up to 5 strings
- false_positive_patterns: array of up to 5 strings
- promising_patterns: array of up to 5 strings

Use the cleaned theme and ticker metrics as primary evidence.

Rules:
- Focus on what can inform the new research pipeline.
- Prefer cleaned metrics over raw noisy counts.
- Call out mapping or categorization failures explicitly.
- Be conservative about claims of predictive power.
"""


def load_legacy_rows(workbook) -> list[dict]:
    try:
        legacy_ws = workbook.worksheet('LegacySignals')
    except gspread.WorksheetNotFound as exc:
        raise RuntimeError('LegacySignals worksheet is required and was not found') from exc

    rows = legacy_ws.get_all_records()
    nonempty_rows = [row for row in rows if any(str(value).strip() for value in row.values() if value is not None)]
    if not nonempty_rows:
        raise RuntimeError('LegacySignals worksheet has no data rows to analyze')
    return nonempty_rows


def run_once() -> dict:
    openai_key = require_env('OPENAI_API_KEY', chatgpt_api_key)
    client = OpenAI(api_key=openai_key)
    sheet_client = get_sheet_client(google_sheets_keyfile, scope)
    workbook = sheet_client.open(investing_workbook_name)

    analysis_ws = get_or_create_worksheet(workbook, 'LegacyAnalysis', HEADERS, rows=500, cols=28)
    rows = load_legacy_rows(workbook)
    payload = build_payload(rows)

    response = client.chat.completions.create(
        model=openai_model,
        response_format={'type': 'json_object'},
        messages=[
            {'role': 'system', 'content': 'You are a conservative investment research retrospectives assistant. Return valid JSON only.'},
            {'role': 'user', 'content': build_prompt(payload)},
        ],
        max_tokens=900,
    )
    ai_payload = json.loads(response.choices[0].message.content)

    row = {
        'Timestamp': datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC'),
        'Row Count': payload['row_count'],
        'Raw Distinct Tickers': payload['raw_distinct_tickers'],
        'Clean Distinct Tickers': payload['clean_distinct_tickers'],
        'Invalid Ticker Rows': payload['invalid_ticker_rows'],
        'Raw Top Categories': json.dumps(payload['raw_top_categories']),
        'Clean Top Categories': json.dumps(payload['clean_top_categories']),
        'Top Themes': json.dumps(payload['top_themes']),
        'Top Tickers': json.dumps(payload['top_tickers']),
        'Action Breakdown': json.dumps(payload['action_breakdown']),
        'Sentiment Breakdown': json.dumps(payload['sentiment_breakdown']),
        'Outcome Breakdown': json.dumps(payload['outcome_breakdown']),
        'Average % Change': payload['average_pct_change'],
        'Median % Change': payload['median_pct_change'],
        'Bearish Buy Count': payload['bearish_buy_count'],
        'Bullish Sell Count': payload['bullish_sell_count'],
        'Top Categories By Avg % Change': json.dumps(payload['top_categories_by_avg_pct_change']),
        'Top Themes By Avg % Change': json.dumps(payload['top_themes_by_avg_pct_change']),
        'Top Tickers By Avg % Change': json.dumps(payload['top_tickers_by_avg_pct_change']),
        'AI Summary': ai_payload.get('summary', ''),
        'AI Lessons': ' | '.join(ai_payload.get('lessons', [])),
        'AI False Positive Patterns': ' | '.join(ai_payload.get('false_positive_patterns', [])),
        'AI Promising Patterns': ' | '.join(ai_payload.get('promising_patterns', [])),
        'Model': openai_model,
        'Raw JSON': json.dumps({'deterministic': payload, 'ai': ai_payload}, sort_keys=True),
    }
    analysis_ws.append_row([row.get(header, '') for header in HEADERS], value_input_option='USER_ENTERED')
    print(row)
    return row


def main() -> None:
    parser = argparse.ArgumentParser(description='Analyze legacy signal archive with cleaning layer and write retrospective summary')
    parser.parse_args()
    run_once()


if __name__ == '__main__':
    main()
