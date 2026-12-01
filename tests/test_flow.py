from datetime import datetime, timedelta, timezone

import pytest

from conftest import T0, price_result


def ext_full(env, lot_id):
    return env.store.scalar("SELECT external_id FROM evaluations WHERE lot_id=? AND mode='full' ORDER BY id DESC", (lot_id,))


def bewerte(env, lot_id):
    env.kopf.job_scan()
    env.kopf.job_evaluate()
    env.kopf.handle_result(env.http.finish_full(ext_full(env, lot_id)))


def test_ganzer_ablauf(env):
    adb, kopf, store, http, clock = env.adb, env.kopf, env.store, env.http, env.clock
    ende = T0 + timedelta(hours=10)                        # 21:00 Wien
    adb.add_lot(101, "Makita DHR243 Akku-Bohrhammer", ende)
    adb.add_lot(102, "Ersatzteil Pumpe defekt", ende)
    adb.add_lot(103, "Kleinkram Kiste", ende)
    http.values["103"] = price_result(value=25, p25=20, p75=30)

    s = kopf.job_scan()
    assert s["neu"] == 3
    assert store.lot(102)["stage"] == "filtered_out" and "defekt" in store.lot(102)["stage_reason"]
    assert store.lot(101)["stage"] == "waiting_quick"

    kopf.job_evaluate()
    assert store.lot(103)["stage"] == "quick_rejected"
    assert store.lot(101)["stage"] == "waiting_full"
    assert (101, "detail", 3, "pending") in adb.tasks()

    # Callback der Vollbewertung
    kopf.handle_result(http.finish_full(ext_full(env, 101)))
    lot = store.lot(101)
    assert lot["stage"] == "evaluated"
    d = store.one("SELECT * FROM decisions WHERE lot_id=101")
    assert d["push"] == 1 and d["hard_limit"] > 100
    assert d["km"] == 85 and d["fuel_cost"] == pytest.approx(2 * 85 * 8 / 100 * 1.50)
    assert d["target_bid"] <= d["hard_limit"]
    assert lot["fee_source"] == "Standard" and lot["fee_premium"] == pytest.approx(0.18)

    # zweiter Callback (doppelt) ändert nichts
    kopf.handle_result(http.finish_full(ext_full(env, 101)))
    assert store.scalar("SELECT COUNT(*) FROM evaluations WHERE lot_id=101 AND mode='full'") == 1

    # 4 h vor Ende: nichts
    clock.t = ende - timedelta(hours=4)
    kopf.job_watch()
    assert not http.ntfy
    assert not [t for t in adb.tasks() if t[1] == "refresh"]

    # 3 h vor Ende: Gebot frisch holen
    clock.t = ende - timedelta(minutes=179)
    kopf.job_watch()
    assert (101, "refresh", 1, "pending") in adb.tasks()
    assert not http.ntfy

    # 2,5 h vor Ende: Los-Info
    adb.set_bid(101, 80, 4, clock.t)
    clock.t = ende - timedelta(minutes=149)
    kopf.job_watch()
    assert len(http.ntfy) == 1
    m = http.ntfy[0]
    assert m["topic"] == "aurena-deals" and "bis" in m["title"]
    assert "Höchstgebot" in m["message"] and "Sprit" in m["message"] and "Aktuell 80 €" in m["message"]
    assert m["actions"][0]["url"].startswith("https://www.aurena.at/posten/101")
    kopf.job_watch()
    assert len(http.ntfy) == 1                           # nur einmal

    # Gebot über Höchstgebot → Aussteigen
    hard = store.one("SELECT hard_limit FROM decisions WHERE lot_id=101")["hard_limit"]
    clock.t = ende - timedelta(minutes=60)
    adb.set_bid(101, hard + 10, 9, clock.t)
    kopf.job_watch()
    assert http.ntfy[-1]["title"].startswith("Aussteigen")
    assert store.one("SELECT current_bid FROM decisions WHERE lot_id=101")["current_bid"] == hard + 10

    # Endspurt kommt nicht, weil überboten
    clock.t = ende - timedelta(minutes=10)
    kopf.job_watch()
    assert not any(n["title"].startswith("Endspurt") for n in http.ntfy)

    # Ergebnis nach dem Ende
    import sqlite3
    con = sqlite3.connect(adb.archiv)
    con.execute("INSERT INTO verkauf (posten_id, auktion_id, zuschlag, endzeit, endpreis_final, archiviert_am) "
                "VALUES (101, 1, ?, ?, 1, ?)", (hard + 30, ende.isoformat(), ende.isoformat()))
    con.commit()
    con.close()
    clock.t = ende + timedelta(hours=1)
    assert kopf.job_outcomes() >= 1
    assert store.lot(101)["stage"] == "ended"
    o = store.one("SELECT * FROM outcomes WHERE lot_id=101")
    assert o["final_price"] == hard + 30 and o["would_have_won"] == 0 and o["notified"] == 1


