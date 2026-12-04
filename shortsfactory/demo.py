"""Script d'exemple : sert à la commande `demo` et aux tests (aucune clé d'API nécessaire)."""
from __future__ import annotations

from .models import Character, Line, Scene, Script


def demo_script() -> Script:
    return Script(
        title="Quand le Wi-Fi lâche pile pendant la réunion",
        hook_text="Le Wi-Fi a choisi son moment",
        format="dialogue_absurde",
        characters=[Character("Julien", "homme"), Character("Sophie", "femme")],
        scenes=[
            Scene("man laptop video call frozen", "😶", [
                Line("Julien", "Oui donc… je disais que… le projet avance très bien."),
                Line("Sophie", "Julien ? Tu es figé depuis trois minutes."),
            ]),
            Scene("office worker staring at router", "📶", [
                Line("Julien", "Non non, c'est volontaire. C'est une pause dramatique."),
                Line("Sophie", "Ton visage est en train de se pixelliser."),
            ]),
            Scene("man waving arms at ceiling", "🤷", [
                Line("Julien", "Je lève les bras, tu captes mieux comme ça ?"),
                Line("Sophie", "Je t'entends comme un robot sous l'eau."),
            ]),
            Scene("woman laughing at desk", "😂", [
                Line("Narrateur", "Et c'est là que le chef a rejoint l'appel."),
                Line("Julien", "Bonjour monsieur, je vous entends très bien, moi."),
            ]),
            Scene("empty meeting room", "🔌", [
                Line("Sophie", "Julien, c'est ta propre télé que tu fixes depuis dix minutes."),
                Line("Julien", "Ah. Donc le Wi-Fi n'a jamais été le problème."),
            ]),
        ],
        description="Le Wi-Fi, ce traître. Et toi, c'est quoi ton pire moment en visio ? 👇",
        hashtags=["visio", "bureau", "humour", "wifi", "teletravail"],
    )
