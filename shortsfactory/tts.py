"""Synthèse vocale avec timing mot à mot (pour les sous-titres karaoké)."""
from __future__ import annotations

import asyncio
import re
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from .config import Settings
from .elevenlabs import ElevenLabsClient, ensure_credits, get_client
from .models import NARRATOR, VOICE_TYPES, Script
from .util import ConfigError, ffmpeg, log, probe_duration

TICKS_PER_SECOND = 10_000_000  # edge-tts exprime les offsets en unités de 100 ns


@dataclass
class WordTiming:
    text: str
    start: float  # secondes, relatif au début de la réplique
    end: float


@dataclass
class LineAudio:
    speaker: str
    text: str
    scene_index: int
    path: Path
    duration: float
    words: list[WordTiming] = field(default_factory=list)


class TTSProvider(Protocol):
    def synth(self, text: str, voice: str, out_path: Path) -> tuple[float, list[WordTiming]]: ...


_ORPHAN_AFTER = re.compile(r"^[!?;:»…]+$")
NBSP = "\u00a0"


def group_tokens(tokens: list[str]) -> list[tuple[str, list[int]]]:
    """Regroupe les jetons en mots d'affichage : la ponctuation isolée du français (« ! », « ? », « » »)
    reste collée au mot précédent, et « « » au mot suivant, pour ne pas clignoter seule à l'écran.
    Renvoie (texte affiché, indices des jetons d'origine)."""
    out: list[tuple[str, list[int]]] = []
    pending: list[int] = []
    for i, tok in enumerate(tokens):
        if tok == "«":
            pending.append(i)
            continue
        if _ORPHAN_AFTER.match(tok) and out:
            disp, idxs = out[-1]
            out[-1] = (disp + NBSP + tok, idxs + [i])
            continue
        prefix = "".join(tokens[j] + NBSP for j in pending)
        out.append((prefix + tok, [*pending, i]))
        pending = []
    if pending:
        out.append(("".join(tokens[j] for j in pending), pending))
    return out


def split_words(text: str) -> list[str]:
    return [disp for disp, _ in group_tokens(text.split())]


def words_from_char_alignment(alignment: dict) -> list[WordTiming]:
    """Convertit le timing par caractère d'ElevenLabs en timing par mot d'affichage."""
    chars = alignment.get("characters") or []
    starts = alignment.get("character_start_times_seconds") or []
    ends = alignment.get("character_end_times_seconds") or []
    tokens: list[tuple[str, float, float]] = []
    cur, t0, t1 = "", 0.0, 0.0
    for ch, a, b in zip(chars, starts, ends):
        if ch.isspace():
            if cur:
                tokens.append((cur, t0, t1))
                cur = ""
            continue
        if not cur:
            t0 = float(a)
        cur += ch
        t1 = float(b)
    if cur:
        tokens.append((cur, t0, t1))
    out: list[WordTiming] = []
    for disp, idxs in group_tokens([t[0] for t in tokens]):
        out.append(WordTiming(disp, tokens[idxs[0]][1], tokens[idxs[-1]][2]))
    return out


def even_word_timings(text: str, duration: float) -> list[WordTiming]:
    """Répartit les mots sur la durée, proportionnellement à leur longueur (repli sans timing natif)."""
    words = split_words(text)
    if not words:
        return []
    weights = [max(len(re.sub(r"\W", "", w)), 1) + (2 if re.search(r"[.,;:!?…]$", w) else 0) for w in words]
    total = sum(weights)
    out: list[WordTiming] = []
    t = 0.0
    for w, wt in zip(words, weights):
        d = duration * wt / total
        out.append(WordTiming(w, t, t + d))
        t += d
    return out


def align_boundaries_to_text(text: str, boundaries: list[WordTiming], duration: float) -> list[WordTiming]:
    """Les frontières renvoyées par le moteur peuvent découper autrement que `text.split()`.
    On garde les mots du script (affichage fidèle) et on projette les timings dessus."""
    words = split_words(text)
    if not boundaries:
        return even_word_timings(text, duration)
    if len(boundaries) == len(words):
        return [WordTiming(w, b.start, b.end) for w, b in zip(words, boundaries)]
    # nombre différent : on répartit proportionnellement entre le premier début et la dernière fin
    start, end = boundaries[0].start, boundaries[-1].end
    scaled = even_word_timings(text, max(end - start, 0.01))
    return [WordTiming(w.text, w.start + start, w.end + start) for w in scaled]


class EdgeTTS:
    """Voix neuronales Microsoft Edge via le paquet `edge-tts` (gratuit, API non officielle)."""

    def __init__(self, rate: str = "+0%"):
        self.rate = rate

    def synth(self, text: str, voice: str, out_path: Path) -> tuple[float, list[WordTiming]]:
        import edge_tts  # import tardif : inutile pour les tests/le mode fake

        async def _run() -> list[WordTiming]:
            comm = edge_tts.Communicate(text, voice, rate=self.rate, boundary="WordBoundary")
            audio = bytearray()
            bounds: list[WordTiming] = []
            async for chunk in comm.stream():
                if chunk["type"] == "audio":
                    audio.extend(chunk["data"])
                elif chunk["type"] == "WordBoundary":
                    s = chunk["offset"] / TICKS_PER_SECOND
                    bounds.append(WordTiming(chunk["text"], s, s + chunk["duration"] / TICKS_PER_SECOND))
            if not audio:
                raise RuntimeError(f"edge-tts n'a renvoyé aucun audio pour la voix {voice}")
            out_path.write_bytes(bytes(audio))
            return bounds

        last: Exception | None = None
        for attempt in range(3):
            try:
                bounds = asyncio.run(_run())
                dur = probe_duration(out_path)
                return dur, align_boundaries_to_text(text, bounds, dur)
            except Exception as e:  # réseau, quota, voix indisponible…
                last = e
                log.warning("edge-tts tentative %d/3 échouée : %s", attempt + 1, e)
        raise RuntimeError(f"edge-tts indisponible : {last}")


