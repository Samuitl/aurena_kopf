"""Spritpreise von E-Control (Spritpreisrechner) rund um die Profil-Adresse.

GET {econtrol_url}/search/gas-stations/by-address?latitude=..&longitude=..&fuelType=DIE|SUP|GAS&includeClosed=false
Antwort: Liste von Tankstellen mit "prices": [{"fuelType": "DIE", "amount": 1.539, ...}]. Die API liefert nur für
die günstigsten Tankstellen Preise; gezählt wird der günstigste (min) oder das Mittel der 3 günstigsten (avg3).
"""
from __future__ import annotations

import json
import logging
from datetime import timedelta

import requests

from .store import iso, now, parse_dt

log = logging.getLogger("kopf.fuel")


class FuelPrices:
    def __init__(self, cfg: dict, store, http=None):
        self.cfg, self.store = cfg, store
        self.http = http or requests.Session()

    def fetch(self, lat: float, lon: float, fuel_type: str) -> tuple[list[float], list[dict]]:
        self.store.count_usage("econtrol")
        r = self.http.get(f"{self.cfg['econtrol_url']}/search/gas-stations/by-address",
                          params={"latitude": lat, "longitude": lon, "fuelType": fuel_type, "includeClosed": "false"},
                          timeout=self.cfg.get("http_timeout_s", 20))
        r.raise_for_status()
        preise, stationen = [], []
        for st in r.json() or []:
            for p in st.get("prices") or []:
                if p.get("fuelType") == fuel_type and p.get("amount"):
                    preise.append(float(p["amount"]))
                    loc = st.get("location") or {}
                    stationen.append({"name": st.get("name"), "price": float(p["amount"]),
                                      "address": f"{loc.get('address', '')}, {loc.get('postalCode', '')} {loc.get('city', '')}",
                                      "distance": st.get("distance")})
        stationen.sort(key=lambda s: s["price"])
        return sorted(preise), stationen[:5]

    def price(self, lat: float | None, lon: float | None, fuel_type: str, fuel_settings: dict) -> tuple[float, str]:
        """(€/l, Quelle). Nie ein Fehler: Rückfall auf letzten bekannten Preis bzw. Ersatzpreis."""
        fallback = float(fuel_settings.get(f"fallback_{fuel_type}", 1.6))
        if lat is None or lon is None:
            return fallback, "Ersatzpreis (Profil ohne Koordinaten)"
        key = f"{lat:.2f},{lon:.2f},{fuel_type}"
        hit = self.store.one("SELECT price, at FROM fuel_prices WHERE key=?", (key,))
        alter_ok = hit and parse_dt(hit["at"]) > now() - timedelta(minutes=fuel_settings.get("cache_minutes", 60))
        if alter_ok and hit["price"]:
            return hit["price"], "E-Control"
        try:
            preise, stationen = self.fetch(lat, lon, fuel_type)
            if not preise:
                raise ValueError("keine Preise in der Antwort")
            p = preise[0] if fuel_settings.get("price_mode", "min") == "min" else sum(preise[:3]) / len(preise[:3])
            p = round(p, 3)
            self.store.execute("INSERT OR REPLACE INTO fuel_prices (key, price, stations, at) VALUES (?,?,?,?)",
                               (key, p, json.dumps(stationen, ensure_ascii=False), iso()))
            return p, "E-Control"
        except Exception as e:
            log.warning("E-Control nicht verfügbar (%s)", e)
            if hit and hit["price"]:
                return hit["price"], f"E-Control (Stand {hit['at'][:16]})"
            return fallback, "Ersatzpreis"

    def stations(self, lat, lon, fuel_type) -> list[dict]:
        hit = self.store.one("SELECT stations FROM fuel_prices WHERE key=?", (f"{lat:.2f},{lon:.2f},{fuel_type}",))
        return json.loads(hit["stations"]) if hit and hit["stations"] else []


def trip_cost(km_one_way: float | None, consumption_l_100km: float, price_per_l: float) -> float:
    if not km_one_way:
        return 0.0
    return round(2 * km_one_way * consumption_l_100km / 100 * price_per_l, 2)
