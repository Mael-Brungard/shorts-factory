from datetime import datetime, timedelta, timezone

from shortsfactory.trends import (
    EVERGREEN, SEASONAL, Trend, is_blocked, parse_feed, parse_traffic, pick_evergreen, select_fresh_trends,
)

FEED = """<?xml version="1.0" encoding="UTF-8"?>
<rss xmlns:ht="https://trends.google.com/trending/rss" version="2.0"><channel><title>Daily Search Trends</title>
<item><title>coupe du monde</title><ht:approx_traffic>200K+</ht:approx_traffic>
<pubDate>Fri, 04 Dec 2026 10:00:00 +0100</pubDate>
<ht:news_item><ht:news_item_title>Le tirage au sort a lieu ce soir</ht:news_item_title><ht:news_item_url>https://x</ht:news_item_url></ht:news_item>
</item>
<item><title>décès acteur</title><ht:approx_traffic>500K+</ht:approx_traffic><pubDate>Fri, 04 Dec 2026 11:00:00 +0100</pubDate></item>
<item><title>vieux sujet</title><ht:approx_traffic>1M+</ht:approx_traffic><pubDate>Wed, 02 Dec 2026 11:00:00 +0100</pubDate></item>
</channel></rss>"""


def test_parse_traffic():
    assert parse_traffic("50K+") == 50_000
    assert parse_traffic("2M+") == 2_000_000
    assert parse_traffic("5,000+") == 5_000
    assert parse_traffic("500+") == 500
    assert parse_traffic(None) == 0
    assert parse_traffic("n/a") == 0


def test_parse_feed_extracts_fields():
    trends = parse_feed(FEED)
    assert [t.title for t in trends] == ["coupe du monde", "décès acteur", "vieux sujet"]
    assert trends[0].traffic == 200_000
    assert trends[0].news == ["Le tirage au sort a lieu ce soir"]
    assert trends[0].published is not None


def test_select_filters_blocked_and_old():
    now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone(timedelta(hours=1)))
    topics = select_fresh_trends(
        parse_feed(FEED), blocked=("décès",), max_age_hours=12, now=now.astimezone(timezone.utc)
    )
    assert [t.title for t in topics] == ["coupe du monde"]
    assert topics[0].hashtag == "coupedumonde"
    assert "tirage" in topics[0].context


def test_is_blocked_case_insensitive():
    assert is_blocked("Un ATTENTAT à Paris", ("attentat",))
    assert not is_blocked("une chouette soirée", ("attentat",))


def test_pick_evergreen_avoids_recent_and_uses_season():
    recent = set(EVERGREEN[:-1])
    topic = pick_evergreen(recent, month=3)
    assert topic.kind == "evergreen" and topic.title == EVERGREEN[-1]
    assert pick_evergreen(set(), month=12).title in SEASONAL[12] + EVERGREEN
