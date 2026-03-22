from __future__ import annotations

import argparse
import email
import imaplib
import os
import re
from datetime import datetime, timedelta, timezone

from shared.credentials import (
    google_sheets_keyfile,
    investing_workbook_name,
    next_check_email_subject_prefix,
    scope,
    watchlist_email_subject_prefix,
    watchlist_next_check_days,
    watchlist_reply_lookback_days,
    watchlist_snooze_days,
)
from shared.utils import get_message_text, get_or_create_worksheet, get_sheet_client, load_recent_records, normalize_ticker

CANDIDATE_HEADERS = [
    'Timestamp', 'Review Cycle', 'Candidate ID', 'Ticker', 'Theme', 'Source Mix', 'Evidence Count', 'Confidence',
    'Time Horizon', 'Thesis', 'Why Now', 'Key Risks', 'Status', 'Reviewer', 'Reviewed At', 'Review Notes', 'Model', 'Raw JSON',
]
WATCHLIST_HEADERS = ['Ticker', 'Theme', 'Source', 'Added At', 'Reason', 'Status', 'Next Check']
INBOX_LOG_HEADERS = ['Timestamp', 'Message ID', 'Subject', 'From', 'Commands', 'Applied Decisions']
QUEUE_HEADERS = [
    'Timestamp', 'Review Cycle', 'Ticker', 'Theme', 'Source', 'Watchlist Status', 'Due Date', 'Days Active',
    'Current Excess Return %', '1M Excess Return %', '3M Excess Return %', 'Reason', 'Recommended Action',
    'Review Status', 'Reviewed At', 'Review Notes',
]
PROMOTION_RE = re.compile(r'^(APPROVE|REJECT|SKIP)\s+([A-Z0-9.-]+|ALL)$')
NEXT_CHECK_RE = re.compile(r'^(KEEP|REMOVE|SNOOZE)\s+([A-Z0-9.-]+|ALL)$')


def connect_imap() -> imaplib.IMAP4_SSL:
    user = os.getenv('RESEARCH_EMAIL_USER')
    password = os.getenv('RESEARCH_EMAIL_PASSWORD')
    if not user or not password:
        raise RuntimeError('Missing research email credentials for IMAP review processing')
    client = imaplib.IMAP4_SSL('imap.gmail.com')
    client.login(user, password)
    return client


def parse_cycle_from_subject(subject: str, prefix: str) -> str | None:
    if prefix not in subject:
        return None
    match = re.search(r'(\d{4}-\d{2}-\d{2})', subject)
    return match.group(1) if match else None


def parse_commands(body: str, mode: str) -> list[tuple[str, str]]:
    regex = PROMOTION_RE if mode == 'promotion' else NEXT_CHECK_RE
    commands = []
    for raw_line in body.splitlines():
        line = raw_line.strip().upper()
        if not line or line.startswith('>'):
            continue
        match = regex.match(line)
        if match:
            commands.append((match.group(1), match.group(2)))
    return commands


def replace_rows(worksheet, headers: list[str], records: list[dict]) -> None:
    worksheet.clear()
    worksheet.append_row(headers)
    for record in records:
        worksheet.append_row([record.get(header, '') for header in headers], value_input_option='USER_ENTERED')


