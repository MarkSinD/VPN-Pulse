"""Operational checks for the owner: alerts that monitoring of the servers alone does not raise.

Each check returns (key, text) when something needs the owner; `run_checks` sends the new ones to the
administrator chat and remembers when, so the same alert repeats only after its own interval.
Nothing here names a member; texts carry counts, days and server ids only.
"""
from __future__ import annotations

import ipaddress
import json
import socket
import ssl
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from vpnpulse.storage.store import _iso  # the storage's own format, so stored times compare as strings

# The entry probe's check names (deploy/probe-entry) and the transports they test.
TRANSPORTS = {"handshake": "AWG", "https": "XHTTP", "tcp": "REALITY"}
REPEAT = {"reachability": timedelta(hours=1), "cert": timedelta(days=1), "backup": timedelta(hours=6),
          "pool": timedelta(days=1)}


def certificate_days_left(host: str, port: int, *, timeout: float = 10.0, now: datetime) -> float:
    """Days until the certificate served on host:port expires (connects with SNI, verifies the chain)."""
    context = ssl.create_default_context()
    with socket.create_connection((host, port), timeout=timeout) as raw:
        with context.wrap_socket(raw, server_hostname=host) as tls:
            not_after = tls.getpeercert()["notAfter"]
    expires = datetime.fromtimestamp(ssl.cert_time_to_seconds(not_after), timezone.utc)
    return (expires - now).total_seconds() / 86400


def check_certificates(deployment: dict, *, now: datetime, days: int = 30, probe=certificate_days_left) -> list:
    alerts = []
    for server_id, server in sorted((deployment.get("servers") or {}).items()):
        block = server.get("xray") or {}
        host, port = block.get("host"), (block.get("xhttp") or {}).get("port", 443)
        if not host:
            continue
        try:
            left = probe(host, int(port), now=now)
        except (OSError, ssl.SSLError, ValueError, KeyError):
            alerts.append((f"cert:{server_id}", f"{server_id}: the entry certificate could not be checked"))
            continue
        if left < days:
            alerts.append((f"cert:{server_id}", f"{server_id}: the entry certificate expires in {int(left)} days; "
                                                 "renew it with scripts/renew_entry_cert.sh"))
    return alerts


def check_backup(stamp: str | None, *, now: datetime, hours: int = 26) -> list:
    """The nightly backup touches a stamp after it was sent; an old or missing stamp is an alert."""
    if not stamp:
        return []
    path = Path(stamp)
    if not path.exists():
        return [("backup", "no record of a successful nightly backup")]
    age = now - datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
    if age > timedelta(hours=hours):
        return [("backup", f"the last successful nightly backup was {int(age.total_seconds() // 3600)} hours ago")]
    return []


def check_pool(db, deployment: dict, server_id: str | None, *, low: int, now: datetime) -> list:
    if not server_id:
        return []
    pool = {str(ipaddress.ip_interface(a).ip) for a in ((deployment.get("servers") or {}).get(server_id) or {})
            .get("addresses", [])}
    if not pool:
        return []
    # A quarantine that has run out frees its address at the next reservation.
    taken = {str(ipaddress.ip_interface(row[0]).ip) for row in db.execute(
        "SELECT address FROM address_leases WHERE server_id=? AND (state='leased' OR quarantine_until>?)",
        (server_id, _iso(now))).fetchall()}
    free = len(pool - taken)
    return [("pool", f"{server_id}: only {free} free addresses left")] if free <= low else []


def check_reachability(db, server_id: str | None, *, now: datetime, minutes: int = 30, members: int = 2) -> list:
    """Several members could not reach the entry from their own networks (outside the VPN)."""
    if not server_id:
        return []
    rows = db.execute(
        "SELECT member_id,network,main_ok,backup_ok FROM reachability_checks WHERE server_id=? AND created_at>? "
        "AND via_exit=0 AND (main_ok=0 OR backup_ok=0)", (server_id, _iso(now - timedelta(minutes=minutes)))).fetchall()
    alerts = []
    whole = [(m, n) for m, n, main, backup in rows if not main and not backup]
    if len({m for m, _ in whole}) >= members:
        alerts.append(("reachability", f"{server_id}: {len({m for m, _ in whole})} members could not reach the entry "
                       f"from their own networks in {minutes} minutes ({', '.join(sorted({n for _, n in whole}))}); "
                       "the address may be blocked"))
    # One port blocked while the other answers: a single transport filtered in their networks.
    for name, failed, answered in (("main", 2, 3), ("backup", 3, 2)):
        part = [(row[0], row[1]) for row in rows if row[failed] == 0 and row[answered] == 1]
        if len({m for m, _ in part}) >= members:
            alerts.append((f"reachability:{name}", f"{server_id}: {len({m for m, _ in part})} members reached the entry "
                           f"but not its {name} port from their own networks in {minutes} minutes "
                           f"({', '.join(sorted({n for _, n in part}))}); that transport may be filtered"))
    return alerts


