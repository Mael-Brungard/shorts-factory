"""Tests de bout en bout du cœur : vrai FFmpeg, voix factice, fonds dégradés, publication simulée. Aucun réseau."""
import json
import shutil
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from shortsfactory import scheduler as sched_mod
from shortsfactory.config import Settings
from shortsfactory.models import Character, Line, Scene, Script, Topic
from shortsfactory.runtime import Runtime
from shortsfactory.trends import Trend
from shortsfactory.tts import FakeTTS
from shortsfactory.util import probe_duration
from shortsfactory.visuals import NullStock
from shortsfactory.writer import Moderation

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg requis")


def tiny_script(title="Test de bout en bout") -> Script:
    return Script(
        title=title, hook_text="Hook", format="pov",
        characters=[Character("Léa", "femme")],
        scenes=[
            Scene("cat kitchen", "🐱", [Line("Léa", "Salut, c'est un test !")]),
            Scene("office", "💻", [Line("Narrateur", "Tout fonctionne."), Line("Léa", "Enfin.")]),
        ],
        description="Desc 😂", hashtags=["test", "humour"],
    )


class StubWriter:
    def __init__(self, safe=True, boom=False):
        self.safe, self.boom = safe, boom
        self.calls = 0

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


def test_auto_flow_renders_then_publishes_immediately(tmp_path):
    rt = make_rt(tmp_path)
    sid = rt.submit(Topic("trend", "coupe du monde", hashtag="coupedumonde"))
    assert rt.db.get(sid)["status"] == "queued"
    assert drain(rt) == 2  # generate puis publish, enchaînés sans intervention
    row = rt.db.get(sid)
    assert row["status"] == "dry_run", row["error"]
    assert row["published_at"] and row["post_id"].startswith("dryrun:")
    video = Path(row["video_path"])
    assert video.exists() and 3 < probe_duration(video) < 59
    assert Path(row["thumb_path"]).exists()
    assert "#coupedumonde" in row["caption"]
    assert not (rt.s.work_dir / f"short_{sid}").exists()  # dossier de travail nettoyé
    assert rt.db.job_counts() == {"done": 2}


def test_review_mode_waits_for_approval_then_publishes_on_demand(tmp_path):
    rt = make_rt(tmp_path, review_required=True)
    sid = rt.submit(Topic("evergreen", "x"))
    drain(rt)
    assert rt.db.get(sid)["status"] == "rendered"  # en attente de validation
    rt.publish_now(sid, ["tiktok"])
    assert rt.db.get(sid)["status"] == "publishing"
    drain(rt)
    row = rt.db.get(sid)
    assert row["status"] == "dry_run" and json.loads(row["platforms_json"]) == ["tiktok"]


def test_per_short_manual_mode_does_not_autopublish(tmp_path):
    rt = make_rt(tmp_path)
    sid = rt.submit(Topic("evergreen", "x"), auto_publish=False)
    drain(rt)
    assert rt.db.get(sid)["status"] == "rendered"


def test_moderation_rejection_is_recorded(tmp_path):
    rt = make_rt(tmp_path, writer=StubWriter(safe=False))
    sid = rt.submit(Topic("evergreen", "x"))
    drain(rt)
    row = rt.db.get(sid)
    assert row["status"] == "rejected" and "limite" in row["error"]
    assert not list(rt.s.outbox_dir.glob("*.mp4"))


def test_failures_never_crash_and_trip_the_breaker(tmp_path):
    rt = make_rt(tmp_path, writer=StubWriter(boom=True), max_consecutive_failures=2)
    ids = [rt.submit(Topic("evergreen", f"x{i}")) for i in range(3)]
    drain(rt)
    for sid in ids:
        row = rt.db.get(sid)
        assert row["status"] == "failed" and row["error_stage"] == "generate" and "API en panne" in row["error"]
    assert rt.s.scheduler_enabled is False
    assert "2 shorts ont échoué" in rt.scheduler.pause_reason()
    rt.scheduler.resume()
    assert rt.s.scheduler_enabled is True and rt.scheduler.pause_reason() == ""


