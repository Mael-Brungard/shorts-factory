"""Pages et actions sur les vidéos : liste, détail, édition, publication, planification, suppression."""
from __future__ import annotations

import json
import re
import shutil
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request
from starlette.datastructures import FormData
from starlette.responses import FileResponse, Response

from ..config import ALL_PLATFORMS
from ..elevenlabs import credit_cost
from ..models import Script
from ..publisher import build_caption
from ..util import dedupe_hashtags
from .deps import (
    DELETABLE, EDITABLE, IN_FLIGHT, TABS, TIKTOK_DAILY_LIMIT, capabilities, flash, guard_post, is_htmx,
    media_path, parse_iso, post_links, redirect, render, require_login, rt,
)

router = APIRouter()
PAGE_SIZE = 24
MIN_WORDS, MAX_WORDS = 20, 150  # garde-fous d'une correction manuelle (le script initial est validé plus strictement)


def _row(request: Request, sid: int) -> dict:
    row = rt(request).db.get(sid)
    if not row:
        raise HTTPException(404, "Short introuvable.")
    return row


def _platforms(request: Request, form: FormData) -> list[str] | None:
    vals = [p for p in form.getlist("platforms") if p in ALL_PLATFORMS]
    return list(dict.fromkeys(vals)) or None


def _today_start_utc(request: Request) -> datetime:
    tz = ZoneInfo(rt(request).s.timezone)
    return datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


