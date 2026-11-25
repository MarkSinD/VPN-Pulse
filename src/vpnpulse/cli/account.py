"""Local owner commands. Only invite-create prints a bearer credential."""
import json
from urllib.parse import urlsplit

from vpnpulse.browser_access import BrowserAccess
from vpnpulse.cli.common import CliError, config_path_of, contracts_dir, load_public_config, open_database, resolve_db
from vpnpulse.storage import SqliteStore
from vpnpulse.storage.store import _iso


def add_parser(commands, parents):
    root = commands.add_parser("account", parents=parents, help="manage browser access locally")
    sub = root.add_subparsers(dest="action", required=True)
    for action, args in (
        ("find", ("query",)), ("invite-create", ("member", "origin")), ("invite-list", ("member",)),
        ("invite-revoke", ("invitation",)), ("sessions-revoke", ("member",)),
        ("devices", ("member",)), ("device-revoke", ("member", "device")),
    ):
        parser = sub.add_parser(action, parents=parents)
        for arg in args:
            parser.add_argument(arg)
        parser.set_defaults(handler=run)


def run(args, out):
    path = config_path_of(args)
    if not path:
        raise CliError("--config PATH is required")
    config = load_public_config(path)
    db = open_database(resolve_db(getattr(args, "db", None), config))
    try:
        store = SqliteStore(db, analytics_schema=contracts_dir() / "analytics-events.schema.json", config=config)
        access = BrowserAccess(store, config.get("access", {}).get("browser_server_id"))
        member = getattr(args, "member", None)
        if member and not db.execute("SELECT id FROM members WHERE id=?", (member,)).fetchone():
            raise CliError("member not found")
        if args.action == "find":
            term = args.query.casefold().lstrip("@")
            rows = db.execute("SELECT id,display_name,username,support_id,membership_state FROM members ORDER BY id")
            for row in rows:
                if any(term in str(item or "").casefold() for item in row[:4]):
                    out.line(json.dumps(dict(zip(("id","name","username","support_id","membership"), row)),
                                        ensure_ascii=False))
        elif args.action == "invite-create":
            origin = urlsplit(args.origin)
            if (origin.scheme != "https" or not origin.hostname or origin.username or origin.password
                    or origin.path not in ("", "/") or origin.query or origin.fragment):
                raise CliError("supply the public HTTPS origin")
            if not access.server or not access.eligible(member):
                raise CliError("member is not eligible for the selected server")
            _, token = access.invitation(member)
            out.line(f"https://{origin.netloc}/account/#{token}")
        elif args.action == "invite-list":
            for row in db.execute("SELECT id,created_at,expires_at,used_at,revoked_at FROM invitations "
                                  "WHERE member_id=? ORDER BY created_at DESC", (member,)):
                out.line(json.dumps(dict(zip(("id","created_at","expires_at","used_at","revoked_at"), row))))
        elif args.action == "devices":
            out.line(json.dumps(access.devices(member), ensure_ascii=False))
        elif args.action == "device-revoke":
            if not access.mark_revoked(member, args.device):
                raise CliError("device not found")
            out.line("Download disabled; the API worker will confirm peer removal.")
        else:
            with db:
                if args.action == "invite-revoke":
                    count = db.execute("UPDATE invitations SET revoked_at=? WHERE id=? AND used_at IS NULL "
                                       "AND revoked_at IS NULL", (_iso(store.now()), args.invitation)).rowcount
                else:
                    count = db.execute("UPDATE web_sessions SET revoked_at=? WHERE member_id=? AND revoked_at IS NULL",
                                       (_iso(store.now()), member)).rowcount
            out.line(f"Revoked: {count}")
    finally:
        db.close()
    return 0
