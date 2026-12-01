"""Quellen ohne eigenen Code: Verbindung + benannte Zähl-Abfragen aus config.json.

Beispiel (willhaben):
  {"type": "postgres_counts", "name": "willhaben", "label": "willhaben",
   "host": "db", "dbname": "willhaben", "user": "willhaben_api", "password_file": "/run/secrets/db_api_password",
   "queries": {"Anzeigen (geschätzt)": "SELECT reltuples::bigint FROM pg_class WHERE relname = 'ads'",
               "neu in 24 h": "SELECT count(*) FROM ads WHERE first_seen_at > now() - interval '24 hours'"}}
Beispiel (künftig Vinted als SQLite):
  {"type": "sqlite_counts", "name": "vinted", "label": "Vinted", "file": "/vinted/vinted.db",
   "queries": {"Artikel": "SELECT count(*) FROM items"}}
Eine Abfrage darf auch mehrere Spalten liefern; dann wird die erste Zeile als „a / b / c“ angezeigt.
"""
from __future__ import annotations

import os
import sqlite3

from .base import Source


def _fmt(row):
    if row is None:
        return "–"
    vals = list(row)
    return vals[0] if len(vals) == 1 else " / ".join("–" if v is None else str(v) for v in vals)


class SqliteCounts(Source):
    def _connect(self):
        path = self.entry["file"]
        if not os.path.exists(path):
            raise FileNotFoundError(path)
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
        con.execute("PRAGMA busy_timeout=10000")
        return con

    def health(self):
        try:
            self._connect().close()
            return True, "ok"
        except Exception as e:
            return False, f"nicht erreichbar: {e}"

    def stats(self):
        con = self._connect()
        try:
            return [(k, _fmt(con.execute(q).fetchone())) for k, q in self.entry.get("queries", {}).items()]
        finally:
            con.close()


class PostgresCounts(Source):
    def _password(self):
        if self.entry.get("password"):
            return self.entry["password"]
        f = self.entry.get("password_file")
        if f and os.path.exists(f):
            with open(f, encoding="utf-8") as fh:
                return fh.read().strip()
        return None

    def _connect(self):
        import psycopg                      # nur im Container installiert
        return psycopg.connect(host=self.entry.get("host", "db"), port=self.entry.get("port", 5432),
                               dbname=self.entry["dbname"], user=self.entry["user"], password=self._password(),
                               connect_timeout=5,
                               options=f"-c statement_timeout={int(self.entry.get('timeout_s', 20)) * 1000}")

    def health(self):
        try:
            self._connect().close()
            return True, "ok"
        except Exception as e:
            return False, f"nicht erreichbar: {type(e).__name__}"

    def stats(self):
        out = []
        with self._connect() as con:
            for k, q in self.entry.get("queries", {}).items():
                try:
                    out.append((k, _fmt(con.execute(q).fetchone())))
                except Exception as e:
                    con.rollback()
                    out.append((k, f"Fehler: {type(e).__name__}"))
        return out
