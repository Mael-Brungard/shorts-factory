"""Ligne de commande : serve (interface + moteur), run (moteur seul), check, hash-password, once, trends, demo, stats."""
from __future__ import annotations

import argparse
import getpass
import os
import shutil
import signal
import sys
import threading
from dataclasses import replace

from .config import Settings
from .db import Database
from .models import Topic
from .render import render_short
from .runtime import Runtime
from .trends import fetch_trends, pick_evergreen, select_fresh_trends
from .util import ConfigError, log, setup_logging
from .visuals import NullStock, PexelsStock
from .writer import Writer

FATAL, ERROR, WARN = "fatal", "error", "warn"


def problems(s: Settings, *, web: bool = True) -> list[tuple[str, str]]:
    """Liste (gravité, message). fatal = impossible de démarrer ; error = le service ne produira rien d'utile."""
    out: list[tuple[str, str]] = []
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            out.append((FATAL, f"{tool} introuvable (installe FFmpeg)"))
    if web and not (s.admin_password or s.admin_password_hash):
        out.append((FATAL, "ADMIN_PASSWORD (ou ADMIN_PASSWORD_HASH) manquant : l'interface ne doit jamais être publique sans mot de passe"))
    if not s.anthropic_api_key:
        out.append((ERROR, "ANTHROPIC_API_KEY manquante : impossible d'écrire les scripts"))
    if s.tts_provider == "elevenlabs":
        if not s.elevenlabs_api_key:
            out.append((ERROR, "ELEVENLABS_API_KEY manquante : impossible de générer les voix (ou passe TTS_PROVIDER=edge pour la voix gratuite)"))
        elif not any(s.eleven_pool(t) for t in ("homme", "femme", "enfant")) and not s.eleven_voice_narrator:
            out.append((ERROR, "aucune voix ElevenLabs choisie : ouvre Réglages → Voix ElevenLabs (ou ELEVENLABS_VOICE_* dans .env)"))
    if s.publisher == "ayrshare" and not s.ayrshare_api_key:
        out.append((ERROR, "PUBLISHER=ayrshare mais AYRSHARE_API_KEY est vide"))
    if not s.pexels_api_key:
        out.append((WARN, "PEXELS_API_KEY vide : les fonds seront de simples dégradés animés (ça marche, mais c'est moins vivant)"))
    if s.daily_cap > 15 and "tiktok" in s.platforms and s.publisher == "ayrshare":
        out.append((WARN, "DAILY_CAP > 15 : TikTok via Ayrshare plafonne à 15 vidéos par jour"))
    if s.max_hashtags > 5 and "instagram" in s.platforms:
        out.append((WARN, "MAX_HASHTAGS > 5 : Instagram refuse plus de 5 hashtags par post"))
    if s.publisher == "dryrun":
        out.append((WARN, "PUBLISHER=dryrun : rien ne sera publié (les shorts sont copiés dans data/outbox)"))
    if not s.review_required and s.auto_publish and s.publisher == "ayrshare":
        out.append((WARN, "publication 100 % automatique : relis les premiers shorts avec REVIEW_REQUIRED=true avant de lâcher la bride"))
    if web and not s.cookie_secure and s.web_host not in ("127.0.0.1", "localhost"):
        out.append((WARN, "COOKIE_SECURE=false : à passer à true dès que l'interface est servie en HTTPS (cf. Caddy dans docker-compose.yml)"))
    return out


def cmd_check(s: Settings, _args) -> int:
    msgs = problems(s)
    icons = {FATAL: "❌", ERROR: "❌", WARN: "⚠️ "}
    for sev, m in msgs:
        print(f"{icons[sev]} {m}")
    if not msgs:
        print("✅ configuration complète")
    return 1 if any(sev in (FATAL, ERROR) for sev, _ in msgs) else 0


def _startup_report(s: Settings, *, web: bool) -> int:
    msgs = problems(s, web=web)
    for sev, m in msgs:
        (log.error if sev in (FATAL, ERROR) else log.warning)("configuration : %s", m)
    fatal = [m for sev, m in msgs if sev == FATAL]
    if fatal:
        print("Démarrage impossible :\n- " + "\n- ".join(fatal), file=sys.stderr)
        return 1
    return 0


def cmd_serve(s: Settings, args) -> int:
    if _startup_report(s, web=True):
        return 1
    import uvicorn

    from .web.app import create_app

    rt = Runtime(s)
    try:
        app = create_app(rt)
    except ConfigError as e:
        print(e, file=sys.stderr)
        return 1
    host, port = args.host or s.web_host, args.port or s.web_port
    log.info("interface d'administration sur http://%s:%d", host, port)
    uvicorn.run(
        app, host=host, port=port, log_config=None, access_log=False,
        proxy_headers=True, forwarded_allow_ips=os.getenv("FORWARDED_ALLOW_IPS", "127.0.0.1"),
        timeout_graceful_shutdown=20,
    )
    return 0


def cmd_run(s: Settings, _args) -> int:
    """Moteur seul, sans interface web."""
    if _startup_report(s, web=False):
        return 1
    rt = Runtime(s)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    rt.start()
    stop.wait()
    rt.stop()
    return 0


