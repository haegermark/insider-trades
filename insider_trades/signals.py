"""Score insider trades and rank companies by insider signal.

Every discretionary market buy or sell gets a signal score. The score is the
product of a few factors that the research on insider trading finds informative:

* **role**: the CEO, the chair and the CFO know the most;
* **size**: the value of the trade, on a log scale;
* **stake change**: how much the trade grows (or shrinks) the insider's own holding;
* **share of market cap**: the trade relative to the size of the company;
* **company size**: small companies get less analyst attention, so insider
  information is worth more there;
* **parse confidence**: free text parses with low confidence count for less.

That gives the score at the time of the trade. Two adjustments turn it into the
current signal:

* **time decay**: the signal halves every ``half_life_days`` and is dropped
  after ``horizon_days``;
* **price move**: once the price has run up well past the insider's price the
  information is priced in, so the signal shrinks. A price at or below the
  insider's price keeps it whole.

Buys score positive and sells negative. Company totals add the scores of all
trades in the horizon and reward clusters, where several insiders trade the
same way. The weights are deliberately simple and transparent; ``SignalConfig``
holds them all so they can be tuned against a backtest.
"""

from __future__ import annotations

import logging
import math
import re
from dataclasses import asdict, dataclass
from datetime import date, timedelta

from .sanity import to_nok

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SignalConfig:
    horizon_days: int = 180
    half_life_days: float = 90.0
    base: float = 10.0
    # size: 1.0 at 1 million NOK, +0.6 per tenfold, clipped
    size_ref_nok: float = 1_000_000.0
    size_slope: float = 0.6
    size_min: float = 0.3
    size_max: float = 2.2
    # stake change
    stake_slope: float = 0.6
    new_position: float = 1.3
    # share of market cap: +0.2 per tenfold above 0.01 %, up to 2.5 decades
    cap_ref: float = 1e-4
    cap_slope: float = 0.2
    close_associate: float = 0.9
    # price move: a buy loses 2x the rise, never below 0.1; a fall adds up to 10 %
    run_up_penalty: float = 2.0
    price_floor: float = 0.1
    dip_bonus_max: float = 0.1
    # clusters: +20 % per extra distinct insider on the same side, up to +60 %
    cluster_step: float = 0.2
    cluster_max: float = 1.6
    # opportunities: price at most this far above the insiders' average buy price
    opportunity_max_premium: float = 0.05


ROLE_PATTERNS: list[tuple[str, str]] = [
    (r"\bceo\b|chief executive|managing director|administrerende|adm\.? ?dir|daglig leder|"
     r"konsernsjef|verkst[äa]llande direkt[öo]r|\bvd\b", "CEO"),
    (r"deputy chair|vice chair|nestleder|vice ordf", "Deputy chair"),
    (r"\bchair|styreleder|styrets leder|ordf[öo]rande", "Chair"),
    (r"\bcfo\b|chief financial|finance director|finansdirekt|[öo]konomidirekt|ekonomichef|finanschef",
     "CFO"),
    (r"\bcoo\b|\bcto\b|\bcio\b|chief \w+ officer|executive|vice president|\bevp\b|\bsvp\b|"
     r"senior|direkt[øo]r|direktör|ledningsgrupp|management|annan person i ledande", "Executive"),
    (r"board|styremedlem|styrelseledamot|ledamot|varamedlem|suppleant|director", "Board member"),
]
ROLE_WEIGHT = {
    "CEO": 1.0, "Chair": 1.0, "CFO": 0.9, "Deputy chair": 0.8, "Executive": 0.75,
    "Board member": 0.7, "Other": 0.6,
}
CORE_ROLES = {"CEO", "Chair", "CFO"}
SCORED_TYPES = {"buy": 1, "sell": -1}


def role_of(position: str | None) -> str:
    text = (position or "").lower()
    for pattern, label in ROLE_PATTERNS:
        if re.search(pattern, text):
            return label
    return "Other"


