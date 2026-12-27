"""Many scheduled runs against a simulated YouTube where feeds fail, lag and lose videos at random.

Whatever the order of failures, the sorter must file every new upload exactly once and never file an upload from
before it first saw the channel. Each seed is one reproducible history; a failure message names the seed.
"""
import random
from datetime import datetime, timedelta, timezone

import pytest

from app import detect, rss, run as runner
from app.graph import parse_graph
from app.state import State
from app.youtube import INSERT_COST, QuotaMeter

START = datetime(2026, 11, 1, tzinfo=timezone.utc)
STEP = timedelta(minutes=30)
PL = "PLstress000001"
CHANNELS = [f"UCstress{n:016d}" for n in range(8)]


class World:
    """Channels with an upload history. Reads fail, lag or shrink according to the seeded random source."""

    def __init__(self, rng: random.Random, feed_failure: float) -> None:
        self.rng, self.feed_failure = rng, feed_failure
        self.meter = QuotaMeter()
        self.now = START
        self.uploads: dict[str, dict[str, datetime]] = {}  # channel -> video id -> upload time, deleted ones removed
        self.new: dict[str, datetime] = {}  # every upload made after START, deleted or not
        self.deleted: set[str] = set()
        self.inserts: list[str] = []
        self.lagging: set[str] = set()  # channels whose feed does not show their newest upload yet
        self.down: set[str] = set()  # channels whose feed fails during this run
        self.lookups = 0  # channels.list calls: finding a channel's uploads playlist
        self.feed_requests = 0
        self._n = 0
        for ch in CHANNELS:
            count = rng.choice([3, 14, 15, 16, 40, 80])  # around the feed size of 15 and the fallback size of 50
            ages = sorted(rng.uniform(2, 400) for _ in range(count))  # days before START; none inside the grace day
            self.uploads[ch] = {self._id(): START - timedelta(days=a) for a in ages}

    def _id(self) -> str:
        self._n += 1
        return f"vid{self._n:08d}"

    def _newest(self, ch: str, limit: int) -> list[tuple[str, datetime]]:
        return sorted(self.uploads[ch].items(), key=lambda kv: kv[1], reverse=True)[:limit]

    def advance(self) -> None:
        """Half an hour passes: a few uploads, now and then a deletion, and fresh feed trouble."""
        self.now += STEP
        for ch in CHANNELS:
            if self.rng.random() < 0.06:
                vid = self._id()
                self.uploads[ch][vid] = self.new[vid] = self.now - timedelta(minutes=self.rng.uniform(0, 29))
            if self.rng.random() < 0.02 and self.uploads[ch]:  # a recent video is taken down: an older one moves up
                vid = self.rng.choice(self._newest(ch, 5))[0]
                del self.uploads[ch][vid]
                self.deleted.add(vid)
        self.down = {ch for ch in CHANNELS if self.rng.random() < self.feed_failure}
        self.lagging = {ch for ch in CHANNELS if self.rng.random() < 0.2}

    def settle(self) -> None:
        """Time passes with every feed healthy and up to date."""
        self.now += STEP
        self.down, self.lagging = set(), set()

    # --- what the sorter reads and writes ---

    def fetch(self, url: str) -> bytes:
        ch = url.split("channel_id=")[1]
        self.feed_requests += 1
        if ch in self.down:
            raise rss.RssError("feed down")
        entries = self._newest(ch, rss.FEED_SIZE + 1)
        if ch in self.lagging and entries:
            entries = entries[1:]
        entries = entries[: rss.FEED_SIZE]
        body = "".join(
            f"<entry><yt:videoId>{v}</yt:videoId><yt:channelId>{ch}</yt:channelId><title>t {v}</title>"
            f"<published>{t.isoformat()}</published></entry>" for v, t in entries
        )
        ns = 'xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns="http://www.w3.org/2005/Atom"'
        return f"<feed {ns}>{body}</feed>".encode()

    def channels_uploads_playlist(self, channel_id: str) -> str:
        self.meter.record("channels.list", 1)
        self.lookups += 1
        return "UU" + channel_id[2:]

    def playlist_items(self, playlist_id: str, max_items: int) -> list[dict]:
        self.meter.record("playlistItems.list", 1)
        ch = "UC" + playlist_id[2:]
        return [
            {"snippet": {"title": f"t {v}", "publishedAt": t.isoformat()},
             "contentDetails": {"videoId": v, "videoPublishedAt": t.isoformat()}}
            for v, t in self._newest(ch, max_items)
        ]

    def videos(self, ids: list[str]) -> list[dict]:
        self.meter.record("videos.list", 1)
        where = {v: (ch, t) for ch, vids in self.uploads.items() for v, t in vids.items()}
        return [
            {"id": v, "snippet": {"channelId": where[v][0], "title": f"t {v}", "liveBroadcastContent": "none",
                                  "publishedAt": where[v][1].isoformat()},
             "contentDetails": {"duration": "PT10M"}}
            for v in ids if v in where
        ]

    def my_playlists(self) -> list[dict]:
        self.meter.record("playlists.list", 1)
        return [{"id": PL, "snippet": {"title": "queue"}}]

    def queue_items(self, playlist_id: str) -> list[dict]:
        self.meter.record("playlistItems.list", 1)
        return [{"id": f"item-{v}", "snippet": {"title": f"t {v}", "publishedAt": START.isoformat()},
                 "contentDetails": {"videoId": v}} for v in self.inserts]

    def insert_into_playlist(self, playlist_id: str, video_id: str) -> None:
        self.meter.record("playlistItems.insert", INSERT_COST)
        self.inserts.append(video_id)


