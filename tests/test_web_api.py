"""The JSON API behind the web UI: queue and ticks, runs and activity, settings, and the rule graph editor."""
import logging
import os
import threading

import pytest
import yaml

from app import auth, cli, jobs, llm, queue, secretstore
from app.config import settings
from app.graph import load_graph
from app.state import State
from tests.test_detect import CH, KNOWN_SINCE
from tests.test_llm import API_KEY, NO, YES, FakeClassifier
from tests.test_queue import PLA, PLB, pl_item
from tests.test_run import DAY, NOW, PL1, OTHER, fetcher
from tests.test_web_auth import API_ROUTES, LOGIN_SECRET, WRITE, call, make_env
from tests.test_web_auth import api, env, web_settings  # noqa: F401 - fixtures


def db():
    return State(settings.data_dir / "state.db")


def state_dump():
    """Every table of the real state database, row by row."""
    s = db()
    tables = [r[0] for r in s._db.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
    dump = {t: s._db.execute(f"SELECT * FROM {t}").fetchall() for t in tables}
    s.close()
    return dump


def with_queue(e, playlist_id=PLB, n=2):
    e.yt.owned.append(playlist_id)
    e.yt.queues[playlist_id] = [
        pl_item(f"item{i}", f"v{i}", playlist_id, f"2026-10-2{i}T12:00:00Z") for i in range(1, n + 1)
    ]
    s = db()
    queue.set_queue_playlist(s, playlist_id, {playlist_id: "Queue"}, "Queue", NOW)
    s.close()


def tick(c, item_id, video_id, playlist_id=PLB):
    return c.post("/api/queue/tick", json={"item_id": item_id, "video_id": video_id, "playlist_id": playlist_id},
                  headers=WRITE)


def graph_doc(*dests, extra_nodes=(), extra_edges=()):
    nodes = [{"id": "s", "type": "source.channel", "params": {"channel_id": CH}, "ui": {"x": 0, "y": 0}}]
    edges = []
    for i, pl in enumerate(dests or (PL1,)):
        nodes.append({"id": f"d{i}", "type": "destination.playlist", "params": {"playlist_id": pl, "title": "Mine"}})
        edges.append({"from": "s", "to": f"d{i}"})
    return {"version": 1, "settings": {"multi_match": "all"}, "nodes": nodes + list(extra_nodes),
            "edges": edges + list(extra_edges)}


@pytest.fixture
def saved_graph():
    settings.graph_path.parent.mkdir(parents=True, exist_ok=True)
    original = "# hand-written\n" + yaml.safe_dump(graph_doc(), sort_keys=False)
    settings.graph_path.write_text(original, encoding="utf-8", newline="\n")
    return settings.graph_path.read_bytes()


# --- queue ---

def test_queue_empty_when_unset(api):
    assert api.client.get("/api/queue").json() == {"playlist": None, "items": []}


def test_queue_and_tick_happy_path(api):
    with_queue(api)
    c = api.client
    body = c.get("/api/queue").json()
    assert body["playlist"] == {"id": PLB, "title": f"Title {PLB}"}
    assert [i["item_id"] for i in body["items"]] == ["item2", "item1"]  # newest added first
    first = body["items"][0]
    assert first["video_id"] == "v2" and first["playlist_id"] == PLB and first["channel"] == "Some Channel"
    assert first["thumbnail"].endswith("/mqdefault.jpg") and first["duration_seconds"] == 600
    r = tick(c, "item1", "v1")
    assert (r.status_code, r.json()) == (200, {"result": "removed"})
    assert api.yt.deletes == ["item1"]
    assert [i["item_id"] for i in c.get("/api/queue").json()["items"]] == ["item2"]
    assert tick(c, "item1", "v1").json() == {"result": "already_gone"}
    assert api.yt.deletes == ["item1"]
    s = db()
    assert s.quota_used(DAY) >= 50  # the delete and the reads are charged
    s.close()


def test_queue_listing_charged_once(api, monkeypatch):
    monkeypatch.setattr(queue, "_cache", {})
    with_queue(api)
    s = db()
    used, units = s.quota_used(DAY), api.yt.meter.total
    s.close()
    assert api.client.get("/api/queue").status_code == 200
    s = db()
    charged = s.quota_used(DAY) - used
    s.close()
    spent = api.yt.meter.total - units
    assert spent >= 3  # playlists, queue items, videos
    assert charged == spent


def test_tick_queue_changed_409(api):
    with_queue(api)
    r = tick(api.client, "item1", "v1", playlist_id=PLA)
    assert (r.status_code, r.json()) == (409, {"error": "queue changed, refresh"})
    r = tick(api.client, "item1", "v2")  # the item now holds another video
    assert r.status_code == 409
    assert api.yt.deletes == [] and "delete" not in api.yt.calls


def test_tick_ceiling_429(api):
    with_queue(api)
    s = db()
    s.add_quota(DAY, 9460)
    s.close()
    r = tick(api.client, "item1", "v1")
    assert r.status_code == 429 and "quota" in r.json()["error"]
    assert api.yt.deletes == []


def test_tick_body_validated(api):
    r = api.client.post("/api/queue/tick", json={"item_id": "item1"}, headers=WRITE)
    assert (r.status_code, r.json()) == (422, {"error": "invalid request body"})
    r = api.client.post("/api/queue/tick", content=b"{not json", headers={**WRITE, "Content-Type": "application/json"})
    assert r.status_code == 422


# --- runs and activity ---

def test_run_twice_202_already_running(api, saved_graph):
    entered, release = threading.Event(), threading.Event()

    def blocking_client():
        entered.set()
        release.wait(5)
        return api.yt, api.yt.meter

    api.deps.make_client = blocking_client
    r = api.client.post("/api/run", json={}, headers=WRITE)
    assert (r.status_code, r.json()) == (202, {"status": "started"})
    assert entered.wait(5)
    r = api.client.post("/api/run", json={}, headers=WRITE)
    assert (r.status_code, r.json()) == (202, {"status": "already_running"})
    assert api.client.get("/api/activity").json()["running"] is True
    release.set()
    jobs._thread.join(5)
    act = api.client.get("/api/activity").json()
    assert act["running"] is False and len(act["runs"]) == 1
    assert act["runs"][0]["summary"]["trigger"] == "manual"
    assert act["last_manual"]["status"] == "done" and "Filed" in act["last_manual"]["message"]


def test_activity_shape(api):
    s = db()
    run_id = s.start_run(NOW)
    s.finish_run(run_id, NOW, {"trigger": "timer", "errors": 2, "units": 40})  # an older row shape passes through
    s.add_quota(DAY, 123)
    s.close()
    act = api.client.get("/api/activity").json()
    s = db()
    s.add_llm_usage(DAY, calls=3, input_tokens=900, output_tokens=120)
    s.close()
    act = api.client.get("/api/activity").json()
    assert set(act) == {"running", "runs", "quota", "llm", "last_manual"}
    assert act["running"] is False and act["last_manual"] is None
    assert act["quota"] == {"used_today": 123, "budget": settings.daily_quota_budget, "tick_ceiling": 9500}
    assert act["llm"] == {"calls_today": 3, "cap": 200, "input_tokens": 900, "output_tokens": 120}
    (row,) = act["runs"]
    assert row["summary"] == {"trigger": "timer", "errors": 2, "units": 40} and row["finished_at"]


# --- settings and playlists ---

def test_settings_queue_requires_typed_title(api):
    api.yt.owned.append(PLB)
    c = api.client
    assert c.get("/api/playlists").json() == [{"id": p, "title": f"Title {p}"} for p in api.yt.owned]
    r = c.put("/api/settings/queue", json={"playlist_id": PLB, "confirm_title": "title plb"}, headers=WRITE)
    assert r.status_code == 422 and "title" in r.json()["error"]
    r = c.put("/api/settings/queue", json={"playlist_id": OTHER, "confirm_title": f"Title {OTHER}"}, headers=WRITE)
    assert r.status_code == 422 and "isn't one of yours" in r.json()["error"]
    assert c.get("/api/settings").json() == {"queue_playlist": None}
    r = c.put("/api/settings/queue", json={"playlist_id": PLB, "confirm_title": f"Title {PLB}"}, headers=WRITE)
    assert (r.status_code, r.json()) == (200, {"queue_playlist": PLB})
    assert c.get("/api/settings").json() == {"queue_playlist": PLB}


# --- graph ---

def test_get_graph(api, saved_graph):
    assert api.client.get("/api/graph").json() == {"graph": graph_doc()}


def test_get_graph_missing_file(api):
    assert api.client.get("/api/graph").json() == {"graph": None}


@pytest.mark.parametrize("bad, named", [
    (graph_doc(extra_edges=[{"from": "s", "to": "ghost"}]), "'ghost'"),
    (graph_doc(OTHER), "'d0'"),
    (graph_doc(extra_nodes=[{"id": "odd", "type": "filter.nope"}]), "'odd'"),
    ([1, 2], "mapping"),
])
def test_put_graph_invalid_422_unchanged(api, saved_graph, bad, named):
    r = api.client.put("/api/graph", json={"graph": bad}, headers=WRITE)
    assert r.status_code == 422
    errors = r.json()["errors"]
    assert errors and any(named in e for e in errors), errors
    assert settings.graph_path.read_bytes() == saved_graph
    assert [p.name for p in settings.graph_path.parent.iterdir()] == ["mine.yaml"]


def test_put_graph_valid_writes_atomically(api, saved_graph, monkeypatch):
    replaced = []
    real_replace = os.replace

    def spy(src, dst):
        replaced.append((os.path.dirname(src), os.fspath(dst)))
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy)
    doc = graph_doc(PL1, "PLaaaaaaaaaa2")
    r = api.client.put("/api/graph", json={"graph": doc}, headers=WRITE)
    assert (r.status_code, r.json()) == (200, {"ok": True, "warnings": []})
    assert replaced == [(str(settings.graph_path.parent), str(settings.graph_path))]
    assert yaml.safe_load(settings.graph_path.read_text(encoding="utf-8")) == doc
    assert set(load_graph(settings.graph_path).nodes) == {"s", "d0", "d1"}
    assert api.client.get("/api/graph").json() == {"graph": doc}
    assert [p.name for p in settings.graph_path.parent.iterdir()] == ["mine.yaml"]


