"""Aufgeld und MwSt eines Postens bestimmen.

Reihenfolge: 1. Überschreibung der Auktion im Dashboard, 2. Detailantwort des Postens (Feldpfade aus
config `fee_paths`, sonst Suche nach typischen Feldnamen), 3. Standard aus den Einstellungen.
Die Feldnamen in der Aurena-Detailantwort sind ungeprüft → `kopf.py probe-detail <posten>`.
"""
from __future__ import annotations

import re

PREMIUM_KEYS = re.compile(r"(premium|commission|aufgeld|auktionsgeb|buyer.?fee|auctionfee|fee.?percent)", re.I)
VAT_KEYS = re.compile(r"(vat|mwst|tax|ust)", re.I)


def walk(obj, path=""):
    """Alle Zahlen (auch als Text) mit ihrem Pfad, z. B. ('auction.buyerPremium', 18.0)."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from walk(v, f"{path}.{k}" if path else str(k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from walk(v, f"{path}[{i}]")
    elif isinstance(obj, bool):
        return
    elif isinstance(obj, (int, float)):
        yield path, float(obj)
    elif isinstance(obj, str):
        m = re.fullmatch(r"\s*(\d{1,2}(?:[.,]\d+)?)\s*%?\s*", obj)
        if m:
            yield path, float(m.group(1).replace(",", "."))


def get_path(obj, path: str):
    cur = obj
    for teil in re.findall(r"[^.\[\]]+|\[\d+\]", path):
        if teil.startswith("["):
            i = int(teil[1:-1])
            if not isinstance(cur, list) or i >= len(cur):
                return None
            cur = cur[i]
        else:
            if not isinstance(cur, dict) or teil not in cur:
                return None
            cur = cur[teil]
    return cur


def as_pct(v) -> float | None:
    try:
        x = float(str(v).replace(",", ".").rstrip("%"))
    except (TypeError, ValueError):
        return None
    if x < 0 or x > 100:
        return None
    return x / 100 if x > 1 else x


def from_detail(detail: dict | None, fee_paths: dict) -> tuple[float | None, float | None, str]:
    if not detail:
        return None, None, ""
    prem = vat = None
    for p in fee_paths.get("buyer_premium_pct", []):
        prem = as_pct(get_path(detail, p))
        if prem is not None:
            break
    for p in fee_paths.get("vat_pct", []):
        vat = as_pct(get_path(detail, p))
        if vat is not None:
            break
    if prem is not None or vat is not None:
        return prem, vat, "Detail"
    # Suche nach typischen Feldnamen (nur, wenn genau ein plausibler Wert passt)
    pc = {as_pct(v) for k, v in walk(detail) if PREMIUM_KEYS.search(k.split(".")[-1]) and as_pct(v) is not None}
    vc = {as_pct(v) for k, v in walk(detail) if VAT_KEYS.search(k.split(".")[-1]) and as_pct(v) is not None}
    prem = pc.pop() if len(pc) == 1 else None
    vat = vc.pop() if len(vc) == 1 else None
    if prem is not None or vat is not None:
        return prem, vat, "Detail (Feldsuche)"
    return None, None, ""


def resolve(auction_override: dict | None, detail: dict | None, fee_paths: dict, defaults: dict) -> tuple[float, float, str]:
    prem, vat, quelle = None, None, []
    if auction_override:
        prem, vat = auction_override.get("buyer_premium_pct"), auction_override.get("vat_pct")
        if prem is not None or vat is not None:
            quelle.append("Auktion (Dashboard)")
    if prem is None or vat is None:
        p2, v2, q = from_detail(detail, fee_paths)
        if (prem is None and p2 is not None) or (vat is None and v2 is not None):
            quelle.append(q)
        prem = p2 if prem is None else prem
        vat = v2 if vat is None else vat
    if prem is None or vat is None:
        quelle.append("Standard")
    prem = defaults["buyer_premium_pct"] if prem is None else prem
    vat = defaults["vat_pct"] if vat is None else vat
    return prem, vat, " + ".join(quelle)
