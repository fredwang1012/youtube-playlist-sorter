"""Run command: detection -> graph -> inserts with the quota guard, against a fake YouTube client."""
import hashlib
import json
from datetime import datetime, timedelta, timezone

import httplib2
import pytest
from google.auth.exceptions import TransportError
from googleapiclient.errors import HttpError
from httplib2 import Response

from app import auth, cli, run as runner
from app.config import settings
from app.graph import parse_graph
from app.rss import RssError
from app.state import State
from app.youtube import (
    DELETE_COST,
    INSERT_COST,
    AlreadyInPlaylistError,
    NotFoundError,
    PlaylistFullError,
    QuotaExceededError,
    QuotaMeter,
    RealYouTube,
    ServerError,
    RateLimitedError,
    YouTubeError,
    _map_error,
)
from tests.test_auth import FakeService, http_error
from tests.test_detect import CH, KNOWN_SINCE, feed_xml, video_item

NOW = datetime(2026, 10, 30, 9, 0, tzinfo=timezone.utc)  # 02:00 Pacific, same day
DAY = "2026-10-30"
PL1 = "PLaaaaaaaaaa1"
PL2 = "PLaaaaaaaaaa2"
OTHER = "PLzzzzzzzzzz9"


class FakeYT:
    def __init__(self, owned=(PL1, PL2), subs=()):
        self.meter = QuotaMeter()
        self.owned = list(owned)
        self.subs = list(subs)
        self.inserts = []
        self.insert_errors = {}  # (playlist, video) -> exceptions to raise in turn (insert not applied)
        self.accept_then_raise = {}  # same, but YouTube applies the insert before the error reaches the caller
        self.present = set()
        self.calls = []
        self.queues = {}  # playlist id -> raw playlistItems resources
        self.deletes = []
        self.live = {}  # video id -> liveBroadcastContent; "none" when absent
        self.durations = {}  # video id -> ISO duration; PT10M when absent
        self.shorts = set()  # ids in the channel's Shorts list
        self.published = {}  # video id -> ISO upload time; video_item's default when absent

    def _read(self, name):
        self.calls.append(name)
        self.meter.record(name, 1)

    def my_playlists(self):
        self._read("playlists")
        return [{"id": p, "snippet": {"title": f"Title {p}"}} for p in self.owned]

    def subscriptions(self):
        self._read("subscriptions")
        return [{"snippet": {"resourceId": {"channelId": c}}} for c in self.subs]

    def videos(self, ids):
        self._read("videos")
        items = [video_item(v, live=self.live.get(v, "none"), duration=self.durations.get(v, "PT10M")) for v in ids]
        for item in items:
            if item["id"] in self.published:
                item["snippet"]["publishedAt"] = self.published[item["id"]]
        return items

    def shorts_ids(self, channel_id):
        self._read("shorts")
        return set(self.shorts)

    def insert_into_playlist(self, playlist_id, video_id):
        self.calls.append("insert")
        self.meter.record("insert", INSERT_COST)
        errs = self.insert_errors.get((playlist_id, video_id))
        if errs:
            raise errs.pop(0)
        self.inserts.append((playlist_id, video_id))
        self.present.add((playlist_id, video_id))
        errs = self.accept_then_raise.get((playlist_id, video_id))
        if errs:
            raise errs.pop(0)

    def playlist_contains(self, playlist_id, video_id):
        self._read("contains")
        return (playlist_id, video_id) in self.present

    def queue_items(self, playlist_id):
        items = list(self.queues.get(playlist_id, []))
        for _ in range(max(1, -(-len(items) // 50))):  # 1 unit per page of 50
            self._read("queue_items")
        return items

    def remove_playlist_item(self, item_id):
        self.calls.append("delete")
        self.meter.record("delete", DELETE_COST)
        for items in self.queues.values():
            for it in items:
                if it["id"] == item_id:
                    items.remove(it)
                    self.deletes.append(item_id)
                    return
        raise NotFoundError("Not found during playlistItems.delete.")


def graph(*playlists):
    playlists = playlists or (PL1,)
    nodes = [{"id": "s", "type": "source.channel", "params": {"channel_id": CH}}]
    edges = []
    for i, pl in enumerate(playlists):
        nodes.append({"id": f"d{i}", "type": "destination.playlist", "params": {"playlist_id": pl}})
        edges.append({"from": "s", "to": f"d{i}"})
    return parse_graph({"version": 1, "nodes": nodes, "edges": edges})


def keyword_graph(term):
    return parse_graph({"version": 1, "nodes": [
        {"id": "s", "type": "source.channel", "params": {"channel_id": CH}},
        {"id": "kw", "type": "filter.keyword", "params": {"include": [term], "fields": ["title"]}},
        {"id": "d", "type": "destination.playlist", "params": {"playlist_id": PL1}}],
        "edges": [{"from": "s", "to": "kw"}, {"from": "kw", "to": "d"}]})


def fetcher(ids):
    return lambda url: feed_xml(CH, ids)


@pytest.fixture
def state():
    s = State()
    s.mark_channel_known(CH, KNOWN_SINCE)  # not a first run: every feed entry is new
    yield s
    s.close()


def go(g, yt, state, ids, budget=8000, **kw):
    kw.setdefault("sleep", lambda _s: None)
    return runner.run(g, yt, state, yt.meter, NOW, budget, fetch=fetcher(ids), **kw)


def fresh_meter(yt):
    yt.meter = QuotaMeter()


def test_files_new_videos_and_records_state(state):
    yt = FakeYT()
    r = go(graph(), yt, state, ["v1", "v2"])
    assert yt.inserts == [(PL1, "v1"), (PL1, "v2")]
    assert r.new_videos == 2 and r.filed[PL1] == 2
    assert state.is_filed("v1", PL1) and state.seen(["v1", "v2"]) == {"v1", "v2"}
    assert state.quota_used(DAY) == yt.meter.total == 3 + 2 * INSERT_COST  # playlists + videos + snapshot + inserts
    out = runner.render(r)
    assert "Title PLaaaaaaaaaa1: 2" in out and f"{yt.meter.total} used today / budget 8000" in out


def test_no_duplicate_inserts_across_runs(state):
    yt = FakeYT()
    go(graph(), yt, state, ["v1", "v2"])
    fresh_meter(yt)
    r = go(graph(), yt, state, ["v1", "v2"])
    assert len(yt.inserts) == 2 and r.new_videos == 0
    # a recorded filing is never inserted again even if the video shows up unseen
    state.mark_filed("v3", PL1, NOW)
    go(graph(), yt, state, ["v1", "v2", "v3"])
    assert len(yt.inserts) == 2


def test_already_filed_but_unseen_is_skipped(state):
    yt = FakeYT()
    state.mark_filed("v1", PL1, NOW)
    r = go(graph(), yt, state, ["v1"])
    assert yt.inserts == [] and r.already == 1 and state.seen(["v1"]) == {"v1"}


def test_already_in_playlist_on_youtube_marks_filed(state):
    yt = FakeYT()
    yt.insert_errors[(PL1, "v1")] = [AlreadyInPlaylistError("dup")]
    r = go(graph(), yt, state, ["v1"])
    assert state.is_filed("v1", PL1) and state.seen(["v1"]) == {"v1"} and r.errors == []


def test_dry_run_writes_nothing(state):
    yt = FakeYT()
    snap = State.throwaway_copy()
    r = go(graph(), yt, snap, ["v1", "v2"], dry_run=True)
    snap.close()
    assert yt.inserts == [] and "insert" not in yt.calls
    assert state.quota_used(DAY) == 0 and state.seen(["v1", "v2"]) == set() and not state.is_filed("v1", PL1)
    assert state._db.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
    assert r.projected[PL1] == 2
    out = runner.render(r)
    assert "DRY RUN" in out and "Title PLaaaaaaaaaa1: 2" in out and "still costs quota" in out
    assert f"{2 + 2 * INSERT_COST} units for a real run" in out
    assert "s: pass 2" in out and "pass: title v1" in out


def test_dry_run_with_no_state_file_creates_nothing():
    State.throwaway_copy().close()
    assert not (settings.data_dir / "state.db").exists()


def test_dry_run_reports_drops_and_at_most_three_examples():
    snap = State.throwaway_copy()
    snap.mark_channel_known(CH, KNOWN_SINCE)
    r = go(keyword_graph("v1"), FakeYT(), snap, ["v1", "v2", "v3", "v4", "v5"], dry_run=True)
    out = runner.render(r).splitlines()
    assert "  kw: drop 4, pass 1" in out
    block = out[out.index("  kw: drop 4, pass 1") + 1:]
    examples = []
    for line in block:
        if not line.startswith("      "):
            break
        examples.append(line)
    assert examples == ["      pass: title v1", "      drop: title v2", "      drop: title v3"]


def test_budget_stop_and_carry_over(state):
    yt = FakeYT()
    r = go(graph(), yt, state, ["v1", "v2", "v3"], budget=3 + 2 * INSERT_COST)  # 3 reads + two inserts
    assert yt.inserts == [(PL1, "v1"), (PL1, "v2")] and r.deferred == 1
    assert state.pending_rows() == [("v3", PL1, CH, 0)]  # carried over in the pending queue
    assert "Deferred to the next run: 1" in runner.render(r)
    fresh_meter(yt)
    r = go(graph(), yt, state, ["v1", "v2", "v3"])
    assert yt.inserts == [(PL1, "v1"), (PL1, "v2"), (PL1, "v3")] and r.deferred == 0
    assert state.pending_rows() == [] and state.is_filed("v3", PL1)


def test_deferred_video_gone_from_feed_is_still_filed(state):
    yt = FakeYT()
    go(graph(), yt, state, ["v1", "v2", "v3"], budget=3 + 2 * INSERT_COST)
    fresh_meter(yt)
    r = go(graph(), yt, state, ["v9"])  # v3 has dropped out of the feed
    assert (PL1, "v3") in yt.inserts and r.filed[PL1] == 2 and r.deferred == 0


def test_budget_counts_units_already_used_today(state):
    state.add_quota(DAY, 7990)
    yt = FakeYT()
    r = go(graph(), yt, state, ["v1"], budget=8000)
    assert yt.inserts == [] and r.deferred == 1 and state.pending_rows() == [("v1", PL1, CH, 0)]


def test_insert_error_does_not_stop_others_and_gives_up_after_three_runs(state):
    yt = FakeYT()
    yt.insert_errors[(PL1, "v1")] = [YouTubeError("boom")] * 3
    r = go(graph(), yt, state, ["v1", "v2"])
    assert yt.inserts == [(PL1, "v2")] and len(r.errors) == 1 and "boom" in r.errors[0]
    assert state.seen(["v1", "v2"]) == {"v2"} and state.failures("v1") == 1
    fresh_meter(yt)
    go(graph(), yt, state, ["v1", "v2"])
    assert state.failures("v1") == 2 and state.seen(["v1"]) == set()
    fresh_meter(yt)
    r = go(graph(), yt, state, ["v1", "v2"])
    assert r.gave_up == ["v1"] and state.seen(["v1"]) == {"v1"}
    assert state.gave_up() == [("v1", "boom")]
    assert "Gave up" in runner.render(r)


def test_failed_filing_does_not_block_other_playlist_and_only_it_is_retried(state):
    yt = FakeYT()
    yt.insert_errors[(PL1, "v1")] = [YouTubeError("boom")]
    go(graph(PL1, PL2), yt, state, ["v1"])
    assert yt.inserts == [(PL2, "v1")] and not state.is_filed("v1", PL1)
    fresh_meter(yt)
    go(graph(PL1, PL2), yt, state, ["v1"])
    assert yt.inserts == [(PL2, "v1"), (PL1, "v1")]


def test_quota_exceeded_stops_cleanly_and_saves_state(state):
    yt = FakeYT()
    yt.insert_errors[(PL1, "v2")] = [QuotaExceededError("q")]
    r = go(graph(), yt, state, ["v1", "v2", "v3"])
    assert yt.inserts == [(PL1, "v1")] and yt.calls.count("insert") == 2
    assert r.quota_stopped and r.deferred == 2
    assert state.is_filed("v1", PL1) and not state.is_filed("v2", PL1)
    assert [row[0] for row in state.pending_rows()] == ["v2", "v3"]  # carried over
    assert all(row[3] == 0 for row in state.pending_rows())  # a rejected insert is not a maybe-sent one
    assert state.quota_used(DAY) == yt.meter.total  # the failed call is metered and persisted
    assert state._db.execute("SELECT finished_at FROM runs").fetchone()[0] is not None


def test_quota_exceeded_during_detection_saves_state(state):
    class Boom(FakeYT):
        def videos(self, ids):
            self._read("videos")
            raise QuotaExceededError("q")

    yt = Boom()
    r = go(graph(), yt, state, ["v1"])
    assert r.quota_stopped and state.quota_used(DAY) == yt.meter.total == 2


def test_rate_limit_retries_once_then_succeeds(state):
    yt = FakeYT()
    yt.insert_errors[(PL1, "v1")] = [RateLimitedError("r")]
    sleeps = []
    r = go(graph(), yt, state, ["v1"], sleep=sleeps.append)
    assert sleeps == [2] and yt.inserts == [(PL1, "v1")] and r.deferred == 0 and r.errors == []


def test_rate_limit_twice_defers_video(state):
    yt = FakeYT()
    yt.insert_errors[(PL1, "v1")] = [RateLimitedError("r")] * 2
    r = go(graph(), yt, state, ["v1", "v2"])
    assert r.deferred == 1 and yt.inserts == [(PL1, "v2")]
    assert state.pending_rows() == [("v1", PL1, CH, 0)] and state.failures("v1") == 0


def test_playlist_full_skips_further_inserts(state):
    yt = FakeYT()
    yt.insert_errors[(PL1, "v1")] = [PlaylistFullError("full")]
    r = go(graph(), yt, state, ["v1", "v2"])
    assert yt.calls.count("insert") == 1 and PL1 in r.full_playlists
    assert any("full" in e for e in r.errors)
    assert state.failures("v1") == 0 and state.failures("v2") == 0  # a full playlist is not a failure
    assert state.seen(["v1", "v2"]) == set()


def test_foreign_playlist_is_a_config_error_before_any_work(state):
    yt = FakeYT()
    r = go(graph(PL1, OTHER), yt, state, ["v1"])
    assert r.config_errors and OTHER in r.config_errors[0]
    assert yt.inserts == [] and "videos" not in yt.calls and state.seen(["v1"]) == set()
    assert "Config errors" in runner.render(r)


def test_allow_any_playlist_permits_foreign(state):
    yt = FakeYT()
    r = go(graph(OTHER), yt, state, ["v1"], allow_any_playlist=True)
    assert yt.inserts == [(OTHER, "v1")] and not r.config_errors


def test_unmatched_video_is_marked_seen_and_counted(state):
    yt = FakeYT()
    r = go(keyword_graph("nomatch"), yt, state, ["v1"])
    assert state.seen(["v1"]) == {"v1"} and r.dropped_by_node == {"kw": 1} and yt.inserts == []
    assert "kw: 1" in runner.render(r)


def sub_graph():
    return parse_graph({"version": 1, "nodes": [
        {"id": "s", "type": "source.subscriptions"},
        {"id": "d", "type": "destination.playlist", "params": {"playlist_id": PL1}}],
        "edges": [{"from": "s", "to": "d"}]})


def test_subscriptions_resolved_and_cached_24h(state):
    yt = FakeYT(subs=[CH])
    go(sub_graph(), yt, state, ["v1"])
    assert yt.inserts == [(PL1, "v1")] and yt.calls.count("subscriptions") == 1
    fresh_meter(yt)
    go(sub_graph(), yt, state, ["v2"])
    assert yt.calls.count("subscriptions") == 1  # cached
    later = datetime(2026, 10, 31, 10, 0, tzinfo=timezone.utc)
    runner.run(sub_graph(), yt, state, yt.meter, later, 8000, fetch=fetcher(["v3"]))
    assert yt.calls.count("subscriptions") == 2


def test_quota_day_is_pacific():
    assert runner.quota_day(datetime(2026, 10, 30, 6, 59, tzinfo=timezone.utc)) == "2026-10-29"
    assert runner.quota_day(datetime(2026, 10, 30, 7, 1, tzinfo=timezone.utc)) == "2026-10-30"


def test_error_mapping_for_duplicates_and_full_playlists():
    assert isinstance(_map_error(http_error(409, "videoAlreadyInPlaylist"), "x"), AlreadyInPlaylistError)
    assert isinstance(_map_error(http_error(403, "playlistContainsMaximumNumberOfVideos"), "x"), PlaylistFullError)


# --- CLI ---

def test_cli_auth_expired_exit_2(monkeypatch, capsys):
    def boom():
        raise auth.AuthExpiredError("Google rejected the stored token")

    monkeypatch.setattr(cli, "_client", boom)
    assert cli.main(["run", "--graph", "graphs/example.yaml"]) == 2
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "expired or was revoked" in err and "7 days" in err


def table_counts(s):
    tables = [r[0] for r in s._db.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
    return {t: s._db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}


def only_quota_was_written(units):
    """The real state holds `units` in the quota log and nothing else."""
    s = State()
    try:
        rows = s._db.execute("SELECT units FROM quota_log").fetchall()
        return rows == [(units,)] and {t for t, n in table_counts(s).items() if n} == {"quota_log"}
    finally:
        s.close()


@pytest.mark.parametrize("command", [["run", "--dry-run"], ["preview", "--node", "s"]])
def test_cli_dry_run_and_preview_count_their_quota(monkeypatch, capsys, tmp_path, state, command):
    gpath = tmp_path / "g.json"
    gpath.write_text(json.dumps({"version": 1, "nodes": [
        {"id": "s", "type": "source.subscriptions"},
        {"id": "d", "type": "destination.playlist", "params": {"playlist_id": PL1}}],
        "edges": [{"from": "s", "to": "d"}]}))
    today = runner.quota_day(datetime.now(timezone.utc))
    state.add_quota(today, 100)
    before = table_counts(state)
    yt = FakeYT(subs=[CH])
    monkeypatch.setattr(cli, "_client", lambda: (yt, yt.meter))
    monkeypatch.setattr(runner, "fetch_url", fetcher(["v1", "v2"]))
    assert cli.main([command[0], "--graph", str(gpath), *command[1:]]) == 0
    assert yt.meter.total > 0 and state.quota_used(today) == 100 + yt.meter.total
    assert table_counts(state) == before and state.seen(["v1", "v2"]) == set()  # nothing but the units
    capsys.readouterr()


def test_cli_dry_run_that_fails_still_counts_its_quota(monkeypatch, capsys, tmp_path):
    gpath = tmp_path / "g.json"
    gpath.write_text(json.dumps({"version": 1, "nodes": [
        {"id": "s", "type": "source.channel", "params": {"channel_id": CH}},
        {"id": "d", "type": "destination.playlist", "params": {"playlist_id": PL1}}],
        "edges": [{"from": "s", "to": "d"}]}))
    yt = FakeYT()

    def broken(ids):
        yt._read("videos")
        raise YouTubeError("YouTube API error 400 during videos.list.")

    yt.videos = broken
    monkeypatch.setattr(cli, "_client", lambda: (yt, yt.meter))
    monkeypatch.setattr(runner, "fetch_url", fetcher(["v1"]))
    assert cli.main(["run", "--graph", str(gpath), "--dry-run", "--backfill", "5"]) == 1
    assert only_quota_was_written(2)
    capsys.readouterr()


def test_cli_dry_run_and_preview_end_to_end(monkeypatch, capsys, tmp_path):
    gpath = tmp_path / "g.json"
    gpath.write_text(json.dumps({"version": 1, "nodes": [
        {"id": "s", "type": "source.channel", "params": {"channel_id": CH}},
        {"id": "d", "type": "destination.playlist", "params": {"playlist_id": PL1}}],
        "edges": [{"from": "s", "to": "d"}]}))
    yt = FakeYT()
    monkeypatch.setattr(cli, "_client", lambda: (yt, yt.meter))
    monkeypatch.setattr(runner, "fetch_url", fetcher(["v1"]))
    assert cli.main(["run", "--graph", str(gpath), "--dry-run", "--backfill", "5"]) == 0
    assert "DRY RUN" in capsys.readouterr().out
    assert yt.inserts == [] and only_quota_was_written(yt.meter.total)
    assert cli.main(["run", "--graph", str(gpath)]) == 0  # now v1 has been seen
    capsys.readouterr()
    assert cli.main(["preview", "--graph", str(gpath), "--node", "s"]) == 0
    assert "1 pass, 0 drop" in (out := capsys.readouterr().out) and "v1  title v1" in out
    assert cli.main(["preview", "--graph", str(gpath), "--node", "nope"]) == 1
    capsys.readouterr()


# --- crash recovery, pending queue, accounting ---

class Crash(BaseException):
    """Simulates the process dying; not caught by the run's error handling."""


def test_crash_after_accepted_insert_does_not_reinsert(state):
    yt = FakeYT()
    yt.accept_then_raise[(PL1, "v1")] = [Crash()]
    with pytest.raises(Crash):
        go(graph(), yt, state, ["v1"])
    assert yt.inserts == [(PL1, "v1")] and state.pending_rows() == [("v1", PL1, CH, 1)]
    assert not state.is_filed("v1", PL1) and state.seen(["v1"]) == set()
    fresh_meter(yt)
    r = go(graph(), yt, state, ["v1"])
    assert yt.inserts == [(PL1, "v1")]  # still exactly one copy
    assert state.is_filed("v1", PL1) and state.pending_rows() == [] and state.seen(["v1"]) == {"v1"}
    assert yt.meter.by_call["contains"] == 1 and r.errors == []


def test_timeout_after_accepted_insert_is_verified_not_reinserted(state):
    yt = FakeYT()
    yt.accept_then_raise[(PL1, "v1")] = [TimeoutError("slow")]
    r = go(graph(), yt, state, ["v1"])
    assert any("outcome unknown" in e for e in r.errors) and state.pending_rows() == [("v1", PL1, CH, 1)]
    assert r.deferred == 1
    fresh_meter(yt)
    go(graph(), yt, state, ["v1"])
    assert yt.inserts == [(PL1, "v1")] and state.is_filed("v1", PL1)
    assert yt.meter.total == 2  # playlists.list + the 1-unit check


def test_timeout_before_insert_is_checked_then_inserted_once(state):
    yt = FakeYT()
    yt.insert_errors[(PL1, "v1")] = [TimeoutError("lost")]
    go(graph(), yt, state, ["v1"])
    assert yt.inserts == []
    fresh_meter(yt)
    go(graph(), yt, state, ["v1"])
    assert yt.inserts == [(PL1, "v1")] and yt.calls.count("contains") == 1
    assert state.is_filed("v1", PL1) and state.pending_rows() == []


def test_server_error_is_treated_as_ambiguous(state):
    yt = FakeYT()
    yt.accept_then_raise[(PL1, "v1")] = [ServerError("503")]
    go(graph(), yt, state, ["v1"])
    assert state.pending_rows() == [("v1", PL1, CH, 1)] and state.failures("v1") == 0
    fresh_meter(yt)
    go(graph(), yt, state, ["v1"])
    assert yt.inserts == [(PL1, "v1")]


def test_rejected_insert_leaves_no_maybe_sent_row(state):
    yt = FakeYT()
    yt.insert_errors[(PL1, "v1")] = [YouTubeError("bad")]
    go(graph(), yt, state, ["v1"])
    assert state.pending_rows() == []


def test_deferred_filings_never_count_toward_give_up(state):
    yt = FakeYT()
    yt.insert_errors[(PL1, "v1")] = [YouTubeError("boom")] * 3
    yt.insert_errors[(PL2, "v1")] = [RateLimitedError("r")] * 6
    for _ in range(3):
        fresh_meter(yt)
        go(graph(PL1, PL2), yt, state, ["v1"])
    assert state.failures("v1") == 3 and state.gave_up() == [] and state.seen(["v1"]) == set()
    assert state.pending_rows() == [("v1", PL2, CH, 0)]
    fresh_meter(yt)
    go(graph(PL1, PL2), yt, state, ["v1"])  # no errors left: both filings go through
    assert state.is_filed("v1", PL1) and state.is_filed("v1", PL2) and state.seen(["v1"]) == {"v1"}


def test_budget_rechecked_before_rate_limit_retry(state):
    yt = FakeYT()
    yt.insert_errors[(PL1, "v1")] = [RateLimitedError("r")]
    # 2 reads + one insert fits; after the failed (still charged) insert a second one would not
    r = go(graph(), yt, state, ["v1"], budget=2 + INSERT_COST + 10)
    assert yt.calls.count("insert") == 1 and r.deferred == 1 and yt.inserts == []


def test_units_are_saved_as_they_are_spent(state, monkeypatch):
    yt = FakeYT()

    def die(*a, **k):
        raise Crash()

    monkeypatch.setattr(state, "complete_filing", die)
    with pytest.raises(Crash):
        go(graph(), yt, state, ["v1", "v2"])
    assert state.quota_used(DAY) == yt.meter.total == 3 + INSERT_COST  # playlists, videos, snapshot, one insert


def test_dry_run_leaves_real_state_file_byte_identical(state):
    path = settings.data_dir / "state.db"
    state.add_quota(DAY, 123)
    state.mark_filed("old", PL1, NOW)
    state.queue_pending("q1", PL1, CH, NOW, "deferred")
    state.mark_seen("seen1", CH, NOW)
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    files = sorted(p.name for p in path.parent.iterdir())
    snap = State.throwaway_copy(path)
    r = go(graph(), FakeYT(), snap, ["v1", "v2"], dry_run=True)
    snap.close()
    assert r.projected[PL1] == 3  # two new videos plus the carried-over one
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    assert sorted(p.name for p in path.parent.iterdir()) == files


def test_playlist_contains_costs_one_unit_and_is_read_only():
    svc = FakeService(playlistItems=[{"items": [{"id": "x"}]}, {"items": []}])
    meter = QuotaMeter()
    yt = RealYouTube(svc, meter)
    assert yt.playlist_contains("PL1", "vid") is True and yt.playlist_contains("PL1", "other") is False
    assert meter.total == 2 and meter.by_call == {"playlistItems.list": 2}
    assert svc.log[0] == ("playlistItems", "list", {"part": "id", "playlistId": "PL1", "videoId": "vid", "maxResults": 1})


def test_5xx_maps_to_server_error():
    assert isinstance(_map_error(http_error(503, "backendError"), "x"), ServerError)


# --- follow-ups: full playlists, pending failures, orphaned rows ---

def test_playlist_full_keeps_the_filing_queued(state):
    yt = FakeYT()
    yt.insert_errors[(PL1, "v1")] = [PlaylistFullError("full")]
    go(graph(), yt, state, ["v1", "v2"])
    assert {row[0] for row in state.pending_rows()} == {"v1", "v2"}  # the one that hit it and the one skipped
    assert all(row[3] == 0 for row in state.pending_rows())


def test_full_playlist_is_remembered_for_24_hours(state):
    yt = FakeYT()
    yt.insert_errors[(PL1, "v1")] = [PlaylistFullError("full")]
    go(graph(), yt, state, ["v1"])
    assert state.kv_get("playlist_full:" + PL1) is not None
    fresh_meter(yt)
    before = yt.calls.count("insert")
    later = NOW + timedelta(hours=23)
    r = runner.run(graph(), yt, state, yt.meter, later, 8000, fetch=fetcher(["v1"]), sleep=lambda _s: None)
    assert yt.calls.count("insert") == before and PL1 in r.full_playlists
    assert [row[0] for row in state.pending_rows()] == ["v1"]


def test_full_playlist_is_tried_again_after_24_hours(state):
    yt = FakeYT()
    yt.insert_errors[(PL1, "v1")] = [PlaylistFullError("full")]
    go(graph(), yt, state, ["v1"])
    fresh_meter(yt)
    later = NOW + timedelta(hours=25)
    r = runner.run(graph(), yt, state, yt.meter, later, 8000, fetch=fetcher(["v1"]), sleep=lambda _s: None)
    assert yt.inserts == [(PL1, "v1")] and not r.full_playlists
    assert state.kv_get("playlist_full:" + PL1) is None and state.pending_rows() == []


def test_carried_over_filing_that_keeps_failing_is_given_up_after_three_runs(state):
    yt = FakeYT()
    state.queue_pending("old", PL1, CH, NOW, "deferred")  # not in the feed any more
    yt.insert_errors[(PL1, "old")] = [YouTubeError("nope")] * 3
    for n in (1, 2):
        fresh_meter(yt)
        go(graph(), yt, state, [])
        assert state.failures("old") == n and state.pending_rows() == [("old", PL1, CH, 0)]
    fresh_meter(yt)
    r = go(graph(), yt, state, [])
    assert r.gave_up == ["old"] and state.pending_rows() == [] and state.gave_up() == [("old", "nope")]
    assert yt.inserts == []


def test_pending_rows_for_other_playlists_are_reported_and_kept(state):
    yt = FakeYT()
    state.queue_pending("old", OTHER, CH, NOW, "deferred")
    r = go(graph(), yt, state, [])
    assert r.orphaned == 1 and state.pending_rows() == [("old", OTHER, CH, 0)]
    assert "1 queued filings target playlists not in this graph" in runner.render(r)
    assert yt.inserts == []


# --- error mapping, run lock, network down ---

def test_429_and_resource_exhausted_are_rate_limits():
    assert isinstance(_map_error(http_error(429, ""), "x"), RateLimitedError)
    assert isinstance(_map_error(http_error(403, "RESOURCE_EXHAUSTED"), "x"), RateLimitedError)


def test_409_aborted_is_ambiguous_server_error():
    assert isinstance(_map_error(http_error(409, "SERVICE_UNAVAILABLE"), "x"), ServerError)
    body = json.dumps({"error": {"errors": [{"reason": "conflict"}], "message": "The operation was ABORTED."}}).encode()
    err = _map_error(HttpError(Response({"status": 409}), body), "x")
    assert isinstance(err, ServerError)


def test_videos_list_sends_no_max_results():
    svc = FakeService(videos=[{"items": []}])
    RealYouTube(svc, QuotaMeter()).videos(["a", "b"])
    assert "maxResults" not in svc.log[0][2]


def test_second_real_run_exits_3_while_lock_is_held(monkeypatch, capsys, tmp_path):
    from app.lock import run_lock
    gpath = tmp_path / "g.json"
    gpath.write_text(json.dumps({"version": 1, "nodes": [
        {"id": "s", "type": "source.channel", "params": {"channel_id": CH}},
        {"id": "d", "type": "destination.playlist", "params": {"playlist_id": PL1}}],
        "edges": [{"from": "s", "to": "d"}]}))
    yt = FakeYT()
    monkeypatch.setattr(cli, "_client", lambda: (yt, yt.meter))
    monkeypatch.setattr(runner, "fetch_url", fetcher(["v1"]))
    with run_lock(settings.data_dir / "run.lock"):
        assert cli.main(["run", "--graph", str(gpath)]) == 3
        assert "another run is in progress" in capsys.readouterr().err.lower()
        assert cli.main(["run", "--graph", str(gpath), "--dry-run"]) == 0  # dry runs do not lock
    capsys.readouterr()
    assert yt.inserts == []
    assert cli.main(["run", "--graph", str(gpath)]) == 0  # released afterwards
    capsys.readouterr()


@pytest.mark.parametrize("exc", [TimeoutError(), ConnectionResetError(), httplib2.ServerNotFoundError("dns"),
                                 TransportError("down")])
def test_network_down_exits_4_without_traceback(monkeypatch, capsys, exc):
    def boom():
        raise exc

    monkeypatch.setattr(cli, "_client", boom)
    assert cli.main(["whoami"]) == 4
    err = capsys.readouterr().err
    assert err == "Error: network unavailable, try again later.\n"


# --- premieres and live streams wait until they have aired ---

def test_upcoming_video_is_held_then_filed_once_it_has_aired(state):
    yt = FakeYT()
    yt.live = {"v1": "upcoming", "v2": "live"}
    r = go(graph(), yt, state, ["v1", "v2", "v3"])
    assert yt.inserts == [(PL1, "v3")]
    assert r.held == 2 and state.seen(["v1", "v2", "v3"]) == {"v3"}
    assert "Held until they air: 2" in runner.render(r)
    assert state.recent_runs()[0]["summary"]["held"] == 2
    yt.live = {"v2": "live"}  # the premiere has aired; the stream is still on
    fresh_meter(yt)
    r = go(graph(), yt, state, ["v1", "v2", "v3"])
    assert yt.inserts == [(PL1, "v3"), (PL1, "v1")] and r.held == 1
    assert state.kv_get(runner.HOLD_KEY + "v1") is None  # nothing left behind once it is handled


def test_held_video_is_given_up_after_seven_days(state):
    yt = FakeYT()
    yt.live = {"v1": "upcoming"}
    go(graph(), yt, state, ["v1"])
    later = NOW + runner.HOLD_MAX - timedelta(minutes=1)
    r = runner.run(graph(), yt, state, yt.meter, later, 8000, fetch=fetcher(["v1"]), sleep=lambda _s: None)
    assert r.held == 1 and state.seen(["v1"]) == set()  # the wait counts from the first time it was held
    r = runner.run(graph(), yt, state, yt.meter, NOW + timedelta(days=8), 8000, fetch=fetcher(["v1"]),
                   sleep=lambda _s: None)
    assert yt.inserts == [] and r.held == 0 and state.seen(["v1"]) == {"v1"}
    assert any("v1" in e and "7 days" in e for e in r.errors)
    assert state.kv_get(runner.HOLD_KEY + "v1") is None


def test_dry_run_holds_videos_that_have_not_aired(state):
    yt = FakeYT()
    yt.live = {"v1": "upcoming"}
    r = go(graph(), yt, state, ["v1", "v2"], dry_run=True)
    assert r.held == 1 and sum(r.projected.values()) == 1 and yt.inserts == []
    assert "Held until they air: 1" in runner.render(r)


def test_no_shorts_node_files_a_short_ordinary_video_and_drops_a_real_short(state):
    g = parse_graph({"version": 1, "nodes": [
        {"id": "s", "type": "source.channel", "params": {"channel_id": CH}},
        {"id": "ns", "type": "filter.shorts", "params": {"mode": "exclude"}},
        {"id": "d", "type": "destination.playlist", "params": {"playlist_id": PL1}}],
        "edges": [{"from": "s", "to": "ns"}, {"from": "ns", "to": "d"}]})
    yt = FakeYT()
    yt.durations = {"v1": "PT2M", "s1": "PT40S"}
    yt.shorts = {"s1"}
    r = go(g, yt, state, ["v1", "s1"])
    assert yt.inserts == [(PL1, "v1")] and r.dropped_by_node == {"ns": 1}
    assert yt.calls.count("shorts") == 1
    fresh_meter(yt)
    go(graph(), yt, state, ["v9"])  # no Shorts filter in the graph: the list is not read
    assert yt.calls.count("shorts") == 1


# --- a feed outage ---

class OutageYT(FakeYT):
    """The channel's uploads playlist holds the same videos the feed would have shown."""

    def __init__(self, uploads):
        super().__init__()
        self.uploads = uploads

    def channels_uploads_playlist(self, channel_id):
        self._read("uploads_playlist")
        return "UU" + channel_id[2:]

    def playlist_items(self, playlist_id, max_items):
        self._read("playlist_items")
        return [{"snippet": {"title": f"t {v}", "publishedAt": "2026-10-29T12:00:00Z"},
                 "contentDetails": {"videoId": v}} for v in self.uploads[:max_items]]


def feed_down(_url):
    raise RssError("Could not fetch feed: HTTP Error 404: Not Found")


def test_a_feed_outage_is_reported_with_its_reason_and_costs_one_read_from_the_second_run(state):
    yt = OutageYT(["v1"])
    r = runner.run(graph(), yt, state, yt.meter, NOW, 8000, fetch=feed_down, sleep=lambda _s: None)
    assert yt.inserts == [(PL1, "v1")] and r.errors == [] and r.flood_skipped == 0  # an outage is not a failed run
    assert r.fallback_channels == 1 and r.feed_errors == {"HTTP Error 404: Not Found": 1}
    assert "1 channel(s) read via the uploads playlist: the feed failed for 1 (HTTP Error 404: Not Found: 1)" \
        in runner.render(r)
    summary = state.recent_runs(1)[0]["summary"]
    assert summary["feeds_failed"] == 1 and summary["feed_errors"] == {"HTTP Error 404: Not Found": 1}
    assert yt.calls.count("uploads_playlist") == 1

    yt.uploads = ["v2", "v1"]
    yt.calls.clear()
    fresh_meter(yt)
    r = runner.run(graph(), yt, state, yt.meter, NOW + timedelta(minutes=30), 8000, fetch=feed_down,
                   sleep=lambda _s: None)
    assert yt.inserts == [(PL1, "v1"), (PL1, "v2")]
    assert yt.calls.count("uploads_playlist") == 0 and yt.calls.count("playlist_items") == 1


def test_a_run_with_healthy_feeds_says_nothing_about_feeds(state):
    yt = FakeYT()
    r = go(graph(), yt, state, ["v1"])
    assert r.feed_errors == {} and "uploads playlist" not in runner.render(r)
    assert "feeds_failed" not in state.recent_runs(1)[0]["summary"]


# --- old uploads and the per-run limit ---

def test_uploads_from_before_the_first_run_are_counted_not_filed(state):
    yt = FakeYT()
    feed = feed_xml(CH, ["v1", "ancient"], published={"ancient": "2025-07-01T00:00:00+00:00"})
    r = runner.run(graph(), yt, state, yt.meter, NOW, 8000, fetch=lambda url: feed)
    assert yt.inserts == [(PL1, "v1")] and r.ignored_old == 1
    assert state.seen(["ancient"]) == {"ancient"} and not state.is_filed("ancient", PL1)
    assert "Ignored 1 upload(s) from before a channel's first run" in runner.render(r)


def five_videos(yt):
    """v1 is the oldest upload, v5 the newest."""
    ids = [f"v{i}" for i in range(1, 6)]
    yt.published = {v: f"2026-10-2{i}T00:00:00Z" for i, v in enumerate(ids, start=1)}
    return ids


def test_a_run_files_at_most_the_limit_and_skips_the_rest_for_good(state):
    yt = FakeYT()
    r = go(graph(), yt, state, five_videos(yt), max_filed=3)
    assert sorted(v for _p, v in yt.inserts) == ["v3", "v4", "v5"]  # the newest three
    assert r.flood_skipped == 2 and r.filed[PL1] == 3 and r.deferred == 0
    assert state.seen(["v1", "v2"]) == {"v1", "v2"} and state.pending_rows() == []
    assert not state.is_filed("v1", PL1)
    assert any("more than the limit of 3" in e and "v1" in e and "v2" in e for e in r.errors)
    assert "flood_skipped" in state.recent_runs(1)[0]["summary"] and "limit of 3" in state.recent_runs(1)[0]["summary"]["error"]
    fresh_meter(yt)
    again = go(graph(), yt, state, five_videos(yt), max_filed=3)
    assert len(yt.inserts) == 3 and again.flood_skipped == 0 and again.errors == []  # the skipped stay skipped


def test_a_run_at_the_limit_is_untouched(state):
    yt = FakeYT()
    r = go(graph(), yt, state, five_videos(yt), max_filed=5)
    assert len(yt.inserts) == 5 and r.flood_skipped == 0 and r.errors == []
    assert "error" not in state.recent_runs(1)[0]["summary"]


def test_no_limit_by_default(state):
    yt = FakeYT()
    r = go(graph(), yt, state, [f"v{i}" for i in range(14)])  # under a full feed of 15
    assert len(yt.inserts) == 14 and r.flood_skipped == 0


def test_videos_a_filter_drops_do_not_count_toward_the_limit(state):
    yt = FakeYT()
    ids = five_videos(yt)
    r = go(keyword_graph("title v5"), yt, state, ids, max_filed=1)  # only v5 matches the keyword
    assert yt.inserts == [(PL1, "v5")] and r.flood_skipped == 0 and r.errors == []


def test_carried_over_filings_do_not_count_toward_the_limit(state):
    yt = FakeYT()
    state.queue_pending("p1", PL1, CH, NOW, "deferred")
    r = go(graph(), yt, state, five_videos(yt)[:3], max_filed=3)
    assert len(yt.inserts) == 4 and r.flood_skipped == 0


def test_dry_run_shows_what_the_limit_would_skip(state):
    yt = FakeYT()
    snap = State.throwaway_copy()
    r = go(graph(), yt, snap, five_videos(yt), max_filed=3, dry_run=True)
    snap.close()
    assert r.projected[PL1] == 3 and r.flood_skipped == 2 and yt.inserts == []
    assert state.seen(["v1"]) == set()
    assert "more than the limit of 3" in runner.render(r)


def test_cli_exits_6_when_the_limit_skipped_videos(monkeypatch, capsys, tmp_path, state):
    state.close()
    yt = FakeYT()
    monkeypatch.setattr(cli, "_client", lambda: (yt, yt.meter))
    monkeypatch.setattr(runner, "fetch_url", fetcher(five_videos(yt)))
    monkeypatch.setattr(settings, "max_filed_per_run", 3)
    gpath = tmp_path / "g.yaml"
    gpath.write_text(json.dumps({"version": 1, "nodes": [
        {"id": "s", "type": "source.channel", "params": {"channel_id": CH}},
        {"id": "d", "type": "destination.playlist", "params": {"playlist_id": PL1}}],
        "edges": [{"from": "s", "to": "d"}]}), encoding="utf-8")
    assert cli.main(["run", "--graph", str(gpath)]) == 6
    assert len(yt.inserts) == 3 and "more than the limit of 3" in capsys.readouterr().out
    assert cli.main(["run", "--graph", str(gpath)]) == 0  # the next run is clean


def test_limit_setting_defaults_to_25():
    from app.config import Settings
    assert Settings().max_filed_per_run == 25
