from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

from app.core.config import Settings
from tests.conftest import ROOT

SERVER = ROOT / "deploy/server"
RUNBOOK = ROOT / "docs/RUNBOOK.md"
FAKE_DOCKER = """#!/bin/sh
case "$1 $2" in
    "info "*) exit 0 ;;
    "compose version") echo 2.29.1 ;;
    "volume inspect") exit 1 ;;
    "ps --format") printf '%b' "${FAKE_PS:-}" ;;
    *) echo "fake docker: $*" >&2; exit 1 ;;
esac
"""


def bash(script: str, tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    """Runs `script` after sourcing server.sh with its folders moved to tmp_path."""
    fake = tmp_path / "bin"
    fake.mkdir(exist_ok=True)
    (fake / "docker").write_text(FAKE_DOCKER)
    (fake / "docker").chmod(0o755)
    stack = tmp_path / "server"
    stack.mkdir(exist_ok=True)
    shutil.copy(SERVER / "env.example", stack / "env.example")
    prelude = (
        f"source {ROOT / 'server.sh'}\n"
        f"DIR={stack}; ENV_FILE=$DIR/.env; SECRETS=$DIR/secrets; STATE=$DIR/state; "
        "BACKUPS=$DIR/backups\n"
    )
    return subprocess.run(  # noqa: S603
        ["bash", "-c", prelude + script],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env={**os.environ, "PATH": f"{fake}:{os.environ['PATH']}", **env},
    )


def compose() -> dict:
    return yaml.safe_load((SERVER / "compose.yml").read_text())


needs_age = pytest.mark.skipif(shutil.which("age-keygen") is None, reason="needs age-keygen")


@needs_age
def test_init_creates_settings_and_secrets_once(tmp_path: Path) -> None:
    result = bash("cmd_init --domain slots.example.com --email ops@example.com", tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    stack = tmp_path / "server"
    env = (stack / ".env").read_text()
    assert "\nDOMAIN=slots.example.com\n" in env
    assert "\nFIRST_ADMIN_EMAIL=ops@example.com\n" in env
    assert re.search(r"\nBACKUP_AGE_RECIPIENT=age1[0-9a-z]{58}\n", env)
    assert stat.S_IMODE((stack / ".env").stat().st_mode) == 0o600

    secrets = stack / "secrets"
    assert stat.S_IMODE(secrets.stat().st_mode) == 0o700
    assert stat.S_IMODE((secrets / "backup").stat().st_mode) == 0o700
    assert stat.S_IMODE((secrets / "backup/age_identity").stat().st_mode) == 0o600
    # Containers run as other users: readable files inside the closed secrets/.
    assert stat.S_IMODE((secrets / "app/jwt_signing_key").stat().st_mode) == 0o644
    assert re.fullmatch(r"[A-Z2-7]{32}", (secrets / "app/first_admin_totp_secret").read_text())
    app_password = (secrets / "db/app_password").read_text()
    assert (secrets / "app/database_url").read_text() == (
        f"postgresql://slots_app:{app_password}@db:5432/slots"
    )

    # The API accepts them in production mode (strong, distinct, admin password length).
    settings = Settings(_secrets_dir=str(secrets / "app"), environment="production")  # type: ignore[call-arg]
    assert settings.database_url.startswith("postgresql+asyncpg://slots_app:")
    assert settings.first_admin_totp_secret is not None

    before = {p: p.read_text() for p in secrets.rglob("*") if p.is_file()}
    again = bash("cmd_init", tmp_path)
    assert again.returncode == 0, again.stdout + again.stderr
    assert {p: p.read_text() for p in secrets.rglob("*") if p.is_file()} == before
    assert (stack / ".env").read_text() == env


def test_every_mounted_secret_is_created_by_init() -> None:
    script = (ROOT / "server.sh").read_text()
    required = set(re.search(r'REQUIRED_SECRETS="([^"]+)"', script, re.S)[1].split())  # type: ignore[index]
    mounted = set()
    for service in compose()["services"].values():
        for volume in service.get("volumes", []):
            source = volume.split(":")[0]
            if source.startswith("./secrets/") and source.count("/") == 3:
                mounted.add(source.removeprefix("./secrets/"))
    assert mounted, "no secret files mounted?"
    assert mounted <= required, mounted - required


def test_server_stack_does_not_share_names_with_the_local_stand() -> None:
    """The local stand is the Compose project "slot-booking" (the folder name). With
    the same project name the server stack would take over its containers and its
    database volume."""
    server = compose()
    assert server["name"] not in {"slot-booking", ROOT.name}
    assert f"PROJECT={server['name']}\n" in (ROOT / "server.sh").read_text()
    images = {s["image"] for s in server["services"].values() if "image" in s}
    images.add(server["x-app"]["image"])
    assert not [i for i in images if i.startswith("slot-booking-api")], images


def test_every_port_setting_is_in_the_example_and_in_server_sh() -> None:
    text = (SERVER / "compose.yml").read_text()
    used = set(re.findall(r"\$\{([A-Z_]+_PORT):-", text))
    assert {"HTTP_PORT", "HTTPS_PORT", "GRAFANA_PORT"} <= used
    example = (SERVER / "env.example").read_text()
    script = (ROOT / "server.sh").read_text()
    for name in used:
        assert f"\n{name}=" in example, name
        assert f"{name}:" in script, name  # PORT_SETTINGS: what `up` and `doctor` check


def test_only_caddy_is_reachable_from_outside() -> None:
    for name, service in compose()["services"].items():
        for port in service.get("ports", []):
            if name != "caddy":
                assert port.startswith("127.0.0.1:"), f"{name} publishes {port}"


def test_app_containers_take_secrets_from_files_only() -> None:
    env = compose()["x-app"]["environment"]
    for name in ("DATABASE_URL", "JWT_SIGNING_KEY", "SESSION_SECRET", "DATA_ENCRYPTION_KEY"):
        assert name not in env
    assert env["SECRETS_DIR"] == "/run/secrets"
    assert env["ENVIRONMENT"] == "production"
    assert env["TRUSTED_PROXY_HOPS"] == "1"  # Caddy, which replaces X-Forwarded-For


def test_up_moves_taken_monitoring_ports_to_free_ones(tmp_path: Path) -> None:
    """Another project's Grafana and Prometheus hold 3000, 3001 and 9090; the
    stack's own Caddy holds 443 and is no conflict."""
    script = """
        mkdir -p "$DIR" && cp "$DIR/env.example" "$ENV_FILE"
        env_set DOMAIN slots.localhost
        DOMAIN=slots.localhost YES=1
        check_ports
    """
    taken = (
        "other-grafana-1\\t127.0.0.1:3000->3000/tcp, 127.0.0.1:3001->3000/tcp\\n"
        "other-prometheus-1\\t0.0.0.0:9090->9090/tcp\\n"
        "slot-booking-server-caddy-1\\t0.0.0.0:443->443/tcp\\n"
    )
    result = bash(script, tmp_path, FAKE_PS=taken)
    assert result.returncode == 0, result.stdout + result.stderr
    env = (tmp_path / "server/.env").read_text()
    grafana = int(re.findall(r"^GRAFANA_PORT=(\d+)$", env, re.M)[-1])
    prometheus = int(re.findall(r"^PROMETHEUS_PORT=(\d+)$", env, re.M)[-1])
    assert grafana > 3001
    assert prometheus > 9090
    assert "\nHTTPS_PORT=443\n" in env  # held by the stack itself


def test_up_refuses_taken_80_and_443_on_a_real_domain(tmp_path: Path) -> None:
    script = """
        mkdir -p "$DIR" && cp "$DIR/env.example" "$ENV_FILE"
        DOMAIN=slots.example.com YES=1
        check_ports
    """
    result = bash(script, tmp_path, FAKE_PS="other-nginx-1\\t0.0.0.0:443->443/tcp\\n")
    assert result.returncode == 1
    assert "порты 443 нужны Caddy" in result.stderr


def test_render_alertmanager_routes_to_email_and_telegram(tmp_path: Path) -> None:
    script = """
        mkdir -p "$DIR" && cp "$DIR/env.example" "$ENV_FILE"
        env_set ALERT_EMAIL oncall@example.com
        env_set TELEGRAM_CHAT_ID -100200300
        env_set SMTP_HOST smtp.example.com
        env_set SMTP_PORT 465
        env_set SMTP_USERNAME bot@example.com
        env_set MAIL_FROM "Slot Booking <bot@example.com>"
        secret_put monitoring telegram_bot_token token
        secret_put monitoring smtp_password password
        render_alertmanager
        echo "targets=$ALERT_TARGETS"
    """
    result = bash(script, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "targets=почта oncall@example.com, Telegram -100200300" in result.stdout
    rendered = tmp_path / "server/state/alertmanager/alertmanager.yml"
    config = yaml.safe_load(rendered.read_text())
    assert config["global"]["smtp_smarthost"] == "smtp.example.com:465"
    assert config["global"]["smtp_require_tls"] is False  # 465 is TLS from the start
    assert config["global"]["smtp_from"] == "Slot Booking <bot@example.com>"
    (receiver,) = config["receivers"]
    assert receiver["email_configs"][0]["to"] == "oncall@example.com"
    assert receiver["telegram_configs"][0]["chat_id"] == -100200300
    amtool = shutil.which("amtool")
    if amtool:
        check = subprocess.run(  # noqa: S603
            [amtool, "check-config", str(rendered)], capture_output=True, text=True, check=False
        )
        assert check.returncode == 0, check.stdout + check.stderr


def test_render_alertmanager_without_targets_still_valid(tmp_path: Path) -> None:
    result = bash(
        'mkdir -p "$DIR" && cp "$DIR/env.example" "$ENV_FILE" && render_alertmanager '
        '&& echo "targets=[$ALERT_TARGETS]"',
        tmp_path,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "targets=[]" in result.stdout
    config = yaml.safe_load((tmp_path / "server/state/alertmanager/alertmanager.yml").read_text())
    assert config["receivers"] == [{"name": "default"}]


def test_server_alerts_link_to_runbook_sections() -> None:
    anchors = {
        line.lstrip("#").strip().lower()
        for line in RUNBOOK.read_text().splitlines()
        if line.startswith("### ")
    }
    groups = yaml.safe_load((SERVER / "alerts-server.yml").read_text())["groups"]
    for rule in (r for g in groups for r in g["rules"]):
        path, _, anchor = rule["annotations"]["runbook"].partition("#")
        assert path == "docs/RUNBOOK.md"
        assert anchor in anchors, f"{rule['alert']}: no section #{anchor}"
        assert rule["labels"]["severity"] in {"critical", "warning"}


@pytest.mark.skipif(shutil.which("promtool") is None, reason="promtool is not installed")
@pytest.mark.parametrize(
    "args",
    [
        ["check", "rules", "alerts-server.yml"],
        ["test", "rules", "alerts-server.test.yml"],
        ["check", "config", "--syntax-only", "prometheus.yml"],
    ],
)
def test_server_promtool(args: list[str]) -> None:
    promtool = shutil.which("promtool")
    assert promtool
    result = subprocess.run(  # noqa: S603
        [promtool, *args], cwd=SERVER, capture_output=True, text=True, timeout=60, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(shutil.which("caddy") is None, reason="caddy is not installed")
def test_caddyfile_is_valid() -> None:
    caddy = shutil.which("caddy")
    assert caddy
    result = subprocess.run(  # noqa: S603
        [caddy, "adapt", "--config", str(SERVER / "Caddyfile"), "--validate"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env={**os.environ, "DOMAIN": "slots.example.com", "ACME_EMAIL": "ops@example.com"},
    )
    assert result.returncode == 0, result.stderr


def test_compose_file_is_valid(tmp_path: Path) -> None:
    if shutil.which("docker") is None:
        pytest.skip("docker is not installed")
    shutil.copy(SERVER / "env.example", tmp_path / ".env")
    result = subprocess.run(  # noqa: S603
        [  # noqa: S607
            "docker",
            "compose",
            "-f",
            str(SERVER / "compose.yml"),
            "--project-directory",
            str(tmp_path),
            "--profile",
            "tools",
            "--profile",
            "monitoring",
            "config",
            "-q",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if "docker: 'compose' is not a docker command" in result.stderr:
        pytest.skip("docker compose plugin is not installed")
    assert result.returncode == 0, result.stderr
