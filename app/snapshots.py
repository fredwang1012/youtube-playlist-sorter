"""Playlist snapshots: the item list of a playlist, saved just before the sorter changes it, and restore.

A snapshot is taken before a run's first insert into a playlist, before a tick removes from the queue and before a
restore. If a run cannot take one, it adds nothing to that playlist. Snapshots live in the state database; the
newest KEEP per playlist are kept, and a playlist that has not changed since its last snapshot is not saved again.

restore makes a playlist match a snapshot again: it removes the items added since and adds back the videos removed
since. It is the one caller of playlistItems.delete besides app.queue.tick, runs only from the CLI, and changes
nothing unless asked to apply.
"""
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.state import State
from app.youtube import DELETE_COST, INSERT_COST, AlreadyInPlaylistError, NotFoundError, YouTubeAPI, YouTubeError

KEEP = 100  # snapshots kept per playlist


class SnapshotError(Exception):
    """A problem the user can fix; the message says what."""


@dataclass(frozen=True)
class Item:
    item_id: str
    video_id: str
    title: str
    channel: str
    added_at: str


@dataclass(frozen=True)
class Snapshot:
    id: int
    playlist_id: str
    taken_at: str
    reason: str
    items: list[Item]


@dataclass
class Restore:
    snapshot: Snapshot
    remove: list[Item]  # in the playlist now, not in the snapshot
    add: list[Item]  # in the snapshot, not in the playlist now
    removed: int = 0
    added: int = 0
    stopped: str = ""  # why it stopped early, if it did
    errors: list[str] = field(default_factory=list)


def items_from_raw(raw: list[dict[str, Any]]) -> list[Item]:
    """Items from raw playlistItems resources, in the order given."""
    out = []
    for r in raw:
        sn = r.get("snippet", {})
        video_id = r.get("contentDetails", {}).get("videoId") or sn.get("resourceId", {}).get("videoId", "")
        out.append(Item(r["id"], video_id, sn.get("title", ""), sn.get("videoOwnerChannelTitle") or "",
                        sn.get("publishedAt", "")))
    return out


def take(state: State, playlist_id: str, items: list[Item], now: datetime, reason: str) -> int | None:
    """Save the playlist's items; None when they are the same as its newest snapshot."""
    blob = json.dumps([[i.item_id, i.video_id, i.title, i.channel, i.added_at] for i in items],
                      ensure_ascii=False, separators=(",", ":"))
    if state.latest_snapshot_items(playlist_id) == blob:
        return None
    snapshot_id = state.add_snapshot(playlist_id, now, reason, len(items), blob)
    state.prune_snapshots(playlist_id, KEEP)
    return snapshot_id


def load(state: State, snapshot_id: int) -> Snapshot:
    row = state.snapshot(snapshot_id)
    if row is None:
        raise SnapshotError(f"No snapshot {snapshot_id}. List them with: python -m app.cli snapshots")
    items = [Item(*fields) for fields in json.loads(row["items"])]
    return Snapshot(row["id"], row["playlist_id"], row["taken_at"], row["reason"], items)


def plan(snapshot: list[Item], current: list[Item]) -> tuple[list[Item], list[Item]]:
    """(items to remove, items to add back) so the playlist holds the snapshot's videos again."""
    wanted = {i.video_id for i in snapshot}
    present = {i.video_id for i in current}
    return [i for i in current if i.video_id not in wanted], [i for i in snapshot if i.video_id not in present]


def restore(yt: YouTubeAPI, state: State, now: datetime, snapshot_id: int, apply: bool, ceiling: int) -> Restore:
    """Make the playlist match the snapshot. Without `apply` only the plan is returned.

    The playlist must be one of the signed-in account's own. Before the first change the current items are saved
    as a snapshot of their own, so a restore can be undone. It stops at the first API error and before a change
    that would take the day's quota past `ceiling`; running it again continues where it stopped.
    """
    from app.run import quota_day  # app.run imports this module

    snap = load(state, snapshot_id)
    day = quota_day(now)
    charged = yt.meter.total

    def charge() -> None:
        nonlocal charged
        if yt.meter.total - charged:
            state.add_quota(day, yt.meter.total - charged)
            charged = yt.meter.total

    try:
        if snap.playlist_id not in {p["id"] for p in yt.my_playlists()}:
            raise SnapshotError(f"Playlist {snap.playlist_id} is not one of your playlists.")
        current = items_from_raw(yt.queue_items(snap.playlist_id))
    finally:
        charge()
    remove, add = plan(snap.items, current)
    result = Restore(snap, remove, add)
    if not apply or not (remove or add):
        return result

    take(state, snap.playlist_id, current, now, "restore")
    steps = [(DELETE_COST, i, "remove") for i in remove] + [(INSERT_COST, i, "add") for i in add]
    for cost, item, what in steps:
        if state.quota_used(day) + cost > ceiling:
            result.stopped = "today's YouTube quota is nearly used up; run it again after midnight Pacific time"
            break
        try:
            if what == "remove":
                yt.remove_playlist_item(item.item_id)
                result.removed += 1
            else:
                yt.insert_into_playlist(snap.playlist_id, item.video_id)
                result.added += 1
        except NotFoundError:
            if what == "add":  # the video itself is gone from YouTube: nothing to add back
                result.errors.append(f"{item.video_id} ({item.title}) no longer exists on YouTube")
        except AlreadyInPlaylistError:
            pass
        except YouTubeError as err:
            result.stopped = str(err)
            break
        finally:
            charge()
    return result
