"""Écriture des shorts avec Claude : tri des tendances, script, réécriture « punch-up », modération."""
from __future__ import annotations

import json
import random
from collections.abc import Callable
from dataclasses import dataclass

import anthropic

from .config import Settings
from .models import NARRATOR, VOICE_TYPES, Character, Line, Scene, Script, Topic
from .util import dedupe_hashtags, log

FORMATS = {
    "dialogue_absurde": "Deux personnages. Un échange banal qui dérape de plus en plus, chute absurde.",
    "pov": "Format « POV : tu es… » : le narrateur décrit une situation à la deuxième personne, escalade, chute.",
    "tier_list": "Classement drôle (du pire au meilleur ou l'inverse) avec un commentaire coupant par élément.",
    "fausse_pub": "Fausse publicité parodique : promesses exagérées, effets secondaires absurdes lus à toute vitesse.",
    "mini_standup": "Mini stand-up de 30 secondes : une observation, trois variations, une chute.",
    "ce_quil_dit_ce_quil_pense": "Alternance « Ce qu'il dit » / « Ce qu'il pense vraiment » avec un décalage comique.",
    "faux_journal_tv": "Parodie de flash info sérieux sur un événement ridicule, avec un envoyé spécial.",
    "conseil_de_pro": "Faux conseil de pro délivré avec un aplomb total, de plus en plus mauvais.",
    "micro_histoire": "Micro-histoire racontée avec suspense, retournement final inattendu.",
}

SYSTEM_PROMPT = """Tu es le scénariste principal d'une chaîne de shorts humoristiques ({language}) : « {channel} ».
Style de la chaîne : {style}.

Règles d'écriture :
- Un short dure 25 à 45 secondes, soit {min_words} à {max_words} mots parlés au total. Une seule idée, bien exécutée.
- L'accroche (première phrase) doit faire rester le spectateur en moins de 2 secondes. La chute arrive dans les dernières secondes.
- Fin « bouclable » : la dernière réplique doit donner envie de revoir le début.
- Texte écrit pour être DIT à voix haute : phrases courtes, langage parlé, pas d'emoji, pas de hashtag, pas de didascalies, chiffres écrits en lettres quand c'est court.
- Plusieurs scènes (4 à 7). Chaque scène a une requête visuelle en ANGLAIS, concrète et filmable, pour une banque de vidéos libres de droits (ex. « man staring at laptop confused », « cat sitting on kitchen counter »). Jamais de marque, de célébrité ni de personnage de fiction.
- Maximum {max_chars} personnages parlants, plus éventuellement le « {narrator} ». Chaque personnage a un type de voix : homme, femme ou enfant.

Limites strictes (le short est publié automatiquement, sans relecture humaine) :
- Aucune moquerie sur l'origine, la religion, le physique, le handicap, l'orientation, le genre, la maladie.
- Aucune blague sur un décès, un drame, une catastrophe, des victimes, un crime réel.
- Pas de politique partisane, pas d'accusation ni de fait inventé sur une personne réelle nommée. Si le sujet est une personnalité, fais rire de la SITUATION ou de la réaction des gens, pas de la vie privée de la personne.
- Pas de personnage, de slogan, de réplique ou de chanson protégés. Contenu original uniquement.
- Humour jamais haineux ni humiliant : on rit avec le public, pas contre quelqu'un."""

