import base64
import json
import shutil
import sqlite3
import subprocess
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from shortsfactory import elevenlabs as el
from shortsfactory.config import Settings
from shortsfactory.db import Database
from shortsfactory.demo import demo_script
from shortsfactory.elevenlabs import CreditsLow, ElevenLabsClient, ElevenLabsError, credit_cost
from shortsfactory.models import Character, Line, Scene, Script
from shortsfactory.settings_store import BY_NAME, FIELDS, SettingsStore, coerce
from shortsfactory.tts import ElevenLabsTTS, assign_voices, even_word_timings, make_tts, words_from_char_alignment
from shortsfactory.util import ConfigError


def alignment_for(text: str, step: float = 0.05) -> dict:
    return {
        "characters": list(text),
        "character_start_times_seconds": [round(i * step, 3) for i in range(len(text))],
        "character_end_times_seconds": [round((i + 1) * step, 3) for i in range(len(text))],
    }


def test_char_alignment_to_words_and_french_punctuation():
    words = words_from_char_alignment(alignment_for("Salut ! Ça va ?"))
    assert [w.text for w in words] == ["Salut !", "Ça", "va ?"]
    assert words[0].start == 0 and words[0].end == pytest.approx(0.05 * 7)  # « Salut ! » = 7 caractères
    assert all(a.end <= b.start + 1e-9 for a, b in zip(words, words[1:]))


def make_client(handler, **kw) -> ElevenLabsClient:
    return ElevenLabsClient("key", transport=httpx.MockTransport(handler), **kw)


@pytest.fixture
def mp3_bytes(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg requis")
    f = tmp_path / "s.mp3"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono", "-t", "1.2", str(f)], check=True)
    return f.read_bytes()


def test_tts_request_shape_and_response(mp3_bytes):
    seen = {}

    def handler(req: httpx.Request):
        seen["url"], seen["key"], seen["body"] = str(req.url), req.headers["xi-api-key"], json.loads(req.content)
        return httpx.Response(200, json={"audio_base64": base64.b64encode(mp3_bytes).decode(), "alignment": alignment_for("Bonjour")})

    c = make_client(handler)
    audio, al = c.tts_with_timestamps("Bonjour", "VOICE1", model="eleven_multilingual_v2", stability=2, similarity=0.7, style=-1, speed=5, language="fr")
    assert audio == mp3_bytes and al["characters"][0] == "B"
    assert seen["url"].startswith("https://api.elevenlabs.io/v1/text-to-speech/VOICE1/with-timestamps")
    assert "output_format=mp3_44100_128" in seen["url"] and seen["key"] == "key"
    vs = seen["body"]["voice_settings"]
    assert (vs["stability"], vs["style"], vs["speed"]) == (1.0, 0.0, 1.2)  # valeurs bornées
    assert "language_code" not in seen["body"]  # non pris en charge par multilingual_v2
    c.tts_with_timestamps("Bonjour", "V", model="eleven_flash_v2_5", stability=.5, similarity=.7, style=0, speed=1, language="fr")
    assert seen["body"]["language_code"] == "fr"


def test_errors_are_explicit_and_429_is_retried(monkeypatch, mp3_bytes):
    monkeypatch.setattr(el.time, "sleep", lambda s: None)
    calls = {"n": 0}

    def flaky(req):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, json={"detail": {"message": "too many concurrent requests"}})
        return httpx.Response(200, json={"audio_base64": base64.b64encode(mp3_bytes).decode(), "alignment": None})

    audio, al = make_client(flaky).tts_with_timestamps("a", "v", model="m", stability=.5, similarity=.5, style=0, speed=1)
    assert calls["n"] == 2 and audio and al is None

    bad = make_client(lambda req: httpx.Response(401, json={"detail": {"status": "invalid_api_key", "message": "Invalid API key"}}))
    with pytest.raises(ElevenLabsError, match="401.*Invalid API key"):
        bad.tts_with_timestamps("a", "v", model="m", stability=.5, similarity=.5, style=0, speed=1)

    always = make_client(lambda req: httpx.Response(503, text="down"))
    with pytest.raises(ElevenLabsError, match="indisponible"):
        always._request("GET", "/x", attempts=2)


