"""Ein Thread je Job, höchstens eine Instanz je Job, sauberes Beenden über ein Stop-Event."""
from __future__ import annotations

import logging
import threading
import time

log = logging.getLogger("kopf.scheduler")


class Scheduler:
    def __init__(self, kopf, cfg: dict):
        self.kopf, self.cfg = kopf, cfg
        self.stop = threading.Event()
        self.threads: list[threading.Thread] = []
        self.last: dict[str, dict] = {}
        self.jobs = {
            "scan": (cfg["scan_interval_s"], kopf.job_scan),
            "evaluate": (cfg["evaluate_interval_s"], kopf.job_evaluate),
            "watch": (cfg["watch_interval_s"], kopf.job_watch),
            "outcomes": (cfg["outcomes_interval_s"], kopf.job_outcomes),
            "health": (cfg["health_interval_s"], kopf.job_health),
        }
        self._locks = {name: threading.Lock() for name in self.jobs}

    def run_job(self, name: str):
        """Job einmal ausführen (auch aus dem Dashboard). Läuft er schon, wird übersprungen."""
        lock = self._locks[name]
        if not lock.acquire(blocking=False):
            return None
        t0 = time.time()
        try:
            res = self.jobs[name][1]()
            self.last[name] = {"at": time.time(), "ok": True, "result": res, "s": round(time.time() - t0, 1)}
            if res and name not in ("health",):
                log.info("%s: %s", name, res)
            return res
        except Exception as e:
            self.last[name] = {"at": time.time(), "ok": False, "result": f"{type(e).__name__}: {e}",
                               "s": round(time.time() - t0, 1)}
            log.exception("Job %s fehlgeschlagen", name)
            return None
        finally:
            lock.release()

    def _loop(self, name: str, interval: float):
        # kleine Versetzung, damit nicht alle Jobs gleichzeitig starten
        self.stop.wait(list(self.jobs).index(name) * 2)
        while not self.stop.is_set():
            self.run_job(name)
            self.stop.wait(interval)

    def start(self):
        for name, (interval, _) in self.jobs.items():
            t = threading.Thread(target=self._loop, args=(name, interval), name=f"job-{name}", daemon=True)
            t.start()
            self.threads.append(t)
        log.info("Scheduler gestartet: %s", ", ".join(f"{n} alle {i:g} s" for n, (i, _) in self.jobs.items()))

    def shutdown(self, timeout: float = 30):
        self.stop.set()
        for t in self.threads:
            t.join(timeout)
