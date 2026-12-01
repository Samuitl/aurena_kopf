import pytest

from kopfbot import decision as dec
from kopfbot.settings import DEFAULT_SETTINGS, effective, parse_block, parse_value, format_value, state_of_postcode

TABLE = [[0, 1], [50, 2], [200, 5], [1000, 10]]


def eff(**over):
    s = {k: dict(v) for k, v in DEFAULT_SETTINGS.items()}
    s["risk"] = {"risk_base": 0, "risk_per_missing_conf": 0, "risk_bundle": 0, "risk_low_demand": 0}
    for block, vals in over.items():
        s[block].update(vals)
    return effective(s, {"id": 1, "name": "T"})


def test_increments():
    assert dec.floor_to_increment(57.9, TABLE) == 56
    assert dec.floor_to_increment(233, TABLE) == 230
    assert dec.next_bid(120, 3, 10, TABLE) == 122
    assert dec.next_bid(None, 0, 10, TABLE) == 10


def test_hoechstgebot_ohne_risiko():
    # V=400, keine Gebühren, Aufgeld 18 %, MwSt 20 % → a = 1,416; Sprit 20
    # Mindestmarge 20 % / 40 €: C_max = min(400-40, 400/1,2=333,33) = 333,33 → b = (333,33-20)/1,416 = 221,28 → 220
    r = dec.compute(dec.Inputs(value=400, value_low=360, confidence=1, demand_score=0.8, demand_basis="sold",
                               current_bid=100, bid_count=3, premium_pct=0.18, vat_pct=0.20, fuel_cost=20), eff())
    assert r.hard_limit == 220
    # Gewinn beim Höchstgebot: 400 - (1,416·220 + 20) = 68,48
    assert r.profit_at_hard == pytest.approx(68.48, abs=0.01)
    assert r.profit_at_hard >= 0.2 * (1.416 * 220 + 20) - 0.01
    # Zielgebot: V_low=360, 35 % / 80 € → C_max = min(280, 266,67) → b = (266,67-20)/1,416 = 174,2 → 174
    assert r.target_bid == 174
    assert r.push and r.reachable
    k = r.breakdown["bei_hoechstgebot"]
    assert k["aufgeld"] == pytest.approx(39.6) and k["mwst"] == pytest.approx(51.92) and k["summe"] == pytest.approx(331.52)


def test_null_mwst_hoeheres_aufgeld():
    r = dec.compute(dec.Inputs(value=400, value_low=360, confidence=1, current_bid=None, bid_count=0, start_price=10,
                               premium_pct=0.22, vat_pct=0.0), eff())
    # a = 1,22 → b = 333,33/1,22 = 273,2 → 270
    assert r.hard_limit == 270


def test_nicht_erreichbar_und_gruende():
    r = dec.compute(dec.Inputs(value=400, value_low=360, confidence=1, current_bid=300, bid_count=10,
                               premium_pct=0.18, vat_pct=0.2), eff())
    assert not r.reachable and not r.push
    assert "Höchstgebot" in r.reasons[0]


def test_sicherheit_und_nachfrage():
    r = dec.compute(dec.Inputs(value=400, value_low=360, confidence=0.3, demand_score=0.1, demand_basis="sold",
                               current_bid=50, bid_count=1), eff())
    assert not r.push
    assert any("Sicherheit" in x for x in r.reasons) and any("Nachfrage" in x for x in r.reasons)
    # ohne Verkaufsdaten gilt die niedrigere Schwelle (0,2)
    r = dec.compute(dec.Inputs(value=400, value_low=360, confidence=0.9, demand_score=0.25, demand_basis="supply_only",
                               current_bid=50, bid_count=1), eff())
    assert r.push


def test_eigener_wert_ignoriert_sicherheit():
    r = dec.compute(dec.Inputs(value=500, value_low=500, confidence=0.0, own_value=True, force_watch=True,
                               current_bid=50, bid_count=1), eff())
    assert r.push and r.hard_limit > 50


def test_risiko_abschlag():
    e = eff(risk={"risk_base": 0.05, "risk_per_missing_conf": 0.3, "risk_bundle": 0.1, "risk_low_demand": 0.1})
    r1 = dec.compute(dec.Inputs(value=400, value_low=360, confidence=1.0, current_bid=10, bid_count=1), e)
    r2 = dec.compute(dec.Inputs(value=400, value_low=360, confidence=0.5, is_bundle=True, demand_label="niedrig",
                                current_bid=10, bid_count=1), e)
    assert r2.hard_limit < r1.hard_limit
    assert r2.breakdown["risiko_pct"] == pytest.approx(0.05 + 0.15 + 0.1 + 0.1)


def test_quick_check():
    ok, _ = dec.quick_check(300, eff(), 0.18, 0.2, 0, 100, 2, 10)
    assert ok
    ok, grund = dec.quick_check(100, eff(), 0.18, 0.2, 0, 150, 2, 10)
    assert not ok and "Marge" in grund


def test_formularwerte():
    assert parse_value("pct", "18") == pytest.approx(0.18)
    assert format_value("pct", 0.2) == "20"
    assert parse_value("list", "a\n\n b \n") == ["a", "b"]
    assert parse_value("increments", "0:1, 50:2") == [[0, 1], [50, 2]]
    with pytest.raises(ValueError):
        parse_value("increments", "10:1")
    assert parse_value("time", "7:5") == "07:05"
    form = {f"margin.{k}": v for k, v in {"min_pct": "25", "min_eur": "50", "target_pct": "40", "target_eur": "90"}.items()}
    assert parse_block("margin", form) == {"min_pct": 0.25, "min_eur": 50.0, "target_pct": 0.40, "target_eur": 90.0}
    with pytest.raises(ValueError, match="Mindestgewinn"):
        parse_block("margin", {**form, "margin.min_eur": "abc"})


def test_bundesland():
    assert state_of_postcode("1100") == "W"
    assert state_of_postcode("8010") == "St"
    assert state_of_postcode("6900") == "V"
    assert state_of_postcode("9900") == "T"
    assert state_of_postcode("7000") == "B"
    assert state_of_postcode("3100") == "N"
    assert state_of_postcode("x") is None
