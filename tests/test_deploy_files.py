"""The deploy kit for the Oracle VM: systemd units, setup.sh (runs on the VM) and push.sh (runs on the laptop).

Nothing here touches systemd, SSH or the VM; the files are read as text.
"""
import re
from pathlib import Path

import pytest

from app import alert as alert_module
from app import auth, llm
from app.config import Settings
from app.web import auth as web_auth

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"
CREDENTIALS = ("refresh-token", "login-client-secret", "session-key")
SANDBOX = {
    "NoNewPrivileges": "yes",
    "ProtectSystem": "strict",
    "ProtectHome": "yes",
    "PrivateTmp": "yes",
    "ReadWritePaths": "/var/lib/ytps",
    "RestrictAddressFamilies": "AF_INET AF_INET6 AF_UNIX",
    "MemoryDenyWriteExecute": "yes",
    "PrivateDevices": "yes",
    "ProtectKernelTunables": "yes",
    "ProtectKernelModules": "yes",
    "ProtectKernelLogs": "yes",
    "ProtectControlGroups": "yes",
    "ProtectClock": "yes",
    "ProtectHostname": "yes",
    "ProtectProc": "invisible",
    "RestrictNamespaces": "yes",
    "RestrictSUIDSGID": "yes",
    "LockPersonality": "yes",
    "SystemCallArchitectures": "native",
    "SystemCallFilter": "@system-service",
    "CapabilityBoundingSet": "",  # empty: no capabilities at all
}
# the web service signs people in; a timer run only needs the YouTube token
UNIT_CREDENTIALS = {"ytps.service": CREDENTIALS, "ytps-run.service": ("refresh-token",),
                    "ytps-alert@.service": ("alert-webhook",)}
SERVICES = ("ytps.service", "ytps-run.service", "ytps-alert@.service")
UNITS = ("ytps.service", "ytps-run.service", "ytps-run.timer", "ytps-alert@.service")


def text(name: str) -> str:
    return (DEPLOY / name).read_text(encoding="utf-8")


def unit(name: str) -> dict[str, dict[str, list[str]]]:
    """A systemd unit as {section: {key: [values in order]}}; keys may repeat, unlike configparser's INI."""
    sections: dict[str, dict[str, list[str]]] = {}
    current = None
    for line in text(name).splitlines():
        line = line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = sections.setdefault(line[1:-1], {})
            continue
        assert current is not None, f"{name}: key outside a section: {line}"
        key, _, value = line.partition("=")
        current.setdefault(key.strip(), []).append(value.strip())
    return sections


def env_of(service: dict[str, list[str]]) -> dict[str, str]:
    return dict(item.split("=", 1) for value in service.get("Environment", []) for item in value.split())


def setting_names() -> set[str]:
    return {name.upper() for name in Settings.model_fields}


# --- units ---

def test_credential_names_match_the_code():
    assert {auth.REFRESH_TOKEN, web_auth.LOGIN_CLIENT_SECRET, web_auth.SESSION_KEY} == set(CREDENTIALS)


@pytest.mark.parametrize("name", SERVICES)
def test_units_have_sandboxing_and_credentials(name):
    service = unit(name)["Service"]
    assert service["User"] == ["ytps"] and service["Group"] == ["ytps"]
    assert service["EnvironmentFile"] == ["/etc/ytps/env"]
    env = env_of(service)
    assert env["SECRETS_BACKEND"] == "systemd"
    assert env["DATA_DIR"] == "/var/lib/ytps"
    assert env["GRAPH_PATH"] == "/var/lib/ytps/mine.yaml"  # the UI edits the file the timer runs
    assert {k for k in env if not k.startswith("PYTHON")} <= setting_names()
    assert sorted(service["LoadCredentialEncrypted"]) == sorted(
        f"{c}:/etc/ytps/creds/{c}.cred" for c in UNIT_CREDENTIALS[name])
    for key, value in SANDBOX.items():
        assert service[key] == [value], key
    assert "AF_NETLINK" not in service["RestrictAddressFamilies"][0]


def test_serve_and_run_commands():
    serve = unit("ytps.service")["Service"]["ExecStart"]
    run = unit("ytps-run.service")["Service"]["ExecStart"]
    assert len(serve) == len(run) == 1
    # the venv's python directly, so uv is not in the runtime path
    assert serve == ["/opt/ytps-venv/bin/python -m app.cli serve"]
    assert run == ["/opt/ytps-venv/bin/python -m app.cli run --graph /var/lib/ytps/mine.yaml"]
    assert unit("ytps-run.service")["Service"]["Type"] == ["oneshot"]
    assert unit("ytps.service")["Install"]["WantedBy"] == ["multi-user.target"]
    assert "Install" not in unit("ytps-run.service")  # started only by the timer