# --------------------------------------------------------------------------
# Schémas d'outils (sortie structurée garantie)
# --------------------------------------------------------------------------
SUBMIT_SHORT_TOOL = {
    "name": "submit_short",
    "description": "Soumet le script complet du short.",
    "input_schema": {
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "Titre accrocheur, 80 caractères max, sans hashtag."},
            "hook_text": {"type": "string", "description": "Texte affiché en haut de l'écran pendant 3 s, 40 caractères max."},
            "format": {"type": "string"},
            "characters": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "voice": {"type": "string", "enum": list(VOICE_TYPES)},
                    },
                    "required": ["name", "voice"],
                },
            },
            "scenes": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "visual_query": {"type": "string", "description": "Requête anglaise pour banque de vidéos."},
                        "emoji": {"type": "string", "description": "Un seul emoji qui illustre la scène."},
                        "lines": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {"speaker": {"type": "string"}, "text": {"type": "string"}},
                                "required": ["speaker", "text"],
                            },
                        },
                    },
                    "required": ["visual_query", "emoji", "lines"],
                },
            },
            "description": {
                "type": "string",
                "description": "Légende/bio du post : une accroche en 1 à 2 phrases avec un emoji et une question qui pousse au commentaire. Sans hashtag.",
            },
            "hashtags": {
                "type": "array",
                "items": {"type": "string"},
                "description": "5 à 8 hashtags pertinents et actuels, sans # : mélange du sujet du moment, du thème de la blague et de hashtags de découverte.",
            },
        },
        "required": ["title", "hook_text", "format", "characters", "scenes", "description", "hashtags"],
    },
}

TRIAGE_TOOL = {
    "name": "submit_triage",
    "description": "Rend le verdict sur chaque tendance.",
    "input_schema": {
        "type": "object",
        "properties": {
            "verdicts": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "index": {"type": "integer"},
                        "usable": {"type": "boolean"},
                        "angle": {"type": "string", "description": "Angle comique en une phrase si utilisable."},
                    },
                    "required": ["index", "usable"],
                },
            }
        },
        "required": ["verdicts"],
    },
}

MODERATION_TOOL = {
    "name": "submit_verdict",
    "description": "Verdict de modération.",
    "input_schema": {
        "type": "object",
        "properties": {
            "safe": {"type": "boolean"},
            "reasons": {"type": "string"},
        },
        "required": ["safe", "reasons"],
    },
}


class ScriptError(ValueError):
    """Le script renvoyé par le modèle ne respecte pas les contraintes."""


@dataclass
class Moderation:
    safe: bool
    reasons: str


# --------------------------------------------------------------------------
# Validation (pure, testable sans réseau)
# --------------------------------------------------------------------------
MIN_WORDS, MAX_WORDS, MAX_CHARS = 55, 125, 3


def validate_script(data: dict, settings: Settings) -> Script:
    problems: list[str] = []
    try:
        script = Script.from_dict(data)
    except (KeyError, TypeError) as e:
        raise ScriptError(f"structure invalide : {e!r}") from e

    names = {c.name for c in script.characters}
    if len(script.characters) > MAX_CHARS:
        problems.append(f"{len(script.characters)} personnages (max {MAX_CHARS})")
    for c in script.characters:
        if c.voice not in VOICE_TYPES:
            problems.append(f"voix inconnue « {c.voice} » pour {c.name}")
    if not 3 <= len(script.scenes) <= 8:
        problems.append(f"{len(script.scenes)} scènes (attendu 3 à 8)")
    for i, sc in enumerate(script.scenes):
        if not sc.lines:
            problems.append(f"scène {i + 1} sans réplique")
        if not sc.visual_query.strip():
            problems.append(f"scène {i + 1} sans requête visuelle")
        for ln in sc.lines:
            if ln.speaker != NARRATOR and ln.speaker not in names:
                problems.append(f"réplique d'un personnage inconnu « {ln.speaker} »")
            if not ln.text.strip():
                problems.append("réplique vide")
            if "#" in ln.text:
                problems.append("hashtag dans une réplique")
    wc = script.word_count()
    if not MIN_WORDS <= wc <= MAX_WORDS:
        problems.append(f"{wc} mots parlés (attendu {MIN_WORDS} à {MAX_WORDS})")
    if not script.title.strip() or len(script.title) > 100:
        problems.append("titre vide ou trop long")
    if problems:
        raise ScriptError("; ".join(problems))
    script.title = script.title.strip()
    script.hook_text = script.hook_text.strip()[:45]
    return script