def _clip(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def trade_date(t: dict) -> date:
    return date.fromisoformat(t.get("transaction_date") or t["published_at"][:10])


def close_on_or_after(points: list[dict], day: date) -> float | None:
    iso = day.isoformat()
    return next((p["close"] for p in points if p["date"] >= iso), None)


def close_on_or_before(points: list[dict], day: date) -> tuple[str, float] | None:
    iso = day.isoformat()
    best = None
    for p in points:
        if p["date"] > iso:
            break
        best = (p["date"], p["close"])
    return best


def _cap_nok(quote: dict | None) -> float | None:
    if not quote or not quote.get("market_cap"):
        return None
    cur = quote.get("currency") or ""
    if cur in ("GBp", "GBX", "GBx"):  # caps are reported in pounds even when prices are in pence
        cur = "GBP"
    return to_nok(quote["market_cap"], cur)


def score_trade(t: dict, quote: dict | None, series: dict | None, as_of: date,
                cfg: SignalConfig = SignalConfig()) -> dict | None:
    """Signal for one trade, or None when the trade does not carry one."""
    sign = SCORED_TYPES.get(t.get("trade_type"))
    if sign is None or t.get("status") == "superseded" or t.get("suspect"):
        return None
    value, cur = t.get("value"), (t.get("currency") or "").upper()
    value_nok = to_nok(value, cur) if value else None
    if not value_nok or value_nok <= 0:
        return None
    day = trade_date(t)
    age = (as_of - day).days
    if age < 0 or age > cfg.horizon_days:
        return None

    role = role_of(t.get("position"))
    f_role = ROLE_WEIGHT[role] * (cfg.close_associate if t.get("close_associate") else 1.0)
    f_size = _clip(1 + cfg.size_slope * math.log10(value_nok / cfg.size_ref_nok), cfg.size_min, cfg.size_max)

    f_stake, stake_change = 1.0, None
    qty, after = t.get("quantity"), t.get("holding_after")
    if qty and after is not None and after >= 0:
        if sign > 0:
            before = after - qty
            if before <= 0:
                f_stake, stake_change = cfg.new_position, None
            else:
                stake_change = qty / before
                f_stake = 1 + cfg.stake_slope * min(stake_change, 1.0)
        else:
            before = after + qty
            stake_change = -qty / before if before else None
            f_stake = 1 + cfg.stake_slope * min(qty / before, 1.0) if before else 1.0

    cap = _cap_nok(quote)
    f_cap = f_company = 1.0
    pct_of_cap = None
    if cap:
        pct_of_cap = value_nok / cap
        f_cap = 1 + cfg.cap_slope * _clip(math.log10(max(pct_of_cap, 1e-12) / cfg.cap_ref), 0.0, 2.5)
        f_company = 1.2 if cap < 1e9 else 1.1 if cap < 10e9 else 1.0 if cap < 50e9 else 0.85

    f_conf = max(0.5, float(t.get("parse_confidence") or 1.0))
    at_trade = cfg.base * f_role * f_size * f_stake * f_cap * f_company * f_conf

    decay = 0.5 ** (age / cfg.half_life_days)

    move = None
    f_price = 1.0
    points = (series or {}).get("points") or []
    last = close_on_or_before(points, as_of)
    if last:
        # The insider's own price is the reference when it is in the quote currency.
        same_cur = (series.get("currency") or "").upper() == cur and t.get("price")
        ref = t["price"] if same_cur else close_on_or_after(points, day)
        if ref:
            move = last[1] / ref - 1
            directed = move * sign  # positive when the price moved the way the insider bet
            if directed > 0:
                f_price = max(cfg.price_floor, 1 - cfg.run_up_penalty * directed)
            else:
                f_price = 1 + min(-directed, 1.0) * cfg.dip_bonus_max

    score = sign * at_trade * decay * f_price
    return {
        "trade_id": t.get("id"),
        "market": t["market"],
        "issuer": t["issuer"],
        "symbol": t.get("symbol"),
        "insider": t.get("insider_name"),
        "role": role,
        "side": "buy" if sign > 0 else "sell",
        "date": day.isoformat(),
        "age_days": age,
        "value_nok": round(value_nok, 2),
        "price": t.get("price"),
        "currency": cur or None,
        "stake_change": None if stake_change is None else round(stake_change, 4),
        "pct_of_cap": pct_of_cap,
        "move_since": None if move is None else round(move, 4),
        "factors": {
            "role": round(f_role, 3), "size": round(f_size, 3), "stake": round(f_stake, 3),
            "cap_share": round(f_cap, 3), "company_size": f_company, "confidence": round(f_conf, 2),
            "decay": round(decay, 3), "price": round(f_price, 3),
        },
        "at_trade": round(sign * at_trade, 3),
        "score": round(score, 3),
    }


def _who(r: dict) -> str:
    # Without a parsed name, the role is the best guess at who it is: five unnamed
    # "Chair" announcements for one company are almost always the same person.
    return (r["insider"] or "").strip().lower() or f"?{r['role']}"


def _cluster(n: int, cfg: SignalConfig) -> float:
    return min(cfg.cluster_max, 1 + cfg.cluster_step * max(0, n - 1))


def rank_companies(scored: list[dict], quotes: dict[str, dict], series: dict[str, dict],
                   profiles: dict[str, dict], as_of: date, cfg: SignalConfig = SignalConfig()) -> list[dict]:
    groups: dict[tuple[str, str], list[dict]] = {}
    for s in scored:
        groups.setdefault((s["market"], s["issuer"]), []).append(s)
    out = []
    for (market, issuer), rows in groups.items():
        buys = [r for r in rows if r["side"] == "buy"]
        sells = [r for r in rows if r["side"] == "sell"]
        buyers = {_who(r) for r in buys}
        sellers = {_who(r) for r in sells}
        buy_score = sum(r["score"] for r in buys) * _cluster(len(buyers), cfg)
        sell_score = -sum(r["score"] for r in sells) * _cluster(len(sellers), cfg)
        core = [r for r in buys if r["role"] in CORE_ROLES]
        core_buyers = {_who(r) for r in core}
        core_score = sum(r["score"] for r in core) * _cluster(len(core_buyers), cfg)

        symbol = next((r["symbol"] for r in rows if r.get("symbol")), None)
        quote = quotes.get(symbol or "") or {}
        profile = profiles.get(symbol or "") or {}
        last = close_on_or_before((series.get(symbol or "") or {}).get("points") or [], as_of)

        # Value weighted average buy price, in the currency of the price series.
        ser_cur = ((series.get(symbol or "") or {}).get("currency") or "").upper()
        priced = [r for r in buys if r["price"] and (r["currency"] or "") == ser_cur]
        avg_buy = (sum(r["price"] * r["value_nok"] for r in priced) / sum(r["value_nok"] for r in priced)
                   if priced else None)
        premium = (last[1] / avg_buy - 1) if (last and avg_buy) else None

        top = max(buys or rows, key=lambda r: abs(r["score"]))
        out.append({
            "market": market,
            "issuer": issuer,
            "symbol": symbol,
            "sector": profile.get("group") or "Unknown",
            "industry": profile.get("industry"),
            "market_cap": quote.get("market_cap"),
            "market_cap_currency": quote.get("currency"),
            "buy_score": round(buy_score, 2),
            "sell_score": round(sell_score, 2),
            "net_score": round(buy_score - sell_score, 2),
            "core_score": round(core_score, 2),
            "buys": len(buys),
            "sells": len(sells),
            "buyers": len(buyers),
            "sellers": len(sellers),
            "core_buyers": len(core_buyers),
            "buy_value_nok": round(sum(r["value_nok"] for r in buys), 0),
            "sell_value_nok": round(sum(r["value_nok"] for r in sells), 0),
            "avg_buy_price": None if avg_buy is None else round(avg_buy, 4),
            "last_price": None if not last else last[1],
            "last_date": None if not last else last[0],
            "price_currency": ser_cur or None,
            "premium_to_insiders": None if premium is None else round(premium, 4),
            "last_trade": max(r["date"] for r in rows),
            "top_insider": top["insider"],
            "top_role": top["role"],
            "trade_ids": [r["trade_id"] for r in sorted(rows, key=lambda r: r["date"], reverse=True)],
        })
    out.sort(key=lambda c: -c["net_score"])
    return out


def compute_signals(trades: list[dict], quotes: dict[str, dict], series: dict[str, dict],
                    profiles: dict[str, dict] | None = None, as_of: date | None = None,
                    cfg: SignalConfig = SignalConfig()) -> dict:
    """Score trades and rank companies. ``trades`` are dicts with ``symbol`` resolved."""
    as_of = as_of or date.today()
    profiles = profiles or {}
    scored = []
    for t in trades:
        s = score_trade(t, quotes.get(t.get("symbol") or ""), series.get(t.get("symbol") or ""), as_of, cfg)
        if s:
            scored.append(s)
    companies = rank_companies(scored, quotes, series, profiles, as_of, cfg)
    return {
        "as_of": as_of.isoformat(),
        "config": asdict(cfg),
        "companies": companies,
        "trades": {str(s["trade_id"]): s for s in scored},
    }


def horizon_start(as_of: date, cfg: SignalConfig = SignalConfig()) -> date:
    # Announcements can be published a few days after the trade.
    return as_of - timedelta(days=cfg.horizon_days + 7)
