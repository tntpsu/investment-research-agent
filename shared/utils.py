from __future__ import annotations

from email.message import Message
from email.mime.text import MIMEText
import os
import re
import socket
import ssl
import smtplib
import time

import gspread
from gspread.exceptions import APIError
from oauth2client.service_account import ServiceAccountCredentials
import requests

from shared.credentials import (
    google_api_max_retries,
    google_api_retry_base_seconds,
    google_api_retry_max_seconds,
)


def parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def normalize_ticker(value: str | None) -> str:
    if not value:
        return ""
    ticker = value.split("(")[0].strip().upper()
    ticker = re.sub(r"[^A-Z0-9.-]", "", ticker)
    return ticker


def coerce_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return [str(value).strip()]


def send_email(subject: str, body: str) -> bool:
    gmail_user = os.getenv("RESEARCH_EMAIL_USER")
    gmail_password = os.getenv("RESEARCH_EMAIL_PASSWORD")
    to_email = os.getenv("RESEARCH_EMAIL_TO", gmail_user or "")

    if not gmail_user or not gmail_password or not to_email:
        return False

    msg = MIMEText(body)
    msg["Subject"] = subject
    msg["From"] = gmail_user
    msg["To"] = to_email

    server = smtplib.SMTP("smtp.gmail.com", 587)
    server.starttls()
    server.login(gmail_user, gmail_password)
    server.sendmail(gmail_user, to_email, msg.as_string())
    server.quit()
    return True



def _google_retry_sleep(attempt: int) -> None:
    delay = min(google_api_retry_base_seconds * (2 ** max(attempt - 1, 0)), google_api_retry_max_seconds)
    time.sleep(max(delay, 0))


def _is_transient_google_error(exc: Exception) -> bool:
    if isinstance(exc, (requests.exceptions.Timeout, requests.exceptions.ConnectionError, requests.exceptions.SSLError)):
        return True
    if isinstance(exc, (socket.gaierror, TimeoutError, ssl.SSLError)):
        return True
    if isinstance(exc, APIError):
        status_code = getattr(getattr(exc, 'response', None), 'status_code', None)
        if status_code in {408, 429, 500, 502, 503, 504}:
            return True
        message = str(exc).lower()
        return any(fragment in message for fragment in {
            'rate limit',
            'quota',
            'backend error',
            'timed out',
            'temporarily unavailable',
        })
    return False


def retry_google_call(func, *args, **kwargs):
    attempts = max(1, google_api_max_retries)
    last_error = None
    for attempt in range(1, attempts + 1):
        try:
            return func(*args, **kwargs)
        except Exception as exc:
            last_error = exc
            if attempt >= attempts or not _is_transient_google_error(exc):
                raise
            print(f'Retrying Google API call after transient error ({attempt}/{attempts}): {exc}')
            _google_retry_sleep(attempt)
    raise last_error


def get_sheet_client(keyfile: str, scope: list[str]):
    creds = ServiceAccountCredentials.from_json_keyfile_name(keyfile, scope)
    client = retry_google_call(gspread.authorize, creds)

    original_open = client.open
    original_open_by_key = client.open_by_key

    def open_with_retry(title: str):
        return retry_google_call(original_open, title)

    def open_by_key_with_retry(key: str):
        return retry_google_call(original_open_by_key, key)

    client.open = open_with_retry
    client.open_by_key = open_by_key_with_retry
    return client


def get_or_create_worksheet(workbook, title: str, headers: list[str], rows: int = 1000, cols: int = 24):
    try:
        worksheet = retry_google_call(workbook.worksheet, title)
    except gspread.WorksheetNotFound:
        worksheet = retry_google_call(workbook.add_worksheet, title=title, rows=rows, cols=cols)
        if headers:
            retry_google_call(worksheet.append_row, headers)
        return worksheet

    if headers:
        existing_headers = retry_google_call(worksheet.row_values, 1)
        if existing_headers != headers:
            retry_google_call(worksheet.update, 'A1', [headers])
    return worksheet


def append_record(worksheet, headers: list[str], record: dict) -> None:
    row = [record.get(header, "") for header in headers]
    retry_google_call(worksheet.append_row, row, value_input_option='USER_ENTERED')


def load_recent_records(worksheet, limit: int = 200) -> list[dict]:
    records = retry_google_call(worksheet.get_all_records)
    if limit <= 0:
        return records
    return records[-limit:]


def extract_from_text(text, label):
    try:
        lines = text.splitlines()
        capture = False
        result_lines = []

        for line in lines:
            if line.startswith(label):
                result_lines.append(line[len(label):].strip())
                capture = True
            elif capture and not re.match(r"^[A-Z][a-z]+:", line):
                result_lines.append(line.strip())
            elif capture:
                break

        return " ".join(result_lines).strip()
    except Exception:
        return ""


def parse_timestamp(value: str | None):
    if not value:
        return None
    from datetime import datetime, timezone

    for fmt in ("%Y-%m-%d %H:%M:%S UTC", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(value, fmt)
            return dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def filter_recent(records: list[dict], days: int) -> list[dict]:
    from datetime import datetime, timedelta, timezone

    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    filtered = []
    for record in records:
        dt = parse_timestamp(record.get('Timestamp'))
        if dt and dt >= cutoff:
            filtered.append(record)
    return filtered


def get_message_text(message: Message) -> str:
    if message.is_multipart():
        parts = []
        for part in message.walk():
            if part.get_content_type() != 'text/plain':
                continue
            if part.get_content_disposition() == 'attachment':
                continue
            payload = part.get_payload(decode=True) or b''
            charset = part.get_content_charset() or 'utf-8'
            parts.append(payload.decode(charset, errors='replace'))
        return "\n".join(parts).strip()

    payload = message.get_payload(decode=True) or b''
    charset = message.get_content_charset() or 'utf-8'
    return payload.decode(charset, errors='replace').strip()
