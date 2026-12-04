"""Planificateur : surveille les tendances, met les shorts en file, déclenche les publications planifiées.

Le planificateur ne produit rien lui-même : il crée des lignes `shorts` + des jobs `generate`, que les workers
traitent. L'interface reste donc réactive et le quota du jour tient compte des shorts déjà en cours."""
from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .config import Settings
from .db import Database, iso
from .models import Topic
from .notify import Notifier
from .settings_store import SettingsStore
from .trends import fetch_trends, pick_evergreen, select_fresh_trends
from .util import log
from .writer import Writer


def is_active(now_local: datetime, start_hour: int, end_hour: int) -> bool:
    return start_hour <= now_local.hour < end_hour


def elapsed_fraction(now_local: datetime, start_hour: int, end_hour: int) -> float:
    """Part de la plage horaire active déjà écoulée (0 à 1)."""
    hours = now_local.hour + now_local.minute / 60
    span = max(end_hour - start_hour, 1)
    return min(max((hours - start_hour) / span, 0.0), 1.0)


def plan_jobs(
    *,
    now_local: datetime,
    used_today: int,
    new_trends: list[Topic],
    evergreen: Callable[[], Topic],
    cap: int,
    min_per_day: int,
    max_per_cycle: int,
    start_hour: int,
    end_hour: int,
) -> list[Topic]:
    """Décide quoi lancer maintenant.

    1. Les tendances fraîches passent en premier : c'est là que se trouve le pic de popularité.
    2. Si le rythme minimal de la journée n'est pas tenu, on complète avec des sujets intemporels.
    Jamais plus que le quota du jour ni que `max_per_cycle` par passage. `used_today` = publiés + déjà en cours."""
    if not is_active(now_local, start_hour, end_hour):
        return []
    room = min(cap - used_today, max_per_cycle)
    if room <= 0:
        return []
    jobs = list(new_trends[:room])
    target_now = math.ceil(min_per_day * elapsed_fraction(now_local, start_hour, end_hour))
    deficit = target_now - (used_today + len(jobs))
    for _ in range(max(0, min(deficit, room - len(jobs)))):
        jobs.append(evergreen())
    return jobs


