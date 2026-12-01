"""Rechnung: Höchstgebot (Mindestmarge), Zielgebot (Wunschmarge), Gewinn. Rein deterministisch, ohne Netz.

Bezeichnungen (alle Beträge in EUR, für das ganze Los):
  V      erwarteter Wiederverkaufswert, V_low unteres Quartil
  N(P)   Netto-Erlös beim Verkauf zum Preis P:  P · (1 − fee_pct) − fee_fix − ship_out
  r      Risiko-Abschlag,  N_r = N · (1 − r)
  C(b)   Einkaufskosten bei Gebot b:  a · b + k,  a = (1 + Aufgeld) · (1 + MwSt),  k = Sprit + Sonstiges
Bedingung: Gewinn G = N_r − C ≥ min_eur  und  G ≥ min_pct · C
  → C_max = min(N_r − min_eur, N_r / (1 + min_pct)),  b_max = (C_max − k) / a, abgerundet auf den Gebotsschritt
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field


def increment_for(price: float, table: list) -> float:
    step = table[0][1] if table else 1
    for start, s in table:
        if price >= start:
            step = s
    return float(step)


def floor_to_increment(b: float, table: list) -> float:
    """Abrunden auf ein gültiges Gebot (Vielfaches des Schritts im jeweiligen Preisbereich)."""
    if b <= 0:
        return 0.0
    step = increment_for(b, table)
    return math.floor(b / step + 1e-9) * step


def next_bid(current_bid: float | None, bid_count: int | None, start_price: float | None, table: list) -> float:
    """Niedrigstes Gebot, das jetzt noch möglich ist."""
    if current_bid and (bid_count or 0) > 0:
        return current_bid + increment_for(current_bid, table)
    return float(start_price or current_bid or 0)


@dataclass
class Inputs:
    value: float | None               # V
    value_low: float | None           # V_low
    confidence: float = 0.0
    demand_score: float | None = None
    demand_label: str | None = None
    demand_basis: str = "none"
    is_bundle: bool = False
    current_bid: float | None = None
    bid_count: int | None = 0
    start_price: float | None = None
    premium_pct: float = 0.18
    vat_pct: float = 0.20
    fuel_cost: float = 0.0
    own_value: bool = False           # Wert aus „Überschreiben“: Sicherheit/Nachfrage spielen keine Rolle
    force_watch: bool = False         # „Merken“: Filter/Marge spielen für die Meldung keine Rolle


@dataclass
class Result:
    hard_limit: float | None = None
    target_bid: float | None = None
    next_bid: float = 0.0
    profit_at_hard: float | None = None
    profit_at_target: float | None = None
    margin_pct_at_target: float | None = None
    profit_at_current: float | None = None
    cost_at_target: float | None = None
    reachable: bool = False
    push: bool = False
    reasons: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    breakdown: dict = field(default_factory=dict)

    def as_dict(self):
        return asdict(self)


def net_proceeds(price: float, selling: dict) -> float:
    return price * (1 - selling.get("fee_pct", 0)) - selling.get("fee_fix", 0) - selling.get("ship_out", 0)


def risk(inp: Inputs, risk_cfg: dict) -> float:
    if inp.own_value:
        return risk_cfg.get("risk_base", 0)
    r = risk_cfg.get("risk_base", 0) + risk_cfg.get("risk_per_missing_conf", 0) * (1 - max(0.0, min(1.0, inp.confidence)))
    if inp.is_bundle:
        r += risk_cfg.get("risk_bundle", 0)
    if inp.demand_label == "niedrig":
        r += risk_cfg.get("risk_low_demand", 0)
    return max(0.0, min(0.9, r))


def max_bid(value: float, min_pct: float, min_eur: float, a: float, k: float, r: float,
            selling: dict, table: list) -> float | None:
    nr = net_proceeds(value, selling) * (1 - r)
    c_max = min(nr - min_eur, nr / (1 + min_pct))
    b = (c_max - k) / a
    if b <= 0:
        return None
    return floor_to_increment(b, table)


def profit(value: float, bid: float, a: float, k: float, r: float, selling: dict) -> tuple[float, float]:
    """Gewinn und Kosten beim Gebot bid (mit Risiko-Abschlag auf den Erlös)."""
    cost = a * bid + k
    return net_proceeds(value, selling) * (1 - r) - cost, cost


def compute(inp: Inputs, eff) -> Result:
    """eff: wirksame Einstellungen (settings.Effective oder dict mit den Blöcken)."""
    margin, selling, risk_cfg, filt = eff["margin"], eff["selling"], eff["risk"], eff["filters"]
    table = eff["bid_increments"]["table"]
    res = Result()
    a = (1 + inp.premium_pct) * (1 + inp.vat_pct)
    k = (inp.fuel_cost or 0) + selling.get("handling_fix", 0)
    res.next_bid = next_bid(inp.current_bid, inp.bid_count, inp.start_price, table)
    if not inp.value or inp.value <= 0:
        res.reasons.append("kein Wiederverkaufswert")
        return res
    v_low = inp.value_low if inp.value_low and inp.value_low > 0 else inp.value * 0.8
    if not (inp.value_low and inp.value_low > 0):
        res.warnings.append("unteres Quartil fehlt, 80 % des Werts angenommen")
    r = risk(inp, risk_cfg)

    hard = max_bid(inp.value, margin["min_pct"], margin["min_eur"], a, k, r, selling, table)
    target_pct = max(margin["target_pct"], margin["min_pct"])
    target_eur = max(margin["target_eur"], margin["min_eur"])
    target = max_bid(v_low, target_pct, target_eur, a, k, r, selling, table)
    if hard is not None and target is not None and target > hard:
        target = hard
    res.hard_limit, res.target_bid = hard, target
    if hard is not None:
        res.profit_at_hard = round(profit(inp.value, hard, a, k, r, selling)[0], 2)
    if target is not None:
        g, c = profit(inp.value, target, a, k, r, selling)
        res.profit_at_target, res.cost_at_target = round(g, 2), round(c, 2)
        res.margin_pct_at_target = round(g / c, 4) if c > 0 else None
    cur = max(inp.current_bid or 0, inp.start_price or 0) if (inp.bid_count or 0) > 0 else (inp.start_price or 0)
    res.profit_at_current = round(profit(inp.value, res.next_bid, a, k, r, selling)[0], 2)

    def kosten(b):
        z = round(b * inp.premium_pct, 2)
        m = round((b + z) * inp.vat_pct, 2)
        return {"gebot": b, "aufgeld": z, "mwst": m, "sprit": round(inp.fuel_cost or 0, 2),
                "sonstiges": round(selling.get("handling_fix", 0), 2), "summe": round(a * b + k, 2)}

    res.breakdown = {
        "wert": round(inp.value, 2), "wert_unten": round(v_low, 2), "risiko_pct": round(r, 4),
        "netto_erloes": round(net_proceeds(inp.value, selling) * (1 - r), 2),
        "verkauf": {"kanal": selling.get("channel"), "gebuehr_pct": selling.get("fee_pct", 0),
                    "gebuehr_fix": selling.get("fee_fix", 0), "versand": selling.get("ship_out", 0)},
        "aufgeld_pct": inp.premium_pct, "mwst_pct": inp.vat_pct, "faktor": round(a, 4),
        "bei_hoechstgebot": kosten(hard) if hard is not None else None,
        "bei_zielgebot": kosten(target) if target is not None else None,
        "aktuell": cur,
    }

    res.reachable = hard is not None and hard >= res.next_bid
    if hard is None:
        res.reasons.append("Marge auch bei 0 € nicht erreichbar")
    elif not res.reachable:
        res.reasons.append(f"Höchstgebot {hard:.0f} € < nächstes Gebot {res.next_bid:.0f} €")

    ok = res.reachable
    if not inp.own_value:
        if inp.confidence < filt["min_confidence"]:
            ok = False
            res.reasons.append(f"Sicherheit {inp.confidence:.2f} < {filt['min_confidence']:.2f}")
        schwelle = filt["min_demand_score_supply_only"] if inp.demand_basis != "sold" else filt["min_demand_score"]
        if inp.demand_score is not None and inp.demand_score < schwelle:
            ok = False
            res.reasons.append(f"Nachfrage {inp.demand_score:.2f} < {schwelle:.2f}")
        if inp.demand_basis == "supply_only":
            res.warnings.append("Nachfrage nur aus dem Angebot geschätzt (noch keine Verkaufsdaten)")
        if inp.value < filt.get("min_expected_value", 0):
            ok = False
            res.reasons.append(f"Wert {inp.value:.0f} € < {filt['min_expected_value']:.0f} €")
    res.push = ok or (inp.force_watch and hard is not None)
    if inp.force_watch and not ok:
        res.warnings.append("gemerkt: wird trotz Filter/Marge gemeldet")
    return res


def quick_check(value: float | None, eff, premium_pct: float, vat_pct: float, fuel_cost: float,
                current_bid: float | None, bid_count: int | None, start_price: float | None) -> tuple[bool, str]:
    """Grobe Prüfung nach der Schnellbewertung: lässt der Wert × Toleranz überhaupt Platz für die Marge?"""
    if not value or value <= 0:
        return False, "Schnellbewertung ohne Preis"
    tol = eff["filters"].get("quick_tolerance", 1.3)
    table = eff["bid_increments"]["table"]
    a = (1 + premium_pct) * (1 + vat_pct)
    k = fuel_cost + eff["selling"].get("handling_fix", 0)
    hard = max_bid(value * tol, eff["margin"]["min_pct"], eff["margin"]["min_eur"], a, k, 0.0, eff["selling"], table)
    nb = next_bid(current_bid, bid_count, start_price, table)
    if hard is None or hard < nb:
        return False, f"Schnellwert {value:.0f} € (× {tol:g}) lässt keine Marge über {nb:.0f} €"
    if value * tol < eff["filters"].get("min_expected_value", 0):
        return False, f"Schnellwert {value:.0f} € zu niedrig"
    return True, f"Schnellwert {value:.0f} €, grob bis {hard:.0f} €"
