import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app import detect, rss
from app.config import settings
from app.detect import detect_new, parse_duration
from app.state import State
from app.youtube import ForbiddenError, NotFoundError, QuotaExceededError, QuotaMeter, RateLimitedError, RealYouTube
from tests.test_auth import FakeService, http_error

FIXTURE = Path(__file__).parent / "fixtures" / "channel_feed.xml"
CH = "UCaaaaaaaaaaaaaaaaaaaaaa"
UPLOADS = "UU" + CH[2:]
NOW = datetime(2026, 10, 30, 9, 0, tzinfo=timezone.utc)
# when the tests' already-known channels had their first run: before every upload date the fixtures use, because a
# known channel only files uploads from after its first run
KNOWN_SINCE = datetime(2026, 10, 1, tzinfo=timezone.utc)


def feed_xml(ch, ids, published=None):
    """published: video id -> ISO time; ids not in it get a day in mid October 2026."""
    published = published or {}
    entries = "".join(
        f"<entry><yt:videoId>{v}</yt:videoId><yt:channelId>{ch}</yt:channelId><title>t {v}</title>"
        f"<published>{published.get(v, f'2026-10-{10 + n:02d}T00:00:00+00:00')}</published></entry>"
        for n, v in enumerate(ids)
    )
    ns = 'xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns="http://www.w3.org/2005/Atom"'
    return f"<feed {ns}>{entries}</feed>".encode()


def video_item(vid, ch=CH, duration="PT10M", live="none"):
    return {
        "id": vid,
        "snippet": {"channelId": ch, "title": f"title {vid}", "description": "desc", "tags": ["a", "b"],
                    "categoryId": "27", "liveBroadcastContent": live, "publishedAt": "2026-10-29T12:00:00Z"},
        "contentDetails": {"duration": duration},
    }


class FakeYT:
    """Records calls; videos.list answers every id except those starting with 'gone'."""

    def __init__(self, uploads=None, durations=None, shorts=None, published=None):
        self.uploads = uploads or {}
        self.published = published or {}  # video id -> ISO upload time; a day in mid October 2026 when absent
        self.durations = durations or {}  # video id -> ISO duration; PT10M when absent
        self.shorts = shorts or {}  # channel id -> the ids in its Shorts list, or an exception to raise
        self.calls = []

    def channels_uploads_playlist(self, channel_id):
        self.calls.append(("uploads_playlist", channel_id))
        return "UU" + channel_id[2:]

    def playlist_items(self, playlist_id, max_items):
        self.calls.append(("playlist_items", playlist_id, max_items))
        return [
            {"snippet": {"title": f"t {v}",
                         "publishedAt": self.published.get(v, f"2026-10-{10 + n % 15:02d}T00:00:00+00:00")},
             "contentDetails": {"videoId": v}}
            for n, v in enumerate(self.uploads[playlist_id][:max_items])
        ]

    def videos(self, ids):
        self.calls.append(("videos", list(ids)))
        return [video_item(v, duration=self.durations.get(v, "PT10M")) for v in ids if not v.startswith("gone")]

    def shorts_ids(self, channel_id):
        self.calls.append(("shorts", channel_id))
        found = self.shorts.get(channel_id, set())
        if isinstance(found, Exception):
            raise found
        return set(found)


@pytest.fixture
def state():
    s = State()
    yield s
    s.close()


def feed_fetcher(feeds):
    """feeds: channel_id -> feed bytes, or an exception to raise."""
    def fetch(url):
        result = feeds[url.split("channel_id=")[1]]
        if isinstance(result, Exception):
            raise result
        return result
    return fetch


def run(state, yt, feeds, now=NOW, **kw):
    return detect_new(list(feeds), yt, state, lambda: now, feed_fetcher(feeds), **kw)


# --- rss ---

def test_parse_fixture_feed():
    entries = rss.parse_feed(FIXTURE.read_bytes())
    assert [e.video_id for e in entries] == ["vid00000001", "vid00000002", "vid00000003"]
    assert entries[0].title == "Newest & best"
    assert entries[0].channel_id == CH
    assert entries[0].published == datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("bad", [b"<feed", b"<feed xmlns='http://www.w3.org/2005/Atom'><entry/></feed>"])
def test_bad_feed_raises_rss_error(bad):
    with pytest.raises(rss.RssError):
        rss.parse_feed(bad)


