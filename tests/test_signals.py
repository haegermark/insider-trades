from datetime import date

import pytest
from fastapi.testclient import TestClient

from insider_trades.api import create_app
from insider_trades.models import TradeType
from insider_trades.parsers.norway import parse_announcement
from insider_trades.prices import PriceService, QuoteService
from insider_trades.render import render_html
from insider_trades.sectors import sector_group
from insider_trades.signals import SignalConfig, compute_signals, role_of, score_trade
from insider_trades.store import TradeQuery
from insider_trades.sync import sync_all
from tests.test_render import extract_data

AS_OF = date(2026, 6, 30)


def trade(**kw) -> dict:
    t = {
        "id": 1, "market": "NO", "issuer": "Foo ASA", "symbol": None, "trade_type": "buy",
        "published_at": "2026-06-30T08:00:00+00:00", "transaction_date": "2026-06-30",
        "insider_name": "Kari Nordmann", "position": "CEO", "close_associate": False,
        "quantity": 10_000, "price": 100.0, "currency": "NOK", "value": 1_000_000.0,
        "holding_after": None, "status": "current", "parse_confidence": 1.0,
    }
    t.update(kw)
    return t


# --- parser: holdings and employee programmes --------------------------------

@pytest.mark.parametrize("body,qty,after", [
    ("Trond Myklebust, EVP, has bought 6 000 shares at NOK 150. "
     "Following the transaction, Trond Myklebust holds a total of 10 328 shares in Vår Energi ASA.", 6000, 10328),
    ("Styremedlem Ola Nordmann har kjøpt 5 000 aksjer til kurs NOK 9,50. "
     "Etter transaksjonen eier Nordmann 20 000 aksjer.", 5000, 20000),
    ("On 20 November 2026, Michael Hansen, CEO of DFDS, purchased 6,500 DFDS shares. This purchase brings "
     "Michael Hansen's total shareholding in DFDS to 13,649 shares.", 6500, 13649),
    ("Trond Johannessen, Board Chair, today acquired 3,411 shares at NOK 10.26. New holding is 39,147 shares.",
     3411, 39147),
    ("Wingaard, CFO, bought 4,878 shares at NOK 60. Wingaard's total personal shareholding after this trade "
     "is 6,200 shares.", 4878, 6200),
])
def test_holding_after(body, qty, after):
    p = parse_announcement("Mandatory notification of trade", body, "Foo ASA")
    assert p.trade_type is TradeType.BUY
    assert p.quantity == qty
    assert p.holding_after == after


def test_holding_ignores_unrelated_numbers():
    body = ("Jon Doe, CEO, bought 1,000 shares at NOK 50. Founded in 1976, the company owns more than 70 stores "
            "and 2,000,000 treasury shares.")
    assert parse_announcement("Trade", body, "Foo ASA").holding_after is None


def test_holding_below_quantity_is_discarded_for_buys():
    body = "Jon Doe, CEO, bought 10,000 shares at NOK 50. Jon Doe holds 500 shares through Doe AS."
    assert parse_announcement("Trade", body, "Foo ASA").holding_after is None


@pytest.mark.parametrize("title,body", [
    ("Share Savings Plan Transaction",
     "Regin Jacobsen, CEO, purchased 76 shares as part of the share savings plan for employees."),
    ("Meldepliktig handel", "Følgende primærinnsidere har kjøpt aksjer gjennom bankens spareprogram for ansatte."),
    ("NRC Group ASA: Employee Share Purchase Program", "The CFO has bought 1,200 shares at NOK 5."),
])
def test_employee_programme_purchases_are_allotments(title, body):
    assert parse_announcement(title, body, "Foo ASA").trade_type is TradeType.ALLOTMENT


# --- sectors -----------------------------------------------------------------

def test_sector_groups():
    assert sector_group("Energy", "Oil & Gas Midstream") == "Shipping & transport"
    assert sector_group("Industrials", "Marine Shipping") == "Shipping & transport"
    assert sector_group("Consumer Defensive", "Farm Products") == "Seafood"
    assert sector_group("Energy", "Oil & Gas Integrated") == "Energy"
    assert sector_group("Financial Services", "Banks - Regional") == "Finance"
    assert sector_group(None, None) == "Unknown"