def test_put_graph_failed_write_keeps_old_file(api, saved_graph, monkeypatch):
    def broken(src, dst):
        raise PermissionError("denied")

    monkeypatch.setattr(os, "replace", broken)
    r = api.client.put("/api/graph", json={"graph": graph_doc()}, headers=WRITE)
    assert (r.status_code, r.json()) == (500, {"error": "Could not save the graph file."})
    assert settings.graph_path.read_bytes() == saved_graph
    assert [p.name for p in settings.graph_path.parent.iterdir()] == ["mine.yaml"]


def preview(api, doc):
    return api.client.post("/api/graph/preview", json={"graph": doc}, headers=WRITE)


def test_preview_writes_nothing(api, saved_graph):
    s = db()
    s.mark_channel_known(CH, KNOWN_SINCE)  # not a first run, so the preview would file v1
    s.close()
    spent, before = api.yt.meter.total, state_dump()
    r = api.client.post("/api/graph/preview", json={"graph": graph_doc()}, headers=WRITE)
    assert r.status_code == 200
    assert [v["id"] for v in r.json()["videos"]] == ["v1"] and r.json()["videos"][0]["new"] is True
    units = api.yt.meter.total - spent
    assert units > 0 and state_dump() == {**before, "quota_log": [(DAY, units)]}  # the units, and nothing else
    assert api.client.get("/api/activity").json()["quota"]["used_today"] == units
    assert settings.graph_path.read_bytes() == saved_graph
    assert api.yt.inserts == []
    r = preview(api, graph_doc(extra_nodes=[{"id": "x", "type": "nope"}]))
    assert r.status_code == 422 and any("'x'" in e for e in r.json()["errors"])


