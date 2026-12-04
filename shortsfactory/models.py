"""Structures de données partagées par tout le pipeline."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field

NARRATOR = "Narrateur"
VOICE_TYPES = ("homme", "femme", "enfant")


@dataclass
class Topic:
    """Sujet d'un short : une tendance du moment ou un thème intemporel."""

    kind: str  # "trend" | "evergreen"
    title: str
    context: str = ""  # titres d'actualité liés, pour que Claude comprenne la tendance
    angle: str = ""  # angle comique proposé lors du tri
    traffic: int = 0
    hashtag: str = ""  # hashtag dérivé de la tendance (sans #)
    forced_format: str = ""  # format imposé depuis l'interface (sinon : rotation automatique)

    @classmethod
    def from_dict(cls, d: dict) -> "Topic":
        known = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        return cls(**known)


@dataclass
class Character:
    name: str
    voice: str = "homme"  # homme | femme | enfant


@dataclass
class Line:
    speaker: str
    text: str


@dataclass
class Scene:
    visual_query: str  # requête EN pour la vidéo d'archive (Pexels)
    emoji: str
    lines: list[Line]


@dataclass
class Script:
    title: str
    hook_text: str
    format: str
    characters: list[Character]
    scenes: list[Scene]
    description: str
    hashtags: list[str] = field(default_factory=list)

    def lines(self) -> list[Line]:
        return [ln for sc in self.scenes for ln in sc.lines]

    def word_count(self) -> int:
        return sum(len(ln.text.split()) for ln in self.lines())

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Script":
        return cls(
            title=d["title"],
            hook_text=d.get("hook_text", ""),
            format=d.get("format", ""),
            characters=[Character(**c) for c in d.get("characters", [])],
            scenes=[
                Scene(
                    visual_query=s["visual_query"],
                    emoji=s.get("emoji", ""),
                    lines=[Line(**ln) for ln in s["lines"]],
                )
                for s in d["scenes"]
            ],
            description=d.get("description", ""),
            hashtags=list(d.get("hashtags", [])),
        )
