"""Playlist snapshots: saved before every change the sorter makes, listed, and restored."""
import json
from datetime import timedelta

import pytest

from app import cli, queue, snapshots
from app import run as runner
from app.config import settings
from app.state import State
from app.youtube import DELETE_COST, INSERT_COST, ServerError
from tests.test_detect import CH, KNOWN_SINCE
from tests.test_queue import CEILING, pl_item, ref, with_queue
from tests.test_run import DAY, NOW, PL1, PL2, FakeYT, fetcher, go, graph


@pytest.fixture
def state():
    s = State()
    s.mark_channel_known(CH, KNOWN_SINCE)
    yield s
    s.close()


def mine(playlist_id=PL1, n=2):
    """Items the owner put there himself."""
    return [pl_item(f"own{i}", f"mine{i}", playlist_id, f"2026-10-0{i}T00:00:00Z") for i in range(1, n + 1)]


def videos_in(state, snapshot_id):
    return [i.video_id for i in snapshots.load(state, snapshot_id).items]


# --- taken before a run adds to a playlist ---

def test_a_run_saves_the_playlist_before_adding_to_it(state):
    yt = FakeYT()
    yt.queues[PL1] = mine()
    go(graph(), yt, state, ["v1", "v2"])
    [snap] = state.snapshots()
    assert (snap["playlist_id"], snap["reason"], snap["count"]) == (PL1, "run", 2)
    assert snap["taken_at"] == NOW.isoformat()
    assert videos_in(state, snap["id"]) == ["mine1", "mine2"]
    assert yt.calls.index("queue_items") < yt.calls.index("insert")
    assert yt.calls.count("queue_items") == 1 and len(yt.inserts) == 2  # one listing per playlist per run


def test_each_destination_playlist_gets_its_own_snapshot(state):
    yt = FakeYT()
    yt.queues[PL1], yt.queues[PL2] = mine(PL1), mine(PL2, n=1)
    go(graph(PL1, PL2), yt, state, ["v1"])
    assert sorted((s["playlist_id"], s["count"]) for s in state.snapshots()) == [(PL1, 2), (PL2, 1)]


def test_a_run_that_adds_nothing_takes_no_snapshot(state):
    yt = FakeYT()
    go(graph(), yt, state, [])
    assert state.snapshots() == [] and "queue_items" not in yt.calls


def test_a_dry_run_takes_no_snapshot(state):
    yt = FakeYT()
    snap = State.throwaway_copy()
    go(graph(), yt, snap, ["v1"], dry_run=True)
    assert snap.snapshots() == [] and "queue_items" not in yt.calls
    snap.close()


def test_without_a_snapshot_nothing_is_added(state):
    yt = FakeYT()
    working = yt.queue_items

    def broken(playlist_id):
        raise ServerError("YouTube server error 500 during playlistItems.list.")

    yt.queue_items = broken
    r = go(graph(), yt, state, ["v1", "v2"])
    assert yt.inserts == [] and state.snapshots() == []
    assert sorted(v for v, _p, _c, _a in state.pending_rows()) == ["v1", "v2"]  # kept for the next run
    assert len([e for e in r.errors if "snapshot" in e]) == 1  # said once, not per video
    yt.queue_items = working
    go(graph(), yt, state, ["v1", "v2"])
    assert sorted(v for _p, v in yt.inserts) == ["v1", "v2"] and len(state.snapshots()) == 1


def test_an_unchanged_playlist_is_not_saved_twice(state):
    yt = FakeYT()
    yt.queues[PL1] = mine()
    go(graph(), yt, state, ["v1"])
    runner.run(graph(), yt, state, yt.meter, NOW + timedelta(minutes=30), 8000, fetch=fetcher(["v1", "v2"]))
    assert len(state.snapshots()) == 1  # the fake playlist did not change in between
    yt.queues[PL1].append(pl_item("s1", "v1", PL1, "2026-10-30T09:00:05Z"))
    runner.run(graph(), yt, state, yt.meter, NOW + timedelta(minutes=60), 8000, fetch=fetcher(["v1", "v2", "v3"]))
    assert [s["count"] for s in state.snapshots()] == [3, 2]  # newest first


def test_only_the_newest_snapshots_of_a_playlist_are_kept(state, monkeypatch):
    monkeypatch.setattr(snapshots, "KEEP", 2)
    for n in range(1, 5):
        snapshots.take(state, PL1, snapshots.items_from_raw(mine(n=n)), NOW + timedelta(minutes=n), "run")
    snapshots.take(state, PL2, snapshots.items_from_raw(mine(PL2)), NOW, "run")
    assert [(s["playlist_id"], s["count"]) for s in state.snapshots()] == [(PL1, 4), (PL1, 3), (PL2, 2)]


# --- taken before a tick removes from the queue ---

def test_a_tick_saves_the_queue_before_removing_from_it(state):
    yt = FakeYT()
    yt.queues[PL1] = mine()
    with_queue(state, PL1)
    assert queue.tick(yt, state, NOW, ref("own1", "mine1", PL1), CEILING) == "removed"
    [snap] = state.snapshots()
    assert (snap["reason"], snap["count"]) == ("tick", 2) and videos_in(state, snap["id"]) == ["mine2", "mine1"]
    assert yt.calls == ["queue_items", "videos", "delete"]  # the listing the tick needs anyway: no extra quota


# --- restore ---

