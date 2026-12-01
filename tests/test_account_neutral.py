"""Before sign-in the account looks like a neutral personal page."""
from datetime import UTC, datetime
import json
from pathlib import Path
import uuid

from fastapi.testclient import TestClient
import pytest
import yaml

from test_browser_issuing import BASE, ORIGIN, env  # noqa: F401  (env is a fixture)
from test_cli import run_cli
from test_store import CONFIG
from vpnpulse.artifact_store import EncryptedArtifactStore

ROOT = Path(__file__).parents[1]
FORBIDDEN = ("vpn", "amnezia", "wireguard", ".conf", "xray", "xhttp", "reality", "vless", "happ")


@pytest.fixture
def served(tmp_path, env, monkeypatch):
    """The real `vpn-pulse serve` application with the browser channel enabled."""
    from vpnpulse.serve import build_app
    assert run_cli("init", "--dir", tmp_path / "site")[0] == 0
    db, service, member, access, _, remote = env
    path = tmp_path / "site" / "config.yaml"
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    config.update(access=service.config["access"], servers=[{**CONFIG["servers"][0],
                  "access": service.config["servers"][0]["access"]}])
    config["storage"]["database"] = db.execute("PRAGMA database_list").fetchone()[2]
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    secrets_dir = path.parent / "secrets"
    (secrets_dir / "member-identity.key").write_text("identity")
    key = secrets_dir / "artifact-key"
    EncryptedArtifactStore.generate_key_file(key)
    deployment = {**service.deployment, "artifact_store": {"enabled": True, "key_file": str(key),
                                                           "root": str(tmp_path / "attachments")}}
    (secrets_dir / "access-deployment.json").write_text(json.dumps(deployment))
    monkeypatch.setattr("vpnpulse.serve.SshProvisioner", lambda deployment: remote)
    service.store.now = lambda: datetime.now(UTC)  # the served app uses the real clock

    def offline(*args, **kwargs):
        raise OSError("no network in tests")
    with TestClient(build_app(path, opener=offline), base_url=ORIGIN, headers={"Origin": ORIGIN}) as client:
        yield client, access, member


def leaks(response):
    text = (response.text + json.dumps(dict(response.headers))).lower()
    return [word for word in FORBIDDEN if word in text]


def test_nothing_under_account_or_browser_api_names_the_service_without_a_session(served):
    client, access, member = served
    device, operation = uuid.uuid4(), uuid.uuid4()
    requests = [("GET", path) for path in (
        "/account", "/account/", "/account/index.html", "/account/account.js", "/account/account.css",
        "/account/missing.txt", "/account/strings/ru", BASE + "/strings/ru", BASE + "/strings/en",
        BASE + "/strings/xx", BASE + "/devices", f"{BASE}/devices/{device}/file", f"{BASE}/devices/{device}/links",
        f"{BASE}/devices/{device}/links/qr", f"{BASE}/feed/{"A" * 43}", BASE + "/status", BASE + "/check", "/account/check.js",
        f"{BASE}/operations/{operation}", BASE + "/unknown")]
    requests += [("POST", BASE + "/session"), ("POST", BASE + "/devices"),
                 ("POST", f"{BASE}/devices/{device}/profile"), ("POST", f"{BASE}/devices/{device}/links"), ("POST", BASE + "/handoff"),
                 ("POST", BASE + "/telegram"), ("POST", BASE + "/check"),
                 ("DELETE", f"{BASE}/devices/{device}"),
                 ("DELETE", BASE + "/session")]
    checked = 0
    for method, path in requests:
        for accept in ("application/json", "text/html"):
            body = {"token": "x" * 43} if path.endswith("/session") and method == "POST" else {}
            response = client.request(method, path, headers={"Accept": accept},
                                      json=body if method == "POST" else None)
            assert not leaks(response), (method, path, accept, leaks(response))
            checked += 1
    assert checked == len(requests) * 2
    words = client.get(BASE + "/strings/ru").json()
    assert words["enter"] and "devices" not in words and "android" not in words


def test_full_texts_need_a_session_and_api_documentation_is_off(served):
    client, access, member = served
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404
    _, token = access.invitation(member)
    assert client.post(BASE + "/session", json={"token": token}).status_code == 204
    words = client.get(BASE + "/strings/en").json()
    assert "amnezia" in json.dumps(words).lower() and words["devices"]


def test_account_domain_proxy_exposes_only_the_account():
    caddy = (ROOT / "deploy" / "caddy" / "vpn-pulse-account.caddy").read_text(encoding="utf-8")
    site = caddy.split("{{ACCOUNT_DOMAIN}} {", 1)[1]
    assert "log" not in site
    assert "@account path /account /account/* /api/v1/browser/*" in site
    assert "redir / /account/" in site and "respond 404" in site
    assert site.count("reverse_proxy 127.0.0.1:8765") == 1
    monitor = (ROOT / "deploy" / "caddy" / "vpn-pulse.caddy").read_text(encoding="utf-8")
    for header in ("Strict-Transport-Security", "X-Content-Type-Options", "Referrer-Policy",
                   "X-Frame-Options", "-Server"):
        assert header in monitor and header in site
