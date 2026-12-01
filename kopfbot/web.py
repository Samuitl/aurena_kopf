"""Dashboard (Starlette + Jinja2, ohne JavaScript-Framework) und Callback-Endpunkt der Preis-API."""
from __future__ import annotations

import base64
import binascii
import hmac
import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from .settings import (BLOCK_TITLES, FIELDS, FUEL_TYPES, PROFILE_BLOCKS, STATES, effective, format_value,
                       parse_block, parse_value)
from .store import iso, jload, parse_dt

log = logging.getLogger("kopf.web")
HERE = os.path.dirname(os.path.abspath(__file__))

STAGE_LABELS = {
    "new": "neu", "later": "später prüfen", "filtered_out": "ausgefiltert", "waiting_quick": "Schnellbewertung", "quick_rejected": "verworfen (schnell)",
    "waiting_full": "wird bewertet", "evaluated": "bewertet", "error": "Fehler", "ended": "beendet",
}
GLOBAL_BLOCKS = ("filters", "margin", "selling", "fees", "risk", "schedule", "fuel", "routing", "notify", "bid_increments")


class Ctx:
    """Alles, was das Dashboard braucht."""

    def __init__(self, cfg, store, kopf, scheduler=None, stats=None, sources=None):
        self.cfg, self.store, self.kopf, self.scheduler, self.stats, self.sources = cfg, store, kopf, scheduler, stats, sources


def _env(tz: ZoneInfo) -> Environment:
    env = Environment(loader=FileSystemLoader(os.path.join(HERE, "templates")),
                      autoescape=select_autoescape(["html"]), trim_blocks=True, lstrip_blocks=True)

    def eur(v, dec=0):
        if v is None or v == "":
            return "–"
        s = f"{float(v):,.{dec}f}".replace(",", "X").replace(".", ",").replace("X", ".")
        return f"{s} €"

    def dt(v, fmt="%a %d.%m. %H:%M"):
        d = parse_dt(v) if isinstance(v, str) else v
        if d is None:
            return "–"
        tage = {"Mon": "Mo", "Tue": "Di", "Wed": "Mi", "Thu": "Do", "Fri": "Fr", "Sat": "Sa", "Sun": "So"}
        s = d.astimezone(tz).strftime(fmt)
        for en, de in tage.items():
            s = s.replace(en, de)
        return s

    def rest(v):
        d = parse_dt(v) if isinstance(v, str) else v
        if d is None:
            return "–"
        m = (d - datetime.now(timezone.utc)).total_seconds() / 60
        if m < 0:
            return "beendet"
        if m < 60:
            return f"{m:.0f} min"
        m = int(m)
        if m < 48 * 60:
            return f"{m // 60} h {m % 60:02d}"
        return f"{m / 1440:.1f} Tage".replace(".", ",")

    def pct(v, dec=0):
        return "–" if v is None else f"{float(v) * 100:.{dec}f} %".replace(".", ",")

    def num(v, dec=2):
        return "–" if v is None else f"{float(v):.{dec}f}".replace(".", ",")

    env.filters.update(eur=eur, dt=dt, rest=rest, pct=pct, num=num, jload=lambda s: jload(s, None),
                       fv=lambda v, ftype: format_value(ftype, v), fv_helper=lambda ftype, v: format_value(ftype, v), stage=lambda s: STAGE_LABELS.get(s, s))
    env.globals.update(FIELDS=FIELDS, BLOCK_TITLES=BLOCK_TITLES, FUEL_TYPES=FUEL_TYPES, STATES=STATES,
                       PROFILE_BLOCKS=PROFILE_BLOCKS)
    return env


class BasicAuth(BaseHTTPMiddleware):
    def __init__(self, app, password: str):
        super().__init__(app)
        self.password = password

    async def dispatch(self, request, call_next):
        if request.url.path.startswith(("/callbacks/", "/health")):
            return await call_next(request)
        h = request.headers.get("authorization", "")
        if h.startswith("Basic "):
            try:
                _, _, pw = base64.b64decode(h[6:]).decode().partition(":")
                if hmac.compare_digest(pw, self.password):
                    return await call_next(request)
            except (binascii.Error, UnicodeDecodeError):
                pass
        return Response("Anmeldung nötig", 401, {"WWW-Authenticate": 'Basic realm="Kopf"'})


