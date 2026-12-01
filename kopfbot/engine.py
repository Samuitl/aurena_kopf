"""Ablauf des Kopfs: Posten übernehmen → Vorfilter je Profil → quick → full → Entscheidung je Profil →
Beobachtung (frische Gebote) → Los-Info / Aussteigen / Endspurt → Ergebnis.

Zustände eines Postens (lots.stage):
  new            neu übernommen, noch nicht gefiltert
  later          läuft noch zu lange (max_days_to_end), wird alle later_recheck_hours neu geprüft
  filtered_out   kein Profil passt (Grund in stage_reason / filter_results)
  waiting_quick  Schnellbewertung läuft (nur wenn die Preis-API quick nicht sofort beantwortet)
  quick_rejected Schnellbewertung lässt keine Marge / Nachfrage zu
  waiting_full   Vollbewertung beauftragt
  evaluated      Entscheidung je Profil liegt vor (Tabelle decisions)
  error          Bewertung fehlgeschlagen
  ended          beendet, Zuschlag übernommen
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import decision as dec
from . import fees as feesmod
from .filters import prefilter
from .fuel import trip_cost
from .price_client import PriceApiError, PriceClient, lot_value
from .routing import RoutingError
from .settings import FUEL_TYPES, effective
from .store import iso, jdump, jload, parse_dt

log = logging.getLogger("kopf")

LOT_FIELDS = ("auction_id", "auction_name", "auction_categories", "losnummer", "title", "description", "url",
              "image_url", "category_id", "street", "postcode", "city", "start_price", "current_bid", "bid_count",
              "last_bid_at", "ends_at", "source_updated")
ACTIVE_STAGES = ("waiting_full", "evaluated")


def _fmt_eur(v) -> str:
    if v is None:
        return "–"
    return f"{v:,.0f} €".replace(",", ".")


def _fmt_dauer(minutes: float) -> str:
    minutes = max(0, int(round(minutes)))
    if minutes < 60:
        return f"{minutes} min"
    h, m = divmod(minutes, 60)
    if h < 48:
        return f"{h} h {m:02d} min" if m else f"{h} h"
    return f"{h // 24} Tagen"


class Kopf:
    def __init__(self, cfg, store, aurena, price: PriceClient, router, fuel, notifier, clock=None):
        self.cfg, self.store, self.aurena, self.price = cfg, store, aurena, price
        self.router, self.fuel, self.notifier = router, fuel, notifier
        self._clock = clock
        self.tz = ZoneInfo(cfg.get("timezone", "Europe/Vienna"))

    def now(self) -> datetime:
        return self._clock() if self._clock else datetime.now(timezone.utc)

    # =============================================================== Profile
    def ensure_default_profile(self) -> None:
        if self.store.scalar("SELECT COUNT(*) FROM profiles"):
            return
        d = self.cfg.get("default_profile") or {}
        pid = self.store.save_profile({"name": d.get("name", "Standard"), "active": True,
                                       "address": d.get("address", ""), "fuel_type": d.get("fuel_type", "DIE"),
                                       "consumption_l_100km": d.get("consumption_l_100km", 7.0),
                                       "routing_enabled": True, "states": [], "ntfy_mode": "main"})
        log.info("Profil „%s“ angelegt", d.get("name", "Standard"))
        self.geocode_profile(pid)

    def geocode_profile(self, pid: int) -> str | None:
        """Adresse des Profils in Koordinaten umwandeln (nur wenn sie sich geändert hat). Gibt einen Fehlertext zurück."""
        p = self.store.profile(pid)
        if not p or not (p.get("address") or "").strip():
            self.store.save_profile({"lat": None, "lon": None, "geocoded_address": None}, pid)
            return None
        if p.get("geocoded_address") == p["address"] and p.get("lat"):
            return None
        if not self.router.available:
            return "Routing ist nicht eingerichtet (kein Anbieter/Schlüssel)"
        try:
            c = self.router.geocode(p["address"])
        except RoutingError as e:
            return str(e)
        if c is None:
            return "Adresse nicht gefunden"
        self.store.save_profile({"lat": c[0], "lon": c[1], "geocoded_address": p["address"]}, pid)
        return None

    def contexts(self):
        """(Einstellungen, [(Profil, wirksame Einstellungen)]) für alle aktiven Profile."""
        s = self.store.settings()
        return s, [(p, effective(s, p)) for p in self.store.profiles(active_only=True)]

    def category_names(self) -> dict[int, str]:
        return {r["id"]: r["name"] for r in self.store.all("SELECT id, name FROM categories WHERE name IS NOT NULL AND name != ''")}

    # ================================================================ Sync
    def sync(self) -> dict:
        """Neue und geänderte Posten aus der Aurena-DB übernehmen."""
        since, _ = self.store.get_state("aurena_since")
        rows = self.aurena.lots_changed_since(since, now=self.now())
        neu = geaendert = 0
        max_upd = since
        t = iso(self.now())
        for r in rows:
            if r.get("source_updated") and (max_upd is None or r["source_updated"] > max_upd):
                max_upd = r["source_updated"]
            alt = self.store.one("SELECT lot_id, current_bid, ends_at, stage FROM lots WHERE lot_id=?", (r["lot_id"],))
            if alt is None:
                cols = ("lot_id",) + LOT_FIELDS + ("stage", "first_seen_at", "last_synced_at")
                vals = [r["lot_id"]] + [r.get(c) for c in LOT_FIELDS] + ["new", t, t]
                self.store.execute(f"INSERT INTO lots ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", vals)
                self.store.execute("INSERT INTO stage_log (lot_id, from_stage, to_stage, reason, at) VALUES (?,?,?,?,?)",
                                   (r["lot_id"], None, "new", "aus Aurena übernommen", t))
                neu += 1
            else:
                self._update_lot(r)
                geaendert += 1
        if max_upd and max_upd != since:
            self.store.set_state("aurena_since", max_upd)
        return {"neu": neu, "aktualisiert": geaendert}

    def _update_lot(self, r: dict) -> None:
        sets = ", ".join(f"{c}=?" for c in LOT_FIELDS)
        self.store.execute(f"UPDATE lots SET {sets}, last_synced_at=? WHERE lot_id=?",
                           [r.get(c) for c in LOT_FIELDS] + [iso(self.now()), r["lot_id"]])

    def refresh_from_source(self, lot_ids: list[int]) -> None:
        """Frische Werte (Gebot, Endzeit) direkt aus der Aurena-DB, ohne auf den nächsten Sync zu warten."""
        if not lot_ids:
            return
        for r in self.aurena.lots_by_ids(lot_ids).values():
            self._update_lot(r)

    # ============================================================ Vorfilter
    def route_for(self, profile: dict, lot: dict, settings: dict) -> dict | None:
        if not (settings["routing"]["enabled"] and profile.get("routing_enabled") and self.router.available):
            return None
        try:
            return self.router.lot_route(profile, lot)
        except RoutingError as e:
            log.warning("Route für Posten %s / Profil %s: %s", lot["lot_id"], profile["name"], e)
            return None
        except Exception as e:
            log.warning("Route für Posten %s / Profil %s: %s: %s", lot["lot_id"], profile["name"], type(e).__name__, e)
            return None

    def screen(self, lot: dict) -> list[int]:
        """Vorfilter für alle aktiven Profile. Rückgabe: IDs der Profile, die passen."""
        settings, ctx = self.contexts()
        cats = self.category_names()
        passed, gruende = [], []
        t = iso(self.now())
        for prof, eff in ctx:
            ov = self.store.override(lot["lot_id"], prof["id"])
            if ov and ov["action"] == "ignore":
                fr_pass, step, reason = False, "ignoriert", "im Dashboard ignoriert"
            else:
                route = None
                if prof.get("max_km") or prof.get("max_minutes"):
                    route = self.route_for(prof, lot, settings)
                fr = prefilter(lot, eff, cats, route, now=self.now())
                fr_pass, step, reason = fr.passed, fr.step, fr.reason
                if ov and ov["action"] == "watch" and not fr_pass:
                    fr_pass, step, reason = True, "", f"gemerkt (Filter: {reason})"
            self.store.execute("INSERT OR REPLACE INTO filter_results (lot_id, profile_id, passed, failed_step, reason, at) "
                               "VALUES (?,?,?,?,?,?)", (lot["lot_id"], prof["id"], int(fr_pass), step, reason, t))
            if fr_pass:
                passed.append(prof["id"])
            else:
                gruende.append(f"{prof['name']}: {reason}")
        if not passed:
            spaeter = any(r["failed_step"] == "zu_frueh" for r in self.store.all(
                "SELECT failed_step FROM filter_results WHERE lot_id=?", (lot["lot_id"],)))
            stage = "later" if spaeter else "filtered_out"
            self.store.set_stage(lot["lot_id"], stage, "; ".join(gruende)[:500] or "kein aktives Profil")
            self.store.execute("UPDATE lots SET stage_changed_at=? WHERE lot_id=?", (t, lot["lot_id"]))
        return passed

    def passed_profiles(self, lot_id: int) -> list[int]:
        return [r["profile_id"] for r in self.store.all(
            "SELECT profile_id FROM filter_results WHERE lot_id=? AND passed=1", (lot_id,))]

    # ============================================================ Bewertung
    def _external_id(self, lot_id: int, mode: str) -> str:
        n = (self.store.scalar("SELECT COUNT(*) FROM evaluations WHERE lot_id=? AND mode=?", (lot_id, mode)) or 0) + 1
        return f"aurena:{lot_id}:{mode}:{n}"

    def _item(self, lot: dict) -> dict:
        try:
            bilder = self.aurena.image_urls(lot["lot_id"])
        except Exception:
            bilder = [lot["image_url"]] if lot.get("image_url") else []
        return PriceClient.build_item(lot, bilder, self.category_names().get(lot.get("category_id")))

    def _deadline(self, lot) -> str | None:
        e = parse_dt(lot.get("ends_at"))
        return e.astimezone(self.tz).isoformat(timespec="seconds") if e else None

    def submit(self, lot: dict, mode: str, priority: int = 5) -> dict | None:
        ext = self._external_id(lot["lot_id"], mode)
        t = iso(self.now())
        self.store.execute("INSERT INTO evaluations (lot_id, external_id, mode, status, requested_at) VALUES (?,?,?,?,?)",
                           (lot["lot_id"], ext, mode, "requested", t))
        try:
            code, body = self.price.submit(ext, mode, self._item(lot), self._deadline(lot), priority=priority,
                                           callback=(mode == "full"))
        except Exception as e:
            self.store.execute("UPDATE evaluations SET status='failed', error=?, finished_at=? WHERE external_id=?",
                               (f"{type(e).__name__}: {e}"[:500], t, ext))
            raise
        self.store.execute("UPDATE evaluations SET api_id=?, status=? WHERE external_id=?",
                           (body.get("id"), body.get("status", "queued"), ext))
        if body.get("status") in ("done", "insufficient_data", "failed"):
            self.handle_result(body, external_id=ext)
        return body

    def handle_result(self, body: dict, external_id: str | None = None) -> None:
        """Ergebnis aus Callback, Abfrage oder sofortiger Antwort verarbeiten (idempotent)."""
        ext = body.get("external_id") or external_id
        ev = self.store.one("SELECT * FROM evaluations WHERE external_id=?", (ext,))
        if ev is None:
            log.warning("Ergebnis zu unbekanntem Auftrag %s", ext)
            return
        status = body.get("status")
        if status not in ("done", "insufficient_data", "failed"):
            self.store.execute("UPDATE evaluations SET status=?, last_polled_at=? WHERE id=?",
                               (status, iso(self.now()), ev["id"]))
            return
        if ev["status"] in ("done", "insufficient_data", "failed") and ev["result"]:
            return                                         # schon verarbeitet (Callback + Abfrage)
        self.store.execute("UPDATE evaluations SET status=?, result=?, error=?, finished_at=?, api_id=COALESCE(api_id, ?) "
                           "WHERE id=?", (status, jdump(body.get("result")), jdump(body.get("error")),
                                          iso(self.now()), body.get("id"), ev["id"]))
        lot = self.store.lot(ev["lot_id"])
        if lot is None or lot["stage"] == "ended":
            return
        if ev["mode"] == "quick":
            self.after_quick(lot, body)
        else:
            self.after_full(lot, body)

    def after_quick(self, lot: dict, body: dict) -> None:
        if body.get("status") == "failed":
            self.store.set_stage(lot["lot_id"], "error", f"Schnellbewertung fehlgeschlagen: {body.get('error')}"[:500])
            return
        result = body.get("result") or {}
        value, _ = lot_value(result)
        demand = result.get("demand") or {}
        settings, ctx = self.contexts()
        ids = set(self.passed_profiles(lot["lot_id"]))
        weiter, gruende = [], []
        for prof, eff in ctx:
            if prof["id"] not in ids:
                continue
            ov = self.store.override(lot["lot_id"], prof["id"])
            if ov and ov["action"] == "watch":
                weiter.append(prof["id"])
                continue
            f = eff["filters"]
            schwelle = f["min_demand_score"] if demand.get("basis") == "sold" else f["min_demand_score_supply_only"]
            if demand.get("score") is not None and demand["score"] < schwelle:
                gruende.append(f"{prof['name']}: Nachfrage {demand['score']:.2f} < {schwelle:.2f}")
                continue
            ok, grund = dec.quick_check(value, eff, settings["fees"]["buyer_premium_pct"], settings["fees"]["vat_pct"],
                                        0.0, lot.get("current_bid"), lot.get("bid_count"), lot.get("start_price"))
            if ok:
                weiter.append(prof["id"])
            else:
                gruende.append(f"{prof['name']}: {grund}")
        if not weiter:
            self.store.set_stage(lot["lot_id"], "quick_rejected", "; ".join(gruende)[:500])
            return
        try:
            self.aurena.enqueue("detail", [lot["lot_id"]], priority=3)     # für Aufgeld/MwSt
            self.store.execute("UPDATE lots SET detail_requested_at=? WHERE lot_id=?", (iso(self.now()), lot["lot_id"]))
        except Exception as e:
            log.warning("Detail-Auftrag für Posten %s nicht angelegt: %s", lot["lot_id"], e)
        self.request_full(lot, f"Schnellwert {value or 0:.0f} € → Vollbewertung")

    def request_full(self, lot: dict, reason: str) -> None:
        self.store.set_stage(lot["lot_id"], "waiting_full", reason)
        self.store.execute("UPDATE lots SET eval_count = eval_count + 1 WHERE lot_id=?", (lot["lot_id"],))
        rest_h = (parse_dt(lot["ends_at"]) - self.now()).total_seconds() / 3600
        prio = 2 if rest_h < 6 else 4 if rest_h < 48 else 6
        try:
            self.submit(lot, "full", priority=prio)
        except Exception as e:
            self.store.set_stage(lot["lot_id"], "error", f"Preis-API: {e}"[:500])

    def after_full(self, lot: dict, body: dict) -> None:
        if body.get("status") == "failed":
            if self.store.lot(lot["lot_id"])["stage"] != "evaluated":     # alte Entscheidung bleibt gültig
                self.store.set_stage(lot["lot_id"], "error", f"Vollbewertung fehlgeschlagen: {body.get('error')}"[:500])
            return
        res = self.decide(lot["lot_id"])
        n_push = sum(1 for r in res if r["push"])
        self.store.set_stage(lot["lot_id"], "evaluated",
                             f"{n_push} von {len(res)} Profilen lohnend" if res else "kein Profil")

    # =========================================================== Entscheidung
    def lot_fees(self, lot: dict, settings: dict) -> tuple[float, float, str]:
        ov = self.store.one("SELECT buyer_premium_pct, vat_pct FROM auction_fees WHERE auction_id=?", (lot["auction_id"],))
        detail = None
        try:
            detail = self.aurena.detail(lot["lot_id"])
        except Exception:
            pass
        prem, vat, quelle = feesmod.resolve(ov, detail, self.cfg.get("fee_paths") or {}, settings["fees"])
        self.store.execute("UPDATE lots SET fee_premium=?, fee_vat=?, fee_source=? WHERE lot_id=?",
                           (prem, vat, quelle, lot["lot_id"]))
        return prem, vat, quelle

    def fuel_for(self, prof: dict, lot: dict, settings: dict) -> tuple[float, dict | None, str]:
        route = self.route_for(prof, lot, settings)
        if route is None:
            return 0.0, None, "keine Route" if settings["routing"]["enabled"] and prof.get("routing_enabled") else "Route aus"
        if not settings["fuel"]["enabled"]:
            return 0.0, route, "Sprit aus"
        preis, quelle = self.fuel.price(prof.get("lat"), prof.get("lon"), prof.get("fuel_type", "DIE"), settings["fuel"])
        cost = trip_cost(route["km"], prof.get("consumption_l_100km") or 7.0, preis)
        return cost, route, f"{FUEL_TYPES.get(prof.get('fuel_type'), '')} {preis:.3f} €/l ({quelle})".strip()

    def decide(self, lot_id: int) -> list[dict]:
        """Entscheidung je passendem Profil neu rechnen (mit dem aktuellen Gebot) und speichern."""
        lot = self.store.lot(lot_id)
        ev = self.store.latest_eval(lot_id, "full", done_only=True)
        if lot is None or ev is None:
            return []
        result = ev["result"] or {}
        settings, ctx = self.contexts()
        prem, vat, fee_src = self.lot_fees(lot, settings)
        ids = set(self.passed_profiles(lot_id))
        value, value_low = lot_value(result)
        demand = result.get("demand") or {}
        product = result.get("product") or {}
        out = []
        t = iso(self.now())
        for prof, eff in ctx:
            if prof["id"] not in ids:
                continue
            ov = self.store.override(lot_id, prof["id"])
            if ov and ov["action"] == "ignore":
                continue
            own = ov is not None and ov["action"] == "watch" and ov.get("own_value")
            fuel_cost, route, fuel_src = self.fuel_for(prof, lot, settings)
            inp = dec.Inputs(
                value=ov["own_value"] if own else value,
                value_low=ov["own_value"] if own else value_low,
                confidence=float(result.get("confidence") or 0), demand_score=demand.get("score"),
                demand_label=demand.get("label"), demand_basis=demand.get("basis") or "none",
                is_bundle=bool(product.get("is_bundle")), current_bid=lot.get("current_bid"),
                bid_count=lot.get("bid_count"), start_price=lot.get("start_price"),
                premium_pct=prem, vat_pct=vat, fuel_cost=fuel_cost, own_value=bool(own),
                force_watch=bool(ov and ov["action"] == "watch"))
            r = dec.compute(inp, eff)
            warn = list(r.warnings) + list(result.get("warnings") or [])
            if "Standard" in fee_src:
                warn.append(f"Aufgeld/MwSt aus Standardwert ({prem * 100:g} % / {vat * 100:g} %)")
            if own:
                warn.append(f"eigener Wert {own:.0f} € statt Bewertung")
            bd = dict(r.breakdown)
            bd["gebuehren_quelle"] = fee_src
            bd["sprit_quelle"] = fuel_src
            bd["route"] = route
            row = {"lot_id": lot_id, "profile_id": prof["id"], "evaluation_id": ev["id"], "at": t,
                   "passed": int(r.push), "push": int(r.push), "reason": "; ".join(r.reasons) or "lohnt sich",
                   "current_bid": lot.get("current_bid"), "hard_limit": r.hard_limit, "target_bid": r.target_bid,
                   "profit_at_hard": r.profit_at_hard, "profit_at_target": r.profit_at_target,
                   "profit_at_current": r.profit_at_current, "margin_pct_at_target": r.margin_pct_at_target,
                   "value": inp.value, "value_low": inp.value_low, "fuel_cost": fuel_cost,
                   "km": route["km"] if route else None, "minutes": route["minutes"] if route else None,
                   "breakdown": jdump(bd), "warnings": jdump(warn)}
            cols = list(row)
            self.store.execute(f"INSERT OR REPLACE INTO decisions ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                               [row[c] for c in cols])
            row["profile"] = prof
            row["next_bid"] = r.next_bid
            out.append(row)
        return out

    # ============================================================ Zeitplan
    def _quiet(self, sched: dict, dt: datetime) -> bool:
        if not sched.get("quiet_enabled"):
            return False
        lt = dt.astimezone(self.tz).time()
        qs = dtime.fromisoformat(sched["quiet_start"])
        qe = dtime.fromisoformat(sched["quiet_end"])
        return (qs <= lt or lt < qe) if qs > qe else (qs <= lt < qe)

    def info_time(self, ends_at: datetime, sched: dict) -> datetime:
        """Zeitpunkt der Los-Info. Liegt er in der Ruhezeit, wird er auf den Beginn dieser Ruhezeit vorgezogen."""
        t = ends_at - timedelta(minutes=sched["info_minutes_before_end"])
        if not self._quiet(sched, t):
            return t
        lt = t.astimezone(self.tz)
        qs = dtime.fromisoformat(sched["quiet_start"])
        start = lt.replace(hour=qs.hour, minute=qs.minute, second=0, microsecond=0)
        if start > lt:
            start -= timedelta(days=1)
        return (start - timedelta(minutes=1)).astimezone(timezone.utc)

    # ============================================================== Jobs
    def job_scan(self) -> dict:
        stats = self.sync()
        stats["gefiltert"] = self.process_new(self.cfg.get("scan_batch", 20000), quick=False)
        return stats

    def process_new(self, limit: int, quick: bool = True) -> int:
        """Vorfilter für neue Posten; mit quick=True auch Schnellbewertung für die passenden."""
        n = 0
        grenze = iso(self.now() - timedelta(hours=self.cfg.get("later_recheck_hours", 6)))
        for lot in self.store.all("SELECT * FROM lots WHERE stage='new' OR (stage='later' AND stage_changed_at < ?) "
                                  "ORDER BY ends_at LIMIT ?", (grenze, limit)):
            if lot["ends_at"] and parse_dt(lot["ends_at"]) <= self.now():
                self.store.set_stage(lot["lot_id"], "filtered_out", "schon beendet")
                continue
            passed = self.screen(lot)
            n += 1
            if passed:
                self.store.set_stage(lot["lot_id"], "waiting_quick", f"passt zu {len(passed)} Profil(en)")
                if quick:
                    self._quick(lot)
        return n

    def _quick(self, lot: dict) -> None:
        try:
            self.submit(lot, "quick", priority=3)
        except Exception as e:
            log.warning("Schnellbewertung Posten %s: %s", lot["lot_id"], e)
            self.store.set_stage(lot["lot_id"], "waiting_quick", f"Preis-API nicht erreichbar: {e}"[:300])

    def job_evaluate(self) -> dict:
        """Neue Posten filtern + quick; offene Schnellbewertungen erneut schicken; full-Aufträge abfragen."""
        batch = self.cfg.get("evaluate_batch", 20)
        self.process_new(batch)
        # Schnellbewertungen, die noch fehlen (Preis-API war weg) oder hängen
        offen = self.store.all(
            "SELECT l.* FROM lots l WHERE l.stage='waiting_quick' AND l.ends_at > ? AND NOT EXISTS ("
            " SELECT 1 FROM evaluations e WHERE e.lot_id=l.lot_id AND e.mode='quick' AND e.status IN ('queued','running')"
            " AND e.requested_at > ?) ORDER BY l.ends_at LIMIT ?",
            (iso(self.now()), iso(self.now() - timedelta(minutes=10)), batch))
        for lot in offen:
            self._quick(lot)
        # Abfrage als Rückfall für Callbacks
        grenze = iso(self.now() - timedelta(minutes=self.cfg.get("full_poll_minutes", 3)))
        polled = 0
        for ev in self.store.all(
                "SELECT * FROM evaluations WHERE status IN ('queued','running','requested') "
                "AND COALESCE(last_polled_at, requested_at) < ? ORDER BY requested_at LIMIT 50", (grenze,)):
            try:
                body = self.price.get_by_external(ev["external_id"])
            except Exception as e:
                log.debug("Abfrage %s: %s", ev["external_id"], e)
                break
            self.store.execute("UPDATE evaluations SET last_polled_at=? WHERE id=?", (iso(self.now()), ev["id"]))
            if body:
                self.handle_result(body, external_id=ev["external_id"])
            polled += 1
        return {"quick_neu": len(offen), "abgefragt": polled}

    def _refresh_interval(self, rest_min: float) -> float:
        return 1 if rest_min < 10 else 3 if rest_min < 30 else 15

    def job_watch(self) -> dict:
        """Gebote frisch halten, neu bewerten, Los-Info / Aussteigen / Endspurt senden."""
        settings = self.store.settings()
        sched = settings["schedule"]
        jetzt = self.now()
        lots = self.store.all(f"SELECT * FROM lots WHERE stage IN ({','.join('?' * len(ACTIVE_STAGES))}) AND ends_at > ?",
                              (*ACTIVE_STAGES, iso(jetzt - timedelta(minutes=5))))
        if not lots:
            return {}
        self.refresh_from_source([l["lot_id"] for l in lots])
        stats = {"refresh": 0, "info": 0, "exit": 0, "final": 0, "neu_bewertet": 0}
        for lot in lots:
            lot = self.store.lot(lot["lot_id"])
            ende = parse_dt(lot["ends_at"])
            rest = (ende - jetzt).total_seconds() / 60
            if rest <= 0:
                continue
            decs = self.store.all("SELECT * FROM decisions WHERE lot_id=?", (lot["lot_id"],))
            interessant = any(d["push"] for d in decs) or bool(
                self.store.scalar("SELECT 1 FROM overrides WHERE lot_id=? AND action='watch'", (lot["lot_id"],)))
            info_t = self.info_time(ende, sched)

            # 1. Gebote frisch holen
            if rest <= sched["refresh_minutes_before_end"] and (interessant or lot["stage"] == "waiting_full"):
                letzte = parse_dt(lot["refresh_requested_at"])
                faellig = letzte is None or (jetzt - letzte).total_seconds() / 60 >= (
                    self._refresh_interval(rest) if jetzt >= info_t else sched["refresh_minutes_before_end"])
                if faellig:
                    try:
                        self.aurena.enqueue("refresh", [lot["lot_id"]], priority=1)
                        self.store.execute("UPDATE lots SET refresh_requested_at=? WHERE lot_id=?",
                                           (iso(jetzt), lot["lot_id"]))
                        stats["refresh"] += 1
                    except Exception as e:
                        log.warning("Refresh-Auftrag Posten %s: %s", lot["lot_id"], e)

            if lot["stage"] != "evaluated":
                continue

            # 2. veraltete Bewertung erneuern
            ev = self.store.latest_eval(lot["lot_id"], "full")
            if (interessant and rest <= sched["refresh_minutes_before_end"] and ev
                    and ev["status"] in ("done", "insufficient_data")
                    and parse_dt(ev["finished_at"] or ev["requested_at"]) < jetzt - timedelta(hours=sched["reeval_max_age_hours"])):
                try:
                    self.submit(lot, "full", priority=1)
                    stats["neu_bewertet"] += 1
                except Exception as e:
                    log.warning("Neubewertung Posten %s: %s", lot["lot_id"], e)

            # 3. Entscheidung mit aktuellem Gebot
            if decs and any(d["current_bid"] != lot["current_bid"] for d in decs):
                decs = self.decide(lot["lot_id"])
            elif jetzt >= info_t and not self.notifier_sent_any(lot["lot_id"], "info"):
                decs = self.decide(lot["lot_id"])
            else:
                decs = [dict(d, profile=self.store.profile(d["profile_id"])) for d in decs]
            decs = [d for d in decs if d.get("profile")]

            quiet = self._quiet(sched, jetzt)
            # 4. Los-Info
            if jetzt >= info_t and not quiet:
                stats["info"] += self.notify(lot, decs, "info", settings)
            # 5. Aussteigen / Endspurt (nur für Kanäle, die die Info bekommen haben)
            if not quiet and settings["notify"]["exit_push"]:
                stats["exit"] += self.notify(lot, decs, "exit", settings)
            if not quiet and settings["notify"]["final_push"] and rest <= sched["final_minutes_before_end"]:
                stats["final"] += self.notify(lot, decs, "final", settings)
        return stats

    def notifier_sent_any(self, lot_id: int, kind: str) -> bool:
        return self.store.scalar("SELECT 1 FROM notifications WHERE lot_id=? AND kind=? AND ok=1", (lot_id, kind)) is not None

    # ======================================================== Nachrichten
    def topic_of(self, prof: dict, settings: dict) -> str:
        if prof.get("ntfy_mode") == "own" and (prof.get("ntfy_topic") or "").strip():
            return prof["ntfy_topic"].strip()
        return settings["notify"]["main_topic"]

    def notify(self, lot: dict, decs: list[dict], kind: str, settings: dict) -> int:
        by_topic: dict[str, list[dict]] = {}
        for d in decs:
            by_topic.setdefault(self.topic_of(d["profile"], settings), []).append(d)
        gesendet = 0
        for topic, ds in by_topic.items():
            if kind == "info":
                ds = [d for d in ds if d["push"]]
            else:
                if not self.notifier.already_sent(lot["lot_id"], topic, "info"):
                    continue
                if kind == "exit":
                    ds = [d for d in ds if d["hard_limit"] is not None and (lot["current_bid"] or 0) > d["hard_limit"]
                          and (lot["bid_count"] or 0) > 0]
                    # nur wenn ALLE Profile dieses Kanals überboten sind
                    if len(ds) != len([d for d in by_topic[topic] if d["hard_limit"] is not None]):
                        ds = []
                else:   # final
                    ds = [d for d in ds if d["push"] and d["hard_limit"] is not None]
            if not ds:
                continue
            ds.sort(key=lambda d: -(d["profit_at_hard"] or 0))
            msg = self.message(lot, ds, kind, settings)
            if self.notifier.send_lot(lot["lot_id"], topic, kind, [d["profile_id"] for d in ds], msg):
                gesendet += 1
        return gesendet

    def message(self, lot: dict, ds: list[dict], kind: str, settings: dict) -> dict:
        best = ds[0]
        ende = parse_dt(lot["ends_at"])
        rest = (ende - self.now()).total_seconds() / 60
        wtage = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]
        le = ende.astimezone(self.tz)
        ende_txt = f"{wtage[le.weekday()]} {le:%d.%m. %H:%M} (in {_fmt_dauer(rest)})"
        gebot = lot.get("current_bid") if (lot.get("bid_count") or 0) > 0 else None
        gebot_txt = f"Aktuell {_fmt_eur(gebot)} ({lot.get('bid_count') or 0} Gebote)" if gebot else \
            f"Noch kein Gebot, Start {_fmt_eur(lot.get('start_price'))}"
        titel_kurz = (lot.get("title") or "Posten")[:80]
        ev = self.store.latest_eval(lot["lot_id"], "full", done_only=True)
        res = (ev or {}).get("result") or {}
        price = res.get("price") or {}
        demand = res.get("demand") or {}
        zeilen = [f"{gebot_txt} · Ende {ende_txt}"]
        if kind == "exit":
            title = f"Aussteigen: {titel_kurz}"
            zeilen.insert(0, f"Gebot über deinem Höchstgebot ({_fmt_eur(best['hard_limit'])}). Die Marge ist nicht mehr erreichbar.")
            prio, tags = 4, ["no_entry"]
        else:
            margin = settings["margin"]
            if kind == "final":
                title = f"Endspurt: {titel_kurz} · bis {_fmt_eur(best['hard_limit'])}"
                prio, tags = 4, ["alarm_clock"]
            else:
                title = f"{titel_kurz} · bis {_fmt_eur(best['hard_limit'])} bieten"
                prio = 4 if (best["profit_at_hard"] or 0) >= settings["notify"]["high_priority_eur"] else 3
                tags = ["moneybag"]
            for d in ds:
                p = d["profile"]
                bd = jload(d["breakdown"], {}) or {}
                eff_margin = (p.get("margin") or margin)
                pref = f"[{p['name']}] " if len(ds) > 1 or len(self.store.profiles(active_only=True)) > 1 else ""
                zeilen.append(f"{pref}Höchstgebot: {_fmt_eur(d['hard_limit'])} "
                              f"(Mindestmarge {eff_margin.get('min_pct', 0) * 100:g} %, Gewinn ~{_fmt_eur(d['profit_at_hard'])})")
                if d["target_bid"] is not None:
                    pct = f", +{d['margin_pct_at_target'] * 100:.0f} %" if d.get("margin_pct_at_target") else ""
                    zeilen.append(f"{pref}Zielgebot: {_fmt_eur(d['target_bid'])} (Gewinn ~{_fmt_eur(d['profit_at_target'])}{pct})")
                k = bd.get("bei_hoechstgebot")
                if k:
                    teile = [f"Aufgeld {_fmt_eur(k['aufgeld'])}", f"MwSt {_fmt_eur(k['mwst'])}"]
                    if d.get("fuel_cost"):
                        teile.append(f"Sprit {_fmt_eur(d['fuel_cost'])}")
                    zeilen.append(f"{pref}Kosten beim Höchstgebot: {_fmt_eur(k['summe'])} ({', '.join(teile)})")
                if d.get("km"):
                    zeilen.append(f"{pref}Fahrt: {d['km'] * 2:.0f} km hin und zurück, {_fmt_dauer(d['minutes'])} je Richtung")
            v_txt = f"Wiederverkauf ~{_fmt_eur(best['value'])}"
            if price.get("total_p25") or price.get("p25"):
                lo = price.get("total_p25") or price.get("p25")
                hi = price.get("total_p75") or price.get("p75")
                v_txt += f" ({_fmt_eur(lo)}–{_fmt_eur(hi)})"
            if demand.get("label"):
                v_txt += f" · Nachfrage {demand['label']}"
            v_txt += f" · Sicherheit {float(res.get('confidence') or 0):.2f}".replace(".", ",")
            zeilen.append(v_txt)
            warn = jload(best.get("warnings"), []) or []
            if warn:
                zeilen.append("Hinweis: " + "; ".join(dict.fromkeys(warn))[:300])
        actions = []
        if lot.get("url"):
            actions.append({"action": "view", "label": "Aurena", "url": lot["url"]})
        if self.cfg.get("ntfy_click_base"):
            actions.append({"action": "view", "label": "Dashboard",
                            "url": f"{self.cfg['ntfy_click_base'].rstrip('/')}/posten/{lot['lot_id']}"})
        return {"title": title, "message": "\n".join(zeilen), "priority": prio, "tags": tags,
                "click": lot.get("url"), "attach": lot.get("image_url") if kind == "info" else None,
                "actions": actions or None}

    # ============================================================ Ergebnis
    def job_outcomes(self) -> int:
        jetzt = self.now()
        n = 0
        for lot in self.store.all(
                "SELECT * FROM lots WHERE stage IN ('waiting_full','evaluated','error','waiting_quick','quick_rejected') "
                "AND ends_at < ?", (iso(jetzt - timedelta(minutes=30)),)):
            try:
                preis, final, gefunden = self.aurena.final_price(lot["lot_id"])
            except Exception as e:
                log.warning("Zuschlag Posten %s: %s", lot["lot_id"], e)
                continue
            zu_alt = parse_dt(lot["ends_at"]) < jetzt - timedelta(hours=24)
            if not final and gefunden and not zu_alt:
                continue                                    # Endstand kommt noch
            self.store.execute("UPDATE lots SET final_price=?, final_known=? WHERE lot_id=?",
                               (preis, int(final), lot["lot_id"]))
            decs = self.store.all("SELECT * FROM decisions WHERE lot_id=? ORDER BY profit_at_hard DESC", (lot["lot_id"],))
            if decs:
                best = decs[0]
                gewonnen = None if best["hard_limit"] is None else int(preis is None or preis <= best["hard_limit"])
                self.store.execute(
                    "INSERT INTO outcomes (lot_id, final_price, final_known, best_profile_id, hard_limit, target_bid, "
                    "would_have_won, notified, at) VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(lot_id) DO UPDATE SET "
                    "final_price=excluded.final_price, final_known=excluded.final_known, at=excluded.at",
                    (lot["lot_id"], preis, int(final), best["profile_id"], best["hard_limit"], best["target_bid"],
                     gewonnen, int(self.notifier_sent_any(lot["lot_id"], "info")), iso(jetzt)))
            self.store.set_stage(lot["lot_id"], "ended",
                                 f"Zuschlag {_fmt_eur(preis)}" if preis else "ohne Gebot beendet")
            n += 1
        self.store.purge(self.cfg.get("purge_after_days", 14))
        return n

    # ============================================================= Zustand
    def job_health(self) -> dict:
        hb = self.cfg.get("heartbeat_file")
        if hb:
            try:
                os.makedirs(os.path.dirname(os.path.abspath(hb)), exist_ok=True)
                with open(hb, "w") as f:
                    f.write(iso(self.now()))
            except OSError:
                pass
        settings = self.store.settings()
        h = self.price.health()
        checks = {"preis_api": h is not None and h.get("db") == "ok"}
        try:
            checks["aurena_db"] = self.aurena.health()[0]
        except Exception:
            checks["aurena_db"] = False
        for name, ok in checks.items():
            down_since, _ = self.store.get_state(f"down:{name}")
            if ok:
                if down_since:
                    self.store.set_state(f"down:{name}", None)
                    if self.store.get_state(f"alerted:{name}")[0]:
                        self.notifier.publish(settings["notify"]["admin_topic"], f"{name} wieder erreichbar", "ok", 2)
                        self.store.set_state(f"alerted:{name}", None)
            else:
                if not down_since:
                    self.store.set_state(f"down:{name}", iso(self.now()))
                elif (self.now() - parse_dt(down_since)).total_seconds() / 60 >= self.cfg.get("alert_after_minutes", 15) \
                        and not self.store.get_state(f"alerted:{name}")[0]:
                    self.notifier.publish(settings["notify"]["admin_topic"], f"{name} nicht erreichbar",
                                          f"seit {down_since}", 4, tags=["warning"])
                    self.store.set_state(f"alerted:{name}", True)
        self.store.set_state("health", {**checks, "preis_api_detail": h})
        return checks