def process_promotion_reply(workbook, cycle: str, commands: list[tuple[str, str]], reviewer: str, reviewed_at: str) -> list[str]:
    candidates_ws = get_or_create_worksheet(workbook, 'WatchlistCandidates', CANDIDATE_HEADERS, rows=500, cols=24)
    watchlist_ws = get_or_create_worksheet(workbook, 'Watchlist', WATCHLIST_HEADERS, rows=500, cols=12)
    all_candidates = load_recent_records(candidates_ws, 1000)
    pending = [row for row in all_candidates if str(row.get('Review Cycle', '')).strip() == cycle and str(row.get('Status', '')).strip() == 'pending_review']
    if not pending:
        return []

    by_ticker = {}
    for row in pending:
        by_ticker.setdefault(normalize_ticker(row.get('Ticker')), []).append(row)

    decisions = {}
    refs = {}
    for action, target in commands:
        targets = pending if target == 'ALL' else by_ticker.get(target, [])
        for row in targets:
            cid = str(row.get('Candidate ID', '')).strip()
            if not cid:
                continue
            decisions[cid] = action
            refs[cid] = row

    approved = []
    for cid, action in decisions.items():
        row = refs[cid]
        row['Status'] = {'APPROVE': 'approved', 'REJECT': 'rejected', 'SKIP': 'skipped'}[action]
        row['Reviewer'] = reviewer
        row['Reviewed At'] = reviewed_at
        row['Review Notes'] = action
        if row['Status'] == 'approved':
            approved.append(row)

    replace_rows(candidates_ws, CANDIDATE_HEADERS, all_candidates)

    existing = watchlist_ws.get_all_records()
    by_watch_ticker = {normalize_ticker(r.get('Ticker')): (idx, r) for idx, r in enumerate(existing, start=2)}
    changed = []
    for row in approved:
        ticker = normalize_ticker(row.get('Ticker'))
        if not ticker:
            continue
        next_check = (datetime.now(timezone.utc) + timedelta(days=watchlist_next_check_days)).strftime('%Y-%m-%d')
        reason = f"{row.get('Thesis', '')} | Why now: {row.get('Why Now', '')}".strip(' |')
        if ticker in by_watch_ticker:
            rownum, _ = by_watch_ticker[ticker]
            watchlist_ws.update(f'B{rownum}:G{rownum}', [[row.get('Theme', ''), f'watchlist_review:{cycle}', reviewed_at, reason, 'active', next_check]])
        else:
            watchlist_ws.append_row([ticker, row.get('Theme', ''), f'watchlist_review:{cycle}', reviewed_at, reason, 'active', next_check], value_input_option='USER_ENTERED')
        changed.append(f'{ticker}: approved')
    return changed


def process_next_check_reply(workbook, cycle: str, commands: list[tuple[str, str]], reviewer: str, reviewed_at: str) -> list[str]:
    queue_ws = get_or_create_worksheet(workbook, 'WatchlistReviewQueue', QUEUE_HEADERS, rows=500, cols=20)
    watchlist_ws = get_or_create_worksheet(workbook, 'Watchlist', WATCHLIST_HEADERS, rows=500, cols=12)
    queue_rows = load_recent_records(queue_ws, 1000)
    pending = [row for row in queue_rows if str(row.get('Review Cycle', '')).strip() == cycle and str(row.get('Review Status', '')).strip() == 'pending_review']
    if not pending:
        return []

    by_ticker = {}
    for row in pending:
        by_ticker.setdefault(normalize_ticker(row.get('Ticker')), []).append(row)

    decisions = {}
    refs = {}
    for action, target in commands:
        targets = pending if target == 'ALL' else by_ticker.get(target, [])
        for row in targets:
            ticker = normalize_ticker(row.get('Ticker'))
            if not ticker:
                continue
            decisions[ticker] = action
            refs[ticker] = row

    existing_watch = watchlist_ws.get_all_records()
    by_watch_ticker = {normalize_ticker(r.get('Ticker')): (idx, r) for idx, r in enumerate(existing_watch, start=2)}
    changed = []
    for ticker, action in decisions.items():
        row = refs[ticker]
        row['Review Status'] = {'KEEP': 'kept', 'REMOVE': 'removed', 'SNOOZE': 'snoozed'}[action]
        row['Reviewed At'] = reviewed_at
        row['Review Notes'] = action
        if ticker not in by_watch_ticker:
            continue
        rownum, watch_row = by_watch_ticker[ticker]
        current_status = 'removed' if action == 'REMOVE' else 'active'
        next_days = watchlist_snooze_days if action == 'SNOOZE' else watchlist_next_check_days
        next_check = '' if action == 'REMOVE' else (datetime.now(timezone.utc) + timedelta(days=next_days)).strftime('%Y-%m-%d')
        watchlist_ws.update(f'E{rownum}:G{rownum}', [[str(watch_row.get('Reason', '')), current_status, next_check]])
        changed.append(f'{ticker}: {row["Review Status"]}')

    replace_rows(queue_ws, QUEUE_HEADERS, queue_rows)
    return changed


