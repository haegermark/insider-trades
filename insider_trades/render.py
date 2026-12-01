"""Render the tracker as one self contained HTML file.

The page carries its data in a JSON block and the same frontend the server uses,
with the stylesheet and script inlined, so it works from disk, from GitHub Pages,
or attached to an email. No server and no network needed to read it.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx

from .models import Market, TradeType
from .prices import PriceService, QuoteService
from .sanity import check_all
from .signals import SignalConfig, compute_signals, horizon_start
from .store import Store, TradeQuery

log = logging.getLogger(__name__)
WEB_DIR = Path(__file__).parent / "web"


def collect_prices(store: Store, trades: list[dict], prices: PriceService) -> dict[str, dict]:
    """Fetch one daily close series per symbol covering every trade for that symbol."""
    by_symbol: dict[str, date] = {}
    for t in trades:
        symbol = prices.resolve_symbol(Market(t["market"]), t.get("ticker"), t.get("isin"), t.get("issuer"))
        t["symbol"] = symbol
        if not symbol:
            continue
        anchor = date.fromisoformat(t.get("transaction_date") or t["published_at"][:10])
        start = anchor - timedelta(days=30)
        by_symbol[symbol] = min(by_symbol.get(symbol, start), start)
    series: dict[str, dict] = {}
    for symbol, start in by_symbol.items():
        try:
            series[symbol] = prices.history(symbol, start)
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("prices: skipping %s: %s", symbol, exc)
    return series


def log_largest(trades: list[dict], flagged: int) -> None:
    """Log the biggest remaining values per market so implausible data is easy to spot."""
    log.info("sanity: %d trades had price or value blanked", flagged)
    for market in ("NO", "SE"):
        rows = sorted((t for t in trades if t["market"] == market and t.get("value")), key=lambda t: -t["value"])
        for t in rows[:5]:
            log.info("largest %s: %s %s %s %s | %s | %s x %s", market, f"{t['value']:,.0f}", t.get("currency") or "",
                     t["trade_type"], t["issuer"], t.get("instrument") or "", t.get("quantity"), t.get("price"))


def signal_trades(store: Store, as_of: date, cfg: SignalConfig = SignalConfig(),
                  market: Market | None = None) -> list[dict]:
    """Market buys and sells inside the signal horizon, as dicts."""
    out: list[dict] = []
    for tt in (TradeType.BUY, TradeType.SELL):
        items, _ = store.query(TradeQuery(market=market, trade_type=tt, date_from=horizon_start(as_of, cfg),
                                          limit=100_000))
        out.extend(t.model_dump(mode="json") for t in items)
    return out


def build_signals(store: Store, prices: PriceService | None, quotes: QuoteService | None,
                  as_of: date | None = None, cfg: SignalConfig = SignalConfig(),
                  market: Market | None = None) -> dict:
    """Fetch what the signal model needs and run it. Used by the live API."""
    as_of = as_of or date.today()
    trades = signal_trades(store, as_of, cfg, market)
    for t in trades:
        t["symbol"] = None
    series = collect_prices(store, trades, prices) if prices else {}
    symbols = sorted({t["symbol"] for t in trades if t.get("symbol")})
    quote_info = quotes.quotes(symbols) if quotes and symbols else {}
    profiles = quotes.profiles(symbols) if quotes and symbols else {}
    check_all(trades, quote_info)
    return compute_signals(trades, quote_info, series, profiles, as_of, cfg)


def render_html(store: Store, query: TradeQuery, prices: PriceService | None = None,
                title: str = "Insider Trades", quotes: QuoteService | None = None,
                as_of: date | None = None) -> str:
    as_of = as_of or date.today()
    items, total = store.query(query)
    trades = [t.model_dump(mode="json") for t in items]
    shown = {t["id"] for t in trades}
    # The signal model looks back further than the page may show; score those trades too.
    extra = [t for t in signal_trades(store, as_of, market=query.market) if t["id"] not in shown]
    for t in trades + extra:
        t["symbol"] = None
    price_series = collect_prices(store, trades + extra, prices) if prices else {}
    if prices and quotes is None:
        quotes = QuoteService(prices.client, store)
    symbols = sorted({t["symbol"] for t in trades + extra if t.get("symbol")})
    quote_info = quotes.quotes(symbols) if quotes and symbols else {}
    profiles = quotes.profiles(symbols) if quotes and symbols else {}
    flagged = check_all(trades + extra, quote_info)
    log_largest(trades, len(flagged))
    signals = compute_signals(trades + extra, quote_info, price_series, profiles, as_of)
    log.info("signals: %d trades scored, %d companies", len(signals["trades"]), len(signals["companies"]))
    summary = store.summary(TradeQuery())
    payload = {
        "generated_at": datetime.now(UTC).isoformat(),
        "total_in_store": total,
        "last_sync": summary["last_sync"],
        "trades": trades,
        "prices": price_series,
        "quotes": quote_info,
        "signals": signals,
    }
    data_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    css = (WEB_DIR / "styles.css").read_text(encoding="utf-8")
    js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
    html = html.replace("<title>Insider Trades</title>", f"<title>{title}</title>")
    html = html.replace('<link rel="stylesheet" href="/static/styles.css">', f"<style>\n{css}\n</style>")
    html = html.replace(
        '<script src="/static/app.js"></script>',
        f'<script id="insider-data" type="application/json">{data_json}</script>\n<script>\n{js}\n</script>',
    )
    return html


def render_to_file(store: Store, out: Path, query: TradeQuery, prices: PriceService | None = None,
                   quotes: QuoteService | None = None) -> Path:
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_html(store, query, prices, quotes=quotes), encoding="utf-8")
    return out
