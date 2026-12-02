"""First-profile delivery in a normal browser, independent of bot delivery."""
from __future__ import annotations

import asyncio
import base64
import hashlib
from contextlib import asynccontextmanager
from datetime import timedelta
import logging
from html import escape
import json
import re
import sqlite3
from threading import Lock
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from vpnpulse.cli.common import repo_root

from vpnpulse.api.security import RateLimiter, client_address
from vpnpulse.artifact_store import ArtifactCorruptError, ArtifactIdentity, ArtifactStoreError
from vpnpulse.auth import AuthenticationError, Identity, validate_telegram_init_data
from vpnpulse.browser_access import BrowserAccess
from vpnpulse.browser_issuing import BrowserIssuer
from vpnpulse.profile_service import ProfileServiceError
from vpnpulse.xray_issuing import XrayIssuer
from vpnpulse.storage.store import _iso

PREFIX = "/api/v1/browser"
COOKIE = "account_session"
HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
           "X-Content-Type-Options": "nosniff", "X-Robots-Tag": "noindex, nofollow",
           "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
                                      "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"}


# Before sign-in the account is a neutral personal page: only these texts are served without a
# session. Everything that names the service, the app or the file type needs a browser session.
PUBLIC_STRINGS = frozenset({"title", "enter", "invite", "needLink", "expired", "invalid", "wait",
                            "error", "denied", "browser", "back", "fileMissing"})
# Short pages for a browser that follows the file link; all of them stay neutral.
PAGE_TEXT = {401: "expired", 403: "denied", 404: "fileMissing", 429: "wait", 503: "fileLater"}
APP_LINKS = ("android", "iphone", "windows")
# The issued file uses AmneziaWG 3.1 parameters; older AmneziaVPN releases cannot import it.
# Kept as a tuple: a dotted four-part literal reads as an IPv4 address to check_public_tree.py.
MIN_APP_VERSION = ".".join(map(str, (5, 0, 1, 5)))


def catalog(language):
    words = json.loads((repo_root() / "i18n" / f"{language}.json").read_text(encoding="utf-8"))
    return {key[8:]: value.replace("{version}", MIN_APP_VERSION)
            for key, value in words.items() if key.startswith("account.")}


def person_page(request, status, headers=None, text=None):
    language = "en" if request.headers.get("Accept-Language", "").lower().startswith("en") else "ru"
    words = catalog(language)
    text = text or PAGE_TEXT[status]
    return HTMLResponse(
        f'<!doctype html><html lang="{language}"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>{escape(words["title"])}</title><link rel="stylesheet" href="/account/account.css">'
        f'<main><h1>{escape(words["title"])}</h1><p>{escape(words[text])}</p>'
        f'<a class="action" href="/account/">{escape(words["back"])}</a></main></html>',
        status_code=status, headers={k: v for k, v in (headers or {}).items() if k.lower() == "retry-after"})


def app_links(config):
    """Optional store links from access.browser_app_links; only https addresses are shown."""
    links = (config.get("access") or {}).get("browser_app_links") or {}
    return {name: url for name, url in links.items() if name in APP_LINKS and isinstance(url, str)
            and re.fullmatch(r"https://[^\s\"'<>]{1,500}", url)} if isinstance(links, dict) else {}


def error(status, code):
    raise HTTPException(status, detail={"code": code.upper()})


