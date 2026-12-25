"""The topic filter (filter.llm): the request it sends, the answers it accepts, saved answers, limits and failures.

Every model here is a stand-in. Nothing in this file, or in any other test, can reach the Anthropic API
(conftest._no_real_model).
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import anthropic
import httpx2
import pytest

from app import llm, secretstore
from app.config import settings
from app.detect import Video
from app.filters import LlmFilterParams
from app.state import State

NOW = datetime(2026, 10, 30, 9, 0, tzinfo=timezone.utc)
DAY = "2026-10-30"
API_KEY = "-".join(["sk", "ant", "TEST", "KEY", "MARKER", "7f3a"])  # built from parts: not a real key
TOPIC = "Machine learning research, not product news"


def vid(video_id="v1", **kw) -> Video:
    base = dict(
        video_id=video_id, channel_id="UC" + "a" * 22, title="Attention is all you need, explained",
        description="A walk through the paper.", tags=("ml", "transformers"), category_id="27",
        live_broadcast_content="none", published_at=NOW - timedelta(hours=2), duration_seconds=1260, is_short=False,
    )
    base.update(kw)
    return Video(**base)


def params(**kw) -> LlmFilterParams:
    return LlmFilterParams.model_validate({"prompt": TOPIC, **kw})


class FakeClassifier:
    """Answers from a script: a Verdict, or an exception to raise. `asked` records every call."""

    def __init__(self, *answers, default=None):
        self.answers = list(answers)
        self.default = default
        self.asked: list[tuple[str, str, str]] = []  # (topic, video id, model)

    def classify(self, topic, video, model):
        self.asked.append((topic, video.video_id, model))
        answer = self.answers.pop(0) if self.answers else self.default
        if answer is None:
            raise AssertionError("the model was asked more often than the test expected")
        if isinstance(answer, Exception):
            raise answer
        return answer, llm.Usage(300, 40)


YES = llm.Verdict(True, 0.9, "It explains a research paper.")
NO = llm.Verdict(False, 0.8, "It is a product launch.")


@pytest.fixture
def store():
    s = State()
    yield s
    s.close()


def judge(store, classifier, *, now=NOW, cap=200, max_new_calls=None):
    return llm.Judge(store, DAY, now, lambda: classifier, "claude-haiku-5-5", cap, max_new_calls)


# --- the request and the reply ---

def test_video_text_holds_the_topic_and_the_start_of_the_video():
    long = vid(description="z" * 5000, tags=tuple(f"t{i}" for i in range(80)))
    text = llm.video_text("  " + TOPIC + "  ", long)
    assert f"<topic>\n{TOPIC}\n</topic>" in text
    assert "<title>Attention is all you need, explained</title>" in text and "<length>21 min</length>" in text
    assert text.count("z") == llm.DESCRIPTION_CHARS
    assert "t29" in text and "t30" not in text
    assert "<length>unknown</length>" in llm.video_text(TOPIC, vid(duration_seconds=0))


@pytest.mark.parametrize("text, expected", [
    ('{"match": true, "confidence": 0.9, "reason": "About a paper."}', llm.Verdict(True, 0.9, "About a paper.")),
    ('{"match": false, "confidence": 7, "reason": " two\\n lines "}', llm.Verdict(False, 1.0, "two lines")),
    ('{"match": true, "confidence": -1, "reason": ""}', llm.Verdict(True, 0.0, "no reason given")),
])
def test_parse_reply(text, expected):
    assert llm.parse_reply(text) == expected
    assert len(llm.parse_reply('{"match": true, "confidence": 1, "reason": "%s"}' % ("r" * 900)).reason) == llm.MAX_REASON


@pytest.mark.parametrize("text", [
    "", "yes", "[1, 2]", '{"match": true}', '{"match": "maybe", "confidence": 0.5, "reason": "x"}',
    '{"match": true, "confidence": "high", "reason": "x"}',
])
def test_parse_reply_refuses_anything_else(text):
    with pytest.raises(llm.LlmError, match="not in the form"):
        llm.parse_reply(text)


class FakeMessages:
    def __init__(self, reply):
        self.reply = reply
        self.requests = []

    def create(self, **request):
        self.requests.append(request)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def response(text='{"match": true, "confidence": 0.85, "reason": "About a paper."}', stop_reason="end_turn"):
    content = [SimpleNamespace(type="thinking", thinking="")]  # a reply can begin with a thinking block
    if text is not None:
        content.append(SimpleNamespace(type="text", text=text))
    return SimpleNamespace(content=content, stop_reason=stop_reason, usage=SimpleNamespace(input_tokens=310, output_tokens=45))


def classifier_with(reply):
    messages = FakeMessages(reply)
    return llm.AnthropicClassifier(API_KEY, client=SimpleNamespace(messages=messages)), messages


def test_request_asks_a_small_model_for_three_fields():
    classifier, messages = classifier_with(response())
    verdict, usage = classifier.classify(TOPIC, vid(), "claude-haiku-5-5")
    assert verdict == llm.Verdict(True, 0.85, "About a paper.") and usage == llm.Usage(310, 45)
    (request,) = messages.requests
    assert request["model"] == "claude-haiku-5-5" and request["system"] == llm.SYSTEM
    assert request["output_config"] == {"effort": "low", "format": {"type": "json_schema", "schema": llm.SCHEMA}}
    assert request["messages"] == [{"role": "user", "content": llm.video_text(TOPIC, vid())}]
    assert request["max_tokens"] == llm.MAX_TOKENS
    # current models refuse these; the output is constrained by the schema instead
    assert not {"temperature", "top_p", "top_k", "thinking", "tool_choice"} & set(request)
    assert set(llm.SCHEMA["required"]) == set(llm.SCHEMA["properties"]) and llm.SCHEMA["additionalProperties"] is False


@pytest.mark.parametrize("reply, why", [
    (response(stop_reason="refusal"), "stopped: refusal"),
    (response(stop_reason="max_tokens"), "stopped: max_tokens"),
    (response(stop_reason="schema_enforcement_failed"), "stopped: schema_enforcement_failed"),
    (response(text=None), "gave no answer"),
    (response(text="not json"), "not in the form"),
])
def test_a_reply_that_cannot_be_trusted_is_an_error_not_a_verdict(reply, why):
    classifier, _ = classifier_with(reply)
    with pytest.raises(llm.LlmError, match=why) as err:
        classifier.classify(TOPIC, vid(), "m")
    assert not err.value.fatal and err.value.usage == llm.Usage(310, 45)  # billed all the same


def api_error(cls, status):
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    return cls(f"error mentioning {API_KEY}", response=httpx2.Response(status, request=request), body=None)


@pytest.mark.parametrize("error, why, fatal", [
    (api_error(anthropic.AuthenticationError, 401), "key was refused", True),
    (api_error(anthropic.PermissionDeniedError, 403), "key was refused", True),
    (api_error(anthropic.NotFoundError, 404), "model 'm' was not found", True),
    (api_error(anthropic.RateLimitError, 429), "rate limiting", True),
    (api_error(anthropic.BadRequestError, 400), "HTTP 400", True),
    (api_error(anthropic.APIStatusError, 402), "HTTP 402", True),
    (api_error(anthropic.InternalServerError, 500), "HTTP 500", False),
    (anthropic.APIConnectionError(request=httpx2.Request("POST", "https://api.anthropic.com")), "could not be reached", False),
    (anthropic.APITimeoutError(request=httpx2.Request("POST", "https://api.anthropic.com")), "APITimeoutError", False),
    # anything else (an SDK too old for a request field, a bug): the video waits and the run goes on
    (TypeError(f"create() got an unexpected keyword argument, key {API_KEY}"), r"model call failed \(TypeError\)", True),
])
def test_api_failures_become_short_errors_without_the_key(error, why, fatal):
    classifier, _ = classifier_with(error)
    with pytest.raises(llm.LlmError, match=why) as err:
        classifier.classify(TOPIC, vid(), "m")
    assert err.value.fatal is fatal
    assert API_KEY not in str(err.value) and err.value.__cause__ is None


def test_real_classifier_needs_a_saved_key():
    assert llm.real_classifier() is None and llm.key_saved() is False
    secretstore.set(llm.SECRET_NAME, API_KEY)
    assert llm.key_saved() is True
    with pytest.raises(AssertionError, match="real Anthropic client"):  # it would build one: the guard works
        llm.real_classifier()


def test_key_saved_is_false_when_the_store_cannot_be_read(monkeypatch):
    monkeypatch.setattr(settings, "secrets_backend", "systemd")  # and no credentials directory
    assert llm.key_saved() is False


# --- the judge: saved answers ---

def test_yes_passes_no_drops_and_the_reason_is_shown(store):
    j = judge(store, FakeClassifier(YES, NO))
    assert j.decide(params(), vid("v1")) == ("pass", "model says yes (90% sure): It explains a research paper.")
    assert j.decide(params(), vid("v2")) == ("drop", "model says no (80% sure): It is a product launch.")
    assert j.calls == 2 and store.llm_usage(DAY) == (2, 600, 80)


def test_an_unsure_yes_drops(store):
    j = judge(store, FakeClassifier(llm.Verdict(True, 0.4, "Maybe.")))
    outcome, reason = j.decide(params(), vid())
    assert outcome == "drop" and "only 40% sure and this node wants 50%" in reason
    # the same saved answer passes a node that asks for less
    assert j.decide(params(min_confidence=0.3), vid())[0] == "pass" and j.calls == 1


def test_a_video_is_paid_for_once(store):
    model = FakeClassifier(YES)
    assert judge(store, model).decide(params(), vid())[0] == "pass"
    later = judge(store, model, now=NOW + timedelta(days=40))  # another run, another process
    assert later.decide(params(), vid())[0] == "pass" and later.calls == 0
    assert model.asked == [(TOPIC, "v1", "claude-haiku-5-5")]


def test_a_new_topic_or_model_asks_again(store):
    model = FakeClassifier(YES, NO, YES)
    j = judge(store, model)
    assert j.decide(params(), vid())[0] == "pass"
    assert j.decide(params(prompt="Cooking"), vid())[0] == "drop"
    assert j.decide(params(model="claude-sonnet-5-6"), vid())[0] == "pass"
    assert [m for _t, _v, m in model.asked] == ["claude-haiku-5-5", "claude-haiku-5-5", "claude-sonnet-5-6"]
    assert j.decide(params(prompt=f"  {TOPIC}\n"), vid())[0] == "pass" and j.calls == 3  # spacing is not a new topic


# --- the judge: no answer ---

def test_without_a_key_nothing_is_asked_and_the_video_waits(store):
    j = llm.Judge(store, DAY, NOW, lambda: None, "m", 200)
    assert j.decide(params(), vid("v1")) == ("wait", llm.NO_KEY)
    assert j.decide(params(), vid("v2")) == ("wait", llm.NO_KEY)
    assert j.calls == 0 and store.llm_usage(DAY) == (0, 0, 0)


def test_an_unreadable_secret_store_waits(store):
    def broken():
        raise secretstore.SecretStoreError("CREDENTIALS_DIRECTORY is not set")

    j = llm.Judge(store, DAY, NOW, broken, "m", 200)
    outcome, reason = j.decide(params(), vid())
    assert outcome == "wait" and "secret store could not be read" in reason


def test_daily_limit_counts_failed_calls_and_makes_videos_wait(store):
    model = FakeClassifier(YES, llm.LlmError("the model gave no answer"), default=NO)
    j = judge(store, model, cap=2)
    assert j.decide(params(), vid("v1"))[0] == "pass"
    assert j.decide(params(), vid("v2"))[0] == "wait"
    outcome, reason = j.decide(params(), vid("v3"))
    assert outcome == "wait" and "limit of 2 model calls a day" in reason and len(model.asked) == 2
    assert j.decide(params(), vid("v1"))[0] == "pass"  # a saved answer needs no call
    assert judge(store, model, cap=2).decide(params(), vid("v4"))[0] == "wait"  # the next run, the same day
    tomorrow = llm.Judge(store, "2026-10-31", NOW + timedelta(days=1), lambda: model, "m", 2)
    assert tomorrow.decide(params(), vid("v4"))[0] == "drop"


def test_a_preview_asks_about_a_limited_number_of_videos(store):
    j = judge(store, FakeClassifier(default=YES), max_new_calls=2)
    outcomes = [j.decide(params(), vid(f"v{i}")) for i in range(4)]
    assert [o for o, _ in outcomes] == ["pass", "pass", "wait", "wait"]
    assert "at most 2 videos" in outcomes[2][1] and j.calls == 2
    assert judge(store, FakeClassifier(default=NO)).decide(params(), vid("v2"))[0] == "drop"  # a run still asks


def test_a_failure_that_would_repeat_stops_the_asking(store):
    model = FakeClassifier(llm.LlmError("the Anthropic API key was refused", fatal=True))
    j = judge(store, model)
    assert j.decide(params(), vid("v1")) == ("wait", "the Anthropic API key was refused")
    assert j.decide(params(), vid("v2")) == ("wait", "the Anthropic API key was refused")
    assert len(model.asked) == 1 and store.llm_verdict("v1", llm.question_key(TOPIC, "claude-haiku-5-5")) is None


def test_three_failures_in_a_row_stop_the_asking(store):
    down = llm.LlmError("the Anthropic API could not be reached (APIConnectionError)")
    model = FakeClassifier(YES, down, down, down)
    j = judge(store, model)
    outcomes = [j.decide(params(), vid(f"v{i}")) for i in range(6)]
    assert [o for o, _ in outcomes] == ["pass", "wait", "wait", "wait", "wait", "wait"]
    assert len(model.asked) == 4 and "3 model calls failed in a row" in outcomes[5][1]


def test_a_success_between_failures_keeps_asking(store):
    down = llm.LlmError("could not be reached")
    model = FakeClassifier(down, down, YES, down, down, YES)
    j = judge(store, model)
    assert [j.decide(params(), vid(f"v{i}"))[0] for i in range(6)] == ["wait", "wait", "pass", "wait", "wait", "pass"]


def test_a_failed_video_is_not_asked_about_again_for_two_hours(store):
    model = FakeClassifier(llm.LlmError("the model gave no answer (stopped: refusal)"), YES)
    assert judge(store, model).decide(params(), vid())[0] == "wait"
    soon = judge(store, model, now=NOW + timedelta(minutes=30))  # the next half-hourly run
    outcome, reason = soon.decide(params(), vid())
    assert outcome == "wait" and "stopped: refusal" in reason and "30 min ago" in reason and soon.calls == 0
    assert soon.decide(params(), vid("other"))[0] == "pass"  # other videos are still asked about
    later = judge(store, FakeClassifier(YES), now=NOW + llm.RETRY_AFTER + timedelta(minutes=1))
    assert later.decide(params(), vid())[0] == "pass" and later.calls == 1
    assert store.kv_get(f"{llm.FAIL_KEY}v1:{llm.question_key(TOPIC, 'claude-haiku-5-5')}") is None


def test_old_failure_notes_are_cleared(store):
    store.kv_set(llm.FAIL_KEY + "old:k", "why", NOW - timedelta(days=8))
    store.kv_set(llm.FAIL_KEY + "recent:k", "why", NOW - timedelta(days=1))
    store.kv_set("subscriptions", "[]", NOW - timedelta(days=30))  # someone else's entry
    judge(store, FakeClassifier())
    assert store.kv_get(llm.FAIL_KEY + "old:k") is None
    assert store.kv_get(llm.FAIL_KEY + "recent:k") and store.kv_get("subscriptions")


def test_a_billed_but_unusable_reply_counts_its_tokens(store):
    classifier, _ = classifier_with(response(stop_reason="max_tokens"))
    j = judge(store, classifier)
    assert j.decide(params(), vid())[0] == "wait" and store.llm_usage(DAY) == (1, 310, 45)