def test_fetch_feed_builds_url_without_network():
    urls = []
    rss.fetch_feed(CH, lambda url: urls.append(url) or FIXTURE.read_bytes())
    assert urls == [f"https://www.youtube.com/feeds/videos.xml?channel_id={CH}"]


def test_fetch_url_sets_user_agent_and_timeout(monkeypatch):
    seen = {}

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, n=-1):
            return self.body[:n] if n >= 0 else self.body

        body = b"ok"

    def fake_urlopen(req, timeout):
        seen["ua"], seen["timeout"] = req.get_header("User-agent"), timeout
        return Resp()

    monkeypatch.setattr(rss.urllib.request, "urlopen", fake_urlopen)
    assert rss.fetch_url("https://example.invalid/feed") == b"ok"
    assert seen == {"ua": rss.USER_AGENT, "timeout": 15}
    assert "@" not in rss.USER_AGENT.replace("youtube-playlist-sorter", "")


def test_fetch_url_rejects_oversized_response(monkeypatch):
    class Resp:
        body = b"x" * (rss.MAX_BYTES + 1)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, n=-1):
            return self.body[:n]

    monkeypatch.setattr(rss.urllib.request, "urlopen", lambda req, timeout: Resp())
    with pytest.raises(rss.RssError, match="too large"):
        rss.fetch_url("https://example.invalid/feed")


def test_fetch_url_network_error_becomes_rss_error(monkeypatch):
    def boom(req, timeout):
        raise rss.urllib.error.URLError("offline")

    monkeypatch.setattr(rss.urllib.request, "urlopen", boom)
    with pytest.raises(rss.RssError):
        rss.fetch_url("https://example.invalid/feed")


# --- duration / shorts ---

@pytest.mark.parametrize("iso,seconds", [
    ("PT45S", 45), ("PT3M", 180), ("PT1H2M3S", 3723), ("PT1H", 3600), ("P1DT1H", 90000),
    ("P0D", 0), ("", 0), ("junk", 0),
])
def test_parse_duration(iso, seconds):
    assert parse_duration(iso) == seconds


def test_unknown_duration_is_not_a_short():
    item = video_item("v")
    del item["contentDetails"]
    assert detect.to_video(item).is_short is False
    assert detect.to_video(video_item("v", duration="garbage")).is_short is False


@pytest.mark.parametrize("duration,live", [("PT59S", "none"), ("PT3M", "none"), ("PT30S", "live"), ("P0D", "upcoming")])
def test_length_alone_does_not_make_a_short(duration, live):
    # a horizontal 2-minute video is not a Short; detect_new asks the channel's Shorts list instead
    assert detect.to_video(video_item("v", duration=duration, live=live)).is_short is False


def test_two_minute_horizontal_video_is_not_a_short(state):
    state.mark_channel_known(CH, KNOWN_SINCE)
    yt = FakeYT(durations={"v1": "PT2M", "s1": "PT50S", "long": "PT10M"}, shorts={CH: {"s1"}})
    out = run(state, yt, {CH: feed_xml(CH, ["v1", "s1", "long"])}, need_shorts=True)
    assert {v.video_id: v.is_short for v in out.videos} == {"v1": False, "s1": True, "long": False}
    assert [c for c in yt.calls if c[0] == "shorts"] == [("shorts", CH)]  # one call per channel
    assert out.errors == []


def test_shorts_list_is_not_read_when_no_node_needs_it(state):
    state.mark_channel_known(CH, KNOWN_SINCE)
    yt = FakeYT(durations={"s1": "PT50S"}, shorts={CH: {"s1"}})
    out = run(state, yt, {CH: feed_xml(CH, ["s1"])})
    assert [c for c in yt.calls if c[0] == "shorts"] == [] and out.videos[0].is_short is False


def test_shorts_list_is_only_read_for_channels_with_short_videos(state):
    other = "UCbbbbbbbbbbbbbbbbbbbbbb"
    for c in (CH, other):
        state.mark_channel_known(c, KNOWN_SINCE)
    yt = FakeYT(durations={"s1": "PT50S"}, shorts={CH: {"s1"}})
    run(state, yt, {CH: feed_xml(CH, ["s1"]), other: feed_xml(other, ["long"])}, need_shorts=True)
    assert [c for c in yt.calls if c[0] == "shorts"] == [("shorts", CH)]


