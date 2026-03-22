from __future__ import annotations

import argparse
import math
import os
from datetime import datetime, timedelta, timezone

import pandas as pd
import yfinance as yf

from shared.credentials import (
    google_sheets_keyfile,
    investing_workbook_name,
    performance_benchmark_ticker,
    performance_email_subject_prefix,
    scope,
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


def format_pct(value):
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return ''
    return round(float(value) * 100.0, 2)


def clean_price(value):
    if value is None or pd.isna(value):
        return None
    return round(float(value), 4)


def parse_added_at(value: str | None):
    dt = parse_timestamp(value)
    if dt:
        return dt
    if not value:
        return None
    for fmt in ('%Y-%m-%d', '%Y-%m-%d %H:%M:%S'):
        try:
            parsed = datetime.strptime(value, fmt)
            return parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def fetch_history(ticker: str, start: datetime):
    data = yf.download(ticker, start=start.strftime('%Y-%m-%d'), progress=False, auto_adjust=False)
    if data is None or data.empty:
        return pd.DataFrame()
    if isinstance(data.columns, pd.MultiIndex):
        data.columns = data.columns.get_level_values(0)
    data.index = pd.to_datetime(data.index).tz_localize(None)
    return data.sort_index()


def first_close_on_or_after(data: pd.DataFrame, target_date: datetime):
    if data.empty or 'Close' not in data:
        return None
    series = data['Close']
    target = pd.Timestamp(target_date.date())
    series = series[series.index >= target]
    if series.empty:
        return None
    return clean_price(series.iloc[0])


def latest_close(data: pd.DataFrame):
    if data.empty or 'Close' not in data:
        return None
    return clean_price(data['Close'].iloc[-1])


def return_for_horizon(data: pd.DataFrame, start_price: float | None, added_at: datetime, days: int):
    if start_price is None or data.empty:
        return None
    target = added_at + timedelta(days=days)
    if datetime.now(timezone.utc) < target:
        return None
    end_price = first_close_on_or_after(data, target)
    if end_price is None or start_price == 0:
        return None
    return (end_price / start_price) - 1.0


def current_return(start_price: float | None, latest_price: float | None):
    if start_price is None or latest_price is None or start_price == 0:
        return None
    return (latest_price / start_price) - 1.0


def build_email_body(rows: list[dict], benchmark: str, latest_eval: dict | None = None) -> str:
    lines = [
        f'Weekly watchlist performance update against {benchmark}.',
        '',
    ]
    if latest_eval:
        lines.extend([
            f"Paper trades: {latest_eval.get('Summary', '')}",
            '',
        ])
    if not rows:
        lines.append('No watchlist rows are currently active.')
        return '\n'.join(lines)

    ranked = sorted(
        rows,
        key=lambda row: (row.get('Current Excess Return %') if row.get('Current Excess Return %') != '' else -10_000),
        reverse=True,
    )
    for row in ranked[:10]:
        lines.extend([
            f"{row['Ticker']} | current excess {row['Current Excess Return %']}% | current return {row['Current Return %']}%",
            f"Theme: {row['Theme']} | days active: {row['Days Active']} | source: {row['Source']}",
            f"1W excess: {row['1W Excess Return %']}% | 1M excess: {row['1M Excess Return %']}% | 3M excess: {row['3M Excess Return %']}%",
            '',
        ])
    return '\n'.join(lines).strip()


def build_row(watch_item: dict, ticker_data: pd.DataFrame, bench_data: pd.DataFrame, benchmark: str, now: datetime):
    ticker = str(watch_item.get('Ticker', '')).strip().upper()
    added_at = parse_added_at(watch_item.get('Added At'))
    if not ticker or not added_at:
        return None

    approval_price = first_close_on_or_after(ticker_data, added_at)
    latest_price = latest_close(ticker_data)
    bench_approval = first_close_on_or_after(bench_data, added_at)
    bench_latest = latest_close(bench_data)

    curr = current_return(approval_price, latest_price)
    bench_curr = current_return(bench_approval, bench_latest)
    one_w = return_for_horizon(ticker_data, approval_price, added_at, 7)
    bench_one_w = return_for_horizon(bench_data, bench_approval, added_at, 7)
    one_m = return_for_horizon(ticker_data, approval_price, added_at, 30)
    bench_one_m = return_for_horizon(bench_data, bench_approval, added_at, 30)
    three_m = return_for_horizon(ticker_data, approval_price, added_at, 90)
    bench_three_m = return_for_horizon(bench_data, bench_approval, added_at, 90)

    def excess(a, b):
        if a is None or b is None:
            return None
        return a - b

    return {
        'Ticker': ticker,
        'Theme': str(watch_item.get('Theme', '')).strip(),
        'Source': str(watch_item.get('Source', '')).strip(),
        'Added At': added_at.strftime('%Y-%m-%d %H:%M:%S UTC'),
        'Benchmark': benchmark,
        'Approval Price': approval_price or '',
        'Latest Price': latest_price or '',
        'Benchmark Approval Price': bench_approval or '',
        'Benchmark Latest Price': bench_latest or '',
        'Current Return %': format_pct(curr),
        'Benchmark Current Return %': format_pct(bench_curr),
        'Current Excess Return %': format_pct(excess(curr, bench_curr)),
        '1W Return %': format_pct(one_w),
        'Benchmark 1W Return %': format_pct(bench_one_w),
        '1W Excess Return %': format_pct(excess(one_w, bench_one_w)),
        '1M Return %': format_pct(one_m),
        'Benchmark 1M Return %': format_pct(bench_one_m),
        '1M Excess Return %': format_pct(excess(one_m, bench_one_m)),
        '3M Return %': format_pct(three_m),
        'Benchmark 3M Return %': format_pct(bench_three_m),
        '3M Excess Return %': format_pct(excess(three_m, bench_three_m)),
        'Days Active': max((now - added_at).days, 0),
        'Status': str(watch_item.get('Status', '')).strip() or 'active',
        'Last Updated': now.strftime('%Y-%m-%d %H:%M:%S UTC'),
        'Reason': str(watch_item.get('Reason', '')).strip(),
    }


def run_once(send_report_email: bool = True, benchmark: str | None = None) -> list[dict]:
    benchmark = (benchmark or performance_benchmark_ticker or 'SPY').upper()
    sheet_client = get_sheet_client(google_sheets_keyfile, scope)
    workbook = sheet_client.open(investing_workbook_name)
    watchlist_ws = get_or_create_worksheet(workbook, 'Watchlist', WATCHLIST_HEADERS, rows=500, cols=12)
    perf_ws = get_or_create_worksheet(workbook, 'WatchlistPerformance', PERF_HEADERS, rows=500, cols=30)
    eval_ws = get_or_create_worksheet(workbook, 'PaperTradeEvaluation', [
        'Timestamp', 'Benchmark', 'Total Trades', 'Closed Trades', 'Open Trades', 'Win Rate %', 'Average Return %',
        'Average Excess Return %', 'Median Return %', 'Median Excess Return %', 'Total Gross PnL', 'Best Trade %',
        'Worst Trade %', 'Average Days Held', 'Summary',
    ], rows=500, cols=20)

    watchlist_rows = watchlist_ws.get_all_records()
    active = [row for row in watchlist_rows if str(row.get('Ticker', '')).strip()]
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=370)

    tickers = sorted({str(row.get('Ticker', '')).strip().upper() for row in active if str(row.get('Ticker', '')).strip()})
    cache = {benchmark: fetch_history(benchmark, start)}
    for ticker in tickers:
        cache[ticker] = fetch_history(ticker, start)

    rows = []
    for item in active:
        ticker = str(item.get('Ticker', '')).strip().upper()
        row = build_row(item, cache.get(ticker, pd.DataFrame()), cache.get(benchmark, pd.DataFrame()), benchmark, now)
        if row:
            rows.append(row)

    perf_ws.clear()
    perf_ws.append_row(PERF_HEADERS)
    for row in rows:
        perf_ws.append_row([row.get(header, '') for header in PERF_HEADERS], value_input_option='USER_ENTERED')

    latest_eval_rows = eval_ws.get_all_records()
    latest_eval = latest_eval_rows[-1] if latest_eval_rows else None

    if send_report_email and parse_bool(os.getenv('RESEARCH_EMAIL_ENABLED'), default=False):
        subject = f"{performance_email_subject_prefix} {now.strftime('%Y-%m-%d')}"
        send_email(subject, build_email_body(rows, benchmark, latest_eval))

    print(f'Updated {len(rows)} watchlist performance rows')
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description='Update watchlist performance and optionally email a summary')
    parser.add_argument('--benchmark', default=None, help='Override benchmark ticker, default from env or SPY')
    parser.add_argument('--no-email', action='store_true', help='Skip sending the weekly performance email')
    args = parser.parse_args()
    run_once(send_report_email=not args.no_email, benchmark=args.benchmark)


if __name__ == '__main__':
    main()