# ------------------------------------------------------------------------------------------------ liste
def _listing(request: Request) -> dict:
    r = rt(request)
    tab = request.query_params.get("tab", "all")
    keys = {t[0]: t for t in TABS}
    if tab not in keys:
        tab = "all"
    q = request.query_params.get("q", "").strip()[:80]
    try:
        page = max(int(request.query_params.get("page", "1")), 1)
    except ValueError:
        page = 1
    statuses = keys[tab][2]
    total = r.db.count_shorts(statuses, q)
    rows = r.db.list_shorts(statuses, q, PAGE_SIZE, (page - 1) * PAGE_SIZE)
    counts = {key: r.db.count_shorts(st) for key, _, st in TABS}
    from urllib.parse import quote

    back = f"/videos?tab={tab}&q={quote(q)}&page={page}"
    return {"rows": rows, "tab": tab, "q": q, "page": page, "pages": max((total + PAGE_SIZE - 1) // PAGE_SIZE, 1),
            "total": total, "counts": counts, "back": back}


@router.get("/videos")
def videos(request: Request, _=Depends(require_login)):
    return render(request, "videos.html", **_listing(request))


@router.get("/videos/grid")
def videos_grid(request: Request, _=Depends(require_login)):
    return render(request, "_video_grid.html", **_listing(request))


# ------------------------------------------------------------------------------------------------ détail
def _detail_ctx(request: Request, row: dict) -> dict:
    r = rt(request)
    s = r.s
    script = Script.from_dict(json.loads(row["script_json"])) if row.get("script_json") else None
    links, errors = post_links(row.get("details_json"))
    hashtags = json.loads(row["hashtags_json"]) if row.get("hashtags_json") else []
    chars = sum(len(ln.text) for ln in script.lines()) if script else 0
    platforms = json.loads(row["platforms_json"]) if row.get("platforms_json") else list(s.platforms)
    return {
        "row": row, "caps": capabilities(r, row), "script": script, "links": links, "post_errors": errors,
        "hashtags": hashtags, "platforms": platforms, "chars": chars,
        "cost": credit_cost(chars, s.elevenlabs_model) if s.tts_provider == "elevenlabs" else 0,
        "jobs": r.db.jobs_for_short(row["id"]), "all_platforms": ALL_PLATFORMS,
        "scheduled_input": row.get("scheduled_at"),
        "now_local": datetime.now(ZoneInfo(s.timezone)).strftime("%Y-%m-%dT%H:%M"),
    }


@router.get("/videos/{sid}")
def detail(sid: int, request: Request, _=Depends(require_login)):
    return render(request, "video_detail.html", **_detail_ctx(request, _row(request, sid)))


@router.get("/videos/{sid}/live")
def live(sid: int, request: Request, seen: str = "", _=Depends(require_login)):
    """Mis à jour toutes les 3 s tant que le short est en cours ; recharge la page quand le statut change."""
    row = _row(request, sid)
    if row["status"] != seen:
        return Response(status_code=200, headers={"HX-Refresh": "true"})
    return render(request, "_status_panel.html", **_detail_ctx(request, row))


# ------------------------------------------------------------------------------------------------ médias
def _serve(request: Request, sid: int, column: str, mime: str):
    r = rt(request)
    row = _row(request, sid)
    path = media_path(r, row.get(column))
    if not path:
        raise HTTPException(404, "Fichier introuvable.")
    return FileResponse(path, media_type=mime, headers={"Cache-Control": "private, no-cache", "Content-Disposition": "inline"})


@router.get("/media/{sid}/video")
def media_video(sid: int, request: Request, _=Depends(require_login)):
    return _serve(request, sid, "video_path", "video/mp4")


@router.get("/media/{sid}/thumb")
def media_thumb(sid: int, request: Request, _=Depends(require_login)):
    return _serve(request, sid, "thumb_path", "image/jpeg")


# ------------------------------------------------------------------------------------------------ actions
@router.post("/videos/{sid}/publish")
def publish(sid: int, request: Request, form: FormData = Depends(guard_post)):
    r, row = rt(request), _row(request, sid)
    back = f"/videos/{sid}"
    plats = _platforms(request, form)
    if not plats:
        flash(request, "Choisis au moins un réseau.", "err")
        return redirect(request, form, back)
    if not capabilities(r, row)["has_video"]:
        flash(request, "Le fichier vidéo est introuvable : refais le rendu.", "err")
        return redirect(request, form, back)
    if r.s.publisher == "ayrshare" and "tiktok" in plats and r.db.posted_since(_today_start_utc(request)) >= TIKTOK_DAILY_LIMIT:
        flash(request, f"Limite TikTok atteinte ({TIKTOK_DAILY_LIMIT} vidéos par jour via Ayrshare) : planifie ce short demain ou retire TikTok.", "err")
        return redirect(request, form, back)
    if r.publish_now(sid, plats, force=form.get("force") == "1"):
        flash(request, "Publication lancée." if r.s.publisher == "ayrshare" else "Publication simulée lancée (mode simulation).")
    else:
        flash(request, "Ce short ne peut pas être publié dans son état actuel (déjà en cours ?).", "err")
    return redirect(request, form, back)


@router.post("/videos/{sid}/schedule")
def schedule(sid: int, request: Request, form: FormData = Depends(guard_post)):
    r, row = rt(request), _row(request, sid)
    back = f"/videos/{sid}"
    plats = _platforms(request, form)
    if not plats:
        flash(request, "Choisis au moins un réseau.", "err")
        return redirect(request, form, back)
    try:
        naive = datetime.strptime(str(form.get("when", "")), "%Y-%m-%dT%H:%M")
    except ValueError:
        flash(request, "Date et heure invalides.", "err")
        return redirect(request, form, back)
    when = naive.replace(tzinfo=ZoneInfo(r.s.timezone)).astimezone(timezone.utc)
    now = datetime.now(timezone.utc)
    if when < now + timedelta(seconds=30):
        flash(request, "L'heure de publication doit être dans le futur.", "err")
    elif when > now + timedelta(days=30):
        flash(request, "Planification limitée à 30 jours.", "err")
    elif not capabilities(r, row)["has_video"]:
        flash(request, "Le fichier vidéo est introuvable : refais le rendu.", "err")
    elif r.schedule(sid, when, plats):
        flash(request, f"Publication planifiée le {when.astimezone(ZoneInfo(r.s.timezone)):%d/%m à %H:%M}.")
    else:
        flash(request, "Ce short ne peut pas être planifié dans son état actuel.", "err")
    return redirect(request, form, back)


@router.post("/videos/{sid}/unschedule")
def unschedule(sid: int, request: Request, form: FormData = Depends(guard_post)):
    _row(request, sid)
    flash(request, "Planification retirée : le short est de nouveau à valider." if rt(request).unschedule(sid) else "Ce short n'est pas planifié.", "ok")
    return redirect(request, form, f"/videos/{sid}")


@router.post("/videos/{sid}/reject")
def reject(sid: int, request: Request, form: FormData = Depends(guard_post)):
    r = rt(request)
    _row(request, sid)
    if r.db.transition(sid, ("rendered", "scheduled"), status="rejected", error="Refusé manuellement", error_stage="review", scheduled_at=None):
        r.db.cancel_jobs_for_short(sid)
        flash(request, "Short refusé.")
    else:
        flash(request, "Ce short ne peut plus être refusé.", "err")
    return redirect(request, form, "/videos?tab=review")


@router.post("/videos/{sid}/cancel")
def cancel(sid: int, request: Request, form: FormData = Depends(guard_post)):
    _row(request, sid)
    flash(request, "Short annulé." if rt(request).cancel(sid) else "Ce short ne peut pas être annulé (publication en cours ?).", "ok")
    return redirect(request, form, f"/videos/{sid}")


@router.post("/videos/{sid}/regenerate")
def regenerate(sid: int, request: Request, form: FormData = Depends(guard_post)):
    _row(request, sid)
    ok = rt(request).regenerate(sid, auto_publish=False)
    flash(request, "Nouveau script en cours d'écriture." if ok else "Impossible de régénérer ce short dans son état actuel.", "ok" if ok else "err")
    return redirect(request, form, f"/videos/{sid}")


@router.post("/videos/{sid}/rerender")
def rerender(sid: int, request: Request, form: FormData = Depends(guard_post)):
    r, row = rt(request), _row(request, sid)
    ok = bool(row.get("script_json")) and r.rerender(sid)
    flash(request, "Nouveau rendu lancé." if ok else "Impossible de refaire le rendu dans l'état actuel.", "ok" if ok else "err")
    return redirect(request, form, f"/videos/{sid}")


@router.post("/videos/{sid}/retry")
def retry(sid: int, request: Request, form: FormData = Depends(guard_post)):
    """Relance l'étape qui a échoué : publication, rendu ou écriture."""
    r, row = rt(request), _row(request, sid)
    stage = row.get("error_stage")
    if stage == "publish" and capabilities(r, row)["has_video"]:
        ok = r.publish_now(sid)
    elif stage == "render" and row.get("script_json"):
        ok = r.rerender(sid)
    else:
        ok = r.regenerate(sid)
    flash(request, "Nouvelle tentative lancée." if ok else "Impossible de relancer ce short dans son état actuel.", "ok" if ok else "err")
    return redirect(request, form, f"/videos/{sid}")


@router.post("/videos/{sid}/delete")
def delete(sid: int, request: Request, form: FormData = Depends(guard_post)):
    r, row = rt(request), _row(request, sid)
    if row["status"] not in DELETABLE:
        flash(request, "Annule d'abord ce short : il est en cours de traitement.", "err")
        return redirect(request, form, f"/videos/{sid}")
    _remove(r, row)
    flash(request, f"Short #{sid} supprimé.")
    return redirect(request, form, "/videos")


def _remove(r, row: dict) -> None:
    r.db.cancel_jobs_for_short(row["id"])
    for col in ("video_path", "thumb_path"):
        p = media_path(r, row.get(col))
        if p:
            p.unlink(missing_ok=True)
    shutil.rmtree(r.s.work_dir / f"short_{row['id']}", ignore_errors=True)
    r.db.delete(row["id"])


@router.post("/videos/bulk")
def bulk(request: Request, form: FormData = Depends(guard_post)):
    r = rt(request)
    ids = []
    for raw in form.getlist("ids")[:100]:
        try:
            ids.append(int(raw))
        except ValueError:
            continue
    action = form.get("action")
    if not ids or action not in ("approve", "reject", "delete"):
        flash(request, "Sélectionne au moins un short.", "err")
        return redirect(request, form, "/videos")
    done = 0
    for sid in ids:
        row = r.db.get(sid)
        if not row:
            continue
        if action == "approve" and row["status"] == "rendered" and capabilities(r, row)["has_video"]:
            done += r.publish_now(sid)
        elif action == "reject" and r.db.transition(sid, ("rendered", "scheduled"), status="rejected", error="Refusé manuellement", error_stage="review", scheduled_at=None):
            r.db.cancel_jobs_for_short(sid)
            done += 1
        elif action == "delete" and row["status"] in DELETABLE:
            _remove(r, row)
            done += 1
    verb = {"approve": "lancé(s) en publication", "reject": "refusé(s)", "delete": "supprimé(s)"}[action]
    flash(request, f"{done} short(s) {verb}." if done else "Aucun short de la sélection n'était dans le bon état.", "ok" if done else "err")
    return redirect(request, form, "/videos")


# ------------------------------------------------------------------------------------------------ édition
@router.post("/videos/{sid}/text")
def edit_text(sid: int, request: Request, form: FormData = Depends(guard_post)):
    """Titre, description et hashtags : la légende est recalculée, aucun nouveau rendu nécessaire."""
    r, row = rt(request), _row(request, sid)
    back = f"/videos/{sid}"
    if row["status"] not in EDITABLE or not row.get("script_json"):
        flash(request, "Ce short ne peut plus être modifié.", "err")
        return redirect(request, form, back)
    title = " ".join(str(form.get("title", "")).split())[:100]
    description = str(form.get("description", "")).replace("\r", "").strip()[:1500]
    if not title:
        flash(request, "Le titre ne peut pas être vide.", "err")
        return redirect(request, form, back)
    s = r.s
    hashtags = dedupe_hashtags(re.split(r"[\s,#]+", str(form.get("hashtags", ""))), s.max_hashtags)
    script = Script.from_dict(json.loads(row["script_json"]))
    script.title, script.description = title, description
    credits = (json.loads(row["details_json"]).get("credits") if row.get("details_json") else None) or []
    ok = r.db.transition(
        sid, EDITABLE, title=title, caption=build_caption(script, hashtags, credits, s),
        hashtags_json=hashtags, script_json=script.to_dict(),
    )
    flash(request, "Légende enregistrée." if ok else "Ce short ne peut plus être modifié.", "ok" if ok else "err")
    return redirect(request, form, back)


@router.post("/videos/{sid}/script")
def edit_script(sid: int, request: Request, form: FormData = Depends(guard_post)):
    """Corrige le texte parlé : sauvegarde puis refait la voix et le montage (consomme des crédits ElevenLabs)."""
    r, row = rt(request), _row(request, sid)
    back = f"/videos/{sid}"
    if row["status"] not in EDITABLE or not row.get("script_json"):
        flash(request, "Ce short ne peut plus être modifié.", "err")
        return redirect(request, form, back)
    script = Script.from_dict(json.loads(row["script_json"]))
    errors: list[str] = []
    hook = " ".join(str(form.get("hook", "")).split())[:45]
    i = 0
    for si, scene in enumerate(script.scenes):
        vq = " ".join(str(form.get(f"vq_{si}", scene.visual_query)).split())[:80]
        scene.visual_query = vq or scene.visual_query
        for ln in scene.lines:
            text = " ".join(str(form.get(f"line_{i}", ln.text)).split())
            if not text:
                errors.append(f"réplique {i + 1} vide")
            elif len(text) > 260:
                errors.append(f"réplique {i + 1} trop longue (260 caractères max)")
            elif "#" in text:
                errors.append(f"réplique {i + 1} : pas de hashtag dans le texte parlé")
            ln.text = text or ln.text
            i += 1
    words = script.word_count()
    if not MIN_WORDS <= words <= MAX_WORDS:
        errors.append(f"{words} mots parlés (entre {MIN_WORDS} et {MAX_WORDS} attendus pour un short)")
    if errors:
        flash(request, "Rien n'a été enregistré : " + " ; ".join(errors), "err")
        return redirect(request, form, back)
    script.hook_text = hook or script.hook_text
    if not r.db.transition(sid, EDITABLE, script_json=script.to_dict()):
        flash(request, "Ce short ne peut plus être modifié.", "err")
    elif r.rerender(sid):
        flash(request, "Texte enregistré : nouveau rendu en cours (voix + montage).")
    else:
        flash(request, "Texte enregistré, mais le rendu n'a pas pu être lancé.", "err")
    return redirect(request, form, back)