def test_unreadable_shorts_list_falls_back_to_one_minute(state):
    state.mark_channel_known(CH, KNOWN_SINCE)
    yt = FakeYT(durations={"v1": "PT2M", "s1": "PT50S"}, shorts={CH: ForbiddenError("no")})
    out = run(state, yt, {CH: feed_xml(CH, ["v1", "s1"])}, need_shorts=True)
    assert {v.video_id: v.is_short for v in out.videos} == {"v1": False, "s1": True}
    assert len(out.errors) == 1 and out.errors[0][0] == CH and "60 seconds" in out.errors[0][1]


@pytest.mark.parametrize("err", [QuotaExceededError("q"), RateLimitedError("r")])
def test_quota_and_rate_errors_on_the_shorts_list_propagate(state, err):
    state.mark_channel_known(CH, KNOWN_SINCE)
    yt = FakeYT(durations={"s1": "PT50S"}, shorts={CH: err})
    with pytest.raises(type(err)):
        run(state, yt, {CH: feed_xml(CH, ["s1"])}, need_shorts=True)


def test_shorts_ids_reads_the_uush_playlist_through_real_wrapper():
    svc = FakeService(playlistItems=[{"items": [{"contentDetails": {"videoId": "s1"}}, {"contentDetails": {"videoId": "s2"}}]},
                                     http_error(404, "playlistNotFound")])
    meter = QuotaMeter()
    yt = RealYouTube(svc, meter)
    assert yt.shorts_ids(CH) == {"s1", "s2"}
    assert svc.log[0][2]["playlistId"] == "UUSH" + CH[2:] and svc.log[0][2]["maxResults"] == 50
    assert yt.shorts_ids(CH) == set()  # a channel with no Shorts has no such playlist
    assert meter.by_call == {"playlistItems.list": 2}


def test_to_video_maps_metadata():
    v = detect.to_video(video_item("abc", duration="PT10M"))
    assert (v.video_id, v.channel_id, v.title, v.description) == ("abc", CH, "title abc", "desc")
    assert v.tags == ("a", "b") and v.category_id == "27" and v.duration_seconds == 600
    assert v.published_at == datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)


# --- state ---

def test_state_filed_is_unique_per_video_and_playlist(state):
    assert state.mark_filed("v1", "PL1", NOW) is True
    assert state.mark_filed("v1", "PL1", NOW) is False
    assert state.mark_filed("v1", "PL2", NOW) is True
    assert state.is_filed("v1", "PL1") and not state.is_filed("v2", "PL1")


def test_state_quota_accumulates_per_day(state):
    state.add_quota("2026-10-30", 5)
    state.add_quota("2026-10-30", 50)
    state.add_quota("2026-10-31", 1)
    used = (state.quota_used("2026-10-30"), state.quota_used("2026-10-31"), state.quota_used("2026-11-01"))
    assert used == (55, 1, 0)


def test_state_runs_and_persistence(tmp_path):
    path = tmp_path / "state.db"
    s = State(path)
    run_id = s.start_run(NOW)
    s.finish_run(run_id, NOW, {"filed": 2})
    s.mark_seen("v1", CH, NOW)
    s.close()
    db = sqlite3.connect(path)
    row = db.execute("SELECT finished_at, summary FROM runs WHERE id = ?", (run_id,)).fetchone()
    db.close()
    assert row == (NOW.isoformat(), '{"filed": 2}')
    again = State(path)
    assert again.seen(["v1", "v2"]) == {"v1"}
    again.close()


def test_state_default_path_is_under_data_dir():
    State().close()
    assert (settings.data_dir / "state.db").is_file()


# --- detection ---

def test_first_run_marks_existing_items_seen_without_flood(state):
    yt = FakeYT()
    out = run(state, yt, {CH: FIXTURE.read_bytes()})
    assert out.videos == []
    assert state.seen(["vid00000001", "vid00000002", "vid00000003"]) == {"vid00000001", "vid00000002", "vid00000003"}
    assert yt.calls == []  # no enrichment, no quota spent


def test_first_run_backfill_returns_newest_n(state):
    out = run(state, FakeYT(), {CH: FIXTURE.read_bytes()}, backfill=2)
    assert [v.video_id for v in out.videos] == ["vid00000001", "vid00000002"]
    assert state.seen(["vid00000003"]) == {"vid00000003"}


