"""Tableau de bord, génération manuelle, tendances, file de jobs, réglages, journal, état de santé."""
from __future__ import annotations

import threading
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from starlette.datastructures import FormData
from starlette.responses import JSONResponse

from ..config import ALL_PLATFORMS
from ..elevenlabs import get_client
from ..models import Topic
from ..scheduler import is_active
from ..settings_store import BY_NAME, FIELDS, GROUPS
from ..trends import fetch_trends, is_blocked, pick_evergreen, topic_from_trend
from ..util import log
from ..writer import FORMATS
from .deps import IN_FLIGHT, flash, guard_post, redirect, render, require_login, rt

router = APIRouter()
AVG_CHARS_PER_SHORT = 650  # ≈ 90 mots parlés : sert aux estimations de crédits
MAX_INFLIGHT = 30

FORMAT_LABELS = {
    "dialogue_absurde": "Dialogue absurde",
    "pov": "POV : tu es…",
    "tier_list": "Tier list",
    "fausse_pub": "Fausse publicité",
    "mini_standup": "Mini stand-up",
    "ce_quil_dit_ce_quil_pense": "Ce qu'il dit / ce qu'il pense",
    "faux_journal_tv": "Faux journal TV",
    "conseil_de_pro": "Conseil de pro",
    "micro_histoire": "Micro-histoire",
}


def _cached(request: Request, key: str, ttl: float, fn):
    cache: dict = request.app.state.cache
    hit = cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    value = fn()
    cache[key] = (time.time(), value)
    return value


def _inflight_count(r) -> int:
    stats = r.db.stats()
    return sum(stats.get(k, 0) for k in IN_FLIGHT)


# ------------------------------------------------------------------------------------------------ santé
@router.get("/healthz")
def healthz(request: Request):
    r = rt(request)
    try:
        r.db.stats()
        db_ok = True
    except Exception:
        db_ok = False
    ok = db_ok and r.runner.alive and r.scheduler.alive
    return JSONResponse({"status": "ok" if ok else "degraded"}, status_code=200 if ok else 503, headers={"Cache-Control": "no-store"})


# ------------------------------------------------------------------------------------------------ tableau de bord
def _live_ctx(request: Request) -> dict:
    r = rt(request)
    return {
        "inflight": r.db.list_shorts(IN_FLIGHT, "", 12),
        "job_counts": r.db.job_counts(),
        "workers": sorted(r.runner.current.values()),
    }


@router.get("/")
def dashboard(request: Request, _=Depends(require_login)):
    r = rt(request)
    s = r.s
    tz = ZoneInfo(s.timezone)
    now_local = datetime.now(tz)
    midnight = now_local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    week_start = (now_local - timedelta(days=6)).replace(hour=0, minute=0, second=0, microsecond=0)
    per_day = Counter(
        datetime.fromisoformat(t).astimezone(tz).date() for t in r.db.published_times(week_start.astimezone(timezone.utc))
    )
    week = [(week_start.date() + timedelta(days=i)) for i in range(7)]
    stats = r.db.stats()
    since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    failed_24h = sum(1 for row in r.db.list_shorts(("failed",), "", 50) if (row.get("updated_at") or "") >= since)
    return render(
        request, "dashboard.html",
        posted_today=r.db.posted_since(midnight), stats=stats, review=r.db.list_shorts(("rendered",), "", 6),
        errors=r.db.recent_errors(5), last_cycle=r.db.kv_get("last_cycle"),
        paused_reason=r.scheduler.pause_reason(), active_now=is_active(now_local, s.active_start_hour, s.active_end_hour),
        next_cycle=r.scheduler.next_cycle_in(), week=[(d, per_day.get(d, 0)) for d in week],
        week_max=max([per_day.get(d, 0) for d in week] + [1]), failed_24h=failed_24h,
        keys={
            "Claude (écriture)": bool(s.anthropic_api_key),
            "ElevenLabs (voix)": bool(s.elevenlabs_api_key) or s.tts_provider != "elevenlabs",
            "Pexels (images)": bool(s.pexels_api_key),
            "Ayrshare (publication)": bool(s.ayrshare_api_key) or s.publisher != "ayrshare",
        },
        **_live_ctx(request),
    )


@router.get("/partials/live")
def partial_live(request: Request, _=Depends(require_login)):
    return render(request, "_live.html", **_live_ctx(request))


