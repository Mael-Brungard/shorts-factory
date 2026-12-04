"""Chronologie du short et sous-titres ASS « karaoké » (mot actif surligné, couleur par personnage)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .models import NARRATOR
from .tts import LineAudio

HIGHLIGHTS = ["FFE600", "00E5FF", "FF5CCB", "7CFF6B"]  # RVB ; le narrateur prend le premier


@dataclass
class TimedWord:
    text: str
    start: float
    end: float
    speaker: str


@dataclass
class SceneTiming:
    index: int
    start: float
    end: float

    @property
    def duration(self) -> float:
        return self.end - self.start


@dataclass
class Timeline:
    scenes: list[SceneTiming]
    lines: list[tuple[LineAudio, float]]  # (audio, instant de début)
    words: list[TimedWord]
    total: float
    speakers: list[str] = field(default_factory=list)


def build_timeline(
    lines: list[LineAudio],
    *,
    gap: float = 0.14,
    scene_gap: float = 0.30,
    lead_in: float = 0.15,
    tail: float = 0.8,
) -> Timeline:
    """Place chaque réplique dans le temps et découpe les scènes sans trou entre elles."""
    t = lead_in
    placed: list[tuple[LineAudio, float]] = []
    prev_scene = None
    for la in lines:
        if prev_scene is not None:
            t += gap if la.scene_index == prev_scene else scene_gap
        placed.append((la, t))
        t += la.duration
        prev_scene = la.scene_index
    total = t + tail

    # bornes de scènes : milieu du silence entre deux scènes
    scene_ids: list[int] = []
    for la, _ in placed:
        if la.scene_index not in scene_ids:
            scene_ids.append(la.scene_index)
    first_start = {s: min(st for la, st in placed if la.scene_index == s) for s in scene_ids}
    last_end = {s: max(st + la.duration for la, st in placed if la.scene_index == s) for s in scene_ids}
    bounds = [0.0]
    for a, b in zip(scene_ids, scene_ids[1:]):
        bounds.append((last_end[a] + first_start[b]) / 2)
    bounds.append(total)
    scenes = [SceneTiming(s, bounds[i], bounds[i + 1]) for i, s in enumerate(scene_ids)]

    words: list[TimedWord] = []
    speakers: list[str] = []
    for la, start in placed:
        if la.speaker not in speakers:
            speakers.append(la.speaker)
        for w in la.words:
            words.append(TimedWord(w.text, start + w.start, start + w.end, la.speaker))
    return Timeline(scenes=scenes, lines=placed, words=words, total=total, speakers=speakers)


# --------------------------------------------------------------------------
# ASS
# --------------------------------------------------------------------------
def _ass_color(rgb: str) -> str:
    r, g, b = rgb[0:2], rgb[2:4], rgb[4:6]
    return f"&H00{b}{g}{r}&"


def _ass_time(t: float) -> str:
    t = max(t, 0.0)
    cs = int(round(t * 100))
    h, rem = divmod(cs, 360000)
    m, rem = divmod(rem, 6000)
    s, c = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{c:02d}"


def _escape(text: str) -> str:
    return text.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ")


def chunk_words(words: list[TimedWord], max_words: int = 3, max_chars: int = 18) -> list[list[TimedWord]]:
    chunks: list[list[TimedWord]] = []
    cur: list[TimedWord] = []
    for w in words:
        if cur and (w.speaker != cur[-1].speaker or len(cur) >= max_words or sum(len(x.text) + 1 for x in cur) + len(w.text) > max_chars):
            chunks.append(cur)
            cur = []
        cur.append(w)
        if re.search(r"[.!?…:;]$", w.text):
            chunks.append(cur)
            cur = []
    if cur:
        chunks.append(cur)
    return chunks


def make_ass(
    timeline: Timeline,
    hook_text: str,
    *,
    font: str = "Montserrat",
    uppercase: bool = True,
    size: tuple[int, int] = (1080, 1920),
) -> str:
    w, h = size
    colors = {sp: HIGHLIGHTS[i % len(HIGHLIGHTS)] for i, sp in enumerate(timeline.speakers)}
    if NARRATOR in colors:
        colors[NARRATOR] = HIGHLIGHTS[0]

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {w}
PlayResY: {h}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding
Style: Cap,{font},84,&H00FFFFFF&,&H00FFFFFF&,&H00000000&,&H00000000&,-1,0,0,0,100,100,0,0,1,9,2,2,70,70,560,1
Style: Hook,{font},68,&H00FFFFFF&,&H00FFFFFF&,&H40000000&,&H40000000&,-1,0,0,0,100,100,0,0,3,18,0,8,90,90,300,1

[Events]
Format: Layer,Start,End,Name,Style,MarginL,MarginR,MarginV,Effect,Text
"""
    events: list[str] = []
    if hook_text.strip():
        end = min(3.2, timeline.total)
        events.append(
            f"Dialogue: 1,{_ass_time(0)},{_ass_time(end)},Hook,Hook,0,0,0,,{{\\fad(150,250)}}{_escape(hook_text.strip())}"
        )

    chunks = chunk_words(timeline.words)
    for ci, chunk in enumerate(chunks):
        next_start = chunks[ci + 1][0].start if ci + 1 < len(chunks) else timeline.total
        hl = _ass_color(colors.get(chunk[0].speaker, HIGHLIGHTS[0]))
        shown = [_escape(x.text.upper() if uppercase else x.text) for x in chunk]
        for wi, word in enumerate(chunk):
            start = word.start
            if wi + 1 < len(chunk):
                end = chunk[wi + 1].start
            else:
                end = min(word.end + 0.18, next_start)  # jamais au-delà du bloc suivant : pas de chevauchement
            end = max(end, start + 0.02)
            parts = []
            for j, txt in enumerate(shown):
                parts.append(f"{{\\c{hl}}}{txt}{{\\c&H00FFFFFF&}}" if j == wi else txt)
            pop = "{\\fscx90\\fscy90\\t(0,90,\\fscx100\\fscy100)}" if wi == 0 else ""
            events.append(f"Dialogue: 0,{_ass_time(start)},{_ass_time(end)},Cap,Cap,0,0,0,,{pop}{' '.join(parts)}")
    return header + "\n".join(events) + "\n"
