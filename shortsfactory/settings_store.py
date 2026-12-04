"""Réglages modifiables en direct depuis l'interface admin.

Seuls les champs listés dans FIELDS sont modifiables (jamais les clés d'API ni les secrets : ils restent dans .env).
Chaque valeur enregistrée en base prend le dessus sur l'environnement ; supprimer l'override rétablit la valeur du .env."""
from __future__ import annotations

import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from .config import ALL_PLATFORMS, Settings
from .db import Database


@dataclass(frozen=True)
class Field:
    name: str
    label: str
    kind: str  # int | float | bool | str | text | csv | choice | multi | voice
    group: str
    help: str = ""
    min: float | None = None
    max: float | None = None
    choices: tuple[str, ...] = ()
    transform: str = ""  # lower | hashtag (pour csv)
    maxlen: int = 400


GROUPS = ("Rythme et volume", "Validation et sécurité", "Publication", "Chaîne et contenu", "Voix ElevenLabs", "Rendu et stockage")

FIELDS: tuple[Field, ...] = (
    # --- Rythme et volume
    Field("scheduler_enabled", "Génération automatique active", "bool", GROUPS[0], "Désactivée : plus aucun short n'est créé tout seul (la file manuelle continue)."),
    Field("daily_cap", "Plafond de publications par jour", "int", GROUPS[0], "TikTok via Ayrshare : 15 vidéos par jour maximum.", 1, 50),
    Field("min_per_day", "Rythme minimal visé par jour", "int", GROUPS[0], "Complété par des sujets intemporels s'il n'y a pas assez de tendances.", 0, 50),
    Field("poll_minutes", "Vérifier les tendances toutes les (minutes)", "int", GROUPS[0], "", 2, 180),
    Field("max_per_cycle", "Shorts lancés par vérification (max)", "int", GROUPS[0], "", 1, 6),
    Field("active_start_hour", "Début de la plage active (heure)", "int", GROUPS[0], "Aucun short n'est lancé automatiquement en dehors de cette plage.", 0, 23),
    Field("active_end_hour", "Fin de la plage active (heure)", "int", GROUPS[0], "", 1, 24),
    Field("trend_max_age_hours", "Âge maximal d'une tendance « fraîche » (heures)", "int", GROUPS[0], "", 1, 72),
    # --- Validation et sécurité
    Field("review_required", "Validation manuelle obligatoire", "bool", GROUPS[1], "Chaque short attend ton feu vert dans « À valider » avant d'être publié."),
    Field("auto_publish", "Publier dès que le short est prêt", "bool", GROUPS[1], "Sans effet si la validation manuelle est obligatoire."),
    Field("max_pending_review", "Shorts en attente de validation (max)", "int", GROUPS[1], "En mode validation, la génération automatique s'arrête quand la file atteint ce nombre.", 1, 100),
    Field("max_consecutive_failures", "Pause automatique après N échecs d'affilée", "int", GROUPS[1], "Évite de consommer des crédits en boucle quand un service est en panne.", 1, 20),
    Field("punch_up", "Réécriture « punch-up » par Claude", "bool", GROUPS[1], "Un appel Claude de plus par short, pour une meilleure accroche et une meilleure chute."),
    Field("ai_label", "Étiquette « contenu généré par IA »", "bool", GROUPS[1], "TikTok et Instagram. Non modifiable après publication."),
    Field("credit_stock", "Créditer Pexels dans la légende", "bool", GROUPS[1]),
    # --- Publication
    Field("publisher", "Mode de publication", "choice", GROUPS[2], "« Simulation » ne publie rien : les vidéos sont copiées dans data/outbox.", choices=("dryrun", "ayrshare")),
    Field("platforms", "Réseaux ciblés par défaut", "multi", GROUPS[2], choices=ALL_PLATFORMS),
    # --- Chaîne et contenu
    Field("channel_name", "Nom de la chaîne", "str", GROUPS[3], maxlen=60),
    Field("channel_style", "Style d'humour (consigne donnée à Claude)", "text", GROUPS[3], "Ton, références, ce qui fait rire ta communauté.", maxlen=500),
    Field("base_hashtags", "Hashtags toujours ajoutés", "csv", GROUPS[3], "Séparés par des virgules. Le hashtag de la tendance et ceux de Claude passent avant.", transform="hashtag"),
    Field("max_hashtags", "Nombre de hashtags par post", "int", GROUPS[3], "Instagram n'en accepte que 5.", 1, 10),
    Field("blocked_keywords", "Mots-clés écartés (sujets sensibles)", "csv", GROUPS[3], "Une tendance contenant l'un de ces mots est ignorée.", transform="lower", maxlen=2000),
    Field("geo", "Pays des tendances (code)", "str", GROUPS[3], "FR, BE, CA, US…", maxlen=5),
    # --- Voix ElevenLabs
    Field("tts_provider", "Moteur de voix", "choice", GROUPS[4], "edge = voix gratuite de secours.", choices=("elevenlabs", "edge")),
    Field("elevenlabs_model", "Modèle ElevenLabs", "choice", GROUPS[4], "Flash et Turbo consomment environ deux fois moins de crédits.", choices=("eleven_multilingual_v2", "eleven_flash_v2_5", "eleven_turbo_v2_5")),
    Field("eleven_voice_narrator", "Voix du narrateur", "voice", GROUPS[4]),
    Field("eleven_voice_homme", "Voix « homme »", "voice", GROUPS[4]),
    Field("eleven_voice_femme", "Voix « femme »", "voice", GROUPS[4]),
    Field("eleven_voice_enfant", "Voix « enfant »", "voice", GROUPS[4]),
    Field("eleven_stability", "Stabilité", "float", GROUPS[4], "Bas = plus expressif, haut = plus monotone.", 0, 1),
    Field("eleven_similarity", "Similarité à la voix", "float", GROUPS[4], "", 0, 1),
    Field("eleven_style", "Exagération du style", "float", GROUPS[4], "", 0, 1),
    Field("eleven_speed", "Vitesse", "float", GROUPS[4], "1 = normal.", 0.7, 1.2),
    Field("eleven_min_credits", "Réserve de crédits (caractères)", "int", GROUPS[4], "Sous ce solde, la génération se met en pause et une alerte est envoyée.", 0, 10_000_000),
    # --- Rendu et stockage
    Field("music_volume", "Volume de la musique de fond", "float", GROUPS[5], "0 = aucune musique. Dépose des morceaux dans assets/music.", 0, 0.5),
    Field("caption_uppercase", "Sous-titres en majuscules", "bool", GROUPS[5]),
    Field("keep_days", "Conserver les vidéos traitées (jours)", "int", GROUPS[5], "Les shorts en attente ne sont jamais supprimés.", 1, 90),
)
BY_NAME = {f.name: f for f in FIELDS}
_VOICE_RE = re.compile(r"^[A-Za-z0-9_,\- ]*$")