def graph():
    nodes = [{"id": f"s{i}", "type": "source.channel", "params": {"channel_id": ch}} for i, ch in enumerate(CHANNELS)]
    nodes.append({"id": "d", "type": "destination.playlist", "params": {"playlist_id": PL}})
    return parse_graph({"version": 1, "nodes": nodes,
                        "edges": [{"from": f"s{i}", "to": "d"} for i in range(len(CHANNELS))]})


def simulate(seed: int, feed_failure: float, steps: int = 150) -> tuple[World, list[runner.Report]]:
    world = World(random.Random(seed), feed_failure)
    state = State.throwaway_copy()  # an empty database in memory
    reports = []
    g = graph()

    def one_run() -> None:
        world.meter = QuotaMeter()
        reports.append(runner.run(g, world, state, world.meter, world.now, 10**9, fetch=world.fetch,
                                  sleep=lambda _s: None, max_filed=25))

    try:
        one_run()  # the first run: marks what exists, files nothing
        for _ in range(steps):
            world.advance()
            one_run()
        for _ in range(2):  # two quiet runs so the last uploads are picked up
            world.settle()
            one_run()
    finally:
        state.close()
    return world, reports


@pytest.mark.parametrize("feed_failure", [0.0, 0.1, 0.5, 1.0])
@pytest.mark.parametrize("seed", range(12))
def test_only_new_uploads_are_filed_and_each_exactly_once(seed, feed_failure):
    world, reports = simulate(seed, feed_failure)
    why = f"seed {seed}, feed failure rate {feed_failure}"
    assert reports[0].filed == {}, f"the first run filed something ({why})"
    old = [v for v in world.inserts if v not in world.new]
    assert old == [], f"{len(old)} upload(s) from before the first run were filed ({why})"
    assert len(world.inserts) == len(set(world.inserts)), f"a video was filed twice ({why})"
    missed = set(world.new) - world.deleted - set(world.inserts)
    assert missed == set(), f"{len(missed)} new upload(s) were never filed ({why})"
    assert all(r.errors == [] and r.flood_skipped == 0 for r in reports), why


@pytest.mark.parametrize("feed_failure", [0.1, 0.5, 1.0])
def test_feed_trouble_costs_one_unit_per_channel_and_run(feed_failure):
    """However long the feeds stay down, each channel's uploads playlist is looked up once, then read for 1 unit."""
    world, reports = simulate(3, feed_failure)
    assert 0 < world.lookups <= len(CHANNELS)
    for r in reports:
        # one read per channel on the fallback, plus at most: the playlists check, one videos.list, one look at the
        # destination playlist, and the inserts. The one-off lookups are counted apart.
        allowed = r.fallback_channels + 3 + sum(r.filed.values()) * INSERT_COST
        assert r.units_run <= allowed + len(CHANNELS), f"feed failure rate {feed_failure}"
    spent = sum(r.units_run for r in reports)
    allowed = sum(r.fallback_channels + 3 + sum(r.filed.values()) * INSERT_COST for r in reports) + world.lookups
    assert spent <= allowed, f"feed failure rate {feed_failure}"


def test_a_full_outage_stops_retrying_every_feed():
    steps = 20
    world, _reports = simulate(3, 1.0, steps=steps)
    # an outage run: the first three channels get three requests each, the other five one each (14, not 24).
    # The first run and the two closing runs have healthy feeds: one request a channel.
    assert world.feed_requests == steps * (3 * rss.ATTEMPTS + len(CHANNELS) - 3) + 3 * len(CHANNELS)


def test_the_simulation_can_reproduce_the_flood(monkeypatch):
    """Without the first-run cutoff the same histories do file old uploads, so the test above can catch the bug."""
    monkeypatch.setattr(detect, "FIRST_RUN_GRACE", timedelta(days=100_000))
    flooded = 0
    for seed in range(12):
        world, _reports = simulate(seed, 0.5)
        flooded += sum(1 for v in world.inserts if v not in world.new)
    assert flooded > 0
