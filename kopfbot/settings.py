"""Fachliche Einstellungen: Standardwerte, Feldbeschreibungen fürs Dashboard, Profil-Überlagerung.

Globale Einstellungen stehen als JSON je Block in der Tabelle `settings`. Ein Profil kann die Blöcke
PROFILE_BLOCKS übernehmen (NULL) oder eigene Werte haben (JSON mit allen Feldern des Blocks).
"""
from __future__ import annotations

import copy
from dataclasses import dataclass

DEFAULT_SETTINGS: dict = {
    "filters": {
        "min_minutes_to_end": 20,
        "max_days_to_end": 14,
        "categories_include": [],
        "categories_exclude": [],
        "auction_text_include": [],
        "auction_text_exclude": [],
        "keywords_include": [],
        "keywords_exclude": [r"\bdefekt\b", "ersatzteil", "bastler"],
        "price_min": 0.0,
        "price_max": 3000.0,
        "max_bid_count": None,
        "min_expected_value": 30.0,
        "min_demand_score": 0.4,
        "min_demand_score_supply_only": 0.2,
        "min_confidence": 0.5,
        "quick_tolerance": 1.3,
    },
    "margin": {"min_pct": 0.20, "min_eur": 40.0, "target_pct": 0.35, "target_eur": 80.0},
    "selling": {"channel": "willhaben", "fee_pct": 0.0, "fee_fix": 0.0, "ship_out": 0.0, "handling_fix": 0.0},
    "risk": {"risk_base": 0.05, "risk_per_missing_conf": 0.30, "risk_bundle": 0.10, "risk_low_demand": 0.10},
    "fees": {"buyer_premium_pct": 0.18, "vat_pct": 0.20},
    "schedule": {
        "refresh_minutes_before_end": 180,
        "info_minutes_before_end": 150,
        "final_minutes_before_end": 15,
        "reeval_max_age_hours": 24,
        "quiet_enabled": True,
        "quiet_start": "23:00",
        "quiet_end": "07:00",
    },
    "fuel": {
        "enabled": True,
        "price_mode": "min",
        "fallback_DIE": 1.60,
        "fallback_SUP": 1.65,
        "fallback_GAS": 1.40,
        "cache_minutes": 60,
    },
    "routing": {"enabled": True},
    "notify": {
        "main_topic": "aurena-deals",
        "admin_topic": "aurena-admin",
        "high_priority_eur": 150.0,
        "exit_push": True,
        "final_push": True,
    },
    "bid_increments": {"table": [[0, 1], [50, 2], [200, 5], [1000, 10], [5000, 50]]},
}

PROFILE_BLOCKS = ("filters", "margin", "selling")

