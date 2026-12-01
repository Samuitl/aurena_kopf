"""Steckbare Datenquellen.

Jede Quelle ist eine Klasse mit
  name, label            Kennung und Anzeigename
  stats() -> list[(Bezeichnung, Wert)]   Zahlen für den Tab „Übersicht“
  health() -> (ok: bool, Text)            Zustand
Neue Quelle: Datei in diesem Ordner mit einer Klasse, die von Source erbt, und Eintrag in TYPES unten –
oder ganz ohne Code über die Typen `sqlite_counts` / `postgres_counts` in config.json.
"""
from __future__ import annotations

import logging
import time

from .base import Source
from .counts import PostgresCounts, SqliteCounts
from .preis_api import PreisApiSource

log = logging.getLogger("kopf.sources")


def _aurena(cfg, entry, **kw):
    from .aurena import AurenaSource
    return AurenaSource(cfg, entry)


TYPES = {
    "aurena": _aurena,
    "preis_api": lambda cfg, entry, **kw: PreisApiSource(cfg, entry, kw.get("price_client")),
    "sqlite_counts": lambda cfg, entry, **kw: SqliteCounts(cfg, entry),
    "postgres_counts": lambda cfg, entry, **kw: PostgresCounts(cfg, entry),
}


def build_sources(cfg: dict, **kw) -> list[Source]:
    out = []
    for entry in cfg.get("sources", []):
        if entry.get("enabled", True) is False:
            continue
        typ = entry.get("type")
        if typ not in TYPES:
            log.warning("Unbekannter Quellentyp %r in config.json (erlaubt: %s)", typ, ", ".join(TYPES))
            continue
        try:
            out.append(TYPES[typ](cfg, entry, **kw))
        except Exception as e:                       # eine kaputte Quelle darf den Kopf nicht stoppen
            log.error("Quelle %s nicht eingerichtet: %s", entry.get("name"), e)
    return out


class StatsCache:
    """Zahlen werden teuer gezählt (Millionen Zeilen) → nur alle `ttl` Sekunden neu."""

    def __init__(self, sources: list[Source], ttl: float):
        self.sources, self.ttl = sources, ttl
        self._data: dict[str, tuple[float, dict]] = {}

    def get(self, force=False) -> list[dict]:
        out = []
        for s in self.sources:
            cached = self._data.get(s.name)
            if force or cached is None or time.time() - cached[0] > self.ttl:
                t0 = time.time()
                try:
                    ok, text = s.health()
                    stats = s.stats() if ok else []
                    err = None
                except Exception as e:
                    ok, text, stats, err = False, "Fehler", [], f"{type(e).__name__}: {e}"
                cached = (time.time(), {"name": s.name, "label": s.label, "ok": ok, "health": text,
                                        "stats": stats, "error": err, "ms": int((time.time() - t0) * 1000)})
                self._data[s.name] = cached
            d = dict(cached[1])
            d["age_s"] = int(time.time() - cached[0])
            out.append(d)
        return out