def test_scheduled_publication_goes_out_when_due(tmp_path):
    rt = make_rt(tmp_path, review_required=True)
    a, b = rt.submit(Topic("evergreen", "a")), rt.submit(Topic("evergreen", "b"))
    drain(rt)
    now = datetime.now(timezone.utc)
    rt.schedule(a, now + timedelta(hours=2))
    rt.schedule(b, now - timedelta(minutes=1))
    assert rt.scheduler.publish_due() == 1  # seul « b » est dû
    assert rt.scheduler.publish_due() == 0  # pas de doublon tant que le job est actif
    drain(rt)
    assert rt.db.get(a)["status"] == "scheduled" and rt.db.get(b)["status"] == "dry_run"


def test_cancel_before_start_and_regenerate_and_rerender(tmp_path):
    rt = make_rt(tmp_path, review_required=True)
    cancelled = rt.submit(Topic("evergreen", "c"))
    rt.cancel(cancelled)
    sid = rt.submit(Topic("evergreen", "d"))
    drain(rt)
    assert rt.db.get(cancelled)["status"] == "cancelled" and rt.db.get(sid)["status"] == "rendered"
    # correction d'une réplique puis nouveau rendu
    script = Script.from_dict(json.loads(rt.db.get(sid)["script_json"]))
    script.scenes[0].lines[0].text = "Texte corrigé à la main."
    rt.db.update(sid, script_json=script.to_dict())
    rt.rerender(sid)
    drain(rt)
    assert rt.db.get(sid)["status"] == "rendered"
    # nouveau script pour le même sujet
    first_title = rt.db.get(sid)["title"]
    rt.regenerate(sid)
    drain(rt)
    row = rt.db.get(sid)
    assert row["status"] == "rendered" and row["title"] != first_title


def test_recover_requeues_renders_but_never_replays_publications(tmp_path):
    rt = make_rt(tmp_path)
    gen = rt.submit(Topic("evergreen", "g"))
    pub = rt.db.create("evergreen", "p", status="publishing")
    rt.db.enqueue("publish", pub)
    j1, j2 = rt.db.claim_next(), rt.db.claim_next()  # simule deux jobs « en cours » au moment du crash
    assert {j1["type"], j2["type"]} == {"generate", "publish"}
    rt.recover()
    assert rt.db.get(gen)["status"] == "queued"
    row = rt.db.get(pub)
    assert row["status"] == "failed" and "redémarrage" in row["error"] and row["error_stage"] == "publish"
    assert rt.db.claim_next()["type"] == "generate"  # seul le rendu est relancé


def test_scheduler_cycle_enqueues_fresh_trend_and_counts_inflight_against_cap(tmp_path, monkeypatch):
    rt = make_rt(tmp_path, daily_cap=1, min_per_day=0)
    monkeypatch.setattr(sched_mod, "fetch_trends", lambda geo: [Trend("sujet du jour", 50_000, datetime.now(timezone.utc), ["actu"])])
    now = datetime(2026, 12, 4, 15, 0, tzinfo=ZoneInfo("Europe/Paris"))
    assert rt.scheduler.cycle(now) == 1
    row = rt.db.list_shorts()[0]
    assert row["status"] == "queued" and row["topic"] == "sujet du jour"
    assert rt.scheduler.cycle(now) == 0  # le short en file compte déjà dans le quota du jour
    drain(rt)
    assert rt.db.stats().get("dry_run") == 1
    assert rt.scheduler.cycle(now) == 0  # quota atteint


def test_review_queue_full_stops_auto_generation(tmp_path, monkeypatch):
    rt = make_rt(tmp_path, review_required=True, max_pending_review=1, min_per_day=6)
    monkeypatch.setattr(sched_mod, "fetch_trends", lambda geo: [])
    now = datetime(2026, 12, 4, 20, 0, tzinfo=ZoneInfo("Europe/Paris"))
    assert rt.scheduler.cycle(now) >= 1
    drain(rt)
    assert rt.db.count_shorts(("rendered",)) >= 1
    assert rt.scheduler.cycle(now) == 0
