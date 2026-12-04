from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from shortsfactory.config import Settings
from shortsfactory.demo import demo_script
from shortsfactory.models import Topic
from shortsfactory.publisher import AyrsharePublisher, DryRunPublisher, PublishRequest, build_caption
from shortsfactory.scheduler import elapsed_fraction, is_active, plan_jobs

TZ = ZoneInfo("Europe/Paris")


def jobs(hour, posted, trends, **kw):
    args = dict(
        now_local=datetime(2026, 12, 4, hour, 0, tzinfo=TZ), used_today=posted, new_trends=trends,
        evergreen=lambda: Topic("evergreen", "e"), cap=12, min_per_day=6, max_per_cycle=2, start_hour=7, end_hour=23,
    )
    args.update(kw)
    return plan_jobs(**args)


def test_active_window_and_fraction():
    assert not is_active(datetime(2026, 12, 4, 3, tzinfo=TZ), 7, 23)
    assert is_active(datetime(2026, 12, 4, 7, tzinfo=TZ), 7, 23)
    assert elapsed_fraction(datetime(2026, 12, 4, 15, tzinfo=TZ), 7, 23) == 0.5


def test_trends_come_first_and_respect_cycle_limit():
    t = [Topic("trend", str(i)) for i in range(5)]
    out = jobs(12, 0, t)
    assert [x.title for x in out] == ["0", "1"]


def test_evergreen_fills_deficit_only():
    assert [x.kind for x in jobs(15, 0, [])] == ["evergreen", "evergreen"]  # cible 3 à mi-journée, max 2/cycle
    assert jobs(15, 3, []) == []  # rythme tenu : on n'ajoute rien


def test_cap_and_night_stop_everything():
    t = [Topic("trend", "x")]
    assert jobs(12, 12, t) == []
    assert jobs(3, 0, t) == []
    assert len(jobs(12, 11, [Topic("trend", "a"), Topic("trend", "b")])) == 1


def test_build_caption_limits_and_credit():
    s = Settings()
    cap = build_caption(demo_script(), ["a1", "b2"], ["Jo / Pexels"], s)
    assert cap.endswith("#a1 #b2") and "Images : Pexels" in cap
    assert "Images" not in build_caption(demo_script(), [], [], s)


def test_ayrshare_body_has_platform_options():
    p = AyrsharePublisher("k", ai_label=True)
    body = p.build_body(PublishRequest(Path("v.mp4"), "T" * 150, "cap", ("tiktok", "instagram", "youtube")), "https://u/v.mp4")
    assert body["mediaUrls"] == ["https://u/v.mp4"] and body["isVideo"] is True
    assert body["youTubeOptions"] == {"title": "T" * 100, "shorts": True, "madeForKids": False}
    assert body["tikTokOptions"]["isAIGenerated"] is True
    assert body["instagramOptions"]["isAIGenerated"] is True
    only_yt = p.build_body(PublishRequest(Path("v.mp4"), "t", "c", ("youtube",)), "u")
    assert "tikTokOptions" not in only_yt


def test_ayrshare_publish_flow_with_mocked_http(monkeypatch, tmp_path):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    seen = {}

    def fake_get(url, **kw):
        seen["get"] = (url, kw["params"])
        return httpx.Response(200, json={"uploadUrl": "https://s3/up", "contentType": "video/mp4", "accessUrl": "https://cdn/v.mp4"}, request=httpx.Request("GET", url))

    def fake_put(url, **kw):
        seen["put"] = (url, kw["headers"])
        return httpx.Response(200, request=httpx.Request("PUT", url))

    def fake_post(url, **kw):
        seen["post"] = kw["json"]
        return httpx.Response(200, json={"status": "success", "id": "abc", "postIds": [{"platform": "tiktok"}]}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "get", fake_get)
    monkeypatch.setattr(httpx, "put", fake_put)
    monkeypatch.setattr(httpx, "post", fake_post)
    res = AyrsharePublisher("k").publish(PublishRequest(video, "t", "c", ("tiktok",)))
    assert res.ok and res.post_id == "abc"
    assert seen["get"][1] == {"fileName": "v.mp4", "contentType": "mp4"}
    assert seen["put"][1]["Content-Type"] == "video/mp4"
    assert seen["post"]["mediaUrls"] == ["https://cdn/v.mp4"]


def test_ayrshare_partial_errors_are_failures(monkeypatch, tmp_path):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    monkeypatch.setattr(httpx, "get", lambda url, **kw: httpx.Response(200, json={"uploadUrl": "u", "contentType": "video/mp4", "accessUrl": "a"}, request=httpx.Request("GET", url)))
    monkeypatch.setattr(httpx, "put", lambda url, **kw: httpx.Response(200, request=httpx.Request("PUT", url)))
    monkeypatch.setattr(httpx, "post", lambda url, **kw: httpx.Response(200, json={"status": "error", "errors": [{"platform": "tiktok", "message": "x"}]}, request=httpx.Request("POST", url)))
    res = AyrsharePublisher("k").publish(PublishRequest(video, "t", "c", ("tiktok",)))
    assert not res.ok and "tiktok" in res.error


def test_dryrun_copies_video_and_metadata(tmp_path):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    r = DryRunPublisher(tmp_path / "out").publish(PublishRequest(video, "Mon titre", "cap", ("tiktok",)))
    assert r.ok and list((tmp_path / "out").glob("*.mp4")) and list((tmp_path / "out").glob("*.json"))
