# Architecture

## Overview

The system is a linear research pipeline with two human gating points.

```text
NewsAPI -> short-loop.py -> NewsResearch
QuiverQuant -> govt-loop.py -> GovResearch
Market data -> market-structure.py -> MarketStructureResearch
Earnings data -> earnings-research.py -> EarningsResearch
NewsResearch + GovResearch + MarketStructureResearch + EarningsResearch -> weekly-summary.py -> WeeklySummary
WeeklySummary + research tabs -> weekly-promotion.py -> WatchlistCandidates -> email review
reply email -> process-review-replies.py -> Watchlist
Watchlist -> paper-trades.py -> PaperTrades
PaperTrades -> paper-trade-evaluation.py -> PaperTradeEvaluation
Watchlist + market data -> watchlist-performance.py -> WatchlistPerformance
Watchlist due dates + performance -> next-check.py -> WatchlistReviewQueue -> email review
reply email -> process-review-replies.py -> Watchlist updates
LegacySignals -> legacy-analysis.py -> LegacyAnalysis
```

## Components

### Research ingestion

- `short-loop.py`
  - pulls business headlines from NewsAPI
  - asks the model for structured classification
  - writes only structured research rows

- `govt-loop.py`
  - pulls QuiverQuant government datasets
  - asks the model for structured research ideas
  - writes only structured research rows

- `market-structure.py`
  - scans a liquid ticker universe with yfinance
  - computes deterministic high-volume underreaction and relative-strength anomalies
  - asks the model for conservative structured research rows

- `earnings-research.py`
  - scans a liquid ticker universe for recent earnings events
  - computes deterministic earnings surprise and post-earnings reaction metrics
  - asks the model for conservative structured research rows

### Weekly synthesis

- `weekly-summary.py`
  - summarizes the last N days of research
  - creates a compact weekly briefing row

- `weekly-promotion.py`
  - proposes watchlist candidates from recent research
  - writes candidates to `WatchlistCandidates`
  - emails a review packet

### Human approval

- `process-review-replies.py`
  - logs into IMAP inbox
  - parses command replies from review emails
  - updates `WatchlistCandidates`, `WatchlistReviewQueue`, and `Watchlist`
  - logs actions to `ReviewInboxLog`

### Ongoing monitoring

- `paper-trades.py`
  - converts approved watchlist names into simulated trades with explicit rules
  - uses a simple first strategy: first close after approval, 20-day hold, 10% stop-loss

- `paper-trade-evaluation.py`
  - summarizes closed/open paper trades
  - calculates win rate, average return, average excess return, and total gross PnL

- `watchlist-performance.py`
  - reads `Watchlist`
  - fetches prices with `yfinance`
  - compares results against `PERFORMANCE_BENCHMARK_TICKER`
  - rewrites `WatchlistPerformance`
  - optionally emails a weekly performance report

- `next-check.py`
  - finds active watchlist rows whose `Next Check` is due
  - joins watchlist state with performance data
  - writes due items to `WatchlistReviewQueue`
  - emails a maintenance review packet

- `legacy-analysis.py`
  - reads the archived legacy signal dataset
  - computes deterministic retrospective metrics
  - appends an AI interpretation layer for lessons, false positives, and promising patterns

## State Model

### `Watchlist`

Core fields:

- `Ticker`
- `Theme`
- `Source`
- `Added At`
- `Reason`
- `Status`
- `Next Check`

Status values currently expected:

- `active`
- `removed`

### `WatchlistCandidates`

Used for initial promotion decisions.

Status values:

- `pending_review`
- `approved`
- `rejected`
- `skipped`

### `WatchlistReviewQueue`

Used for ongoing maintenance decisions.

Review status values:

- `pending_review`
- `kept`
- `removed`
- `snoozed`

## Reply Parsing

Two email subject families are recognized:

- `Watchlist Review YYYY-MM-DD`
- `Watchlist Next Check YYYY-MM-DD`

Two command sets are recognized:

Promotion commands:

```text
APPROVE <TICKER|ALL>
REJECT <TICKER|ALL>
SKIP <TICKER|ALL>
```

Next-check commands:

```text
KEEP <TICKER|ALL>
REMOVE <TICKER|ALL>
SNOOZE <TICKER|ALL>
```

The parser is deliberately strict. It does not infer free-form intent.

## Failure Domains

- NewsAPI / QuiverQuant outage: research tabs do not refresh
- yfinance or market-data outage: market-structure tab does not refresh
- yfinance earnings-date outage: earnings-research tab does not refresh
- OpenAI outage: summary/promotion steps do not generate structured outputs
- Gmail SMTP/IMAP outage: emails are not sent or replies are not processed
- Google Sheets outage: central state store unavailable
- yfinance outage: performance tab does not update

## Safe Assumptions For Other Agents

- Google Sheets is the system of record
- Cron is the scheduler
- `.env` is the local configuration source
- watchlist membership is not a trade decision
- changes should preserve the strict command-based email workflow unless intentionally redesigned
