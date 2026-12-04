"""Un short, étape par étape : generate (script + modération + rendu), rerender, publish.

Chaque étape consigne son issue en base et ne lève jamais d'exception : un échec sur un short ne doit pas
arrêter le service. `error_stage` indique à l'interface ce que « Réessayer » doit relancer."""
from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from .config import Settings
from .db import Database
from .elevenlabs import CreditsLow
from .models import Script, Topic
from .publisher import PublishRequest, Publisher, build_caption, make_publisher
from .render import render_short
from .settings_store import SettingsStore
from .tts import TTSProvider, make_tts
from .util import ConfigError, log
from .visuals import NullStock, PexelsStock, StockProvider
from .writer import Writer, final_hashtags


class Cancelled(RuntimeError):
    pass


def default_stock(s: Settings) -> StockProvider:
    return PexelsStock(s.pexels_api_key, s.cache_dir) if s.pexels_api_key else NullStock()


class Pipeline:
    def __init__(
        self,
        store: SettingsStore,
        db: Database,
        writer: Writer,
        *,
        tts_factory: Callable[[Settings], TTSProvider] = make_tts,
        stock_factory: Callable[[Settings], StockProvider] = default_stock,
        publisher_factory: Callable[[Settings], Publisher] = make_publisher,
        keep_work: bool = False,
    ):
        self.store, self.db, self.writer = store, db, writer
        self.tts_factory, self.stock_factory, self.publisher_factory = tts_factory, stock_factory, publisher_factory
        self.keep_work = keep_work
        self.on_critical: Callable[[str], None] | None = None  # branché sur la pause du planificateur

    @property
    def s(self) -> Settings:
        return self.store.current()

    # ------------------------------------------------------------------ utilitaires
    def _checkpoint(self, sid: int) -> None:
        row = self.db.get(sid)
        if row is None or row["status"] == "cancelled":
            raise Cancelled()

    def _fail(self, sid: int, stage: str, exc: Exception) -> None:
        log.exception("[#%d] échec à l'étape %s", sid, stage)
        msg = f"{type(exc).__name__}: {exc}"[:500]
        self.db.update(sid, status="failed", error=msg, error_stage=stage)
        if isinstance(exc, (CreditsLow, ConfigError)) and self.on_critical:
            self.on_critical(str(exc))

    def _topic(self, row: dict) -> Topic:
        if row.get("topic_json"):
            return Topic.from_dict(json.loads(row["topic_json"]))
        return Topic(kind=row.get("kind") or "evergreen", title=row.get("topic") or "")

    # ------------------------------------------------------------------ 1. écriture + rendu
    def generate(self, sid: int) -> str:
        """Script -> punch-up -> modération -> rendu. Renvoie le statut final."""
        row = self.db.get(sid)
        if row is None or row["status"] == "cancelled":
            return "cancelled"
        topic = self._topic(row)
        self.db.update(sid, status="writing", error=None, error_stage=None)
        log.info("[#%d] écriture : %s (%s)", sid, topic.title, topic.kind)
        try:
            script = self.writer.write(topic, self.db.recent("title", 20), self.db.recent("format", 5))
            self._checkpoint(sid)
            if self.s.punch_up:
                script = self.writer.punch_up(script, topic)
            self.db.update(sid, title=script.title, format=script.format, script_json=script.to_dict())
            verdict = self.writer.moderate(script, topic)
            if not verdict.safe:
                log.warning("[#%d] refusé par la modération : %s", sid, verdict.reasons)
                self.db.update(sid, status="rejected", error=verdict.reasons[:500], error_stage="moderation")
                return "rejected"
            self._checkpoint(sid)
        except Cancelled:
            return "cancelled"
        except Exception as e:
            self._fail(sid, "generate", e)
            return "failed"
        return self._render(sid, script, topic, keep_meta=False)

    def rerender(self, sid: int) -> str:
        """Refait voix + montage à partir du script enregistré (après une correction de texte, par exemple)."""
        row = self.db.get(sid)
        if row is None or not row.get("script_json"):
            return "failed"
        script = Script.from_dict(json.loads(row["script_json"]))
        return self._render(sid, script, self._topic(row), keep_meta=True)

    def _render(self, sid: int, script: Script, topic: Topic, *, keep_meta: bool) -> str:
        s = self.s
        row = self.db.get(sid) or {}
        self.db.update(sid, status="rendering", error=None, error_stage=None)
        work = s.work_dir / f"short_{sid}"
        out = s.videos_dir / f"short_{sid}.mp4"
        try:
            res = render_short(script, s, self.tts_factory(s), self.stock_factory(s), work, out)
            self._checkpoint(sid)
            if keep_meta and row.get("hashtags_json"):
                hashtags = json.loads(row["hashtags_json"])
            else:
                hashtags = final_hashtags(script, topic, s)
            caption = build_caption(script, hashtags, res.credits, s)
            self.db.update(
                sid,
                status="rendered",
                video_path=str(out),
                thumb_path=str(res.thumb) if res.thumb else None,
                duration=res.duration,
                caption=caption,
                hashtags_json=hashtags,
                details_json={"credits": res.credits},
            )
            log.info("[#%d] prêt (%.1fs)", sid, res.duration)
            return "rendered"
        except Cancelled:
            out.unlink(missing_ok=True)
            return "cancelled"
        except Exception as e:
            self._fail(sid, "render", e)
            return "failed"
        finally:
            if not self.keep_work:
                shutil.rmtree(work, ignore_errors=True)

    # ------------------------------------------------------------------ 2. publication
    def publish(self, sid: int, platforms: tuple[str, ...] | None = None) -> str:
        row = self.db.get(sid)
        if row is None:
            return "failed"
        s = self.s
        path = Path(row.get("video_path") or "")
        if not path.is_file():
            self.db.update(sid, status="failed", error="Fichier vidéo introuvable : refais le rendu.", error_stage="render")
            return "failed"
        plats = tuple(platforms or (json.loads(row["platforms_json"]) if row.get("platforms_json") else s.platforms))
        self.db.update(sid, status="publishing", error=None, error_stage=None, platforms_json=list(plats))
        try:
            result = self.publisher_factory(s).publish(
                PublishRequest(path, row["title"] or "Short", row.get("caption") or "", plats, ai_generated=s.ai_label)
            )
        except Exception as e:
            self._fail(sid, "publish", e)
            return "failed"
        if result.ok:
            details = json.loads(row["details_json"]) if row.get("details_json") else {}
            details.update(result.details)
            dry = bool(result.details.get("dry_run"))
            self.db.update(
                sid,
                status="dry_run" if dry else "published",
                post_id=result.post_id,
                published_at=datetime.now(timezone.utc).isoformat(),
                details_json=details,
                scheduled_at=None,
            )
            log.info("[#%d] %s : %s", sid, "simulé" if dry else "publié", row["title"])
            return "dry_run" if dry else "published"
        self.db.update(sid, status="failed", error=result.error[:500], error_stage="publish")
        log.error("[#%d] publication échouée : %s", sid, result.error)
        return "failed"
