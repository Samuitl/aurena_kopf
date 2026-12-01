"""Vorfilter je Profil (vor jeder Bewertung). Jeder Schritt liefert einen Grund."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache

from .settings import STATES, state_of_postcode
from .store import parse_dt


@dataclass
class FilterResult:
    passed: bool
    step: str = ""
    reason: str = ""


@lru_cache(maxsize=512)
def _rx(pattern: str):
    try:
        return re.compile(pattern, re.I)
    except re.error:
        return re.compile(re.escape(pattern), re.I)


def _any(patterns, text):
    for p in patterns or []:
        if _rx(p).search(text or ""):
            return p
    return None


def prefilter(lot: dict, eff, category_names: dict[int, str], route: dict | None = None,
              now: datetime | None = None) -> FilterResult:
    f = eff["filters"]
    prof = eff.profile
    now = now or datetime.now(timezone.utc)

    # 1. Zeit
    ende = parse_dt(lot.get("ends_at"))
    if ende is None:
        return FilterResult(False, "zeit", "keine Endzeit")
    rest_min = (ende - now).total_seconds() / 60
    if rest_min < f["min_minutes_to_end"]:
        return FilterResult(False, "zeit", f"endet in {rest_min:.0f} min (< {f['min_minutes_to_end']})")
    if rest_min > f["max_days_to_end"] * 1440:
        return FilterResult(False, "zu_frueh", f"endet erst in {rest_min / 1440:.1f} Tagen (wird später geprüft)")

    # 2. Region
    states = prof.get("states") or []
    if states:
        st = state_of_postcode(lot.get("postcode"))
        if st is None:
            return FilterResult(False, "region", f"Bundesland unbekannt (PLZ {lot.get('postcode') or '–'})")
        if st not in states:
            return FilterResult(False, "region", f"{STATES[st]} nicht im Profil")
    if route is not None and route.get("km") is not None:
        if prof.get("max_km") and route["km"] > prof["max_km"]:
            return FilterResult(False, "region", f"{route['km']:.0f} km (> {prof['max_km']:g})")
        if prof.get("max_minutes") and route["minutes"] > prof["max_minutes"]:
            return FilterResult(False, "region", f"{route['minutes']:.0f} min Fahrt (> {prof['max_minutes']:g})")

    # 3. Kategorien
    cat = category_names.get(lot.get("category_id")) or ""
    if f["categories_include"]:
        if not cat:
            return FilterResult(False, "kategorie", f"Kategorie {lot.get('category_id')} ohne Namen")
        if not any(cat.lower() == c.lower() or cat.lower().startswith(c.lower() + " >") for c in f["categories_include"]):
            return FilterResult(False, "kategorie", f"Kategorie „{cat}“ nicht gewählt")
    if cat and any(cat.lower() == c.lower() or cat.lower().startswith(c.lower() + " >") for c in f["categories_exclude"]):
        return FilterResult(False, "kategorie", f"Kategorie „{cat}“ ausgeschlossen")
    akat = lot.get("auction_categories") or ""
    if f["auction_text_include"] and not _any(f["auction_text_include"], akat):
        return FilterResult(False, "kategorie", "Auktionskategorie passt nicht")
    hit = _any(f["auction_text_exclude"], akat)
    if hit:
        return FilterResult(False, "kategorie", f"Auktionskategorie enthält „{hit}“")

    # 4. Stichwörter
    text = f"{lot.get('title') or ''}\n{lot.get('description') or ''}"
    if f["keywords_include"] and not _any(f["keywords_include"], text):
        return FilterResult(False, "stichwort", "kein gewünschtes Stichwort")
    hit = _any(f["keywords_exclude"], text)
    if hit:
        return FilterResult(False, "stichwort", f"enthält „{hit}“")

    # 5. Preis
    preis = lot.get("current_bid") if (lot.get("bid_count") or 0) > 0 else lot.get("start_price")
    preis = preis or 0
    if preis < (f["price_min"] or 0):
        return FilterResult(False, "preis", f"Gebot {preis:.0f} € < {f['price_min']:g} €")
    if f["price_max"] and preis > f["price_max"]:
        return FilterResult(False, "preis", f"Gebot {preis:.0f} € > {f['price_max']:g} €")
    if f.get("max_bid_count") is not None and (lot.get("bid_count") or 0) > f["max_bid_count"]:
        return FilterResult(False, "preis", f"{lot.get('bid_count')} Gebote (> {f['max_bid_count']})")
    return FilterResult(True, "", "ok")
