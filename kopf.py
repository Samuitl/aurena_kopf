"""Kopf (Entscheider) des Aurena-Bots.

  python kopf.py run                          Scheduler + Dashboard (Standard im Container)
  python kopf.py scan                         einmal: Posten übernehmen und filtern
  python kopf.py evaluate <posten> [--dry-run]  einen Posten komplett durchrechnen (wartet auf die Vollbewertung)
  python kopf.py explain <posten>             Zustand, Filter, Bewertung, Entscheidung je Profil
  python kopf.py status                       Posten je Zustand, offene Bewertungen, letzte Pushes
  python kopf.py notify-test                  Test-Nachricht an den Hauptkanal
  python kopf.py probe-detail <posten>        alle Zahlen der Aurena-Detailantwort mit Pfad (für fee_paths)
  python kopf.py route-test "<Adresse>" ["<Ziel>"]   Adresssuche und Route prüfen
  python kopf.py fuel-test "<Adresse>" [DIE]       Spritpreis von E-Control prüfen (DIE, SUP oder GAS)
  python kopf.py sold <posten> <preis>        tatsächlichen Wiederverkaufspreis festhalten
"""
from __future__ import annotations

import json
import logging
import sys
import time

from kopfbot.config import load_config


def setup_logging(cfg):
    logging.basicConfig(level=getattr(logging, str(cfg.get("log_level", "INFO")).upper(), logging.INFO),
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    cfg = load_config()
    if "--dry-run" in argv:
        cfg["dry_run"] = True
        argv = [a for a in argv if a != "--dry-run"]
    setup_logging(cfg)
    cmd, args = argv[0], argv[1:]
    if cmd == "run":
        from kopfbot.app import run
        run(cfg)
        return 0

    from kopfbot.app import build
    cfg, store, kopf, _ = build(cfg)
    kopf.ensure_default_profile()

    if cmd == "scan":
        print(kopf.job_scan())
    elif cmd == "evaluate":
        lot_id = int(args[0])
        kopf.refresh_from_source([lot_id])
        lot = store.lot(lot_id)
        if lot is None:
            kopf.sync()
            lot = store.lot(lot_id)
        if lot is None:
            print("Posten nicht in der Aurena-DB")
            return 1
        passed = kopf.screen(lot)
        print("Profile, die passen:", passed or "keins")
        if not passed:
            print(store.lot(lot_id)["stage_reason"])
            return 0
        kopf.submit(lot, "quick", priority=1)
        lot = store.lot(lot_id)
        print("nach Schnellbewertung:", lot["stage"], "-", lot["stage_reason"])
        for _ in range(120):
            if store.lot(lot_id)["stage"] != "waiting_full":
                break
            time.sleep(5)
            kopf.job_evaluate()
        explain(store, lot_id)
        if not cfg.get("dry_run"):
            s = store.settings()
            decs = kopf.decide(lot_id)
            print("Pushes:", kopf.notify(store.lot(lot_id), decs, "info", s))
    elif cmd == "explain":
        explain(store, int(args[0]))
    elif cmd == "status":
        for r in store.all("SELECT stage, COUNT(*) n FROM lots GROUP BY stage"):
            print(f"{r['stage']:16} {r['n']}")
        print("offene Bewertungen:", store.scalar("SELECT COUNT(*) FROM evaluations WHERE status IN ('queued','running','requested')"))
        for n in store.all("SELECT * FROM notifications ORDER BY id DESC LIMIT 10"):
            print(n["sent_at"], n["kind"], n["topic"], "ok" if n["ok"] else n["error"], n["title"])
    elif cmd == "notify-test":
        s = store.settings()
        print(kopf.notifier.publish(s["notify"]["main_topic"], "Test vom Kopf", "Pushes kommen an.", 3))
    elif cmd == "probe-detail":
        from kopfbot.fees import walk
        d = kopf.aurena.detail(int(args[0]))
        if d is None:
            print("Keine Detailantwort gespeichert. Erst anlegen:\n"
                  f"  docker compose -f ../aurena-bot/docker-compose.yml exec head python head.py enqueue detail {args[0]} --priority 1")
            kopf.aurena.enqueue("detail", [int(args[0])], priority=1)
            print("Auftrag wurde angelegt; in einer Minute erneut aufrufen.")
            return 1
        for path, v in walk(d):
            print(f"{path} = {v:g}")
        print("\nPassende Pfade in config.json unter fee_paths eintragen, z. B.\n"
              '  "fee_paths": {"buyer_premium_pct": ["<pfad>"], "vat_pct": ["<pfad>"]}')
    elif cmd == "route-test":
        c = kopf.router.geocode(args[0])
        print("Start:", c)
        if len(args) > 1 and c:
            z = kopf.router.geocode(args[1])
            print("Ziel:", z)
            if z:
                print("Route:", kopf.router.route(c, z))
    elif cmd == "fuel-test":
        c = kopf.router.geocode(args[0])
        if not c:
            print("Adresse nicht gefunden")
            return 1
        ft = args[1] if len(args) > 1 else "DIE"
        preise, stationen = kopf.fuel.fetch(c[0], c[1], ft)
        print(f"{ft}: {preise[:5]}")
        for st in stationen:
            print(f"  {st['price']:.3f}  {st['name']}  {st['address']}")
    elif cmd == "sold":
        store.execute("UPDATE outcomes SET sold_price=?, sold_at=datetime('now') WHERE lot_id=?", (float(args[1]), int(args[0])))
        print("gespeichert" if store.scalar("SELECT changes()") else "kein Ergebnis zu diesem Posten (erst nach dem Ende)")
    else:
        print(f"Unbekannter Befehl {cmd!r}\n{__doc__}")
        return 2
    return 0


def explain(store, lot_id: int) -> None:
    lot = store.lot(lot_id)
    if not lot:
        print("unbekannt")
        return
    print(f"{lot['lot_id']} {lot['title']}\n  Zustand: {lot['stage']} – {lot['stage_reason']}")
    print(f"  Ende {lot['ends_at']}, Gebot {lot['current_bid']} ({lot['bid_count']}), Start {lot['start_price']}")
    names = {p["id"]: p["name"] for p in store.profiles()}
    for f in store.all("SELECT * FROM filter_results WHERE lot_id=?", (lot_id,)):
        print(f"  Filter {names.get(f['profile_id'])}: {'passt' if f['passed'] else f['failed_step'] + ' – ' + f['reason']}")
    for d in store.all("SELECT * FROM decisions WHERE lot_id=?", (lot_id,)):
        print(f"  {names.get(d['profile_id'])}: Höchstgebot {d['hard_limit']}, Ziel {d['target_bid']}, "
              f"Gewinn {d['profit_at_hard']}/{d['profit_at_target']}, push={d['push']} ({d['reason']})")
        print("    " + json.dumps(json.loads(d["breakdown"] or "{}"), ensure_ascii=False))
    for l in store.all("SELECT * FROM stage_log WHERE lot_id=? ORDER BY id", (lot_id,)):
        print(f"  {l['at']} {l['from_stage']} → {l['to_stage']}: {l['reason']}")


if __name__ == "__main__":
    from kopfbot.routing import RoutingError
    try:
        sys.exit(main(sys.argv[1:]))
    except RoutingError as e:
        print(f"Routing-Fehler: {e}")
        sys.exit(1)
