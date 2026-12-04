from pathlib import Path

from shortsfactory.captions import build_timeline, chunk_words, make_ass, _ass_time, TimedWord
from shortsfactory.tts import LineAudio, WordTiming, align_boundaries_to_text, even_word_timings, split_words


def la(speaker, text, scene, dur):
    return LineAudio(speaker, text, scene, Path("x.mp3"), dur, even_word_timings(text, dur))


def test_even_word_timings_cover_duration_in_order():
    w = even_word_timings("Bonjour tout le monde, ça va ?", 3.0)
    assert w[0].start == 0 and abs(w[-1].end - 3.0) < 1e-6
    assert all(a.end <= b.start + 1e-9 for a, b in zip(w, w[1:]))


def test_align_boundaries_keeps_script_words():
    bounds = [WordTiming("Bon", 0.1, 0.3), WordTiming("jour", 0.3, 0.6), WordTiming("tout", 0.7, 1.0)]
    out = align_boundaries_to_text("Bonjour tout", bounds, 1.2)
    assert [w.text for w in out] == ["Bonjour", "tout"]
    assert out[0].start >= 0.1 and out[-1].end <= 1.0 + 1e-6


def test_timeline_scenes_are_contiguous_and_cover_total():
    lines = [la("A", "un deux trois", 0, 1.0), la("B", "quatre cinq", 0, 0.8), la("A", "six sept huit", 1, 1.2)]
    tl = build_timeline(lines)
    assert tl.scenes[0].start == 0 and abs(tl.scenes[-1].end - tl.total) < 1e-9
    assert abs(tl.scenes[0].end - tl.scenes[1].start) < 1e-9
    starts = [s for _, s in tl.lines]
    assert starts == sorted(starts)
    # le silence entre scènes est plus long qu'entre répliques d'une même scène
    assert starts[2] - (starts[1] + 0.8) > starts[1] - (starts[0] + 1.0)


def test_ass_has_highlight_hook_and_valid_times():
    tl = build_timeline([la("Narrateur", "Salut tout le monde.", 0, 1.5), la("Julie", "Coucou !", 1, 0.8)])
    ass = make_ass(tl, "Accroche test")
    assert "Style: Cap" in ass and "Accroche test" in ass
    assert ass.count("Dialogue:") >= 1 + len(tl.words)  # hook + un événement par mot
    assert "{\\c&H0000E6FF&}SALUT" in ass  # narrateur : jaune FFE600 (RVB) -> ordre BGR pour ASS
    assert "{\\c&H00FFE500&}COUCOU" in ass  # 2e locuteur : cyan, donc une couleur différente
    assert _ass_time(3661.25) == "1:01:01.25"


def test_chunking_breaks_on_punctuation_and_speaker():
    ws = [TimedWord(t, i * 0.3, i * 0.3 + 0.25, sp) for i, (t, sp) in enumerate(
        [("Oui.", "A"), ("Non", "B"), ("peut-être", "B"), ("demain", "B"), ("matin", "B")])]
    chunks = chunk_words(ws)
    assert [len(c) for c in chunks] == [1, 2, 2]


def test_split_words_glues_french_punctuation():
    assert split_words("Coucou ! Ça va ?") == ["Coucou\u00a0!", "Ça", "va\u00a0?"]
    assert split_words("Il a dit « oui » hier") == ["Il", "a", "dit", "«\u00a0oui\u00a0»", "hier"]


def test_caption_events_never_overlap_even_with_contiguous_words():
    """Régression : deux blocs de sous-titres s'affichaient 1 à 2 images en même temps quand les mots s'enchaînaient
    sans silence (cas courant avec les horodatages ElevenLabs)."""
    import re

    from shortsfactory.captions import TimedWord, Timeline, make_ass

    words, t = [], 0.2
    for txt in "le projet avance très bien. oui donc on continue comme ça jusqu'à demain".split():
        words.append(TimedWord(txt, t, t + 0.30, "Julien"))  # fin d'un mot = début du suivant
        t += 0.30
    tl = Timeline(scenes=[], lines=[], words=words, total=t + 0.8, speakers=["Julien"])
    ass = make_ass(tl, "")
    def secs(s):
        h, m, rest = s.split(":")
        return int(h) * 3600 + int(m) * 60 + float(rest)

    events = [(secs(m.group(1)), secs(m.group(2))) for m in re.finditer(r"Dialogue: 0,([\d:.]+),([\d:.]+),", ass)]
    assert len(events) == len(words)
    for (s1, e1), (s2, e2) in zip(events, events[1:]):
        assert e1 <= s2 + 0.011, (e1, s2)  # tolérance : arrondi au centième d'ASS
