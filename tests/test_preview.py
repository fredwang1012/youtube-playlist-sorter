"""Preview: the rules tried on each channel's latest uploads, seen before or not, without touching the state."""
from app import detect, preview as pv
from app.graph import parse_graph
from app.state import State
from app.youtube import NotFoundError
from tests.test_detect import CH
from tests.test_run import NOW, PL1, PL2, FakeYT, fetcher, go, graph, keyword_graph
from tests.test_run import state  # noqa: F401 - fixture


def look(g, yt, state, ids, **kw):
    return pv.preview(g, yt, state, NOW, fetcher(ids), **kw)


def ids(videos):
    return [v.video_id for v in videos]


def test_preview_right_after_a_real_run_still_shows_the_recent_videos(state):
    yt = FakeYT()
    go(keyword_graph("v1"), yt, state, ["v1", "v2", "v3"])
    assert state.seen(["v1", "v2", "v3"]) == {"v1", "v2", "v3"}
    p = look(keyword_graph("v1"), yt, state, ["v1", "v2", "v3"])
    assert sorted(t.video.video_id for t in p.tested) == ["v1", "v2", "v3"]
    passed, dropped = p.at("kw")
    assert [(t.video.video_id, r) for t, r in passed] == [("v1", "include term 'v1' in title")]
    assert sorted((t.video.video_id, r) for t, r in dropped) == [
        ("v2", "no include term matched"), ("v3", "no include term matched")]
    filed, _ = p.at("d")
    assert [t.video.video_id for t, _r in filed] == ["v1"]


def test_preview_changes_neither_the_state_nor_youtube(state):
    yt = FakeYT()
    before = list(state._db.iterdump())
    look(graph(), yt, state, ["v1", "v2"])
    assert list(state._db.iterdump()) == before
    assert yt.inserts == [] and yt.deletes == []


def test_only_videos_the_next_run_would_handle_are_new(state):
    yt = FakeYT()
    yt.published = {"old": "2026-09-01T00:00:00Z"}  # unseen, but from before the channel's first run
    state.mark_seen("v1", CH, NOW)
    p = look(graph(), yt, state, ["v1", "v2", "old"])
    assert {t.video.video_id: t.new for t in p.tested} == {"v1": False, "v2": True, "old": False}


def test_nothing_is_new_on_a_channel_that_was_never_read():
    fresh = State()  # a real first run marks everything seen and files nothing
    p = look(graph(), FakeYT(), fresh, ["v1", "v2"])
    fresh.close()
    assert [t.new for t in p.tested] == [False, False]


def test_the_newest_videos_of_each_channel_are_taken(state):
    names = [f"v{i}" for i in range(12)]  # feed_xml dates them in ascending order
    p = look(graph(), FakeYT(), state, names, per_channel=3)
    assert {t.video.video_id for t in p.tested} == {"v9", "v10", "v11"} and p.channels == 1


def test_tested_videos_are_newest_first(state):
    yt = FakeYT()
    yt.published = {"v1": "2026-10-20T00:00:00Z", "v2": "2026-10-28T00:00:00Z", "v3": "2026-10-24T00:00:00Z"}
    p = look(graph(), yt, state, ["v1", "v2", "v3"])
    assert [t.video.video_id for t in p.tested] == ["v2", "v3", "v1"]


def test_videos_that_have_not_aired_are_listed_apart(state):
    yt = FakeYT()
    yt.live = {"v1": "upcoming", "v3": "live"}
    p = look(graph(), yt, state, ["v1", "v2", "v3"])
    assert sorted(ids(p.held)) == ["v1", "v3"] and [t.video.video_id for t in p.tested] == ["v2"]


def test_a_broken_feed_reads_the_uploads_list_and_a_dead_channel_is_noted(state):
    yt = FakeYT()
    asked = []

    def items(playlist, max_items):
        asked.append((playlist, max_items))
        return [{"snippet": {"title": "t", "publishedAt": "2026-10-12T00:00:00Z"}, "contentDetails": {"videoId": "v7"}}]

    yt.channels_uploads_playlist = lambda ch: "UU" + ch[2:]
    yt.playlist_items = items
    p = pv.preview(graph(), yt, state, NOW, lambda _url: b"not a feed", per_channel=4)
    assert [t.video.video_id for t in p.tested] == ["v7"] and asked == [("UU" + CH[2:], 4)]

    def dead(_ch):
        raise NotFoundError("gone")

    yt.channels_uploads_playlist = dead
    p = pv.preview(graph(), yt, state, NOW, lambda _url: b"not a feed")
    assert p.tested == [] and p.notes == [f"channel {CH}: NotFoundError"]


def test_a_broken_feed_uses_the_uploads_list_a_run_kept_and_keeps_nothing_itself(state):
    item = {"snippet": {"title": "t", "publishedAt": "2026-10-12T00:00:00Z"}, "contentDetails": {"videoId": "v7"}}
    yt = FakeYT()
    looked_up, asked = [], []
    yt.channels_uploads_playlist = lambda ch: looked_up.append(ch) or "UU" + ch[2:]
    yt.playlist_items = lambda playlist, max_items: asked.append(playlist) or [item]

    before = list(state._db.iterdump())
    pv.preview(graph(), yt, state, NOW, lambda _url: b"not a feed")
    assert looked_up == [CH] and list(state._db.iterdump()) == before  # a preview writes nothing, this id included

    state.kv_set(detect.UPLOADS_KEY + CH, "UUkept", NOW)  # a run's fallback kept it
    p = pv.preview(graph(), yt, state, NOW, lambda _url: b"not a feed")
    assert looked_up == [CH] and asked[-1] == "UUkept" and [t.video.video_id for t in p.tested] == ["v7"]


def test_more_new_videos_than_a_run_files_is_noted(state):
    yt = FakeYT()
    p = look(graph(PL1, PL2), yt, state, ["v1", "v2", "v3"], max_filed=2)
    assert len(p.notes) == 1 and "3 new videos" in p.notes[0] and "limit of 2 per run" in p.notes[0]
    assert look(graph(), yt, state, ["v1", "v2"], max_filed=2).notes == []
    state.mark_seen("v3", CH, NOW)
    assert look(graph(), yt, state, ["v1", "v2", "v3"], max_filed=2).notes == []  # v3 is not new


def test_shorts_are_recognised(state):
    yt = FakeYT()
    yt.durations, yt.shorts = {"v1": "PT50S"}, {"v1"}
    g = parse_graph({"version": 1, "nodes": [
        {"id": "s", "type": "source.channel", "params": {"channel_id": CH}},
        {"id": "no", "type": "filter.shorts", "params": {"mode": "exclude"}},
        {"id": "d", "type": "destination.playlist", "params": {"playlist_id": PL1}}],
        "edges": [{"from": "s", "to": "no"}, {"from": "no", "to": "d"}]})
    passed, dropped = look(g, yt, state, ["v1", "v2"]).at("no")
    assert [t.video.video_id for t, _ in passed] == ["v2"]
    assert [(t.video.video_id, r) for t, r in dropped] == [("v1", "is a Short")]


def test_render_node_lists_passes_drops_and_reasons(state):
    yt = FakeYT()
    yt.live = {"v3": "upcoming"}
    state.mark_seen("v1", CH, NOW)
    out = pv.render_node(look(keyword_graph("v1"), yt, state, ["v1", "v2", "v3"]), "kw")
    assert "node kw: 1 pass, 1 drop" in out
    assert "v1  title v1  (include term 'v1' in title)" in out
    assert "v2  title v2  (no include term matched)  [new]" in out
    assert "Not aired yet" in out and "v3  title v3" in out