class ElevenLabsTTS:
    """Voix ElevenLabs avec timing par caractère -> sous-titres karaoké parfaitement synchronisés."""

    def __init__(self, client: ElevenLabsClient, s: Settings):
        self.client, self.s = client, s

    def synth(self, text: str, voice: str, out_path: Path) -> tuple[float, list[WordTiming]]:
        audio, alignment = self.client.tts_with_timestamps(
            text,
            voice,
            model=self.s.elevenlabs_model,
            stability=self.s.eleven_stability,
            similarity=self.s.eleven_similarity,
            style=self.s.eleven_style,
            speed=self.s.eleven_speed,
            language=self.s.language,
        )
        out_path.write_bytes(audio)
        dur = probe_duration(out_path)
        words = words_from_char_alignment(alignment) if alignment else []
        # garde-fou : un timing absent ou incohérent avec la durée réelle -> répartition proportionnelle
        if not words or words[-1].end > dur + 1.0 or words[-1].end < dur * 0.5:
            words = even_word_timings(text, dur)
        return dur, words


class FakeTTS:
    """Voix factice (silence) pour les tests et la démo hors ligne : ~0,36 s par mot."""

    def synth(self, text: str, voice: str, out_path: Path) -> tuple[float, list[WordTiming]]:
        dur = max(0.6, 0.36 * len(text.split()))
        ffmpeg(
            ["-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono", "-t", f"{dur:.3f}", "-c:a", "libmp3lame", str(out_path)],
            what="voix factice",
        )
        return probe_duration(out_path), even_word_timings(text, dur)


def make_tts(settings: Settings) -> TTSProvider:
    if settings.tts_provider == "fake":
        return FakeTTS()
    if settings.tts_provider == "edge":
        return EdgeTTS(rate=settings.tts_rate)
    if settings.tts_provider == "elevenlabs":
        if not settings.elevenlabs_api_key:
            raise ConfigError("ELEVENLABS_API_KEY manquante (à renseigner dans le fichier .env)")
        return ElevenLabsTTS(get_client(settings.elevenlabs_api_key), settings)
    raise ConfigError(f"TTS_PROVIDER inconnu : {settings.tts_provider}")


def _assign_eleven(script: Script, s: Settings) -> dict[str, str]:
    pools = {t: s.eleven_pool(t) for t in VOICE_TYPES}
    everything = [v for t in VOICE_TYPES for v in pools[t]]
    narrator = s.eleven_voice_narrator.strip() or (pools["homme"] or everything or [""])[0]
    if not narrator:
        raise ConfigError("Aucune voix ElevenLabs configurée : choisis-les dans Réglages > Voix.")
    mapping = {NARRATOR: narrator}
    used = {narrator}
    for ch in script.characters:
        pool = pools.get(ch.voice, [])
        candidates = pool + [v for v in everything if v not in pool] + [narrator]
        pick = next((v for v in candidates if v not in used), candidates[0])
        mapping[ch.name] = pick
        used.add(pick)
    return mapping


def assign_voices(script: Script, settings: Settings) -> dict[str, str]:
    """Associe chaque personnage à une voix distincte selon son type (homme/femme/enfant)."""
    if settings.tts_provider == "elevenlabs":
        return _assign_eleven(script, settings)
    mapping = {NARRATOR: settings.narrator_voice}
    used: set[str] = {settings.narrator_voice}
    for ch in script.characters:
        pool = list(settings.voices.get(ch.voice) or settings.voices["homme"])
        pick = next((v for v in pool if v not in used), pool[0])
        mapping[ch.name] = pick
        used.add(pick)
    return mapping


def synthesize_script(script: Script, settings: Settings, tts: TTSProvider, workdir: Path) -> list[LineAudio]:
    voices = assign_voices(script, settings)
    if settings.tts_provider == "elevenlabs":
        chars = sum(len(ln.text) for ln in script.lines())
        ensure_credits(settings.elevenlabs_api_key, settings.elevenlabs_model, chars, settings.eleven_min_credits)
    audio_dir = workdir / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    out: list[LineAudio] = []
    n = 0
    for si, scene in enumerate(script.scenes):
        for ln in scene.lines:
            path = audio_dir / f"line_{n:03d}.mp3"
            voice = voices.get(ln.speaker, settings.narrator_voice)
            dur, words = tts.synth(ln.text, voice, path)
            out.append(LineAudio(ln.speaker, ln.text, si, path, dur, words))
            n += 1
    return out


def concat_voice_track(timed_lines: list[tuple[LineAudio, float]], total: float, out_wav: Path, workdir: Path) -> None:
    """Assemble les répliques à leurs instants de début dans un seul WAV mono 44,1 kHz."""
    rate = 44100
    frames = bytearray(b"\x00\x00" * int(total * rate))
    for i, (la, start) in enumerate(timed_lines):
        tmp = workdir / f"pcm_{i:03d}.wav"
        ffmpeg(["-i", str(la.path), "-ac", "1", "-ar", str(rate), "-c:a", "pcm_s16le", str(tmp)], what="décodage voix")
        with wave.open(str(tmp), "rb") as w:
            pcm = w.readframes(w.getnframes())
        off = int(start * rate) * 2
        end = min(off + len(pcm), len(frames))
        frames[off:end] = pcm[: end - off]
    with wave.open(str(out_wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))
