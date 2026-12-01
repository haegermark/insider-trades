# Insider Trades

A tracker for insider trades on Oslo Børs and Nasdaq Stockholm. It pulls the
official disclosures, normalises them into one schema, stores them in SQLite, and
writes a single self contained HTML file with filters, a summary, and a price chart
around each trade. The same interface can also be served live.

## Data sources

| Market | Source | Format | Notes |
|---|---|---|---|
| Norway | Oslo Børs NewsWeb, category 1102 (mandatory notification of trade, primary insiders) | Free text announcements | Parsed with heuristics; each trade carries a confidence score and the original text |
| Sweden | Finansinspektionen's insider register (insynsregistret) CSV export | Structured | One row per transaction |

Share prices come from Yahoo Finance and are cached for six hours.

## Quick start

```bash
pip install -e ".[dev]"
insider-trades render        # fetches both markets, writes insider-trades.html
```

Open `insider-trades.html` in a browser. It needs no server and no network: the
trades and the price history are embedded in the page, and filtering, sorting,
search and the charts run in the browser. Options:

```
insider-trades render [--out FILE] [--days 90] [--market NO|SE] [--no-sync] [--no-prices]
```

`--no-sync` renders from the local database without fetching. `--no-prices`
skips the share price lookups, which makes rendering much faster.

The workflow in `.github/workflows/publish.yml` regenerates the page every six
hours and publishes it to GitHub Pages. Enable Pages with source "GitHub Actions"
in the repository settings to turn it on.

### Live server

```bash
insider-trades sync          # fetch the last 60 days from both markets into insider_trades.db
insider-trades serve         # http://127.0.0.1:8000
```

The server syncs on startup and every 30 minutes and has a Sync now button.
Both intervals can be changed with environment variables, see `.env.example`.

To try either mode without network access, seed the database from the recorded
test fixtures:

```bash
INSIDER_DB=demo.db python scripts/seed_fixtures.py
INSIDER_DB=demo.db insider-trades render --no-sync --no-prices --days 3650
INSIDER_DB=demo.db INSIDER_SYNC_ON_STARTUP=0 insider-trades serve
```

### Docker

```bash
docker build -t insider-trades .
docker run -p 8000:8000 -v insider-data:/data insider-trades
```

## CLI

```
insider-trades render [--out FILE] [--days N] [--market NO|SE] [--no-sync] [--no-prices]
insider-trades sync [--market NO|SE] [--since YYYY-MM-DD]
insider-trades serve [--host H] [--port P] [--reload]
insider-trades export [--market NO|SE] [--type buy|sell|...] [--since YYYY-MM-DD] > trades.csv
```

Sync is incremental: it restarts three days before the newest stored announcement
so corrections are picked up. Trades are upserted by source id, so re-running is safe.

## HTTP API

| Endpoint | Purpose |
|---|---|
| `GET /api/trades` | List trades. Filters: `market`, `type`, `q`, `issuer`, `from`, `to`, `min_value`. Paging: `limit`, `offset`. Sorting: `sort`, `order`. |
| `GET /api/trades/{id}` | One trade with the original text |
| `GET /api/summary?days=30` | Counts and values by type, most bought and sold issuers, last sync per market |
| `GET /api/companies` | Per company totals with market cap and net share of market cap. Filters: `market`, `q`, `from`, `to`, `min_value` |
| `GET /api/signals` | Signal score per trade and per company over the last 180 days. Filters: `market`, `as_of` |
| `GET /api/issuers?q=` | Issuer autocomplete |
| `GET /api/prices/{id}` | Daily closes from 30 days before the trade to today, plus the change since the trade |
| `POST /api/sync` | Run a sync now, optionally for one `market` and from a `since` date |
| `GET /api/health` | Liveness |

Interactive docs are at `/docs`.

## Companies view

The Companies tab aggregates market buys and sells per issuer for the selected
period: bought, sold, net, number of trades and distinct insiders, market cap,
and net insider buying as a share of market cap. Rows where that share is at or
above 0.5% are highlighted. Market caps come from Yahoo Finance's quote endpoint
and are cached for a day. Clicking a company filters the Trades tab to it.

## Signals view

The Signals tab ranks companies by insider signal. Every discretionary market
buy and sell in the last 180 days gets a score; buys count positive, sells negative.
The score at the time of the trade is 10 multiplied by these factors:

| Factor | Range | Rule |
|---|---|---|
| Role | 0.6 to 1.0 | CEO and chair 1.0, CFO 0.9, deputy chair 0.8, other executives 0.75, board members 0.7, others 0.6; ×0.9 for close associates |
| Size | 0.3 to 2.2 | 1.0 at NOK 1 million, +0.6 per tenfold |
| Stake change | 1.0 to 1.6 | Grows with the trade relative to the insider's holding before it; 1.3 for a new position. Needs the holding after the trade, which is read from the Norwegian announcements |
| Share of market cap | 1.0 to 1.5 | +0.2 per tenfold above 0.01 % of the market value |
| Company size | 0.85 to 1.2 | Smaller companies get less attention from analysts |
| Parse confidence | 0.5 to 1.0 | The Norwegian free text parse confidence |

Two adjustments give the current score. It halves every 90 days, and once the price
has risen past the insider's price it loses twice the rise (a 20 % rise leaves 60 %),
never below 10 %. A price at or below the insider's price keeps the signal.

Company scores add the trade scores and reward clusters: +20 % per additional insider
trading the same way, up to +60 %. The tab shows the strongest buy and sell signals,
buys by the CEO, CFO and chair only, buy signals where the price is still at most 5 %
above what insiders paid, and the strongest buy signals per sector. Sectors come from
Yahoo Finance and are grouped for the Nordic market (seafood, shipping and transport,
energy, finance and so on). The detail panel of each trade shows its factors.

Purchases under employee share programmes and share savings plans are classified as
allotments and do not score. All weights are in `SignalConfig` in `signals.py`. They
are a transparent starting point, not a backtested model. This is a screen, not
investment advice.

## Trade types

`buy`, `sell`, `option_exercise`, `allotment` (share programmes, vesting, grants),
`other` (share lending, transfers, pledges) and `unknown` when the text could not
be classified. For Norway, rows with confidence below 60% are dimmed in the table.
The details panel always shows the original announcement so a reader can verify.

## Layout

```
insider_trades/
  models.py          Trade schema shared by both markets
  store.py           SQLite storage, queries, summary, price cache
  sources/           oslo_bors.py and finansinspektionen.py
  parsers/           norway.py (free text) and numbers.py (Nordic number and date formats)
  prices.py          Yahoo Finance client: prices, market caps, sectors
  sectors.py         Nordic sector groups
  signals.py         Signal scores per trade and company rankings
  sync.py            Incremental sync
  render.py          Self contained HTML output
  api.py             FastAPI app
  cli.py             Command line
  web/               Frontend, plain HTML, CSS and JavaScript, used by both render and serve
tests/               pytest suite; fixtures include a recorded Oslo Børs response
scripts/             seed_fixtures.py
```

## Development

```bash
make test
make lint
```

## Known limitations

- The Norwegian parser is heuristic. Announcements that only reference a PDF
  attachment get a type from the title and no quantity or price. The source link
  leads to the attachment.
- The Finansinspektionen export has no documented contract. The column mapping
  accepts both the Swedish and English site and is tolerant of encoding and
  delimiter changes, but a format change on their side will need a parser update.
- Yahoo Finance is an unofficial price source and may rate limit.