def test_preview_shows_seen_videos_and_the_reason_at_each_node(api, saved_graph, monkeypatch):
    s = db()
    s.mark_channel_known(CH, KNOWN_SINCE)
    for v in ("v1", "v2"):
        s.mark_seen(v, CH, NOW)
    s.close()
    monkeypatch.setattr(api.deps, "fetch", fetcher(["v1", "v2"]))
    doc = graph_doc(extra_nodes=[{"id": "kw", "type": "filter.keyword", "params": {"include": ["v1"]}}],
                    extra_edges=[{"from": "s", "to": "kw"}, {"from": "kw", "to": "d0"}])
    doc["edges"] = [e for e in doc["edges"] if e != {"from": "s", "to": "d0"}]
    before = api.yt.meter.total
    body = preview(api, doc).json()
    assert set(body) == {"per_channel", "channels", "units", "model_calls", "videos", "held", "notes"}
    assert body["channels"] == 1 and body["held"] == [] and body["notes"] == [] and body["model_calls"] == 0
    assert body["units"] == api.yt.meter.total - before > 0
    by_id = {v["id"]: v for v in body["videos"]}
    assert {k: v for k, v in by_id["v2"].items() if k != "trace"} == {
        "id": "v2", "title": "title v2", "published_at": "2026-10-29T12:00:00+00:00", "duration_seconds": 600,
        "new": False}
    assert [(t["node"], t["outcome"]) for t in by_id["v1"]["trace"]] == [("s", "pass"), ("kw", "pass"), ("d0", "file")]
    assert by_id["v2"]["trace"][-1] == {"node": "kw", "outcome": "drop", "reason": "no include term matched"}