def test_endspurt_und_spaet_gefunden(env):
    adb, kopf, store, http, clock = env.adb, env.kopf, env.store, env.http, env.clock
    ende = T0 + timedelta(minutes=100)                     # nach dem Info-Zeitpunkt gefunden
    adb.add_lot(201, "Makita DHR243", ende, bid=50, bids=2)
    bewerte(env, 201)
    kopf.job_watch()
    assert len(http.ntfy) == 1                             # Info sofort
    clock.t = ende - timedelta(minutes=14)
    kopf.job_watch()
    assert http.ntfy[-1]["title"].startswith("Endspurt")
    kopf.job_watch()
    assert len(http.ntfy) == 2


def test_ruhezeit(env):
    kopf, store = env.kopf, env.store
    sched = store.settings()["schedule"]
    # Ende 02:00 Wien → Info wäre 23:30 (Ruhezeit 23–7) → vorgezogen auf 22:59
    ende = datetime(2026, 12, 2, 1, 0, tzinfo=timezone.utc)
    t = kopf.info_time(ende, sched).astimezone(kopf.tz)
    assert (t.day, t.hour, t.minute) == (1, 22, 59)
    # Ende 21:00 Wien → 18:30
    t = kopf.info_time(datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc), sched).astimezone(kopf.tz)
    assert (t.hour, t.minute) == (18, 30)
    # Ende 08:00 Wien → Info 05:30 in der Ruhezeit → Beginn der Ruhezeit am Vorabend
    t = kopf.info_time(datetime(2026, 12, 2, 7, 0, tzinfo=timezone.utc), sched).astimezone(kopf.tz)
    assert (t.day, t.hour, t.minute) == (1, 22, 59)


def test_profile_kanaele_und_filter(env):
    adb, kopf, store, http, clock = env.adb, env.kopf, env.store, env.http, env.clock
    # zweites Profil im Hauptkanal, drittes mit eigenem Kanal und eigener (strengerer) Marge, viertes nur Steiermark
    p2 = store.save_profile({"name": "Zwei", "active": True, "address": "", "states": [], "ntfy_mode": "main"})
    s = store.settings()
    p3 = store.save_profile({"name": "Eigen", "active": True, "address": "", "states": [], "ntfy_mode": "own",
                             "ntfy_topic": "eigen", "margin": {**s["margin"], "min_pct": 0.5}})
    store.save_profile({"name": "Steiermark", "active": True, "address": "", "states": ["St"], "ntfy_mode": "own",
                        "ntfy_topic": "stmk"})
    ende = T0 + timedelta(hours=1)
    adb.add_lot(301, "Makita DHR243", ende, bid=50, bids=1)
    bewerte(env, 301)
    stmk = store.one("SELECT * FROM filter_results WHERE lot_id=301 AND profile_id=4")
    assert stmk["passed"] == 0 and stmk["failed_step"] == "region"
    decs = {d["profile_id"]: d for d in store.all("SELECT * FROM decisions WHERE lot_id=301")}
    assert set(decs) == {1, p2, p3}
    assert decs[p3]["hard_limit"] < decs[1]["hard_limit"]                 # strengere Marge
    assert decs[p2]["fuel_cost"] == 0 and decs[1]["fuel_cost"] > 0          # ohne Adresse keine Route
    kopf.job_watch()
    topics = sorted(n["topic"] for n in http.ntfy)
    assert topics == ["aurena-deals", "eigen"]
    haupt = next(n for n in http.ntfy if n["topic"] == "aurena-deals")
    assert "[Standard]" in haupt["message"] and "[Zwei]" in haupt["message"]


def test_merken_und_ignorieren(env):
    adb, kopf, store, http = env.adb, env.kopf, env.store, env.http
    ende = T0 + timedelta(hours=1)
    adb.add_lot(401, "Lampe defekt", ende, bid=20, bids=1)
    kopf.job_scan()
    assert store.lot(401)["stage"] == "filtered_out"
    store.execute("INSERT INTO overrides (lot_id, profile_id, action, own_value, at) VALUES (401, 0, 'watch', 300, 'x')")
    assert kopf.screen(store.lot(401)) == [1]
    kopf.request_full(store.lot(401), "Test")
    kopf.handle_result(http.finish_full(ext_full(env, 401), price_result(value=10, p25=5, conf=0.1)))
    d = store.one("SELECT * FROM decisions WHERE lot_id=401")
    assert d["push"] == 1 and d["value"] == 300 and "eigener Wert" in d["warnings"]
    store.execute("UPDATE overrides SET action='ignore' WHERE lot_id=401")
    assert kopf.decide(401) == []


