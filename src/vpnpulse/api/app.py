"""HTTP layer of VPN Pulse (contracts/openapi.yaml).

Reads go through a ReadModel (SQLite in production, demo scenarios in the dev server); writes go
through SqliteStore. The app itself keeps no state between requests, so it can restart at any
moment and several workers can share one database file.
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import uuid4
import logging

import jsonschema
from fastapi import Cookie, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from vpnpulse.api import schemas
from vpnpulse.admin_directory import (
    ATTENTION_WEIGHT,
    DirectoryCursorError,
    member_directory,
    peer_directory,
)
from vpnpulse.admin_directory_repository import (
    AdminDirectoryRepository,
    MemberDirectoryQuery,
    PeerDirectoryQuery,
)
from vpnpulse.api.read_model import ReadModel, ReadModelUnavailable, StatusOnlyReadModel, pick_language
from vpnpulse.api.security import RateLimiter, client_address
from vpnpulse.auth import AuthenticationError, MembershipChecker, validate_telegram_init_data
from vpnpulse.artifact_store import ArtifactIdentity, ArtifactStoreError
from vpnpulse.owner_bundle import OwnerBundleError
from vpnpulse.profile_service import ProfileService, ProfileServiceError
from vpnpulse.storage.database import apply_migrations, connect
from vpnpulse.storage.store import SqliteStore, sync_servers

# The version the API reports is the contract it implements; a test keeps the two equal.
API_VERSION = "2.4.0"
log = logging.getLogger(__name__)


def _validate_multi(value: str | None, allowed: set[str], code: str) -> None:
    if value is None:
        return
    selected = {part for part in value.split(",") if part}
    if not selected or not selected.issubset(allowed):
        raise HTTPException(status_code=400, detail={"code": code})


def _directory_cursor_problem(error: DirectoryCursorError, prefix: str) -> HTTPException:
    if error.code == "stale":
        return HTTPException(status_code=409,
                             detail={"code": "DIRECTORY_SNAPSHOT_CHANGED", "restart_required": True})
    suffix = {"invalid": "INVALID", "query_mismatch": "QUERY_MISMATCH"}.get(error.code, "INVALID")
    return HTTPException(status_code=400, detail={"code": f"{prefix}_CURSOR_{suffix}"})


class SessionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    init_data: str = Field(min_length=1, max_length=8192)


class AnalyticsBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    events: list[dict] = Field(min_length=1, max_length=50)


class EnrollmentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["pc", "android", "abroad", "watchdog"]
    capabilities: list[Literal["report_pc", "report_mobile", "report_abroad", "read_watchdog"]] = Field(min_length=1)


class ProbeEnrollInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(min_length=1, max_length=128)
    agent_version: str = Field(max_length=64)
    schema_version: Literal[1] = 1


class ReportNetwork(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["home", "cellular", "abroad", "unknown"]
    ip_family: Literal["ipv4", "ipv6", "dual", "unknown"]
    route_verified: bool


class ReportResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,63}$")
    check: Literal["control_internet", "handshake", "https", "dns", "tcp"]
    result: Literal["success", "failure", "not_run"]
    duration_ms: int | None = Field(ge=0, le=120000)
    not_run_reason: Literal["no_network", "no_cellular", "route_unverified", "stopped", "unsupported"] | None = None
    error_code: str | None = Field(default=None, max_length=80)


class ProbeReportInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    report_id: str = Field(pattern=r"^[0-9a-fA-F-]{36}$")
    schema_version: Literal[1] = 1
    agent_version: str = Field(max_length=64)
    observed_at: datetime
    network: ReportNetwork
    results: list[ReportResult] = Field(min_length=1, max_length=20)


class AdminNoteInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    server_id: str | None = None
    text: str = Field(min_length=1, max_length=500)
    expires_at: datetime | None = None

    @field_validator("text")
    @classmethod
    def safe_text(cls, value: str) -> str:
        if any(ord(char) < 32 and char not in "\n\t" for char in value):
            raise ValueError("control characters are not allowed")
        return value


class GrantInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    server_id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,63}$")
    reason: str = Field(min_length=1, max_length=240)
    valid_until: datetime | None = None


class GrantStateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    state: Literal["active", "suspended", "revoked"]


class PeerAssignmentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    member_id: str = Field(min_length=1, max_length=128)
    role: Literal["primary", "reserve", "legacy"] = "legacy"


class ProfileIssueInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    public_key: str = Field(pattern=r"^[A-Za-z0-9+/]{42}[AEIMQUYcgkosw048]=$")


class ProfileSendInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    config: str = Field(min_length=100, max_length=32768)

    @field_validator("config")
    @classmethod
    def valid_config(cls, value: str) -> str:
        required = ("[Interface]", "PrivateKey = ", "Address = ", "[Peer]", "PublicKey = ", "PresharedKey = ")
        if any(marker not in value for marker in required) or "\x00" in value:
            raise ValueError("invalid VPN profile")
        return value


class ProfileBatchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    server_id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,63}$")
    roster_snapshot_id: str = Field(min_length=36, max_length=36)


def _migrations_dir() -> Path:
    for parent in Path(__file__).resolve().parents:
        candidate = parent / "migrations"
        if (candidate / "0001_initial.sql").exists():
            return candidate
    raise FileNotFoundError("migrations/ not found; pass a store to create_app")


def create_app(
    *,
    bot_token: str,
    membership: MembershipChecker,
    analytics_schema: Path,
    status_provider: Callable[[str], dict] | None = None,
    read_model: ReadModel | None = None,
    store: SqliteStore | None = None,
    config: dict | None = None,
    contact_url: str | None = None,
    default_language: str = "ru",
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    limits: bool = True,
    profile_service: ProfileService | None = None,
    profile_sender: Callable[[int, str, str], object] | None = None,
    access_request_notifier: Callable[[dict, dict], bool] | None = None,
) -> FastAPI:
    """Build the API. Reads: `read_model` (or the legacy status-only `status_provider`); writes: `store`.

    Without a store an in-memory SQLite database is created — the same code path as production,
    just not persistent. Real deployments pass a store over the shared database file.
    """
    if read_model is None:
        if status_provider is None:
            raise ValueError("create_app needs read_model or status_provider")
        read_model = StatusOnlyReadModel(status_provider, contact_url)
    if store is None:
        connection = connect(":memory:")
        apply_migrations(connection, _migrations_dir())
        store = SqliteStore(connection, analytics_schema=analytics_schema, config=config, pepper=bot_token, now=now)
    if config and config.get("servers"):
        sync_servers(store.db, config, now())  # rows that notes, reports and observations reference
    directory = AdminDirectoryRepository(store.db, cursor_secret=store.pepper or bot_token, now=now)
    directory_engine = ((config or {}).get("access") or {}).get("admin_directory_engine", "sql_v2")
    from vpnpulse.api.browser import HEADERS, PREFIX, browser_routes
    browser, lifespan = browser_routes(store, membership, profile_service, limits, bot_token=bot_token)
    # No interactive documentation on the public origin; contracts/openapi.yaml is the contract.
    app = FastAPI(title="VPN Pulse API", version=API_VERSION, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.include_router(browser)
    limiter = RateLimiter(now)
    # sessions: members behind one carrier NAT open the app together during an outage — 60, not 20
    limited = {"/api/v1/sessions": 60, "/api/v1/probe/enroll": 20,
               "/api/v1/probe/reports": 120, "/api/v1/analytics/events:batch": 60}

    actions = {
        "SESSION_EXPIRED": ("reopen_app", True),
        "MEMBERSHIP_REQUIRED": ("contact_owner", False),
        "ACTIVE_GRANT_REQUIRED": ("request_access", False),
        "TELEGRAM_BOT_START_REQUIRED": ("open_bot", False),
        "TELEGRAM_DELIVERY_FAILED": ("retry", True),
        "TELEGRAM_DELIVERY_UNAVAILABLE": ("retry_later", True),
        "ADDRESS_POOL_EXHAUSTED": ("choose_another_server", False),
        "POOL_UNAVAILABLE": ("choose_another_server", False),
        "PROFILE_ALREADY_DELIVERED": ("check_import", False),
        "PROFILE_DELIVERY_IN_PROGRESS": ("retry_later", True),
        "PROFILE_REGEN_REQUIRED": ("regenerate", False),
        "PROVISIONER_RESULT_UNKNOWN": ("contact_owner", False),
        "ISSUANCE_UNAVAILABLE": ("retry_later", True),
        "SERVER_DISABLED": ("choose_another_server", False),
        "SERVER_MAINTENANCE": ("choose_another_server", False),
        "SERVER_ISSUANCE_DISABLED": ("choose_another_server", False),
        "DIRECTORY_SNAPSHOT_CHANGED": ("retry", True),
    }

    def raw_problem(request: Request, status: int, code: str, headers: dict | None = None):
        action, retryable = actions.get(code, ("contact_owner" if status >= 500 else "retry", status >= 500))
        return JSONResponse(status_code=status, media_type="application/problem+json", headers=headers,
                            content={"type": f"/problems/{code.lower()}", "title": code.replace("_", " ").title(),
                                     "status": status, "code": code,
                                     "action": action, "retryable": retryable,
                                     "trace_id": request.headers.get("x-request-id") or uuid4().hex})

    @app.middleware("http")
    async def request_guards(request: Request, call_next):
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            origin = request.headers.get("origin")
            expected = f"{request.url.scheme}://{request.headers.get('host')}"
            if origin and origin.rstrip("/") != expected.rstrip("/"):
                return raw_problem(request, 403, "ORIGIN_REJECTED")
            length = request.headers.get("content-length")
            if length and length.isdigit() and int(length) > 65_536:
                return raw_problem(request, 413, "BODY_TOO_LARGE")
            body = await request.body()
            if len(body) > 65_536:
                return raw_problem(request, 413, "BODY_TOO_LARGE")
            async def receive():
                return {"type": "http.request", "body": body, "more_body": False}
            request._receive = receive
        limit = limited.get(request.url.path) if limits and request.method == "POST" else None
        if limits and request.method == "POST" and request.url.path.startswith("/api/v1/access/servers/") and request.url.path.endswith("/profiles"):
            limit = 5
        if limits and request.method == "POST" and request.url.path.startswith("/api/v1/access/profiles/"):
            limit = (10 if request.url.path.endswith(("/send", "/download-confirmation"))
                     else 5 if request.url.path.endswith("/recover") else limit)
        if limits and request.method == "DELETE" and request.url.path.startswith("/api/v1/access/profiles/"):
            limit = 10
        if limit:
            # Telegram clients often share one carrier-NAT address. Profile operations are limited
            # per authenticated session so one member cannot throttle the whole group.
            identity = client_address(request)
            if request.url.path.startswith("/api/v1/access/") and request.cookies.get("vpnpulse_session"):
                identity = "session:" + request.cookies["vpnpulse_session"]
            allowed, retry = limiter.allow(request.url.path, identity, limit)
            if not allowed:
                return raw_problem(request, 429, "RATE_LIMITED", {"Retry-After": str(retry)})
        return await call_next(request)

    @app.middleware("http")
    async def browser_guards(request: Request, call_next):
        if not request.url.path.startswith((PREFIX + "/", "/account/")):
            return await call_next(request)
        origin = request.headers.get("origin")
        expected = f"{request.url.scheme}://{request.headers.get('host')}"
        if request.method not in {"GET", "HEAD", "OPTIONS"} and origin != expected:
            response = raw_problem(request, 403, "ORIGIN_REJECTED")
        else:
            response = await call_next(request)
        # A page that names its own extra sources (the connection check) keeps its stricter-or-equal CSP.
        response.headers.update({key: value for key, value in HEADERS.items()
                                 if not (key == "Content-Security-Policy" and key in response.headers)})
        return response

    @app.exception_handler(ReadModelUnavailable)
    async def read_model_unavailable(request: Request, error: ReadModelUnavailable):
        return await problem_details(request, HTTPException(status_code=503, detail={"code": error.code}))

    @app.exception_handler(HTTPException)
    async def problem_details(request: Request, error: HTTPException):
        detail = error.detail if isinstance(error.detail, dict) else {}
        code = str(detail.get("code", "HTTP_ERROR"))
        trace_id = request.headers.get("x-request-id") or uuid4().hex
        action, retryable = actions.get(code, ("contact_owner" if error.status_code >= 500 else "retry",
                                                error.status_code >= 500))
        return JSONResponse(
            status_code=error.status_code,
            media_type="application/problem+json",
            content={
                "type": f"/problems/{code.lower()}",
                "title": code.replace("_", " ").title(),
                "status": error.status_code,
                "code": code,
                "action": action,
                "retryable": retryable,
                "trace_id": trace_id,
                **({"restart_required": True} if detail.get("restart_required") else {}),
            },
        )

    def require_session(token: str | None, role: str | None = None):
        session = store.get_session(token, now())
        if session is None:
            raise HTTPException(status_code=401, detail={"code": "SESSION_EXPIRED"})
        if role and session.identity.role != role:
            raise HTTPException(status_code=403, detail={"code": "ROLE_REQUIRED"})
        return session

    def require_current_membership(member_id: str) -> None:
        telegram_id = store.telegram_id_for_member(member_id)
        if telegram_id is None or membership.role_for(telegram_id) not in {"member", "admin"}:
            raise HTTPException(status_code=403, detail={"code": "MEMBERSHIP_REQUIRED"})

    def lang_of(request: Request) -> str:
        return pick_language(request.headers.get("accept-language"), default_language)

    def trace_of(request: Request) -> str:
        return request.headers.get("x-request-id") or uuid4().hex

    def require_probe(authorization: str | None):
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail={"code": "PROBE_TOKEN_REQUIRED"})
        probe = store.probe_by_token(authorization.removeprefix("Bearer "))
        if probe is None:
            raise HTTPException(status_code=401, detail={"code": "PROBE_TOKEN_INVALID"})
        return probe

    def public_probe(probe: dict) -> dict:
        return {key: value for key, value in probe.items() if not key.startswith("_")}

    # ---------- health ----------
    @app.get("/api/v1/health/live")
    def live():
        return {"alive": True}

    @app.get("/api/v1/health/ready", response_model=schemas.Readiness)
    def ready():
        return read_model.readiness()

    # ---------- sessions ----------
    @app.post("/api/v1/sessions", status_code=204)
    def create_session(payload: SessionInput, response: Response):
        try:
            identity = validate_telegram_init_data(payload.init_data, bot_token=bot_token, membership=membership, now=now())
        except AuthenticationError as error:
            status = 403 if str(error) == "MEMBERSHIP_REQUIRED" else 401
            raise HTTPException(status_code=status, detail={"code": str(error)}) from error
        session = store.create_session(identity, now())
        response.set_cookie("vpnpulse_session", session.token, httponly=True, secure=True, samesite="lax", max_age=1800, path="/api/v1")

    @app.get("/api/v1/sessions/current", response_model=schemas.SessionInfo)
    def current_session(vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session)
        return {"role": session.identity.role, "member_id": session.identity.member_id,
                "expires_at": session.expires_at.isoformat()}

    @app.delete("/api/v1/sessions/current", status_code=204)
    def delete_session(vpnpulse_session: str | None = Cookie(default=None)):
        store.revoke_session(vpnpulse_session, now())

    # ---------- member access ----------
    @app.post("/api/v1/access/requests", response_model=schemas.AccessRequest, status_code=202)
    def request_access(vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session)
        if not session.identity.member_id:
            raise HTTPException(status_code=409, detail={"code": "MEMBER_REGISTRY_REQUIRED"})
        existing = store.pending_access_request(session.identity.member_id)
        result = store.request_access(session.identity.member_id, now())
        if existing is None and access_request_notifier is not None:
            member = store.member_label(session.identity.member_id) or {}
            try:
                access_request_notifier(member, result)
            except Exception as error:
                # The request is durable; an owner notification must never turn a successful write into 500.
                log.warning("access request notification failed: %s", type(error).__name__)
        return result

    @app.get("/api/v1/access", response_model=schemas.MemberAccess)
    def my_access(vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session)
        if not session.identity.member_id:
            raise HTTPException(status_code=409, detail={"code": "MEMBER_REGISTRY_REQUIRED"})
        return {"grants": store.member_access(session.identity.member_id, now()),
                "request": store.pending_access_request(session.identity.member_id),
                "bot_contact": store.bot_contact(session.identity.member_id)}

    @app.get("/api/v1/access/servers", response_model=schemas.AccessServers)
    def access_servers(request: Request, vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session)
        lang = lang_of(request)
        eligible = []
        priorities: dict[str, tuple[int, int]] = {}
        for order, server in enumerate((config or {}).get("servers", [])):
            access_cfg = server.get("access") or {}
            if server.get("enabled", True) is False:
                availability = "disabled"
            elif server.get("ru_connectivity") == "unavailable":
                availability = "disabled"
            elif access_cfg.get("maintenance") is True:
                availability = "maintenance"
            elif (server["id"] == (config or {}).get("access", {}).get("browser_server_id")
                  or access_cfg.get("issuance_enabled") is not True
                  or access_cfg.get("issuance_admin_only") is True and session.identity.role != "admin"
                  or profile_service is None):
                availability = "disabled"
            else:
                pool = profile_service.pool_status(server["id"])
                availability = "exhausted" if pool["exhausted"] else "low" if pool["low"] else "available"
            raw_name = server.get("public_name") or server.get("name") or server["id"]
            name = (raw_name.get(lang) or raw_name.get("ru") or next(iter(raw_name.values()), server["id"])) \
                if isinstance(raw_name, dict) else str(raw_name)
            raw_purpose = server.get("purpose")
            purpose = ((raw_purpose.get(lang) or raw_purpose.get("ru") or next(iter(raw_purpose.values()), None))
                       if isinstance(raw_purpose, dict) else raw_purpose)
            ru_state = server.get("ru_connectivity", "unknown")
            ru_checked_at = server.get("ru_connectivity_checked_at")
            if ru_state == "unavailable":
                try:
                    checked = datetime.fromisoformat(str(ru_checked_at).replace("Z", "+00:00"))
                    if checked.tzinfo is None or now() - checked > timedelta(days=7) or checked > now():
                        ru_state = "stale"
                except (TypeError, ValueError):
                    ru_state = "stale"
            item = {"id": server["id"], "name": name, "country_code": server.get("country_code") or "ZZ",
                    "purpose": str(purpose) if purpose else None,
                    "recommended": False, "availability": availability,
                    "ru_connectivity": ru_state, "ru_connectivity_checked_at": ru_checked_at,
                    "profile_mode": access_cfg.get("profile_mode", "one_time")}
            eligible.append(item)
            # Lower values are more preferable (the same rule is used by the status recommender).
            priorities[item["id"]] = (int(server.get("recommended_priority", 100)), order)
        recommendable = [item for item in eligible if item["availability"] in {"available", "low"}]
        recommended = min(
            recommendable,
            key=lambda item: (item["availability"] != "available", *priorities[item["id"]]),
            default=None,
        )
        if recommended:
            recommended["recommended"] = True
        return {"items": eligible}

    def check_delivery_channel(member_id: str) -> dict:
        current = store.bot_contact(member_id)
        telegram_id = store.telegram_id_for_member(member_id)
        checker = getattr(profile_sender, "check", None) if profile_sender is not None else None
        if telegram_id is None or checker is None:
            if current["state"] == "ready":
                return current  # compatibility for an injected sender without a preflight method
            raise HTTPException(status_code=409, detail={"code": "TELEGRAM_BOT_START_REQUIRED"})
        try:
            result = checker(telegram_id)
        except Exception as error:
            log.warning("telegram delivery preflight failed: %s", type(error).__name__)
            raise HTTPException(status_code=503, detail={"code": "TELEGRAM_DELIVERY_UNAVAILABLE"}) from error
        if isinstance(result, dict) and result.get("ok") is True:
            store.set_bot_contact_state(member_id, "ready", source="write_access", now=now())
            return store.bot_contact(member_id)
        code = result.get("safe_code") if isinstance(result, dict) else "TELEGRAM_DELIVERY_UNAVAILABLE"
        if code == "TELEGRAM_BOT_START_REQUIRED":
            store.set_bot_contact_state(member_id, "blocked", source="delivery_failure", now=now())
        status = 409 if code == "TELEGRAM_BOT_START_REQUIRED" else 503
        raise HTTPException(status_code=status, detail={"code": code})

    @app.post("/api/v1/access/delivery-channel:check", response_model=schemas.BotContact)
    def delivery_channel_check(vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session)
        if not session.identity.member_id:
            raise HTTPException(status_code=409, detail={"code": "MEMBER_REGISTRY_REQUIRED"})
        return check_delivery_channel(session.identity.member_id)

    @app.post("/api/v1/access/servers/{server_id}/profiles", response_model=schemas.ProfileIssueResponse,
              status_code=201)
    def issue_profile(server_id: str, payload: ProfileIssueInput, response: Response,
                      idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
                      vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        if not session.identity.member_id:
            raise HTTPException(status_code=409, detail={"code": "MEMBER_REGISTRY_REQUIRED"})
        if profile_service is None:
            raise HTTPException(status_code=503, detail={"code": "ISSUANCE_UNAVAILABLE"})
        server = next((item for item in (config or {}).get("servers", []) if item.get("id") == server_id), None)
        if (server is not None and (server.get("access") or {}).get("issuance_admin_only") is True
                and session.identity.role != "admin"):
            raise HTTPException(status_code=403, detail={"code": "SERVER_ISSUANCE_DISABLED"})
        if server is not None and server.get("ru_connectivity") == "unavailable":
            raise HTTPException(status_code=403, detail={"code": "SERVER_ISSUANCE_DISABLED"})
        if server_id == (config or {}).get("access", {}).get("browser_server_id"):
            raise HTTPException(status_code=409, detail={"code": "USE_BROWSER_ACCOUNT"})
        if profile_service.is_preprovisioned_reality(server_id):
            raise HTTPException(status_code=409, detail={"code": "PROFILE_ALREADY_PREPARED_OR_PENDING"})
        if not idempotency_key or len(idempotency_key) > 128:
            raise HTTPException(status_code=400, detail={"code": "IDEMPOTENCY_KEY_REQUIRED"})
        check_delivery_channel(session.identity.member_id)
        try:
            return profile_service.issue(member_id=session.identity.member_id, server_id=server_id,
                                         public_key=payload.public_key, idempotency_key=idempotency_key)
        except ProfileServiceError as error:
            status = (404 if error.code == "server_not_found" else 409 if error.code in {
                "active_grant_required", "profile_already_exists", "address_pool_exhausted"
            } else 503)
            raise HTTPException(status_code=status, detail={"code": error.code.upper()}) from error

    @app.get("/api/v1/access/profiles", response_model=schemas.ProfileList)
    def my_profiles(vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session)
        if not session.identity.member_id:
            raise HTTPException(status_code=409, detail={"code": "MEMBER_REGISTRY_REQUIRED"})
        return {"items": store.member_profiles(session.identity.member_id)}

    @app.post("/api/v1/access/profiles/{profile_id}/send", status_code=204)
    def send_profile(profile_id: str, payload: ProfileSendInput | None = None,
                     vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session)
        member_id = session.identity.member_id
        if not member_id:
            raise HTTPException(status_code=409, detail={"code": "MEMBER_REGISTRY_REQUIRED"})
        profile = next((item for item in store.member_profiles(member_id) if item["id"] == profile_id), None)
        if profile is None or profile["state"] in {"revoked", "failed"}:
            raise HTTPException(status_code=404, detail={"code": "PROFILE_NOT_FOUND"})
        reality = profile.get("profile_kind") == "reality"
        if reality:
            require_current_membership(member_id)
            if profile_service is None or profile_service.artifact_store is None:
                raise HTTPException(status_code=503, detail={"code": "PROFILE_ARTIFACT_UNAVAILABLE"})
            artifact = store.current_profile_artifact(profile_id, member_id=member_id)
            if artifact is None:
                raise HTTPException(status_code=409, detail={"code": "PROFILE_ARTIFACT_NOT_READY"})
            try:
                content = profile_service.artifact_store.read(
                    artifact["storage_key"],
                    ArtifactIdentity(profile_id, member_id, profile["server_id"], artifact["version"],
                                     artifact["endpoint_revision"]),
                    sha256=artifact["sha256"], size_bytes=artifact["size_bytes"],
                )
            except ArtifactStoreError as error:
                log.error("profile artifact unavailable: %s", type(error).__name__)
                raise HTTPException(status_code=503, detail={"code": "PROFILE_ARTIFACT_UNAVAILABLE"}) from error
            filename = artifact["filename"]
        else:
            if payload is None:
                raise HTTPException(status_code=422, detail={"code": "PROFILE_CONFIG_REQUIRED"})
            content = payload.config
            filename = f"vpn-{profile['server_id']}.conf"
        telegram_id = store.telegram_id_for_member(member_id)
        if profile_sender is None or telegram_id is None:
            raise HTTPException(status_code=503, detail={"code": "TELEGRAM_DELIVERY_UNAVAILABLE"})
        try:
            attempt = store.start_profile_delivery(profile_id, now=now(), allow_repeat=reality)
        except ValueError as error:
            message = str(error)
            code = ("PROFILE_ALREADY_DELIVERED" if "already delivered" in message else
                    "PROFILE_DELIVERY_IN_PROGRESS" if "delivery in progress" in message else
                    "PROFILE_NOT_FOUND")
            raise HTTPException(status_code=409 if code != "PROFILE_NOT_FOUND" else 404,
                                detail={"code": code}) from error
        try:
            delivery = profile_sender(telegram_id, filename, content)
        except Exception as error:
            store.finish_profile_delivery(attempt["id"], succeeded=False,
                                          safe_code="TELEGRAM_DELIVERY_FAILED", now=now())
            log.warning("telegram profile delivery failed: %s", type(error).__name__)
            raise HTTPException(status_code=502, detail={"code": "TELEGRAM_DELIVERY_FAILED"}) from error
        succeeded = delivery is True or (isinstance(delivery, dict) and delivery.get("ok") is True)
        if not succeeded:
            code = (delivery.get("safe_code") if isinstance(delivery, dict) else delivery) \
                if delivery is not False else "TELEGRAM_DELIVERY_FAILED"
            code = code if isinstance(code, str) else "TELEGRAM_DELIVERY_FAILED"
            store.finish_profile_delivery(attempt["id"], succeeded=False, safe_code=code, now=now())
            raise HTTPException(status_code=409 if code == "TELEGRAM_BOT_START_REQUIRED" else 502,
                                detail={"code": code})
        message_id = delivery.get("message_id") if isinstance(delivery, dict) else None
        store.finish_profile_delivery(attempt["id"], succeeded=True, telegram_message_id=message_id, now=now())
        return Response(status_code=204, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})

    @app.get("/api/v1/access/profiles/{profile_id}/file")
    def download_profile_file(profile_id: str, vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session)
        member_id = session.identity.member_id
        if not member_id:
            raise HTTPException(status_code=409, detail={"code": "MEMBER_REGISTRY_REQUIRED"})
        require_current_membership(member_id)
        profile = next((item for item in store.member_profiles(member_id) if item["id"] == profile_id), None)
        if not profile or profile.get("profile_kind") != "reality" or profile["state"] in {"revoked", "failed"}:
            raise HTTPException(status_code=404, detail={"code": "PROFILE_NOT_FOUND"})
        artifact = store.current_profile_artifact(profile_id, member_id=member_id)
        if artifact is None or profile_service is None or profile_service.artifact_store is None:
            raise HTTPException(status_code=409, detail={"code": "PROFILE_ARTIFACT_NOT_READY"})
        try:
            content = profile_service.artifact_store.read(
                artifact["storage_key"],
                ArtifactIdentity(profile_id, member_id, profile["server_id"], artifact["version"],
                                 artifact["endpoint_revision"]),
                sha256=artifact["sha256"], size_bytes=artifact["size_bytes"],
            )
        except ArtifactStoreError as error:
            log.error("profile artifact unavailable: %s", type(error).__name__)
            raise HTTPException(status_code=503, detail={"code": "PROFILE_ARTIFACT_UNAVAILABLE"}) from error
        return Response(content=content, media_type=artifact["media_type"], headers={
            "Cache-Control": "no-store, max-age=0", "Pragma": "no-cache",
            "Content-Disposition": f'attachment; filename="{artifact["filename"]}"',
            "X-Content-Type-Options": "nosniff",
        })

    @app.post("/api/v1/access/profiles/{profile_id}/recover", response_model=schemas.ProfileRevokeResponse)
    def recover_profile(profile_id: str,
                        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
                        vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session)
        if not session.identity.member_id:
            raise HTTPException(status_code=409, detail={"code": "MEMBER_REGISTRY_REQUIRED"})
        if profile_service is None:
            raise HTTPException(status_code=503, detail={"code": "ISSUANCE_UNAVAILABLE"})
        if not idempotency_key or len(idempotency_key) > 128:
            raise HTTPException(status_code=400, detail={"code": "IDEMPOTENCY_KEY_REQUIRED"})
        try:
            return profile_service.revoke(member_id=session.identity.member_id, profile_id=profile_id,
                                          idempotency_key=idempotency_key)
        except ProfileServiceError as error:
            status = (404 if error.code == "profile_not_found" else
                      409 if error.code == "reality_revoke_disabled" else 503)
            raise HTTPException(status_code=status, detail={"code": error.code.upper()}) from error

    @app.post("/api/v1/access/profiles/{profile_id}/download-confirmation", status_code=204)
    def confirm_profile_download(profile_id: str,
                                 vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session)
        if not session.identity.member_id:
            raise HTTPException(status_code=409, detail={"code": "MEMBER_REGISTRY_REQUIRED"})
        if not store.confirm_profile_download(session.identity.member_id, profile_id, now=now()):
            raise HTTPException(status_code=404, detail={"code": "PROFILE_NOT_FOUND"})
        return Response(status_code=204, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})

    @app.delete("/api/v1/access/profiles/{profile_id}", response_model=schemas.ProfileRevokeResponse)
    def revoke_profile(profile_id: str,
                       idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
                       vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session)
        if not session.identity.member_id:
            raise HTTPException(status_code=409, detail={"code": "MEMBER_REGISTRY_REQUIRED"})
        if profile_service is None:
            raise HTTPException(status_code=503, detail={"code": "ISSUANCE_UNAVAILABLE"})
        if not idempotency_key or len(idempotency_key) > 128:
            raise HTTPException(status_code=400, detail={"code": "IDEMPOTENCY_KEY_REQUIRED"})
        try:
            return profile_service.revoke(member_id=session.identity.member_id, profile_id=profile_id,
                                          idempotency_key=idempotency_key)
        except ProfileServiceError as error:
            status = (404 if error.code == "profile_not_found" else
                      409 if error.code == "reality_revoke_disabled" else 503)
            raise HTTPException(status_code=status, detail={"code": error.code.upper()}) from error

    @app.get("/api/v1/admin/dashboard/summary", response_model=schemas.AdminDashboardSummary)
    def admin_dashboard_summary(vpnpulse_session: str | None = Cookie(default=None)):
        require_session(vpnpulse_session, "admin")
        return store.admin_dashboard_summary(now=now())

    @app.post("/api/v1/admin/rosters/preview", status_code=201)
    def preview_roster(vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session, "admin")
        actor = session.identity.member_id or "admin-session"
        result = store.create_roster_preview(actor=actor, now=now())
        store.audit(actor=actor, role="admin", action="roster.preview",
                    target_type="roster", target_id=result["id"], details={
                        "known_active": result["known_active"], "unknown": result["unknown"],
                        "left": result["left"], "banned": result["banned"]}, now=now())
        return result

    @app.post("/api/v1/admin/rosters/{snapshot_id}/confirm")
    def confirm_roster(snapshot_id: str, vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session, "admin")
        actor = session.identity.member_id or "admin-session"
        try:
            result = store.confirm_roster(snapshot_id, now=now())
        except ValueError as error:
            raise HTTPException(status_code=404, detail={"code": "ROSTER_NOT_FOUND"}) from error
        store.audit(actor=actor, role="admin", action="roster.confirm",
                    target_type="roster", target_id=snapshot_id,
                    details={"included": result["included"]}, now=now())
        return result

    @app.post("/api/v1/admin/profile-batches", status_code=201)
    def create_profile_batch(payload: ProfileBatchInput,
                             vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session, "admin")
        actor = session.identity.member_id or "admin-session"
        if (config or {}).get("access", {}).get("preprovisioned_profiles_enabled") is not True:
            raise HTTPException(status_code=503, detail={"code": "PREPROVISIONING_DISABLED"})
        if profile_service is None or not profile_service.is_preprovisioned_reality(payload.server_id):
            raise HTTPException(status_code=404, detail={"code": "REALITY_SERVER_NOT_FOUND"})
        server = (profile_service.deployment.get("servers") or {}).get(payload.server_id) or {}
        try:
            result = store.create_profile_batch(
                payload.server_id, payload.roster_snapshot_id, str(server.get("endpoint_revision") or ""),
                actor=actor, now=now())
        except ValueError as error:
            raise HTTPException(status_code=409, detail={"code": "CONFIRMED_ROSTER_REQUIRED"}) from error
        return result

    @app.get("/api/v1/admin/profile-batches/{batch_id}")
    def profile_batch_status(batch_id: str, vpnpulse_session: str | None = Cookie(default=None)):
        require_session(vpnpulse_session, "admin")
        result = store.batch_status(batch_id)
        if not result:
            raise HTTPException(status_code=404, detail={"code": "BATCH_NOT_FOUND"})
        return result

    @app.post("/api/v1/admin/profile-batches/{batch_id}/run")
    def run_profile_batch(batch_id: str, vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session, "admin")
        actor = session.identity.member_id or "admin-session"
        if profile_service is None or not profile_service.preprovisioning_enabled():
            raise HTTPException(status_code=503, detail={"code": "PREPROVISIONING_DISABLED"})
        try:
            result = profile_service.run_reality_batch(batch_id, actor=actor)
        except ProfileServiceError as error:
            raise HTTPException(status_code=404, detail={"code": error.code.upper()}) from error
        store.audit(actor=actor, role="admin", action="profile_batch.run",
                    target_type="profile_batch", target_id=batch_id,
                    details={"processed": result.get("processed", 0), "counts": result.get("counts", {})},
                    now=now())
        return result

    @app.post("/api/v1/admin/profile-batches/{batch_id}/owner-bundle", status_code=201)
    def create_owner_bundle(batch_id: str, response: Response,
                            vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session, "admin")
        actor = session.identity.member_id or "admin-session"
        response.headers["Cache-Control"] = "no-store, max-age=0"
        response.headers["Pragma"] = "no-cache"
        if profile_service is None or not profile_service.preprovisioning_enabled():
            raise HTTPException(status_code=503, detail={"code": "PREPROVISIONING_DISABLED"})
        try:
            result = profile_service.create_owner_bundle(
                batch_id, actor=actor)
        except ProfileServiceError as error:
            raise HTTPException(status_code=409, detail={"code": error.code.upper()}) from error
        store.audit(actor=actor, role="admin", action="owner_bundle.create",
                    target_type="owner_bundle", target_id=result["id"],
                    details={"files": result["files"]}, now=now())
        return result

    @app.post("/api/v1/admin/servers/{server_id}/profile-artifacts:refresh")
    def refresh_profile_artifacts(server_id: str,
                                  vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session, "admin")
        actor = session.identity.member_id or "admin-session"
        if profile_service is None or not profile_service.preprovisioning_enabled():
            raise HTTPException(status_code=503, detail={"code": "PREPROVISIONING_DISABLED"})
        try:
            result = profile_service.refresh_reality_artifacts(server_id)
        except ProfileServiceError as error:
            raise HTTPException(status_code=409, detail={"code": error.code.upper()}) from error
        store.audit(actor=actor, role="admin", action="profile_artifacts.refresh",
                    target_type="server", target_id=server_id,
                    details={key: result[key] for key in ("endpoint_revision", "updated", "skipped", "failed")},
                    now=now())
        return result

    @app.get("/api/v1/admin/owner-bundles/{bundle_id}")
    def owner_bundle_status(bundle_id: str, vpnpulse_session: str | None = Cookie(default=None)):
        require_session(vpnpulse_session, "admin")
        result = store.owner_bundle(bundle_id, now=now())
        if not result:
            raise HTTPException(status_code=404, detail={"code": "OWNER_BUNDLE_NOT_FOUND"})
        return {key: value for key, value in result.items() if key != "storage_key"}

    @app.get("/api/v1/admin/owner-bundles/{bundle_id}/file")
    def download_owner_bundle(bundle_id: str, vpnpulse_session: str | None = Cookie(default=None)):
        require_session(vpnpulse_session, "admin")
        record = store.owner_bundle(bundle_id, now=now())
        if not record or record["state"] != "ready" or profile_service is None \
                or profile_service.owner_bundle_store is None:
            raise HTTPException(status_code=404, detail={"code": "OWNER_BUNDLE_NOT_FOUND"})
        try:
            content = profile_service.owner_bundle_store.read_encrypted(record["storage_key"])
        except OwnerBundleError as error:
            raise HTTPException(status_code=503, detail={"code": "OWNER_BUNDLE_UNAVAILABLE"}) from error
        return Response(content=content, media_type="application/octet-stream", headers={
            "Cache-Control": "no-store, max-age=0", "Pragma": "no-cache",
            "Content-Disposition": f'attachment; filename="vpn-pulse-{bundle_id}.vpnbundle"',
            "X-Content-Type-Options": "nosniff",
        })

    @app.delete("/api/v1/admin/owner-bundles/{bundle_id}", status_code=204)
    def delete_owner_bundle(bundle_id: str, vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session, "admin")
        actor = session.identity.member_id or "admin-session"
        storage_key = store.delete_owner_bundle(bundle_id, now=now())
        if storage_key is None:
            raise HTTPException(status_code=404, detail={"code": "OWNER_BUNDLE_NOT_FOUND"})
        if profile_service and profile_service.owner_bundle_store:
            profile_service.owner_bundle_store.delete(storage_key)
        store.audit(actor=actor, role="admin", action="owner_bundle.delete",
                    target_type="owner_bundle", target_id=bundle_id, now=now())
        return Response(status_code=204)

    @app.get("/api/v1/admin/members", response_model=schemas.AdminMembers)
    def admin_members(q: str | None = None, preset: str = "all", membership_state: str | None = None,
                      state: str | None = None, attention: str | None = None, key_count: str | None = None,
                      server_id: str | None = None, bot_state: str | None = None,
                      activity: str | None = None, source: str | None = None, traffic: str | None = None,
                      grant_state: str | None = None, sort: str = "attention", direction: str | None = None,
                      cursor: str | None = None, limit: int = 25,
                      vpnpulse_session: str | None = Cookie(default=None)):
        require_session(vpnpulse_session, "admin")
        membership_state = membership_state or state  # v2.1 compatibility alias
        if ((q is not None and len(q) > 160) or (cursor is not None and len(cursor) > 1024)
                or not 1 <= limit <= 100):
            raise HTTPException(status_code=400, detail={"code": "MEMBER_QUERY_INVALID"})
        if preset not in {"all", "attention", "no_keys", "inactive", "left"} or sort not in {
            "attention", "last_activity", "traffic", "key_count", "name", "first_seen"
        } or direction not in {None, "asc", "desc"}:
            raise HTTPException(status_code=400, detail={"code": "MEMBER_QUERY_INVALID"})
        _validate_multi(membership_state, {"active", "left", "banned", "unknown"}, "MEMBER_QUERY_INVALID")
        _validate_multi(attention, set(ATTENTION_WEIGHT), "MEMBER_QUERY_INVALID")
        _validate_multi(key_count, {"none", "1", "2_3", "4_plus"}, "MEMBER_QUERY_INVALID")
        _validate_multi(bot_state, {"ready", "blocked", "unknown"}, "MEMBER_QUERY_INVALID")
        _validate_multi(activity, {"24h", "7d", "30d", "inactive", "never"}, "MEMBER_QUERY_INVALID")
        _validate_multi(source, {"managed", "legacy"}, "MEMBER_QUERY_INVALID")
        _validate_multi(traffic, {"collecting", "partial", "zero", "lt_1gb", "1_10gb", "gt_10gb"}, "MEMBER_QUERY_INVALID")
        _validate_multi(grant_state, {"active", "suspended", "revoked", "none"}, "MEMBER_QUERY_INVALID")
        params = {key: value for key, value in {
            "q": q, "preset": preset, "membership_state": membership_state, "attention": attention,
            "key_count": key_count, "server_id": server_id, "bot_state": bot_state, "activity": activity,
            "source": source, "traffic": traffic, "grant_state": grant_state, "sort": sort,
            "direction": direction,
        }.items() if value is not None}
        query = MemberDirectoryQuery(**params)
        try:
            if directory_engine == "python_v1":
                peers = store.list_peer_inventory(limit=100000, now=now())["items"]
                page = member_directory(store.list_members(), peers, now=now(), params=params, limit=limit, cursor=cursor)
            else:
                page = directory.members(params=query, limit=limit, cursor=cursor)
                if directory_engine == "shadow" and cursor is None:
                    legacy_peers = store.list_peer_inventory(limit=100000, now=now())["items"]
                    legacy = member_directory(store.list_members(), legacy_peers, now=now(), params=params, limit=limit, cursor=None)
                    if [item["id"] for item in legacy["items"]] != [item["id"] for item in page["items"]]:
                        log.warning("admin_directory_shadow_mismatch entity=member sql_total=%s legacy_total=%s",
                                    page["total"], legacy["total"])
        except DirectoryCursorError as error:
            raise _directory_cursor_problem(error, "MEMBER") from error
        return {"coverage": store.member_coverage(), **page}

    @app.get("/api/v1/admin/members/{member_id}", response_model=schemas.AdminMemberDetail)
    def admin_member_detail(member_id: str, vpnpulse_session: str | None = Cookie(default=None)):
        require_session(vpnpulse_session, "admin")
        member = directory.member(member_id)
        if member is None:
            raise HTTPException(status_code=404, detail={"code": "MEMBER_NOT_FOUND"})
        peers = directory.peers(params={"owner_id": member_id, "preset": "all", "sort": "server",
                                            "direction": "asc"}, limit=1000, cursor=None)["items"]
        return {"member": member, "peers": peers, "usage": directory.member_usage(member_id, days=30)}

    @app.get("/api/v1/admin/members/{member_id}/usage", response_model=schemas.MemberUsage)
    def admin_member_usage(member_id: str, range: str = "30d",
                           vpnpulse_session: str | None = Cookie(default=None)):
        require_session(vpnpulse_session, "admin")
        days = {"24h": 1, "7d": 7, "30d": 30}.get(range)
        if days is None:
            raise HTTPException(status_code=400, detail={"code": "USAGE_RANGE_INVALID"})
        if store.member_label(member_id) is None:
            raise HTTPException(status_code=404, detail={"code": "MEMBER_NOT_FOUND"})
        return directory.member_usage(member_id, days=days)

    @app.get("/api/v1/admin/peers", response_model=schemas.PeerPage)
    def admin_peers(q: str | None = None, preset: str = "all", state: str | None = None,
                    server_id: str | None = None, assignment: str | None = None, owner_id: str | None = None,
                    activity: str | None = None, source: str | None = None, role: str | None = None,
                    method: str | None = None, traffic: str | None = None, conflict: str | None = None,
                    sort: str = "attention", direction: str | None = None,
                    cursor: str | None = None, limit: int = 25,
                    vpnpulse_session: str | None = Cookie(default=None)):
        require_session(vpnpulse_session, "admin")
        if ((q is not None and len(q) > 160) or (cursor is not None and len(cursor) > 1024)
                or not 1 <= limit <= 100):
            raise HTTPException(status_code=400, detail={"code": "PEER_QUERY_INVALID"})
        if preset not in {"all", "active_unlinked", "unlinked", "never", "problems"} or sort not in {
            "attention", "last_handshake", "traffic", "owner", "server", "label", "first_seen", "address"
        } or direction not in {None, "asc", "desc"}:
            raise HTTPException(status_code=400, detail={"code": "PEER_QUERY_INVALID"})
        _validate_multi(state, {"present", "missing", "revoked"}, "PEER_QUERY_INVALID")
        _validate_multi(assignment, {"linked", "unlinked"}, "PEER_QUERY_INVALID")
        _validate_multi(activity, {"24h", "7d", "30d", "inactive", "never"}, "PEER_QUERY_INVALID")
        _validate_multi(source, {"managed", "legacy"}, "PEER_QUERY_INVALID")
        _validate_multi(role, {"primary", "reserve", "legacy"}, "PEER_QUERY_INVALID")
        _validate_multi(method, {"managed", "manual", "imported"}, "PEER_QUERY_INVALID")
        _validate_multi(traffic, {"collecting", "partial", "zero", "lt_1gb", "1_10gb", "gt_10gb"}, "PEER_QUERY_INVALID")
        _validate_multi(conflict, {"same_server", "duplicate_address"}, "PEER_QUERY_INVALID")
        params = {key: value for key, value in {
            "q": q, "preset": preset, "state": state, "server_id": server_id, "assignment": assignment,
            "owner_id": owner_id, "activity": activity, "source": source, "role": role, "method": method,
            "traffic": traffic, "conflict": conflict, "sort": sort, "direction": direction,
        }.items() if value is not None}
        query = PeerDirectoryQuery(**params)
        try:
            if directory_engine == "python_v1":
                peers = store.list_peer_inventory(limit=100000, now=now())["items"]
                return peer_directory(peers, now=now(), params=params, limit=limit, cursor=cursor)
            page = directory.peers(params=query, limit=limit, cursor=cursor)
            if directory_engine == "shadow" and cursor is None:
                legacy_peers = store.list_peer_inventory(limit=100000, now=now())["items"]
                legacy = peer_directory(legacy_peers, now=now(), params=params, limit=limit, cursor=None)
                if [item["id"] for item in legacy["items"]] != [item["id"] for item in page["items"]]:
                    log.warning("admin_directory_shadow_mismatch entity=peer sql_total=%s legacy_total=%s",
                                page["total"], legacy["total"])
            return page
        except DirectoryCursorError as error:
            raise _directory_cursor_problem(error, "PEER") from error

    @app.get("/api/v1/admin/peers/{peer_id}", response_model=schemas.PeerDetail)
    def admin_peer_detail(peer_id: str, vpnpulse_session: str | None = Cookie(default=None)):
        require_session(vpnpulse_session, "admin")
        peer = directory.peer(peer_id)
        if peer is None:
            raise HTTPException(status_code=404, detail={"code": "PEER_NOT_FOUND"})
        return peer

    @app.post("/api/v1/admin/peers/{peer_id}/assignment", response_model=schemas.PeerAssignment, status_code=201)
    def admin_assign_peer(peer_id: str, payload: PeerAssignmentInput, request: Request,
                          vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session, "admin")
        try:
            result = store.assign_peer(peer_id, payload.member_id, actor=session.token, role=payload.role, now=now())
        except LookupError as error:
            raise HTTPException(status_code=404, detail={"code": "PEER_OR_MEMBER_NOT_FOUND"}) from error
        except ValueError as error:
            raise HTTPException(status_code=409, detail={"code": "PEER_ALREADY_ASSIGNED"}) from error
        store.audit(actor=session.token, role="admin", action="peer.assign", target_type="peer",
                    target_id=peer_id, details={"member_id": payload.member_id, "role": payload.role},
                    trace_id=trace_of(request), now=now())
        return result

    @app.delete("/api/v1/admin/peers/{peer_id}/assignment", status_code=204)
    def admin_unassign_peer(peer_id: str, request: Request,
                            vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session, "admin")
        try:
            changed = store.unassign_peer(peer_id, now=now())
        except ValueError as error:
            raise HTTPException(status_code=409, detail={"code": "MANAGED_ASSIGNMENT_IMMUTABLE"}) from error
        if not changed:
            raise HTTPException(status_code=404, detail={"code": "PEER_ASSIGNMENT_NOT_FOUND"})
        store.audit(actor=session.token, role="admin", action="peer.unassign", target_type="peer",
                    target_id=peer_id, details={}, trace_id=trace_of(request), now=now())
        return Response(status_code=204)

    @app.post("/api/v1/admin/members/{member_id}/grants", response_model=schemas.AccessGrant, status_code=201)
    def admin_grant(member_id: str, payload: GrantInput, request: Request,
                    vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session, "admin")
        if (config or {}).get("access", {}).get("grants_enabled") is not True:
            raise HTTPException(status_code=503, detail={"code": "GRANTS_DISABLED"})
        if not any(item.get("id") == payload.server_id for item in (config or {}).get("servers", [])):
            raise HTTPException(status_code=404, detail={"code": "SERVER_NOT_FOUND"})
        try:
            grant = store.grant_access(member_id, payload.server_id, actor=session.token,
                                       reason=payload.reason, valid_until=payload.valid_until, now=now())
        except ValueError as error:
            raise HTTPException(status_code=422, detail={"code": "GRANT_INVALID"}) from error
        store.audit(actor=session.token, role="admin", action="access.grant", target_type="member",
                    target_id=member_id, details={"server_id": payload.server_id}, trace_id=trace_of(request), now=now())
        return {**grant, "server_id": payload.server_id, "reason": payload.reason}

    @app.delete("/api/v1/admin/access-requests/{request_id}", status_code=204)
    def admin_deny_access_request(request_id: str, request: Request,
                                  vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session, "admin")
        if not store.deny_access_request(request_id, actor=session.token, now=now()):
            raise HTTPException(status_code=404, detail={"code": "ACCESS_REQUEST_NOT_FOUND"})
        store.audit(actor=session.token, role="admin", action="access.request.deny",
                    target_type="access_request", target_id=request_id, details={},
                    trace_id=trace_of(request), now=now())
        return Response(status_code=204)

    @app.patch("/api/v1/admin/grants/{grant_id}", status_code=204)
    def admin_grant_state(grant_id: str, payload: GrantStateInput, request: Request,
                          vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session, "admin")
        context = store.grant_context(grant_id)
        if context is None:
            raise HTTPException(status_code=404, detail={"code": "GRANT_NOT_FOUND"})
        if payload.state in {"suspended", "revoked"}:
            live_profiles = [p for p in store.member_profiles(context["member_id"])
                             if p["server_id"] == context["server_id"] and p["state"] not in {"revoked", "failed"}]
            if live_profiles and profile_service is None:
                raise HTTPException(status_code=503, detail={"code": "ISSUANCE_UNAVAILABLE"})
            for profile in live_profiles:
                try:
                    profile_service.revoke(member_id=context["member_id"], profile_id=profile["id"],
                                           idempotency_key=f"grant:{grant_id}:{payload.state}:{profile['id']}")
                except ProfileServiceError as error:
                    raise HTTPException(status_code=503, detail={"code": error.code.upper()}) from error
        if not store.set_grant_state(grant_id, payload.state, now=now()):
            raise HTTPException(status_code=404, detail={"code": "GRANT_NOT_FOUND"})
        store.audit(actor=session.token, role="admin", action=f"access.grant.{payload.state}",
                    target_type="grant", target_id=grant_id, trace_id=trace_of(request), now=now())

    @app.get("/api/v1/admin/access/reconciliation/{server_id}", response_model=schemas.ReconciliationResult)
    def reconcile_access(server_id: str, request: Request,
                         vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session, "admin")
        if profile_service is None:
            raise HTTPException(status_code=503, detail={"code": "ISSUANCE_UNAVAILABLE"})
        try:
            result = profile_service.reconcile(server_id=server_id)
        except Exception as error:
            raise HTTPException(status_code=503, detail={"code": "RECONCILIATION_UNAVAILABLE"}) from error
        store.audit(actor=session.token, role="admin", action="access.reconcile", target_type="server",
                    target_id=server_id, details={"ok": result["ok"], "missing": len(result["missing_managed"])},
                    trace_id=trace_of(request), now=now())
        return result

    # ---------- member reads ----------
    @app.get("/api/v1/status", response_model=schemas.StatusResponse)
    def status(request: Request, vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session)
        return read_model.status(session.identity.role, lang_of(request))

    @app.get("/api/v1/servers/{server_id}", response_model=schemas.ServerDetail)
    def server(server_id: str, request: Request, vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session)
        detail = read_model.server(server_id, session.identity.role, lang_of(request))
        if detail is None:
            raise HTTPException(status_code=404, detail={"code": "SERVER_NOT_FOUND"})
        return detail

    @app.get("/api/v1/servers/{server_id}/metrics", response_model=schemas.MetricsResponse)
    def server_metrics(server_id: str, period: str = "24h", vpnpulse_session: str | None = Cookie(default=None)):
        require_session(vpnpulse_session)
        if period not in {"24h", "7d"}:
            raise HTTPException(status_code=400, detail={"code": "PERIOD_INVALID"})
        payload = read_model.metrics(server_id, period)
        if payload is None:
            raise HTTPException(status_code=404, detail={"code": "SERVER_NOT_FOUND"})
        return payload

    @app.get("/api/v1/events", response_model=schemas.EventPage)
    def events(request: Request, filter: str = "all", cursor: str | None = None, limit: int = 50, vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session)
        if filter not in {"all", "problems", "notes"} or not 1 <= limit <= 100:
            raise HTTPException(status_code=400, detail={"code": "EVENT_QUERY_INVALID"})
        return read_model.events(filter, cursor, limit, session.identity.role, lang_of(request))

    @app.get("/api/v1/help", response_model=schemas.HelpResponse)
    def help_content(request: Request, vpnpulse_session: str | None = Cookie(default=None)):
        require_session(vpnpulse_session)
        return read_model.help(lang_of(request))

    # ---------- admin ----------
    @app.get("/api/v1/admin/servers/{server_id}", response_model=schemas.AdminServerDetail)
    def admin_server(server_id: str, request: Request, vpnpulse_session: str | None = Cookie(default=None)):
        require_session(vpnpulse_session, "admin")
        detail = read_model.admin_server(server_id, lang_of(request))
        if detail is None:
            raise HTTPException(status_code=404, detail={"code": "SERVER_NOT_FOUND"})
        return detail

    @app.get("/api/v1/admin/probes", response_model=list[schemas.ProbeSummary])
    def admin_probes(vpnpulse_session: str | None = Cookie(default=None)):
        require_session(vpnpulse_session, "admin")
        # probes known to the read model first (demo scenarios), then the ones enrolled through the API
        listed = list(read_model.admin_probes())
        seen = {probe["id"] for probe in listed}
        for probe in store.list_probes():
            if probe["id"] not in seen:
                listed.append(probe)
        return listed

    @app.get("/api/v1/admin/overview", response_model=schemas.AdminOverview)
    def admin_overview(request: Request, vpnpulse_session: str | None = Cookie(default=None)):
        require_session(vpnpulse_session, "admin")
        lang = lang_of(request)
        result = read_model.admin_overview(lang)
        if profile_service is not None:
            items = list(result.get("attention_items") or [])
            for server in (config or {}).get("servers", []):
                if not (server.get("access") or {}).get("issuance_enabled"):
                    continue
                pool = profile_service.pool_status(server["id"])
                if not (pool["exhausted"] or pool["low"]):
                    continue
                exhausted = pool["exhausted"]
                message = (("Пул адресов исчерпан" if exhausted else f"В пуле осталось адресов: {pool['free']}")
                           if lang == "ru" else
                           ("Address pool is exhausted" if exhausted else f"Address pool remaining: {pool['free']}"))
                items.append({"severity": "high" if exhausted else "medium",
                              "code": "ADDRESS_POOL_EXHAUSTED" if exhausted else "ADDRESS_POOL_LOW",
                              "message": message, "server_id": server["id"]})
            order = {"high": 0, "medium": 1, "low": 2}
            items.sort(key=lambda item: order.get(item.get("severity"), 3))
            result = {**result, "attention_items": items[:100]}
        return result

    @app.post("/api/v1/admin/probe-enrollments", status_code=201)
    def create_enrollment(payload: EnrollmentInput, request: Request, vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session, "admin")
        code, expires_at = store.create_enrollment(payload.kind, list(payload.capabilities), session.token, now())
        store.audit(actor=session.token, role="admin", action="probe.enroll_code", target_type="probe", target_id=payload.kind, trace_id=trace_of(request), now=now())
        return {"code": code, "expires_at": expires_at}

    @app.post("/api/v1/admin/probes/{probe_id}/revoke", status_code=204)
    def revoke_probe(probe_id: str, request: Request, vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session, "admin")
        revoked = store.revoke_probe(probe_id, now())
        if not revoked:
            fallback = getattr(read_model, "revoke_probe", None)
            revoked = bool(fallback and fallback(probe_id))
        if not revoked:
            raise HTTPException(status_code=404, detail={"code": "PROBE_NOT_FOUND"})
        store.audit(actor=session.token, role="admin", action="probe.revoke", target_type="probe", target_id=probe_id, trace_id=trace_of(request), now=now())

    @app.put("/api/v1/admin/note", response_model=schemas.AdminNote)
    def put_note(payload: AdminNoteInput, request: Request, vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session, "admin")
        if payload.server_id and not any(s["id"] == payload.server_id for s in (config or {}).get("servers", [])):
            raise HTTPException(status_code=404, detail={"code": "SERVER_NOT_FOUND"})
        note = store.put_note(payload.text, payload.expires_at, payload.server_id, "admin", now())
        store.audit(actor=session.token, role="admin", action="note.put", target_type="note", target_id=note["id"], details={"length": len(payload.text)}, trace_id=trace_of(request), now=now())
        return note

    @app.delete("/api/v1/admin/note", status_code=204)
    def delete_note(request: Request, vpnpulse_session: str | None = Cookie(default=None)):
        session = require_session(vpnpulse_session, "admin")
        store.delete_note(now())
        store.audit(actor=session.token, role="admin", action="note.delete", target_type="note", target_id="active", trace_id=trace_of(request), now=now())

    # ---------- probes ----------
    @app.post("/api/v1/probe/enroll", status_code=201)
    def enroll_probe(payload: ProbeEnrollInput):
        enrollment = store.consume_enrollment(payload.code, now())
        if enrollment is None:
            raise HTTPException(status_code=401, detail={"code": "ENROLLMENT_INVALID"})
        if enrollment["kind"] == "abroad" and not enrollment.get("via_server_id"):
            raise HTTPException(status_code=400, detail={"code": "ABROAD_VIA_REQUIRED"})
        token, probe = store.register_probe(enrollment["kind"], enrollment["capabilities"], payload.agent_version, now(), enrollment.get("via_server_id"))
        return {"token": token, "probe": public_probe(probe), "config": store.probe_config(probe["kind"], probe.get("via_server_id"))}

    @app.get("/api/v1/probe/config", response_model=schemas.ProbeConfig)
    def probe_config(authorization: str | None = Header(default=None)):
        probe = require_probe(authorization)
        return store.probe_config(probe["kind"], probe.get("via_server_id"))

    @app.post("/api/v1/probe/reports", status_code=202)
    def probe_report(payload: ProbeReportInput, authorization: str | None = Header(default=None)):
        probe = require_probe(authorization)
        try:
            duplicate, _written = store.accept_report(probe, payload.model_dump(mode="json"), now())
        except ValueError as error:
            raise HTTPException(status_code=409, detail={"code": "REPORT_ID_CONFLICT"}) from error
        return {"report_id": payload.report_id, "accepted": True, "duplicate": duplicate}

    # ---------- analytics ----------
    @app.post("/api/v1/analytics/events:batch", status_code=202)
    def analytics_batch(payload: AnalyticsBatch, vpnpulse_session: str | None = Cookie(default=None)):
        require_session(vpnpulse_session)
        try:
            accepted = store.analytics.accept_batch(payload.events, now())
        except jsonschema.ValidationError as error:
            raise HTTPException(status_code=400, detail={"code": "ANALYTICS_EVENT_INVALID"}) from error
        return {"accepted": accepted}

    app.state.store = store
    app.state.read_model = read_model
    app.state.rate_limiter = limiter
    return app
