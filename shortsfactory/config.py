"""Configuration : variables d'environnement (voir .env.example).

Les clés d'API et les secrets ne vivent QUE dans l'environnement. Les réglages de rythme, de contenu et de voix
peuvent être modifiés en direct depuis l'interface admin : ils sont enregistrés en base et prennent le dessus
sur les valeurs de l'environnement (voir settings_store.py)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

DEFAULT_BLOCKED = (
    "mort,décès,deces,décédé,meurtre,attentat,terroris,guerre,massacre,viol,suicide,"
    "accident,noyade,incendie,séisme,seisme,tsunami,victime,cancer,overdose,pédophil,"
    "agression,fusillade,otage,disparu,deuil,hommage,obsèques,obseques,genocide,génocide"
)

ALL_PLATFORMS = ("tiktok", "instagram", "youtube")


def _bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    if v is None or v == "":
        return default
    return v.strip().lower() in {"1", "true", "yes", "oui", "on"}


def _int(name: str, default: int) -> int:
    v = os.getenv(name)
    return int(v) if v not in (None, "") else default


def _float(name: str, default: float) -> float:
    v = os.getenv(name)
    return float(v) if v not in (None, "") else default


def _str(name: str, default: str = "") -> str:
    v = os.getenv(name)
    return v if v not in (None, "") else default


def _csv(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    raw = _str(name)
    return tuple(x.strip() for x in raw.split(",") if x.strip()) if raw else default


@dataclass(frozen=True)
class Settings:
    # --- Claude -----------------------------------------------------------
    anthropic_api_key: str = ""
    claude_model: str = "claude-sonnet-5-5"
    punch_up: bool = True  # 2e passe « réécriture pour que ce soit plus drôle »

    # --- Chaîne -----------------------------------------------------------
    language: str = "fr"
    channel_name: str = "Ma Chaîne Humour"
    channel_style: str = (
        "humour d'observation, absurde et second degré, ton complice, "
        "références du quotidien français, jamais méchant"
    )
    geo: str = "FR"
    base_hashtags: tuple[str, ...] = ("humour", "drole", "fyp")
    max_hashtags: int = 5  # Instagram refuse plus de 5 hashtags par post
    blocked_keywords: tuple[str, ...] = tuple(DEFAULT_BLOCKED.split(","))

    # --- Volume & rythme --------------------------------------------------
    scheduler_enabled: bool = True  # false = plus de génération automatique (la file manuelle continue)
    daily_cap: int = 12  # TikTok via Ayrshare plafonne à 15 vidéos/jour
    min_per_day: int = 6  # rythme minimal : complété avec des sujets intemporels
    poll_minutes: int = 10
    max_per_cycle: int = 2
    timezone: str = "Europe/Paris"
    active_start_hour: int = 7
    active_end_hour: int = 23
    trend_max_age_hours: int = 12
    workers: int = 1  # rendus simultanés (chaque rendu utilise plusieurs cœurs)

    # --- Validation & sécurité éditoriale ---------------------------------
    auto_publish: bool = True  # publier dès que le short est prêt
    review_required: bool = False  # true = tout passe par « À valider » avant publication
    max_pending_review: int = 10  # en mode validation : stop de la génération auto au-delà
    max_consecutive_failures: int = 3  # pause automatique du planificateur après N échecs d'affilée
    ai_label: bool = True  # étiquette « contenu généré par IA » TikTok / Instagram
    credit_stock: bool = True

    # --- Voix -------------------------------------------------------------
    tts_provider: str = "elevenlabs"  # elevenlabs | edge | fake
    elevenlabs_api_key: str = ""
    elevenlabs_model: str = "eleven_multilingual_v2"
    eleven_voice_homme: str = ""  # identifiant(s) de voix, séparés par des virgules
    eleven_voice_femme: str = ""
    eleven_voice_enfant: str = ""
    eleven_voice_narrator: str = ""
    eleven_stability: float = 0.45
    eleven_similarity: float = 0.75
    eleven_style: float = 0.25
    eleven_speed: float = 1.05
    eleven_min_credits: int = 3000  # sous ce solde de caractères : pause + alerte
    # moteur gratuit de secours (edge-tts)
    tts_rate: str = "+8%"
    voices: dict[str, tuple[str, ...]] = field(
        default_factory=lambda: {
            "homme": ("fr-FR-HenriNeural", "fr-FR-RemyMultilingualNeural"),
            "femme": ("fr-FR-DeniseNeural", "fr-FR-VivienneMultilingualNeural"),
            "enfant": ("fr-FR-EloiseNeural",),
        }
    )
    narrator_voice: str = "fr-FR-HenriNeural"

    # --- Visuels ----------------------------------------------------------
    pexels_api_key: str = ""
    caption_font: str = "Montserrat"
    caption_uppercase: bool = True
    music_volume: float = 0.10

    # --- Publication ------------------------------------------------------
    publisher: str = "dryrun"  # ayrshare | dryrun
    ayrshare_api_key: str = ""
    platforms: tuple[str, ...] = ALL_PLATFORMS

    # --- Interface admin --------------------------------------------------
    admin_password: str = ""
    admin_password_hash: str = ""  # alternative : sortie de `python -m shortsfactory hash-password`
    secret_key: str = ""
    cookie_secure: bool = False  # true derrière HTTPS (recommandé en production)
    web_host: str = "127.0.0.1"
    web_port: int = 8080
    alert_webhook_url: str = ""  # Discord / Slack / ntfy… : alertes de panne et de pause
    keep_days: int = 7  # durée de conservation des vidéos déjà traitées

    # --- Chemins ----------------------------------------------------------
    data_dir: Path = Path("data")
    assets_dir: Path = Path("assets")

    # -- aides ---------------------------------------------------------------
    def eleven_pool(self, voice_type: str) -> list[str]:
        raw = {"homme": self.eleven_voice_homme, "femme": self.eleven_voice_femme, "enfant": self.eleven_voice_enfant}[voice_type]
        return [v.strip() for v in raw.split(",") if v.strip()]

    @property
    def db_path(self) -> Path:
        return self.data_dir / "shorts.db"

    @property
    def work_dir(self) -> Path:
        return self.data_dir / "work"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    @property
    def outbox_dir(self) -> Path:
        return self.data_dir / "outbox"

    @property
    def videos_dir(self) -> Path:
        return self.data_dir / "videos"

    @property
    def log_file(self) -> Path:
        return self.data_dir / "logs" / "shortsfactory.log"

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.work_dir, self.cache_dir, self.outbox_dir, self.videos_dir, self.log_file.parent):
            d.mkdir(parents=True, exist_ok=True)

    @classmethod
    def from_env(cls, env_file: str | None = None) -> "Settings":
        load_dotenv(env_file or ".env")
        d = cls()  # valeurs par défaut
        voices = dict(d.voices)
        for key, typ in (("VOICE_HOMME", "homme"), ("VOICE_FEMME", "femme"), ("VOICE_ENFANT", "enfant")):
            raw = _str(key)
            if raw:
                voices[typ] = tuple(v.strip() for v in raw.split(",") if v.strip())
        blocked = _str("BLOCKED_KEYWORDS")
        return cls(
            anthropic_api_key=_str("ANTHROPIC_API_KEY"),
            claude_model=_str("CLAUDE_MODEL", d.claude_model),
            punch_up=_bool("PUNCH_UP", d.punch_up),
            language=_str("LANGUAGE", d.language),
            channel_name=_str("CHANNEL_NAME", d.channel_name),
            channel_style=_str("CHANNEL_STYLE", d.channel_style),
            geo=_str("TRENDS_GEO", d.geo),
            base_hashtags=tuple(h.lstrip("#") for h in _csv("BASE_HASHTAGS", d.base_hashtags)),
            max_hashtags=_int("MAX_HASHTAGS", d.max_hashtags),
            blocked_keywords=tuple(k.lower() for k in _csv("BLOCKED_KEYWORDS", d.blocked_keywords)) if blocked else d.blocked_keywords,
            scheduler_enabled=_bool("SCHEDULER_ENABLED", d.scheduler_enabled),
            daily_cap=_int("DAILY_CAP", d.daily_cap),
            min_per_day=_int("MIN_PER_DAY", d.min_per_day),
            poll_minutes=_int("POLL_MINUTES", d.poll_minutes),
            max_per_cycle=_int("MAX_PER_CYCLE", d.max_per_cycle),
            timezone=_str("TIMEZONE", d.timezone),
            active_start_hour=_int("ACTIVE_START_HOUR", d.active_start_hour),
            active_end_hour=_int("ACTIVE_END_HOUR", d.active_end_hour),
            trend_max_age_hours=_int("TREND_MAX_AGE_HOURS", d.trend_max_age_hours),
            workers=_int("WORKERS", d.workers),
            auto_publish=_bool("AUTO_PUBLISH", d.auto_publish),
            review_required=_bool("REVIEW_REQUIRED", d.review_required),
            max_pending_review=_int("MAX_PENDING_REVIEW", d.max_pending_review),
            max_consecutive_failures=_int("MAX_CONSECUTIVE_FAILURES", d.max_consecutive_failures),
            ai_label=_bool("AI_LABEL", d.ai_label),
            credit_stock=_bool("CREDIT_STOCK", d.credit_stock),
            tts_provider=_str("TTS_PROVIDER", d.tts_provider),
            elevenlabs_api_key=_str("ELEVENLABS_API_KEY"),
            elevenlabs_model=_str("ELEVENLABS_MODEL", d.elevenlabs_model),
            eleven_voice_homme=_str("ELEVENLABS_VOICE_HOMME"),
            eleven_voice_femme=_str("ELEVENLABS_VOICE_FEMME"),
            eleven_voice_enfant=_str("ELEVENLABS_VOICE_ENFANT"),
            eleven_voice_narrator=_str("ELEVENLABS_VOICE_NARRATOR"),
            eleven_stability=_float("ELEVENLABS_STABILITY", d.eleven_stability),
            eleven_similarity=_float("ELEVENLABS_SIMILARITY", d.eleven_similarity),
            eleven_style=_float("ELEVENLABS_STYLE", d.eleven_style),
            eleven_speed=_float("ELEVENLABS_SPEED", d.eleven_speed),
            eleven_min_credits=_int("ELEVENLABS_MIN_CREDITS", d.eleven_min_credits),
            tts_rate=_str("TTS_RATE", d.tts_rate),
            voices=voices,
            narrator_voice=_str("NARRATOR_VOICE", d.narrator_voice),
            pexels_api_key=_str("PEXELS_API_KEY"),
            caption_font=_str("CAPTION_FONT", d.caption_font),
            caption_uppercase=_bool("CAPTION_UPPERCASE", d.caption_uppercase),
            music_volume=_float("MUSIC_VOLUME", d.music_volume),
            publisher=_str("PUBLISHER", d.publisher),
            ayrshare_api_key=_str("AYRSHARE_API_KEY"),
            platforms=_csv("PLATFORMS", d.platforms),
            admin_password=_str("ADMIN_PASSWORD"),
            admin_password_hash=_str("ADMIN_PASSWORD_HASH"),
            secret_key=_str("SECRET_KEY"),
            cookie_secure=_bool("COOKIE_SECURE", d.cookie_secure),
            web_host=_str("WEB_HOST", d.web_host),
            web_port=_int("WEB_PORT", d.web_port),
            alert_webhook_url=_str("ALERT_WEBHOOK_URL"),
            keep_days=_int("KEEP_DAYS", d.keep_days),
            data_dir=Path(_str("DATA_DIR", "data")),
            assets_dir=Path(_str("ASSETS_DIR", "assets")),
        )