def cmd_hash_password(_s: Settings, _args) -> int:
    from .web.security import hash_password

    pw = getpass.getpass("Mot de passe d'administration : ")
    if len(pw) < 10:
        print("Choisis un mot de passe d'au moins 10 caractères.", file=sys.stderr)
        return 1
    if getpass.getpass("Confirme-le : ") != pw:
        print("Les deux saisies sont différentes.", file=sys.stderr)
        return 1
    print("\nAjoute cette ligne à ton fichier .env (et supprime ADMIN_PASSWORD) :\n")
    print(f"ADMIN_PASSWORD_HASH={hash_password(pw)}")
    return 0


def cmd_once(s: Settings, args) -> int:
    """Produit un short maintenant, en direct dans le terminal (sans passer par l'interface)."""
    if not s.anthropic_api_key:
        print("ANTHROPIC_API_KEY manquante (renseigne-la dans .env)", file=sys.stderr)
        return 1
    if args.fake:
        s = replace(s, tts_provider="fake", pexels_api_key="")
    rt = Runtime(s)
    topic = Topic(kind="evergreen", title=args.topic) if args.topic else pick_evergreen(set(rt.db.recent("topic", 60)))
    sid = rt.submit(topic, auto_publish=not args.no_publish)
    while (job := rt.db.claim_next()) is not None:
        rt.runner.run_job(job)
    row = rt.db.get(sid) or {}
    print(f"short #{sid} : {row.get('status')} — {row.get('title')}\n{row.get('video_path') or row.get('error') or ''}")
    return 0 if row.get("status") in {"rendered", "published", "dry_run"} else 1


def cmd_trends(s: Settings, _args) -> int:
    trends = fetch_trends(s.geo)
    topics = select_fresh_trends(trends, blocked=s.blocked_keywords, max_age_hours=s.trend_max_age_hours)
    print(f"{len(trends)} tendances ({s.geo}), {len(topics)} retenues après filtre :")
    for t in topics:
        print(f"  - {t.title}  (~{t.traffic} recherches)  #{t.hashtag}")
    if s.anthropic_api_key and topics:
        kept = Writer(s).triage(topics[:6])
        print("\nAprès tri par Claude :")
        for t in kept:
            print(f"  ✓ {t.title} → {t.angle}")
    return 0


def cmd_demo(s: Settings, args) -> int:
    """Rend un short d'exemple sans aucune clé d'API (voix factice, fonds dégradés)."""
    import random

    from .demo import demo_script
    from .tts import EdgeTTS, FakeTTS

    s = replace(s, tts_provider="edge" if args.real_voice else "fake")  # la démo ne consomme aucun crédit ElevenLabs
    s.ensure_dirs()
    tts = EdgeTTS(s.tts_rate) if args.real_voice else FakeTTS()
    stock = PexelsStock(s.pexels_api_key, s.cache_dir) if s.pexels_api_key else NullStock()
    out = s.videos_dir / "demo.mp4"
    res = render_short(demo_script(), s, tts, stock, s.work_dir / "demo", out, random.Random(7))
    print(f"✅ {res.path} ({res.duration:.1f}s)")
    return 0


def cmd_stats(s: Settings, _args) -> int:
    s.ensure_dirs()
    print(Database(s.db_path).stats())
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="shortsfactory", description="Usine à shorts humoristiques générés par Claude")
    p.add_argument("--env", help="fichier .env (défaut : ./.env)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sv = sub.add_parser("serve", help="lance l'interface d'administration ET le moteur automatique (mode normal)")
    sv.add_argument("--host", help="adresse d'écoute (défaut : WEB_HOST)")
    sv.add_argument("--port", type=int, help="port (défaut : WEB_PORT)")
    sub.add_parser("run", help="lance le moteur seul, sans interface web")
    sub.add_parser("check", help="vérifie la configuration")
    sub.add_parser("hash-password", help="génère ADMIN_PASSWORD_HASH pour le fichier .env")
    sub.add_parser("trends", help="affiche les tendances retenues")
    sub.add_parser("stats", help="compteurs par statut")
    o = sub.add_parser("once", help="produit un seul short maintenant")
    o.add_argument("--topic", help="sujet imposé")
    o.add_argument("--no-publish", action="store_true", help="rend la vidéo sans la publier")
    o.add_argument("--fake", action="store_true", help="voix factice et fonds dégradés (test)")
    d = sub.add_parser("demo", help="rend un short d'exemple sans clé d'API")
    d.add_argument("--real-voice", action="store_true", help="utilise la vraie voix edge-tts")
    args = p.parse_args(argv)

    settings = Settings.from_env(args.env)
    setup_logging(settings.data_dir / "logs")
    handlers = {
        "serve": cmd_serve, "run": cmd_run, "check": cmd_check, "hash-password": cmd_hash_password,
        "once": cmd_once, "trends": cmd_trends, "demo": cmd_demo, "stats": cmd_stats,
    }
    try:
        return handlers[args.cmd](settings, args)
    except KeyboardInterrupt:
        log.info("arrêt demandé")
        return 130


if __name__ == "__main__":
    sys.exit(main())