@router.get("/partials/credits")
def partial_credits(request: Request, _=Depends(require_login)):
    s = rt(request).s
    ctx: dict[str, Any] = {"provider": s.tts_provider, "avg": AVG_CHARS_PER_SHORT}
    if s.tts_provider == "elevenlabs":
        if not s.elevenlabs_api_key:
            ctx["error"] = "ELEVENLABS_API_KEY manquante dans .env"
        else:
            try:
                info = get_client(s.elevenlabs_api_key).credits()
                ctx["info"] = info
                ctx["shorts_left"] = info["remaining"] // AVG_CHARS_PER_SHORT
                ctx["low"] = info["remaining"] <= s.eleven_min_credits
            except Exception as e:
                ctx["error"] = f"{type(e).__name__}: {e}"[:200]
    return render(request, "_credits.html", **ctx)


# ------------------------------------------------------------------------------------------------ planificateur
@router.post("/scheduler/{action}")
def scheduler_action(action: str, request: Request, form: FormData = Depends(guard_post)):
    r = rt(request)
    if action == "pause":
        r.scheduler.pause("")
        flash(request, "Génération automatique mise en pause (les shorts déjà en file continuent).")
    elif action == "resume":
        r.scheduler.resume()
        flash(request, "Génération automatique reprise.")
    elif action == "run":
        lock: threading.Lock = request.app.state.cycle_lock
        if not lock.acquire(blocking=False):
            flash(request, "Un passage est déjà en cours.", "err")
        else:
            def work():
                try:
                    r.scheduler.cycle()
                except Exception:
                    log.exception("passage manuel du planificateur échoué")
                finally:
                    lock.release()

            threading.Thread(target=work, name="manual-cycle", daemon=True).start()
            flash(request, "Passage lancé : lecture des tendances et mise en file en cours (quelques secondes).")
    else:
        raise HTTPException(404)
    return redirect(request, form, "/")


# ------------------------------------------------------------------------------------------------ génération manuelle
@router.get("/generate")
def generate_form(request: Request, _=Depends(require_login)):
    return render(request, "generate.html", formats=FORMAT_LABELS, avg=AVG_CHARS_PER_SHORT)


@router.post("/generate")
def generate_submit(request: Request, form: FormData = Depends(guard_post)):
    r = rt(request)
    s = r.s
    try:
        count = min(max(int(str(form.get("count", "1"))), 1), 5)
    except ValueError:
        count = 1
    auto = form.get("mode") == "auto"
    if _inflight_count(r) + count > MAX_INFLIGHT:
        flash(request, f"Trop de shorts déjà en cours ({MAX_INFLIGHT} maximum) : attends qu'ils se terminent.", "err")
        return redirect(request, form, "/generate")
    surprise = "surprise" in form
    title = " ".join(str(form.get("topic", "")).split())[:120]
    if not surprise and not title:
        flash(request, "Décris l'idée ou le sujet du short.", "err")
        return redirect(request, form, "/generate")
    angle = str(form.get("angle", "")).replace("\r", "").strip()[:300]
    fmt = str(form.get("format", ""))
    fmt = fmt if fmt in FORMATS else ""
    seen = set(r.db.recent("topic", 60))
    for _ in range(count):
        if surprise:
            topic = pick_evergreen(seen, month=datetime.now(ZoneInfo(s.timezone)).month)
            topic.forced_format = fmt
            seen.add(topic.title)
        else:
            topic = Topic(kind="evergreen", title=title, angle=angle, forced_format=fmt)
        r.submit(topic, auto_publish=auto)
    note = ""
    if auto and (s.review_required or not s.auto_publish):
        note = " Le réglage global impose une validation manuelle : ils attendront ton feu vert dans « À valider »."
    flash(request, f"{count} short(s) mis en file.{note}")
    return redirect(request, form, "/videos?tab=inflight")


# ------------------------------------------------------------------------------------------------ tendances
def _load_trends(request: Request, refresh: bool) -> list:
    s = rt(request).s
    key = f"trends:{s.geo}"
    if refresh:
        request.app.state.cache.pop(key, None)
    return _cached(request, key, 90, lambda: fetch_trends(s.geo))


@router.get("/trends")
def trends_page(request: Request, _=Depends(require_login)):
    r = rt(request)
    s = r.s
    error, rows = "", []
    try:
        trends = _load_trends(request, request.query_params.get("refresh") == "1")
    except Exception as e:
        trends, error = [], f"Flux Google Trends indisponible : {type(e).__name__}: {e}"[:300]
    now = datetime.now(timezone.utc)
    seen_since = now - timedelta(hours=48)
    for i, t in enumerate(sorted(trends, key=lambda x: x.traffic, reverse=True)):
        pub = t.published
        if pub is not None and pub.tzinfo is None:
            pub = pub.replace(tzinfo=timezone.utc)
        age_h = (now - pub).total_seconds() / 3600 if pub else None
        rows.append(
            {
                "idx": i, "trend": t, "age_h": age_h,
                "blocked": is_blocked(" ".join([t.title, *t.news]), s.blocked_keywords),
                "seen": r.db.topic_seen(t.title, seen_since),
                "stale": age_h is not None and age_h > s.trend_max_age_hours,
            }
        )
    request.app.state.trend_index = {i["idx"]: i["trend"] for i in rows}
    return render(request, "trends.html", rows=rows, error=error)


