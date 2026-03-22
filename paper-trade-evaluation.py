from __future__ import annotations

import argparse
import os
from datetime import datetime, timezone

from shared.credentials import (
    google_sheets_keyfile,
    investing_workbook_name,
    paper_trade_email_subject_prefix,
    performance_benchmark_ticker,
    scope,
)
from shared.utils import get_or_create_worksheet, get_sheet_client, parse_bool, send_email

TRADE_HEADERS = [
    'Trade ID', 'Ticker', 'Theme', 'Source', 'Benchmark', 'Signal Time', 'Entry Date', 'Entry Price', 'Shares',
    'Exit Date', 'Exit Price', 'Exit Reason', 'Status', 'Hold Days Rule', 'Stop Loss %', 'Notional',
    'Gross PnL', 'Return %', 'Benchmark Entry Price', 'Benchmark Exit Price', 'Benchmark Return %',
    'Excess Return %', 'Days Held', 'Last Updated', 'Reason',
]
EVAL_HEADERS = [
    'Timestamp', 'Benchmark', 'Total Trades', 'Closed Trades', 'Open Trades', 'Win Rate %', 'Average Return %',
    'Average Excess Return %', 'Median Return %', 'Median Excess Return %', 'Total Gross PnL', 'Best Trade %',
    'Worst Trade %', 'Average Days Held', 'Summary',
]


def as_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def median(values: list[float]):
    if not values:
        return None
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def summarize(rows: list[dict], benchmark: str) -> dict:
    total = len(rows)
    closed = [row for row in rows if str(row.get('Status', '')).strip() == 'closed']
    open_rows = [row for row in rows if str(row.get('Status', '')).strip() == 'open']
    returns = [as_float(row.get('Return %')) for row in closed]
    returns = [value for value in returns if value is not None]
    excess = [as_float(row.get('Excess Return %')) for row in closed]
    excess = [value for value in excess if value is not None]
    pnl = [as_float(row.get('Gross PnL')) for row in closed]
    pnl = [value for value in pnl if value is not None]
    held = [as_float(row.get('Days Held')) for row in closed]
    held = [value for value in held if value is not None]
    winners = [value for value in returns if value > 0]

    win_rate = round((len(winners) / len(returns)) * 100.0, 2) if returns else ''
    avg_return = round(sum(returns) / len(returns), 2) if returns else ''
    avg_excess = round(sum(excess) / len(excess), 2) if excess else ''
    median_return = round(median(returns), 2) if returns else ''
    median_excess = round(median(excess), 2) if excess else ''
    total_pnl = round(sum(pnl), 2) if pnl else ''
    best_trade = round(max(returns), 2) if returns else ''
    worst_trade = round(min(returns), 2) if returns else ''
    avg_held = round(sum(held) / len(held), 2) if held else ''

    summary = f"{len(closed)} closed paper trades, {len(open_rows)} open, avg return {avg_return}% vs {benchmark}, avg excess {avg_excess}%"
    return {
        'Timestamp': datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC'),
        'Benchmark': benchmark,
        'Total Trades': total,
        'Closed Trades': len(closed),
        'Open Trades': len(open_rows),
        'Win Rate %': win_rate,
        'Average Return %': avg_return,
        'Average Excess Return %': avg_excess,
        'Median Return %': median_return,
        'Median Excess Return %': median_excess,
        'Total Gross PnL': total_pnl,
        'Best Trade %': best_trade,
        'Worst Trade %': worst_trade,
        'Average Days Held': avg_held,
        'Summary': summary,
    }


def build_email_body(summary: dict, rows: list[dict], benchmark: str) -> str:
    lines = [
        f"Paper trade evaluation against {benchmark}.",
        '',
        summary['Summary'],
        '',
        f"Win rate: {summary['Win Rate %']}%",
        f"Average return: {summary['Average Return %']}%",
        f"Average excess return: {summary['Average Excess Return %']}%",
        f"Total gross PnL: {summary['Total Gross PnL']}",
        '',
        'Recent trades:',
    ]
    for row in rows[:10]:
        lines.append(f"{row.get('Ticker')} | {row.get('Status')} | return {row.get('Return %')}% | excess {row.get('Excess Return %')}% | exit {row.get('Exit Reason')}")
    return '\n'.join(lines)


def run_once(send_email_report: bool = True, benchmark: str | None = None) -> dict:
    benchmark = (benchmark or performance_benchmark_ticker or 'SPY').upper()
    sheet_client = get_sheet_client(google_sheets_keyfile, scope)
    workbook = sheet_client.open(investing_workbook_name)
    trades_ws = get_or_create_worksheet(workbook, 'PaperTrades', TRADE_HEADERS, rows=1000, cols=30)
    eval_ws = get_or_create_worksheet(workbook, 'PaperTradeEvaluation', EVAL_HEADERS, rows=500, cols=20)

    trade_rows = trades_ws.get_all_records()
    summary = summarize(trade_rows, benchmark)
    eval_ws.append_row([summary.get(header, '') for header in EVAL_HEADERS], value_input_option='USER_ENTERED')

    if send_email_report and parse_bool(os.getenv('RESEARCH_EMAIL_ENABLED'), default=False):
        subject = f"{paper_trade_email_subject_prefix} {datetime.now(timezone.utc).strftime('%Y-%m-%d')}"
        send_email(subject, build_email_body(summary, trade_rows, benchmark))

    print(summary)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description='Evaluate paper trades and optionally email a summary')
    parser.add_argument('--benchmark', default=None, help='Override benchmark ticker')
    parser.add_argument('--no-email', action='store_true', help='Skip email delivery')
    args = parser.parse_args()
    run_once(send_email_report=not args.no_email, benchmark=args.benchmark)


if __name__ == '__main__':
    main()
