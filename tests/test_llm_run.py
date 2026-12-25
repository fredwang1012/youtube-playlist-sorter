"""The topic filter inside a run, a dry run, a preview and the CLI: a video the model has not answered for is
neither filed nor dropped, and no answer is paid for twice. The model is always a stand-in (tests.test_llm)."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from app import cli, jobs, llm, preview as pv, run as runner, secretstore
from app.config import settings
from app.graph import parse_graph
from app.state import State
from tests.test_detect import CH, KNOWN_SINCE
from tests.test_llm import API_KEY, NO, YES, FakeClassifier
from tests.test_run import DAY, NOW, PL1, PL2, FakeYT, fetcher, go
from tests.test_run import state  # noqa: F401 - fixture

TOPIC_DOC = {"version": 1, "nodes": [
    {"id": "s", "type": "source.channel", "params": {"channel_id": CH}},
    {"id": "topic", "type": "filter.llm", "params": {"prompt": "machine learning research"}},
    {"id": "d", "type": "destination.playlist", "params": {"playlist_id": PL1}}],
    "edges": [{"from": "s", "to": "topic"}, {"from": "topic", "to": "d"}]}
DOWN = llm.LlmError("the Anthropic API could not be reached (APIConnectionError)")


def topic_graph():
    return parse_graph(TOPIC_DOC)


def judge_for(state, model, now=NOW, **kw):
    return llm.Judge(state, runner.quota_day(now), now, lambda: model, "claude-haiku-5-5", kw.pop("cap", 200), **kw)


def run_with(state, yt, model, ids, now=NOW, **kw):
    return runner.run(
        topic_graph(), yt, state, yt.meter, now, 8000, fetch=fetcher(ids), sleep=lambda _s: None,
        judge=judge_for(state, model, now), **kw)


def test_yes_is_filed_and_no_is_dropped(state):
    yt = FakeYT()
    r = run_with(state, yt, FakeClassifier(YES, NO), ["v1", "v2"])
    assert yt.inserts == [(PL1, "v1")] and state.seen(["v1", "v2"]) == {"v1", "v2"}
    assert r.dropped_by_node == {"topic": 1} and r.waiting == 0 and r.errors == []
    assert r.llm_calls == 2 and r.llm_calls_today == 2 and r.llm_cap == 200
    assert "Topic filter: 2 model call(s) this run, 2 today / limit 200" in runner.render(r)
    assert state.recent_runs(1)[0]["summary"]["llm_calls"] == 2


def test_a_failed_model_call_never_files_or_drops(state):
    yt = FakeYT()
    r = run_with(state, yt, FakeClassifier(DOWN), ["v1"])
    assert yt.inserts == [] and state.seen(["v1"]) == set() and not state.is_filed("v1", PL1)
    assert r.waiting == 1 and r.dropped_by_node == {} and r.filed == {}
    assert r.errors == ["topic filter: the Anthropic API could not be reached (APIConnectionError); "
                        "1 video(s) wait for the next run"]
    assert "Waiting for the topic filter: 1" in runner.render(r)
    assert state.recent_runs(1)[0]["summary"]["waiting"] == 1


def test_a_waiting_video_is_filed_once_the_model_answers(state):
    yt = FakeYT()
    run_with(state, yt, FakeClassifier(DOWN), ["v1"])
    # the next half-hourly run falls inside the pause after a failed call: still waiting, and no second call
    quiet = FakeClassifier()
    r = run_with(state, yt, quiet, ["v1"], now=NOW + timedelta(minutes=30))
    assert r.waiting == 1 and quiet.asked == [] and yt.inserts == []
    later = NOW + llm.RETRY_AFTER + timedelta(minutes=1)
    r = run_with(state, yt, FakeClassifier(YES), ["v1"], now=later)
    assert yt.inserts == [(PL1, "v1")] and r.waiting == 0 and r.errors == []
    assert state.seen(["v1"]) == {"v1"} and state.kv_get(runner.LLM_WAIT_KEY + "v1") is None
    r = run_with(state, yt, FakeClassifier(), ["v1"], now=later + timedelta(minutes=30))
    assert yt.inserts == [(PL1, "v1")] and r.new_videos == 0  # and never again


def test_without_a_key_videos_wait_and_the_run_says_why(state):
    yt = FakeYT()
    r = runner.run(
        topic_graph(), yt, state, yt.meter, NOW, 8000, fetch=fetcher(["v1", "v2"]), sleep=lambda _s: None,
        judge=llm.make_judge(settings, state, DAY, NOW))  # the real lookup: no key in the test keychain
    assert yt.inserts == [] and state.seen(["v1", "v2"]) == set() and r.waiting == 2 and r.llm_calls == 0
    assert r.errors == [f"topic filter: {llm.NO_KEY}; 2 video(s) wait for the next run"]


def test_other_videos_are_still_filed_while_one_waits(state):
    yt = FakeYT()
    r = run_with(state, yt, FakeClassifier(YES, DOWN, NO), ["v1", "v2", "v3"])
    assert yt.inserts == [(PL1, "v1")] and state.seen(["v1", "v2", "v3"]) == {"v1", "v3"} and r.waiting == 1


def test_a_video_that_never_gets_an_answer_is_given_up_after_three_days(state):
    yt = FakeYT()
    run_with(state, yt, FakeClassifier(DOWN), ["v1"])
    almost = NOW + runner.LLM_WAIT_MAX - timedelta(minutes=1)
    r = run_with(state, yt, FakeClassifier(DOWN), ["v1"], now=almost)
    assert r.waiting == 1 and state.seen(["v1"]) == set()
    r = run_with(state, yt, FakeClassifier(DOWN), ["v1"], now=NOW + runner.LLM_WAIT_MAX + timedelta(hours=3))
    assert r.waiting == 0 and state.seen(["v1"]) == {"v1"} and yt.inserts == []
    [error] = r.errors
    assert "'title v1' (v1) got no answer from the topic filter in 3 days" in error and "Add it by hand" in error
    assert state.kv_get(runner.LLM_WAIT_KEY + "v1") is None


def test_an_answer_on_the_last_day_is_still_used(state):
    yt = FakeYT()
    run_with(state, yt, FakeClassifier(DOWN), ["v1"])
    r = run_with(state, yt, FakeClassifier(YES), ["v1"], now=NOW + runner.LLM_WAIT_MAX + timedelta(hours=3))
    assert yt.inserts == [(PL1, "v1")] and r.errors == []


def test_daily_limit_leaves_the_rest_waiting(state):
    yt = FakeYT()
    model = FakeClassifier(default=YES)
    r = runner.run(
        topic_graph(), yt, state, yt.meter, NOW, 8000, fetch=fetcher(["v1", "v2", "v3"]), sleep=lambda _s: None,
        judge=judge_for(state, model, cap=2))
    assert len(yt.inserts) == 2 and r.waiting == 1 and len(model.asked) == 2
    assert "limit of 2 model calls a day is used up" in r.errors[0]


def test_a_waiting_video_does_not_count_toward_the_per_run_limit(state):
    yt = FakeYT()
    r = run_with(state, yt, FakeClassifier(YES, DOWN, YES), ["v1", "v2", "v3"], max_filed=2)
    assert len(yt.inserts) == 2 and r.flood_skipped == 0 and r.waiting == 1


def test_dry_run_saves_its_answers_for_the_real_run(state):
    yt = FakeYT()
    scratch = State.throwaway_copy()
    model = FakeClassifier(YES)
    r = runner.run(
        topic_graph(), yt, scratch, yt.meter, NOW, 8000, fetch=fetcher(["v1"]), dry_run=True,
        judge=judge_for(state, model))  # the judge writes to the real state, the run to the throwaway copy
    scratch.close()
    assert r.projected[PL1] == 1 and yt.inserts == [] and state.seen(["v1"]) == set()
    assert state.llm_usage(DAY)[0] == 1
    paid = FakeClassifier()  # raises if asked
    run_with(state, yt, paid, ["v1"])
    assert yt.inserts == [(PL1, "v1")] and paid.asked == []


def test_dry_run_shows_what_waits(state):
    yt = FakeYT()
    scratch = State.throwaway_copy()
    r = runner.run(
        topic_graph(), yt, scratch, yt.meter, NOW, 8000, fetch=fetcher(["v1"]), dry_run=True,
        judge=judge_for(state, FakeClassifier(DOWN)))
    scratch.close()
    out = runner.render(r)
    assert r.projected == {} and "Waiting for the topic filter: 1" in out and "topic: wait 1" in out
    assert state.kv_get(runner.LLM_WAIT_KEY + "v1") is None  # the wait clock only starts on a real run


def test_a_graph_with_a_topic_filter_cannot_run_without_a_judge(state):
    with pytest.raises(ValueError, match="pass a judge"):
        go(topic_graph(), FakeYT(), state, ["v1"])


# --- preview ---

def test_preview_shows_the_models_reason_and_what_got_no_answer(state):
    yt = FakeYT()
    model = FakeClassifier(YES, NO, DOWN)
    p = pv.preview(topic_graph(), yt, state, NOW, fetcher(["v1", "v2", "v3"]), judge=judge_for(state, model))
    passed, dropped = p.at("topic")
    assert len(passed) == 1 and passed[0][1] == "model says yes (90% sure): It explains a research paper."
    assert len(dropped) == 1 and dropped[0][1].startswith("model says no (80% sure)")
    [(waiting, why)] = p.waiting_at("topic")
    assert why == str(DOWN)
    assert p.notes == [f"topic filter: {DOWN}; 1 video(s) got no answer"]
    out = pv.render_node(p, "topic")
    assert "node topic: 1 pass, 1 drop" in out and "No answer yet:" in out and waiting.video.video_id in out
    assert len(p.at("d")[0]) == 1


def test_preview_then_run_pays_once(state):
    yt = FakeYT()
    model = FakeClassifier(YES)
    pv.preview(topic_graph(), yt, state, NOW, fetcher(["v1"]), judge=judge_for(state, model, max_new_calls=25))
    run_with(state, yt, model, ["v1"])
    assert len(model.asked) == 1 and yt.inserts == [(PL1, "v1")]


# --- jobs and the CLI ---

@pytest.fixture
def gpath(tmp_path, monkeypatch):
    path = tmp_path / "g.json"
    path.write_text(json.dumps(TOPIC_DOC))
    monkeypatch.setattr(settings, "graph_path", path)
    monkeypatch.setattr(runner, "fetch_url", fetcher(["v1"]))
    s = State()
    s.mark_channel_known(CH, KNOWN_SINCE)
    s.close()
    return path


def test_run_now_uses_the_given_model(gpath):
    yt = FakeYT()
    model = FakeClassifier(YES)
    out = jobs.run_now("manual", make_client=lambda: (yt, yt.meter), now=NOW, make_classifier=lambda: model)
    assert out.status == "done" and yt.inserts == [(PL1, "v1")] and len(model.asked) == 1


def test_run_now_without_a_key_waits_and_reports_it(gpath):
    yt = FakeYT()
    out = jobs.run_now("timer", make_client=lambda: (yt, yt.meter), now=NOW)
    assert out.status == "done" and yt.inserts == [] and out.report.waiting == 1
    assert "1 error(s)" in out.message


def test_rules_without_a_topic_filter_never_ask_for_a_model_or_the_key(gpath, monkeypatch):
    plain = {**TOPIC_DOC, "nodes": [n for n in TOPIC_DOC["nodes"] if n["id"] != "topic"],
             "edges": [{"from": "s", "to": "d"}]}
    gpath.write_text(json.dumps(plain))
    secretstore.set(llm.SECRET_NAME, API_KEY)

    def no_model():
        raise AssertionError("a run without a topic filter asked for a model")

    def no_secret(name):
        raise AssertionError(f"a run without a topic filter read the secret {name}")

    monkeypatch.setattr(secretstore, "get", no_secret)
    yt = FakeYT()
    out = jobs.run_now("timer", make_client=lambda: (yt, yt.meter), now=NOW, make_classifier=no_model)
    assert out.status == "done" and yt.inserts == [(PL1, "v1")] and out.report.llm_calls == 0


def test_cli_run_dry_run_and_preview_ask_the_same_model_once(gpath, monkeypatch, capsys):
    yt = FakeYT()
    model = FakeClassifier(YES)
    monkeypatch.setattr(cli, "_client", lambda: (yt, yt.meter))
    monkeypatch.setattr(cli, "_classifier", lambda: model)
    assert cli.main(["preview", "--graph", str(gpath), "--node", "topic"]) == 0
    out = capsys.readouterr().out
    assert "node topic: 1 pass, 0 drop" in out and "model says yes" in out
    assert "asked the model about 1 video(s)" in out
    assert cli.main(["run", "--graph", str(gpath), "--dry-run"]) == 0
    assert "Topic filter: 0 model call(s) this run, 1 today / limit 200" in capsys.readouterr().out
    assert cli.main(["run", "--graph", str(gpath)]) == 0
    capsys.readouterr()
    assert yt.inserts == [(PL1, "v1")] and len(model.asked) == 1


def test_cli_run_with_a_broken_model_exits_0_and_files_nothing(gpath, monkeypatch, capsys):
    yt = FakeYT()
    monkeypatch.setattr(cli, "_client", lambda: (yt, yt.meter))
    monkeypatch.setattr(cli, "_classifier", lambda: FakeClassifier(DOWN))
    assert cli.main(["run", "--graph", str(gpath)]) == 0  # not a failed run: no alert email every half hour
    assert "Waiting for the topic filter: 1" in capsys.readouterr().out and yt.inserts == []


def test_cli_llm_key_saves_to_the_keychain_and_never_prints_it(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(API_KEY + "\n"))
    assert cli.main(["llm-key"]) == 0
    assert secretstore.get(llm.SECRET_NAME) == API_KEY
    captured = capsys.readouterr()
    assert API_KEY not in captured.out + captured.err and "Saved" in captured.out


def test_cli_llm_key_refuses_empty_input_and_the_server(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("\n"))
    assert cli.main(["llm-key"]) == 1 and secretstore.get(llm.SECRET_NAME) is None
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(API_KEY + "\n"))
    monkeypatch.setattr(settings, "secrets_backend", "systemd")
    assert cli.main(["llm-key"]) == 1
    err = capsys.readouterr().err
    assert "cannot be saved on the server" in err and API_KEY not in err


def test_two_playlists_one_behind_the_topic_filter(state):
    """A video that also matches a plain rule is held back whole while its topic is unknown, then filed in both."""
    g = parse_graph({**TOPIC_DOC, "nodes": [*TOPIC_DOC["nodes"],
                     {"id": "all", "type": "destination.playlist", "params": {"playlist_id": PL2}}],
                     "edges": [*TOPIC_DOC["edges"], {"from": "s", "to": "all"}]})
    yt = FakeYT()
    kw = dict(fetch=fetcher(["v1"]), sleep=lambda _s: None)
    r = runner.run(g, yt, state, yt.meter, NOW, 8000, judge=judge_for(state, FakeClassifier(DOWN)), **kw)
    assert yt.inserts == [] and r.waiting == 1
    later = datetime(2026, 10, 30, 12, 0, tzinfo=timezone.utc)
    runner.run(g, yt, state, yt.meter, later, 8000, judge=judge_for(state, FakeClassifier(YES), later), **kw)
    assert sorted(yt.inserts) == [(PL1, "v1"), (PL2, "v1")]