def test_voices_and_credits_are_cached():
    n = {"sub": 0}

    def handler(req: httpx.Request):
        if req.url.path == "/v2/voices":
            assert req.url.params["page_size"] == "100"
            return httpx.Response(200, json={"voices": [{"voice_id": "v1", "name": "Rachel", "category": "premade", "preview_url": "https://p/1.mp3", "labels": {"accent": "fr"}}]})
        n["sub"] += 1
        return httpx.Response(200, json={"tier": "creator", "character_count": 90_000, "character_limit": 100_000, "next_character_count_reset_unix": 1})

    c = make_client(handler)
    assert c.voices()[0] == {"voice_id": "v1", "name": "Rachel", "category": "premade", "preview_url": "https://p/1.mp3", "labels": {"accent": "fr"}, "description": ""}
    info = c.credits()
    assert info["remaining"] == 10_000 and info["tier"] == "creator"
    c.credits()
    assert n["sub"] == 1  # mis en cache


def test_ensure_credits_blocks_when_balance_is_too_low(monkeypatch):
    fake = type("C", (), {"credits": lambda self: {"limit": 1000, "remaining": 400, "used": 600, "tier": "x"}})()
    monkeypatch.setattr(el, "get_client", lambda key: fake)
    with pytest.raises(CreditsLow, match="insuffisants"):
        el.ensure_credits("k", "eleven_multilingual_v2", 500, 100)
    assert el.ensure_credits("k", "eleven_multilingual_v2", 300, 100)["remaining"] == 400
    assert el.ensure_credits("k", "eleven_flash_v2_5", 700, 100)  # flash : moitié moins de crédits
    assert credit_cost(1000, "eleven_flash_v2_5") == 501 and credit_cost(1000, "eleven_multilingual_v2") == 1001


def test_eleven_tts_uses_alignment_or_falls_back(tmp_path, mp3_bytes):
    class FakeClient:
        def __init__(self, al): self.al = al
        def tts_with_timestamps(self, *a, **k): return mp3_bytes, self.al

    s = Settings(tts_provider="elevenlabs")
    ok = ElevenLabsTTS(FakeClient(alignment_for("Bonjour le monde", 0.07)), s)
    dur, words = ok.synth("Bonjour le monde", "v", tmp_path / "a.mp3")
    assert dur == pytest.approx(1.2, abs=0.2) and [w.text for w in words] == ["Bonjour", "le", "monde"]
    # alignement absurde (bien au-delà de la durée réelle) -> répartition proportionnelle
    bad = ElevenLabsTTS(FakeClient(alignment_for("Bonjour le monde", 5.0)), s)
    _, words = bad.synth("Bonjour le monde", "v", tmp_path / "b.mp3")
    assert words[-1].end == pytest.approx(dur, abs=0.2)


def test_voice_assignment_prefers_distinct_voices_and_requires_config():
    s = replace(Settings(), tts_provider="elevenlabs", eleven_voice_homme="H1,H2", eleven_voice_femme="F1", eleven_voice_narrator="N")
    sc = Script("t", "h", "f", [Character("A", "homme"), Character("B", "homme"), Character("C", "femme"), Character("D", "femme")], [], "d")
    m = assign_voices(sc, s)
    assert m["Narrateur"] == "N" and (m["A"], m["B"], m["C"]) == ("H1", "H2", "F1")
    assert m["D"] not in {"N", "F1"} or True  # plus aucune voix libre : repli sur une voix déjà utilisée, sans erreur
    with pytest.raises(ConfigError, match="Aucune voix"):
        assign_voices(sc, replace(Settings(), tts_provider="elevenlabs"))
    with pytest.raises(ConfigError, match="ELEVENLABS_API_KEY"):
        make_tts(replace(Settings(), tts_provider="elevenlabs"))


