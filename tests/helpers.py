"""Briques de test partagées : faux scénariste, runtime sans réseau, exécution synchrone de la file."""
from dataclasses import replace

from shortsfactory.config import Settings
from shortsfactory.models import Character, Line, Scene, Script
from shortsfactory.runtime import Runtime
from shortsfactory.tts import FakeTTS
from shortsfactory.visuals import NullStock
from shortsfactory.writer import Moderation


def tiny_script(title="Test de bout en bout") -> Script:
    return Script(
        title=title, hook_text="Hook", format="pov",
        characters=[Character("Léa", "femme")],
        scenes=[
            Scene("cat kitchen", "🐱", [Line("Léa", "Salut, c'est un test avec assez de mots pour passer la validation manuelle de l'interface.")]),
            Scene("office", "💻", [Line("Narrateur", "Tout fonctionne parfaitement, même quand le texte devient un peu plus long que prévu."), Line("Léa", "Enfin, on peut publier.")]),
        ],
        description="Desc 😂", hashtags=["test", "humour"],
    )


class StubWriter:
    def __init__(self, safe=True, boom=False):
        self.safe, self.boom, self.calls = safe, boom, 0

    def write(self, topic, avoid, fmts):
        self.calls += 1
        if self.boom:
            raise RuntimeError("API en panne")
        return tiny_script(f"Test {self.calls}")

    def punch_up(self, script, topic):
        return script

    def moderate(self, script, topic):
        return Moderation(self.safe, "" if self.safe else "propos limite")

    def triage(self, topics):
        for t in topics:
            t.angle = "angle"
        return topics[:1]


def make_rt(tmp_path, writer=None, **over) -> Runtime:
    base = replace(Settings(), data_dir=tmp_path / "data", assets_dir=tmp_path / "assets", tts_provider="fake",
                   publisher="dryrun", active_start_hour=0, active_end_hour=24, **over)
    return Runtime(base, writer=writer or StubWriter(), tts_factory=lambda s: FakeTTS(), stock_factory=lambda s: NullStock())


def drain(rt: Runtime) -> int:
    """Exécute les jobs en attente de façon synchrone (déterministe, sans threads)."""
    n = 0
    while (job := rt.db.claim_next()) is not None:
        rt.runner.run_job(job)
        n += 1
    return n
