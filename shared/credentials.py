from pathlib import Path
import os

try:
    from dotenv import load_dotenv as _load_dotenv
except ImportError:
    def _load_dotenv(path, override: bool = True):
        path = Path(path)
        if not path.exists():
            return
        for line in path.read_text().splitlines():
            if not line or line.lstrip().startswith('#') or '=' not in line:
                continue
            key, value = line.split('=', 1)
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] == '"':
                value = value[1:-1]
            if override or key not in os.environ:
                os.environ[key] = value
else:
    def _load_dotenv(path, override: bool = True):
        _load_dotenv_inner = _load_dotenv
        _load_dotenv_inner(path, override=override)


BASE_DIR = Path(__file__).resolve().parents[1]
_load_dotenv(BASE_DIR / '.env', override=True)

# Google Sheets
scope = [
    'https://spreadsheets.google.com/feeds',
    'https://www.googleapis.com/auth/drive',
]


def _env(name: str, default: str | None = None) -> str | None:
    value = os.getenv(name, default)
    if value is None:
        return None
    value = value.strip()
    return value or None


newsapikey = _env('NEWSAPI_KEY')
chatgpt_api_key = _env('OPENAI_API_KEY')
quiver_api_key = _env('QUIVER_API_KEY')
google_sheets_keyfile = _env('GOOGLE_SHEETS_KEYFILE', str(BASE_DIR / 'google-sheets-tullai-key.json'))
openai_model = _env('OPENAI_MODEL', 'gpt-4o-mini')
investing_workbook_name = _env('INVESTING_WORKBOOK_NAME', 'InvestingAgent')

allowed_universe = [
    ticker.strip().upper()
    for ticker in (_env('INVEST_ALLOWED_UNIVERSE', '') or '').split(',')
    if ticker.strip()
]

news_headline_limit = int(_env('NEWS_HEADLINE_LIMIT', '10') or '10')
research_duplicate_lookback = int(_env('RESEARCH_DUPLICATE_LOOKBACK', '200') or '200')
weekly_summary_lookback_days = int(_env('WEEKLY_SUMMARY_LOOKBACK_DAYS', '7') or '7')
watchlist_promotion_lookback_days = int(_env('WATCHLIST_PROMOTION_LOOKBACK_DAYS', '7') or '7')
watchlist_email_subject_prefix = _env('WATCHLIST_EMAIL_SUBJECT_PREFIX', 'Watchlist Review') or 'Watchlist Review'
watchlist_reply_lookback_days = int(_env('WATCHLIST_REPLY_LOOKBACK_DAYS', '10') or '10')
performance_benchmark_ticker = _env('PERFORMANCE_BENCHMARK_TICKER', 'SPY') or 'SPY'
performance_email_subject_prefix = _env('PERFORMANCE_EMAIL_SUBJECT_PREFIX', 'Watchlist Performance') or 'Watchlist Performance'
next_check_email_subject_prefix = _env('NEXT_CHECK_EMAIL_SUBJECT_PREFIX', 'Watchlist Next Check') or 'Watchlist Next Check'
watchlist_next_check_days = int(_env('WATCHLIST_NEXT_CHECK_DAYS', '7') or '7')
watchlist_snooze_days = int(_env('WATCHLIST_SNOOZE_DAYS', '7') or '7')
paper_trade_hold_days = int(_env('PAPER_TRADE_HOLD_DAYS', '20') or '20')
paper_trade_stop_loss_pct = float(_env('PAPER_TRADE_STOP_LOSS_PCT', '10') or '10')
paper_trade_notional = float(_env('PAPER_TRADE_NOTIONAL', '10000') or '10000')
paper_trade_email_subject_prefix = _env('PAPER_TRADE_EMAIL_SUBJECT_PREFIX', 'Paper Trade Evaluation') or 'Paper Trade Evaluation'
google_api_max_retries = int(_env('GOOGLE_API_MAX_RETRIES', '5') or '5')
google_api_retry_base_seconds = float(_env('GOOGLE_API_RETRY_BASE_SECONDS', '1.5') or '1.5')
google_api_retry_max_seconds = float(_env('GOOGLE_API_RETRY_MAX_SECONDS', '20') or '20')
market_structure_enabled = (_env('MARKET_STRUCTURE_ENABLED', 'true') or 'true').lower() in {'1', 'true', 'yes', 'y', 'on'}
market_structure_universe = [
    ticker.strip().upper()
    for ticker in (_env('MARKET_STRUCTURE_UNIVERSE', '') or '').split(',')
    if ticker.strip()
]
market_structure_lookback_days = int(_env('MARKET_STRUCTURE_LOOKBACK_DAYS', '30') or '30')
market_structure_min_volume_ratio = float(_env('MARKET_STRUCTURE_MIN_VOLUME_RATIO', '1.5') or '1.5')
market_structure_max_abs_return_for_underreaction = float(_env('MARKET_STRUCTURE_MAX_ABS_RETURN_FOR_UNDERREACTION', '1.5') or '1.5')
market_structure_min_dollar_volume = float(_env('MARKET_STRUCTURE_MIN_DOLLAR_VOLUME', '50000000') or '50000000')
earnings_research_enabled = (_env('EARNINGS_RESEARCH_ENABLED', 'true') or 'true').lower() in {'1', 'true', 'yes', 'y', 'on'}
earnings_research_universe = [
    ticker.strip().upper()
    for ticker in (_env('EARNINGS_RESEARCH_UNIVERSE', '') or '').split(',')
    if ticker.strip()
]
earnings_lookback_days = int(_env('EARNINGS_LOOKBACK_DAYS', '365') or '365')
earnings_min_abs_surprise_pct = float(_env('EARNINGS_MIN_ABS_SURPRISE_PCT', '5') or '5')
earnings_min_abs_reaction_pct = float(_env('EARNINGS_MIN_ABS_REACTION_PCT', '3') or '3')