# Feldtypen: int, float, pct (0.2 ↔ 20 %), list (eine Zeile je Eintrag), bool, time (HH:MM),
# text, select:<a>|<b>, optint/optfloat (leer erlaubt), increments
FIELDS: dict[str, list[tuple[str, str, str, str]]] = {
    "filters": [
        ("min_minutes_to_end", "Mindest-Restzeit (min)", "int", "kürzer laufende Posten werden nicht mehr bewertet"),
        ("max_days_to_end", "Höchste Restzeit (Tage)", "float", ""),
        ("categories_include", "Kategorien (nur diese)", "list", "Namen aus dem Tab Kategorien; leer = alle"),
        ("categories_exclude", "Kategorien ausschließen", "list", ""),
        ("auction_text_include", "Auktions-Kategorietext enthält", "list", "Freitext der Auktion, z. B. Werkzeug"),
        ("auction_text_exclude", "Auktions-Kategorietext ohne", "list", ""),
        ("keywords_include", "Stichwörter (mind. eins)", "list", "reguläre Ausdrücke auf Titel + Beschreibung; leer = alle"),
        ("keywords_exclude", "Stichwörter ausschließen", "list", r"z. B. \bdefekt\b"),
        ("price_min", "Gebot ab (€)", "float", ""),
        ("price_max", "Gebot bis (€)", "float", ""),
        ("max_bid_count", "Höchstens Gebote", "optint", "leer = egal"),
        ("min_expected_value", "Mindest-Wiederverkaufswert (€)", "float", ""),
        ("min_demand_score", "Mindest-Nachfrage (0–1)", "float", "mit Verkaufsdaten"),
        ("min_demand_score_supply_only", "Mindest-Nachfrage ohne Verkaufsdaten", "float", "willhaben hat noch kaum Verkaufsdaten"),
        ("min_confidence", "Mindest-Sicherheit (0–1)", "float", ""),
        ("quick_tolerance", "Toleranz Schnellbewertung", "float", "1,3 = Schnellwert darf 30 % daneben liegen"),
    ],
    "margin": [
        ("min_pct", "Mindestmarge (%)", "pct", "Höchstgebot: darüber wird die Marge verfehlt"),
        ("min_eur", "Mindestgewinn (€)", "float", ""),
        ("target_pct", "Zielmarge (%)", "pct", "Zielgebot: vorsichtige Zahl"),
        ("target_eur", "Zielgewinn (€)", "float", ""),
    ],
    "selling": [
        ("channel", "Verkaufskanal", "select:willhaben|ebay|vinted|andere", ""),
        ("fee_pct", "Verkaufsgebühr (%)", "pct", ""),
        ("fee_fix", "Verkaufsgebühr fix (€)", "float", ""),
        ("ship_out", "Versand an Käufer (€)", "float", "nur wenn du ihn trägst"),
        ("handling_fix", "Sonstiges je Posten (€)", "float", "z. B. Reinigung, Verpackung"),
    ],
    "risk": [
        ("risk_base", "Grundabschlag (%)", "pct", ""),
        ("risk_per_missing_conf", "Abschlag bei fehlender Sicherheit (%)", "pct", "× (1 − Sicherheit)"),
        ("risk_bundle", "Abschlag Bündel (%)", "pct", ""),
        ("risk_low_demand", "Abschlag geringe Nachfrage (%)", "pct", ""),
    ],
    "fees": [
        ("buyer_premium_pct", "Aufgeld Standard (%)", "pct", "wenn die Auktion keinen eigenen Wert hat"),
        ("vat_pct", "MwSt Standard (%)", "pct", "auf Zuschlag + Aufgeld"),
    ],
    "schedule": [
        ("refresh_minutes_before_end", "Gebot frisch holen (min vor Ende)", "int", ""),
        ("info_minutes_before_end", "Los-Info senden (min vor Ende)", "int", ""),
        ("final_minutes_before_end", "Endspurt (min vor Ende)", "int", ""),
        ("reeval_max_age_hours", "Neu bewerten, wenn älter als (h)", "float", ""),
        ("quiet_enabled", "Ruhezeit an", "bool", ""),
        ("quiet_start", "Ruhezeit ab", "time", ""),
        ("quiet_end", "Ruhezeit bis", "time", ""),
    ],
    "fuel": [
        ("enabled", "Spritkosten einrechnen", "bool", "aus = Spritkosten nur 0 €"),
        ("price_mode", "Spritpreis", "select:min|avg3", "min = billigste Tankstelle, avg3 = Mittel der 3 billigsten"),
        ("fallback_DIE", "Ersatzpreis Diesel (€/l)", "float", "wenn E-Control nicht erreichbar"),
        ("fallback_SUP", "Ersatzpreis Super (€/l)", "float", ""),
        ("fallback_GAS", "Ersatzpreis Gas (€/kg)", "float", ""),
        ("cache_minutes", "Preis zwischenspeichern (min)", "int", ""),
    ],
    "routing": [
        ("enabled", "Route berechnen", "bool", "aus = keine Entfernung, keine Spritkosten, kein Regionsfilter"),
    ],
    "notify": [
        ("main_topic", "Hauptkanal (ntfy-Topic)", "text", ""),
        ("admin_topic", "Systemkanal", "text", "Ausfälle, Fehler"),
        ("high_priority_eur", "Hohe Priorität ab Gewinn (€)", "float", ""),
        ("exit_push", "Push „Aussteigen“", "bool", ""),
        ("final_push", "Push „Endspurt“", "bool", ""),
    ],
    "bid_increments": [
        ("table", "Gebotsschritte", "increments", "ab Preis:Schritt, z. B. 0:1, 50:2, 200:5"),
    ],
}

BLOCK_TITLES = {
    "filters": "Filter", "margin": "Marge", "selling": "Verkauf", "risk": "Risiko-Abschläge",
    "fees": "Aufgeld & MwSt", "schedule": "Zeitplan", "fuel": "Sprit", "routing": "Route",
    "notify": "Benachrichtigungen", "bid_increments": "Gebotsschritte",
}