def test_services_share_settings_and_sandbox():
    shared = ("User", "Group", "EnvironmentFile", "Environment", "WorkingDirectory", *SANDBOX)
    serve, run = unit("ytps.service")["Service"], unit("ytps-run.service")["Service"]
    for key in shared:
        assert sorted(serve.get(key, [])) == sorted(run.get(key, [])), key


def test_timer_every_6h_persistent():
    timer = unit("ytps-run.timer")
    assert timer["Timer"]["OnCalendar"] == ["*-*-* 00/6:00:00"]
    assert timer["Timer"]["Persistent"] == ["true"]
    assert timer["Timer"]["RandomizedDelaySec"] == ["10m"]
    assert timer["Timer"].get("Unit", ["ytps-run.service"]) == ["ytps-run.service"]
    assert timer["Install"]["WantedBy"] == ["timers.target"]


# --- scripts ---

SECRET_VARS = r"(value|secret|token|key|password|\w*SECRET\w*|\w*TOKEN\w*)"


@pytest.mark.parametrize("name", ["setup.sh", "push.sh"])
def test_scripts_are_strict_and_never_print_secrets(name):
    script = text(name)
    assert script.startswith("#!/usr/bin/env bash\n")
    assert "\nset -euo pipefail\n" in script
    assert not re.search(r"^\s*set -[a-z]*x", script, re.M), "tracing would print secrets"
    assert not re.search(rf"\becho\b[^\n]*\$\{{?{SECRET_VARS}\b", script, re.I)
    assert not re.search(rf"\bprintf\b[^|\n]*\$\{{?{SECRET_VARS}\b[^|\n]*$", script, re.I | re.M), \
        "printf of a secret is only allowed straight into a pipe"


def test_setup_script_creates_user_and_never_echoes_secrets():
    script = text("setup.sh")
    assert "\nAPP_USER=ytps\n" in script
    assert re.search(r"useradd --system\b[^;]*\"\$APP_USER\"", script)
    assert "/var/lib/ytps" in script and "/etc/ytps/creds" in script
    # hidden prompt, then the value goes to systemd-creds on stdin ("-"), never on its command line
    assert re.search(r"read -r?s", script) or "systemd-ask-password" in script
    assert re.search(r'printf \'%s\' "\$value" \| systemd-creds encrypt --name="\$name" - ', script)
    assert "| systemd-creds encrypt --name=session-key - " in script  # generated on the VM, never shown
    for credential in CREDENTIALS:
        assert credential in script
    assert "systemd-creds setup" in script
    assert "\nUV_VERSION=0.13.5\n" in script and "sha256sum --check" in script
    assert "astral.sh" not in script  # a checksummed release tarball, not a piped installer
    assert re.search(r"\b250\b", script), "LoadCredentialEncrypted needs systemd 250"


def test_setup_env_template_uses_real_settings():
    script = text("setup.sh")
    template = re.search(r"<<'ENV'\n(.*?)\nENV\n", script, re.S)
    assert template, "setup.sh writes /etc/ytps/env from a quoted heredoc"
    keys = {line.split("=", 1)[0].lstrip("# ") for line in template.group(1).splitlines()
            if re.match(r"#? ?[A-Z_]+=", line)}
    assert {"PUBLIC_URL", "AUTH_MODE", "LOGIN_CLIENT_ID", "OWNER_TAILSCALE_LOGIN"} <= keys
    assert keys <= setting_names()


def test_push_excludes_data_and_git():
    script = text("push.sh")
    for pattern in (".git", "./data", "node_modules", ".venv", ".env", "__pycache__", "./graphs/mine.yaml",
                    "client_secret*.json", "credentials*.json", "token*.json", "*.db", "*.sqlite", "dist",
                    "./.[!.]*"):
        assert f"--exclude='{pattern}'" in script, pattern
    assert "npm run build" in script
    assert "app/web/static/index.html" in script  # refuses to ship without the built UI
    assert re.search(r"uv sync --frozen --no-dev", script, re.I)  # "$REMOTE_UV sync": the lock decides, no resolve
    assert "systemctl try-restart" in script
    assert "sudo -n" in script  # fail fast instead of a password prompt fighting the piped stdin
    assert 'git -C "$ROOT" status --porcelain' in script and "--force" in script  # ships only committed code


