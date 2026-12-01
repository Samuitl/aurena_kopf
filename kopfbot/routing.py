"""Geocoding und Route, austauschbar: OpenRouteService, eigenes OSRM (+ Nominatim) oder keins.

Ergebnisse werden in kopf.db zwischengespeichert (geocode_cache, routes), damit jede Strecke nur einmal
abgefragt wird. ORS-Anfragen werden je Tag gezählt (api_usage) und vor dem Tageslimit gestoppt.
"""
from __future__ import annotations

import logging
import threading
import time

import requests

from .store import iso

log = logging.getLogger("kopf.routing")


class RoutingError(Exception):
    pass


class Router:
    def __init__(self, cfg: dict, store, http=None):
        self.cfg, self.store = cfg, store
        self.provider = cfg["routing_provider"]
        self.geocoder = cfg["geocoder"]
        self.http = http or requests.Session()
        self.timeout = cfg.get("http_timeout_s", 20)
        self._nominatim_lock = threading.Lock()
        self._nominatim_last = 0.0

    @property
    def available(self) -> bool:
        if self.provider == "none":
            return False
        if self.provider == "ors" or self.geocoder == "ors":
            return bool(self.cfg.get("ors_api_key"))
        return True

    # ------------------------------------------------------------- Geocoding
    @staticmethod
    def norm(address: str) -> str:
        return " ".join((address or "").replace("\n", ", ").split()).strip(" ,").lower()

    def geocode(self, address: str) -> tuple[float, float] | None:
        key = self.norm(address)
        if not key:
            return None
        hit = self.store.one("SELECT lat, lon FROM geocode_cache WHERE address=?", (key,))
        if hit:
            return (hit["lat"], hit["lon"]) if hit["lat"] is not None else None
        if self.geocoder == "ors":
            coords = self._geocode_ors(address)
        else:
            coords = self._geocode_nominatim(address)
        self.store.execute("INSERT OR REPLACE INTO geocode_cache (address, lat, lon, provider, at) VALUES (?,?,?,?,?)",
                           (key, coords[0] if coords else None, coords[1] if coords else None, self.geocoder, iso()))
        return coords

    def _limit(self, service: str, limit: int):
        if self.store.usage(service) >= max(0, limit - 20):
            raise RoutingError(f"Tageslimit {service} erreicht ({limit})")
        self.store.count_usage(service)

    def _geocode_ors(self, address):
        self._limit("ors_geocode", self.cfg["ors_geocode_daily_limit"])
        r = self.http.get(f"{self.cfg['ors_geocode_url'].rstrip('/')}/search",
                          params={"api_key": self.cfg["ors_api_key"], "text": address, "size": 1,
                                  "boundary.country": "AT,DE"}, timeout=self.timeout)
        if r.status_code != 200:
            raise RoutingError(f"ORS-Geocoding HTTP {r.status_code}: {r.text[:200]}")
        feats = r.json().get("features") or []
        if not feats:
            return None
        lon, lat = feats[0]["geometry"]["coordinates"][:2]
        return float(lat), float(lon)

    def _geocode_nominatim(self, address):
        with self._nominatim_lock:                     # Nutzungsregel: höchstens 1 Anfrage je Sekunde
            warte = 1.1 - (time.time() - self._nominatim_last)
            if warte > 0:
                time.sleep(warte)
            self._nominatim_last = time.time()
        self.store.count_usage("nominatim")
        r = self.http.get(f"{self.cfg['nominatim_url']}/search",
                          params={"q": address, "format": "json", "limit": 1, "countrycodes": "at,de"},
                          headers={"User-Agent": self.cfg["nominatim_user_agent"]}, timeout=self.timeout)
        if r.status_code != 200:
            raise RoutingError(f"Nominatim HTTP {r.status_code}")
        data = r.json()
        if not data:
            return None
        return float(data[0]["lat"]), float(data[0]["lon"])

    # ----------------------------------------------------------------- Route
    def route(self, start: tuple[float, float], ziel: tuple[float, float]) -> dict:
        """Einfache Strecke: {'km', 'minutes', 'provider'} (Hin- und Rückfahrt rechnet der Aufrufer)."""
        key = f"{start[0]:.4f},{start[1]:.4f}>{ziel[0]:.4f},{ziel[1]:.4f}"
        hit = self.store.one("SELECT km, minutes, provider FROM routes WHERE key=?", (key,))
        if hit:
            return hit
        if self.provider == "ors":
            self._limit("ors_route", self.cfg["ors_daily_limit"])
            r = self.http.post(f"{self.cfg['ors_directions_url'].rstrip('/')}/directions/driving-car",
                               json={"coordinates": [[start[1], start[0]], [ziel[1], ziel[0]]]},
                               headers={"Authorization": self.cfg["ors_api_key"]}, timeout=self.timeout)
            if r.status_code != 200:
                raise RoutingError(f"ORS-Route HTTP {r.status_code}: {r.text[:200]}")
            s = r.json()["routes"][0]["summary"]
            km, minutes = s.get("distance", 0) / 1000, s.get("duration", 0) / 60
        elif self.provider == "osrm":
            self.store.count_usage("osrm")
            r = self.http.get(f"{self.cfg['osrm_url']}/route/v1/driving/{start[1]},{start[0]};{ziel[1]},{ziel[0]}",
                              params={"overview": "false"}, timeout=self.timeout)
            if r.status_code != 200 or r.json().get("code") != "Ok":
                raise RoutingError(f"OSRM HTTP {r.status_code}")
            route = r.json()["routes"][0]
            km, minutes = route["distance"] / 1000, route["duration"] / 60
        else:
            raise RoutingError("Routing ist ausgeschaltet")
        out = {"km": round(km, 1), "minutes": round(minutes, 0), "provider": self.provider}
        self.store.execute("INSERT OR REPLACE INTO routes (key, km, minutes, provider, at) VALUES (?,?,?,?,?)",
                           (key, out["km"], out["minutes"], self.provider, iso()))
        return out

    def lot_route(self, profile: dict, lot: dict) -> dict | None:
        """Route vom Profil zum Auktionsort des Postens; None, wenn nicht ermittelbar."""
        if not (profile.get("lat") and profile.get("lon")):
            return None
        adresse = ", ".join(x for x in (lot.get("street"), f"{lot.get('postcode') or ''} {lot.get('city') or ''}".strip(),
                                         "Österreich") if x)
        if not (lot.get("postcode") or lot.get("city")):
            return None
        ziel = self.geocode(adresse)
        if ziel is None and lot.get("street"):            # Straße unbekannt → Ort reicht für die Entfernung
            ziel = self.geocode(f"{lot.get('postcode') or ''} {lot.get('city') or ''}, Österreich")
        if ziel is None:
            return None
        r = dict(self.route((profile["lat"], profile["lon"]), ziel))
        r["dest"] = ziel
        return r
