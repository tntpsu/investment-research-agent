from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone

import pandas as pd
import yfinance as yf

from shared.credentials import (
    google_sheets_keyfile,
    investing_workbook_name,
    paper_trade_hold_days,
    paper_trade_notional,
    paper_trade_stop_loss_pct,
    performance_benchmark_ticker,
    scope,
)
from shared.utils import get_or_create_worksheet, get_sheet_client, parse_timestamp

WATCHLIST_HEADERS = ['Ticker', 'Theme', 'Source', 'Added At', 'Reason', 'Status', 'Next Check']
TRADE_HEADERS = [
    'Trade ID', 'Ticker', 'Theme', 'Source', 'Benchmark', 'Signal Time', 'Entry Date', 'Entry Price', 'Shares',
    'Exit Date', 'Exit Price', 'Exit Reason', 'Status', 'Hold Days Rule', 'Stop Loss %', 'Notional',
    'Gross PnL', 'Return %', 'Benchmark Entry Price', 'Benchmark Exit Price', 'Benchmark Return %',
    'Excess Return %', 'Days Held', 'Last Updated', 'Reason',
]


def parse_added_at(value: str | None):
    dt = parse_timestamp(value)
    if dt:
        return dt
    if not value:
        return None
    for fmt in ('%Y-%m-%d', '%Y-%m-%d %H:%M:%S'):
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=timezone.utc)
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


def first_row_on_or_after(data: pd.DataFrame, target: datetime):
    if data.empty:
        return None
    frame = data[data.index >= pd.Timestamp(target.date())]
    if frame.empty:
        return None
    return frame.iloc[0], frame.index[0]


def determine_exit(data: pd.DataFrame, entry_date, entry_price: float, hold_days: int, stop_loss_pct: float):
    if data.empty:
        return None, None, None
    stop_price = entry_price * (1 - stop_loss_pct / 100.0)
    hold_until = pd.Timestamp((entry_date + timedelta(days=hold_days)).date())
    after_entry = data[data.index >= entry_date]
    if after_entry.empty:
        return None, None, None
    for idx, row in after_entry.iterrows():
        low = row.get('Low')
        close = row.get('Close')
        if pd.notna(low) and float(low) <= stop_price:
            return idx, round(stop_price, 4), 'stop_loss'
        if idx >= hold_until and pd.notna(close):
            return idx, round(float(close), 4), 'time_exit'
    last_idx = after_entry.index[-1]
    last_close = after_entry.iloc[-1].get('Close')
    if pd.isna(last_close):
        return None, None, None
    return last_idx, round(float(last_close), 4), 'open'


