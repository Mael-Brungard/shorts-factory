"""Montage final : scènes verticales 1080x1920 + voix + musique + sous-titres incrustés."""
from __future__ import annotations

import random
from dataclasses import dataclass
from pathlib import Path

from .captions import Timeline, build_timeline, make_ass
from .config import Settings
from .models import Script
from .tts import TTSProvider, concat_voice_track, synthesize_script
from .util import ffmpeg, log, probe_duration
from .visuals import NullStock, StockProvider, emoji_png, make_gradient

MAX_DURATION = 59.0  # secondes : reste sous la limite des 60 s de tous les formats courts
MUSIC_EXT = {".mp3", ".wav", ".m4a", ".ogg", ".aac"}


class TooLongError(RuntimeError):
    pass


@dataclass
class RenderResult:
    path: Path
    duration: float
    credits: list[str]
    timeline: Timeline
    thumb: Path | None = None


def pick_music(assets_dir: Path, rng: random.Random) -> Path | None:
    folder = assets_dir / "music"
    tracks = [p for p in folder.glob("*") if p.suffix.lower() in MUSIC_EXT] if folder.exists() else []
    return rng.choice(tracks) if tracks else None


def _render_scene(bg: Path, bg_duration: float, duration: float, emoji: Path | None, out: Path, rng: random.Random) -> None:
    vf = (
        "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1,fps=30,"
        "eq=brightness=-0.07:saturation=1.1"
    )
    args: list[str] = []
    max_skip = max(bg_duration - duration - 0.2, 0.0)
    if max_skip > 0.5:
        args += ["-ss", f"{rng.uniform(0, max_skip):.2f}"]
    args += ["-stream_loop", "-1", "-i", str(bg)]
    if emoji:
        args += ["-loop", "1", "-framerate", "30", "-t", f"{duration:.3f}", "-i", str(emoji)]
        fc = (
            f"[0:v]{vf}[bg];"
            f"[1:v]format=rgba,fade=t=in:st=0.12:d=0.25:alpha=1[em];"
            f"[bg][em]overlay=(W-w)/2:540:shortest=1,format=yuv420p[v]"
        )
        args += ["-filter_complex", fc, "-map", "[v]"]
    else:
        args += ["-vf", f"{vf},format=yuv420p"]
    args += ["-t", f"{duration:.3f}", "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", str(out)]
    ffmpeg(args, what="scène")


def render_short(
    script: Script,
    settings: Settings,
    tts: TTSProvider,
    stock: StockProvider | None,
    workdir: Path,
    out_path: Path,
    rng: random.Random | None = None,
) -> RenderResult:
    rng = rng or random.Random()
    stock = stock or NullStock()
    workdir.mkdir(parents=True, exist_ok=True)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # 1. voix + chronologie
    lines = synthesize_script(script, settings, tts, workdir)
    tl = build_timeline(lines)
    if tl.total > MAX_DURATION:
        raise TooLongError(f"short de {tl.total:.1f}s (max {MAX_DURATION:.0f}s)")
    voice = workdir / "voice.wav"
    concat_voice_track(tl.lines, tl.total, voice, workdir)

    # 2. scènes
    used: set[str] = set()
    credits: list[str] = []
    scene_files: list[Path] = []
    for st in tl.scenes:
        sc = script.scenes[st.index]
        clip = None
        try:
            clip = stock.fetch(sc.visual_query, used)
        except Exception as e:  # une scène sans archive ne doit pas bloquer le short
            log.warning("archive indisponible pour « %s » : %s", sc.visual_query, e)
        if clip:
            used.add(clip.id)
            if clip.credit not in credits:
                credits.append(clip.credit)
            bg, bg_dur = clip.path, clip.duration
        else:
            bg = make_gradient(workdir / f"grad_{st.index}.mp4", st.duration + 0.5, seed=rng.randrange(1000))
            bg_dur = st.duration + 0.5
        emoji = emoji_png(sc.emoji, workdir / f"emoji_{st.index}.png")
        out = workdir / f"scene_{st.index:02d}.mp4"
        _render_scene(bg, bg_dur, st.duration, emoji, out, rng)
        scene_files.append(out)

    concat_list = workdir / "scenes.txt"
    concat_list.write_text("".join(f"file '{p.resolve()}'\n" for p in scene_files), encoding="utf-8")
    visuals = workdir / "visuals.mp4"
    ffmpeg(["-f", "concat", "-safe", "0", "-i", str(concat_list), "-c", "copy", str(visuals)], what="assemblage des scènes")

    # 3. sous-titres + mixage final
    (workdir / "captions.ass").write_text(
        make_ass(tl, script.hook_text, font=settings.caption_font, uppercase=settings.caption_uppercase),
        encoding="utf-8",
    )
    fonts_dir = (settings.assets_dir / "fonts").resolve()
    ass_filter = "ass=captions.ass" + (f":fontsdir={fonts_dir}" if fonts_dir.exists() else "")
    music = pick_music(settings.assets_dir, rng)
    total = tl.total

    args = ["-i", str(visuals.resolve()), "-i", str(voice.resolve())]
    if music:
        args += ["-stream_loop", "-1", "-i", str(music.resolve())]
        fc = (
            f"[0:v]{ass_filter}[v];"
            f"[2:a]volume={settings.music_volume},afade=t=in:d=1,afade=t=out:st={max(total - 1.5, 0):.2f}:d=1.5[m];"
            f"[1:a][m]amix=inputs=2:duration=first:normalize=0[a]"
        )
    else:
        fc = f"[0:v]{ass_filter}[v];[1:a]anull[a]"
    args += [
        "-filter_complex", fc, "-map", "[v]", "-map", "[a]", "-t", f"{total:.3f}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", "-r", "30",
        "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-movflags", "+faststart",
        str(out_path.resolve()),
    ]
    ffmpeg(args, what="rendu final", cwd=workdir)
    dur = probe_duration(out_path)
    thumb: Path | None = out_path.with_suffix(".jpg")
    try:  # miniature pour l'interface admin (image à 1 s : le bandeau d'accroche et l'emoji sont visibles)
        ffmpeg(["-ss", "1.0", "-i", str(out_path), "-frames:v", "1", "-vf", "scale=360:-2", "-q:v", "4", str(thumb)], what="miniature")
    except Exception as e:
        log.warning("miniature impossible : %s", e)
        thumb = None
    log.info("short rendu : %s (%.1fs, %d scènes)", out_path.name, dur, len(tl.scenes))
    return RenderResult(out_path, dur, credits, tl, thumb)