def test_push_moves_refresh_token_on_stdin():
    script = text("push.sh")
    block = re.search(r"\nrefresh_token\(\) \{\n(.*?)\n\}\n", script, re.S).group(1)
    assert "| ssh" in block and "setup.sh secret refresh-token" in block
    assert "secretstore.get(auth.REFRESH_TOKEN)" in block


@pytest.mark.parametrize("name", [*UNITS, "setup.sh", "push.sh"])
def test_lf_line_endings(name):
    assert b"\r\n" not in (DEPLOY / name).read_bytes()


# --- a failed scheduled run sends an alert ---

def test_failed_run_starts_the_alert_unit():
    run = unit("ytps-run.service")
    assert run["Unit"]["OnFailure"] == ["ytps-alert@%n.service"]
    assert run["Service"]["SuccessExitStatus"] == ["3"]  # another run held the lock: not a failure


def test_alert_unit_posts_from_a_credential():
    alert = unit("ytps-alert@.service")
    service = alert["Service"]
    assert service["Type"] == ["oneshot"] and "Install" not in alert
    assert service["ExecStart"] == ["/opt/ytps-venv/bin/python -m app.alert %i"]
    assert "OnFailure" not in alert["Unit"]  # an alert that fails does not alert about itself
    assert "alert-webhook" in text("setup.sh")  # imported like the other secrets, on stdin


def test_alert_email_is_stored_as_the_alert_credential_on_stdin():
    script = text("setup.sh")
    assert "\n  alert-email) import_alert_email ;;\n" in script
    block = script.split("import_alert_email() {", 1)[1].split("\n}\n", 1)[0]
    assert re.search(r"read -rs", block)  # the app password prompt is hidden
    # app/alert.py reads "gmail:ADDRESS:APP_PASSWORD"; it reaches systemd-creds on stdin, never on a command line
    assert alert_module.EMAIL_PREFIX == "gmail:"
    assert re.search(r"printf 'gmail:%s:%s' \"\$address\" \"\$value\" \| systemd-creds encrypt "
                     r"--name=alert-webhook - \"\$CRED_DIR/alert-webhook\.cred\.new\"", block)
    assert "alert-email" in text("ytps-alert@.service") and "setup.sh alert-email" in (
        DEPLOY.parent / "docs" / "REMOTE.md").read_text(encoding="utf-8")


def test_llm_key_is_optional_and_never_named_by_the_unit_files():
    # a unit that names a credential whose file is missing does not start, and the model key is optional
    for name in SERVICES:
        assert llm.SECRET_NAME not in text(name), name
    script = text("setup.sh")
    assert f"\nLLM_KEY={llm.SECRET_NAME}\n" in script and "\nLLM_UNITS=(ytps.service ytps-run.service)\n" in script
    assert "\n  llm-key) import_llm_key ;;\n" in script and "\n  llm-key-remove) remove_llm_key ;;\n" in script
    block = script.split("import_llm_key() {", 1)[1].split("\n}\n", 1)[0]
    assert re.search(r"read -rs", block)  # hidden prompt
    # the key reaches systemd-creds on stdin, and the drop-ins are written only after the file is in place
    encrypt = re.search(r'printf \'%s\' "\$value" \| systemd-creds encrypt --name="\$LLM_KEY" - '
                        r'"\$CRED_DIR/\$LLM_KEY\.cred\.new"', block)
    assert encrypt and block.index("mv -f") < block.index("llm-key.conf") < block.index("systemctl daemon-reload")
    assert 'LoadCredentialEncrypted=%s:%s' in block and "$unit.d/llm-key.conf" in block
    remove = script.split("remove_llm_key() {", 1)[1].split("\n}\n", 1)[0]
    assert remove.index("llm-key.conf") < remove.index("daemon-reload") < remove.index('rm -f "$CRED_DIR/$LLM_KEY.cred"')
    assert "setup.sh llm-key" in (DEPLOY.parent / "docs" / "REMOTE.md").read_text(encoding="utf-8")


def test_push_installs_every_unit():
    script = text("push.sh")
    line = next(line for line in script.splitlines() if "/etc/systemd/system/" in line and "install" in line)
    for name in UNITS:
        assert f"/opt/ytps/deploy/{name}" in line, name