def test_second_run_returns_only_new_and_dedupes(state):
    run(state, FakeYT(), {CH: FIXTURE.read_bytes()}, now=KNOWN_SINCE)
    feed = feed_xml(CH, ["new1", "vid00000001", "vid00000002"])
    out = run(state, FakeYT(), {CH: feed})
    assert [v.video_id for v in out.videos] == ["new1"]
    assert out.videos[0].duration_seconds == 600
    state.mark_seen("new1", CH, NOW)
    assert run(state, FakeYT(), {CH: feed}).videos == []


def test_enrichment_is_one_request_across_channels(state):
    chans = [f"UC{c}" * 3 for c in "bcd"]
    for c in chans:
        state.mark_channel_known(c, KNOWN_SINCE)
    feeds = {c: feed_xml(c, [f"{c}-{i}" for i in range(5)]) for c in chans}
    yt = FakeYT()
    out = run(state, yt, feeds)
    assert len(out.videos) == 15
    assert [len(c[1]) for c in yt.calls if c[0] == "videos"] == [15]


def test_enrichment_batches_at_50_through_real_wrapper(state):
    chans = [f"UC{c}" * 3 for c in "bcdef"]
    for c in chans:
        state.mark_channel_known(c, KNOWN_SINCE)
    feeds = {c: feed_xml(c, [f"{c}-{i}" for i in range(14)]) for c in chans}  # 70 new ids
    ids = [f"{c}-{i}" for c in chans for i in range(14)]
    svc = FakeService(videos=[{"items": [video_item(v) for v in ids[:50]]},
                              {"items": [video_item(v) for v in ids[50:]]}])
    meter = QuotaMeter()
    out = detect_new(chans, RealYouTube(svc, meter), state, lambda: NOW, feed_fetcher(feeds))
    assert len(out.videos) == 70
    assert [len(c[2]["id"].split(",")) for c in svc.log] == [50, 20]
    assert meter.by_call == {"videos.list": 2}


def test_deleted_videos_are_dropped(state):
    state.mark_channel_known(CH, KNOWN_SINCE)
    out = run(state, FakeYT(), {CH: feed_xml(CH, ["gone1", "ok1"])})
    assert [v.video_id for v in out.videos] == ["ok1"]


def test_rss_failure_falls_back_to_uploads_playlist(state):
    state.mark_channel_known(CH, KNOWN_SINCE)
    state.mark_seen("old", CH, NOW)
    yt = FakeYT(uploads={UPLOADS: ["new1", "old"]})
    out = run(state, yt, {CH: rss.RssError("down")})
    assert [v.video_id for v in out.videos] == ["new1"]
    assert out.fallback_channels == [CH]
    assert ("playlist_items", UPLOADS, 50) in yt.calls


# --- feed outages: what a channel whose feed is down costs, and how long the run takes ---

def lookups(yt):
    return [c for c in yt.calls if c[0] == "uploads_playlist"]


def test_the_uploads_playlist_is_looked_up_once_and_then_kept(state):
    state.mark_channel_known(CH, KNOWN_SINCE)
    state.mark_seen("old", CH, NOW)
    yt = FakeYT(uploads={UPLOADS: ["new1", "old"]})
    run(state, yt, {CH: rss.RssError("down")})
    assert len(lookups(yt)) == 1 and state.kv_get(detect.UPLOADS_KEY + CH)[0] == UPLOADS

    later = FakeYT(uploads={UPLOADS: ["new2", "new1", "old"]})  # the feed is still down on the next run
    out = run(state, later, {CH: rss.RssError("down")})
    assert lookups(later) == [] and ("playlist_items", UPLOADS, 50) in later.calls  # 1 unit, not 2
    assert [v.video_id for v in out.videos] == ["new2", "new1"]  # nothing was marked seen by detection itself


def test_a_kept_uploads_playlist_that_youtube_no_longer_knows_is_looked_up_again(state):
    state.mark_channel_known(CH, KNOWN_SINCE)
    state.mark_seen("old", CH, NOW)
    state.kv_set(detect.UPLOADS_KEY + CH, "UUstale", NOW)

    class Moved(FakeYT):
        def playlist_items(self, playlist_id, max_items):
            if playlist_id == "UUstale":
                self.calls.append(("playlist_items", playlist_id, max_items))
                raise NotFoundError("Not found during playlistItems.list.")
            return super().playlist_items(playlist_id, max_items)

    yt = Moved(uploads={UPLOADS: ["new1", "old"]})
    out = run(state, yt, {CH: rss.RssError("down")})
    assert [v.video_id for v in out.videos] == ["new1"] and out.errors == []
    assert state.kv_get(detect.UPLOADS_KEY + CH)[0] == UPLOADS


