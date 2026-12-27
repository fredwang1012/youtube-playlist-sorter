"""Preview: try a graph on the latest uploads of its channels, whether or not a run has already handled them.

A dry run (app.run) answers "what would the next run do", which is nothing right after a run. A preview answers "what
do these rules let through", so filters can be tuned at any time. It never writes to YouTube. `state` is only a source
of what has been seen, but resolving subscriptions caches them in it, so callers pass a throwaway copy. A topic
filter in the graph asks the model here too (within the judge's limit); its answers are saved for the real run.
"""
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime

from app.detect import FIRST_RUN_GRACE, Video, detect_latest
from app import llm
from app.graph import Graph, TraceEntry, execute
from app.rss import Fetcher
from app.run import HELD_STATES, channels_to_read
from app.state import State
from app.youtube import YouTubeAPI

PER_CHANNEL = 10


@dataclass(frozen=True)
class Tested:
    video: Video
    trace: list[TraceEntry]  # every node the video reached, with the outcome and the reason
    new: bool  # no run has handled it yet, so the next one would


@dataclass
class Preview:
    per_channel: int
    channels: int
    tested: list[Tested] = field(default_factory=list)  # newest first
    held: list[Video] = field(default_factory=list)  # premieres and live streams; a run waits until they have aired
    notes: list[str] = field(default_factory=list)

    def at(self, node_id: str) -> tuple[list[tuple[Tested, str]], list[tuple[Tested, str]]]:
        """((video, reason) that pass the node or are filed by it, (video, reason) it drops)."""
        passed, dropped = [], []
        for t in self.tested:
            for e in t.trace:
                if e.node_id == node_id and e.outcome != "wait":
                    (dropped if e.outcome == "drop" else passed).append((t, e.reason))
        return passed, dropped

    def waiting_at(self, node_id: str) -> list[tuple[Tested, str]]:
        """(video, reason) the topic filter has no answer for at this node, or that wait for it further on."""
        return [(t, e.reason) for t in self.tested for e in t.trace if e.node_id == node_id and e.outcome == "wait"]


def preview(
    graph: Graph,
    yt: YouTubeAPI,
    state: State,
    now: datetime,
    fetch: Fetcher,
    per_channel: int = PER_CHANNEL,
    max_filed: int = 0,
    judge: llm.Judge | None = None,
) -> Preview:
    channels, subs, need_shorts = channels_to_read(graph, yt, state, now)
    detection = detect_latest(channels, yt, per_channel, fetch=fetch, need_shorts=need_shorts, state=state)
    videos = sorted(detection.videos, key=lambda v: v.published_at, reverse=True)
    result = Preview(per_channel, len(channels), notes=[f"channel {ch}: {why}" for ch, why in detection.errors])
    result.held = [v for v in videos if v.live_broadcast_content in HELD_STATES]
    videos = [v for v in videos if v.live_broadcast_content not in HELD_STATES]
    ran = execute(graph, videos, now, subscriptions=subs, judge=judge)
    seen = state.seen([v.video_id for v in videos])
    result.tested = [
        Tested(v, ran.traces[v.video_id], v.video_id not in seen and _after_first_run(v, state)) for v in videos
    ]
    filed = {vid for vid, _pid in ran.filings}
    waiting = sum(1 for t in result.tested if t.new and t.video.video_id in filed)
    if max_filed and waiting > max_filed:
        result.notes.append(
            f"{waiting} new videos would be filed at once, more than the limit of {max_filed} per run "
            "(MAX_FILED_PER_RUN): the next run would file the newest and skip the rest for good."
        )
    for why, n in Counter(ran.waiting.values()).items():
        result.notes.append(f"topic filter: {why}; {n} video(s) got no answer")
    return result


def _after_first_run(v: Video, state: State) -> bool:
    """A run files nothing from before its channel's first run, and nothing at all on that first run."""
    first_run = state.channel_first_run(v.channel_id)
    return first_run is not None and v.published_at >= first_run - FIRST_RUN_GRACE


def render_node(p: Preview, node_id: str) -> str:
    passed, dropped = p.at(node_id)
    lines = [
        f"Tested the newest {p.per_channel} videos of each of {p.channels} channel(s), already handled or not.",
        f"node {node_id}: {len(passed)} pass, {len(dropped)} drop",
    ]
    for heading, rows in (("Pass:", passed), ("Drop:", dropped), ("No answer yet:", p.waiting_at(node_id))):
        if rows:
            lines.append(heading)
            lines += [
                f"  {t.video.video_id}  {t.video.title}  ({reason}){'  [new]' if t.new else ''}" for t, reason in rows
            ]
    if p.held:
        lines.append("Not aired yet (a run waits for these):")
        lines += [f"  {v.video_id}  {v.title}" for v in p.held]
    if p.notes:
        lines.append("Notes:")
        lines += [f"  {n}" for n in p.notes]
    return "\n".join(lines)
