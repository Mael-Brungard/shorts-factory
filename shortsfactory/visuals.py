"""Sources visuelles : vidéos d'archive Pexels, dégradés animés de secours, emoji en PNG."""
from __future__ import annotations

import random
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import httpx

from .util import ffmpeg, log

PEXELS_SEARCH_URLS = (
    "https://api.pexels.com/v1/videos/search",
    "https://api.pexels.com/videos/search",  # ancien chemin, gardé en repli
)

EMOJI_FONTS = (
    "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
    "/usr/share/fonts/noto/NotoColorEmoji.ttf",
    "/usr/share/fonts/google-noto-emoji/NotoColorEmoji.ttf",
)

GRADIENTS = [
    ("0x6a11cb", "0xff0080", "0x2575fc"),
    ("0xff512f", "0xdd2476", "0xf9d423"),
    ("0x11998e", "0x38ef7d", "0x0f2027"),
    ("0x7f00ff", "0xe100ff", "0x00c6ff"),
    ("0xf857a6", "0xff5858", "0x4776e6"),
    ("0x00b4db", "0x0083b0", "0xff9a9e"),
]


@dataclass
class StockClip:
    path: Path
    duration: float
    credit: str
    id: str


class StockProvider(Protocol):
    def fetch(self, query: str, exclude: set[str]) -> StockClip | None: ...


class NullStock:
    """Pas de banque vidéo configurée : on utilisera uniquement des dégradés animés."""

    def fetch(self, query: str, exclude: set[str]) -> StockClip | None:
        return None


class PexelsStock:
    def __init__(self, api_key: str, cache_dir: Path, rng: random.Random | None = None):
        self.key = api_key
        self.dir = cache_dir / "stock"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.rng = rng or random.Random()

    def _search(self, query: str) -> list[dict]:
        for url in PEXELS_SEARCH_URLS:
            r = httpx.get(
                url,
                params={"query": query, "orientation": "portrait", "size": "medium", "per_page": 15},
                headers={"Authorization": self.key},
                timeout=20.0,
            )
            if r.status_code == 404:
                continue
            r.raise_for_status()
            return r.json().get("videos", [])
        return []

    @staticmethod
    def _best_file(video: dict) -> dict | None:
        files = [
            f for f in video.get("video_files", [])
            if f.get("file_type") == "video/mp4" and (f.get("height") or 0) >= 1280 and (f.get("width") or 0) <= (f.get("height") or 0)
        ]
        return min(files, key=lambda f: f["height"]) if files else None  # le plus léger qui reste net en 1080p

    def fetch(self, query: str, exclude: set[str]) -> StockClip | None:
        queries = [query]
        short = " ".join(query.split()[:2])
        if short and short != query:
            queries.append(short)
        for q in queries:
            try:
                videos = self._search(q)
            except httpx.HTTPError as e:
                log.warning("Pexels indisponible pour « %s » : %s", q, e)
                return None
            pool = [v for v in videos if str(v["id"]) not in exclude and v.get("duration", 0) >= 3 and self._best_file(v)]
            if not pool:
                continue
            v = self.rng.choice(pool[:8])
            f = self._best_file(v)
            dest = self.dir / f"{v['id']}.mp4"
            if not dest.exists():
                self._download(f["link"], dest)
            user = (v.get("user") or {}).get("name", "Pexels")
            return StockClip(dest, float(v.get("duration", 0)), f"{user} / Pexels", str(v["id"]))
        return None

    @staticmethod
    def _download(url: str, dest: Path) -> None:
        tmp = dest.with_suffix(".part")
        with httpx.stream("GET", url, timeout=60.0, follow_redirects=True) as r:
            r.raise_for_status()
            with open(tmp, "wb") as fh:
                for chunk in r.iter_bytes(1 << 16):
                    fh.write(chunk)
        tmp.rename(dest)


def make_gradient(path: Path, duration: float, seed: int) -> Path:
    """Fond animé généré par FFmpeg (aucune ressource externe). Calculé en 270x480 puis agrandi à
    l'étape suivante : un dégradé est lisse, la perte est invisible et c'est ~16x plus rapide."""
    c0, c1, c2 = GRADIENTS[seed % len(GRADIENTS)]
    try:
        ffmpeg(
            [
                "-f", "lavfi", "-i",
                f"gradients=s=270x480:r=30:d={duration:.3f}:c0={c0}:c1={c1}:c2={c2}:nb_colors=3:speed=0.03:seed={seed}",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p", str(path),
            ],
            what="dégradé animé",
        )
    except Exception:  # FFmpeg ancien sans filtre `gradients` : fond uni
        ffmpeg(
            [
                "-f", "lavfi", "-i", f"color=c={c0}:s=270x480:r=30:d={duration:.3f}",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p", str(path),
            ],
            what="fond uni",
        )
    return path


def emoji_png(emoji: str, out: Path, size: int = 360) -> Path | None:
    """Rend un emoji couleur en PNG transparent. Renvoie None si la police est absente."""
    if not emoji.strip():
        return None
    try:
        from PIL import Image, ImageDraw, ImageFont

        font_path = next((p for p in EMOJI_FONTS if Path(p).exists()), None)
        if not font_path:
            return None
        font = ImageFont.truetype(font_path, 109)  # seule taille valide pour les bitmaps Noto
        img = Image.new("RGBA", (220, 220), (0, 0, 0, 0))
        ImageDraw.Draw(img).text((20, 20), emoji.strip()[:8], font=font, embedded_color=True)
        bbox = img.getbbox()
        if not bbox:
            return None
        img = img.crop(bbox)
        scale = size / max(img.size)
        img = img.resize((max(int(img.width * scale), 1), max(int(img.height * scale), 1)), Image.LANCZOS)
        img.save(out)
        return out
    except Exception as e:  # police cassée, emoji non supporté…
        log.warning("emoji « %s » ignoré : %s", emoji, e)
        return None
