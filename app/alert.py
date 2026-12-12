"""Post a short alert to a webhook when a systemd unit fails (deploy/ytps-alert@.service runs this).

The webhook URL is a secret (anyone holding it can post to the channel). It comes from the secret store, is only
ever used for the request, and is never printed, logged or put in an error message.

    python -m app.alert ytps-run.service
"""
import json
import socket
import sys
import urllib.request

from app import secretstore
from app.config import settings
from app.state import State

WEBHOOK = "alert-webhook"
TIMEOUT_SECONDS = 10


def _post(url: str, body: bytes, timeout: float) -> None:
    request = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - https is checked by the caller
        response.read()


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


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    unit = args[0] if args else "a unit"
    try:
        url = secretstore.get(WEBHOOK)
    except secretstore.SecretStoreError as err:
        print(f"Error: {err}", file=sys.stderr)
        return 1
    if not url:
        print(f"Error: no {WEBHOOK} secret; import one with: sudo bash setup.sh secret {WEBHOOK}", file=sys.stderr)
        return 1
    if not url.startswith("https://"):
        print(f"Error: the {WEBHOOK} secret must be an https:// URL", file=sys.stderr)
        return 1
    text = message(unit)
    body = json.dumps({"text": text, "content": text}).encode()  # Slack reads "text", Discord reads "content"
    try:
        _post(url, body, TIMEOUT_SECONDS)
    except Exception as err:  # noqa: BLE001 - the message names the type only; the URL could be in the text
        print(f"Error: alert not sent ({type(err).__name__})", file=sys.stderr)
        return 1
    print(f"Alert sent for {unit}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
