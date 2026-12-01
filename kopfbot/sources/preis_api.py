from __future__ import annotations

from .base import Source


class PreisApiSource(Source):
    """Zustand und Warteschlange der Preis-API (über /health)."""

    def __init__(self, cfg, entry, price_client=None):
        super().__init__(cfg, entry)
        self.client = price_client

    def health(self):
        if self.client is None:
            return False, "kein Client"
        h = self.client.health()
        if h is None:
            return False, "nicht erreichbar"
        self._last = h
        return h.get("db") == "ok", "ok" if h.get("db") == "ok" else f"DB {h.get('db')}"

    def stats(self):
        h = getattr(self, "_last", None) or {}
        queue = h.get("queue") or {}
        return [("LLM", h.get("llm", "–")), ("willhaben-Zugriff", h.get("willhaben", "–")),
                ("eBay", h.get("ebay_api", "–")),
                ("Warteschlange", sum(queue.values()) if queue else 0)] + \
               [(f"  {k}", v) for k, v in sorted(queue.items())]
