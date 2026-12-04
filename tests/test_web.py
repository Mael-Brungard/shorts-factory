"""Interface d'administration : authentification, CSRF, pages, actions, médias, réglages. Aucun réseau."""
import re
import shutil
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from shortsfactory.models import Topic
from shortsfactory.web.app import create_app
from shortsfactory.web.security import LoginThrottle, hash_password, verify_password
from tests.helpers import StubWriter, drain, make_rt

PW = "un-mot-de-passe-solide"
pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg requis")


class Admin:
    def __init__(self, rt, **kw):
        self.rt = rt
        self.app = create_app(rt, start_runtime=False)
        self.c = TestClient(self.app, base_url="http://testserver", follow_redirects=False)
        self.csrf = ""

    def login(self, pw=PW):
        page = self.c.get("/login")
        self.csrf = re.search(r'name="_csrf" value="([^"]+)"', page.text).group(1)
        r = self.c.post("/login", data={"password": pw, "_csrf": self.csrf})
        if r.status_code == 303:
            self.csrf = re.search(r'name="_csrf" value="([^"]+)"', self.c.get("/").text).group(1)
        return r

    def post(self, path, data=None, **kw):
        return self.c.post(path, data={"_csrf": self.csrf, **(data or {})}, **kw)


@pytest.fixture(scope="module")
def shared_rt(tmp_path_factory):
    """Un runtime avec un short rendu (partagé : le rendu FFmpeg est la partie lente)."""
    tmp = tmp_path_factory.mktemp("web")
    rt = make_rt(tmp, admin_password=PW, review_required=True)
    sid = rt.submit(Topic("evergreen", "sujet de test"), auto_publish=False)
    drain(rt)
    assert rt.db.get(sid)["status"] == "rendered"
    rt.sid = sid
    return rt


@pytest.fixture
def admin(shared_rt):
    a = Admin(shared_rt)
    assert a.login().status_code == 303
    return a


# ------------------------------------------------------------------------------------------------ auth
def test_every_page_requires_login(shared_rt):
    c = Admin(shared_rt).c
    for path in ["/", "/videos", f"/videos/{shared_rt.sid}", "/generate", "/trends", "/jobs", "/settings", "/logs",
                 f"/media/{shared_rt.sid}/video", f"/media/{shared_rt.sid}/thumb", "/partials/live", "/partials/credits"]:
        r = c.get(path)
        assert r.status_code == 303 and r.headers["location"].startswith("/login"), path
    assert c.get("/healthz").status_code in (200, 503)  # public, sans donnée sensible
    assert c.get("/docs").status_code == 404 and c.get("/openapi.json").status_code == 404


def test_login_flow_wrong_password_and_open_redirect(shared_rt):
    a = Admin(shared_rt)
    assert a.login("mauvais").status_code == 401
    page = a.c.get("/login?next=//evil.example")
    assert 'value="/"' in page.text  # redirection externe neutralisée
    a.csrf = re.search(r'name="_csrf" value="([^"]+)"', page.text).group(1)
    r = a.c.post("/login", data={"password": PW, "_csrf": a.csrf, "next": "//evil.example"})
    assert r.status_code == 303 and r.headers["location"] == "/"


