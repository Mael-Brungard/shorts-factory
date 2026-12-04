"""Outils partagés par les routes : rendu, session, CSRF, formats d'affichage, règles d'actions."""
from __future__ import annotations

import hmac
import json
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import HTTPException, Request
from starlette.datastructures import FormData
from starlette.responses import RedirectResponse

from ..db import IN_FLIGHT
from ..runtime import PUBLISHABLE, REGENERABLE, Runtime

STATUS_META: dict[str, tuple[str, str]] = {
    "queued": ("En file", "gray"),
    "writing": ("Écriture…", "blue"),
    "rendering": ("Rendu…", "blue"),
    "rendered": ("À valider", "amber"),
    "scheduled": ("Planifié", "violet"),
    "publishing": ("Publication…", "blue"),
    "published": ("Publié", "green"),
    "dry_run": ("Simulé", "teal"),
    "failed": ("Échec", "red"),
    "rejected": ("Refusé", "red"),
    "skipped": ("Écarté", "gray"),
    "cancelled": ("Annulé", "gray"),
}
JOB_LABELS = {"generate": "Écriture + rendu", "rerender": "Nouveau rendu", "publish": "Publication"}
JOB_STATUS = {"queued": "En attente", "running": "En cours", "done": "Terminé", "failed": "Échec", "cancelled": "Annulé"}
PLATFORM_LABELS = {"tiktok": "TikTok", "instagram": "Instagram Reels", "youtube": "YouTube Shorts"}

# (clé, libellé, statuts) — None = tous
TABS: tuple[tuple[str, str, tuple[str, ...] | None], ...] = (
    ("all", "Toutes", None),
    ("review", "À valider", ("rendered",)),
    ("inflight", "En cours", IN_FLIGHT),
    ("scheduled", "Planifiées", ("scheduled",)),
    ("done", "Publiées", ("published", "dry_run")),
    ("failed", "Échecs", ("failed", "rejected")),
    ("other", "Autres", ("skipped", "cancelled")),
)
EDITABLE = ("rendered", "scheduled", "failed", "dry_run")
DELETABLE = tuple(s for s in STATUS_META if s not in IN_FLIGHT)
TIKTOK_DAILY_LIMIT = 15  # plafond Ayrshare / TikTok


# ------------------------------------------------------------------------------------------------ accès
def rt(request: Request) -> Runtime:
    return request.app.state.rt


class LoginRequired(Exception):
    pass


def is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"


def require_login(request: Request) -> None:
    if not request.session.get("auth"):
        raise LoginRequired()


def csrf_token(request: Request) -> str:
    tok = request.session.get("csrf")
    if not tok:
        tok = request.session["csrf"] = secrets.token_urlsafe(32)
    return tok


def _same_origin(request: Request) -> bool:
    origin = request.headers.get("origin")
    if not origin or origin == "null":
        return origin is None  # un Origin « null » (iframe sandbox…) est refusé
    host = request.headers.get("host", "")
    return re.sub(r"^https?://", "", origin).rstrip("/") == host


async def guard_post(request: Request) -> FormData:
    """Dépendance de tous les POST (hors connexion) : session valide + même origine + jeton CSRF."""
    require_login(request)
    return await _check_form(request)


async def guard_login_post(request: Request) -> FormData:
    return await _check_form(request)


async def _check_form(request: Request) -> FormData:
    if not _same_origin(request):
        raise HTTPException(403, "Origine de la requête refusée.")
    form = await request.form()
    sent = str(form.get("_csrf") or request.headers.get("x-csrf-token") or "")
    if not sent or not hmac.compare_digest(sent, csrf_token(request)):
        raise HTTPException(403, "Jeton de sécurité invalide ou expiré : recharge la page et réessaie.")
    return form


# ------------------------------------------------------------------------------------------------ messages & redirections
def flash(request: Request, msg: str, kind: str = "ok") -> None:
    box = request.session.setdefault("flash", [])
    box.append([kind, msg[:400]])
    del box[:-4]


def safe_next(target: str | None, default: str) -> str:
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target and "\n" not in target:
        return target
    return default


def redirect(request: Request, form: FormData | None, default: str) -> RedirectResponse:
    nxt = safe_next(str(form.get("_next", "")) if form else None, default)
    return RedirectResponse(nxt, status_code=303)


def render(request: Request, name: str, status_code: int = 200, **ctx: Any):
    r = rt(request)
    ctx.update(
        s=r.s,
        csrf=csrf_token(request),
        flashes=request.session.pop("flash", []),
        path=request.url.path,
        nav_review=r.db.count_shorts(("rendered",)),
    )
    return request.app.state.templates.TemplateResponse(request, name, ctx, status_code=status_code)


