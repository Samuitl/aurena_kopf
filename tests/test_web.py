import hashlib
import hmac
import json
from datetime import timedelta

import pytest
from starlette.testclient import TestClient

from conftest import T0
from kopfbot.scheduler import Scheduler
from kopfbot.sources import StatsCache
from kopfbot.web import Ctx, create_app


@pytest.fixture
def client(env):
    env.clock.t = None
    env.kopf._clock = None                      # Dashboard mit echter Zeit
    sched = Scheduler(env.kopf, env.cfg)
    app = create_app(Ctx(env.cfg, env.store, env.kopf, sched, StatsCache(env.sources, 60), env.sources))
    return TestClient(app)


def _lot(env, lid=101, hours=5):
    from datetime import datetime, timezone
    ende = datetime.now(timezone.utc) + timedelta(hours=hours)
    env.adb.add_lot(lid, "Makita DHR243 Akku-Bohrhammer", ende, bid=60, bids=2, updated=datetime.now(timezone.utc))
    env.kopf.job_scan()
    env.kopf.job_evaluate()
    ext = env.store.scalar("SELECT external_id FROM evaluations WHERE lot_id=? AND mode='full'", (lid,))
    env.kopf.handle_result(env.http.finish_full(ext))


def test_seiten(env, client):
    _lot(env)
    for url in ("/kandidaten", "/kandidaten?ansicht=alle", "/kandidaten?ansicht=bewertet&profil=1", "/posten/101",
                "/auktionen", "/profile", "/profile/1", "/profile/neu", "/einstellungen", "/kategorien",
                "/uebersicht", "/uebersicht?neu=1"):
        r = client.get(url)
        assert r.status_code == 200, url
        assert "Traceback" not in r.text
    r = client.get("/kandidaten")
    assert "Makita DHR243" in r.text and "lohnt" in r.text
    r = client.get("/posten/101")
    assert "Höchstgebot" in r.text and "Kosten beim Höchstgebot" in r.text
    r = client.get("/uebersicht")
    assert "Posten laufend" in r.text and "Preis-API" in r.text


def test_einstellungen_speichern(env, client):
    r = client.get("/einstellungen")
    assert r.status_code == 200
    s = env.store.settings()
    from kopfbot.settings import FIELDS, format_value
    form = {}
    for block, fields in FIELDS.items():
        for key, _, ftype, _ in fields:
            v = format_value(ftype, s[block][key])
            if ftype == "bool":
                if v:
                    form[f"{block}.{key}"] = "1"
            else:
                form[f"{block}.{key}"] = v
    form["margin.min_pct"] = "25"
    form["fees.buyer_premium_pct"] = "22"
    r = client.post("/einstellungen", data=form, follow_redirects=False)
    assert r.status_code == 303 and "msg=" in r.headers["location"]
    s = env.store.settings()
    assert s["margin"]["min_pct"] == pytest.approx(0.25) and s["fees"]["buyer_premium_pct"] == pytest.approx(0.22)
    form["margin.min_eur"] = "x"
    r = client.post("/einstellungen", data=form, follow_redirects=False)
    assert "err=" in r.headers["location"]


def test_profil_anlegen(env, client):
    form = {"name": "Mode Steiermark", "active": "1", "address": "Herrengasse 1, 8010 Graz", "fuel_type": "SUP",
            "consumption_l_100km": "6,5", "routing_enabled": "1", "max_km": "150", "states": ["St"],
            "ntfy_mode": "own", "ntfy_topic": "aurena-mode", "filters.__global": "1", "selling.__global": "1"}
    s = env.store.settings()
    from kopfbot.settings import FIELDS, format_value
    for key, _, ftype, _ in FIELDS["margin"]:
        form[f"margin.{key}"] = format_value(ftype, s["margin"][key])
    form["margin.min_pct"] = "30"
    r = client.post("/profile/neu", data=form, follow_redirects=False)
    assert r.status_code == 303
    p = env.store.one("SELECT * FROM profiles WHERE name='Mode Steiermark'")
    assert p["ntfy_topic"] == "aurena-mode" and p["lat"] is not None and p["consumption_l_100km"] == 6.5
    prof = env.store.profile(p["id"])
    assert prof["states"] == ["St"] and prof["filters"] is None and prof["margin"]["min_pct"] == pytest.approx(0.3)
    # Fehler: eigener Kanal ohne Name
    form2 = dict(form, name="X", ntfy_topic="")
    r = client.post("/profile/neu", data=form2, follow_redirects=False)
    assert "err=" in r.headers["location"]
    # Löschen
    r = client.post(f"/profile/{p['id']}/loeschen", follow_redirects=False)
    assert env.store.profile(p["id"]) is None


def test_posten_aktionen(env, client):
    _lot(env, 111)
    r = client.post("/posten/111/aktion", data={"aktion": "wert", "profil": "0", "wert": "999"}, follow_redirects=False)
    assert r.status_code == 303
    import time
    for _ in range(50):
        d = env.store.one("SELECT value FROM decisions WHERE lot_id=111")
        if d and d["value"] == 999:
            break
        time.sleep(0.05)
    assert env.store.one("SELECT value FROM decisions WHERE lot_id=111")["value"] == 999
    r = client.post("/posten/111/aktion", data={"aktion": "gebot_holen", "profil": "0"}, follow_redirects=False)
    assert any(t[0] == 111 and t[1] == "refresh" for t in env.adb.tasks())


def test_kategorien_und_gebuehren(env, client):
    _lot(env, 121)
    r = client.get("/kategorien")
    assert "Makita" in r.text
    client.post("/kategorien", data={"cat_5": "Werkzeug > Elektrowerkzeug"})
    assert env.store.scalar("SELECT name FROM categories WHERE id=5") == "Werkzeug > Elektrowerkzeug"
    client.post("/auktionen/1/gebuehren", data={"aufgeld": "22", "mwst": "0"})
    f = env.store.one("SELECT * FROM auction_fees WHERE auction_id=1")
    assert f["buyer_premium_pct"] == pytest.approx(0.22) and f["vat_pct"] == 0


def test_callback_signatur(env, client):
    body = json.dumps({"external_id": "unbekannt", "status": "done"}).encode()
    assert client.post("/callbacks/evaluation", content=body, headers={"X-Signature": "sha256=falsch"}).status_code == 401
    sig = hmac.new(b"geheim", body, hashlib.sha256).hexdigest()
    assert client.post("/callbacks/evaluation", content=body, headers={"X-Signature": f"sha256={sig}"}).status_code == 200


def test_passwort(env):
    env.cfg["dashboard_password"] = "pw"
    app = create_app(Ctx(env.cfg, env.store, env.kopf, None, None, []))
    c = TestClient(app)
    assert c.get("/profile").status_code == 401
    assert c.get("/profile", auth=("x", "pw")).status_code == 200
    assert c.get("/health").status_code == 200
