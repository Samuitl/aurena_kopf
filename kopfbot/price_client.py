"""Client für die Preis-API (Vertrag v1 + v1.1) und Prüfung der Callback-Signatur."""
from __future__ import annotations

import hashlib
import hmac
import logging

import requests

log = logging.getLogger("kopf.preis")


class PriceApiError(Exception):
    pass


class PriceClient:
    def __init__(self, cfg: dict, http=None):
        self.base = cfg["preis_api_url"].rstrip("/")
        self.token = cfg.get("preis_api_token") or ""
        self.secret = (cfg.get("callback_secret") or "").encode()
        self.callback_url = cfg.get("callback_url")
        self.timeout = cfg.get("preis_api_timeout_s", 60)
        self.http = http or requests.Session()

    def _headers(self):
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    @staticmethod
    def build_item(lot: dict, image_urls: list[str], category_name: str | None) -> dict:
        cat = [c.strip() for c in (category_name or "").split(">") if c.strip()]
        return {
            "source": "aurena", "source_id": str(lot["lot_id"]), "url": lot.get("url"),
            "title": (lot.get("title") or "(ohne Titel)")[:1000], "description": lot.get("description"),
            "category_path": cat, "quantity": None, "condition_text": None, "image_urls": image_urls,
            "location": {"postcode": lot.get("postcode"), "country": "AT"},
        }

    def submit(self, external_id: str, mode: str, item: dict, deadline: str | None, priority: int = 5,
               callback: bool = True) -> tuple[int, dict]:
        body = {"external_id": external_id, "mode": mode, "priority": priority, "deadline": deadline,
                "item": item, "options": {"sources": ["willhaben", "ebay_sold", "ebay_active"]}}
        if callback and self.callback_url:
            body["callback_url"] = self.callback_url
        r = self.http.post(f"{self.base}/v1/evaluations", json=body, headers=self._headers(), timeout=self.timeout)
        if r.status_code not in (200, 202):
            raise PriceApiError(f"POST {r.status_code}: {r.text[:300]}")
        return r.status_code, r.json()

    def get_by_external(self, external_id: str) -> dict | None:
        r = self.http.get(f"{self.base}/v1/evaluations", params={"external_id": external_id},
                          headers=self._headers(), timeout=self.timeout)
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise PriceApiError(f"GET {r.status_code}: {r.text[:300]}")
        return r.json()

    def health(self) -> dict | None:
        try:
            r = self.http.get(f"{self.base}/health", timeout=10)
            return r.json()
        except Exception as e:
            log.debug("Preis-API /health: %s", e)
            return None

    def verify(self, body: bytes, signature: str | None) -> bool:
        if not self.secret:
            log.warning("Kein callback_secret gesetzt – Callback wird ungeprüft angenommen")
            return True
        if not signature or not signature.startswith("sha256="):
            return False
        expected = hmac.new(self.secret, body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, signature[7:])


def lot_value(result: dict | None) -> tuple[float | None, float | None]:
    """Wert des ganzen Loses (total_*), Rückfall: Stückpreis × Menge."""
    if not result:
        return None, None
    price = result.get("price") or {}
    if price.get("total_expected") is not None:
        return price.get("total_expected"), price.get("total_p25")
    q = (result.get("product") or {}).get("quantity") or 1
    mult = q if price.get("per_unit", True) else 1
    v, lo = price.get("expected"), price.get("p25")
    return (v * mult if v is not None else None), (lo * mult if lo is not None else None)
