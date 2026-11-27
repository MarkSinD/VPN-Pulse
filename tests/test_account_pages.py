"""Pages for people: the file link, the sign-in hint, the app step and the wording."""
import json
from pathlib import Path
import secrets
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


def test_account_script_has_a_request_id_fallback():
    script = (ROOT / "web" / "account" / "account.js").read_text(encoding="utf-8")
    assert "crypto.getRandomValues" in script and "requestId()" in script
    assert "|| crypto.randomUUID()" not in script
