from __future__ import annotations

import argparse
import os
from datetime import datetime, timedelta, timezone

from shared.credentials import (
    google_sheets_keyfile,
    investing_workbook_name,
    next_check_email_subject_prefix,
    performance_benchmark_ticker,
    scope,
    watchlist_next_check_days,
)
from shared.utils import get_or_create_worksheet, get_sheet_client, parse_bool, parse_timestamp, send_email

WATCHLIST_HEADERS = [
    'Ticker',
    'Theme',
    'Source',
    'Added At',
    'Reason',
    'Status',
    'Next Check',
]

PERF_HEADERS = [
    'Ticker',
    'Theme',
    'Source',
    'Added At',
    'Benchmark',
    'Approval Price',
    'Latest Price',
    'Benchmark Approval Price',
    'Benchmark Latest Price',
    'Current Return %',
    'Benchmark Current Return %',
    'Current Excess Return %',
    '1W Return %',
    'Benchmark 1W Return %',
    '1W Excess Return %',
    '1M Return %',
    'Benchmark 1M Return %',
    '1M Excess Return %',
    '3M Return %',
    'Benchmark 3M Return %',
    '3M Excess Return %',
    'Days Active',
    'Status',
    'Last Updated',
    'Reason',
]

QUEUE_HEADERS = [
    'Timestamp',
    'Review Cycle',
    'Ticker',
    'Theme',
    'Source',
    'Watchlist Status',
    'Due Date',
    'Days Active',
    'Current Excess Return %',
    '1M Excess Return %',
    '3M Excess Return %',
    'Reason',
    'Recommended Action',
    'Review Status',
    'Reviewed At',
    'Review Notes',
]


def parse_date_only(value: str | None):
    if not value:
        return None
    dt = parse_timestamp(value)
    if dt:
        return dt
    for fmt in ('%Y-%m-%d', '%Y-%m-%d %H:%M:%S'):
        try:
            parsed = datetime.strptime(value, fmt)
            return parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def recommended_action(row: dict) -> str:
    current_excess = row.get('Current Excess Return %')
    one_m_excess = row.get('1M Excess Return %')
    try:
        current_excess = float(current_excess)
    except (TypeError, ValueError):
        current_excess = None
    try:
        one_m_excess = float(one_m_excess)
    except (TypeError, ValueError):
        one_m_excess = None

    if current_excess is not None and current_excess <= -10:
        return 'review_remove'
    if one_m_excess is not None and one_m_excess <= -5:
        return 'review_remove'
    if current_excess is not None and current_excess >= 5:
        return 'keep'
    return 'review'


def build_email_body(review_cycle: str, due_rows: list[dict], benchmark: str) -> str:
    lines = [
        f'Watchlist next-check review for cycle {review_cycle} against {benchmark}.',
        '',
        'Reply with one command per line. Examples:',
        'KEEP NVDA',
        'REMOVE T',
        'SNOOZE META',
        'KEEP ALL',
        'REMOVE ALL',
        '',
        'KEEP leaves the ticker active and moves Next Check forward.',
        'SNOOZE keeps it active and pushes Next Check forward without changing the thesis.',
        'REMOVE marks it removed and clears it from active watchlist maintenance.',
        '',
        'Due items:',
    ]
    if not due_rows:
        lines.append('No watchlist names are due for review.')
        return '\n'.join(lines)

    for row in due_rows:
        lines.extend([
            '',
            f"{row['Ticker']} | {row['Theme']} | recommended {row['Recommended Action']}",
            f"Days active: {row['Days Active']} | current excess: {row['Current Excess Return %']}% | 1M excess: {row['1M Excess Return %']}% | 3M excess: {row['3M Excess Return %']}%",
            f"Reason: {row['Reason']}",
        ])
    return '\n'.join(lines)


def run_once(send_review_email: bool = True) -> list[dict]:
    sheet_client = get_sheet_client(google_sheets_keyfile, scope)
    workbook = sheet_client.open(investing_workbook_name)
    watchlist_ws = get_or_create_worksheet(workbook, 'Watchlist', WATCHLIST_HEADERS, rows=500, cols=12)
    perf_ws = get_or_create_worksheet(workbook, 'WatchlistPerformance', PERF_HEADERS, rows=500, cols=30)
    queue_ws = get_or_create_worksheet(workbook, 'WatchlistReviewQueue', QUEUE_HEADERS, rows=500, cols=20)

    watchlist_rows = watchlist_ws.get_all_records()
    perf_rows = perf_ws.get_all_records()
    perf_by_ticker = {str(row.get('Ticker', '')).strip().upper(): row for row in perf_rows if str(row.get('Ticker', '')).strip()}
    existing = queue_ws.get_all_records()

    now = datetime.now(timezone.utc)
    review_cycle = now.strftime('%Y-%m-%d')
    due = []
    existing_keys = {
        (str(row.get('Review Cycle', '')).strip(), str(row.get('Ticker', '')).strip().upper())
        for row in existing
    }

    for item in watchlist_rows:
        ticker = str(item.get('Ticker', '')).strip().upper()
        status = str(item.get('Status', '')).strip().lower() or 'active'
        if not ticker or status != 'active':
            continue
        due_date = parse_date_only(item.get('Next Check'))
        if not due_date or due_date.date() > now.date():
            continue
        perf = perf_by_ticker.get(ticker, {})
        row = {
            'Timestamp': now.strftime('%Y-%m-%d %H:%M:%S UTC'),
            'Review Cycle': review_cycle,
            'Ticker': ticker,
            'Theme': str(item.get('Theme', '')).strip(),
            'Source': str(item.get('Source', '')).strip(),
            'Watchlist Status': status,
            'Due Date': due_date.strftime('%Y-%m-%d'),
            'Days Active': perf.get('Days Active', ''),
            'Current Excess Return %': perf.get('Current Excess Return %', ''),
            '1M Excess Return %': perf.get('1M Excess Return %', ''),
            '3M Excess Return %': perf.get('3M Excess Return %', ''),
            'Reason': str(item.get('Reason', '')).strip(),
            'Recommended Action': recommended_action(perf),
            'Review Status': 'pending_review',
            'Reviewed At': '',
            'Review Notes': '',
        }
        if (review_cycle, ticker) not in existing_keys:
            queue_ws.append_row([row.get(h, '') for h in QUEUE_HEADERS], value_input_option='USER_ENTERED')
        due.append(row)

    if send_review_email and parse_bool(os.getenv('RESEARCH_EMAIL_ENABLED'), default=False):
        subject = f'{next_check_email_subject_prefix} {review_cycle}'
        body = build_email_body(review_cycle, due, performance_benchmark_ticker)
        send_email(subject, body)

    print(f'Queued {len(due)} due watchlist reviews for cycle {review_cycle}')
    return due


def main() -> None:
    parser = argparse.ArgumentParser(description='Queue and email due watchlist next-check reviews')
    parser.add_argument('--no-email', action='store_true', help='Skip sending the next-check email')
    args = parser.parse_args()
    run_once(send_review_email=not args.no_email)


if __name__ == '__main__':
    main()