def test_gebuehren_aus_auktion_und_detail(env):
    adb, kopf, store = env.adb, env.kopf, env.store
    ende = T0 + timedelta(hours=5)
    adb.add_lot(501, "Makita DHR243", ende)
    bewerte(env, 501)
    h1 = store.one("SELECT hard_limit FROM decisions WHERE lot_id=501")["hard_limit"]
    store.execute("INSERT INTO auction_fees (auction_id, buyer_premium_pct, vat_pct) VALUES (1, 0.22, 0.0)")
    kopf.decide(501)
    lot = store.lot(501)
    assert lot["fee_premium"] == pytest.approx(0.22) and lot["fee_vat"] == 0 and "Auktion" in lot["fee_source"]
    assert store.one("SELECT hard_limit FROM decisions WHERE lot_id=501")["hard_limit"] > h1
    # Detailantwort mit Feldpfad
    store.execute("DELETE FROM auction_fees")
    import json, sqlite3
    con = sqlite3.connect(adb.path)
    con.execute("INSERT INTO posten_detail (posten_id, daten, abgerufen) VALUES (501, ?, 'x')",
                (json.dumps({"lid": 501, "auction": {"buyerPremium": 18, "vatRate": "20"}}),))
    con.commit()
    con.close()
    kopf.decide(501)
    assert store.lot(501)["fee_source"] == "Detail (Feldsuche)"
    env.cfg["fee_paths"] = {"buyer_premium_pct": ["auction.buyerPremium"], "vat_pct": ["auction.vatRate"]}
    kopf.decide(501)
    assert store.lot(501)["fee_source"] == "Detail"


def test_spritpreis_rueckfall(env):
    env.http.econtrol_down = True
    p, q = env.kopf.fuel.price(48.2, 16.37, "DIE", env.store.settings()["fuel"])
    assert p == 1.60 and q == "Ersatzpreis"
    env.http.econtrol_down = False
    p, q = env.kopf.fuel.price(48.2, 16.37, "DIE", env.store.settings()["fuel"])
    assert p == 1.50 and q == "E-Control"
    s = dict(env.store.settings()["fuel"], price_mode="avg3")
    env.store.execute("DELETE FROM fuel_prices")
    p, _ = env.kopf.fuel.price(48.2, 16.37, "DIE", s)
    assert p == pytest.approx(1.55)


def test_routing_limit_und_cache(env):
    r = env.kopf.router
    a = r.route((48.2, 16.37), (47.07, 15.43))
    b = r.route((48.2, 16.37), (47.07, 15.43))
    assert a["km"] == 85 and b == a
    assert env.store.usage("ors_route") == 1
    env.cfg["ors_daily_limit"] = 21
    from kopfbot.routing import RoutingError
    with pytest.raises(RoutingError):
        r.route((48.2, 16.37), (46.6, 14.3))


def test_preis_api_weg(env):
    adb, kopf, store, http = env.adb, env.kopf, env.store, env.http
    adb.add_lot(601, "Makita DHR243", T0 + timedelta(hours=5))
    orig = http.post

    def kaputt(url, **kw):
        if "evaluations" in url:
            raise ConnectionError("weg")
        return orig(url, **kw)
    http.post = kaputt
    kopf.job_scan()
    kopf.job_evaluate()
    assert store.lot(601)["stage"] == "waiting_quick"
    http.post = orig
    kopf.job_evaluate()
    assert store.lot(601)["stage"] == "waiting_full"


def test_abfrage_statt_callback(env):
    adb, kopf, store, http, clock = env.adb, env.kopf, env.store, env.http, env.clock
    adb.add_lot(701, "Makita DHR243", T0 + timedelta(hours=5))
    kopf.job_scan()
    kopf.job_evaluate()
    http.finish_full(ext_full(env, 701))
    clock.t = T0 + timedelta(minutes=5)
    kopf.job_evaluate()
    assert store.lot(701)["stage"] == "evaluated"


def test_health_alarm(env):
    kopf, http, clock = env.kopf, env.http, env.clock
    orig = http.get
    http.get = lambda url, **kw: (_ for _ in ()).throw(ConnectionError()) if url.endswith("/health") else orig(url, **kw)
    kopf.job_health()
    clock.t = T0 + timedelta(minutes=20)
    kopf.job_health()
    assert http.ntfy[-1]["topic"] == "aurena-admin"
    http.get = orig
    kopf.job_health()
    assert "wieder" in http.ntfy[-1]["title"]


def test_lange_laufende_posten_spaeter(env):
    adb, kopf, store, clock = env.adb, env.kopf, env.store, env.clock
    ende = T0 + timedelta(days=20)
    adb.add_lot(801, "Makita DHR243", ende)
    kopf.job_scan()
    assert store.lot(801)["stage"] == "later"
    clock.t = T0 + timedelta(hours=3)
    kopf.job_scan()
    assert store.lot(801)["stage"] == "later"          # erst nach later_recheck_hours erneut
    clock.t = ende - timedelta(days=13)
    kopf.job_scan()
    assert store.lot(801)["stage"] == "waiting_quick"