def test_preview_of_a_playlist_that_is_not_mine_names_the_node(api):
    r = preview(api, graph_doc(OTHER))
    assert r.status_code == 422 and "'d0'" in r.json()["errors"][0] and "not one of your playlists" in r.json()["errors"][0]


def test_preview_applies_the_per_run_limit(api, saved_graph, monkeypatch):
    s = db()
    s.mark_channel_known(CH, KNOWN_SINCE)
    s.close()
    monkeypatch.setattr(settings, "max_filed_per_run", 1)
    monkeypatch.setattr(api.deps, "fetch", fetcher(["v1", "v2"]))
    [note] = preview(api, graph_doc()).json()["notes"]
    assert "2 new videos" in note and "limit of 1 per run" in note


def test_preview_reserved_node_is_422(api):
    doc = graph_doc(extra_nodes=[{"id": "llm", "type": "router.llm", "params": {"prompt": "x"}}],
                    extra_edges=[{"from": "s", "to": "llm"}, {"from": "llm", "to": "d0"}])
    r = api.client.post("/api/graph/preview", json={"graph": doc}, headers=WRITE)
    assert r.status_code == 422 and "not implemented" in r.json()["errors"][0]


# --- the topic filter (filter.llm) ---

def topic_doc(**params):
    """s -> topic -> d0, with no direct edge from s to d0."""
    doc = graph_doc(extra_nodes=[{"id": "topic", "type": "filter.llm", "params": {"prompt": "ML research", **params}}],
                    extra_edges=[{"from": "s", "to": "topic"}, {"from": "topic", "to": "d0"}])
    doc["edges"] = [e for e in doc["edges"] if e != {"from": "s", "to": "d0"}]
    return doc


def test_preview_with_a_topic_filter_shows_the_models_reason_and_saves_the_answer(api, monkeypatch):
    model = FakeClassifier(YES, NO)
    monkeypatch.setattr(api.deps, "make_classifier", lambda: model)
    monkeypatch.setattr(api.deps, "fetch", fetcher(["v1", "v2"]))
    body = preview(api, topic_doc()).json()
    assert body["model_calls"] == 2 and body["notes"] == []
    traces = {v["id"]: [(t["node"], t["outcome"]) for t in v["trace"]] for v in body["videos"]}
    assert sorted(traces.values()) == [[("s", "pass"), ("topic", "drop")], [("s", "pass"), ("topic", "pass"), ("d0", "file")]]
    reasons = [t["reason"] for v in body["videos"] for t in v["trace"] if t["node"] == "topic"]
    assert sorted(reasons) == ["model says no (80% sure): It is a product launch.",
                               "model says yes (90% sure): It explains a research paper."]
    # saved in the real state: a second preview and the next run ask nothing
    assert preview(api, topic_doc()).json()["model_calls"] == 0 and len(model.asked) == 2
    assert api.client.get("/api/activity").json()["llm"]["calls_today"] == 2
    assert api.yt.inserts == []