@router.post("/trends/generate")
def trends_generate(request: Request, form: FormData = Depends(guard_post)):
    r = rt(request)
    title = " ".join(str(form.get("title", "")).split())[:120]
    index = getattr(request.app.state, "trend_index", {})
    trend = next((t for t in index.values() if t.title == title), None)
    if not title:
        raise HTTPException(400, "Tendance manquante.")
    if _inflight_count(r) >= MAX_INFLIGHT:
        flash(request, f"Trop de shorts déjà en cours ({MAX_INFLIGHT} maximum).", "err")
        return redirect(request, form, "/trends")
    topic = topic_from_trend(trend) if trend else Topic(kind="trend", title=title)
    auto = form.get("mode") == "auto"
    sid = r.submit(topic, auto_publish=auto)
    flash(request, f"« {title} » mis en file (short #{sid}).")
    return redirect(request, form, "/trends")


# ------------------------------------------------------------------------------------------------ file de jobs
@router.get("/jobs")
def jobs_page(request: Request, _=Depends(require_login)):
    r = rt(request)
    jobs = r.db.list_jobs(80)
    rows = {j["short_id"]: (r.db.get(j["short_id"]) or {}) for j in jobs if j.get("short_id")}
    titles = {sid: row.get("title") or row.get("topic") for sid, row in rows.items()}
    return render(request, "jobs.html", jobs=jobs, titles=titles, counts=r.db.job_counts(), workers=sorted(r.runner.current.values()))


@router.post("/jobs/{job_id}/cancel")
def jobs_cancel(job_id: int, request: Request, form: FormData = Depends(guard_post)):
    r = rt(request)
    job = next((j for j in r.db.list_jobs(200) if j["id"] == job_id), None)
    if job and r.db.cancel_job(job_id):
        if job.get("short_id") and job["type"] in ("generate", "rerender"):
            r.db.transition(job["short_id"], ("queued",), status="cancelled")
        flash(request, "Job annulé.")
    else:
        flash(request, "Ce job n'est plus en attente (déjà démarré ou terminé).", "err")
    return redirect(request, form, "/jobs")


# ------------------------------------------------------------------------------------------------ réglages
def _form_values(form: FormData | None, s) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for f in FIELDS:
        if form is not None:
            if f.kind == "bool":
                out[f.name] = f.name in form
            elif f.kind == "multi":
                out[f.name] = form.getlist(f.name)
            else:
                out[f.name] = form.get(f.name, "")
        else:
            v = getattr(s, f.name)
            out[f.name] = ", ".join(v) if f.kind == "csv" else v
    return out


def _settings_ctx(request: Request, form: FormData | None = None, errors: dict | None = None) -> dict:
    r = rt(request)
    s = r.s
    values = _form_values(form, s)
    overridden = set(r.db.settings_all())
    voices, voices_error = [], ""
    if s.elevenlabs_api_key and s.tts_provider == "elevenlabs":
        try:
            voices = _cached(request, "voices", 600, lambda: get_client(s.elevenlabs_api_key).voices())
        except Exception as e:
            voices_error = f"Liste des voix indisponible : {type(e).__name__}: {e}"[:200]
    groups = [(g, [f for f in FIELDS if f.group == g]) for g in GROUPS]
    return {
        "groups": groups, "values": values, "overridden": overridden, "errors": errors or {}, "voices": voices,
        "voices_error": voices_error, "platforms": ALL_PLATFORMS,
        "secrets": [
            ("anthropic", "Claude", bool(s.anthropic_api_key), "ANTHROPIC_API_KEY"),
            ("elevenlabs", "ElevenLabs", bool(s.elevenlabs_api_key), "ELEVENLABS_API_KEY"),
            ("pexels", "Pexels", bool(s.pexels_api_key), "PEXELS_API_KEY"),
            ("ayrshare", "Ayrshare", bool(s.ayrshare_api_key), "AYRSHARE_API_KEY"),
            ("trends", "Google Trends", True, ""),
        ],
        "alert_hook": bool(s.alert_webhook_url),
    }