def final_hashtags(script: Script, topic: Topic, settings: Settings) -> list[str]:
    """Hashtag de la tendance en premier, puis ceux de Claude, puis les hashtags de base."""
    tags = ([topic.hashtag] if topic.hashtag else []) + script.hashtags + list(settings.base_hashtags)
    return dedupe_hashtags(tags, settings.max_hashtags)


# --------------------------------------------------------------------------
# Client
# --------------------------------------------------------------------------
class Writer:
    def __init__(
        self,
        settings: Settings | Callable[[], Settings],
        client: anthropic.Anthropic | None = None,
        rng: random.Random | None = None,
    ):
        """`settings` peut être un callable : les réglages modifiés dans l'interface sont alors pris en compte à chaud."""
        self._provider = settings if callable(settings) else (lambda: settings)
        self._client = client
        self._client_key = ""
        self.rng = rng or random.Random()

    @property
    def s(self) -> Settings:
        return self._provider()

    @property
    def client(self) -> anthropic.Anthropic:
        if self._client is not None:
            return self._client
        key = self.s.anthropic_api_key
        if not key:
            raise ScriptError("ANTHROPIC_API_KEY manquante (à renseigner dans le fichier .env)")
        if not getattr(self, "_auto_client", None) or self._client_key != key:
            self._auto_client = anthropic.Anthropic(api_key=key)
            self._client_key = key
        return self._auto_client

    # -- utilitaires -------------------------------------------------------
    def _system(self) -> str:
        return SYSTEM_PROMPT.format(
            language=self.s.language,
            channel=self.s.channel_name,
            style=self.s.channel_style,
            min_words=MIN_WORDS,
            max_words=MAX_WORDS,
            max_chars=MAX_CHARS,
            narrator=NARRATOR,
        )

    def _call_tool(self, tool: dict, user: str, *, system: str | None = None, max_tokens: int = 3000) -> dict:
        resp = self.client.messages.create(
            model=self.s.claude_model,
            max_tokens=max_tokens,
            system=system or self._system(),
            messages=[{"role": "user", "content": user}],
            tools=[tool],
            tool_choice={"type": "tool", "name": tool["name"]},
        )
        for block in resp.content:
            if block.type == "tool_use" and block.name == tool["name"]:
                return dict(block.input)
        raise ScriptError("le modèle n'a pas renvoyé de sortie structurée")

    # -- 1. tri des tendances ---------------------------------------------
    def triage(self, topics: list[Topic]) -> list[Topic]:
        """Garde les tendances dont on peut faire une blague saine, avec un angle comique."""
        if not topics:
            return []
        listing = "\n".join(
            f"{i}. {t.title} (≈{t.traffic} recherches) — contexte : {t.context or 'aucun'}"
            for i, t in enumerate(topics)
        )
        user = (
            "Voici des recherches tendance du moment. Pour chacune, dis si on peut en tirer un short drôle, "
            "bienveillant et sans risque (rien de tragique, de judiciaire, de politique partisane, "
            "d'accusation sur une personne). Si oui, propose un angle comique centré sur la situation ou "
            "la réaction du public, pas sur une personne.\n\n" + listing
        )
        data = self._call_tool(TRIAGE_TOOL, user, max_tokens=1500)
        kept: list[Topic] = []
        for v in data.get("verdicts", []):
            idx = v.get("index")
            if isinstance(idx, int) and 0 <= idx < len(topics) and v.get("usable") and v.get("angle"):
                t = topics[idx]
                t.angle = str(v["angle"]).strip()
                kept.append(t)
        return kept

    # -- 2. écriture -------------------------------------------------------
    def write(self, topic: Topic, avoid_titles: list[str], recent_formats: list[str]) -> Script:
        if topic.forced_format in FORMATS:
            fmt = topic.forced_format
        else:
            candidates = [f for f in FORMATS if f not in recent_formats[:3]] or list(FORMATS)
            fmt = self.rng.choice(candidates)
        user = self._brief(topic, fmt, avoid_titles)
        last_error = ""
        for attempt in range(3):
            prompt = user if not last_error else (
                f"{user}\n\nTa tentative précédente a été refusée pour : {last_error}. Corrige ces points."
            )
            data = self._call_tool(SUBMIT_SHORT_TOOL, prompt)
            data["format"] = fmt
            try:
                return validate_script(data, self.s)
            except ScriptError as e:
                last_error = str(e)
                log.warning("script refusé (tentative %d) : %s", attempt + 1, last_error)
        raise ScriptError(f"script invalide après 3 tentatives : {last_error}")

    def _brief(self, topic: Topic, fmt: str, avoid_titles: list[str]) -> str:
        parts = [f"Écris un short au format « {fmt} » : {FORMATS[fmt]}"]
        if topic.kind == "trend":
            parts.append(
                f"Sujet tendance en ce moment : « {topic.title} ». Contexte : {topic.context or 'non précisé'}. "
                f"Angle suggéré : {topic.angle or 'libre, centré sur la situation'}. "
                "Le short doit être compris par quelqu'un qui n'a pas suivi l'actualité : explique le sujet en une "
                "demi-phrase, puis fais rire. Place le mot-clé de la tendance dans les hashtags."
            )
        else:
            parts.append(f"Thème : {topic.title}. Observation du quotidien dans laquelle tout le monde se reconnaît.")
            if topic.angle:
                parts.append(f"Consigne du responsable de la chaîne (à respecter) : {topic.angle}")
        if avoid_titles:
            parts.append("Ne répète pas ces shorts récents : " + " / ".join(avoid_titles[:15]))
        return "\n\n".join(parts)

    # -- 3. réécriture ----------------------------------------------------
    def punch_up(self, script: Script, topic: Topic) -> Script:
        """Relit le script comme un directeur d'écriture et le réécrit pour renforcer la chute."""
        user = (
            "Voici un script de short. Relis-le comme un directeur d'écriture exigeant : l'accroche est-elle "
            "irrésistible ? chaque réplique mérite-t-elle sa place ? la chute est-elle surprenante et bouclable ? "
            "Coupe le gras, renforce les ruptures de ton, garde le même sujet, le même nombre de personnages "
            "maximum et les mêmes limites de sécurité. Renvoie la version améliorée complète.\n\n"
            f"Sujet : {topic.title}\nScript actuel (JSON) :\n{json.dumps(script.to_dict(), ensure_ascii=False)}"
        )
        try:
            data = self._call_tool(SUBMIT_SHORT_TOOL, user)
            data["format"] = script.format
            improved = validate_script(data, self.s)
            improved.hashtags = improved.hashtags or script.hashtags
            return improved
        except ScriptError as e:
            log.warning("punch-up ignoré, script d'origine conservé : %s", e)
            return script

    # -- 4. modération ----------------------------------------------------
    def moderate(self, script: Script, topic: Topic) -> Moderation:
        text = "\n".join(f"{ln.speaker}: {ln.text}" for ln in script.lines())
        user = (
            "Tu es modérateur pour une chaîne qui publie sans relecture humaine. Vérifie ce script de short "
            "humoristique : contenu haineux ou discriminant, moquerie sur une victime/un drame/une maladie, "
            "accusation ou fait inventé sur une personne réelle, désinformation, contenu sexuel, incitation à "
            "des actes dangereux, propos politiques partisans, personnage ou réplique protégés. "
            "Réponds safe=false au moindre doute sérieux.\n\n"
            f"Sujet : {topic.title}\nTitre : {script.title}\nDescription : {script.description}\n\nTexte :\n{text}"
        )
        data = self._call_tool(MODERATION_TOOL, user, system="Tu es un modérateur de contenu strict et précis.", max_tokens=600)
        return Moderation(safe=bool(data.get("safe")), reasons=str(data.get("reasons", "")))
