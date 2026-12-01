"""Konfiguration der Infrastruktur (Pfade, Adressen, Secrets).

Vorrang: Standardwerte < config.json < Umgebungsvariable KOPF_<SCHLÜSSEL> (nur oberste Ebene).
Fachliche Einstellungen (Filter, Margen, Zeitplan …) stehen NICHT hier, sondern in der Datenbank und werden
im Dashboard bearbeitet (siehe settings.py). Ihre Startwerte kommen aus `settings_defaults` in config.json.
Schlüssel mit der Endung `_file` zeigen auf eine Datei (Docker-Secret); der Inhalt steht danach ohne `_file` bereit.
"""
from __future__ import annotations

import copy
import json
import logging
import os

log = logging.getLogger("kopf.config")

DEFAULTS: dict = {
    "db_file": "kopf.db",
    "heartbeat_file": "kopf.heartbeat",
    "timezone": "Europe/Vienna",
    "log_level": "INFO",
    "dry_run": False,                     # True: keine echten Pushes, nur Log bzw. Test-Kanal

    # Aurena-Scraper (SQLite im Volume aurena-data)
    "aurena_db_file": "/aurena/aurena.db",
    "aurena_archiv_db_file": "/aurena/aurena_archiv.db",
    "fee_paths": {                        # Feldpfade in posten_detail (ungeprüft, mit probe-detail ermitteln)
        "buyer_premium_pct": [],
        "vat_pct": [],
    },

    # Preis-API
    "preis_api_url": "http://preis-api:8000",
    "preis_api_token": "",
    "preis_api_token_file": "/run/secrets/api_token",
    "callback_secret": "",
    "callback_secret_file": "/run/secrets/callback_secret",
    "callback_url": "http://kopf:8090/callbacks/evaluation",
    "preis_api_timeout_s": 60,
    "full_poll_minutes": 3,               # Rückfall, falls ein Callback verloren geht

    # ntfy
    "ntfy_url": "http://ntfy:80",
    "ntfy_token": "",
    "ntfy_token_file": "/run/secrets/ntfy_token",
    "ntfy_click_base": "",               # z. B. http://192.168.1.10:8090 → Knopf "Dashboard" in der Nachricht

    # Routing / Geocoding
    "routing_provider": "ors",            # ors | osrm | none
    "geocoder": "",                       # leer = passend zum Routing (ors → ors, osrm → nominatim)
    # OpenRouteService über HeiGIT (api.openrouteservice.org ist seit Nov. 2026 abgeschaltet, Schlüssel bleibt gleich)
    "ors_geocode_url": "https://api.heigit.org/pelias/v1",
    "ors_directions_url": "https://api.heigit.org/openrouteservice/v2",
    "ors_api_key": "",
    "ors_api_key_file": "/run/secrets/ors_api_key",
    "ors_daily_limit": 2000,
    "ors_geocode_daily_limit": 1000,
    "osrm_url": "http://osrm:5000",
    "nominatim_url": "https://nominatim.openstreetmap.org",
    "nominatim_user_agent": "aurena-kopf/1.0 (privat)",
    "http_timeout_s": 20,

    # Spritpreise
    "econtrol_url": "https://api.e-control.at/sprit/1.0",

    # Dashboard
    "web_host": "0.0.0.0",
    "web_port": 8090,
    "dashboard_password": "",
    "dashboard_password_file": "",        # gesetzt → HTTP-Basic (Benutzer beliebig)

    # Takt der Jobs (Sekunden)
    "scan_interval_s": 300,
    "evaluate_interval_s": 15,
    "watch_interval_s": 60,
    "outcomes_interval_s": 1800,
    "health_interval_s": 60,
    "stats_cache_s": 900,
    "alert_after_minutes": 15,
    "evaluate_batch": 20,
    "scan_batch": 20000,                  # so viele neue Posten filtert ein Scan höchstens
    "later_recheck_hours": 6,             # Posten, die noch zu lange laufen, so oft neu prüfen
    "purge_after_days": 14,               # ausgefilterte Posten so lange nach Ende behalten

    # Datenquellen für die Übersicht (steckbar, siehe kopf/sources)
    "sources": [
        {"type": "aurena", "name": "aurena", "label": "Aurena"},
        {"type": "preis_api", "name": "preis", "label": "Preis-API"},
    ],

    # Startwerte der Einstellungen (nur beim ersten Start, danach gilt die DB)
    "settings_defaults": {},
    # Startprofil, wenn noch keins existiert
    "default_profile": {"name": "Standard", "address": "", "fuel_type": "DIE", "consumption_l_100km": 7.0},
}


def _read_file(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _coerce(raw: str, default):
    if isinstance(default, bool):
        return raw.strip().lower() not in ("0", "false", "no", "nein", "off", "")
    if isinstance(default, int):
        return int(raw)
    if isinstance(default, float):
        return float(raw)
    if isinstance(default, (list, dict)):
        return json.loads(raw)
    return raw


def load_config(path: str | None = None, env: dict | None = None) -> dict:
    env = os.environ if env is None else env
    cfg = copy.deepcopy(DEFAULTS)
    path = path or env.get("KOPF_CONFIG") or "config.json"
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        for k, v in data.items():
            if k.startswith("_"):
                continue
            if k not in DEFAULTS:
                log.warning("config.json: unbekannter Schlüssel '%s' wird ignoriert", k)
                continue
            cfg[k] = v
    for k, default in DEFAULTS.items():
        name = "KOPF_" + k.upper()
        if name in env:
            cfg[k] = _coerce(env[name], default)
    # Secrets aus Dateien (nur wenn der Klartext-Schlüssel leer ist)
    for k in list(cfg):
        if k.endswith("_file") and k[:-5] in cfg and not cfg[k[:-5]] and cfg[k]:
            cfg[k[:-5]] = _read_file(cfg[k])
    if cfg["routing_provider"] not in ("ors", "osrm", "none"):
        raise ValueError("routing_provider muss ors, osrm oder none sein")
    if not cfg["geocoder"]:
        cfg["geocoder"] = "ors" if cfg["routing_provider"] == "ors" else "nominatim"
    return cfg
