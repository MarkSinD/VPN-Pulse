"""The production API process: `vpn-pulse serve` (behind Caddy, next to `vpn-pulse run`).

Everything comes from `config.yaml`: the database (`storage.database`), the bot token file and
group for Telegram membership (`telegram`), names and languages. The Mini App is served from
`/app/` by the same process so the API and the page share one origin; there are no dev routes.
When the data directory carries a `demo-data` marker (written by `vpn-pulse demo seed`) the status
answers `mode: demo` and the Mini App shows its "Demo data" mark.
"""
from __future__ import annotations

import os
import json
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.responses import RedirectResponse
from vpnpulse.api import create_app
from vpnpulse.api.static import AppFiles
from vpnpulse.artifact_store import ArtifactStoreError, EncryptedArtifactStore
from vpnpulse.cli.common import CliError, contracts_dir, load_public_config, open_database, repo_root, resolve_db
from vpnpulse.storage import SqliteReadModel, SqliteStore
from vpnpulse.profile_service import ProfileService, SshProvisioner
from vpnpulse.profile_delivery import TelegramAccessRequestSender, TelegramProfileSender
from vpnpulse.telegram import NoMembership, TelegramMembership

DEMO_MARKER = "demo-data"


def demo_marker(db_path: Path) -> Path:
    return db_path.parent / DEMO_MARKER


def build_app(config_path: Path, *, now=None, opener=None) -> FastAPI:
    """`opener` replaces urllib for the Telegram membership check (tests)."""
    now = now or (lambda: datetime.now(UTC))
    config = load_public_config(config_path)
    db_path = resolve_db(None, config)
    connection = open_database(db_path, create=True)
    telegram = config.get("telegram") or {}
    token = ""
    membership = NoMembership()
    if telegram:
        token_file = Path(telegram["bot_token_file"])
        if not token_file.exists() or not token_file.read_text(encoding="utf-8").strip():
            raise CliError(f"telegram token file {token_file}: missing or empty (vpn-pulse doctor telegram)")
        token = token_file.read_text(encoding="utf-8").strip()
        admin_ids: set[int] = set()
        admin = str(telegram.get("admin_chat_id") or "")
        if admin.lstrip("-").isdigit() and int(admin) > 0:
            admin_ids.add(int(admin))
        membership = TelegramMembership(token, telegram["group_chat_id"], admin_ids, now=now, opener=opener)
    mode = "demo" if demo_marker(db_path).exists() else "live"
    read_model = SqliteReadModel(connection, config, now=now, mode=mode)
    identity_key = None
    if (config.get("access") or {}).get("member_registry_enabled") is True:
        identity_key_file = config_path.parent / "secrets" / "member-identity.key"
        if not identity_key_file.exists() or not identity_key_file.read_text(encoding="utf-8").strip():
            raise CliError(f"member identity key {identity_key_file}: missing or empty")
        identity_key = identity_key_file.read_text(encoding="utf-8").strip()
    store = SqliteStore(connection, analytics_schema=contracts_dir() / "analytics-events.schema.json",
                        config=config, pepper=token or "vpn-pulse", identity_key=identity_key, now=now)
    profile_service = None
    if (config.get("access") or {}).get("issuance_enabled") or (config.get("access") or {}).get("browser_server_id"):
        deployment_file = config_path.parent / "secrets" / "access-deployment.json"
        if not deployment_file.exists():
            raise CliError(f"access deployment {deployment_file}: missing")
        try:
            deployment = json.loads(deployment_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as error:
            raise CliError(f"access deployment {deployment_file}: invalid") from error
        artifact_store = None
        artifact_cfg = deployment.get("artifact_store") or {}
        if artifact_cfg.get("enabled") is True:
            try:
                root = Path(artifact_cfg["root"])
                key_file = Path(artifact_cfg["key_file"])
                artifact_store = EncryptedArtifactStore.from_key_file(root, key_file)
            except (KeyError, TypeError, ArtifactStoreError) as error:
                raise CliError("access artifact store: invalid or unavailable") from error
        profile_service = ProfileService(
            store, config, deployment, SshProvisioner(deployment), artifact_store=artifact_store)
    app_cfg = config.get("app") or {}
    access_request_notifier = None
    if token and telegram.get("admin_chat_id"):
        access_request_notifier = TelegramAccessRequestSender(
            token, telegram["admin_chat_id"], open_url=telegram.get("open_url"), opener=opener)
    app = create_app(
        bot_token=token,
        membership=membership,
        analytics_schema=contracts_dir() / "analytics-events.schema.json",
        read_model=read_model,
        store=store,
        config=config,
        contact_url=app_cfg.get("admin_contact_url"),
        default_language=app_cfg.get("default_language", "ru"),
        now=now,
        profile_service=profile_service,
        profile_sender=TelegramProfileSender(token, opener=opener) if token else None,
        access_request_notifier=access_request_notifier,
    )
    @app.get("/account/strings/{language}", include_in_schema=False)
    def account_strings(language: str):
        if language not in {"ru", "en"}:
            raise HTTPException(404)
        catalog = json.loads((repo_root() / "i18n" / f"{language}.json").read_text(encoding="utf-8"))
        return {key[8:]: value for key, value in catalog.items() if key.startswith("account.")}

    app.mount("/account", StaticFiles(directory=repo_root() / "web" / "account", html=True), name="account")
    static_dir = repo_root() / "docs" / "prototypes"
    if static_dir.exists():
        app.mount("/app", AppFiles(directory=str(static_dir), html=True, default_language=app_cfg.get("default_language", "ru")), name="app")

        @app.get("/", include_in_schema=False)
        def index():
            return RedirectResponse(url="/app/mvp.html")

    app.state.mode = mode
    return app


def app_from_environment() -> FastAPI:
    """Factory for `uvicorn vpnpulse.serve:app_from_environment --factory`."""
    config = os.environ.get("VPN_PULSE_CONFIG")
    if not config:
        raise CliError("VPN_PULSE_CONFIG is not set")
    return build_app(Path(config))