def test_plan_removes_what_was_added_and_adds_what_was_removed():
    before = snapshots.items_from_raw(mine(n=3))
    now_raw = [mine(n=3)[0], mine(n=3)[2], pl_item("s1", "junk1", PL1, "2026-10-30T10:00:00Z")]
    remove, add = snapshots.plan(before, snapshots.items_from_raw(now_raw))
    assert [i.item_id for i in remove] == ["s1"] and [i.video_id for i in add] == ["mine2"]


def flooded(state, yt):
    """A snapshot of two own items, then the playlist gains two unwanted items and loses one of the owner's."""
    snap_id = snapshots.take(state, PL1, snapshots.items_from_raw(mine()), NOW, "run")
    yt.queues[PL1] = [mine()[0], pl_item("s1", "junk1", PL1, "2026-10-30T10:00:00Z"),
                      pl_item("s2", "junk2", PL1, "2026-10-30T10:00:01Z")]
    return snap_id


def test_restore_without_apply_only_reports(state):
    yt = FakeYT()
    snap_id = flooded(state, yt)
    result = snapshots.restore(yt, state, NOW + timedelta(hours=1), snap_id, apply=False, ceiling=CEILING)
    assert [i.video_id for i in result.remove] == ["junk1", "junk2"] and [i.video_id for i in result.add] == ["mine2"]
    assert (result.removed, result.added) == (0, 0)
    assert yt.deletes == [] and yt.inserts == [] and len(state.snapshots()) == 1


def test_restore_puts_the_playlist_back_and_saves_the_state_it_replaced(state):
    yt = FakeYT()
    snap_id = flooded(state, yt)
    later = NOW + timedelta(hours=1)
    before = state.quota_used(DAY)
    result = snapshots.restore(yt, state, later, snap_id, apply=True, ceiling=CEILING)
    assert sorted(yt.deletes) == ["s1", "s2"] and yt.inserts == [(PL1, "mine2")]
    assert (result.removed, result.added, result.stopped) == (2, 1, "")
    newest = state.snapshots()[0]
    assert (newest["reason"], newest["count"]) == ("restore", 3)  # so the restore itself can be undone
    assert state.quota_used(DAY) == before + 2 + 2 * DELETE_COST + INSERT_COST  # playlists, listing, changes


def test_restore_stops_at_the_quota_ceiling(state):
    yt = FakeYT()
    snap_id = flooded(state, yt)
    state.add_quota(DAY, CEILING - DELETE_COST - 2)  # room for the two reads and one change
    result = snapshots.restore(yt, state, NOW, snap_id, apply=True, ceiling=CEILING)
    assert len(yt.deletes) == 1 and yt.inserts == [] and "quota" in result.stopped


def test_restore_refuses_a_playlist_that_is_not_owned_and_an_unknown_snapshot(state):
    yt = FakeYT(owned=[PL2])
    snap_id = flooded(state, yt)
    with pytest.raises(snapshots.SnapshotError, match="not one of your playlists"):
        snapshots.restore(yt, state, NOW, snap_id, apply=True, ceiling=CEILING)
    with pytest.raises(snapshots.SnapshotError, match="No snapshot 999"):
        snapshots.restore(yt, state, NOW, 999, apply=True, ceiling=CEILING)
    assert yt.deletes == [] and yt.inserts == []


# --- CLI ---

def test_cli_lists_snapshots_and_restores(monkeypatch, capsys, state):
    yt = FakeYT()
    snap_id = flooded(state, yt)
    state.close()
    monkeypatch.setattr(cli, "_client", lambda: (yt, yt.meter))

    assert cli.main(["snapshots"]) == 0
    out = capsys.readouterr().out
    assert f"{snap_id:>4}" in out and PL1 in out and "2 items" in out and "run" in out

    assert cli.main(["snapshots", "--snapshot", str(snap_id)]) == 0
    assert "mine1" in capsys.readouterr().out

    assert cli.main(["restore", "--snapshot", str(snap_id)]) == 0
    out = capsys.readouterr().out
    assert "junk1" in out and "mine2" in out and "Nothing was changed" in out and yt.deletes == []

    assert cli.main(["restore", "--snapshot", str(snap_id), "--apply"]) == 0
    assert "Removed 2, added 1" in capsys.readouterr().out and sorted(yt.deletes) == ["s1", "s2"]

    assert cli.main(["restore", "--snapshot", "999", "--apply"]) == 1
    assert "No snapshot 999" in capsys.readouterr().err


def test_cli_restore_waits_for_a_run_to_finish(monkeypatch, capsys, state):
    from app.lock import run_lock
    yt = FakeYT()
    snap_id = flooded(state, yt)
    state.close()
    monkeypatch.setattr(cli, "_client", lambda: (yt, yt.meter))
    with run_lock(settings.data_dir / "run.lock"):
        assert cli.main(["restore", "--snapshot", str(snap_id), "--apply"]) == 3
    assert "run is in progress" in capsys.readouterr().err and yt.deletes == []


def test_cli_restore_needs_a_snapshot_id(capsys):
    with pytest.raises(SystemExit):
        cli.main(["restore"])
    assert "--snapshot is required" in capsys.readouterr().err


def test_snapshot_rows_survive_a_reopen(tmp_path):
    s = State()
    snapshots.take(s, PL1, snapshots.items_from_raw(mine()), NOW, "run")
    s.close()
    s = State()
    assert json.loads(s._db.execute("SELECT items FROM snapshots").fetchone()[0])[0][1] == "mine1"
    assert settings.data_dir.joinpath("state.db").exists()
    s.close()
