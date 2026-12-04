"""Assemble tous les composants : base, réglages, writer, pipeline, workers, planificateur."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime

from .config import Settings
from .db import Database, iso
from .jobs import JobRunner
from .models import Topic
from .notify import Notifier
from .pipeline import Pipeline, default_stock
from .publisher import Publisher, make_publisher
from .scheduler import Scheduler
from .settings_store import SettingsStore
from .tts import TTSProvider, make_tts
from .util import log
from .visuals import StockProvider
from .writer import Writer


# Statuts depuis lesquels chaque action est permise
PUBLISHABLE = ("rendered", "scheduled", "failed", "dry_run")
REGENERABLE = ("rendered", "scheduled", "failed", "dry_run", "rejected", "skipped", "cancelled")


class Runtime:
    def __init__(
        self,
        base: Settings,
        *,
        writer: Writer | None = None,
        tts_factory: Callable[[Settings], TTSProvider] = make_tts,
        stock_factory: Callable[[Settings], StockProvider] = default_stock,
        publisher_factory: Callable[[Settings], Publisher] = make_publisher,
    ):
        base.ensure_dirs()
        self.db = Database(base.db_path)
        self.store = SettingsStore(base, self.db)
        self.notifier = Notifier(self.store.current)
        self.writer = writer or Writer(self.store.current)
        self.pipeline = Pipeline(
            self.store, self.db, self.writer,
            tts_factory=tts_factory, stock_factory=stock_factory, publisher_factory=publisher_factory,
        )
        self.runner = JobRunner(self.db, self.pipeline, self.store)
        self.scheduler = Scheduler(self.store, self.db, self.writer, self.submit, self.notifier)
        # pannes critiques (crédits épuisés, clé manquante, trop d'échecs) : pause + alerte, pas de boucle d'erreurs
        self.pipeline.on_critical = self.scheduler.pause
        self.runner.on_trip = self.scheduler.pause
        self.started_at: datetime | None = None

    @property
    def s(self) -> Settings:
        return self.store.current()

    # ------------------------------------------------------------------ cycle de vie
    def start(self) -> None:
        self.recover()
        self.runner.start()
        self.scheduler.start()
        self.started_at = datetime.now()

    def stop(self) -> None:
        self.scheduler.stop()
        self.runner.stop()

    def recover(self) -> None:
        """Après un arrêt brutal : relance les jobs de rendu interrompus ; ne rejoue JAMAIS une publication
        (risque de doublon) : le short passe en échec avec un message explicite."""
        for job in self.db.interrupted_jobs():
            sid = job.get("short_id")
            if job["type"] in ("generate", "rerender") and sid:
                self.db.reset_job(job["id"], "queued")
                self.db.update(sid, status="queued")
                log.warning("job %s (%s #%s) relancé après redémarrage", job["id"], job["type"], sid)
            else:
                self.db.reset_job(job["id"], "failed", "interrompu par un redémarrage")
                if sid:
                    self.db.update(
                        sid, status="failed", error_stage="publish",
                        error="Publication interrompue par un redémarrage : vérifie sur les réseaux que le short n'est pas déjà en ligne avant de réessayer.",
                    )

    # ------------------------------------------------------------------ actions (utilisées par l'interface et le planificateur)
    def submit(self, topic: Topic, auto_publish: bool = True) -> int:
        """Crée un short « en file » et le job de génération associé."""
        sid = self.db.create(topic.kind, topic.title, topic_data=asdict(topic), auto_publish=auto_publish, status="queued")
        self.db.enqueue("generate", sid)
        self.runner.wake()
        return sid

    def regenerate(self, sid: int, auto_publish: bool | None = None) -> bool:
        fields: dict = {"status": "queued", "error": None, "error_stage": None, "scheduled_at": None}
        if auto_publish is not None:
            fields["auto_publish"] = int(auto_publish)
        if not self.db.transition(sid, REGENERABLE, **fields):
            return False
        self.db.enqueue("generate", sid)
        self.runner.wake()
        return True

    def rerender(self, sid: int) -> bool:
        if not self.db.transition(sid, REGENERABLE, status="queued", error=None, error_stage=None, scheduled_at=None):
            return False
        self.db.enqueue("rerender", sid)
        self.runner.wake()
        return True

    def publish_now(self, sid: int, platforms: list[str] | None = None, *, force: bool = False) -> bool:
        """Lance la publication. Atomique : renvoie False si le short n'est pas (ou plus) publiable,
        par exemple après un double clic."""
        allowed = PUBLISHABLE + (("published",) if force else ())
        fields: dict = {"status": "publishing", "error": None, "error_stage": None, "scheduled_at": None}
        if platforms:
            fields["platforms_json"] = platforms
        if not self.db.transition(sid, allowed, **fields):
            return False
        self.db.enqueue("publish", sid, {"platforms": platforms} if platforms else None)
        self.runner.wake()
        return True

    def schedule(self, sid: int, when_utc: datetime, platforms: list[str] | None = None) -> bool:
        fields: dict = {"status": "scheduled", "scheduled_at": iso(when_utc), "error": None, "error_stage": None}
        if platforms:
            fields["platforms_json"] = platforms
        if not self.db.transition(sid, PUBLISHABLE, **fields):
            return False
        self.db.cancel_jobs_for_short(sid)
        return True

    def unschedule(self, sid: int) -> bool:
        return self.db.transition(sid, ("scheduled",), status="rendered", scheduled_at=None)

    def cancel(self, sid: int) -> bool:
        """Annule un short en file / en cours d'écriture ou de rendu (le worker s'arrête au prochain point de contrôle)."""
        if not self.db.transition(sid, ("queued", "writing", "rendering", "rendered", "scheduled"), status="cancelled"):
            return False
        self.db.cancel_jobs_for_short(sid)
        return True
