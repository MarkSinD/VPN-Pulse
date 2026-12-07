"""Pages for people: the file link, the sign-in hint, the app step and the wording."""
import json
from pathlib import Path
import secrets
import shutil
import subprocess
import uuid

from fastapi import HTTPException
import pytest

from test_browser_issuing import BASE, client_for, env, login  # noqa: F401  (env is a fixture)
from vpnpulse.api.browser import MIN_APP_VERSION

ROOT = Path(__file__).parents[1]
HTML = {"Accept": "text/html,application/xhtml+xml"}


class Checker:
    state = "active"

    def current_state(self, user_id):
        return self.state


@pytest.fixture
def account(env):
    db, service, member, access, issuer, remote = env
    checker = Checker()
    client = client_for(service, checker)
    login(client, access, member)
    device = client.post(BASE + "/devices", json={"name": "Phone"}).json()["id"]
    assert client.post(f"{BASE}/devices/{device}/profile", headers={"Idempotency-Key": "page-test"}).status_code == 201
    return service, client, device, checker


def page(response, status):
    assert response.status_code == status and response.headers["content-type"].startswith("text/html")
    assert 'href="/account/"' in response.text
    return response.text


def test_file_link_errors_are_pages_in_the_person_s_language(account, monkeypatch):
    service, client, device, checker = account
    path = f"{BASE}/devices/{device}/file"
    assert "Файл не найден" in page(client.get(f"{BASE}/devices/{uuid.uuid4()}/file", headers=HTML), 404)
    english = {**HTML, "Accept-Language": "en-GB,en;q=0.9"}
    assert "Back to your account" in page(client.get(f"{BASE}/devices/{uuid.uuid4()}/file", headers=english), 404)
    with monkeypatch.context() as patch:
        patch.setattr(service.artifact_store, "read", lambda *a, **kw: (_ for _ in ()).throw(
            HTTPException(429, detail={"code": "RATE_LIMITED"}, headers={"Retry-After": "7"})))
        busy = client.get(path, headers=HTML)
        assert "Повторите" in page(busy, 429) and busy.headers["retry-after"] == "7"
    service.artifact_store.key = secrets.token_bytes(32)
    assert "Отключите устройство" in page(client.get(path, headers=HTML), 503)
    checker.state = "left"
    assert "Доступ закрыт" in page(client.get(path, headers=HTML), 403)
    stranger = client_for(service)
    assert "Сессия истекла" in page(stranger.get(path, headers=HTML), 401)
    api = stranger.get(path)
    assert api.status_code == 401 and api.json()["code"] == "SESSION_EXPIRED"


def test_sign_in_hint_app_step_links_and_wording(account):
    service, client, device, checker = account
    service.config["access"]["browser_app_links"] = {
        "android": "https://example.org/app-android", "iphone": "http://example.org/plain",
        "windows": "javascript:alert(1)", "other": "https://example.org/other"}
    assert client.get(BASE + "/devices").json()["apps"] == {"android": "https://example.org/app-android"}
    signed_in = client.get(BASE + "/strings/ru").json()
    assert signed_in["revoke"] == "Отключить" and MIN_APP_VERSION in signed_in["app"]
    assert MIN_APP_VERSION in client.get(BASE + "/strings/en").json()["app"]
    anonymous = client_for(service).get(BASE + "/strings/ru").json()
    assert "Chrome" in anonymous["browser"] and "Safari" in anonymous["browser"]
    assert "app" not in anonymous and "revoke" not in anonymous
    for language in ("ru", "en"):
        words = json.loads((ROOT / "i18n" / f"{language}.json").read_text(encoding="utf-8"))
        assert all(not value.lower().startswith("отозвать") for key, value in words.items() if key.startswith("account."))


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not available")
def test_request_id_fallback_builds_valid_uuids_without_random_uuid(tmp_path):
    script = (ROOT / "web" / "account" / "account.js").read_text(encoding="utf-8").replace("\r\n", "\n")
    start = script.index("function requestId()")
    body = script[start:script.index("\n}\n", start) + 2]
    probe = tmp_path / "probe.js"
    probe.write_text("const crypto = {getRandomValues: a => require('crypto').getRandomValues(a)};\n" + body
                     + "\nconst ids = Array.from({length: 500}, requestId);\n"
                     "console.log(JSON.stringify({ok: ids.every(i => /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-"
                     "[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(i)), unique: new Set(ids).size}));\n", encoding="utf-8")
    result = subprocess.run([shutil.which("node"), str(probe)], capture_output=True, text=True, timeout=60)
    assert json.loads(result.stdout) == {"ok": True, "unique": 500}


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not available")
@pytest.mark.parametrize("pair, expected", [
    ({"feed": "https://f", "main": "vless://m", "backup": "vless://b"},
     ["p", "img", "div:feed", "details[summary,div:main,div:backup]"]),
    ({"main": "vless://m", "backup": "vless://b"}, ["div:main", "div:backup"]),
])
def test_links_show_with_and_without_a_subscription(tmp_path, pair, expected):
    script = (ROOT / "web" / "account" / "account.js").read_text(encoding="utf-8").replace("\r\n", "\n")
    start = script.index("function showLinks(")
    body = script[start:script.index("\n}\n", start) + 2]
    probe = tmp_path / "probe.js"
    probe.write_text(
        "class Node { constructor(tag) { this.tag = tag; this.children = []; this.dataset = {}; this.parent = null; }\n"
        "  append(...n) { for (const c of n) { c.parent = this; this.children.push(c); } }\n"
        "  remove() { if (this.parent) this.parent.children = this.parent.children.filter(c => c !== this); }\n"
        "  setAttribute() {} querySelector() { return null; } }\n"
        "const document = {createElement: tag => new Node(tag)};\n"
        "const el = (tag, text) => Object.assign(document.createElement(tag), {textContent: text || ''});\n"
        "const base = '/api'; const words = new Proxy({}, {get: (_, k) => String(k)});\n"
        + body +
        "\nconst card = new Node('article'); card.dataset.id = 'd1';\n"
        f"showLinks(card, {json.dumps(pair)}, '/devices/d1');\n"
        "const show = n => n.tag === 'div' && n.className === 'link-row' ? 'div:' + n.children[1].id.split('-')[1]\n"
        "  : n.tag === 'details' ? 'details[' + n.children.map(show).join(',') + ']' : n.tag;\n"
        "console.log(JSON.stringify(card.children[0].children.map(show)));\n", encoding="utf-8")
    result = subprocess.run([shutil.which("node"), str(probe)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == expected


def test_a_configuration_error_does_not_ask_to_disconnect_the_device(account):
    service, client, device, checker = account
    server = service.deployment["servers"]["s1"]
    server["endpoint"], server["endpoint_revision"] = "not a host", "two"
    text = page(client.get(f"{BASE}/devices/{device}/file", headers=HTML), 503)
    assert "Попробуйте позже" in text and "Отключите" not in text
    assert client.get(f"{BASE}/devices/{device}/file").json()["code"] == "FILE_TEMPORARILY_UNAVAILABLE"
