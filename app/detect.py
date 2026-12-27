"""Find uploads not yet processed: RSS first (free), the uploads playlist as a fallback, then enrich via videos.list."""
import re
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Callable

from app.rss import FEED_SIZE, FeedEntry, FeedReader, Fetcher, RssError, fetch_url
from app.state import State
from app.youtube import ForbiddenError, NotFoundError, QuotaExceededError, RateLimitedError, YouTubeAPI

SHORT_MAX_SECONDS = 180  # a Short is at most 3 minutes long, but so are many ordinary videos
SHORT_FALLBACK_SECONDS = 60  # when a channel's Shorts list cannot be read, only this short counts as a Short
FALLBACK_MAX_ITEMS = 50
# Only uploads from after a channel's first run are new. The feed can lag by minutes, so an upload from shortly
# before the first run may show up only on the second; anything older than this before it is never filed.
FIRST_RUN_GRACE = timedelta(days=1)
# kv: channel id -> the id of its uploads playlist. It never changes, so it is asked for once (1 unit) and kept;
# a channel whose feed is down then costs 1 unit a run to read, not 2.
UPLOADS_KEY = "uploads_playlist:"
FEED_ERROR_PREFIX = "Could not fetch feed: "

_DURATION = re.compile(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$")


def parse_duration(iso: str) -> int:
    """ISO 8601 duration as returned by videos.list (e.g. PT1H2M3S) in seconds; unparseable gives 0."""
    m = _DURATION.match(iso or "")
    if not m:
        return 0
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return ((d * 24 + h) * 60 + mi) * 60 + s


@dataclass(frozen=True)
class Video:
    video_id: str
    channel_id: str
    title: str
    description: str
    tags: tuple[str, ...]
    category_id: str
    live_broadcast_content: str
    published_at: datetime
    duration_seconds: int
    # The API has no Shorts flag. detect_new sets it from the channel's Shorts list (see _mark_shorts) when the
    # graph has a Shorts filter; otherwise it stays False.
    is_short: bool


@dataclass
class Detection:
    videos: list[Video] = field(default_factory=list)
    fallback_channels: list[str] = field(default_factory=list)  # channels read via the uploads playlist
    feed_errors: Counter = field(default_factory=Counter)  # why feeds failed -> how many channels (after retries)
    # (channel_id, what went wrong): skipped channels, and channels whose Shorts list could not be read
    errors: list[tuple[str, str]] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)  # ids missing from videos.list; already marked seen
    # unseen ids uploaded before their channel's first run (see _channel_fresh); marked seen, never filed
    ignored_old: list[str] = field(default_factory=list)


def to_video(item: dict[str, Any]) -> Video:
    sn = item["snippet"]
    seconds = parse_duration(item.get("contentDetails", {}).get("duration", ""))
    live = sn.get("liveBroadcastContent", "none")
    return Video(
        video_id=item["id"],
        channel_id=sn["channelId"],
        title=sn.get("title", ""),
        description=sn.get("description", ""),
        tags=tuple(sn.get("tags", [])),
        category_id=sn.get("categoryId", ""),
        live_broadcast_content=live,
        published_at=datetime.fromisoformat(sn["publishedAt"]),
        duration_seconds=seconds,
        is_short=False,
    )


def _playlist_entries(
    yt: YouTubeAPI, channel_id: str, max_items: int, state: State | None = None, at: datetime | None = None
) -> list[FeedEntry]:
    """The channel's newest uploads from its uploads playlist: 1 unit, or 2 the first time.

    With `state`, the playlist's id is read from the ids kept there; with `at` as well, a newly looked up id is
    kept (a preview passes no `at`: it must not write). A kept id that YouTube no longer knows is looked up again.
    """
    key = UPLOADS_KEY + channel_id
    kept = state.kv_get(key) if state is not None else None
    if kept:
        try:
            return _read_uploads(yt, channel_id, kept[0], max_items)
        except NotFoundError:
            if at is not None:
                state.kv_delete(key)
    playlist = yt.channels_uploads_playlist(channel_id)
    entries = _read_uploads(yt, channel_id, playlist, max_items)
    if state is not None and at is not None:
        state.kv_set(key, playlist, at)
    return entries