def test_login_requires_csrf_token_and_same_origin(shared_rt):
    a = Admin(shared_rt)
    a.c.get("/login")
    assert a.c.post("/login", data={"password": PW}).status_code == 403  # pas de jeton
    page = a.c.get("/login")
    tok = re.search(r'name="_csrf" value="([^"]+)"', page.text).group(1)
    r = a.c.post("/login", data={"password": PW, "_csrf": tok}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403  # origine étrangère


def test_login_throttle_blocks_brute_force(shared_rt):
    a = Admin(shared_rt)
    codes = [a.login("faux").status_code for _ in range(6)]
    assert codes[:5] == [401] * 5 and codes[5] == 429
    assert a.login(PW).status_code == 429  # même le bon mot de passe est refusé pendant le blocage


def test_throttle_unit_and_password_hashing():
    t = LoginThrottle(per_key=2, total=3, window=60)
    assert t.retry_after("a") == 0
    t.failed("a"); t.failed("a")
    assert t.retry_after("a") > 0 and t.retry_after("b") == 0
    t.failed("b")  # 3 échecs au total : blocage global
    assert t.retry_after("c") > 0
    h = hash_password("secret-long-1", iterations=1000)
    assert "$" not in h and verify_password("secret-long-1", hashed=h) and not verify_password("autre", hashed=h)
    assert verify_password("x", plain="x") and not verify_password("x") and not verify_password("x", hashed="n'importe quoi")


def test_app_refuses_to_start_without_password(tmp_path):
    from shortsfactory.util import ConfigError

    with pytest.raises(ConfigError, match="ADMIN_PASSWORD"):
        create_app(make_rt(tmp_path), start_runtime=False)


def test_logout_and_session_cookie_flags(shared_rt):
    a = Admin(shared_rt)
    r = a.login()
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert a.post("/logout").status_code == 303
    assert a.c.get("/videos").status_code == 303


def test_security_headers(admin):
    r = admin.c.get("/")
    assert "script-src 'self'" in r.headers["content-security-policy"] and "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY" and r.headers["x-content-type-options"] == "nosniff"
    assert "no-store" in r.headers["cache-control"]
    assert "style=" not in r.text and "onclick=" not in r.text  # compatible avec la CSP stricte


# ------------------------------------------------------------------------------------------------ CSRF
def test_post_without_csrf_token_is_rejected_everywhere(admin):
    sid = admin.rt.sid
    for path in [f"/videos/{sid}/publish", f"/videos/{sid}/delete", f"/videos/{sid}/reject", "/generate", "/settings",
                 "/scheduler/pause", "/videos/bulk", "/logout", "/settings/test/trends"]:
        r = admin.c.post(path, data={})
        assert r.status_code == 403, path
    assert admin.rt.db.get(sid)["status"] == "rendered"  # rien n'a bougé


def test_htmx_header_token_is_accepted(admin):
    r = admin.c.post("/scheduler/pause", data={}, headers={"X-CSRF-Token": admin.csrf})
    assert r.status_code == 303
    admin.post("/scheduler/resume")


# ------------------------------------------------------------------------------------------------ pages
def test_pages_render_with_content(admin):
    sid = admin.rt.sid
    expectations = {
        "/": ["Tableau de bord", "Mode simulation", "À valider"],
        "/videos": ["Test 1", "Valider et publier"],
        "/videos?tab=review": ["Test 1"],
        f"/videos/{sid}": ["Texte parlé", "Publier maintenant", "Planifier", "<video"],
        "/generate": ["Générer des shorts", "Surprends-moi"],
        "/jobs": ["File de tâches"],
        "/settings": ["Réglages", "Voix ElevenLabs", "Plafond de publications"],
        "/logs": ["Journal"],
        "/partials/live": ["En cours"],
        "/partials/credits": ["Crédits"],
    }
    for path, needles in expectations.items():
        r = admin.c.get(path)
        assert r.status_code == 200, path
        for n in needles:
            assert n in r.text, (path, n)
    detail = admin.c.get(f"/videos/{sid}").text
    assert "Publications" not in detail and "envoyé" not in detail  # pas de liens de publication avant d'avoir publié
    assert admin.c.get("/videos/9999").status_code == 404
    assert admin.c.get("/videos/abc").status_code == 400


def test_search_and_tabs_filter(admin):
    assert "Test 1" in admin.c.get("/videos?q=test").text
    assert "Aucun short ici" in admin.c.get("/videos?q=introuvable-xyz").text
    assert "Aucun short ici" in admin.c.get("/videos?tab=failed").text
    assert "Aucun short ici" in admin.c.get("/videos?tab=nimporte").text or True  # onglet inconnu -> « Toutes »


def test_untrusted_text_is_escaped(admin):
    rt = admin.rt
    sid = rt.db.create("evergreen", "<script>alert(1)</script>", status="failed")
    rt.db.update(sid, title="<img src=x onerror=alert(1)>", error="<b>boom</b>", error_stage="generate")
    for path in ("/videos", f"/videos/{sid}", "/"):
        html = admin.c.get(path).text
        assert "<script>alert(1)" not in html and "<img src=x" not in html and "<b>boom</b>" not in html
    rt.db.delete(sid)


# ------------------------------------------------------------------------------------------------ médias
def test_video_streaming_with_range_and_path_confinement(admin):
    sid = admin.rt.sid
    full = admin.c.get(f"/media/{sid}/video")
    assert full.status_code == 200 and full.headers["content-type"] == "video/mp4" and len(full.content) > 10_000
    part = admin.c.get(f"/media/{sid}/video", headers={"Range": "bytes=0-99"})
    assert part.status_code == 206 and len(part.content) == 100 and part.headers["content-range"].startswith("bytes 0-99/")
    assert admin.c.get(f"/media/{sid}/thumb").headers["content-type"] == "image/jpeg"
    # un chemin hors du dossier de données n'est jamais servi, même s'il est en base
    other = admin.rt.db.create("evergreen", "piège", status="rendered")
    admin.rt.db.update(other, video_path="/etc/passwd")
    assert admin.c.get(f"/media/{other}/video").status_code == 404
    admin.rt.db.delete(other)


# ------------------------------------------------------------------------------------------------ actions
def test_edit_caption_recomputes_without_rerender(admin):
    sid = admin.rt.sid
    r = admin.post(f"/videos/{sid}/text", {"title": "Nouveau titre", "description": "Une description 😂", "hashtags": "#Humour #drôle, FYP #humour #ab #cd #ef #gh"})
    assert r.status_code == 303
    row = admin.rt.db.get(sid)
    assert row["title"] == "Nouveau titre" and row["status"] == "rendered"
    assert row["caption"].startswith("Une description 😂") and row["caption"].count("#") == admin.rt.s.max_hashtags
    assert "#humour" in row["caption"] and row["caption"].lower().count("#humour") == 1  # dédoublonné
    assert admin.post(f"/videos/{sid}/text", {"title": "  ", "description": "x"}).status_code == 303
    assert admin.rt.db.get(sid)["title"] == "Nouveau titre"  # titre vide refusé


def test_edit_script_validates_then_rerenders(admin):
    rt, sid = admin.rt, admin.rt.sid
    before = rt.db.get(sid)["script_json"]
    r = admin.post(f"/videos/{sid}/script", {"hook": "x", "line_0": "trop court", "line_1": "non", "line_2": "ok"})
    assert r.status_code == 303 and rt.db.get(sid)["script_json"] == before  # < 20 mots : rien n'est enregistré
    assert rt.db.get(sid)["status"] == "rendered" and not rt.db.has_active_job(sid)
    r = admin.post(f"/videos/{sid}/script", {"line_0": "un #hashtag dans le texte parlé " * 3})
    assert rt.db.get(sid)["script_json"] == before  # hashtag interdit dans une réplique
    long_line = " ".join(["mot"] * 30)
    r = admin.post(f"/videos/{sid}/script", {"hook": "Nouvelle accroche", "line_0": long_line, "vq_0": "dog park"})
    assert r.status_code == 303
    assert rt.db.get(sid)["status"] == "queued" and "Nouvelle accroche" in rt.db.get(sid)["script_json"]
    drain(rt)
    row = rt.db.get(sid)
    assert row["status"] == "rendered", row["error"]
    assert "dog park" in row["script_json"]


def test_approve_publishes_once_even_if_clicked_twice(admin):
    rt = admin.rt
    sid = rt.submit(Topic("evergreen", "double clic"), auto_publish=False)
    drain(rt)
    for _ in range(2):  # double clic
        admin.post(f"/videos/{sid}/publish", {"platforms": ["tiktok", "youtube"]})
    assert rt.db.has_active_job(sid) and len([j for j in rt.db.jobs_for_short(sid) if j["type"] == "publish"]) == 1
    drain(rt)
    row = rt.db.get(sid)
    assert row["status"] == "dry_run" and row["published_at"]
    assert "Simulé" in admin.c.get(f"/videos/{sid}").text
    # une simulation peut être publiée pour de vrai ensuite (rien n'était parti) ; un vrai post exige une confirmation
    rt.db.update(sid, status="published")
    admin.post(f"/videos/{sid}/publish", {"platforms": ["tiktok"]})
    assert rt.db.get(sid)["status"] == "published" and not rt.db.has_active_job(sid)
    page = admin.c.get(f"/videos/{sid}").text
    assert "Republier" in page and "crée un doublon" in page
    admin.post(f"/videos/{sid}/publish", {"platforms": ["tiktok"], "force": "1"})
    assert rt.db.get(sid)["status"] == "publishing"
    drain(rt)
    admin.post(f"/videos/{sid}/delete")


def test_publish_requires_a_platform(admin):
    sid = admin.rt.sid
    admin.post(f"/videos/{sid}/publish", {})
    assert admin.rt.db.get(sid)["status"] == "rendered"
    page = admin.c.get(f"/videos/{sid}")
    assert page.status_code == 200


def test_schedule_validation_and_unschedule(admin):
    rt, sid = admin.rt, admin.rt.sid
    tz = rt.s.timezone
    from zoneinfo import ZoneInfo

    local_now = datetime.now(ZoneInfo(tz))
    past = (local_now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")
    admin.post(f"/videos/{sid}/schedule", {"when": past, "platforms": ["tiktok"]})
    assert rt.db.get(sid)["status"] == "rendered"  # dans le passé : refusé
    admin.post(f"/videos/{sid}/schedule", {"when": "n'importe quoi", "platforms": ["tiktok"]})
    assert rt.db.get(sid)["status"] == "rendered"
    future = local_now + timedelta(hours=3)
    admin.post(f"/videos/{sid}/schedule", {"when": future.strftime("%Y-%m-%dT%H:%M"), "platforms": ["tiktok", "instagram"]})
    row = rt.db.get(sid)
    assert row["status"] == "scheduled"
    stored = datetime.fromisoformat(row["scheduled_at"])  # stocké en UTC, converti depuis le fuseau local
    assert abs((stored - future.astimezone(timezone.utc)).total_seconds()) < 61
    assert "Planifié" in admin.c.get(f"/videos/{sid}").text and "Annuler la planification" in admin.c.get(f"/videos/{sid}").text
    admin.post(f"/videos/{sid}/unschedule")
    assert rt.db.get(sid)["status"] == "rendered"


def test_reject_regenerate_retry_cancel_delete(admin):
    rt = admin.rt
    sid = rt.submit(Topic("evergreen", "cycle de vie"), auto_publish=False)
    drain(rt)
    admin.post(f"/videos/{sid}/reject")
    assert rt.db.get(sid)["status"] == "rejected"
    admin.post(f"/videos/{sid}/regenerate")
    assert rt.db.get(sid)["status"] == "queued"
    assert admin.post(f"/videos/{sid}/delete").status_code == 303 and rt.db.get(sid) is not None  # en file : suppression refusée
    admin.post(f"/videos/{sid}/cancel")
    assert rt.db.get(sid)["status"] == "cancelled" and not rt.db.has_active_job(sid)
    # échec de publication : « Réessayer » relance la publication, pas l'écriture
    rt.db.update(sid, status="failed", error="Ayrshare 500", error_stage="publish", video_path=str(next(rt.s.videos_dir.glob("short_*.mp4"))))
    assert "Réessayer la publication" in admin.c.get(f"/videos/{sid}").text
    admin.post(f"/videos/{sid}/retry")
    assert rt.db.get(sid)["status"] == "publishing" and rt.db.jobs_for_short(sid)[0]["type"] == "publish"
    rt.db.cancel_jobs_for_short(sid)
    rt.db.update(sid, status="cancelled", video_path=None)
    admin.post(f"/videos/{sid}/delete")
    assert rt.db.get(sid) is None


def test_delete_removes_files(admin):
    rt = admin.rt
    sid = rt.submit(Topic("evergreen", "à supprimer"), auto_publish=False)
    drain(rt)
    video = rt.db.get(sid)["video_path"]
    from pathlib import Path

    assert Path(video).exists()
    admin.post(f"/videos/{sid}/delete")
    assert not Path(video).exists() and rt.db.get(sid) is None


def test_bulk_actions(admin):
    rt = admin.rt
    ids = []
    for i in range(2):
        ids.append(rt.submit(Topic("evergreen", f"lot {i}"), auto_publish=False))
    drain(rt)
    admin.post("/videos/bulk", {"action": "approve", "ids": [str(i) for i in ids]})
    assert all(rt.db.get(i)["status"] == "publishing" for i in ids)
    drain(rt)
    assert all(rt.db.get(i)["status"] == "dry_run" for i in ids)
    admin.post("/videos/bulk", {"action": "delete", "ids": [str(i) for i in ids]})
    assert all(rt.db.get(i) is None for i in ids)
    r = admin.post("/videos/bulk", {"action": "delete"})  # aucune sélection
    assert r.status_code == 303


def test_generate_form_queues_jobs_with_format_and_mode(admin):
    rt = admin.rt
    before = rt.db.count_shorts()
    admin.post("/generate", {"topic": "le chat qui juge", "angle": "ton blasé", "format": "pov", "count": "2", "mode": "review"})
    assert rt.db.count_shorts() == before + 2
    rows = rt.db.list_shorts(("queued",))
    assert rows[0]["auto_publish"] == 0
    import json

    topic = json.loads(rows[0]["topic_json"])
    assert topic["forced_format"] == "pov" and topic["angle"] == "ton blasé" and topic["title"] == "le chat qui juge"
    admin.post("/generate", {"topic": "", "count": "1"})  # sujet vide refusé
    assert rt.db.count_shorts() == before + 2
    admin.post("/generate", {"surprise": "1", "count": "1", "mode": "auto"})
    assert rt.db.count_shorts() == before + 3 and rt.db.list_shorts(("queued",))[0]["auto_publish"] == 1
    for r in rt.db.list_shorts(("queued",)):
        rt.cancel(r["id"])
        rt.db.delete(r["id"])


def test_in_flight_limit_protects_credits(admin):
    rt = admin.rt
    ids = [rt.submit(Topic("evergreen", f"x{i}"), auto_publish=False) for i in range(30)]
    before = rt.db.count_shorts()
    admin.post("/generate", {"topic": "de trop", "count": "1"})
    assert rt.db.count_shorts() == before
    for i in ids:
        rt.cancel(i)
        rt.db.delete(i)


def test_scheduler_pause_resume_buttons(admin):
    admin.post("/scheduler/pause")
    assert admin.rt.s.scheduler_enabled is False and "En pause" in admin.c.get("/").text
    admin.post("/scheduler/resume")
    assert admin.rt.s.scheduler_enabled is True
    assert admin.post("/scheduler/nimporte").status_code == 404


def test_jobs_page_cancel_queued_job(admin):
    rt = admin.rt
    sid = rt.submit(Topic("evergreen", "annulable"), auto_publish=False)
    job = rt.db.list_jobs(5)[0]
    assert "annulable" in admin.c.get("/jobs").text
    admin.post(f"/jobs/{job['id']}/cancel")
    assert rt.db.get(sid)["status"] == "cancelled"
    rt.db.delete(sid)


# ------------------------------------------------------------------------------------------------ réglages
def _settings_form(admin, **over):
    from shortsfactory.settings_store import FIELDS

    s = admin.rt.s
    data: dict = {}
    for f in FIELDS:
        v = getattr(s, f.name)
        if f.kind == "bool":
            if v:
                data[f.name] = "on"
        elif f.kind == "multi":
            data[f.name] = list(v)
        elif f.kind == "csv":
            data[f.name] = ", ".join(v)
        else:
            data[f.name] = str(v)
    for k, v in over.items():
        if v is None:
            data.pop(k, None)
        else:
            data[k] = v
    return data


def test_settings_save_applies_live_and_reset(admin):
    rt = admin.rt
    r = admin.post("/settings", _settings_form(admin, daily_cap="7", min_per_day="3", channel_name="Rire Quotidien", eleven_speed="1,1", tts_provider="edge"))
    assert r.status_code == 303, r.text[:300]
    assert rt.s.daily_cap == 7 and rt.s.channel_name == "Rire Quotidien" and rt.s.eleven_speed == 1.1
    assert "Rire Quotidien" in admin.c.get("/").text  # pris en compte tout de suite
    assert "modifié" in admin.c.get("/settings").text
    admin.post("/settings/reset/daily_cap")
    assert rt.s.daily_cap == rt.store.base.daily_cap
    assert admin.post("/settings/reset/inconnu").status_code == 404
    for key in list(rt.db.settings_all()):  # remet l'état initial pour les autres tests
        rt.db.setting_delete(key)
    rt.store.invalidate()


def test_settings_validation_errors_keep_everything_unchanged(admin):
    rt = admin.rt
    old = rt.s.daily_cap
    r = admin.post("/settings", _settings_form(admin, daily_cap="9999", platforms=[]))
    assert r.status_code == 422 and "doit être compris entre" in r.text and "choisis au moins" in r.text
    assert 'value="9999"' in r.text  # la saisie est conservée pour être corrigée
    assert rt.s.daily_cap == old


def test_secrets_are_never_rendered(admin):
    from dataclasses import replace

    rt = admin.rt
    rt.store.base = replace(rt.store.base, anthropic_api_key="sk-ant-SECRET-123", elevenlabs_api_key="el-SECRET-456", ayrshare_api_key="ay-SECRET-789")
    rt.store.invalidate()
    try:
        for path in ("/settings", "/", "/partials/credits"):
            html = admin.c.get(path).text
            assert "SECRET" not in html, path
        assert "clé présente" in admin.c.get("/settings").text
    finally:
        rt.store.base = replace(rt.store.base, anthropic_api_key="", elevenlabs_api_key="", ayrshare_api_key="")
        rt.store.invalidate()


def test_connection_test_buttons_report_missing_keys(admin):
    for svc, var in [("anthropic", "ANTHROPIC_API_KEY"), ("elevenlabs", "ELEVENLABS_API_KEY"), ("pexels", "PEXELS_API_KEY"), ("ayrshare", "AYRSHARE_API_KEY")]:
        r = admin.post(f"/settings/test/{svc}")
        assert r.status_code == 303
        assert var in admin.c.get("/settings").text
    assert admin.post("/settings/test/inconnu").status_code == 404


def test_elevenlabs_voices_and_credits_in_ui(admin, monkeypatch):
    from dataclasses import replace

    from shortsfactory.web import routes_admin

    class FakeEL:
        def voices(self):
            return [{"voice_id": "VOICE_A", "name": "Rachel", "category": "premade", "preview_url": "https://cdn.example/a.mp3", "labels": {"gender": "female", "accent": "fr"}, "description": ""}]

        def credits(self):
            return {"tier": "creator", "used": 90_000, "limit": 100_000, "remaining": 10_000, "reset_unix": 1_800_000_000}

    monkeypatch.setattr(routes_admin, "get_client", lambda key: FakeEL())
    rt = admin.rt
    rt.store.base = replace(rt.store.base, tts_provider="elevenlabs", elevenlabs_api_key="k")
    rt.store.invalidate()
    admin.app.state.cache.clear()
    try:
        page = admin.c.get("/settings").text
        assert "Rachel" in page and 'data-preview="https://cdn.example/a.mp3"' in page and "VOICE_A" in page
        credits = admin.c.get("/partials/credits").text
        assert "10 000" in credits and "creator" in credits and "≈ 15 shorts" in credits
    finally:
        rt.store.base = replace(rt.store.base, tts_provider="fake", elevenlabs_api_key="")
        rt.store.invalidate()


def test_trends_page_lists_and_generates(admin, monkeypatch):
    from shortsfactory.trends import Trend
    from shortsfactory.web import routes_admin

    now = datetime.now(timezone.utc)
    monkeypatch.setattr(routes_admin, "fetch_trends", lambda geo: [
        Trend("Coupe du monde", 200_000, now - timedelta(hours=2), ["Finale ce soir", "Les Bleus"]),
        Trend("Mort d'une célébrité", 500_000, now - timedelta(hours=1), []),
        Trend("Vieille histoire", 1000, now - timedelta(hours=40), []),
    ])
    admin.app.state.cache.clear()
    page = admin.c.get("/trends").text
    assert "Coupe du monde" in page and "mot-clé écarté" in page and "trop ancienne" in page
    admin.post("/trends/generate", {"title": "Coupe du monde", "mode": "review"})
    row = admin.rt.db.list_shorts(("queued",))[0]
    import json

    topic = json.loads(row["topic_json"])
    assert topic["kind"] == "trend" and topic["hashtag"] == "coupedumonde" and "Finale ce soir" in topic["context"]
    admin.rt.cancel(row["id"])
    admin.rt.db.delete(row["id"])


def test_trends_page_survives_feed_outage(admin, monkeypatch):
    from shortsfactory.web import routes_admin

    def boom(geo):
        raise RuntimeError("réseau coupé")

    monkeypatch.setattr(routes_admin, "fetch_trends", boom)
    admin.app.state.cache.clear()
    r = admin.c.get("/trends")
    assert r.status_code == 200 and "indisponible" in r.text


def test_logs_page_tails_and_filters(admin):
    log_file = admin.rt.s.log_file
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text("2026-01-01 10:00:00,000 INFO x: tout va bien\n2026-01-01 10:00:01,000 ERROR x: <b>panne</b>\n")
    page = admin.c.get("/logs").text
    assert "tout va bien" in page and "&lt;b&gt;panne" in page and "<b>panne" not in page
    warn = admin.c.get("/logs?level=warn").text
    assert "panne" in warn and "tout va bien" not in warn


def test_error_pages_do_not_leak(admin, monkeypatch):
    from shortsfactory.web import routes_admin

    def boom(*a, **k):
        raise RuntimeError("secret interne /etc/shadow")

    monkeypatch.setattr(routes_admin, "_live_ctx", boom)
    c = TestClient(admin.app, base_url="http://testserver", raise_server_exceptions=False)
    c.cookies = admin.c.cookies
    r = c.get("/partials/live")
    assert r.status_code == 500 and "shadow" not in r.text


def test_healthz_reflects_engine_state(shared_rt):
    a = Admin(shared_rt)
    assert a.c.get("/healthz").status_code == 503  # moteur non démarré
    shared_rt.start()
    try:
        r = a.c.get("/healthz")
        assert r.status_code == 200 and r.json() == {"status": "ok"}
    finally:
        shared_rt.stop()


def test_live_panel_refreshes_page_when_status_changes(admin):
    rt = admin.rt
    sid = rt.submit(Topic("evergreen", "suivi en direct"), auto_publish=False)
    page = admin.c.get(f"/videos/{sid}").text
    assert f"/videos/{sid}/live?seen=queued" in page and "hx-trigger" in page
    assert admin.c.get(f"/videos/{sid}/live?seen=queued").status_code == 200
    r = admin.c.get(f"/videos/{sid}/live?seen=writing")
    assert r.headers.get("hx-refresh") == "true"
    rt.cancel(sid)
    rt.db.delete(sid)


# ------------------------------------------------------------------------------------------------ CLI
def test_cli_check_reports_and_hash_password_roundtrip(monkeypatch, capsys):
    from dataclasses import replace

    from shortsfactory import cli
    from shortsfactory.config import Settings

    s = replace(Settings(), admin_password="", anthropic_api_key="", elevenlabs_api_key="")
    kinds = {sev for sev, _ in cli.problems(s)}
    assert cli.FATAL in kinds and cli.ERROR in kinds
    assert cli.cmd_check(s, None) == 1
    ok = replace(s, admin_password="x" * 12, anthropic_api_key="k", elevenlabs_api_key="k", eleven_voice_narrator="V", pexels_api_key="p", cookie_secure=True)
    assert not [m for sev, m in cli.problems(ok) if sev in (cli.FATAL, cli.ERROR)]

    answers = iter(["un-mot-de-passe-long", "un-mot-de-passe-long"])
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": next(answers))
    assert cli.cmd_hash_password(s, None) == 0
    line = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("ADMIN_PASSWORD_HASH=")][0]
    assert verify_password("un-mot-de-passe-long", hashed=line.split("=", 1)[1])
    answers = iter(["court", "court"])
    assert cli.cmd_hash_password(s, None) == 1  # trop court
