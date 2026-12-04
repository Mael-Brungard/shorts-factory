"""Publication : Ayrshare (TikTok + Instagram Reels + YouTube Shorts en un appel) ou simulation locale."""
from __future__ import annotations

import json
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Protocol

import httpx

from .config import Settings
from .models import Script
from .util import ConfigError, log, to_hashtag

AYRSHARE_BASE = "https://api.ayrshare.com/api"
CAPTION_LIMIT = 2200  # TikTok et Instagram


@dataclass
class PublishRequest:
    video_path: Path
    title: str
    caption: str
    platforms: tuple[str, ...]
    ai_generated: bool = True


@dataclass
class PublishResult:
    ok: bool
    post_id: str = ""
    details: dict = field(default_factory=dict)
    error: str = ""


class Publisher(Protocol):
    name: str

    def publish(self, req: PublishRequest) -> PublishResult: ...


def build_caption(script: Script, hashtags: list[str], credits: list[str], settings: Settings) -> str:
    """Légende : accroche + (crédit des images) + hashtags. Les hashtags sont limités à 5 pour Instagram."""
    parts = [script.description.strip()]
    if settings.credit_stock and credits:
        parts.append("Images : Pexels")
    if hashtags:
        parts.append(" ".join(f"#{h}" for h in hashtags))
    return "\n\n".join(p for p in parts if p)[:CAPTION_LIMIT]


class DryRunPublisher:
    """Ne publie rien : copie la vidéo et la légende dans data/outbox pour relecture."""

    name = "dryrun"

    def __init__(self, outbox: Path):
        self.outbox = outbox
        outbox.mkdir(parents=True, exist_ok=True)

    def publish(self, req: PublishRequest) -> PublishResult:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        base = f"{stamp}_{to_hashtag(req.title)[:40] or 'short'}"
        dest = self.outbox / f"{base}.mp4"
        shutil.copy2(req.video_path, dest)
        meta = {"title": req.title, "caption": req.caption, "platforms": list(req.platforms)}
        (self.outbox / f"{base}.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        log.info("[dry-run] short prêt dans %s", dest)
        return PublishResult(ok=True, post_id=f"dryrun:{base}", details={"dry_run": True, "file": str(dest)})


class AyrsharePublisher:
    """https://www.ayrshare.com — un seul appel publie sur les réseaux liés à ton compte Ayrshare."""

    name = "ayrshare"

    def __init__(self, api_key: str, *, ai_label: bool = True, timeout: float = 120.0):
        if not api_key:
            raise ConfigError("AYRSHARE_API_KEY manquante (à renseigner dans le fichier .env, ou passe en mode Simulation)")
        self.headers = {"Authorization": f"Bearer {api_key}"}
        self.ai_label = ai_label
        self.timeout = timeout

    # -- envoi du fichier vidéo (URL présignée : fonctionne pour toutes les tailles) --------------
    def upload(self, path: Path) -> str:
        last: Exception | None = None
        for attempt in range(3):
            try:
                r = httpx.get(
                    f"{AYRSHARE_BASE}/media/uploadUrl",
                    params={"fileName": path.name, "contentType": "mp4"},
                    headers=self.headers,
                    timeout=self.timeout,
                )
                r.raise_for_status()
                info = r.json()
                put = httpx.put(
                    info["uploadUrl"],
                    content=path.read_bytes(),
                    headers={"Content-Type": info.get("contentType", "video/mp4")},
                    timeout=300.0,
                )
                put.raise_for_status()
                return info["accessUrl"]
            except (httpx.HTTPError, KeyError, ValueError) as e:
                last = e
                log.warning("upload Ayrshare tentative %d/3 échouée : %s", attempt + 1, e)
                time.sleep(2 * (attempt + 1))
        raise RuntimeError(f"upload Ayrshare impossible : {last}")

    def build_body(self, req: PublishRequest, media_url: str) -> dict:
        body: dict = {
            "post": req.caption,
            "platforms": list(req.platforms),
            "mediaUrls": [media_url],
            "isVideo": True,
        }
        if "youtube" in req.platforms:
            body["youTubeOptions"] = {"title": req.title[:100], "shorts": True, "madeForKids": False}
        if "tiktok" in req.platforms:
            body["tikTokOptions"] = {"isAIGenerated": self.ai_label}
        if "instagram" in req.platforms:
            body["instagramOptions"] = {"shareReelsFeed": True, "isAIGenerated": self.ai_label}
        return body

    def publish(self, req: PublishRequest) -> PublishResult:
        try:
            media_url = self.upload(req.video_path)
        except Exception as e:
            return PublishResult(ok=False, error=str(e))
        body = self.build_body(req, media_url)
        # On ne rejoue JAMAIS un POST /post après une erreur 5xx (risque de doublon) ; seulement sur 429.
        for attempt in range(3):
            try:
                r = httpx.post(f"{AYRSHARE_BASE}/post", json=body, headers=self.headers, timeout=self.timeout)
            except httpx.HTTPError as e:
                return PublishResult(ok=False, error=f"requête /post échouée : {e}")
            if r.status_code == 429 and attempt < 2:
                wait = int(r.headers.get("Retry-After", "30"))
                log.warning("Ayrshare 429, nouvel essai dans %ss", wait)
                time.sleep(min(wait, 120))
                continue
            break
        try:
            data = r.json()
        except ValueError:
            return PublishResult(ok=False, error=f"réponse non JSON ({r.status_code}) : {r.text[:200]}")
        post_ids = data.get("postIds") or []
        errors = data.get("errors") or []
        ok = r.status_code == 200 and data.get("status") in ("success", "scheduled") and not errors
        err = ""
        if not ok:
            err = json.dumps(errors or data, ensure_ascii=False)[:500]
        return PublishResult(ok=ok, post_id=str(data.get("id", "")), details={"postIds": post_ids, "errors": errors}, error=err)


def make_publisher(settings: Settings) -> Publisher:
    if settings.publisher == "ayrshare":
        return AyrsharePublisher(settings.ayrshare_api_key, ai_label=settings.ai_label)
    if settings.publisher == "dryrun":
        return DryRunPublisher(settings.outbox_dir)
    raise ConfigError(f"PUBLISHER inconnu : {settings.publisher}")
