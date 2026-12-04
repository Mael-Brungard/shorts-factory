"""Petits utilitaires : FFmpeg/ffprobe, hashtags, logs."""
from __future__ import annotations

import logging
import re
import subprocess
import unicodedata
from pathlib import Path

log = logging.getLogger("shortsfactory")


def setup_logging(log_dir: Path | None = None) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_dir:
        log_dir.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_dir / "shortsfactory.log", encoding="utf-8"))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )


class FFmpegError(RuntimeError):
    pass


class ConfigError(RuntimeError):
    """Réglage manquant (clé, voix…) : message affichable tel quel dans l'interface."""


def run(cmd: list[str], *, what: str = "commande", cwd: Path | None = None) -> str:
    """Exécute une commande, lève FFmpegError avec la fin de stderr en cas d'échec."""
    proc = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd)
    if proc.returncode != 0:
        tail = "\n".join(proc.stderr.strip().splitlines()[-12:])
        raise FFmpegError(f"{what} a échoué (code {proc.returncode}) :\n{tail}")
    return proc.stdout


def ffmpeg(args: list[str], *, what: str = "ffmpeg", cwd: Path | None = None) -> None:
    run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *args], what=what, cwd=cwd)


def probe_duration(path: Path) -> float:
    out = run(
        [
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(path),
        ],
        what="ffprobe",
    )
    return float(out.strip())


def strip_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))


def to_hashtag(text: str) -> str:
    """« Coupe du Monde » -> « coupedumonde » (sans #, sans accents, sans espaces)."""
    t = strip_accents(text).lower()
    return re.sub(r"[^a-z0-9]", "", t)


def dedupe_hashtags(tags: list[str], limit: int) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for t in tags:
        norm = to_hashtag(t.lstrip("#"))
        if len(norm) < 2 or norm in seen:
            continue
        seen.add(norm)
        out.append(norm)
        if len(out) >= limit:
            break
    return out