def test_preview_without_a_key_shows_videos_waiting(api):
    body = preview(api, topic_doc()).json()
    assert body["model_calls"] == 0
    assert body["videos"][0]["trace"][-1] == {"node": "topic", "outcome": "wait", "reason": llm.NO_KEY}
    assert body["notes"] == [f"topic filter: {llm.NO_KEY}; 1 video(s) got no answer"]


def test_preview_asks_the_model_about_a_limited_number_of_videos(api, monkeypatch):
    model = FakeClassifier(default=YES)
    monkeypatch.setattr(api.deps, "make_classifier", lambda: model)
    monkeypatch.setattr(api.deps, "fetch", fetcher(["v1", "v2", "v3"]))
    monkeypatch.setattr(settings, "llm_preview_call_cap", 2)
    body = preview(api, topic_doc()).json()
    assert body["model_calls"] == 2 and len(model.asked) == 2
    [note] = body["notes"]
    assert "at most 2 videos" in note and "1 video(s) got no answer" in note


def test_saving_a_topic_filter_without_a_key_warns(api, monkeypatch):
    r = api.client.put("/api/graph", json={"graph": topic_doc()}, headers=WRITE)
    assert r.status_code == 200
    [warning] = r.json()["warnings"]
    assert "topic filter" in warning and "no Anthropic API key" in warning and "not filed and not dropped" in warning
    assert load_graph(settings.graph_path).nodes["topic"].params.prompt == "ML research"
    secretstore.set(llm.SECRET_NAME, API_KEY)
    r = api.client.put("/api/graph", json={"graph": topic_doc(min_confidence=0.7)}, headers=WRITE)
    assert r.json() == {"ok": True, "warnings": []} and API_KEY not in r.text
    r = api.client.put("/api/graph", json={"graph": topic_doc(prompt=" ")}, headers=WRITE)
    assert r.status_code == 422 and "must not be blank" in r.json()["errors"][0]


def test_check_now_uses_the_topic_filter(api, monkeypatch):
    settings.graph_path.parent.mkdir(parents=True, exist_ok=True)
    settings.graph_path.write_text(yaml.safe_dump(topic_doc()), encoding="utf-8")
    s = db()
    s.mark_channel_known(CH, KNOWN_SINCE)
    s.close()
    model = FakeClassifier(YES)
    monkeypatch.setattr(api.deps, "make_classifier", lambda: model)
    assert api.client.post("/api/run", json={}, headers=WRITE).status_code == 202
    jobs._thread.join(5)
    assert api.yt.inserts == [(PL1, "v1")] and len(model.asked) == 1
    [row] = api.client.get("/api/activity").json()["runs"]
    assert row["summary"]["llm_calls"] == 1 and row["summary"]["errors"] == []


# --- static UI ---

