"""The alert sent when a scheduled run fails: a webhook POST or a Gmail email. The destination is a secret and is
never printed."""
import json
import smtplib
from typing import ClassVar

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


# --- the Gmail form of the secret: gmail:ADDRESS:APP_PASSWORD ---

ADDRESS = "owner@example.test"
GROUPS = ("abcd", "efgh", "ijkl", "mnop")  # a made-up stand-in: Google shows an app password as four groups
APP_PASSWORD = "".join(GROUPS)


class FakeSMTP:
    instances: ClassVar[list["FakeSMTP"]] = []
    refuse_login = False

    def __init__(self, host, port, context=None, timeout=None):
        self.host, self.port, self.timeout, self.sent, self.login_args = host, port, timeout, [], None
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def login(self, user, password):
        if FakeSMTP.refuse_login:
            raise smtplib.SMTPAuthenticationError(535, f"bad login {user} {password}".encode())
        self.login_args = (user, password)

    def send_message(self, msg):
        self.sent.append(msg)


@pytest.fixture(autouse=True)
def reset_smtp():
    FakeSMTP.instances, FakeSMTP.refuse_login = [], False


def gmail(monkeypatch, value=f"gmail:{ADDRESS}:{APP_PASSWORD}"):
    monkeypatch.setattr(alert.secretstore, "get", lambda name: value if name == alert.WEBHOOK else None)


def test_gmail_secret_emails_the_owner_and_posts_nothing(monkeypatch, posted, capsys):
    gmail(monkeypatch)
    s = State()
    run_id = s.start_run(NOW)
    s.finish_run(run_id, NOW, {"trigger": "timer", "kind": "auth_expired",
                               "error": "Google auth expired or was revoked; sign in again."})
    s.close()
    assert alert.main(["ytps-run.service"], smtp_factory=FakeSMTP) == 0
    [smtp] = FakeSMTP.instances
    assert (smtp.host, smtp.port) == ("smtp.gmail.com", 465) and smtp.timeout <= 15
    assert smtp.login_args == (ADDRESS, APP_PASSWORD)
    [msg] = smtp.sent
    assert msg["From"] == msg["To"] == ADDRESS
    assert msg["Subject"] == "youtube-playlist-sorter: ytps-run.service failed"
    body = msg.get_content()
    assert "sign in again" in body and "journalctl -u ytps-run.service" in body
    assert posted == []
    out = capsys.readouterr()
    assert APP_PASSWORD not in out.out + out.err and ADDRESS not in out.out + out.err


def test_gmail_app_password_may_be_pasted_with_spaces(monkeypatch):
    gmail(monkeypatch, f"gmail:{ADDRESS}:{' '.join(GROUPS)}")
    assert alert.main(["ytps-run.service"], smtp_factory=FakeSMTP) == 0
    assert FakeSMTP.instances[0].login_args == (ADDRESS, APP_PASSWORD)


@pytest.mark.parametrize("value", ["gmail:", f"gmail:{ADDRESS}", f"gmail:{ADDRESS}:", f"gmail::{APP_PASSWORD}",
                                   f"gmail:not-an-address:{APP_PASSWORD}"])
def test_incomplete_gmail_secret_is_an_error_without_a_send(monkeypatch, posted, capsys, value):
    gmail(monkeypatch, value)
    assert alert.main(["ytps-run.service"], smtp_factory=FakeSMTP) == 1
    assert FakeSMTP.instances == [] and posted == []
    out = capsys.readouterr()
    assert "alert-email" in out.err and APP_PASSWORD not in out.out + out.err


def test_refused_gmail_login_says_how_to_fix_it_and_prints_no_secret(monkeypatch, capsys):
    gmail(monkeypatch)
    FakeSMTP.refuse_login = True
    assert alert.main(["ytps-run.service"], smtp_factory=FakeSMTP) == 1
    out = capsys.readouterr()
    assert "app password" in out.err and "alert-email" in out.err
    assert APP_PASSWORD not in out.out + out.err and ADDRESS not in out.out + out.err


def test_failed_email_names_the_error_type_only(monkeypatch, capsys):
    gmail(monkeypatch)

    def down(host, port, context=None, timeout=None):
        raise OSError(f"could not reach {host} as {ADDRESS} with {APP_PASSWORD}")

    assert alert.main(["ytps-run.service"], smtp_factory=down) == 1
    out = capsys.readouterr()
    assert "OSError" in out.err and APP_PASSWORD not in out.out + out.err and ADDRESS not in out.out + out.err
