"""Testumgebung: Aurena-DB (echtes Schema aus aurena-bot v03) als SQLite-Datei, Fake-HTTP für Preis-API,
OpenRouteService, E-Control und ntfy. Kein Netz nötig."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from kopfbot.app import build          # noqa: E402
from kopfbot.config import load_config  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
T0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)      # Di 11:00 in Wien


def iso_ms(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds")


class Resp:
    def __init__(self, status=200, data=None, text=None):
        self.status_code = status
        self._data = data
        self.text = text if text is not None else json.dumps(data)

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def price_result(value=400.0, p25=360.0, p75=450.0, conf=0.8, score=0.7, label="hoch", basis="sold"):
    return {"product": {"brand": "Makita", "model": "DHR243", "condition": "gebraucht_gut", "quantity": 1,
                        "is_bundle": False, "identification_confidence": 0.9},
            "price": {"currency": "EUR", "expected": value, "p25": p25, "p75": p75, "basis": "mixed", "per_unit": True,
                      "total_expected": value, "total_p25": p25, "total_p75": p75},
            "by_source": {}, "demand": {"score": score, "label": label, "basis": basis},
            "confidence": conf, "comparables": [], "reasoning": "Test", "warnings": []}


class FakeHttp:
    """Beantwortet alle externen Aufrufe. `values[lot_id]` steuert das Bewertungsergebnis."""

    def __init__(self):
        self.values: dict[str, dict] = {}
        self.posts: list = []
        self.gets: list = []
        self.ntfy: list = []
        self.evals: dict[str, dict] = {}
        self.full_async = True
        self.econtrol_down = False

    def _result_for(self, item):
        return self.values.get(item["source_id"], price_result())

    def post(self, url, json=None, data=None, headers=None, timeout=None, params=None):
        self.posts.append((url, json))
        if url.endswith("/v1/evaluations"):
            body = json
            out = {"id": f"id-{body['external_id']}", "external_id": body["external_id"]}
            if body["mode"] == "quick" or not self.full_async:
                out.update(status="done", result=self._result_for(body["item"]), error=None)
                self.evals[body["external_id"]] = out
                return Resp(200, out)
            out.update(status="queued")
            self.evals[body["external_id"]] = {**out, "_item": body["item"]}
            return Resp(202, out)
        if url.endswith("/openrouteservice/v2/directions/driving-car"):
            return Resp(200, {"routes": [{"summary": {"distance": 85000, "duration": 3900}}]})
        if url.startswith("http://ntfy"):
            self.ntfy.append(__import__("json").loads(data))
            return Resp(200, {"id": "x"})
        return Resp(404, {})

    def get(self, url, params=None, headers=None, timeout=None):
        self.gets.append((url, params))
        if url.endswith("/v1/evaluations"):
            e = self.evals.get(params["external_id"])
            return Resp(200, {k: v for k, v in e.items() if not k.startswith("_")}) if e else Resp(404, {})
        if url.endswith("/health"):
            return Resp(200, {"db": "ok", "llm": "ok", "willhaben": "ok", "ebay_api": "disabled", "queue": {}})
        if url.endswith("/pelias/v1/search"):
            return Resp(200, {"features": [{"geometry": {"coordinates": [16.37, 48.21]}}]})
        if "gas-stations" in url:
            if self.econtrol_down:
                return Resp(503, {})
            return Resp(200, [
                {"name": "Billig", "location": {"address": "A 1", "postalCode": "1010", "city": "Wien"},
                 "prices": [{"fuelType": params["fuelType"], "amount": 1.50}]},
                {"name": "Teurer", "location": {}, "prices": [{"fuelType": params["fuelType"], "amount": 1.60}]},
            ])
        return Resp(404, {})

    def finish_full(self, ext_id, result=None):
        e = self.evals[ext_id]
        e.update(status="done", result=result or self._result_for(e["_item"]), error=None)
        return {k: v for k, v in e.items() if not k.startswith("_")}


class AurenaDb:
    def __init__(self, path, archiv):
        self.path, self.archiv = path, archiv
        con = sqlite3.connect(path)
        con.executescript(open(os.path.join(HERE, "aurena_schema.sql")).read())
        con.commit()
        con.close()
        con = sqlite3.connect(archiv)
        con.executescript(open(os.path.join(HERE, "aurena_archiv_schema.sql")).read())
        con.close()
        self.add_auction(1, "Werkzeug Insolvenz", "Werkzeug, Maschinen", "Hauptstraße 5", "1100", "Wien")

    def con(self):
        return sqlite3.connect(self.path)

    def add_auction(self, aid, name, kat, street, plz, ort):
        con = self.con()
        for t, c, v in (("strasse", "name", street), ("plz", "plz", plz), ("ort", "name", ort)):
            con.execute(f"INSERT OR IGNORE INTO {t} ({c}) VALUES (?)", (v,))
        con.execute("INSERT INTO auktion (id, name, kategorien, strasse_id, plz_id, ort_id) VALUES (?,?,?,"
                    "(SELECT id FROM strasse WHERE name=?),(SELECT id FROM plz WHERE plz=?),(SELECT id FROM ort WHERE name=?))",
                    (aid, name, kat, street, plz, ort))
        con.commit()
        con.close()

    def add_lot(self, lid, title, ends_at, start=10.0, bid=None, bids=0, cat=5, aid=1, updated=None, desc=""):
        con = self.con()
        con.execute("INSERT INTO posten (id, auktion_id, losnummer, titel, beschreibung, url, bild_url, startgebot, endzeit, "
                    "anzahl_gebote, hoechstgebot, kategorie_id, aktualisiert) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (lid, aid, lid, title, desc, f"https://www.aurena.at/posten/{lid}/x", "https://bild/1_l.jpg", start,
                     iso_ms(ends_at), bids, bid, cat, iso_ms(updated or T0 - timedelta(minutes=1))))
        con.commit()
        con.close()

    def set_bid(self, lid, bid, bids, updated):
        con = self.con()
        con.execute("UPDATE posten SET hoechstgebot=?, anzahl_gebote=?, aktualisiert=? WHERE id=?",
                    (bid, bids, iso_ms(updated), lid))
        con.commit()
        con.close()

    def tasks(self):
        con = self.con()
        try:
            return con.execute("SELECT posten_id, kind, priority, status FROM enrichment_tasks ORDER BY id").fetchall()
        finally:
            con.close()


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def env(tmp_path):
    adb = AurenaDb(str(tmp_path / "aurena.db"), str(tmp_path / "aurena_archiv.db"))
    cfg = load_config(path=str(tmp_path / "nicht-da.json"), env={})
    cfg.update(db_file=str(tmp_path / "kopf.db"), aurena_db_file=adb.path, aurena_archiv_db_file=adb.archiv,
               heartbeat_file=str(tmp_path / "hb"), ors_api_key="test", ntfy_url="http://ntfy", preis_api_token="t",
               callback_secret="geheim", preis_api_url="http://preis-api:8000",
               default_profile={"name": "Standard", "address": "Stephansplatz 1, 1010 Wien", "fuel_type": "DIE",
                                "consumption_l_100km": 8.0})
    http = FakeHttp()
    cfg, store, kopf, sources = build(cfg, http=http)
    clock = Clock(T0)
    kopf._clock = clock
    kopf.ensure_default_profile()

    class E:
        pass
    e = E()
    e.cfg, e.store, e.kopf, e.sources, e.http, e.adb, e.clock = cfg, store, kopf, sources, http, adb, clock
    return e