def test_a_channel_that_is_gone_is_reported_and_its_kept_playlist_forgotten(state):
    state.mark_channel_known(CH, KNOWN_SINCE)
    state.kv_set(detect.UPLOADS_KEY + CH, UPLOADS, NOW)

    class Gone(FakeYT):
        def channels_uploads_playlist(self, channel_id):
            raise NotFoundError("Channel not found.")

        def playlist_items(self, playlist_id, max_items):
            raise NotFoundError("Not found during playlistItems.list.")

    out = run(state, Gone(), {CH: rss.RssError("down")})
    assert out.errors == [(CH, "NotFoundError")] and out.videos == []
    assert state.kv_get(detect.UPLOADS_KEY + CH) is None


def test_a_quota_stop_while_reading_a_kept_playlist_still_stops_the_run(state):
    state.mark_channel_known(CH, KNOWN_SINCE)
    state.kv_set(detect.UPLOADS_KEY + CH, UPLOADS, NOW)

    class Spent(FakeYT):
        def playlist_items(self, playlist_id, max_items):
            raise QuotaExceededError("quota")

    with pytest.raises(QuotaExceededError):
        run(state, Spent(), {CH: rss.RssError("down")})
    assert state.kv_get(detect.UPLOADS_KEY + CH)[0] == UPLOADS  # only "not found" forgets the kept id


def test_feed_failures_are_counted_by_reason(state):
    chans = [f"UC{n:022d}" for n in range(4)]
    for ch in chans:
        state.mark_channel_known(ch, KNOWN_SINCE)
    yt = FakeYT(uploads={"UU" + ch[2:]: [] for ch in chans})
    not_found = rss.RssError("Could not fetch feed: HTTP Error 404: Not Found")
    out = run(state, yt, {chans[0]: not_found, chans[1]: feed_xml(chans[1], []), chans[2]: not_found,
                          chans[3]: rss.RssError("Feed is not valid XML.")})
    assert dict(out.feed_errors) == {"HTTP Error 404: Not Found": 2, "Feed is not valid XML": 1}
    assert out.fallback_channels == [chans[0], chans[2], chans[3]]


def outage(state, feeds):
    """Run detection over one channel per letter of `feeds`, in that order: "D" a feed that is down, "U" one that
    answers. Returns the detection and how many feed requests each channel got."""
    chans = [f"UC{n:022d}" for n in range(len(feeds))]
    down = {ch for ch, letter in zip(chans, feeds) if letter == "D"}
    requests = {ch: 0 for ch in chans}

    def fetch(url):
        ch = url.split("channel_id=")[1]
        requests[ch] += 1
        if ch in down:
            raise rss.RssError("Could not fetch feed: HTTP Error 404: Not Found")
        return feed_xml(ch, [])

    for ch in chans:
        state.mark_channel_known(ch, KNOWN_SINCE)
    yt = FakeYT(uploads={"UU" + ch[2:]: [] for ch in chans})
    out = detect_new(chans, yt, state, lambda: NOW, fetch)
    return out, [requests[ch] for ch in chans]


def test_in_an_outage_later_channels_get_one_feed_request_each(state):
    out, requests = outage(state, "DDDDDDDDDD")
    assert requests == [3, 3, 3, 1, 1, 1, 1, 1, 1, 1]  # 16 requests, not 30, and no waiting after the third channel
    assert len(out.fallback_channels) == 10  # every channel is still read, through the API


def test_a_feed_that_answers_in_an_outage_does_not_bring_the_retries_back(state):
    # in the real outages about one feed in five still answers
    out, requests = outage(state, "DDDDUDD")
    assert requests == [3, 3, 3, 1, 1, 1, 1]
    assert len(out.fallback_channels) == 6


def test_the_first_three_failing_feeds_of_a_run_are_retried_wherever_they_are(state):
    out, requests = outage(state, "UDUUDUDUD")
    assert requests == [1, 3, 1, 1, 3, 1, 3, 1, 1]
    assert len(out.fallback_channels) == 4