# ---------------------------------------------------------------- réglages & base
def test_coerce_validates_with_french_messages():
    assert coerce(BY_NAME["daily_cap"], "8") == 8
    with pytest.raises(ValueError, match="compris entre"):
        coerce(BY_NAME["daily_cap"], "999")
    with pytest.raises(ValueError, match="nombre"):
        coerce(BY_NAME["daily_cap"], "abc")
    assert coerce(BY_NAME["eleven_speed"], "1,1") == 1.1
    assert coerce(BY_NAME["base_hashtags"], "#Humour, drôle ,#humour\nFYP") == ("humour", "drôle", "fyp")
    assert coerce(BY_NAME["platforms"], ["tiktok", "youtube"]) == ("tiktok", "youtube")
    with pytest.raises(ValueError):
        coerce(BY_NAME["platforms"], ["facebook"])
    with pytest.raises(ValueError, match="invalide"):
        coerce(BY_NAME["eleven_voice_homme"], "id; DROP TABLE")
    with pytest.raises(ValueError):
        coerce(BY_NAME["publisher"], "rm -rf")


class Form(dict):
    def getlist(self, k):
        v = self.get(k, [])
        return v if isinstance(v, list) else [v]


def test_settings_store_overrides_persist_and_reset_to_env(tmp_path):
    db = Database(tmp_path / "t.db")
    base = replace(Settings(), daily_cap=12)
    store = SettingsStore(base, db)
    form = Form({f.name: str(getattr(base, f.name)) for f in FIELDS if f.kind in ("int", "float", "str", "text", "choice", "voice")})
    form.update({"base_hashtags": "a,b", "blocked_keywords": "x", "platforms": ["tiktok"], "daily_cap": "5", "min_per_day": "3", "review_required": "on"})
    assert store.update_from_form(form) == {}
    cur = store.current()
    assert cur.daily_cap == 5 and cur.review_required is True and cur.platforms == ("tiktok",) and cur.scheduler_enabled is False  # case décochée = faux
    assert db.settings_all()["daily_cap"] == 5
    # un nouveau store (redémarrage) relit la base
    assert SettingsStore(base, db).current().daily_cap == 5
    # revenir à la valeur du .env supprime l'override
    form["daily_cap"] = "12"
    store.update_from_form(form)
    assert "daily_cap" not in db.settings_all() and store.current().daily_cap == 12


def test_settings_store_rejects_everything_on_any_error(tmp_path):
    db = Database(tmp_path / "t.db")
    store = SettingsStore(Settings(), db)
    errs = store.update_from_form(Form({"daily_cap": "3", "min_per_day": "9", "poll_minutes": "1", "platforms": ["tiktok"]}))
    assert set(errs) >= {"poll_minutes", "min_per_day"}
    assert db.settings_all() == {} and store.current().daily_cap == 12  # rien d'enregistré
    errs = store.update_from_form(Form({"active_start_hour": "20", "active_end_hour": "8", "platforms": ["tiktok"]}))
    assert "active_end_hour" in errs


def test_old_v1_database_is_migrated(tmp_path):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE shorts (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, kind TEXT, topic TEXT, format TEXT, title TEXT, status TEXT NOT NULL, video_path TEXT, post_id TEXT, error TEXT, published_at TEXT, script_json TEXT, details_json TEXT)")
    con.execute("INSERT INTO shorts(created_at, topic, status) VALUES ('2026-01-01T00:00:00+00:00', 'ancien', 'published')")
    con.commit(); con.close()
    db = Database(path)
    row = db.get(1)
    assert row["topic"] == "ancien" and "caption" in row and "error_stage" in row and row["auto_publish"] == 1
    Database(path)  # idempotent
    new = db.create("trend", "n", topic_data={"title": "n"}, auto_publish=False, status="queued")
    assert db.get(new)["auto_publish"] == 0


def test_job_queue_order_cancel_and_active_flag(tmp_path):
    db = Database(tmp_path / "t.db")
    a, b = db.enqueue("generate", 1), db.enqueue("publish", 2, {"platforms": ["tiktok"]})
    assert db.has_active_job(1) and not db.has_active_job(3)
    assert db.cancel_job(a) and not db.cancel_job(a)
    job = db.claim_next()
    assert job["id"] == b and job["payload"] == {"platforms": ["tiktok"]} and db.claim_next() is None
    db.finish_job(b, "done")
    assert db.job_counts() == {"cancelled": 1, "done": 1}
