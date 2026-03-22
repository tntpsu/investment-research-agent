from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timedelta, timezone

from openai import OpenAI

from shared.credentials import (
    chatgpt_api_key,
    google_sheets_keyfile,
    investing_workbook_name,
    openai_model,
    scope,
    watchlist_email_subject_prefix,
    watchlist_promotion_lookback_days,
)
from shared.utils import (
    append_record,
    filter_recent,
    get_or_create_worksheet,
    get_sheet_client,
    load_recent_records,
    normalize_ticker,
    parse_bool,
    send_email,
)

CANDIDATE_HEADERS = [
    'Timestamp',
    'Review Cycle',
    'Candidate ID',
    'Ticker',
    'Theme',
    'Source Mix',
    'Evidence Count',
    'Confidence',
    'Time Horizon',
    'Thesis',
    'Why Now',
    'Key Risks',
    'Status',
    'Reviewer',
    'Reviewed At',
    'Review Notes',
    'Model',
    'Raw JSON',
]

SUMMARY_HEADERS = [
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

MIN_PROMOTION_CONFIDENCE = 0.7
MIN_PROMOTION_EVIDENCE = 2
MIN_THESIS_LENGTH = 20
MIN_WHY_NOW_LENGTH = 12
SHORTLIST_LIMIT = 12


def require_env(name: str, value: str | None) -> str:
    if not value:
        raise RuntimeError(f'Missing required environment variable: {name}')
    return value


def compact_research(records: list[dict], source_name: str) -> list[dict]:
    compact = []
    for record in records[-100:]:
        compact.append({
            'source': source_name,
            'item': record.get('Source Item', ''),
            'ticker': normalize_ticker(record.get('Candidate Ticker')),
            'category': record.get('Primary Category', ''),
            'sentiment': record.get('Sentiment', ''),
            'verdict': record.get('Research Verdict', ''),
            'confidence': record.get('Confidence', ''),
            'time_horizon': record.get('Time Horizon', ''),
            'rationale': record.get('Rationale', ''),
            'risks': record.get('Risks', ''),
            'duplicate_group': record.get('Duplicate Group', ''),
        })
    return compact


def build_candidate_seed(record: dict, source_name: str) -> dict | None:
    ticker = normalize_ticker(record.get('Candidate Ticker'))
    if not ticker:
        return None
    verdict = str(record.get('Research Verdict', '')).strip().lower()
    if verdict == 'reject':
        return None
    try:
        confidence = max(0.0, min(1.0, float(record.get('Confidence', 0) or 0)))
    except (TypeError, ValueError):
        confidence = 0.0
    return {
        'ticker': ticker,
        'source': source_name,
        'category': str(record.get('Primary Category', '')).strip() or 'Other',
        'sentiment': str(record.get('Sentiment', '')).strip().lower() or 'neutral',
        'verdict': verdict or 'monitor',
        'confidence': confidence,
        'time_horizon': str(record.get('Time Horizon', '')).strip().lower() or 'unclear',
        'rationale': str(record.get('Rationale', '')).strip(),
        'risks': str(record.get('Risks', '')).strip(),
        'item': str(record.get('Source Item', '')).strip(),
    }


def seed_candidates(records_by_source: dict[str, list[dict]], limit: int = SHORTLIST_LIMIT) -> list[dict]:
    aggregated: dict[str, dict] = {}
    for source_name, records in records_by_source.items():
        for record in records:
            seed = build_candidate_seed(record, source_name)
            if not seed:
                continue
            entry = aggregated.setdefault(seed['ticker'], {
                'ticker': seed['ticker'],
                'sources': set(),
                'evidence_count': 0,
                'confidence_total': 0.0,
                'best_confidence': 0.0,
                'themes': [],
                'rationales': [],
                'risks': [],
                'time_horizons': [],
                'bullish_signals': 0,
                'records': [],
            })
            entry['sources'].add(seed['source'])
            entry['evidence_count'] += 1
            entry['confidence_total'] += seed['confidence']
            entry['best_confidence'] = max(entry['best_confidence'], seed['confidence'])
            if seed['category'] and seed['category'] not in entry['themes']:
                entry['themes'].append(seed['category'])
            if seed['rationale']:
                entry['rationales'].append(seed['rationale'])
            if seed['risks']:
                entry['risks'].append(seed['risks'])
            if seed['time_horizon']:
                entry['time_horizons'].append(seed['time_horizon'])
            if seed['sentiment'] == 'bullish':
                entry['bullish_signals'] += 1
            entry['records'].append({
                'source': seed['source'],
                'item': seed['item'],
                'verdict': seed['verdict'],
                'confidence': round(seed['confidence'], 3),
            })

    shortlisted = []
    for entry in aggregated.values():
        sources = entry['sources']
        avg_confidence = entry['confidence_total'] / entry['evidence_count'] if entry['evidence_count'] else 0.0
        has_market_confirmation = {'earnings', 'market_structure'}.issubset(sources)
        has_cross_source_confirmation = len(sources) >= 2
        score = (entry['evidence_count'] * 10) + (avg_confidence * 10) + (len(sources) * 8) + entry['bullish_signals']
        if has_market_confirmation:
            score += 12
        elif has_cross_source_confirmation:
            score += 6
        dominant_theme = next((theme for theme in entry['themes'] if theme and theme != 'Other'), entry['themes'][0] if entry['themes'] else 'Other')
        shortlisted.append({
            'ticker': entry['ticker'],
            'source_mix': ', '.join(sorted(sources)),
            'evidence_count': entry['evidence_count'],
            'avg_confidence': round(avg_confidence, 3),
            'best_confidence': round(entry['best_confidence'], 3),
            'dominant_theme': dominant_theme,
            'themes': entry['themes'][:3],
            'rationales': entry['rationales'][:3],
            'risks': entry['risks'][:3],
            'time_horizons': entry['time_horizons'][:3],
            'records': entry['records'][:4],
            'has_market_confirmation': has_market_confirmation,
            'has_cross_source_confirmation': has_cross_source_confirmation,
            'score': round(score, 3),
        })

    shortlisted.sort(key=lambda item: (item['score'], item['best_confidence'], item['evidence_count']), reverse=True)
    return shortlisted[:limit]


def build_prompt(news_records: list[dict], gov_records: list[dict], market_structure_records: list[dict], earnings_records: list[dict], weekly_summary: dict, lookback_days: int) -> str:
    shortlisted = seed_candidates({
        'news': news_records,
        'government': gov_records,
        'market_structure': market_structure_records,
        'earnings': earnings_records,
    })
    payload = {
        'window_days': lookback_days,
        'weekly_summary': weekly_summary,
        'candidate_shortlist': shortlisted,
        'news_records': compact_research(news_records, 'news'),
        'gov_records': compact_research(gov_records, 'government'),
        'market_structure_records': compact_research(market_structure_records, 'market_structure'),
        'earnings_records': compact_research(earnings_records, 'earnings'),
    }
    return f"""Return a single valid JSON object and no extra text.

Task: propose a conservative weekly watchlist review packet from structured research data.
This is not a trading system. Do not suggest trade sizes, entries, exits, or urgency language.

Input JSON:
{json.dumps(payload, sort_keys=True)}

Required JSON fields:
- email_intro: short paragraph
- candidates: array of up to 6 objects

Each candidate object must contain:
- ticker: ticker string
- theme: short string; default to the ticker's dominant_theme from candidate_shortlist unless there is a strong reason to choose a better specific theme
- source_mix: short string describing whether support came from news, government, market_structure, earnings, or a combination
- evidence_count: integer
- confidence: number from 0 to 1
- time_horizon: one of [short_term, medium_term, long_term, unclear]
- thesis: concise reason this belongs on a watchlist
- why_now: concise reason this is timely
- key_risks: array of up to 4 concise strings

Rules:
- Prefer repeated, direct, economically-linked signals.
- Start from candidate_shortlist first; do not ignore strong shortlisted names without a specific reason.
- Prefer cross-source confirmation over single-source strength.
- Treat earnings + market_structure confirmation as especially strong when both point to the same ticker.
- Exclude weak, noisy, indirect, theme-only, or duplicate ideas.
- Do not promote a ticker unless the support reflects direct issuer-level evidence, not broad sector enthusiasm.
- Include a candidate only when there are at least 2 supporting records and confidence is at least 0.7.
- The watchlist is for names to monitor further, not names to buy.
- Confidence must reflect uncertainty conservatively.
"""


def parse_source_mix(source_mix: str) -> set[str]:
    text = source_mix.lower()
    sources = set()
    if 'news' in text:
        sources.add('news')
    if 'government' in text:
        sources.add('government')
    if 'market_structure' in text or 'market structure' in text:
        sources.add('market_structure')
    if 'earnings' in text:
        sources.add('earnings')
    if 'both' in text and not sources:
        sources.update({'news', 'government'})
    return sources



def candidate_passes_guardrails(candidate: dict) -> bool:
    source_mix = str(candidate.get('source_mix', '')).strip().lower()
    sources = parse_source_mix(source_mix)
    if not candidate.get('ticker'):
        return False
    if candidate.get('evidence_count', 0) < MIN_PROMOTION_EVIDENCE:
        return False
    if candidate.get('confidence', 0.0) < MIN_PROMOTION_CONFIDENCE:
        return False
    if len(candidate.get('thesis', '').strip()) < MIN_THESIS_LENGTH:
        return False
    if len(candidate.get('why_now', '').strip()) < MIN_WHY_NOW_LENGTH:
        return False
    if source_mix in {'', 'unknown', 'unclear'}:
        return False
    if not sources:
        return False

    has_market_confirmation = {'earnings', 'market_structure'}.issubset(sources)
    has_cross_source_confirmation = len(sources) >= 2
    if has_market_confirmation:
        return True
    if has_cross_source_confirmation:
        return candidate.get('evidence_count', 0) >= 2
    return candidate.get('evidence_count', 0) >= 3 and candidate.get('confidence', 0.0) >= 0.8


def build_email_body(review_cycle: str, candidates: list[dict], intro: str) -> str:
    lines = [
        f'Weekly watchlist review for cycle {review_cycle}.',
        '',
        intro or 'Review the proposed watchlist candidates below.',
        '',
        'Reply with one command per line. Examples:',
        'APPROVE NVDA',
        'REJECT T',
        'APPROVE ALL',
        'REJECT ALL',
        '',
        'Be selective. Approval means the ticker should move onto the watchlist for follow-up research, not that it should be bought.',
        '',
        'Candidates:',
    ]
    if not candidates:
        lines.append('No candidates passed the weekly promotion screen.')
        return '\n'.join(lines)

    for candidate in candidates:
        risks = candidate.get('key_risks', [])
        risk_text = '; '.join(risks) if risks else 'No explicit risks provided'
        lines.extend([
            '',
            f"{candidate['ticker']} | {candidate['theme']} | confidence {candidate['confidence']}",
            f"Why this name: {candidate['thesis']}",
            f"Why now: {candidate['why_now']}",
            f"Evidence: {candidate['evidence_count']} supporting records across {candidate['source_mix']}",
            f"Risks: {risk_text}",
        ])
    return '\n'.join(lines)


def run_once(days: int | None = None, send_review_email: bool = True) -> list[dict]:
    openai_key = require_env('OPENAI_API_KEY', chatgpt_api_key)
    lookback_days = days or watchlist_promotion_lookback_days

    client = OpenAI(api_key=openai_key)
    sheet_client = get_sheet_client(google_sheets_keyfile, scope)
    workbook = sheet_client.open(investing_workbook_name)

    news_ws = get_or_create_worksheet(workbook, 'NewsResearch', [])
    gov_ws = get_or_create_worksheet(workbook, 'GovResearch', [])
    market_structure_ws = get_or_create_worksheet(workbook, 'MarketStructureResearch', [])
    earnings_ws = get_or_create_worksheet(workbook, 'EarningsResearch', [])
    summary_ws = get_or_create_worksheet(workbook, 'WeeklySummary', SUMMARY_HEADERS)
    candidates_ws = get_or_create_worksheet(workbook, 'WatchlistCandidates', CANDIDATE_HEADERS, rows=500, cols=24)

    news_records = filter_recent(load_recent_records(news_ws, 500), lookback_days)
    gov_records = filter_recent(load_recent_records(gov_ws, 500), lookback_days)
    market_structure_records = filter_recent(load_recent_records(market_structure_ws, 500), lookback_days)
    earnings_records = filter_recent(load_recent_records(earnings_ws, 500), lookback_days)
    weekly_summaries = load_recent_records(summary_ws, 20)
    latest_summary = weekly_summaries[-1] if weekly_summaries else {}

    now = datetime.now(timezone.utc)
    review_cycle = now.strftime('%Y-%m-%d')

    if not news_records and not gov_records and not market_structure_records and not earnings_records:
        candidates = []
        intro = 'No recent research records were available for promotion this week.'
    else:
        response = client.chat.completions.create(
            model=openai_model,
            response_format={'type': 'json_object'},
            messages=[
                {'role': 'system', 'content': 'You are a conservative market research assistant. Return valid JSON only.'},
                {'role': 'user', 'content': build_prompt(news_records, gov_records, market_structure_records, earnings_records, latest_summary, lookback_days)},
            ],
            max_tokens=1400,
        )
        payload = json.loads(response.choices[0].message.content)
        intro = str(payload.get('email_intro', '')).strip()
        raw_candidates = payload.get('candidates', []) if isinstance(payload.get('candidates'), list) else []
        candidates = []
        for index, item in enumerate(raw_candidates[:6], start=1):
            ticker = normalize_ticker(item.get('ticker'))
            if not ticker:
                continue
            confidence = item.get('confidence', 0)
            try:
                confidence = round(max(0.0, min(1.0, float(confidence))), 3)
            except (TypeError, ValueError):
                confidence = 0.0
            horizon = str(item.get('time_horizon', 'unclear')).strip().lower()
            if horizon not in {'short_term', 'medium_term', 'long_term', 'unclear'}:
                horizon = 'unclear'
            shortlist = seed_candidates({
                'news': news_records,
                'government': gov_records,
                'market_structure': market_structure_records,
                'earnings': earnings_records,
            })
            shortlist_map = {entry['ticker']: entry for entry in shortlist}
            raw_theme = str(item.get('theme', 'Unspecified')).strip() or 'Unspecified'
            dominant_theme = shortlist_map.get(ticker, {}).get('dominant_theme', 'Other')
            theme = raw_theme
            if not theme or theme in {'Unspecified', 'Other'}:
                theme = dominant_theme or 'Other'
            candidate = {
                'ticker': ticker,
                'theme': theme,
                'source_mix': str(item.get('source_mix', 'unknown')).strip() or 'unknown',
                'evidence_count': int(item.get('evidence_count', 0) or 0),
                'confidence': confidence,
                'time_horizon': horizon,
                'thesis': str(item.get('thesis', '')).strip(),
                'why_now': str(item.get('why_now', '')).strip(),
                'key_risks': [str(risk).strip() for risk in item.get('key_risks', []) if str(risk).strip()][:4],
                'candidate_id': f'{review_cycle}-{index:02d}-{ticker}',
                'raw_json': json.dumps(item, sort_keys=True),
            }
            if not candidate_passes_guardrails(candidate):
                continue
            candidates.append(candidate)

    existing = load_recent_records(candidates_ws, 500)
    existing_ids = {str(row.get('Candidate ID', '')).strip() for row in existing}
    appended = []
    for candidate in candidates:
        if candidate['candidate_id'] in existing_ids:
            continue
        record = {
            'Timestamp': now.strftime('%Y-%m-%d %H:%M:%S UTC'),
            'Review Cycle': review_cycle,
            'Candidate ID': candidate['candidate_id'],
            'Ticker': candidate['ticker'],
            'Theme': candidate['theme'],
            'Source Mix': candidate['source_mix'],
            'Evidence Count': candidate['evidence_count'],
            'Confidence': candidate['confidence'],
            'Time Horizon': candidate['time_horizon'],
            'Thesis': candidate['thesis'],
            'Why Now': candidate['why_now'],
            'Key Risks': ' | '.join(candidate['key_risks']),
            'Status': 'pending_review',
            'Reviewer': '',
            'Reviewed At': '',
            'Review Notes': '',
            'Model': openai_model,
            'Raw JSON': candidate['raw_json'],
        }
        append_record(candidates_ws, CANDIDATE_HEADERS, record)
        appended.append(record)

    if send_review_email and parse_bool(os.getenv('RESEARCH_EMAIL_ENABLED'), default=False):
        subject = f'{watchlist_email_subject_prefix} {review_cycle}'
        body = build_email_body(review_cycle, candidates, intro)
        send_email(subject, body)

    print(f'Generated {len(appended)} watchlist candidates for cycle {review_cycle}')
    return appended


def main() -> None:
    parser = argparse.ArgumentParser(description='Generate weekly watchlist candidate review packet')
    parser.add_argument('--days', type=int, default=None, help='Override lookback days')
    parser.add_argument('--no-email', action='store_true', help='Skip sending the review email')
    args = parser.parse_args()
    run_once(days=args.days, send_review_email=not args.no_email)


if __name__ == '__main__':
    main()