# --- model -------------------------------------------------------------------

@pytest.mark.parametrize("position,role", [
    ("CEO", "CEO"), ("Chairman", "Chair"), ("Deputy Chairman", "Deputy chair"), ("Board Member", "Board member"),
    ("Verkställande direktör (VD)", "CEO"), ("Styrelseordförande", "Chair"), ("Styrelseledamot", "Board member"),
    ("Chief Financial Officer (CFO)/Finance Director", "CFO"), ("Other senior executive", "Executive"),
    ("Primary Insider", "Other"), (None, "Other"),
])
def test_roles(position, role):
    assert role_of(position) == role


def test_reference_trade_scores_base():
    s = score_trade(trade(), None, None, AS_OF)
    assert s["score"] == pytest.approx(10.0)
    assert s["side"] == "buy"


def test_sells_are_negative_and_programmes_are_ignored():
    assert score_trade(trade(trade_type="sell"), None, None, AS_OF)["score"] == pytest.approx(-10.0)
    for skip in (dict(trade_type="allotment"), dict(trade_type="option_exercise"), dict(status="superseded"),
                 dict(suspect="bad price"), dict(value=None), dict(transaction_date="2025-11-01")):
        assert score_trade(trade(**skip), None, None, AS_OF) is None


def test_role_size_and_stake_factors():
    board = score_trade(trade(position="Board Member"), None, None, AS_OF)["score"]
    assert board == pytest.approx(7.0)
    big = score_trade(trade(value=10_000_000.0), None, None, AS_OF)["factors"]["size"]
    assert big == pytest.approx(1.6)
    doubled = score_trade(trade(holding_after=20_000), None, None, AS_OF)
    assert doubled["stake_change"] == pytest.approx(1.0) and doubled["factors"]["stake"] == pytest.approx(1.6)
    topped_up = score_trade(trade(holding_after=1_010_000), None, None, AS_OF)["factors"]["stake"]
    assert topped_up == pytest.approx(1.006)
    new = score_trade(trade(holding_after=10_000), None, None, AS_OF)["factors"]["stake"]
    assert new == SignalConfig().new_position


def test_market_cap_factors():
    small = {"market_cap": 500_000_000, "currency": "NOK"}
    s = score_trade(trade(), small, None, AS_OF)
    # 1M of a 500M company is 0.2 %: log10(20) decades above 0.01 %
    assert s["factors"]["cap_share"] == pytest.approx(1 + 0.2 * 1.30103, abs=1e-3)
    assert s["factors"]["company_size"] == 1.2
    large = score_trade(trade(), {"market_cap": 400e9, "currency": "NOK"}, None, AS_OF)
    assert large["factors"]["company_size"] == 0.85 and large["factors"]["cap_share"] == 1.0


def test_time_decay():
    s = score_trade(trade(transaction_date="2026-04-01"), None, None, AS_OF)
    assert s["age_days"] == 90 and s["factors"]["decay"] == pytest.approx(0.5)


def series(*closes, currency="NOK"):
    days = ["2026-06-30", "2026-07-01", "2026-07-02", "2026-07-03"]
    return {"currency": currency, "points": [{"date": d, "close": c} for d, c in zip(days, closes, strict=False)]}


def test_price_run_up_shrinks_buy_signal():
    s = score_trade(trade(), None, series(100, 110, 120), date(2026, 7, 2))
    assert s["move_since"] == pytest.approx(0.2)
    assert s["factors"]["price"] == pytest.approx(0.6)
    floor = score_trade(trade(), None, series(100, 200), date(2026, 7, 1))
    assert floor["factors"]["price"] == SignalConfig().price_floor


def test_price_dip_keeps_buy_signal_and_shrinks_sell_signal():
    dip = score_trade(trade(), None, series(100, 90), date(2026, 7, 1))
    assert dip["factors"]["price"] == pytest.approx(1.01)
    sell = score_trade(trade(trade_type="sell"), None, series(100, 90), date(2026, 7, 1))
    assert sell["factors"]["price"] == pytest.approx(0.8)