@router.get("/settings")
def settings_page(request: Request, _=Depends(require_login)):
    return render(request, "settings.html", **_settings_ctx(request))


@router.post("/settings")
def settings_save(request: Request, form: FormData = Depends(guard_post)):
    r = rt(request)
    errors = r.store.update_from_form(form)
    if errors:
        flash(request, "Rien n'a été enregistré : corrige les champs signalés.", "err")
        return render(request, "settings.html", status_code=422, **_settings_ctx(request, form, errors))
    request.app.state.cache.pop("voices", None)
    flash(request, "Réglages enregistrés : ils s'appliquent immédiatement, sans redémarrage.")
    return redirect(request, form, "/settings")


@router.post("/settings/reset/{name}")
def settings_reset(name: str, request: Request, form: FormData = Depends(guard_post)):
    r = rt(request)
    if name not in BY_NAME:
        raise HTTPException(404)
    r.db.setting_delete(name)
    r.store.invalidate()
    flash(request, f"Valeur du .env rétablie pour « {BY_NAME[name].label} ».")
    return redirect(request, form, "/settings")


def _test_service(r, service: str) -> tuple[bool, str]:
    s = r.s
    if service == "anthropic":
        if not s.anthropic_api_key:
            return False, "ANTHROPIC_API_KEY manquante dans .env."
        r.writer.client.models.list(limit=1)
        return True, f"Clé Claude valide (modèle configuré : {s.claude_model})."
    if service == "elevenlabs":
        if not s.elevenlabs_api_key:
            return False, "ELEVENLABS_API_KEY manquante dans .env."
        client = get_client(s.elevenlabs_api_key)
        client.invalidate_credits()
        info = client.credits()
        return True, f"Clé ElevenLabs valide : offre « {info['tier'] or 'inconnue'} », {info['remaining']:,} caractères restants.".replace(",", " ")
    if service == "pexels":
        if not s.pexels_api_key:
            return False, "PEXELS_API_KEY manquante dans .env (sans elle, des fonds dégradés sont utilisés)."
        resp = httpx.get("https://api.pexels.com/v1/search", params={"query": "city", "per_page": 1}, headers={"Authorization": s.pexels_api_key}, timeout=15)
        return (resp.status_code == 200), ("Clé Pexels valide." if resp.status_code == 200 else f"Pexels a répondu {resp.status_code}.")
    if service == "ayrshare":
        if not s.ayrshare_api_key:
            return False, "AYRSHARE_API_KEY manquante dans .env."
        resp = httpx.get("https://api.ayrshare.com/api/user", headers={"Authorization": f"Bearer {s.ayrshare_api_key}"}, timeout=20)
        if resp.status_code != 200:
            return False, f"Ayrshare a répondu {resp.status_code} : vérifie la clé."
        accounts = resp.json().get("activeSocialAccounts") or []
        return True, "Clé Ayrshare valide. Réseaux reliés : " + (", ".join(map(str, accounts)) if accounts else "aucun pour l'instant (relie-les dans le tableau de bord Ayrshare).")
    if service == "trends":
        n = len(fetch_trends(s.geo))
        return True, f"Google Trends ({s.geo}) : {n} tendances lues."
    raise HTTPException(404)


@router.post("/settings/test/{service}")
def settings_test(service: str, request: Request, form: FormData = Depends(guard_post)):
    try:
        ok, msg = _test_service(rt(request), service)
    except HTTPException:
        raise
    except Exception as e:
        ok, msg = False, f"{type(e).__name__}: {e}"[:250]
    flash(request, msg, "ok" if ok else "err")
    return redirect(request, form, "/settings")


# ------------------------------------------------------------------------------------------------ journal
def _tail(path, max_bytes: int = 120_000) -> list[str]:
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(size - max_bytes, 0))
            data = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    lines = data.splitlines()
    return lines[1:] if size > max_bytes else lines


def _log_lines(request: Request) -> tuple[list[str], str]:
    level = request.query_params.get("level", "all")
    lines = _tail(rt(request).s.log_file)
    if level == "warn":
        lines = [ln for ln in lines if " WARNING " in ln or " ERROR " in ln or " CRITICAL " in ln]
    return list(reversed(lines[-400:])), level


@router.get("/logs")
def logs_page(request: Request, _=Depends(require_login)):
    lines, level = _log_lines(request)
    return render(request, "logs.html", lines=lines, level=level)


@router.get("/logs/tail")
def logs_tail(request: Request, _=Depends(require_login)):
    lines, level = _log_lines(request)
    return render(request, "_log_lines.html", lines=lines, level=level)
