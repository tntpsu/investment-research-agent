# AI Investment Agent Research Pipeline

This project is a cron-driven market research pipeline that writes structured outputs into Google Sheets.
It is not a live trading system.

## What It Does

- Collects business-news research into `NewsResearch`
- Collects government/congress/contracts research into `GovResearch`
- Collects market-structure anomaly research into `MarketStructureResearch`
- Collects earnings-reaction research into `EarningsResearch`
- Produces a weekly summary into `WeeklySummary`
- Produces weekly AI watchlist candidates into `WatchlistCandidates`
- Accepts human approvals by email reply and promotes approved names into `Watchlist`
- Tracks watchlist performance versus a benchmark in `WatchlistPerformance`
- Queues due `Next Check` reviews in `WatchlistReviewQueue`
- Accepts human next-check maintenance replies by email

## Main Scripts

- `short-loop.py`: business headline research
- `govt-loop.py`: government/congress/contracts research
- `market-structure.py`: high-volume underreaction and relative-strength research
- `earnings-research.py`: post-earnings surprise and reaction research
- `weekly-summary.py`: weekly rollup of research tabs
- `weekly-promotion.py`: AI watchlist candidate proposal + weekly review email
- `process-review-replies.py`: processes email replies for promotions and next-checks
- `watchlist-performance.py`: benchmark-relative watchlist performance tracker
- `paper-trades.py`: builds paper trades from approved watchlist names
- `paper-trade-evaluation.py`: evaluates paper trades and writes aggregate metrics
- `next-check.py`: queues due watchlist reviews and emails a maintenance packet
- `legacy-analysis.py`: deterministic retrospective analysis of `LegacySignals` with AI interpretation

## Sheets Tabs

- `LegacySignals`: archived pre-refactor data
- `NewsResearch`: structured news research
- `GovResearch`: structured government research
- `MarketStructureResearch`: structured market-structure anomaly research
- `EarningsResearch`: structured earnings-reaction research
- `ResearchReview`: optional manual analyst review
- `WeeklySummary`: weekly AI summary of research
- `WatchlistCandidates`: AI-proposed names awaiting approval
- `Watchlist`: approved names under ongoing monitoring
- `WatchlistPerformance`: benchmark-relative follow-up metrics
- `PaperTrades`: strategy-backed simulated trades
- `PaperTradeEvaluation`: aggregate paper-trade metrics over time
- `WatchlistReviewQueue`: due next-check reviews
- `ReviewInboxLog`: processed email-reply audit log
- `LegacyAnalysis`: retrospective summary of the legacy archive

## Email Reply Commands

Weekly promotion review email:

```text
APPROVE NVDA
REJECT T
SKIP META
APPROVE ALL
```

Next-check review email:

```text
KEEP NVDA
REMOVE T
SNOOZE META
KEEP ALL
```

## Environment

Configured through `.env`.
See `.env.example` for required keys.

Important variables:

- `OPENAI_API_KEY`
- `NEWSAPI_KEY`
- `QUIVER_API_KEY`
- `MARKET_STRUCTURE_ENABLED`
- `MARKET_STRUCTURE_UNIVERSE`
- `EARNINGS_RESEARCH_ENABLED`
- `EARNINGS_RESEARCH_UNIVERSE`
- `GOOGLE_SHEETS_KEYFILE`
- `RESEARCH_EMAIL_USER`
- `RESEARCH_EMAIL_PASSWORD`
- `RESEARCH_EMAIL_TO`
- `RESEARCH_EMAIL_ENABLED`
- `PERFORMANCE_BENCHMARK_TICKER`
- `WATCHLIST_NEXT_CHECK_DAYS`
- `WATCHLIST_SNOOZE_DAYS`
- `PAPER_TRADE_NOTIONAL`
- `PAPER_TRADE_STOP_LOSS_PCT`
- `PAPER_TRADE_HOLD_DAYS`

## Current Cron Flow

- Sunday `6:00 AM`: `govt-loop.py`
- Weekdays `6:05 PM`: `market-structure.py`
- Weekdays `6:10 PM`: `earnings-research.py`
- Sunday `6:15 AM`: `weekly-summary.py`
- Sunday `6:20 AM`: `weekly-promotion.py`
- Sunday `6:25 AM`: `paper-trades.py`
- Sunday `6:26 AM`: `paper-trade-evaluation.py --no-email`
- Sunday `6:30 AM`: `watchlist-performance.py`
- Sunday `6:31 AM`: `next-check.py`
- Hourly `7 AM` to `9 PM`: `process-review-replies.py`
- Weekdays `9 AM`, `1 PM`, `5 PM`, `9 PM`: `short-loop.py`

## Operational Notes

- This system is for research and watchlist maintenance, not automated execution.
- The email parser is intentionally strict and command-based.
- Approved watchlist names should be treated as monitored ideas, not buy signals.