def telegram_sender(token_file: str, chat_id) -> Callable[[str], bool]:
    def send(text: str) -> bool:
        try:
            token = Path(token_file).read_text(encoding="utf-8").strip()
            body = json.dumps({"chat_id": chat_id, "text": text, "disable_notification": False}).encode()
            request = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=body,
                                             headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(request, timeout=15) as response:
                return bool(json.loads(response.read() or b"{}").get("ok"))
        except (OSError, ValueError):
            return False
    return send


def run_checks(db, alerts: list, send: Callable[[str], bool], *, now: datetime) -> dict:
    """Send what is new or due again; remember it. Returns counts."""
    sent = skipped = failed = 0
    for key, text in alerts:
        kind = key.split(":", 1)[0]
        row = db.execute("SELECT last_sent_at FROM ops_alerts WHERE alert_key=?", (key,)).fetchone()
        if row and datetime.fromisoformat(row[0]) > now - REPEAT.get(kind, timedelta(hours=6)):
            skipped += 1
            continue
        if send(text):
            with db:
                db.execute("INSERT INTO ops_alerts(alert_key,last_sent_at,last_text) VALUES (?,?,?) "
                           "ON CONFLICT(alert_key) DO UPDATE SET last_sent_at=excluded.last_sent_at,"
                           "last_text=excluded.last_text", (key, _iso(now), text))
            sent += 1
        else:
            failed += 1
    return {"alerts": len(alerts), "sent": sent, "skipped": skipped, "failed": failed}


def journal(db, server_id: str | None, *, now: datetime, days: int = 14) -> list[dict]:
    """Blocking evidence, oldest first: failed checks from abroad (as intervals), members' own checks
    (counts per hour, never who) and the alerts that were sent."""
    since = _iso(now - timedelta(days=days))
    events: list[dict] = []
    # One interval per transport: a success of another transport says nothing about this one. The entry
    # probe sends one observation per run with each transport's result in metrics_json "checks".
    open_intervals: dict[str, dict] = {}
    for protocol, observed, result, error, metrics in db.execute(
            "SELECT coalesce(protocol_id,''),observed_at,result,error_code,metrics_json FROM observations "
            "WHERE source_kind='abroad' AND server_id=? AND observed_at>? ORDER BY observed_at",
            (server_id, since)).fetchall():
        try:
            checks = (json.loads(metrics or "{}").get("checks") or {})
        except (ValueError, AttributeError):
            checks = {}
        parts = ({TRANSPORTS.get(check, check): value for check, value in checks.items()} if isinstance(checks, dict)
                 and checks else {protocol: result})
        for transport, outcome in parts.items():
            current = open_intervals.get(transport)
            if outcome == "failure":
                if current is None:
                    current = open_intervals[transport] = {"kind": "probe_failure", "transport": transport or None,
                                                           "from": observed, "to": observed, "errors": set()}
                current["to"] = observed
                own = error if error and (not transport or error.startswith(transport + "_")) else None
                current["errors"].add(own or (f"{transport}_FAILED" if transport else "UNKNOWN"))
            elif outcome == "success" and current is not None:  # a skipped run (not_run) does not end a failure
                events.append({**open_intervals.pop(transport), "errors": sorted(current["errors"])})
    for current in open_intervals.values():
        events.append({**current, "errors": sorted(current["errors"]), "ongoing": True})
    for hour, network, via_exit, reached, total, people in db.execute(
            "SELECT substr(created_at,1,13),network,via_exit,sum(coalesce(main_ok,0) OR coalesce(backup_ok,0)),"
            "count(*),count(DISTINCT member_id) FROM reachability_checks WHERE server_id=? AND created_at>? "
            "GROUP BY 1,2,3 ORDER BY 1", (server_id, since)).fetchall():
        events.append({"kind": "member_checks", "from": hour + ":00", "network": network, "via_exit": bool(via_exit),
                       "checks": total, "entry_reached": reached, "members": people})
    for key, sent_at, text in db.execute("SELECT alert_key,last_sent_at,last_text FROM ops_alerts "
                                         "WHERE last_sent_at>?", (since,)).fetchall():
        events.append({"kind": "alert", "from": sent_at, "key": key, "text": text})
    return sorted(events, key=lambda event: event["from"])