def _read_uploads(yt: YouTubeAPI, channel_id: str, playlist: str, max_items: int) -> list[FeedEntry]:
    entries = []
    for it in yt.playlist_items(playlist, max_items):
        cd, sn = it.get("contentDetails", {}), it["snippet"]
        published = cd.get("videoPublishedAt") or sn["publishedAt"]
        entries.append(FeedEntry(cd["videoId"], channel_id, sn.get("title", ""), datetime.fromisoformat(published)))
    return entries


def _why(err: RssError) -> str:
    """A feed failure as a short reason to count by, e.g. "HTTP Error 404: Not Found"."""
    return str(err).removeprefix(FEED_ERROR_PREFIX).rstrip(".")


def detect_new(
    channel_ids: list[str],
    yt: YouTubeAPI,
    state: State,
    now: Callable[[], datetime],
    fetch: Fetcher = fetch_url,
    backfill: int = 0,
    fallback_max_items: int = FALLBACK_MAX_ITEMS,
    need_shorts: bool = False,
) -> Detection:
    """Unseen, enriched uploads for the channels.

    A channel's first run marks its current items as seen (no flood) and returns only the newest `backfill`.
    Returned videos are not marked seen: the caller marks them once they are handled. Videos that videos.list no
    longer returns (private/deleted) are marked seen here and listed in `dropped`. A channel that is not found or
    forbidden is recorded in `errors`; quota and rate-limit errors propagate. With `need_shorts`, `is_short` is set
    from each channel's Shorts list (one read per channel that has a video of 3 minutes or less).
    """
    result = Detection()
    pending: list[FeedEntry] = []
    feeds = FeedReader(fetch)
    for ch in channel_ids:
        try:
            fresh, via_playlist, old = _channel_fresh(
                ch, yt, state, now, feeds, backfill, fallback_max_items, result.feed_errors)
        except (NotFoundError, ForbiddenError) as err:
            # one dead or terminated channel must not stop the others; quota and rate errors still propagate
            result.errors.append((ch, type(err).__name__))
            continue
        if via_playlist:
            result.fallback_channels.append(ch)
        result.ignored_old.extend(old)
        pending.extend(fresh)

    result.videos, missing = _enrich(pending, yt)
    channel_of = {e.video_id: e.channel_id for e in pending}
    for vid in missing:  # marked seen here so it is not re-requested every run
        result.dropped.append(vid)
        state.mark_seen(vid, channel_of[vid], now())
    if need_shorts:
        result.videos = _mark_shorts(result.videos, yt, result)
    return result


def detect_latest(
    channel_ids: list[str], yt: YouTubeAPI, per_channel: int, fetch: Fetcher = fetch_url, need_shorts: bool = False,
    state: State | None = None,
) -> Detection:
    """The newest `per_channel` uploads of each channel, whether or not a run has seen them. For previews.

    It marks nothing and writes nothing: `state` is only read, for the uploads playlist ids kept there. A working
    feed holds a channel's newest 15, so asking for more gets 15. Errors are handled as in detect_new.
    """
    result = Detection()
    entries: list[FeedEntry] = []
    feeds = FeedReader(fetch)
    for ch in channel_ids:
        try:
            try:
                listed = feeds.read(ch)
            except RssError as err:
                result.feed_errors[_why(err)] += 1
                listed = _playlist_entries(yt, ch, per_channel, state)
                result.fallback_channels.append(ch)
        except (NotFoundError, ForbiddenError) as err:
            result.errors.append((ch, type(err).__name__))
            continue
        entries.extend(sorted(listed, key=lambda e: e.published, reverse=True)[:per_channel])
    result.videos, result.dropped = _enrich(entries, yt)
    if need_shorts:
        result.videos = _mark_shorts(result.videos, yt, result)
    return result