def coerce(field: Field, raw: Any) -> Any:
    """Convertit la saisie du formulaire en valeur typée, ou lève ValueError avec un message en français."""
    k = field.kind
    if k == "bool":
        if isinstance(raw, bool):
            return raw
        return str(raw).strip().lower() in {"1", "true", "on", "oui", "yes"}
    if k in ("int", "float"):
        try:
            v = int(str(raw).strip()) if k == "int" else float(str(raw).strip().replace(",", "."))
        except ValueError:
            raise ValueError("nombre attendu") from None
        if field.min is not None and v < field.min or field.max is not None and v > field.max:
            raise ValueError(f"doit être compris entre {field.min:g} et {field.max:g}")
        return v
    if k in ("str", "text"):
        v = str(raw).replace("\r", "").strip()
        if k == "str":
            v = v.replace("\n", " ")
        if not v:
            raise ValueError("ne peut pas être vide")
        if len(v) > field.maxlen:
            raise ValueError(f"{field.maxlen} caractères maximum")
        return v
    if k == "voice":
        v = str(raw).strip()
        if not _VOICE_RE.match(v) or len(v) > 200:
            raise ValueError("identifiant de voix invalide")
        return v
    if k == "choice":
        v = str(raw).strip()
        if v not in field.choices:
            raise ValueError("valeur non autorisée")
        return v
    if k == "multi":
        vals = [str(x).strip() for x in (raw if isinstance(raw, (list, tuple)) else str(raw).split(","))]
        vals = [x for x in vals if x]
        if not vals or any(x not in field.choices for x in vals):
            raise ValueError("choisis au moins une valeur valide")
        return tuple(dict.fromkeys(vals))
    if k == "csv":
        items = raw if isinstance(raw, (list, tuple)) else re.split(r"[,\n]", str(raw))
        out: list[str] = []
        for it in items:
            t = str(it).strip()
            if field.transform == "hashtag":
                t = re.sub(r"[^0-9A-Za-zÀ-ÿ_]", "", t.lstrip("#")).lower()
            elif field.transform == "lower":
                t = t.lower()
            if t and t not in out:
                out.append(t)
        if len("".join(out)) > field.maxlen:
            raise ValueError(f"{field.maxlen} caractères maximum")
        return tuple(out)
    raise ValueError("type de réglage inconnu")


