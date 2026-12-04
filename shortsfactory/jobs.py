"""File de jobs persistante (SQLite) traitée par des threads : generate, rerender, publish."""
from __future__ import annotations

import threading
from collections.abc import Callable

from .db import Database
from .pipeline import Pipeline
from .settings_store import SettingsStore
from .util import log


class JobRunner:
    def __init__(self, db: Database, pipeline: Pipeline, store: SettingsStore, on_trip: Callable[[str], None] | None = None):
        self.db, self.pipeline, self.store = db, pipeline, store
        self.on_trip = on_trip  # appelé quand trop d'échecs d'affilée : pause du planificateur
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._threads: list[threading.Thread] = []
        self.current: dict[int, str] = {}  # worker -> description du job en cours (pour l'interface)

    def start(self) -> None:
        n = max(1, self.store.current().workers)
        for i in range(n):
            t = threading.Thread(target=self._loop, args=(i,), name=f"worker-{i}", daemon=True)
            t.start()
            self._threads.append(t)
        log.info("%d worker(s) démarré(s)", n)

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._wake.set()
        for t in self._threads:
            t.join(timeout)

    def wake(self) -> None:
        self._wake.set()

    @property
    def alive(self) -> bool:
        return any(t.is_alive() for t in self._threads)

    def _loop(self, idx: int) -> None:
        while not self._stop.is_set():
            try:
                job = self.db.claim_next()
            except Exception:
                log.exception("lecture de la file impossible")
                self._stop.wait(5)
                continue
            if job is None:
                self._wake.wait(2.0)
                self._wake.clear()
                continue
            self.run_job(job, idx)

    def run_job(self, job: dict, idx: int = 0) -> None:
        sid, kind = job.get("short_id"), job["type"]
        self.current[idx] = f"{kind} #{sid}"
        try:
            status = self._dispatch(kind, sid, job.get("payload") or {})
            self.db.finish_job(job["id"], "done" if status != "failed" else "failed", None if status != "failed" else "voir le détail du short")
        except Exception as e:  # garde-fou : le pipeline ne doit pas lever, mais le worker ne doit jamais mourir
            log.exception("job %s (%s #%s) interrompu", job["id"], kind, sid)
            self.db.finish_job(job["id"], "failed", f"{type(e).__name__}: {e}"[:500])
            if sid:
                self.db.update(sid, status="failed", error=f"{type(e).__name__}: {e}"[:500], error_stage="generate" if kind == "generate" else "render")
        finally:
            self.current.pop(idx, None)
        self._check_breaker()

    def _dispatch(self, kind: str, sid: int | None, payload: dict) -> str:
        if sid is None:
            return "failed"
        if kind == "generate":
            return self._chain(sid, self.pipeline.generate(sid))
        if kind == "rerender":
            return self._chain(sid, self.pipeline.rerender(sid))
        if kind == "publish":
            plats = tuple(payload["platforms"]) if payload.get("platforms") else None
            return self.pipeline.publish(sid, plats)
        raise ValueError(f"type de job inconnu : {kind}")

    def _chain(self, sid: int, status: str) -> str:
        """Après un rendu réussi : publication immédiate, sauf validation manuelle demandée."""
        if status != "rendered":
            return status
        row = self.db.get(sid) or {}
        s = self.store.current()
        if row.get("auto_publish") and s.auto_publish and not s.review_required:
            self.db.enqueue("publish", sid)
            self.wake()
        return status

    def _check_breaker(self) -> None:
        limit = self.store.current().max_consecutive_failures
        n = self.db.consecutive_failures()
        if n >= limit and self.on_trip:
            self.on_trip(f"{n} shorts ont échoué d'affilée : génération automatique mise en pause. Vérifie l'erreur dans « Vidéos », puis reprends.")