def _enrich(entries: list[FeedEntry], yt: YouTubeAPI) -> tuple[list[Video], list[str]]:
    """The entries as full videos, and the ids videos.list no longer returns (private or deleted since upload)."""
    if not entries:
        return [], []
    unique = list(dict.fromkeys(e.video_id for e in entries))  # the same video can appear in two feeds
    by_id = {v["id"]: v for v in yt.videos(unique)}  # batched at 50 by the wrapper
    return [to_video(by_id[vid]) for vid in unique if vid in by_id], [vid for vid in unique if vid not in by_id]


def _mark_shorts(videos: list[Video], yt: YouTubeAPI, result: Detection) -> list[Video]:
    """Set `is_short` from the Shorts list of each channel with a video short enough to be one.

    A channel whose list cannot be read falls back to "60 seconds or less" and is noted in `result.errors`; quota
    and rate-limit errors propagate.
    """
    candidates = [
        v for v in videos if v.live_broadcast_content == "none" and 0 < v.duration_seconds <= SHORT_MAX_SECONDS
    ]
    shorts: dict[str, set[str] | None] = {}
    for ch in dict.fromkeys(v.channel_id for v in candidates):
        try:
            shorts[ch] = yt.shorts_ids(ch)
        except (QuotaExceededError, RateLimitedError):
            raise
        except Exception as err:  # any other failure: fall back for this channel only
            shorts[ch] = None
            why = f"Shorts list unreadable ({type(err).__name__})"
            result.errors.append((ch, f"{why}; counting {SHORT_FALLBACK_SECONDS} seconds or less as a Short"))
    marked = {v.video_id for v in candidates if (
        v.video_id in shorts[v.channel_id] if shorts[v.channel_id] is not None
        else v.duration_seconds <= SHORT_FALLBACK_SECONDS
    )}
    return [replace(v, is_short=True) if v.video_id in marked else v for v in videos]


def _channel_fresh(
    ch: str, yt: YouTubeAPI, state: State, now: Callable[[], datetime], feeds: FeedReader, backfill: int,
    fallback_max: int, feed_errors: Counter,
) -> tuple[list[FeedEntry], bool, list[str]]:
    """Unseen entries for one channel, whether the uploads playlist was needed, and the old ids that were ignored.

    A listing can hold uploads that were never marked seen although they are old: the uploads playlist returns up
    to 50 where the feed that marked the channel's first run held 15, and a deleted video lets an older one into
    the feed. So on a known channel an unseen entry from before the first run is marked seen and not returned.
    """
    via_playlist = False
    try:
        entries = feeds.read(ch)
    except RssError as err:
        feed_errors[_why(err)] += 1
        entries, via_playlist = _playlist_entries(yt, ch, fallback_max, state, now()), True
    known_since = state.channel_first_run(ch)
    first_run = known_since is None
    # a full feed where nothing is known suggests more than FEED_SIZE uploads since the last run
    if not first_run and not via_playlist and len(entries) >= FEED_SIZE and not state.seen([e.video_id for e in entries]):
        entries, via_playlist = _playlist_entries(yt, ch, fallback_max, state, now()), True

    seen = state.seen([e.video_id for e in entries])
    fresh = [e for e in entries if e.video_id not in seen]
    if first_run:
        fresh.sort(key=lambda e: e.published, reverse=True)
        for e in fresh[backfill:]:
            state.mark_seen(e.video_id, ch, now())
        fresh = fresh[:backfill]
        state.mark_channel_known(ch, now())
        return fresh, via_playlist, []
    old = [e for e in fresh if e.published < known_since - FIRST_RUN_GRACE]
    for e in old:
        state.mark_seen(e.video_id, ch, now())
    ignored = {e.video_id for e in old}
    return [e for e in fresh if e.video_id not in ignored], via_playlist, [e.video_id for e in old]
