"""`vpn-pulse bot` — the bot's listener (systemd unit `vpn-pulse-bot`).

/start answers with a one-time account link for members (`access.browser_account_origin`), with the
Mini App button (`app.public_url`), or — with the member registry and neither — with a neutral text
while joins and leaves are recorded. Without the `telegram` block it explains and exits 0, so an
installation without Telegram has nothing to restart in a loop.
"""
from __future__ import annotations

import argparse
import logging
import signal
import json
import time
from datetime import UTC, datetime
from pathlib import Path

from vpnpulse.cli.common import CliError, Output, config_path_of, load_public_config, secret_file_status
from vpnpulse.observability import configure_logging


def add_parser(commands, parents) -> None:
    p = commands.add_parser("bot", parents=parents, help="listen to Telegram: /start, joins and leaves (long polling)")
    p.add_argument("--once", action="store_true", help="one poll, then exit (tests, cron)")
    p.add_argument("--quiet", action="store_true", help="no JSON log lines on stderr")
    p.set_defaults(handler=command_bot)


def command_bot(args: argparse.Namespace, out: Output) -> int:
    from vpnpulse.artifact_store import EncryptedArtifactStore
    from vpnpulse.bot import TelegramBot
    from vpnpulse.auth import Identity
    from vpnpulse.cli.common import contracts_dir, open_database, resolve_db
    from vpnpulse.profile_service import ProfileService, SshProvisioner
    from vpnpulse.storage import SqliteStore

    if not args.quiet:
        configure_logging(logging.INFO)
    config_path = config_path_of(args)
    if config_path is None:
        raise CliError("vpn-pulse bot: --config PATH is required (or VPN_PULSE_CONFIG)")
    config = load_public_config(config_path)
    telegram = config.get("telegram") or {}
    app_url = (config.get("app") or {}).get("public_url")
    if not telegram:
        out.error("vpn-pulse bot: Telegram is not configured (telegram block in config.yaml) — nothing to listen to")
        return 0
    access_cfg = config.get("access") or {}
    from vpnpulse.bot_invite import account_origin
    origin = account_origin(access_cfg.get("browser_account_origin"))
    self_service = bool(origin and access_cfg.get("browser_server_id") and access_cfg.get("member_registry_enabled") is True)
    if origin and not self_service:
        out.error("vpn-pulse bot: access.browser_account_origin needs browser_server_id and member_registry_enabled; "
                  "/start sends no account links")
    # With the member registry and neither address the bot only records joins and leaves and answers
    # /start with the neutral text (before the account opens).
    if not app_url and not self_service and access_cfg.get("member_registry_enabled") is not True:
        raise CliError("vpn-pulse bot: set app.public_url (Mini App button), or enable the member registry "
                       "(with access.browser_account_origin for account links)")
    token_file = Path(telegram["bot_token_file"])
    status = secret_file_status(token_file)
    if status != "ok":
        raise CliError(f"telegram token file {token_file}: {status} (vpn-pulse doctor telegram)")
    token = token_file.read_text(encoding="utf-8").strip()
    out.secret(token)
    membership_handler = contact_handler = maintenance = start_handler = undelivered_handler = None
    if (config.get("access") or {}).get("member_registry_enabled") is True:
        identity_key_file = config_path.parent / "secrets" / "member-identity.key"
        if not identity_key_file.exists():
            raise CliError(f"member identity key {identity_key_file}: missing")
        db = open_database(resolve_db(None, config), create=True)
        store = SqliteStore(db, analytics_schema=contracts_dir() / "analytics-events.schema.json", config=config,
                            pepper=token, identity_key=identity_key_file.read_text(encoding="utf-8").strip())
        group_id = str(telegram["group_chat_id"])

        def membership_handler(update: dict) -> None:
            event = update["chat_member"]
            if str((event.get("chat") or {}).get("id")) != group_id:
                return
            member = event.get("new_chat_member") or {}
            user = member.get("user") or {}
            status = member.get("status")
            state = "active" if status in {"member", "administrator", "creator"} or (status == "restricted" and member.get("is_member")) else "banned" if status == "kicked" else "left" if status in {"left", "restricted"} else "unknown"
            display_name = " ".join(str(user.get(k, "")).strip() for k in ("first_name", "last_name")).strip() or None
            observed_at = datetime.fromtimestamp(int(event.get("date", 0)), UTC) if event.get("date") else None
            member_id = store.record_membership(Identity(int(user["id"]), "member", display_name=display_name,
                                                         username=user.get("username")), state, source="chat_member",
                                                external_event_id=f"telegram:{update['update_id']}", now=observed_at)
            if state == "active":
                store.grant_membership_access(member_id, now=observed_at)

        if self_service:
            from vpnpulse.bot_invite import BotInvitations
            from vpnpulse.telegram import TelegramMembership
            invitations = BotInvitations(store, TelegramMembership(token, group_id), access_cfg["browser_server_id"], origin)

            def start_handler(message: dict) -> str | None:
                user = message.get("from") or {}
                if not isinstance(user.get("id"), int) or user.get("is_bot"):
                    return None
                display_name = " ".join(str(user.get(k, "")).strip() for k in ("first_name", "last_name")).strip() or None
                return invitations.link_for(Identity(int(user["id"]), "member", display_name=display_name,
                                                     username=user.get("username")))
            undelivered_handler = invitations.undelivered
        elif not app_url:
            def start_handler(message: dict) -> str | None:
                return None

        def contact_handler(message: dict) -> None:
            user = message.get("from") or message.get("chat") or {}
            if not isinstance(user.get("id"), int):
                return
            display_name = " ".join(str(user.get(k, "")).strip() for k in ("first_name", "last_name")).strip() or None
            store.record_bot_contact(
                Identity(int(user["id"]), "member", display_name=display_name, username=user.get("username")),
                state="ready", source="write_access" if message.get("write_access_allowed") else "bot_start",
            )

        if (config.get("access") or {}).get("issuance_enabled") is True:
            deployment_file = config_path.parent / "secrets" / "access-deployment.json"
            if not deployment_file.exists():
                raise CliError(f"access deployment {deployment_file}: missing")
            deployment = json.loads(deployment_file.read_text(encoding="utf-8"))
            artifact_store = None
            artifact_cfg = deployment.get("artifact_store") or {}
            if artifact_cfg.get("enabled") is True:
                artifact_store = EncryptedArtifactStore.from_key_file(
                    Path(artifact_cfg["root"]), Path(artifact_cfg["key_file"]))
            service = ProfileService(store, config, deployment, SshProvisioner(deployment),
                                     artifact_store=artifact_store)
            last_maintenance = 0.0
            if not args.once and not config["access"].get("browser_server_id"):
                # The service bot owns lifecycle jobs; one left running by its previous run is
                # stale. A manual --once run must not take over the jobs of the running service.
                store.requeue_running_lifecycle_jobs()
            def maintenance() -> None:
                nonlocal last_maintenance
                current = time.monotonic()
                if current - last_maintenance < 300:
                    return
                last_maintenance = current
                if not config["access"].get("browser_server_id"):
                    service.process_lifecycle_jobs()
                    service.reconcile_all()
                service.preprovision_missing_active_members()
                service.cleanup_orphan_profiles()
    bot = TelegramBot(token, app_url or "", default_language=(config.get("app") or {}).get("default_language", "ru"),
                      membership_handler=membership_handler, contact_handler=contact_handler,
                      maintenance=maintenance, start_handler=start_handler, undelivered_handler=undelivered_handler,
                      coverage_chat_id=group_id if (config.get("access") or {}).get("member_registry_enabled") is True else None,
                      coverage_handler=store.record_member_coverage_snapshot if (config.get("access") or {}).get("member_registry_enabled") is True else None)
    if args.once:
        out.line(f"replies: {bot.poll_once()}")
        return 0
    for name in ("SIGINT", "SIGTERM"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: bot.stop())
    mode = "personal account links" if undelivered_handler else "neutral text" if start_handler else f"button → {app_url}"
    out.error(f"vpn-pulse bot: listening for /start, {mode}")
    bot.run_forever()
    return 0