# ------------------------------------------------------------------------------------------------ affichage
def parse_iso(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def install_filters(env, tz_name: str) -> None:
    tz = ZoneInfo(tz_name)

    def local(value: Any, fmt: str = "%d/%m %H:%M") -> str:
        dt = parse_iso(value)
        return dt.astimezone(tz).strftime(fmt) if dt else "—"

    def localinput(value: Any) -> str:
        dt = parse_iso(value)
        return dt.astimezone(tz).strftime("%Y-%m-%dT%H:%M") if dt else ""

    def ago(value: Any) -> str:
        dt = parse_iso(value)
        if not dt:
            return "—"
        sec = int((datetime.now(timezone.utc) - dt).total_seconds())
        future = sec < 0
        sec = abs(sec)
        if sec < 60:
            txt = f"{sec} s"
        elif sec < 3600:
            txt = f"{sec // 60} min"
        elif sec < 86400:
            txt = f"{sec // 3600} h {sec % 3600 // 60:02d}"
        else:
            txt = f"{sec // 86400} j"
        return f"dans {txt}" if future else f"il y a {txt}"

    def dur(value: Any) -> str:
        try:
            sec = float(value)
        except (TypeError, ValueError):
            return "—"
        return f"{int(sec) // 60}:{int(sec) % 60:02d}"

    def num(value: Any) -> str:
        try:
            return f"{int(value):,}".replace(",", " ")
        except (TypeError, ValueError):
            return "—"

    def version(value: Any) -> str:
        dt = parse_iso(value)
        return str(int(dt.timestamp())) if dt else "0"

    def tsdate(value: Any) -> str:
        try:
            return datetime.fromtimestamp(int(value), tz).strftime("%d/%m")
        except (TypeError, ValueError, OSError):
            return "—"

    env.filters.update(parse_dt=lambda v: parse_iso(v) or datetime.now(timezone.utc), tsdate=tsdate, local=local, localinput=localinput, ago=ago, dur=dur, num=num, version=version)
    env.globals.update(
        STATUS_META=STATUS_META, JOB_LABELS=JOB_LABELS, JOB_STATUS=JOB_STATUS, PLATFORM_LABELS=PLATFORM_LABELS,
        IN_FLIGHT=IN_FLIGHT, TABS=TABS,
    )


# ------------------------------------------------------------------------------------------------ règles par statut
def media_path(r: Runtime, raw: str | None) -> Path | None:
    """Chemin d'un fichier média, seulement s'il est bien dans le dossier de données."""
    if not raw:
        return None
    try:
        p = Path(raw).resolve()
        root = Path(r.s.data_dir).resolve()
    except OSError:
        return None
    return p if p.is_relative_to(root) and p.is_file() else None


def capabilities(r: Runtime, row: dict) -> dict[str, bool]:
    st = row["status"]
    has_video = media_path(r, row.get("video_path")) is not None
    has_script = bool(row.get("script_json"))
    return {
        "has_video": has_video,
        "inflight": st in IN_FLIGHT,
        "publish": st in PUBLISHABLE and has_video,
        "republish": st == "published" and has_video,
        "schedule": st in PUBLISHABLE and has_video,
        "unschedule": st == "scheduled",
        "edit": st in EDITABLE and has_script,
        "rerender": st in REGENERABLE and has_script,
        "regenerate": st in REGENERABLE,
        "reject": st in ("rendered", "scheduled"),
        "cancel": st in ("queued", "writing", "rendering", "rendered", "scheduled"),
        "delete": st in DELETABLE,
        "retry": st in ("failed", "rejected"),
    }


def post_links(details_json: str | None) -> tuple[list[dict], list[str]]:
    """Liens des publications renvoyés par Ayrshare (seulement https) + erreurs éventuelles."""
    try:
        details = json.loads(details_json) if details_json else {}
    except ValueError:
        return [], []
    links = []
    for item in details.get("postIds") or []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("postUrl") or "")
        links.append(
            {
                "platform": str(item.get("platform", "")),
                "status": str(item.get("status", "")),
                "url": url if url.startswith("https://") else "",
                "id": str(item.get("id", "")),
            }
        )
    errors = [json.dumps(e, ensure_ascii=False)[:300] if not isinstance(e, str) else e[:300] for e in details.get("errors") or []]
    return links, errors
