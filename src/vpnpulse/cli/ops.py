"""`vpn-pulse ops check` — owner alerts (entry unreachable for members, certificate, backup, address pool);
`vpn-pulse journal` — blocking evidence of the last days. Run `ops check` from a timer every few minutes.

Settings (config.yaml, all optional): `ops.backup_stamp` (a file the nightly backup touches after it was
sent), `ops.backup_max_hours` (26), `ops.cert_days` (30), `ops.reachability_minutes` (30),
`ops.reachability_members` (2). Alerts go to `telegram.admin_chat_id`, never to the group.
"""
from __future__ import annotations

import argparse
import json

from vpnpulse import ops
from vpnpulse.cli.common import CliError, Output, config_path_of, load_public_config, now_utc, open_database, resolve_db


def add_parser(commands, parents) -> None:
    group = commands.add_parser("ops", parents=parents, help="owner alerts that server monitoring does not raise")
    sub = group.add_subparsers(dest="action", required=True)
    check = sub.add_parser("check", parents=parents, help="run the checks and send new alerts to the admin chat")
    check.add_argument("--dry-run", action="store_true", help="print the alerts, send nothing")
    check.set_defaults(handler=command_check)
    journal = commands.add_parser("journal", parents=parents, help="blocking evidence of the last days")
    journal.add_argument("--days", type=int, default=14)
    journal.add_argument("--json", action="store_true")
    journal.set_defaults(handler=command_journal)


def _context(args):
    path = config_path_of(args)
    if not path:
        raise CliError("--config PATH is required")
    config = load_public_config(path)
    deployment_file = path.parent / "secrets" / "access-deployment.json"
    try:
        deployment = json.loads(deployment_file.read_text(encoding="utf-8")) if deployment_file.exists() else {}
    except (OSError, json.JSONDecodeError) as error:
        raise CliError(f"access deployment {deployment_file}: invalid") from error
    return config, deployment, open_database(resolve_db(args, config))


def command_check(args: argparse.Namespace, out: Output) -> int:
    config, deployment, db = _context(args)
    settings, access = config.get("ops") or {}, config.get("access") or {}
    server = access.get("browser_server_id")
    now = now_utc()
    checks = {
        "reachability": lambda: ops.check_reachability(
            db, server, now=now, minutes=int(settings.get("reachability_minutes", 30)),
            members=int(settings.get("reachability_members", 2))),
        "cert": lambda: ops.check_certificates(deployment, now=now, days=int(settings.get("cert_days", 30))),
        "backup": lambda: ops.check_backup(settings.get("backup_stamp"), now=now,
                                           hours=int(settings.get("backup_max_hours", 26))),
        "pool": lambda: ops.check_pool(db, deployment, server, low=int(access.get("pool_low_free_addresses", 3)),
                                       now=now),
    }
    alerts = []
    for name, check in checks.items():
        # One broken check (an unreadable stamp, a bad setting) must not silence the others.
        try:
            alerts += check()
        except Exception as error:  # noqa: BLE001
            alerts.append((f"ops:{name}", f"the {name} check failed: {type(error).__name__}"))
    if args.dry_run:
        for key, text in alerts:
            out.line(f"{key}: {text}")
        out.line(f"{len(alerts)} alert(s); dry run, nothing sent")
        return 0
    telegram = config.get("telegram") or {}
    if not telegram.get("bot_token_file") or not telegram.get("admin_chat_id"):
        raise CliError("telegram.bot_token_file and telegram.admin_chat_id are required to send alerts")
    result = ops.run_checks(db, alerts, ops.telegram_sender(telegram["bot_token_file"], telegram["admin_chat_id"]),
                            now=now)
    out.line(json.dumps(result))
    return 1 if result["failed"] else 0


def command_journal(args: argparse.Namespace, out: Output) -> int:
    config, _, db = _context(args)
    events = ops.journal(db, (config.get("access") or {}).get("browser_server_id"), now=now_utc(), days=args.days)
    if args.json:
        out.line(json.dumps(events, ensure_ascii=False))
        return 0
    for event in events:
        if event["kind"] == "probe_failure":
            out.line(f"{event['from']} … {event['to']}  {event.get('transport') or 'entry'}: checks from abroad failed: "
                     f"{', '.join(event['errors'])}"
                     + ("  (ongoing)" if event.get("ongoing") else ""))
        elif event["kind"] == "member_checks":
            where = "through the VPN" if event["via_exit"] else "from their own network"
            out.line(f"{event['from']}  {event['members']} member(s), {event['checks']} check(s) {where} "
                     f"[{event['network']}]: entry reached in {event['entry_reached']}")
        else:
            out.line(f"{event['from']}  alert {event['key']}: {event['text']}")
    if not events:
        out.line(f"nothing in the last {args.days} days")
    return 0
