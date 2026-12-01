"""ntfy-Nachrichten: je Posten, Kanal und Art höchstens einmal (UNIQUE in notifications)."""
from __future__ import annotations

import json
import logging

import requests

from .store import iso

log = logging.getLogger("kopf.notify")


class Notifier:
    def __init__(self, cfg: dict, store, http=None):
        self.cfg, self.store = cfg, store
        self.url = cfg["ntfy_url"].rstrip("/")
        self.token = cfg.get("ntfy_token") or ""
        self.dry_run = cfg.get("dry_run", False)
        self.http = http or requests.Session()

    def already_sent(self, lot_id: int, topic: str, kind: str) -> bool:
        return self.store.scalar("SELECT 1 FROM notifications WHERE lot_id=? AND topic=? AND kind=? AND ok=1",
                                 (lot_id, topic, kind)) is not None

    def publish(self, topic: str, title: str, message: str, priority: int = 3, tags=None, click=None,
                attach=None, actions=None) -> tuple[bool, str | None]:
        body = {"topic": topic + ("-test" if self.dry_run else ""), "title": title, "message": message,
                "priority": priority}
        if tags:
            body["tags"] = tags
        if click:
            body["click"] = click
        if attach:
            body["attach"] = attach
        if actions:
            body["actions"] = actions
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        try:
            r = self.http.post(self.url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                               headers={**headers, "Content-Type": "application/json"}, timeout=15)
            if r.status_code >= 300:
                return False, f"HTTP {r.status_code}: {r.text[:200]}"
            return True, None
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"

    def send_lot(self, lot_id: int, topic: str, kind: str, profile_ids: list[int], msg: dict) -> bool:
        """Sendet einmalig. msg: title, message, priority, tags, click, attach, actions."""
        if self.already_sent(lot_id, topic, kind):
            return False
        ok, err = self.publish(topic, **msg)
        self.store.execute(
            "INSERT INTO notifications (lot_id, topic, kind, profile_ids, sent_at, ok, title, payload, error) "
            "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(lot_id, topic, kind) DO UPDATE SET sent_at=excluded.sent_at, "
            "ok=excluded.ok, payload=excluded.payload, error=excluded.error",
            (lot_id, topic, kind, json.dumps(profile_ids), iso(), 1 if ok else 0, msg.get("title"),
             json.dumps(msg, ensure_ascii=False), err))
        if ok:
            log.info("Push %s an %s: %s", kind, topic, msg.get("title"))
        else:
            log.error("Push %s an %s fehlgeschlagen: %s", kind, topic, err)
        return ok
