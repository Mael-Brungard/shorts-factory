"""Application FastAPI : authentification, en-têtes de sécurité, pages d'erreur, cycle de vie du moteur."""
from __future__ import annotations

import math
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Depends, Request
from fastapi.exceptions import RequestValidationError
from starlette.datastructures import FormData
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from .. import __version__
from ..runtime import Runtime
from ..util import ConfigError, log
from . import routes_admin, routes_videos
from .deps import LoginRequired, csrf_token, guard_login_post, guard_post, install_filters, is_htmx, rt, safe_next
from .security import LoginThrottle, load_secret, password_configured, verify_password

HERE = Path(__file__).parent
CSP = (
    "default-src 'self'; img-src 'self' data:; media-src 'self' https:; style-src 'self'; script-src 'self'; "
    "connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)

ERROR_TITLES = {
    400: "Requête invalide", 403: "Accès refusé", 404: "Page introuvable", 405: "Action non autorisée",
    422: "Données invalides", 429: "Trop de tentatives", 500: "Erreur interne",
}


def create_app(runtime: Runtime, *, start_runtime: bool = True) -> FastAPI:
    s = runtime.s
    if not password_configured(s):
        raise ConfigError(
            "Aucun mot de passe d'administration : renseigne ADMIN_PASSWORD (ou ADMIN_PASSWORD_HASH, généré par "
            "`python -m shortsfactory hash-password`) dans le fichier .env."
        )
    if s.admin_password and not s.admin_password_hash and len(s.admin_password) < 10:
        log.warning("ADMIN_PASSWORD fait moins de 10 caractères : choisis-en un plus long (ou utilise ADMIN_PASSWORD_HASH).")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if start_runtime:
            runtime.start()
            log.info("interface admin prête")
        try:
            yield
        finally:
            if start_runtime:
                runtime.stop()

    app = FastAPI(title="Shorts Factory", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.rt = runtime
    app.state.cache = {}
    app.state.cycle_lock = threading.Lock()
    app.state.throttle = LoginThrottle()
    templates = Jinja2Templates(directory=HERE / "templates")
    install_filters(templates.env, s.timezone)
    static_files = [f for f in (HERE / "static").iterdir() if f.suffix in (".css", ".js") and f.name != "htmx.min.js"]
    templates.env.globals["asset_v"] = int(max((f.stat().st_mtime for f in static_files), default=time.time()))
    templates.env.globals["version"] = __version__
    app.state.templates = templates
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    # ---------------------------------------------------------------- middlewares
    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response: Response = await call_next(request)
        h = response.headers
        h["Content-Security-Policy"] = CSP
        h["X-Content-Type-Options"] = "nosniff"
        h["X-Frame-Options"] = "DENY"
        h["Referrer-Policy"] = "same-origin"
        h["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        if s.cookie_secure:
            h["Strict-Transport-Security"] = "max-age=31536000"
        if "text/html" in h.get("content-type", ""):
            h["Cache-Control"] = "no-store"
        return response

    app.add_middleware(
        SessionMiddleware, secret_key=load_secret(s), session_cookie="sf_session", max_age=7 * 24 * 3600,
        same_site="strict", https_only=s.cookie_secure,
    )

    # ---------------------------------------------------------------- erreurs
    @app.exception_handler(LoginRequired)
    async def need_login(request: Request, exc: LoginRequired):
        if is_htmx(request):
            return Response(status_code=401, headers={"HX-Redirect": "/login"})
        return RedirectResponse(f"/login?next={quote(request.url.path + ('?' + request.url.query if request.url.query else ''))}", status_code=303)

    def error_page(request: Request, status: int, detail: str):
        title = ERROR_TITLES.get(status, "Erreur")
        if is_htmx(request) or request.url.path.startswith(("/media/", "/static/")):
            return Response(detail, status_code=status, media_type="text/plain; charset=utf-8")
        try:
            return templates.TemplateResponse(
                request, "error.html", {"status": status, "title": title, "detail": detail, "s": rt(request).s,
                                        "authed": bool(request.session.get("auth")), "csrf": csrf_token(request),
                                        "flashes": [], "path": request.url.path, "nav_review": 0}, status_code=status)
        except Exception:  # dernier recours : page minimale
            return HTMLResponse(f"<h1>{status} — {title}</h1><p>{detail}</p>", status_code=status)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        return error_page(request, exc.status_code, str(exc.detail) if exc.status_code != 404 else "Cette page n'existe pas.")

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError):
        return error_page(request, 400, "Paramètre invalide.")

    @app.exception_handler(Exception)
    async def crash(request: Request, exc: Exception):
        log.exception("erreur non gérée sur %s %s", request.method, request.url.path)
        return error_page(request, 500, "Une erreur inattendue s'est produite ; elle est enregistrée dans le journal.")

    # ---------------------------------------------------------------- authentification
    def login_view(request: Request, error: str = "", status: int = 200):
        return templates.TemplateResponse(
            request, "login.html",
            {"s": s, "csrf": csrf_token(request), "error": error, "next": safe_next(request.query_params.get("next"), "/"), "flashes": [], "nav_review": 0},
            status_code=status,
        )

    @app.get("/login")
    def login_page(request: Request):
        if request.session.get("auth"):
            return RedirectResponse("/", status_code=303)
        return login_view(request)

    @app.post("/login")
    def login_submit(request: Request, form: FormData = Depends(guard_login_post)):
        ip = request.client.host if request.client else "inconnue"
        throttle: LoginThrottle = app.state.throttle
        wait = throttle.retry_after(ip)
        if wait:
            return login_view(request, f"Trop de tentatives. Réessaie dans {math.ceil(wait / 60)} min.", 429)
        if verify_password(str(form.get("password", "")), plain=s.admin_password, hashed=s.admin_password_hash):
            throttle.succeeded(ip)
            nxt = safe_next(str(form.get("next", "")), "/")
            request.session.clear()  # nouvelle session : pas de fixation
            request.session["auth"] = True
            csrf_token(request)
            log.info("connexion admin depuis %s", ip)
            return RedirectResponse(nxt, status_code=303)
        throttle.failed(ip)
        log.warning("connexion admin refusée depuis %s", ip)
        return login_view(request, "Mot de passe incorrect.", 401)

    @app.post("/logout")
    def logout(request: Request, form: FormData = Depends(guard_post)):
        request.session.clear()
        return RedirectResponse("/login", status_code=303)

    app.include_router(routes_admin.router)
    app.include_router(routes_videos.router)
    return app