class Scheduler:
    def __init__(
        self,
        store: SettingsStore,
        db: Database,
        writer: Writer,
        submit: Callable[[Topic, bool], int],
        notifier: Notifier | None = None,
    ):
        self.store, self.db, self.writer, self.submit, self.notifier = store, db, writer, submit, notifier
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_cycle = 0.0
        self.last_tick = 0.0

    @property
    def s(self) -> Settings:
        return self.store.current()

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.s.timezone)

    # ------------------------------------------------------------------ pause / reprise
    def pause(self, reason: str = "") -> None:
        if not self.s.scheduler_enabled:
            return  # déjà en pause : pas de seconde alerte
        self.store.set_value("scheduler_enabled", False)
        self.db.kv_set("pause_reason", reason)
        if reason and self.notifier:
            self.notifier.send(f"[{self.s.channel_name}] Génération automatique en pause : {reason}")

    def resume(self) -> None:
        self.store.set_value("scheduler_enabled", True)
        self.db.kv_set("pause_reason", "")

    def pause_reason(self) -> str:
        return self.db.kv_get("pause_reason", "") or ""

    # ------------------------------------------------------------------ tendances
    def fresh_trend_topics(self, now_utc: datetime) -> list[Topic]:
        s = self.s
        try:
            trends = fetch_trends(s.geo)
        except Exception as e:
            log.warning("flux Google Trends indisponible : %s", e)
            return []
        topics = select_fresh_trends(trends, blocked=s.blocked_keywords, max_age_hours=s.trend_max_age_hours, now=now_utc)
        since = now_utc - timedelta(hours=48)
        topics = [t for t in topics if not self.db.topic_seen(t.title, since)]
        if not topics:
            return []
        try:
            kept = self.writer.triage(topics[:6])
        except Exception as e:
            log.warning("tri des tendances impossible : %s", e)
            return []
        kept_titles = {t.title for t in kept}
        for t in topics[:6]:  # mémorise les écartées pour ne pas les re-trier à chaque cycle
            if t.title not in kept_titles:
                sid = self.db.create(t.kind, t.title, status="skipped")
                self.db.update(sid, error="écartée au tri (sensible ou peu drôle)")
        return kept

    # ------------------------------------------------------------------ un passage
    def cycle(self, now_local: datetime | None = None, *, ignore_hours: bool = False) -> int:
        """Lit les tendances et met en file les shorts à produire. Renvoie le nombre de shorts créés."""
        s = self.s
        now_local = now_local or datetime.now(self.tz)
        now_utc = now_local.astimezone(timezone.utc)
        midnight = now_local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        used = self.db.posted_since(midnight) + self.db.inflight_auto()
        if used >= s.daily_cap:
            return 0
        if s.review_required and self.db.count_shorts(("rendered",)) >= s.max_pending_review:
            return 0  # la file de validation est pleine : inutile d'en produire davantage

        start, end = (0, 24) if ignore_hours else (s.active_start_hour, s.active_end_hour)
        if not is_active(now_local, start, end):
            return 0
        trends = self.fresh_trend_topics(now_utc)

        def evergreen() -> Topic:
            return pick_evergreen(set(self.db.recent("topic", 60)), month=now_local.month)

        jobs = plan_jobs(
            now_local=now_local,
            used_today=used,
            new_trends=trends,
            evergreen=evergreen,
            cap=s.daily_cap,
            min_per_day=s.min_per_day,
            max_per_cycle=s.max_per_cycle,
            start_hour=start,
            end_hour=end,
        )
        for topic in jobs:
            self.submit(topic, True)
        self.db.kv_set("last_cycle", {"at": iso(now_utc), "trends": len(trends), "enqueued": len(jobs)})
        return len(jobs)

    def publish_due(self, now_utc: datetime | None = None) -> int:
        """Met en file les publications planifiées dont l'heure est arrivée."""
        n = 0
        for row in self.db.due_scheduled(now_utc or datetime.now(timezone.utc)):
            if not self.db.has_active_job(row["id"]):
                self.db.enqueue("publish", row["id"])
                n += 1
        return n

    def tick(self, now_utc: datetime | None = None) -> None:
        self.last_tick = time.time()
        if self.publish_due(now_utc):
            pass  # les workers sont réveillés par la file
        s = self.s
        if s.scheduler_enabled and time.time() - self._last_cycle >= s.poll_minutes * 60:
            self._last_cycle = time.time()
            n = self.cycle()
            if n:
                log.info("cycle : %d short(s) mis en file — %s", n, self.db.stats())

    # ------------------------------------------------------------------ boucle
    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="scheduler", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)

    @property
    def alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def next_cycle_in(self) -> int:
        """Secondes avant la prochaine vérification des tendances (0 si imminente)."""
        return max(int(self.s.poll_minutes * 60 - (time.time() - self._last_cycle)), 0)

    def _loop(self) -> None:
        s = self.s
        log.info(
            "planificateur démarré : %d shorts/jour max, plage %dh-%dh (%s), sondage toutes les %d min",
            s.daily_cap, s.active_start_hour, s.active_end_hour, s.timezone, s.poll_minutes,
        )
        while not self._stop.is_set():
            try:
                self.tick()
                self.prune_files()
            except Exception:
                log.exception("erreur inattendue dans le planificateur (il continue)")
            self._stop.wait(15)

    def prune_files(self) -> None:
        """Supprime les fichiers des shorts réglés (publiés, échoués, rejetés…) plus vieux que `keep_days`.
        Un short en attente (à valider, planifié, en cours) n'est jamais touché."""
        if time.time() - getattr(self, "_last_prune", 0) < 3600:
            return
        self._last_prune = time.time()
        before = datetime.now(timezone.utc) - timedelta(days=self.s.keep_days)
        from pathlib import Path

        for row in self.db.prunable(before):
            for key in ("video_path", "thumb_path"):
                if row.get(key):
                    Path(row[key]).unlink(missing_ok=True)
            self.db.update(row["id"], video_path=None, thumb_path=None)
        out = self.s.outbox_dir
        if out.exists():
            cutoff = time.time() - self.s.keep_days * 86400
            for p in out.iterdir():
                if p.is_file() and p.stat().st_mtime < cutoff:
                    p.unlink(missing_ok=True)