def test_static_ui(api, tmp_path):
    r = api.client.get("/")
    assert (r.status_code, r.text) == (503, "UI not built")
    static = tmp_path / "static"
    (static / "assets").mkdir(parents=True)
    (static / "index.html").write_text("<!doctype html><title>ytps</title>", encoding="utf-8")
    (static / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")
    assert "<title>ytps</title>" in api.client.get("/").text
    assert "<title>ytps</title>" in api.client.get("/rules").text  # client-side route
    assert api.client.get("/assets/app.js").text == "console.log(1)"
    assert api.client.get("/api/unknown").status_code == 404


# --- content security policy ---

CSP = (
    "default-src 'self'; "
    "img-src 'self' https://i.ytimg.com https://*.ytimg.com https://*.ggpht.com; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'none'; "
    "form-action 'self' https://accounts.google.com"
)


def test_csp_header_on_ui_api_and_errors(api, tmp_path):
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<!doctype html><title>ytps</title>", encoding="utf-8")

    def broken():
        raise RuntimeError("boom")

    responses = [api.client.get("/"), api.client.get("/rules"), api.client.get("/api/me"),
                 api.client.get("/api/unknown"), api.client.get("/healthz")]
    api.deps.make_client = broken
    responses.append(api.client.get("/api/playlists"))  # the bare 500
    responses.append(api.client.post("/auth/logout", json={}, headers=WRITE))
    responses.append(api.client.get("/api/me"))  # signed out: 401
    assert [r.status_code for r in responses] == [200, 200, 200, 404, 200, 500, 200, 401]
    for r in responses:
        assert r.headers["content-security-policy"] == CSP, r.request.url


def test_csp_header_on_sign_in_pages(env):
    assert env.client.get("/").headers["content-security-policy"] == CSP  # the redirect to sign-in
    assert env.client.get("/auth/callback").headers["content-security-policy"] == CSP  # the refused page


# --- errors and secrets ---

def test_unexpected_error_is_short_and_logged_by_type(api, caplog):
    def broken():
        raise RuntimeError("detail that must stay out of the response")

    api.deps.make_client = broken
    with caplog.at_level(logging.ERROR):
        r = api.client.get("/api/playlists")
    assert (r.status_code, r.json()) == (500, {"error": "internal error"})
    assert "RuntimeError" in caplog.text and "detail that must" not in caplog.text


def test_youtube_auth_expired_is_503(api):
    def expired():
        raise auth.AuthExpiredError("Google rejected the stored token")

    api.deps.make_client = expired
    r = api.client.get("/api/playlists")
    assert r.status_code == 503 and "sign" in r.json()["error"].lower()


def test_no_secret_in_any_response(web_settings, tmp_path, caplog):
    markers = {"refresh-token": "REFRESH-TOKEN-MARKER-91c2", "session-key": "SESSION-KEY-MARKER-55d0e6a1b2c3d4e5",
               llm.SECRET_NAME: API_KEY}
    for name, value in markers.items():
        secretstore.set(name, value)
    secrets = [LOGIN_SECRET, *markers.values()]
    e = make_env(tmp_path)
    responses = []
    with caplog.at_level(logging.DEBUG), e.client as c:
        responses += [c.get("/healthz"), c.get("/"), c.get("/api/me")]
        responses += [call(c, m, p) for m, p in API_ROUTES]  # signed out
        r = c.get("/auth/login")
        responses.append(r)
        state = r.headers["location"].split("state=")[1].split("&")[0]
        responses.append(c.get("/auth/callback", params={"code": "c", "state": "bad"}))
        responses.append(c.get("/auth/callback", params={"code": "c", "state": state}))
        with_queue(e)
        bodies = {
            "/api/queue/tick": {"item_id": "item1", "video_id": "v1", "playlist_id": PLB},
            "/api/settings/queue": {"playlist_id": PLB, "confirm_title": "wrong"},
            "/api/graph": {"graph": graph_doc(OTHER)},
            "/api/graph/preview": {"graph": topic_doc()},
        }
        for method, path in API_ROUTES:
            if path != "/api/run":
                responses.append(call(c, method, path, json=bodies.get(path, {})))
        responses.append(c.post("/api/queue/tick", json={}, headers=WRITE))
        responses.append(c.post("/auth/logout", json={}, headers=WRITE))
    assert len(responses) > 25
    for r in responses:
        blob = r.text + "\n".join(f"{k}: {v}" for k, v in r.headers.items())
        for secret in secrets:
            assert secret not in blob, (r.request.url, secret)
    for secret in secrets:
        assert secret not in caplog.text


# --- serve command ---

def test_serve_binds_loopback_only(web_settings, monkeypatch):
    import uvicorn

    seen = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(kw, app=app))
    monkeypatch.setattr(settings, "bind_port", 8999)
    assert cli.main(["serve"]) == 0
    assert seen["host"] == "127.0.0.1" and seen["port"] == 8999
    assert seen["app"].title  # a FastAPI app
