"""Aurena-Adapter: die einzige Stelle mit Wissen über das Schema des Aurena-Scrapers (aurena-bot v03).

Haupt-DB (SQLite, WAL): auktion, posten, plz/ort/strasse, posten_detail, enrichment_tasks, meta.
Archiv (eigene Datei): verkauf (Zuschläge beendeter Posten mit Geboten).
Der Kopf schreibt nur in enrichment_tasks (Aufträge refresh/detail), mit derselben SQL wie `head.py enqueue`.
"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from .base import Source

LOT_SQL = """
SELECT p.id AS lot_id, p.auktion_id AS auction_id, a.name AS auction_name, a.kategorien AS auction_categories,
       p.losnummer, p.titel AS title, p.beschreibung AS description, p.url, p.bild_url AS image_url,
       p.kategorie_id AS category_id, s.name AS street, z.plz AS postcode, o.name AS city,
       p.startgebot AS start_price, p.hoechstgebot AS current_bid, p.anzahl_gebote AS bid_count,
       p.letztes_gebot_zeit AS last_bid_at, p.endzeit AS ends_at, p.aktualisiert AS source_updated
FROM posten p
JOIN auktion a ON a.id = p.auktion_id
LEFT JOIN strasse s ON s.id = a.strasse_id
LEFT JOIN plz z ON z.id = a.plz_id
LEFT JOIN ort o ON o.id = a.ort_id
"""


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds")


class AurenaSource(Source):
    name, label = "aurena", "Aurena"

    def __init__(self, cfg: dict, entry: dict | None = None):
        super().__init__(cfg, entry or {"name": "aurena", "label": "Aurena"})
        self.db_file = (entry or {}).get("file") or cfg["aurena_db_file"]
        self.archiv_file = (entry or {}).get("archiv_file") or cfg["aurena_archiv_db_file"]

    @contextmanager
    def connect(self, write=False):
        if not os.path.exists(self.db_file):
            raise FileNotFoundError(f"Aurena-DB nicht gefunden: {self.db_file}")
        if write:
            con = sqlite3.connect(self.db_file, timeout=30)
        else:
            con = sqlite3.connect(f"file:{self.db_file}?mode=ro", uri=True, timeout=30)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA busy_timeout=30000")
        try:
            yield con
        finally:
            con.close()

    # ------------------------------------------------------------ Posten lesen
    def lots_changed_since(self, since_iso: str | None, ended_grace_h: float = 3,
                           now: datetime | None = None) -> list[dict]:
        """Posten, die laufen (oder vor kurzem endeten) und seit `since_iso` neu abgerufen wurden."""
        grenze = _iso((now or datetime.now(timezone.utc)) - timedelta(hours=ended_grace_h))
        sql = LOT_SQL + " WHERE p.endzeit > ?"
        args: list = [grenze]
        if since_iso:
            sql += " AND (p.aktualisiert IS NULL OR p.aktualisiert > ?)"
            args.append(since_iso)
        with self.connect() as con:
            return [dict(r) for r in con.execute(sql, args)]

    def lots_by_ids(self, ids: list[int]) -> dict[int, dict]:
        out = {}
        with self.connect() as con:
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                q = LOT_SQL + f" WHERE p.id IN ({','.join('?' * len(chunk))})"
                for r in con.execute(q, chunk):
                    out[r["lot_id"]] = dict(r)
        return out

    def image_urls(self, lot_id: int, limit: int = 5) -> list[str]:
        with self.connect() as con:
            return [r[0] for r in con.execute("SELECT url FROM bild WHERE posten_id=? ORDER BY pos LIMIT ?",
                                              (lot_id, limit))]

    def detail(self, lot_id: int) -> dict | None:
        with self.connect() as con:
            r = con.execute("SELECT daten FROM posten_detail WHERE posten_id=?", (lot_id,)).fetchone()
        return json.loads(r[0]) if r else None

    def final_price(self, lot_id: int) -> tuple[float | None, bool, bool]:
        """(Zuschlag, endgültig?, gefunden?). Posten ohne Gebote stehen nicht im Archiv (unverkauft)."""
        if os.path.exists(self.archiv_file):
            con = sqlite3.connect(f"file:{self.archiv_file}?mode=ro", uri=True, timeout=30)
            try:
                r = con.execute("SELECT zuschlag, endpreis_final FROM verkauf WHERE posten_id=?", (lot_id,)).fetchone()
            finally:
                con.close()
            if r:
                return r[0], bool(r[1]), True
        with self.connect() as con:
            r = con.execute("SELECT hoechstgebot, anzahl_gebote, aktualisiert, endzeit FROM posten WHERE id=?",
                            (lot_id,)).fetchone()
        if r:
            final = bool(r["aktualisiert"] and r["endzeit"] and r["aktualisiert"] > r["endzeit"])
            if (r["anzahl_gebote"] or 0) == 0:
                return None, final, True
            return r["hoechstgebot"], final, True
        return None, False, False

    def task_status(self, lot_id: int, kind: str) -> dict | None:
        with self.connect() as con:
            r = con.execute("SELECT status, finished_at, error FROM enrichment_tasks WHERE posten_id=? AND kind=?",
                            (lot_id, kind)).fetchone()
        return dict(r) if r else None

    # ------------------------------------------------------- Aufträge anlegen
    def enqueue(self, kind: str, lot_ids: list[int], priority: int = 5) -> int:
        """Wie `head.py enqueue`: neuer Auftrag, oder erledigter/fehlgeschlagener wird wieder aufgenommen.
        Ein offener Auftrag bekommt höchstens eine bessere Priorität."""
        n = 0
        with self.connect(write=True) as con:
            for pid in lot_ids:
                cur = con.execute(
                    "INSERT INTO enrichment_tasks (posten_id, kind, priority) VALUES (?,?,?) "
                    "ON CONFLICT(posten_id, kind) DO UPDATE SET status='pending', attempts=0, "
                    "priority=excluded.priority, next_try_at=NULL, error=NULL, finished_at=NULL "
                    "WHERE status IN ('done','gone','failed')", (pid, kind, priority))
                n += cur.rowcount
                con.execute("UPDATE enrichment_tasks SET priority=MIN(priority, ?) "
                            "WHERE posten_id=? AND kind=? AND status='pending'", (priority, pid, kind))
            con.commit()
        return n

    # ------------------------------------------------------------ Kategorien
    def category_samples(self, per_category: int = 4) -> list[dict]:
        with self.connect() as con:
            rows = con.execute(
                "SELECT kategorie_id, COUNT(*) AS n FROM posten WHERE kategorie_id IS NOT NULL "
                "GROUP BY kategorie_id ORDER BY n DESC").fetchall()
            out = []
            for r in rows:
                titles = [t[0] for t in con.execute(
                    "SELECT titel FROM posten WHERE kategorie_id=? AND titel IS NOT NULL ORDER BY random() LIMIT ?",
                    (r["kategorie_id"], per_category))]
                out.append({"id": r["kategorie_id"], "n": r["n"], "samples": titles})
        return out

    def auctions(self) -> list[dict]:
        with self.connect() as con:
            return [dict(r) for r in con.execute(
                "SELECT a.id, a.name, a.firma, a.kategorien, a.anzahl_posten, a.endzeit, s.name AS street, "
                "z.plz AS postcode, o.name AS city, (SELECT MAX(endzeit) FROM posten p WHERE p.auktion_id=a.id) "
                "AS last_end FROM auktion a LEFT JOIN strasse s ON s.id=a.strasse_id LEFT JOIN plz z ON "
                "z.id=a.plz_id LEFT JOIN ort o ON o.id=a.ort_id ORDER BY COALESCE(last_end, a.endzeit)")]

    # -------------------------------------------------------------- Übersicht
    def health(self):
        try:
            with self.connect() as con:
                con.execute("SELECT 1 FROM posten LIMIT 1")
            return True, "ok"
        except Exception as e:
            return False, f"nicht lesbar: {e}"

    def stats(self):
        jetzt = _iso(datetime.now(timezone.utc))
        with self.connect() as con:
            q = lambda sql, *a: con.execute(sql, a).fetchone()[0]
            meta = dict(con.execute("SELECT key, value FROM meta").fetchall())
            out = [
                ("Auktionen", q("SELECT COUNT(*) FROM auktion")),
                ("Posten laufend", q("SELECT COUNT(*) FROM posten WHERE endzeit > ?", jetzt)),
                ("Posten mit Geboten", q("SELECT COUNT(*) FROM posten WHERE endzeit > ? AND anzahl_gebote > 0", jetzt)),
                ("Aufträge offen", q("SELECT COUNT(*) FROM enrichment_tasks WHERE status IN ('pending','running')")),
                ("Aufträge fehlgeschlagen", q("SELECT COUNT(*) FROM enrichment_tasks WHERE status='failed'")),
                ("Letzter Lauf", f"{meta.get('letzter_lauf_ende') or meta.get('letzter_lauf_start') or '–'} "
                                 f"({meta.get('letzter_lauf_status', '–')})"),
            ]
        if os.path.exists(self.archiv_file):
            con = sqlite3.connect(f"file:{self.archiv_file}?mode=ro", uri=True, timeout=10)
            try:
                out.append(("Archiv (verkaufte Posten)", con.execute("SELECT COUNT(*) FROM verkauf").fetchone()[0]))
            finally:
                con.close()
        return out