FUEL_TYPES = {"DIE": "Diesel", "SUP": "Super", "GAS": "Gas"}

# Bundesländer nach PLZ-Bereich (grob: die Bereiche folgen nicht exakt den Landesgrenzen)
STATES = {"W": "Wien", "N": "Niederösterreich", "B": "Burgenland", "O": "Oberösterreich", "S": "Salzburg",
          "T": "Tirol", "V": "Vorarlberg", "St": "Steiermark", "K": "Kärnten"}


def state_of_postcode(plz: str | None) -> str | None:
    p = (plz or "").strip()
    if len(p) != 4 or not p.isdigit():
        return None
    if p[0] == "1":
        return "W"
    if p[:2] == "24" or p[0] == "7":
        return "B"
    if p[0] in "23":
        return "N"
    if p[0] == "4":
        return "O"
    if p[0] == "5":
        return "S"
    if p[0] == "6":
        return "V" if p[:2] in ("67", "68", "69") else "T"
    if p[0] == "8":
        return "St"
    if p[0] == "9":
        return "T" if p[:2] == "99" else "K"      # 99xx = Osttirol
    return None


def merged_defaults(overrides: dict | None) -> dict:
    out = copy.deepcopy(DEFAULT_SETTINGS)
    for block, vals in (overrides or {}).items():
        if block in out and isinstance(vals, dict):
            out[block].update(vals)
    return out


@dataclass
class Effective:
    """Wirksame Einstellungen eines Profils (globale Blöcke, ggf. durch das Profil ersetzt)."""
    profile: dict
    s: dict

    def __getitem__(self, block):
        return self.s[block]


def effective(global_settings: dict, profile: dict) -> Effective:
    s = copy.deepcopy(global_settings)
    for block in PROFILE_BLOCKS:
        own = profile.get(block)
        if own:
            merged = dict(s[block])
            merged.update(own)
            s[block] = merged
    return Effective(profile=profile, s=s)


# ------------------------------------------------------------------ Formulare
def format_value(ftype: str, value) -> str:
    if value is None:
        return ""
    if ftype == "pct":
        return f"{float(value) * 100:g}"
    if ftype == "list":
        return "\n".join(str(v) for v in value)
    if ftype == "increments":
        return ", ".join(f"{a:g}:{b:g}" for a, b in value)
    if ftype == "bool":
        return "1" if value else ""
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


def parse_value(ftype: str, raw: str | None):
    raw = (raw or "").strip()
    if ftype == "bool":
        return raw in ("1", "on", "true", "ja")
    if ftype == "list":
        return [z.strip() for z in raw.replace("\r", "").split("\n") if z.strip()]
    if ftype in ("optint", "optfloat") and raw == "":
        return None
    if ftype in ("int", "optint"):
        return int(float(raw.replace(",", ".")))
    if ftype in ("float", "optfloat"):
        return float(raw.replace(",", "."))
    if ftype == "pct":
        return float(raw.replace(",", ".").rstrip("%").strip()) / 100.0
    if ftype == "time":
        h, m = raw.split(":")
        if not (0 <= int(h) < 24 and 0 <= int(m) < 60):
            raise ValueError("Uhrzeit ungültig")
        return f"{int(h):02d}:{int(m):02d}"
    if ftype == "increments":
        out = []
        for teil in raw.replace(";", ",").split(","):
            if teil.strip():
                a, b = teil.split(":")
                out.append([float(a.replace(" ", "")), float(b.replace(" ", ""))])
        out.sort()
        if not out or out[0][0] != 0:
            raise ValueError("Gebotsschritte müssen bei 0 beginnen")
        return out
    if ftype.startswith("select:"):
        erlaubt = ftype[7:].split("|")
        if raw not in erlaubt:
            raise ValueError(f"erlaubt: {', '.join(erlaubt)}")
        return raw
    return raw


def parse_block(block: str, form: dict) -> dict:
    """Formularfelder `<block>.<key>` → Werte. Fehler als ValueError mit Feldname."""
    out = {}
    for key, label, ftype, _ in FIELDS[block]:
        name = f"{block}.{key}"
        try:
            out[key] = parse_value(ftype, form.get(name))
        except (ValueError, TypeError) as e:
            raise ValueError(f"{BLOCK_TITLES[block]} – {label}: {e or 'ungültig'}") from None
    return out