def test_each_run_starts_with_retries_again(state):
    _out, first = outage(state, "DDDD")
    _out, second = outage(state, "DDDD")
    assert first == second == [3, 3, 3, 1]


def test_a_feed_that_recovers_on_a_retry_does_not_count_towards_an_outage():
    calls = []

    def flaky(url):  # every channel fails once, then answers
        calls.append(url)
        if calls.count(url) == 1:
            raise rss.RssError("Could not fetch feed: HTTP Error 404: Not Found")
        return feed_xml(CH, [])

    feeds = rss.FeedReader(flaky, sleep=lambda _s: None)
    for n in range(6):
        feeds.read(f"UC{n:022d}")
    assert len(calls) == 12 and feeds.failed == 0


def test_full_unknown_feed_triggers_fallback_capped_at_50(state):
    state.mark_channel_known(CH, KNOWN_SINCE)
    state.mark_seen("old", CH, NOW)
    feed_ids = [f"f{i}" for i in range(15)]
    yt = FakeYT(uploads={UPLOADS: feed_ids + [f"u{i}" for i in range(60)] + ["old"]})
    out = run(state, yt, {CH: feed_xml(CH, feed_ids)})
    assert out.fallback_channels == [CH]
    assert ("playlist_items", UPLOADS, 50) in yt.calls
    assert len(out.videos) == 50


def test_fallback_on_a_known_channel_ignores_uploads_from_before_its_first_run(state):
    # the first run read the feed, so only its 15 entries were marked seen
    feed_ids = [f"f{i}" for i in range(15)]
    run(state, FakeYT(), {CH: feed_xml(CH, feed_ids)}, now=NOW)
    # later the feed fails; the uploads playlist returns 50: one new upload, the 15 seen ones and 34 older ones
    older = [f"u{i}" for i in range(34)]
    published = {"new1": "2026-11-02T10:00:00+00:00", **{v: "2025-07-01T00:00:00+00:00" for v in older}}
    yt = FakeYT(uploads={UPLOADS: ["new1"] + feed_ids + older}, published=published)
    out = run(state, yt, {CH: rss.RssError("down")}, now=datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc))
    assert [v.video_id for v in out.videos] == ["new1"]
    assert out.ignored_old == older
    assert state.seen(older) == set(older)  # so they are not looked at again


def test_an_old_upload_that_enters_the_feed_is_not_new(state):
    # a channel deletes a recent video and an older one moves into its 15-entry feed
    run(state, FakeYT(), {CH: feed_xml(CH, ["a", "b"])}, now=NOW)
    feed = feed_xml(CH, ["a", "b", "ancient"], published={"ancient": "2025-07-01T00:00:00+00:00"})
    out = run(state, FakeYT(), {CH: feed}, now=datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc))
    assert out.videos == [] and out.ignored_old == ["ancient"]


def test_an_upload_from_just_before_the_first_run_is_still_new(state):
    # the feed can lag by minutes, so an upload from shortly before the first run may only show up on the second
    run(state, FakeYT(), {CH: feed_xml(CH, ["a"])}, now=NOW)
    feed = feed_xml(CH, ["late", "a"], published={"late": "2026-10-30T08:30:00+00:00"})  # 30 minutes before NOW
    out = run(state, FakeYT(), {CH: feed}, now=datetime(2026, 10, 30, 15, 0, tzinfo=timezone.utc))
    assert [v.video_id for v in out.videos] == ["late"] and out.ignored_old == []


def test_state_channel_first_run(state):
    assert state.channel_first_run(CH) is None
    state.mark_channel_known(CH, NOW)
    assert state.channel_first_run(CH) == NOW


def test_full_feed_with_a_known_item_does_not_fall_back(state):
    state.mark_channel_known(CH, KNOWN_SINCE)
    state.mark_seen("f14", CH, NOW)
    yt = FakeYT()
    out = run(state, yt, {CH: feed_xml(CH, [f"f{i}" for i in range(15)])})
    assert out.fallback_channels == [] and len(out.videos) == 14
    assert not any(c[0] == "playlist_items" for c in yt.calls)


def test_full_feed_on_first_run_does_not_fall_back(state):
    yt = FakeYT()
    out = run(state, yt, {CH: feed_xml(CH, [f"f{i}" for i in range(15)])})
    assert out.fallback_channels == [] and out.videos == []
    assert yt.calls == []


