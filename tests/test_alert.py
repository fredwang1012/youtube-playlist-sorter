"""The alert sent when a scheduled run fails: a webhook POST whose URL is a secret and is never printed."""
import json

import pytest

from app import alert
from app.state import State
from tests.test_run import NOW

HOOK = "https://hooks.example.test/T000/SECRET"


@pytest.fixture
def posted(monkeypatch):
    calls = []

    def fake_post(url, body, timeout):
        calls.append((url, json.loads(body), timeout))

    monkeypatch.setattr(alert, "_post", fake_post)
    return calls


@pytest.fixture
def hook(monkeypatch):
    monkeypatch.setattr(alert.secretstore, "get", lambda name: HOOK if name == alert.WEBHOOK else None)


def test_alert_names_the_unit_and_the_last_error(hook, posted, capsys):
    s = State()
    run_id = s.start_run(NOW)
    s.finish_run(run_id, NOW, {"trigger": "timer", "kind": "auth_expired",
                               "error": "Google auth expired or was revoked; sign in again."})
    s.close()
    assert alert.main(["ytps-run.service"]) == 0
    [(url, body, timeout)] = posted
    assert url == HOOK and timeout <= 15
    assert body["text"] == body["content"]  # Slack reads "text", Discord reads "content"
    assert "ytps-run.service failed" in body["text"] and "sign in again" in body["text"]
    out = capsys.readouterr()
    assert "SECRET" not in out.out + out.err


def test_alert_without_a_run_record_still_sends(hook, posted):
    assert alert.main(["ytps-run.service"]) == 0
    assert "journalctl -u ytps-run.service" in posted[0][1]["text"]


def test_no_webhook_configured_is_an_error_without_a_post(monkeypatch, posted, capsys):
    monkeypatch.setattr(alert.secretstore, "get", lambda name: None)
    assert alert.main(["ytps-run.service"]) == 1
    assert posted == [] and "alert-webhook" in capsys.readouterr().err


def test_a_failed_post_never_prints_the_url(hook, monkeypatch, capsys):
    def down(url, body, timeout):
        raise OSError(f"could not reach {url}")

    monkeypatch.setattr(alert, "_post", down)
    assert alert.main(["ytps-run.service"]) == 1
    out = capsys.readouterr()
    assert "SECRET" not in out.out + out.err and "OSError" in out.err


def test_only_https_webhooks_are_used(monkeypatch, posted, capsys):
    monkeypatch.setattr(alert.secretstore, "get", lambda name: "http://plain.example.test/hook")
    assert alert.main(["ytps-run.service"]) == 1
    assert posted == [] and "https" in capsys.readouterr().err
