"""Send a short alert when a systemd unit fails (deploy/ytps-alert@.service runs this).

The destination is one secret, `alert-webhook`, in one of two forms:

- an https:// webhook URL (Slack and Discord both read the JSON this posts);
- `gmail:ADDRESS:APP_PASSWORD`, which emails the alert from that Gmail account to itself over SMTPS
  (smtp.gmail.com:465) with a Google app password. `sudo bash setup.sh alert-email` stores this form.

Either way it is a secret (a webhook URL lets anyone post to the channel, an app password signs in to the mailbox).
It comes from the secret store, is only ever used to send, and is never printed, logged or put in an error message.

    python -m app.alert ytps-run.service
"""
import json
import smtplib
import socket
import ssl
import sys
import urllib.request
from collections.abc import Callable
from email.message import EmailMessage

from app import secretstore
from app.config import settings
from app.state import State

WEBHOOK = "alert-webhook"
EMAIL_PREFIX = "gmail:"
SMTP_HOST, SMTP_PORT = "smtp.gmail.com", 465
TIMEOUT_SECONDS = 10


def _post(url: str, body: bytes, timeout: float) -> None:
    request = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - https is checked by the caller
        response.read()


def _gmail_login(target: str) -> tuple[str, str] | None:
    """(address, app password) from `gmail:ADDRESS:APP_PASSWORD`, or None when either part is missing."""
    address, _, password = target[len(EMAIL_PREFIX):].partition(":")
    address, password = address.strip(), password.replace(" ", "")  # Google shows app passwords in groups of four
    if "@" not in address or not password:
        return None
    return address, password


def _email(address: str, password: str, subject: str, text: str, timeout: float,
           smtp_factory: Callable = smtplib.SMTP_SSL) -> None:
    msg = EmailMessage()
    msg["From"] = msg["To"] = address
    msg["Subject"] = subject
    msg.set_content(text + "\n")
    with smtp_factory(SMTP_HOST, SMTP_PORT, context=ssl.create_default_context(), timeout=timeout) as smtp:
        smtp.login(address, password)
        smtp.send_message(msg)


def _last_error() -> str | None:
    """The error the newest run recorded, if the state database has one."""
    if not (settings.data_dir / "state.db").exists():
        return None
    state = State(settings.data_dir / "state.db")
    try:
        rows = state.recent_runs(limit=1)
    finally:
        state.close()
    summary = rows[0]["summary"] if rows else None
    return summary.get("error") if isinstance(summary, dict) else None


def message(unit: str) -> str:
    try:
        error = _last_error()
    except Exception:  # noqa: BLE001 - the alert must still go out
        error = None
    text = f"youtube-playlist-sorter: {unit} failed on {socket.gethostname()}."
    if error:
        text += f" {error}"
    return text + f" Details: journalctl -u {unit}"


def main(argv: list[str] | None = None, smtp_factory: Callable = smtplib.SMTP_SSL) -> int:
    args = sys.argv[1:] if argv is None else argv
    unit = args[0] if args else "a unit"
    try:
        target = secretstore.get(WEBHOOK)
    except secretstore.SecretStoreError as err:
        print(f"Error: {err}", file=sys.stderr)
        return 1
    if not target:
        print(f"Error: no {WEBHOOK} secret; import one with: sudo bash setup.sh secret {WEBHOOK} "
              "(a webhook URL) or sudo bash setup.sh alert-email (Gmail)", file=sys.stderr)
        return 1
    login = None
    if target.startswith(EMAIL_PREFIX):
        login = _gmail_login(target)
        if login is None:
            print(f"Error: the {WEBHOOK} secret has no Gmail address or app password; "
                  "store it again with: sudo bash setup.sh alert-email", file=sys.stderr)
            return 1
    elif not target.startswith("https://"):
        print(f"Error: the {WEBHOOK} secret must be an https:// URL, or a Gmail login stored with "
              "sudo bash setup.sh alert-email", file=sys.stderr)
        return 1
    text = message(unit)
    try:
        if login:
            _email(*login, f"youtube-playlist-sorter: {unit} failed", text, TIMEOUT_SECONDS, smtp_factory)
        else:
            body = json.dumps({"text": text, "content": text}).encode()  # Slack reads "text", Discord reads "content"
            _post(target, body, TIMEOUT_SECONDS)
    except smtplib.SMTPAuthenticationError:
        print("Error: alert not sent (Google refused the sign-in). Make a new app password at "
              "https://myaccount.google.com/apppasswords and run: sudo bash setup.sh alert-email", file=sys.stderr)
        return 1
    except Exception as err:  # noqa: BLE001 - the message names the type only; the secret could be in the text
        print(f"Error: alert not sent ({type(err).__name__})", file=sys.stderr)
        return 1
    print(f"Alert sent for {unit}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