def test_price_in_other_currency_uses_close_on_trade_day():
    s = score_trade(trade(price=9.0, currency="USD", value=90_000.0), None, series(100, 110), date(2026, 7, 1))
    assert s["move_since"] == pytest.approx(0.1)


def test_company_ranking_clusters_and_unnamed_insiders():
    trades = [
        trade(id=1, insider_name="A", position="CEO"),
        trade(id=2, insider_name="B", position="Board Member"),
        trade(id=3, insider_name=None, position="Chairman"),
        trade(id=4, insider_name=None, position="Chairman"),
        trade(id=5, issuer="Bar ASA", trade_type="sell", insider_name="C"),
    ]
    sig = compute_signals(trades, {}, {}, {}, AS_OF)
    foo, bar = sig["companies"]
    assert foo["issuer"] == "Foo ASA" and foo["buyers"] == 3  # the two unnamed chairs are one person
    raw = 10 + 7 + 10 + 10
    assert foo["buy_score"] == pytest.approx(raw * 1.4)
    assert foo["core_buyers"] == 2 and foo["core_score"] == pytest.approx(30 * 1.2)
    assert bar["net_score"] == pytest.approx(-10.0) and bar["sellers"] == 1
    assert set(sig["trades"]) == {"1", "2", "3", "4", "5"}


def test_premium_to_insider_price():
    t = [trade(id=1, symbol="FOO.OL", price=100.0, value=1e6), trade(id=2, symbol="FOO.OL", price=110.0, value=3e6)]
    sig = compute_signals(t, {}, {"FOO.OL": series(100, 105)}, {"FOO.OL": {"group": "Energy"}}, date(2026, 7, 1))
    c = sig["companies"][0]
    assert c["avg_buy_price"] == pytest.approx(107.5)
    assert c["premium_to_insiders"] == pytest.approx(105 / 107.5 - 1, abs=1e-4)
    assert c["sector"] == "Energy"


# --- wiring ------------------------------------------------------------------

def test_profiles_are_fetched_and_cached(store, client):
    qs = QuoteService(client, store)
    info = qs.profiles(["ARR.OL", "NOPE.OL"])
    assert info["ARR.OL"]["group"] == "Technology"
    assert "NOPE.OL" not in info
    assert store.cache_get("profile:NOPE.OL", 3600) == ""


def test_api_signals(settings, store, client):
    sync_all(store, settings, since=date(2025, 9, 1), client=client)
    with TestClient(create_app(settings, store, client)) as c:
        sig = c.get("/api/signals", params={"as_of": "2025-09-10"}).json()
        by = {x["issuer"]: x for x in sig["companies"]}
        arr = by["Arribatec Group ASA"]
        assert arr["net_score"] > 0 and arr["sector"] == "Technology"
        assert by["Volvo, AB"]["sector"] == "Consumer"
        assert by["Investor AB"]["net_score"] < 0
        assert all(x["market"] == "NO" for x in
                   c.get("/api/signals", params={"as_of": "2025-09-10", "market": "NO"}).json()["companies"])


def test_render_embeds_signals(store, settings, client):
    sync_all(store, settings, since=date(2025, 9, 1), client=client)
    html = render_html(store, TradeQuery(limit=500), PriceService(client, store), as_of=date(2025, 9, 10))
    data = extract_data(html)
    names = {c["issuer"] for c in data["signals"]["companies"]}
    assert "Arribatec Group ASA" in names
    assert 'data-view="signals"' in html


def test_vice_chair_is_deputy():
    body = ("A.P. Møller Maritime ApS, a company closely related to Erik Bergöö, Vice\nChairperson of DOF Group ASA, "
            "has today purchased 819,401 shares at an average price of NOK 127.0624 per share.")
    p = parse_announcement("Mandatory notification of trade", body, "DOF Group ASA")
    assert p.position == "Deputy Chairman"