def test_empty_feed_still_marks_channel_known(state):
    run(state, FakeYT(), {CH: feed_xml(CH, [])}, now=KNOWN_SINCE)
    assert state.channel_known(CH)
    out = run(state, FakeYT(), {CH: feed_xml(CH, ["first-upload"])})
    assert [v.video_id for v in out.videos] == ["first-upload"]


# --- per-channel failures, dropped and duplicate ids ---

class FailingYT(FakeYT):
    def __init__(self, failing, exc, **kw):
        super().__init__(**kw)
        self.failing, self.exc = failing, exc

    def channels_uploads_playlist(self, channel_id):
        if channel_id in self.failing:
            raise self.exc("boom")
        return super().channels_uploads_playlist(channel_id)


def three_known_channels(state):
    chans = ["UCaaa", "UCbbb", "UCccc"]
    for c in chans:
        state.mark_channel_known(c, KNOWN_SINCE)
    return chans


def test_not_found_channel_does_not_abort_others(state):
    a, b, c = three_known_channels(state)
    feeds = {a: feed_xml(a, ["a1"]), b: rss.RssError("down"), c: feed_xml(c, ["c1"])}
    out = run(state, FailingYT({b}, NotFoundError), feeds)
    assert sorted(v.video_id for v in out.videos) == ["a1", "c1"]
    assert out.errors == [(b, "NotFoundError")]


def test_forbidden_channel_is_recorded(state):
    a, b, _ = three_known_channels(state)
    out = run(state, FailingYT({b}, ForbiddenError), {b: rss.RssError("down"), a: feed_xml(a, ["a1"])})
    assert [v.video_id for v in out.videos] == ["a1"]
    assert out.errors == [(b, "ForbiddenError")]


@pytest.mark.parametrize("exc", [QuotaExceededError, RateLimitedError])
def test_quota_and_rate_errors_propagate(state, exc):
    a, b, _ = three_known_channels(state)
    with pytest.raises(exc):
        run(state, FailingYT({b}, exc), {a: feed_xml(a, ["a1"]), b: rss.RssError("down")})


def test_rss_failure_on_first_run_is_handled(state):
    yt = FakeYT(uploads={UPLOADS: ["x1", "x2"]})
    out = run(state, yt, {CH: rss.RssError("down")})
    assert out.videos == [] and out.fallback_channels == [CH] and out.errors == []
    assert state.seen(["x1", "x2"]) == {"x1", "x2"} and state.channel_known(CH)
    dead = run(state, FailingYT({"UCzzz"}, NotFoundError), {"UCzzz": rss.RssError("down")})
    assert dead.errors == [("UCzzz", "NotFoundError")] and not state.channel_known("UCzzz")


def test_dropped_videos_are_marked_seen_and_reported(state):
    state.mark_channel_known(CH, KNOWN_SINCE)
    out = run(state, FakeYT(), {CH: feed_xml(CH, ["gone1", "ok1"])})
    assert out.dropped == ["gone1"]
    assert state.seen(["gone1", "ok1"]) == {"gone1"}
    again = FakeYT()
    assert run(state, again, {CH: feed_xml(CH, ["gone1"])}).videos == []
    assert again.calls == []  # not requested again


def test_same_id_in_two_feeds_is_enriched_once(state):
    a, b, _ = three_known_channels(state)
    yt = FakeYT()
    out = run(state, yt, {a: feed_xml(a, ["dup", "a1"]), b: feed_xml(b, ["dup"])})
    assert [v.video_id for v in out.videos] == ["dup", "a1"]
    assert [c[1] for c in yt.calls if c[0] == "videos"] == [["dup", "a1"]]


def test_feed_retries_transient_failures_then_succeeds():
    calls = []

    def flaky(url):
        calls.append(url)
        if len(calls) < 3:
            raise rss.RssError("Could not fetch feed: HTTP Error 404")
        return FIXTURE.read_bytes()

    slept = []
    entries = rss.fetch_feed(CH, flaky, sleep=slept.append)
    assert entries and len(calls) == 3 and len(slept) == 2


def test_feed_gives_up_after_three_attempts():
    calls = []

    def down(url):
        calls.append(url)
        raise rss.RssError("Could not fetch feed: HTTP Error 404")

    with pytest.raises(rss.RssError):
        rss.fetch_feed(CH, down, sleep=lambda s: None)
    assert len(calls) == 3