def build_trade(watch_item: dict, ticker_data: pd.DataFrame, bench_data: pd.DataFrame, benchmark: str, now: datetime):
    ticker = str(watch_item.get('Ticker', '')).strip().upper()
    signal_time = parse_added_at(watch_item.get('Added At'))
    if not ticker or not signal_time or ticker_data.empty:
        return None

    entry_info = first_row_on_or_after(ticker_data, signal_time)
    bench_entry_info = first_row_on_or_after(bench_data, signal_time)
    if not entry_info or not bench_entry_info:
        return None
    entry_row, entry_date = entry_info
    bench_entry_row, _ = bench_entry_info
    entry_price = float(entry_row['Close'])
    bench_entry_price = float(bench_entry_row['Close'])
    if entry_price <= 0 or bench_entry_price <= 0:
        return None

    exit_date, exit_price, exit_reason = determine_exit(ticker_data, entry_date, entry_price, paper_trade_hold_days, paper_trade_stop_loss_pct)
    bench_exit_row = None
    if exit_date is not None:
        bench_frame = bench_data[bench_data.index >= exit_date]
        if not bench_frame.empty:
            bench_exit_row = bench_frame.iloc[0]
    status = 'open' if exit_reason == 'open' else 'closed'
    last_updated = now.strftime('%Y-%m-%d %H:%M:%S UTC')
    shares = round(paper_trade_notional / entry_price, 6)
    gross_pnl = ''
    trade_return = ''
    bench_exit_price = ''
    bench_return = ''
    excess_return = ''
    days_held = ''
    if exit_date is not None and exit_price is not None:
        gross_pnl = round((exit_price - entry_price) * shares, 2)
        trade_return = round(((exit_price / entry_price) - 1.0) * 100.0, 2)
        if bench_exit_row is not None and pd.notna(bench_exit_row.get('Close')):
            bench_exit_price = round(float(bench_exit_row['Close']), 4)
            bench_return = round(((bench_exit_price / bench_entry_price) - 1.0) * 100.0, 2)
            excess_return = round(trade_return - bench_return, 2)
        days_held = max((exit_date.to_pydatetime().replace(tzinfo=timezone.utc) - signal_time).days, 0)

    return {
        'Trade ID': f"{ticker}-{entry_date.strftime('%Y%m%d')}",
        'Ticker': ticker,
        'Theme': str(watch_item.get('Theme', '')).strip(),
        'Source': str(watch_item.get('Source', '')).strip(),
        'Benchmark': benchmark,
        'Signal Time': signal_time.strftime('%Y-%m-%d %H:%M:%S UTC'),
        'Entry Date': entry_date.strftime('%Y-%m-%d'),
        'Entry Price': round(entry_price, 4),
        'Shares': shares,
        'Exit Date': exit_date.strftime('%Y-%m-%d') if exit_date is not None else '',
        'Exit Price': exit_price or '',
        'Exit Reason': exit_reason or '',
        'Status': status,
        'Hold Days Rule': paper_trade_hold_days,
        'Stop Loss %': paper_trade_stop_loss_pct,
        'Notional': paper_trade_notional,
        'Gross PnL': gross_pnl,
        'Return %': trade_return,
        'Benchmark Entry Price': round(bench_entry_price, 4),
        'Benchmark Exit Price': bench_exit_price,
        'Benchmark Return %': bench_return,
        'Excess Return %': excess_return,
        'Days Held': days_held,
        'Last Updated': last_updated,
        'Reason': str(watch_item.get('Reason', '')).strip(),
    }


def run_once(benchmark: str | None = None) -> list[dict]:
    benchmark = (benchmark or performance_benchmark_ticker or 'SPY').upper()
    sheet_client = get_sheet_client(google_sheets_keyfile, scope)
    workbook = sheet_client.open(investing_workbook_name)
    watchlist_ws = get_or_create_worksheet(workbook, 'Watchlist', WATCHLIST_HEADERS, rows=500, cols=12)
    trades_ws = get_or_create_worksheet(workbook, 'PaperTrades', TRADE_HEADERS, rows=1000, cols=30)

    watchlist_rows = watchlist_ws.get_all_records()
    tradable = [row for row in watchlist_rows if str(row.get('Ticker', '')).strip()]
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=400)

    tickers = sorted({str(row.get('Ticker', '')).strip().upper() for row in tradable})
    cache = {benchmark: fetch_history(benchmark, start)}
    for ticker in tickers:
        cache[ticker] = fetch_history(ticker, start)

    rows = []
    for item in tradable:
        ticker = str(item.get('Ticker', '')).strip().upper()
        trade = build_trade(item, cache.get(ticker, pd.DataFrame()), cache.get(benchmark, pd.DataFrame()), benchmark, now)
        if trade:
            rows.append(trade)

    trades_ws.clear()
    trades_ws.append_row(TRADE_HEADERS)
    for row in rows:
        trades_ws.append_row([row.get(header, '') for header in TRADE_HEADERS], value_input_option='USER_ENTERED')

    print(f'Updated {len(rows)} paper trades')
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description='Build/update paper trades from watchlist approvals')
    parser.add_argument('--benchmark', default=None, help='Override benchmark ticker')
    args = parser.parse_args()
    run_once(args.benchmark)


if __name__ == '__main__':
    main()