class SettingsStore:
    def __init__(self, base: Settings, db: Database):
        self.base, self.db = base, db
        self._lock = threading.RLock()
        self._cache: Settings | None = None

    def current(self) -> Settings:
        with self._lock:
            if self._cache is None:
                values: dict[str, Any] = {}
                for name, raw in self.db.settings_all().items():
                    field = BY_NAME.get(name)
                    if not field:
                        continue
                    try:
                        values[name] = coerce(field, raw)
                    except ValueError:
                        continue  # valeur corrompue : on retombe sur le .env
                self._cache = replace(self.base, **values)
            return self._cache

    def invalidate(self) -> None:
        with self._lock:
            self._cache = None

    def set_value(self, name: str, value: Any) -> None:
        field = BY_NAME[name]
        v = coerce(field, value)
        self._persist(name, v)
        self.invalidate()

    def _persist(self, name: str, value: Any) -> None:
        base_value = getattr(self.base, name)
        if value == base_value:
            self.db.setting_delete(name)  # identique au .env : pas d'override
        else:
            self.db.setting_set(name, list(value) if isinstance(value, tuple) else value)

    def update_from_form(self, form: Mapping[str, Any] | Any) -> dict[str, str]:
        """Valide tout le formulaire ; n'enregistre rien s'il y a une erreur. Renvoie {champ: message}."""
        getlist = getattr(form, "getlist", None)
        parsed: dict[str, Any] = {}
        errors: dict[str, str] = {}
        for field in FIELDS:
            if field.kind == "bool":
                raw: Any = field.name in form
            elif field.kind == "multi":
                raw = getlist(field.name) if getlist else form.get(field.name, [])
            else:
                raw = form.get(field.name)
                if raw is None:
                    continue  # champ absent du formulaire : inchangé
            try:
                parsed[field.name] = coerce(field, raw)
            except ValueError as e:
                errors[field.name] = str(e)
        if "min_per_day" in parsed and "daily_cap" in parsed and parsed["min_per_day"] > parsed["daily_cap"]:
            errors["min_per_day"] = "ne peut pas dépasser le plafond journalier"
        if "active_start_hour" in parsed and "active_end_hour" in parsed and parsed["active_start_hour"] >= parsed["active_end_hour"]:
            errors["active_end_hour"] = "doit être après le début de plage"
        if errors:
            return errors
        for name, value in parsed.items():
            self._persist(name, value)
        self.invalidate()
        return {}