def run_once(days: int | None = None, unseen_only: bool = True) -> list[dict]:
    lookback_days = days or watchlist_reply_lookback_days
    sheet_client = get_sheet_client(google_sheets_keyfile, scope)
    workbook = sheet_client.open(investing_workbook_name)
    inbox_log_ws = get_or_create_worksheet(workbook, 'ReviewInboxLog', INBOX_LOG_HEADERS, rows=500, cols=12)

    mailbox = connect_imap()
    mailbox.select('INBOX')
    criteria = '(UNSEEN)' if unseen_only else 'ALL'
    status, data = mailbox.search(None, criteria)
    if status != 'OK':
        raise RuntimeError('Unable to search inbox for review replies')

    applied_results = []
    cutoff = datetime.now(timezone.utc) - timedelta(days=lookback_days)
    for msg_id in data[0].split():
        status, payload = mailbox.fetch(msg_id, '(RFC822)')
        if status != 'OK' or not payload:
            continue
        raw_message = payload[0][1]
        message = email.message_from_bytes(raw_message)
        subject = str(message.get('Subject', ''))
        mode = None
        cycle = parse_cycle_from_subject(subject, watchlist_email_subject_prefix)
        if cycle:
            mode = 'promotion'
        else:
            cycle = parse_cycle_from_subject(subject, next_check_email_subject_prefix)
            if cycle:
                mode = 'next_check'
        if not mode:
            continue

        date_hdr = message.get('Date')
        try:
            msg_dt = email.utils.parsedate_to_datetime(date_hdr)
            if msg_dt.tzinfo is None:
                msg_dt = msg_dt.replace(tzinfo=timezone.utc)
            else:
                msg_dt = msg_dt.astimezone(timezone.utc)
        except Exception:
            msg_dt = datetime.now(timezone.utc)
        if msg_dt < cutoff:
            continue

        commands = parse_commands(get_message_text(message), mode)
        if not commands:
            continue

        reviewer = str(message.get('From', ''))
        reviewed_at = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
        if mode == 'promotion':
            changed = process_promotion_reply(workbook, cycle, commands, reviewer, reviewed_at)
        else:
            changed = process_next_check_reply(workbook, cycle, commands, reviewer, reviewed_at)
        if not changed:
            continue

        log_row = {
            'Timestamp': reviewed_at,
            'Message ID': str(message.get('Message-ID', '')),
            'Subject': subject,
            'From': reviewer,
            'Commands': ' | '.join(f'{a} {t}' for a, t in commands),
            'Applied Decisions': ' | '.join(changed),
        }
        inbox_log_ws.append_row([log_row.get(h, '') for h in INBOX_LOG_HEADERS], value_input_option='USER_ENTERED')
        mailbox.store(msg_id, '+FLAGS', '\\Seen')
        applied_results.append({'cycle': cycle, 'mode': mode, 'changes': changed})

    mailbox.close()
    mailbox.logout()
    print(applied_results)
    return applied_results


def main() -> None:
    parser = argparse.ArgumentParser(description='Process email replies for watchlist promotion and next-check workflows')
    parser.add_argument('--days', type=int, default=None, help='Override inbox lookback days')
    parser.add_argument('--all-mail', action='store_true', help='Search all mail instead of unseen only')
    args = parser.parse_args()
    run_once(days=args.days, unseen_only=not args.all_mail)


if __name__ == '__main__':
    main()