def create_app(ctx: Ctx) -> Starlette:
    tz = ZoneInfo(ctx.cfg.get("timezone", "Europe/Vienna"))
    env = _env(tz)
    store, kopf = ctx.store, ctx.kopf

    def render(request: Request, name: str, **kw) -> HTMLResponse:
        kw.setdefault("msg", request.query_params.get("msg"))
        kw.setdefault("err", request.query_params.get("err"))
        kw["path"] = request.url.path
        kw["dry_run"] = ctx.cfg.get("dry_run")
        return HTMLResponse(env.get_template(name).render(**kw))

    def back(url: str, msg: str | None = None, err: str | None = None):
        q = {k: v for k, v in (("msg", msg), ("err", err)) if v}
        sep = "&" if "?" in url else "?"
        return RedirectResponse(url + (sep + urlencode(q) if q else ""), status_code=303)

    def in_background(fn, *args):
        threading.Thread(target=fn, args=args, daemon=True).start()

    # ------------------------------------------------------------ Kandidaten
    async def kandidaten(request: Request):
        q = request.query_params
        profil = q.get("profil", "alle")
        ansicht = q.get("ansicht", "lohnend")
        suche = (q.get("q") or "").strip()
        profiles = store.profiles()
        jetzt = iso()
        where, args = ["l.ends_at > ?"], [jetzt]
        if ansicht == "lohnend":
            where.append("l.lot_id IN (SELECT lot_id FROM decisions WHERE push=1)")
        elif ansicht == "bewertet":
            where.append("l.stage IN ('waiting_full','evaluated','error')")
        elif ansicht == "gemerkt":
            where.append("l.lot_id IN (SELECT lot_id FROM overrides WHERE action='watch')")
        elif ansicht == "beendet":
            where[0] = "l.ends_at <= ?"
            where.append("l.lot_id IN (SELECT lot_id FROM decisions)")
        if suche:
            where.append("(l.title LIKE ? OR l.description LIKE ? OR CAST(l.lot_id AS TEXT) = ?)")
            args += [f"%{suche}%", f"%{suche}%", suche]
        order = "l.ends_at DESC" if ansicht == "beendet" else "l.ends_at"
        lots = store.all(f"SELECT l.* FROM lots l WHERE {' AND '.join(where)} ORDER BY {order} LIMIT 300", args)
        ids = [l["lot_id"] for l in lots]
        decs: dict[int, list] = {}
        ovs: dict[int, list] = {}
        if ids:
            ph = ",".join("?" * len(ids))
            for d in store.all(f"SELECT * FROM decisions WHERE lot_id IN ({ph})", ids):
                if profil == "alle" or str(d["profile_id"]) == profil:
                    decs.setdefault(d["lot_id"], []).append(d)
            for o in store.all(f"SELECT * FROM overrides WHERE lot_id IN ({ph})", ids):
                ovs.setdefault(o["lot_id"], []).append(o)
        rows = []
        for l in lots:
            ds = sorted(decs.get(l["lot_id"], []), key=lambda d: -(d["profit_at_hard"] or -1e9))
            if profil != "alle" and ansicht in ("lohnend",) and not any(d["push"] for d in ds):
                continue
            rows.append({"lot": l, "best": ds[0] if ds else None, "n_push": sum(d["push"] for d in ds),
                         "overrides": ovs.get(l["lot_id"], [])})
        # Sammelabholung: mehrere lohnende Posten derselben Auktion
        auktionen: dict[int, list] = {}
        for r in rows:
            if r["best"] and r["best"]["push"]:
                auktionen.setdefault(r["lot"]["auction_id"], []).append(r)
        sammel = {aid: sum((x["best"]["fuel_cost"] or 0) for x in rs[1:]) for aid, rs in auktionen.items() if len(rs) > 1}
        pnames = {p["id"]: p["name"] for p in profiles}
        return render(request, "kandidaten.html", rows=rows, profiles=profiles, profil=profil, ansicht=ansicht,
                      suche=suche, sammel=sammel, pnames=pnames)

    async def posten(request: Request):
        lot_id = int(request.path_params["id"])
        lot = store.lot(lot_id)
        if lot is None:
            return back("/kandidaten", err=f"Posten {lot_id} ist nicht (mehr) in der Datenbank des Kopfs")
        decs = store.all("SELECT * FROM decisions WHERE lot_id=? ORDER BY profit_at_hard DESC", (lot_id,))
        pnames = {p["id"]: p["name"] for p in store.profiles()}
        evs = store.all("SELECT id, external_id, mode, status, requested_at, finished_at, error, result FROM evaluations "
                        "WHERE lot_id=? ORDER BY id DESC", (lot_id,))
        for e in evs:
            e["result"] = jload(e["result"])
        full = next((e for e in evs if e["mode"] == "full" and e["result"]), None)
        quick = next((e for e in evs if e["mode"] == "quick" and e["result"]), None)
        return render(request, "posten.html", lot=lot, decs=decs, pnames=pnames, evs=evs, full=full, quick=quick,
                      filters=store.all("SELECT * FROM filter_results WHERE lot_id=?", (lot_id,)),
                      log=store.all("SELECT * FROM stage_log WHERE lot_id=? ORDER BY id", (lot_id,)),
                      notes=store.all("SELECT * FROM notifications WHERE lot_id=? ORDER BY id", (lot_id,)),
                      overrides=store.all("SELECT * FROM overrides WHERE lot_id=?", (lot_id,)),
                      profiles=store.profiles(), cat=store.one("SELECT name FROM categories WHERE id=?", (lot["category_id"],)))

    async def posten_aktion(request: Request):
        lot_id = int(request.path_params["id"])
        form = await request.form()
        aktion = form.get("aktion")
        pid = int(form.get("profil") or 0)
        lot = store.lot(lot_id)
        if lot is None:
            return back("/kandidaten", err="Posten unbekannt")
        url = f"/posten/{lot_id}"
        if aktion in ("merken", "wert"):
            wert = None
            if aktion == "wert":
                try:
                    wert = parse_value("float", form.get("wert"))
                except ValueError:
                    return back(url, err="Wert ungültig")
            store.execute("INSERT OR REPLACE INTO overrides (lot_id, profile_id, action, own_value, note, at) VALUES (?,?,?,?,?,?)",
                          (lot_id, pid, "watch", wert, form.get("notiz"), iso()))
            in_background(_after_override, lot_id)
            return back(url, msg="Gemerkt" + (f", eigener Wert {wert:.0f} €" if wert else "") + ". Bewertung läuft im Hintergrund.")
        if aktion == "ignorieren":
            store.execute("INSERT OR REPLACE INTO overrides (lot_id, profile_id, action, own_value, note, at) VALUES (?,?,?,?,?,?)",
                          (lot_id, pid, "ignore", None, form.get("notiz"), iso()))
            if lot["stage"] == "evaluated":
                in_background(kopf.decide, lot_id)
            return back(url, msg="Wird ignoriert")
        if aktion == "zuruecksetzen":
            store.execute("DELETE FROM overrides WHERE lot_id=? AND profile_id=?", (lot_id, pid))
            in_background(_rescreen, lot_id)
            return back(url, msg="Überschreibung entfernt")
        if aktion == "neu_bewerten":
            in_background(_rescreen, lot_id, True)
            return back(url, msg="Neue Bewertung beauftragt")
        if aktion == "gebot_holen":
            try:
                kopf.aurena.enqueue("refresh", [lot_id], priority=1)
                store.execute("UPDATE lots SET refresh_requested_at=? WHERE lot_id=?", (iso(), lot_id))
            except Exception as e:
                return back(url, err=f"Auftrag nicht angelegt: {e}")
            return back(url, msg="Auftrag „refresh“ an den Aurena-Head geschickt; das neue Gebot erscheint in etwa einer Minute")
        return back(url, err="unbekannte Aktion")

    def _after_override(lot_id: int):
        lot = store.lot(lot_id)
        if lot["stage"] == "evaluated":
            kopf.decide(lot_id)
            return
        if lot["stage"] == "waiting_full":
            return
        _rescreen(lot_id, True)

    def _rescreen(lot_id: int, force_full: bool = False):
        try:
            lot = store.lot(lot_id)
            passed = kopf.screen(lot)
            if not passed:
                return
            if force_full or lot["stage"] in ("evaluated", "waiting_full"):
                kopf.request_full(lot, "im Dashboard angestoßen")
            else:
                store.set_stage(lot_id, "waiting_quick", "neu gefiltert")
        except Exception:
            log.exception("Neubewertung Posten %s", lot_id)

    # ------------------------------------------------------------- Auktionen
    async def auktionen(request: Request):
        try:
            rows = kopf.aurena.auctions()
            fehler = None
        except Exception as e:
            rows, fehler = [], str(e)
        fees = {r["auction_id"]: r for r in store.all("SELECT * FROM auction_fees")}
        kand = {r["auction_id"]: r["n"] for r in store.all(
            "SELECT auction_id, COUNT(DISTINCT lot_id) AS n FROM lots WHERE lot_id IN (SELECT lot_id FROM decisions WHERE push=1) "
            "AND ends_at > ? GROUP BY auction_id", (iso(),))}
        routes = {}
        for r in store.all("SELECT l.auction_id, d.profile_id, d.km, d.minutes, d.fuel_cost FROM decisions d JOIN lots l "
                           "ON l.lot_id=d.lot_id WHERE d.km IS NOT NULL GROUP BY l.auction_id, d.profile_id"):
            routes.setdefault(r["auction_id"], []).append(r)
        jetzt = iso()
        rows = [r for r in rows if (r.get("last_end") or r.get("endzeit") or "") > jetzt] if request.query_params.get("alle") != "1" else rows
        return render(request, "auktionen.html", rows=rows, fees=fees, kand=kand, routes=routes, fehler=fehler,
                      defaults=store.settings()["fees"], pnames={p["id"]: p["name"] for p in store.profiles()})

    async def auktion_gebuehren(request: Request):
        aid = int(request.path_params["id"])
        form = await request.form()
        try:
            prem = parse_value("optfloat", form.get("aufgeld"))
            vat = parse_value("optfloat", form.get("mwst"))
        except ValueError:
            return back("/auktionen", err="Zahl ungültig")
        if prem is None and vat is None:
            store.execute("DELETE FROM auction_fees WHERE auction_id=?", (aid,))
        else:
            store.execute("INSERT OR REPLACE INTO auction_fees (auction_id, buyer_premium_pct, vat_pct, note, updated_at) "
                          "VALUES (?,?,?,?,?)", (aid, None if prem is None else prem / 100, None if vat is None else vat / 100,
                                                 form.get("notiz"), iso()))
        ids = [r["lot_id"] for r in store.all("SELECT lot_id FROM lots WHERE auction_id=? AND stage='evaluated'", (aid,))]
        in_background(lambda: [kopf.decide(i) for i in ids])
        return back("/auktionen", msg=f"Gebühren für Auktion {aid} gespeichert, {len(ids)} Posten werden neu gerechnet")

    # --------------------------------------------------------------- Profile
    async def profile_liste(request: Request):
        profiles = store.profiles()
        zahlen = {r["profile_id"]: r for r in store.all(
            "SELECT d.profile_id, COUNT(*) AS n, SUM(d.push) AS lohnend FROM decisions d JOIN lots l ON l.lot_id=d.lot_id "
            "WHERE l.ends_at > ? GROUP BY d.profile_id", (iso(),))}
        return render(request, "profile.html", profiles=profiles, zahlen=zahlen, settings=store.settings())

    async def profil_form(request: Request):
        pid = request.path_params.get("id")
        s = store.settings()
        p = store.profile(int(pid)) if pid else {
            "id": None, "name": "", "active": True, "address": "", "fuel_type": "DIE", "consumption_l_100km": 7.0,
            "routing_enabled": True, "max_km": None, "max_minutes": None, "states": [], "ntfy_mode": "main",
            "ntfy_topic": "", "filters": None, "margin": None, "selling": None, "notes": ""}
        if p is None:
            return back("/profile", err="Profil unbekannt")
        fuel = None
        if p.get("lat"):
            fuel = kopf.fuel.stations(p["lat"], p["lon"], p["fuel_type"])
        return render(request, "profil.html", p=p, s=s, fuel=fuel)

    async def profil_speichern(request: Request):
        pid = request.path_params.get("id")
        pid = int(pid) if pid else None
        form = await request.form()
        s = store.settings()
        try:
            name = (form.get("name") or "").strip()
            if not name:
                raise ValueError("Name fehlt")
            data = {
                "name": name, "active": form.get("active") == "1", "address": (form.get("address") or "").strip(),
                "fuel_type": form.get("fuel_type") if form.get("fuel_type") in FUEL_TYPES else "DIE",
                "consumption_l_100km": parse_value("float", form.get("consumption_l_100km") or "7"),
                "routing_enabled": form.get("routing_enabled") == "1",
                "max_km": parse_value("optfloat", form.get("max_km")),
                "max_minutes": parse_value("optfloat", form.get("max_minutes")),
                "states": [c for c in form.getlist("states") if c in STATES],
                "ntfy_mode": "own" if form.get("ntfy_mode") == "own" else "main",
                "ntfy_topic": (form.get("ntfy_topic") or "").strip() or None,
                "notes": form.get("notes"),
            }
            if data["ntfy_mode"] == "own" and not data["ntfy_topic"]:
                raise ValueError("Eigener Kanal gewählt, aber kein Topic-Name")
            if data["ntfy_topic"] and not all(c.isalnum() or c in "-_" for c in data["ntfy_topic"]):
                raise ValueError("Topic-Name: nur Buchstaben, Ziffern, - und _")
            for block in PROFILE_BLOCKS:
                data[block] = None if form.get(f"{block}.__global") == "1" else parse_block(block, form)
            dup = store.scalar("SELECT id FROM profiles WHERE name=? AND id != ?", (name, pid or -1))
            if dup:
                raise ValueError(f"Es gibt schon ein Profil „{name}“")
        except ValueError as e:
            return back(f"/profile/{pid}" if pid else "/profile/neu", err=str(e))
        pid = store.save_profile(data, pid)
        fehler = kopf.geocode_profile(pid)
        msg = "Profil gespeichert. Neue Posten werden mit den neuen Werten gefiltert."
        if form.get("neu_filtern") == "1":
            n = store.execute("UPDATE lots SET stage='new' WHERE stage IN ('filtered_out','later') AND ends_at > ?", (iso(),)).rowcount
            msg += f" {n} ausgefilterte Posten werden neu geprüft."
        return back(f"/profile/{pid}", msg=msg, err=f"Adresse: {fehler}" if fehler else None)

    async def profil_loeschen(request: Request):
        pid = int(request.path_params["id"])
        if store.scalar("SELECT COUNT(*) FROM profiles") <= 1:
            return back(f"/profile/{pid}", err="Das letzte Profil kann nicht gelöscht werden")
        store.delete_profile(pid)
        return back("/profile", msg="Profil gelöscht")

    # ---------------------------------------------------------- Einstellungen
    async def einstellungen(request: Request):
        return render(request, "einstellungen.html", s=store.settings(), blocks=GLOBAL_BLOCKS, cfg=ctx.cfg,
                      router_ok=kopf.router.available)

    async def einstellungen_speichern(request: Request):
        form = await request.form()
        try:
            neu = {b: parse_block(b, form) for b in GLOBAL_BLOCKS}
        except ValueError as e:
            return back("/einstellungen", err=str(e))
        for b, v in neu.items():
            store.save_settings_block(b, v)
        msg = "Gespeichert."
        if form.get("neu_rechnen") == "1":
            ids = [r["lot_id"] for r in store.all("SELECT lot_id FROM lots WHERE stage='evaluated' AND ends_at > ?", (iso(),))]
            in_background(lambda: [kopf.decide(i) for i in ids])
            msg += f" {len(ids)} bewertete Posten werden neu gerechnet."
        if form.get("neu_filtern") == "1":
            n = store.execute("UPDATE lots SET stage='new' WHERE stage IN ('filtered_out','later') AND ends_at > ?", (iso(),)).rowcount
            msg += f" {n} ausgefilterte Posten werden neu geprüft."
        return back("/einstellungen", msg=msg)

    # ------------------------------------------------------------- Kategorien
    async def kategorien(request: Request):
        try:
            rows = kopf.aurena.category_samples()
            fehler = None
        except Exception as e:
            rows, fehler = [], str(e)
        names = {r["id"]: r["name"] for r in store.all("SELECT * FROM categories")}
        return render(request, "kategorien.html", rows=rows, names=names, fehler=fehler)

    async def kategorien_speichern(request: Request):
        form = await request.form()
        n = 0
        for k, v in form.items():
            if k.startswith("cat_"):
                cid = int(k[4:])
                v = (v or "").strip()
                if v:
                    store.execute("INSERT OR REPLACE INTO categories (id, name) VALUES (?,?)", (cid, v))
                else:
                    store.execute("DELETE FROM categories WHERE id=?", (cid,))
                n += 1
        return back("/kategorien", msg="Kategorien gespeichert")

    # ------------------------------------------------------------- Übersicht
    async def uebersicht(request: Request):
        force = request.query_params.get("neu") == "1"
        quellen = ctx.stats.get(force=force) if ctx.stats else []
        stages = store.all("SELECT stage, COUNT(*) AS n FROM lots WHERE ends_at > ? GROUP BY stage", (iso(),))
        heute = (datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)).astimezone(timezone.utc)
        pushes = store.all("SELECT kind, COUNT(*) AS n FROM notifications WHERE ok=1 AND sent_at >= ? GROUP BY kind",
                           (iso(heute),))
        usage = store.all("SELECT service, n FROM api_usage WHERE day=?", (datetime.now(timezone.utc).date().isoformat(),))
        health, health_at = store.get_state("health")
        outcomes = store.one("SELECT COUNT(*) AS n, SUM(would_have_won) AS gewonnen, SUM(notified) AS gemeldet FROM outcomes")
        letzte = store.all("SELECT * FROM notifications ORDER BY id DESC LIMIT 15")
        jobs = ctx.scheduler.last if ctx.scheduler else {}
        return render(request, "uebersicht.html", quellen=quellen, stages=stages, pushes=pushes, usage=usage,
                      health=health, health_at=health_at, outcomes=outcomes, letzte=letzte, jobs=jobs, cfg=ctx.cfg,
                      now=datetime.now(timezone.utc).timestamp())

    async def job_starten(request: Request):
        name = request.path_params["name"]
        if not ctx.scheduler or name not in ctx.scheduler.jobs:
            return back("/uebersicht", err="Job unbekannt")
        in_background(ctx.scheduler.run_job, name)
        return back("/uebersicht", msg=f"Job {name} gestartet")

    async def notify_test(request: Request):
        s = store.settings()
        ok, err = kopf.notifier.publish(s["notify"]["main_topic"], "Test vom Kopf", "Wenn du das liest, kommen Pushes an.", 3,
                                        tags=["white_check_mark"])
        return back("/uebersicht", msg="Test-Push gesendet" if ok else None, err=None if ok else f"Push fehlgeschlagen: {err}")

    # -------------------------------------------------------------- Callback
    async def callback(request: Request):
        body = await request.body()
        if not kopf.price.verify(body, request.headers.get("x-signature")):
            return PlainTextResponse("Signatur ungültig", 401)
        try:
            data = json.loads(body)
        except ValueError:
            return PlainTextResponse("kein JSON", 400)
        in_background(_handle_callback, data)
        return JSONResponse({"ok": True})

    def _handle_callback(data):
        try:
            kopf.handle_result(data)
        except Exception:
            log.exception("Callback %s", data.get("external_id"))

    async def health(request: Request):
        return JSONResponse({"ok": True, "time": iso()})

    routes = [
        Route("/", lambda r: RedirectResponse("/kandidaten")),
        Route("/kandidaten", kandidaten),
        Route("/posten/{id:int}", posten),
        Route("/posten/{id:int}/aktion", posten_aktion, methods=["POST"]),
        Route("/auktionen", auktionen),
        Route("/auktionen/{id:int}/gebuehren", auktion_gebuehren, methods=["POST"]),
        Route("/profile", profile_liste),
        Route("/profile/neu", profil_form),
        Route("/profile/neu", profil_speichern, methods=["POST"]),
        Route("/profile/{id:int}", profil_form),
        Route("/profile/{id:int}", profil_speichern, methods=["POST"]),
        Route("/profile/{id:int}/loeschen", profil_loeschen, methods=["POST"]),
        Route("/einstellungen", einstellungen),
        Route("/einstellungen", einstellungen_speichern, methods=["POST"]),
        Route("/kategorien", kategorien),
        Route("/kategorien", kategorien_speichern, methods=["POST"]),
        Route("/uebersicht", uebersicht),
        Route("/jobs/{name}", job_starten, methods=["POST"]),
        Route("/notify-test", notify_test, methods=["POST"]),
        Route("/callbacks/evaluation", callback, methods=["POST"]),
        Route("/health", health),
        Mount("/static", StaticFiles(directory=os.path.join(HERE, "static")), name="static"),
    ]
    middleware = []
    if ctx.cfg.get("dashboard_password"):
        middleware.append(Middleware(BasicAuth, password=ctx.cfg["dashboard_password"]))
    return Starlette(routes=routes, middleware=middleware)
