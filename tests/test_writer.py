from types import SimpleNamespace

import pytest

from shortsfactory.config import Settings
from shortsfactory.demo import demo_script
from shortsfactory.models import Topic
from shortsfactory.writer import ScriptError, Writer, final_hashtags, validate_script

S = Settings()


def test_demo_script_is_valid():
    validate_script(demo_script().to_dict(), S)


def test_rejects_unknown_speaker_and_word_count():
    d = demo_script().to_dict()
    d["scenes"][0]["lines"][0]["speaker"] = "Inconnu"
    with pytest.raises(ScriptError, match="inconnu"):
        validate_script(d, S)
    d = demo_script().to_dict()
    d["scenes"] = d["scenes"][:3]
    d["scenes"][0]["lines"] = d["scenes"][0]["lines"][:1]
    with pytest.raises(ScriptError, match="mots parlés"):
        validate_script(d, S)


def test_rejects_hashtag_in_dialogue():
    d = demo_script().to_dict()
    d["scenes"][0]["lines"][0]["text"] += " #wifi"
    with pytest.raises(ScriptError, match="hashtag"):
        validate_script(d, S)


def test_final_hashtags_trend_first_capped_and_deduped():
    sc = demo_script()
    sc.hashtags = ["Visio", "bureau", "humour", "wifi", "télétravail", "extra"]
    tags = final_hashtags(sc, Topic("trend", "Coupe du Monde", hashtag="coupedumonde"), S)
    assert tags[0] == "coupedumonde"
    assert len(tags) == S.max_hashtags == 5
    assert len(set(tags)) == len(tags)


class FakeClient:
    """Imite client.messages.create : renvoie une sortie d'outil prédéfinie par appel."""

    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.calls = []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kw):
        self.calls.append(kw)
        name = kw["tool_choice"]["name"]
        block = SimpleNamespace(type="tool_use", name=name, input=self.outputs.pop(0))
        return SimpleNamespace(content=[block])


def test_write_retries_with_feedback_then_succeeds():
    bad = demo_script().to_dict()
    bad["scenes"] = bad["scenes"][:2]
    client = FakeClient([bad, demo_script().to_dict()])
    w = Writer(S, client=client)
    script = w.write(Topic("evergreen", "le Wi-Fi"), [], [])
    assert script.title.startswith("Quand le Wi-Fi")
    assert len(client.calls) == 2
    assert "refusée" in client.calls[1]["messages"][0]["content"]
    assert client.calls[0]["tool_choice"] == {"type": "tool", "name": "submit_short"}


def test_write_gives_up_after_three_failures():
    bad = demo_script().to_dict()
    bad["scenes"] = []
    w = Writer(S, client=FakeClient([bad, bad, bad]))
    with pytest.raises(ScriptError):
        w.write(Topic("evergreen", "x"), [], [])


def test_punch_up_falls_back_to_original_on_invalid():
    bad = demo_script().to_dict()
    bad["scenes"] = []
    w = Writer(S, client=FakeClient([bad]))
    orig = demo_script()
    assert w.punch_up(orig, Topic("evergreen", "x")) is orig


def test_triage_keeps_usable_with_angle():
    topics = [Topic("trend", "a"), Topic("trend", "b"), Topic("trend", "c")]
    out = {"verdicts": [{"index": 0, "usable": True, "angle": "rire du bug"}, {"index": 1, "usable": False}, {"index": 2, "usable": True}]}
    kept = Writer(S, client=FakeClient([out])).triage(topics)
    assert [t.title for t in kept] == ["a"] and kept[0].angle == "rire du bug"


def test_moderate_parses_verdict():
    v = Writer(S, client=FakeClient([{"safe": False, "reasons": "moquerie"}])).moderate(demo_script(), Topic("trend", "x"))
    assert v.safe is False and v.reasons == "moquerie"


def test_system_prompt_formats_without_error():
    assert "{" not in Writer(S, client=FakeClient([]))._system()