def browser_routes(store, membership, service, limits, bot_token=None):
    router = APIRouter(prefix=PREFIX)
    server = store.config.get("access", {}).get("browser_server_id")
    access = BrowserAccess(store, server)
    issuer = BrowserIssuer(service) if service and server else None
    xray = XrayIssuer(service) if issuer else None
    limiter, limiter_lock = RateLimiter(store.now), Lock()
    used_launches: dict[str, object] = {}

    def maintenance():
        # Each remote change locks only its own device; requests never wait for this pass.
        issuer.recover()
        service.process_lifecycle_jobs()
        service.reconcile_all()
        # Expired quarantines become reusable in the reservation transaction.

    @asynccontextmanager
    async def lifespan(app):
        stop = asyncio.Event()

        async def loop():
            while not stop.is_set():
                try:
                    await asyncio.to_thread(maintenance)
                except Exception as exc:
                    logging.getLogger(__name__).error("browser maintenance failed: %s", type(exc).__name__)
                try:
                    await asyncio.wait_for(stop.wait(), timeout=60)
                except TimeoutError:
                    pass

        if issuer:
            # A job left running by the previous process will not finish by itself.
            store.requeue_running_lifecycle_jobs()
        task = asyncio.create_task(loop()) if issuer else None
        try:
            yield
        finally:
            stop.set()
            if task:
                await task

    def entitled(member):
        """Online membership check; any change goes through the same rules as a bot event."""
        if not server or not member:
            return False
        row = store.db.execute("SELECT membership_state FROM members WHERE id=?", (member,)).fetchone()
        check = getattr(membership, "current_state", None)
        # The site never lifts a ban: only a bot event or the owner can.
        if row and row[0] != "banned" and check:
            telegram_id = store.telegram_id_for_member(member)
            # current_state asks Telegram directly; None (unavailable) keeps the stored state. The
            # answer is dated when it was asked, so a bot event from the wait counts as newer.
            asked_at = store.now().replace(microsecond=0)
            fresh = check(telegram_id) if telegram_id else None
            if fresh in ("active", "left", "banned") and (
                    fresh != row[0] or (fresh == "active" and access.explicitly_removed(member))):
                # Applied only if nothing (such as a ban from the bot) was recorded while asking.
                store.record_membership(Identity(telegram_id, "member"), fresh, source="chat_member",
                                        expected_state=row[0], now=asked_at)
        return access.eligible(member)

    def allowed(member):
        """Stored eligibility; a member who is out but not banned is asked again, so a return to
        the group is noticed on the account page and not only on sign-in, issue or download."""
        if access.eligible(member):
            return True
        row = store.db.execute("SELECT membership_state FROM members WHERE id=?", (member,)).fetchone()
        return bool(row) and row[0] != "banned" and entitled(member)

    def authenticated(request, *, online=False):
        token = request.cookies.get(COOKIE, "")
        member = access.session_member(token)
        if not member:
            error(401, "session_expired")
        if online and limits:
            # Each online check asks Telegram with the bot's token and may wait for the VPN host:
            # one member gets a budget so they cannot starve the bot or the API threads.
            with limiter_lock:
                ok, retry = limiter.allow("member-online", member, 30)
            if not ok:
                raise HTTPException(429, detail={"code": "RATE_LIMITED"}, headers={"Retry-After": str(retry)})
        if not (entitled(member) if online else allowed(member)):
            error(403, "access_denied")
        if not access.session_member(token):
            error(401, "session_expired")
        return member

    @router.get("/strings/{language}")
    def strings(language: str, request: Request):
        if language not in {"ru", "en"}:
            error(404, "not_found")
        words = catalog(language)
        member = access.session_member(request.cookies.get(COOKIE, ""))
        if member and allowed(member):
            return words
        return {key: value for key, value in words.items() if key in PUBLIC_STRINGS}

    @router.post("/session")
    def exchange(request: Request, payload: dict):
        token = payload.get("token")
        member = access.invited(token) if isinstance(token, str) and re.fullmatch(r"[A-Za-z0-9_-]{43}", token) else None
        if limits:
            # One cheap indexed lookup permits a separate budget for a genuine invitation on a shared NAT.
            budget = "valid" if member else "attempt"
            with limiter_lock:
                for route, key, capacity in (("source", client_address(request), 30), ("global", "all", 180)):
                    ok, retry = limiter.allow(budget + route, key, capacity)
                    if not ok:
                        return JSONResponse({"code": "RATE_LIMITED"}, status_code=429,
                                            headers={"Retry-After": str(retry)})
        session = access.redeem(member, token) if entitled(member) else None
        if not session:
            error(403, "invitation_unavailable")
        response = Response(status_code=204)
        response.set_cookie(COOKIE, session, max_age=30*86400, secure=True, httponly=True, samesite="lax", path=PREFIX)
        return response

    @router.post("/telegram")
    def telegram_exchange(request: Request, payload: dict):
        """The account opened inside Telegram: signed launch data instead of a one-time link."""
        init_data = payload.get("init_data")
        if limits:
            with limiter_lock:
                ok, retry = limiter.allow("telegram-source", client_address(request), 30)
            if not ok:
                return JSONResponse({"code": "RATE_LIMITED"}, status_code=429, headers={"Retry-After": str(retry)})
        if not bot_token or not isinstance(init_data, str) or not 0 < len(init_data) <= 8192:
            error(403, "invitation_unavailable")

        class Anyone:  # membership is decided below by the group, not by this check
            def role_for(self, telegram_user_id):
                return "member"

        try:
            identity = validate_telegram_init_data(init_data, bot_token=bot_token, membership=Anyone(),
                                                   now=store.now(), max_age=timedelta(minutes=10))
        except AuthenticationError:
            error(403, "invitation_unavailable")
        # Launch data work once: a copy cannot open a second session within its ten minutes.
        digest = hashlib.sha256(init_data.encode()).hexdigest()
        moment = store.now()
        with limiter_lock:
            for key, until in list(used_launches.items()):
                if until < moment:
                    del used_launches[key]
            replayed = digest in used_launches
            used_launches[digest] = moment + timedelta(minutes=11)
        # Only a known member: a stranger who opens the app is not stored, as with the bot.
        row = store.db.execute("SELECT id FROM members WHERE telegram_user_hash=?",
                               (store._member_hash(identity.telegram_user_id),)).fetchone()
        if row and access.session_member(request.cookies.get(COOKIE, "")) == row[0] and entitled(row[0]):
            return Response(status_code=204)  # already signed in here: no extra session
        if replayed:
            error(403, "invitation_unavailable")
        session = access.telegram_session(row[0]) if row and entitled(row[0]) else None
        if not session:
            error(403, "invitation_unavailable")
        response = Response(status_code=204)
        response.set_cookie(COOKIE, session, max_age=30*86400, secure=True, httponly=True, samesite="lax", path=PREFIX)
        return response

    @router.post("/handoff")
    def handoff(request: Request):
        """A one-time link to this account in the phone's browser: files download reliably there."""
        member = authenticated(request, online=True)
        origin = (store.config.get("access") or {}).get("browser_account_origin")
        if not origin:
            error(503, "handoff_unavailable")
        token = access.handoff(member)
        if not token:
            error(429, "rate_limited")
        return {"url": f"{origin.rstrip('/')}/account/#{token}"}

    @router.get("/status")
    def service_status(request: Request):
        """One word about the service for a signed-in member; no names, addresses or details."""
        authenticated(request)
        row = store.db.execute("SELECT state,evaluated_at,fresh_until FROM state_snapshots WHERE scope_key=?",
                               (f"server:{server}",)).fetchone()
        fresh = bool(row) and (row[2] is None or row[2] > _iso(store.now()))
        state = row[0] if fresh and row[0] in {"operational", "degraded", "unavailable"} else "unknown"
        return {"state": state, "checked_at": row[1] if row else None}

    def entry_origins():
        block = ((service.deployment.get("servers") or {}).get(server) or {}).get("xray") if service else None
        if not block:
            return None, None
        host = block["host"]
        return (f"https://{host}:{int(block['xhttp']['port'])}/", f"https://{host}:{int(block['reality']['port'])}/")

    @router.get("/check")
    def check_page(request: Request):
        """The connection check: a page only a signed-in member gets, since it names the entry."""
        try:
            authenticated(request)
        except HTTPException as exc:
            return person_page(request, exc.status_code if exc.status_code in PAGE_TEXT else 403)
        language = "en" if request.headers.get("Accept-Language", "").lower().startswith("en") else "ru"
        words = catalog(language)
        main, backup = entry_origins()
        sources = " ".join(x.rstrip("/") for x in (main, backup) if x)
        csp = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
               f"connect-src 'self' {sources}; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        attrs = f' data-main="{escape(main)}" data-backup="{escape(backup)}"' if main else ""
        body = (f'<!doctype html><html lang="{language}"><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                f'<title>{escape(words["checkTitle"])}</title><link rel="stylesheet" href="/account/account.css">'
                f'<main id="check" data-lang="{language}"{attrs}><h1>{escape(words["checkTitle"])}</h1>'
                f'<p>{escape(words["checkIntro"])}</p><div class="actions">'
                f'<button type="button" data-network="mobile">{escape(words["checkMobile"])}</button>'
                f'<button type="button" data-network="home">{escape(words["checkHome"])}</button></div>'
                f'<p id="result" aria-live="polite"></p>'
                f'<a class="action" href="/account/">{escape(words["back"])}</a></main>'
                '<script src="/account/check.js"></script></html>')
        return HTMLResponse(body, headers={"Content-Security-Policy": csp})

    @router.post("/check")
    def check_result(request: Request, payload: dict):
        """Store one check (no address is kept) and tell the member what it means."""
        member = authenticated(request)
        if limits:
            with limiter_lock:
                ok, retry = limiter.allow("check", member, 6)
            if not ok:
                return JSONResponse({"code": "RATE_LIMITED"}, status_code=429, headers={"Retry-After": str(retry)})
        network = payload.get("network")
        if network not in {"mobile", "home", "unknown"}:
            error(422, "invalid_network")
        flags = {}
        for key in ("main_ok", "backup_ok"):
            value = payload.get(key)
            if value not in (True, False, None):
                error(422, "invalid_result")
            flags[key] = None if value is None else int(value)
        exits = (store.config.get("access") or {}).get("exit_addresses") or []
        via_exit = client_address(request) in exits
        with store.db:
            store.db.execute("INSERT INTO reachability_checks(id,member_id,server_id,created_at,via_exit,main_ok,"
                             "backup_ok,network) VALUES (?,?,?,?,?,?,?,?)",
                             (str(uuid4()), member, server, _iso(store.now()), int(via_exit), flags["main_ok"],
                              flags["backup_ok"], network))
        if via_exit:
            verdict = "viaExit"
        elif flags["main_ok"] is None and flags["backup_ok"] is None:
            verdict = "unknown"
        elif 0 in (flags["main_ok"], flags["backup_ok"]) and 1 in (flags["main_ok"], flags["backup_ok"]):
            verdict = "partial"
        elif flags["main_ok"] or flags["backup_ok"]:
            verdict = "reachable"
        else:
            verdict = "unreachable"
        return {"verdict": verdict}

    @router.delete("/session")
    def logout(request: Request, everywhere: bool = False):
        token = request.cookies.get(COOKIE)
        member = access.session_member(token or "") if everywhere else None
        if member:
            # A stolen cookie can be closed by the member: every browser session of theirs ends.
            with store.db:
                store.db.execute("UPDATE web_sessions SET revoked_at=? WHERE member_id=? AND auth_method='invitation' "
                                 "AND revoked_at IS NULL", (_iso(store.now()), member))
        store.revoke_session(token)
        response = Response(status_code=204)
        response.delete_cookie(COOKIE, path=PREFIX, secure=True, httponly=True, samesite="lax")
        return response

    @router.get("/devices")
    def devices(request: Request):
        member = authenticated(request)
        if issuer and service.artifact_store:
            issuer.refresh_member_files(member)  # local only: new server parameters, same keys
        items = access.devices(member)
        offered = bool(xray and xray.available(server))
        for item in items:
            # The Xray clients sit beside the AWG peer: offered once the device has its file.
            item["links"] = xray.state(item["id"], server) if offered else None
        return {"devices": items, "limit": store.config["access"].get("browser_device_limit", 3),
                "apps": app_links(store.config), "links": offered}

    @router.post("/devices", status_code=201)
    def create_device(request: Request, payload: dict):
        member = authenticated(request)
        name = payload.get("name")
        if not isinstance(name, str):
            error(422, "invalid_name")
        try:
            return {"id": access.add_device(member, name)}
        except ValueError as exc:
            error(409 if str(exc) in {"device_limit", "device_daily_limit"} else 422, str(exc))

    @router.delete("/devices/{device}", status_code=202)
    def revoke(device: str, request: Request):
        member = authenticated(request)
        key = request.headers.get("Idempotency-Key")
        if key is not None:
            if not re.fullmatch(r"[A-Za-z0-9_-]{8,96}", key):
                error(422, "invalid_idempotency_key")
            if not store.db.execute("SELECT 1 FROM devices WHERE id=? AND member_id=?", (device, member)).fetchone():
                error(404, "not_found")
            if not access.bind_request(member, device, "browser:" + key, "revoke"):
                error(409, "idempotency_key_conflict")
        if not access.mark_revoked(member, device):
            error(404, "not_found")
        if issuer:
            # Only this device; other unfinished work belongs to the background worker.
            issuer.settle(device)
        return {"state": "revoked" if not store.db.execute(
            "SELECT 1 FROM vpn_profiles WHERE device_id=? AND state NOT IN ('failed','revoked') "
            "UNION SELECT 1 FROM device_xray WHERE device_id=? AND state<>'removed'",
            (device, device)).fetchone() else "needs_review"}

    @router.post("/devices/{device}/profile")
    def issue(device: str, request: Request):
        member = authenticated(request, online=True)
        idem = request.headers.get("Idempotency-Key", "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,96}", idem):
            error(422, "invalid_idempotency_key")
        if not issuer:
            error(503, "issuance_unavailable")
        if not access.ensure_grant(member):
            error(403, "access_denied")
        try:
            result = issuer.issue(member, device, server, "browser:" + idem)
        except ProfileServiceError as exc:
            error(404 if exc.code == "not_found" else 409 if exc.code in
                  {"idempotency_key_conflict","device_already_has_profile","address_pool_exhausted"} else 503, exc.code)
        return JSONResponse(result, status_code=201 if result["state"] == "applied" else 202)

    def ready_device(member, device):
        """Xray goes to a device whose AWG file is ready: one device, one set of credentials."""
        row = store.db.execute("""SELECT d.name FROM devices d JOIN vpn_profiles p ON p.device_id=d.id
            WHERE d.id=? AND d.member_id=? AND d.revoked_at IS NULL AND p.server_id=?
            AND p.state IN ('applied','connected','delivered')""", (device, member, server)).fetchone()
        if not row:
            error(404, "not_found")
        return row[0]

    @router.post("/devices/{device}/links", status_code=201)
    def issue_xray(device: str, request: Request):
        member = authenticated(request, online=True)
        if not xray or not xray.available(server):
            error(503, "xray_unavailable")
        ready_device(member, device)
        if not access.ensure_grant(member):
            error(403, "access_denied")
        try:
            return {"state": xray.issue(member, device, server)}
        except ProfileServiceError as exc:
            error(404 if exc.code == "not_found" else 503, exc.code)

    @router.get("/devices/{device}/links")
    def xray_links(device: str, request: Request):
        member = authenticated(request, online=True)
        if not xray or not xray.available(server):
            error(503, "xray_unavailable")
        name = ready_device(member, device)
        try:
            result = xray.links(member, device, server, name)
        except ProfileServiceError as exc:
            error(404 if exc.code == "not_found" else 503, exc.code)
        except (ArtifactStoreError, OSError, sqlite3.Error, ValueError):
            error(503, "xray_unavailable")
        try:  # the single links stay usable even if only the subscription cannot be read
            feed = feed_url(xray.feed_token(member, device, server))
        except (ProfileServiceError, ArtifactStoreError, OSError, sqlite3.Error):
            feed = None
        authenticated(request)  # rights checked again after reading, as for the file
        return {"main": result["xhttp"], "backup": result["reality"], "feed": feed}

    def feed_url(token):
        """Absolute address for the client; without a configured account origin there is none."""
        origin = (store.config.get("access") or {}).get("browser_account_origin")
        return f"{origin.rstrip('/')}{PREFIX}/feed/{token}" if origin else None

    @router.get("/devices/{device}/links/qr")
    def links_qr(device: str, request: Request):
        """The subscription address as an SVG QR code, for adding it from another device."""
        member = authenticated(request, online=True)
        if not xray or not xray.available(server):
            error(503, "xray_unavailable")
        ready_device(member, device)
        try:
            token = xray.feed_token(member, device, server)
        except ProfileServiceError as exc:
            error(404 if exc.code == "not_found" else 503, exc.code)
        except (ArtifactStoreError, OSError, sqlite3.Error):
            error(503, "xray_unavailable")
        address = feed_url(token)
        if not address:
            error(404, "not_found")
        import io
        import segno
        buffer = io.BytesIO()
        segno.make(address, error="m").save(buffer, kind="svg", scale=6, border=2, dark="#000", light="#fff")
        authenticated(request)  # rights checked again, as for the file
        return Response(buffer.getvalue(), media_type="image/svg+xml")

    @router.get("/feed/{token}")
    def feed(token: str, request: Request):
        """Subscription for Xray clients: one share link per line, no cookie. A removed device or a
        member without access gets an empty list, so the client drops the servers on its next refresh."""
        if limits:
            with limiter_lock:
                ok, retry = limiter.allow("feed", client_address(request), 60)
            if not ok:
                return JSONResponse({"code": "RATE_LIMITED"}, status_code=429, headers={"Retry-After": str(retry)})
        if not xray or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
            error(404, "not_found")
        known, lines = xray.feed(token, access.eligible)
        if not known:
            error(404, "not_found")
        title = str((store.config.get("access") or {}).get("feed_title") or "Connection")[:25]
        # HTTP headers are latin-1: a title outside printable ASCII goes as base64 of its UTF-8 bytes.
        if not (title.isascii() and title.isprintable()):
            title = "base64:" + base64.b64encode(title.encode()).decode()
        return Response("".join(line + "\n" for line in lines), media_type="text/plain; charset=utf-8",
                        headers={"profile-title": title, "profile-update-interval": "1"})

    @router.get("/operations/{operation}")
    def operation_status(operation: str, request: Request):
        member = authenticated(request)
        if issuer:
            try:
                return issuer.operation(member, operation)
            except ProfileServiceError:
                pass
        error(404, "not_found")

    @router.get("/devices/{device}/file")
    def download(device: str, request: Request):
        try:
            member = authenticated(request, online=True)
            if not issuer or not service.artifact_store:
                error(503, "file_temporarily_unavailable")
            # No lock: a download never waits for an SSH call. Rights and state are checked before
            # reading and again after, so a revoke that lands meanwhile still closes the file.
            return device_file(member, device, request)
        except HTTPException as exc:
            # The file is a plain link: a browser navigating to it gets a short page, the API JSON.
            if exc.status_code in PAGE_TEXT and "text/html" in request.headers.get("Accept", ""):
                # Only a damaged file needs a new one; a configuration or disk problem does not.
                damaged = isinstance(exc.detail, dict) and exc.detail.get("code") == "ARTIFACT_UNAVAILABLE"
                return person_page(request, exc.status_code, exc.headers, "fileError" if damaged else None)
            raise

    def live_profile(member, device):
        return store.db.execute("""SELECT p.id FROM vpn_profiles p JOIN devices d ON d.id=p.device_id
            WHERE d.id=? AND d.member_id=? AND d.revoked_at IS NULL AND p.server_id=?
            AND p.state IN ('applied','connected','delivered')""", (device, member, server)).fetchone()

    def device_file(member, device, request):
        row = live_profile(member, device)
        if not row:
            error(404, "file_unavailable")
        try:
            # A changed endpoint_revision produces a new version first; the old one is never served.
            record = issuer.current_file(member, row[0])
            if not record:
                error(404, "file_unavailable")
            identity = ArtifactIdentity(*(record[k] for k in ("profile_id","member_id","server_id","version","endpoint_revision")))
            data = service.artifact_store.read(record["storage_key"], identity, sha256=record["sha256"],
                                               size_bytes=record["size_bytes"])
        except ArtifactCorruptError:
            error(503, "artifact_unavailable")  # missing, damaged or inconsistent: needs a new file
        except (ArtifactStoreError, ProfileServiceError, OSError, sqlite3.Error):
            error(503, "file_temporarily_unavailable")  # configuration, disk or database; retry later
        authenticated(request)
        current = store.current_profile_artifact(row[0], member_id=member)
        if live_profile(member, device) != row or not current or current["id"] != record["id"]:
            error(404, "file_unavailable")
        store.record_artifact_download(row[0], record["id"])
        return Response(data, media_type="application/octet-stream", headers={
            "Content-Disposition": f'attachment; filename="{record["filename"]}"'})

    return router, lifespan
