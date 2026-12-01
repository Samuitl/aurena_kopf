"""Zusammenbau: Konfiguration → Store → Dienste → Kopf → Scheduler + Web-Server."""
from __future__ import annotations

import logging
import signal
import threading

from .config import load_config
from .engine import Kopf
from .fuel import FuelPrices
from .notifier import Notifier
from .price_client import PriceClient
from .routing import Router
from .scheduler import Scheduler
from .sources import StatsCache, build_sources
from .sources.aurena import AurenaSource
from .store import Store


def build(cfg: dict | None = None, http=None):
    cfg = cfg or load_config()
    store = Store(cfg["db_file"], cfg.get("settings_defaults"))
    price = PriceClient(cfg, http=http)
    aurena_entry = next((s for s in cfg.get("sources", []) if s.get("type") == "aurena"), {})
    aurena = AurenaSource(cfg, aurena_entry)
    kopf = Kopf(cfg, store, aurena, price, Router(cfg, store, http=http), FuelPrices(cfg, store, http=http),
                Notifier(cfg, store, http=http))
    sources = build_sources(cfg, price_client=price)
    return cfg, store, kopf, sources


def run(cfg: dict | None = None) -> None:
    import uvicorn
    from .web import Ctx, create_app

    cfg, store, kopf, sources = build(cfg)
    kopf.ensure_default_profile()
    sched = Scheduler(kopf, cfg)
    stats = StatsCache(sources, cfg.get("stats_cache_s", 900))
    app = create_app(Ctx(cfg, store, kopf, sched, stats, sources))
    server = uvicorn.Server(uvicorn.Config(app, host=cfg["web_host"], port=cfg["web_port"], log_level="warning",
                                           access_log=False))

    def stop(*_):
        logging.getLogger("kopf").info("Beende …")
        sched.stop.set()
        server.should_exit = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    sched.start()
    logging.getLogger("kopf").info("Dashboard auf http://%s:%s", cfg["web_host"], cfg["web_port"])
    server.install_signal_handlers = lambda: None
    server.run()
    sched.shutdown()
