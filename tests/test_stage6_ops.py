"""Stage 6: the members' connection check, the blocking journal and the owner's alerts."""
from datetime import timedelta
import os

import pytest

from test_browser_issuing import BASE, client_for, env, login  # noqa: F401  (env is a fixture)
from test_browser_xray import XRAY
from test_cli import run_cli
from vpnpulse import ops
from vpnpulse.auth import Identity


@pytest.fixture
def checked(env):
    db, service, member, access, issuer, remote = env
    service.deployment["servers"]["s1"]["xray"] = dict(XRAY)
    client = client_for(service)
    login(client, access, member)
    return db, service, member, access, client


def test_the_check_page_names_the_entry_only_after_sign_in(checked):
    db, service, member, access, client = checked
    page = client.get(BASE + "/check")
    assert page.status_code == 200
    assert 'data-main="https://entry.example.invalid:443/"' in page.text
    assert 'data-backup="https://entry.example.invalid:8447/"' in page.text
    csp = page.headers["content-security-policy"]
    assert "connect-src 'self' https://entry.example.invalid:443 https://entry.example.invalid:8447" in csp
    anonymous = client_for(service).get(BASE + "/check", headers={"Accept": "text/html"})
    assert anonymous.status_code == 401 and "entry.example.invalid" not in anonymous.text
    assert "entry" not in client.get("/account/check.js").text.lower()


def test_a_check_is_recorded_without_an_address_and_explained(checked):
    db, service, member, access, client = checked
    def post(**body):
        return client.post(BASE + "/check", json={"network": "mobile", "main_ok": None, "backup_ok": None, **body})
    assert post(main_ok=False, backup_ok=False).json() == {"verdict": "unreachable"}
    assert post(main_ok=True, backup_ok=False).json() == {"verdict": "partial"}
    assert post(main_ok=True, backup_ok=True).json() == {"verdict": "reachable"}
    assert post().json() == {"verdict": "unknown"}
    service.config["access"]["exit_addresses"] = ["testclient"]
    assert post(main_ok=False, backup_ok=False).json() == {"verdict": "viaExit"}
    assert post(network="cable").status_code == 422
    rows = db.execute("SELECT via_exit,main_ok,backup_ok,network FROM reachability_checks ORDER BY rowid").fetchall()
    assert rows == [(0, 0, 0, "mobile"), (0, 1, 0, "mobile"), (0, 1, 1, "mobile"), (0, None, None, "mobile"),
                    (1, 0, 0, "mobile")]
    assert "testclient" not in repr(db.execute("SELECT * FROM reachability_checks").fetchall())


def test_two_members_failing_from_their_own_networks_raise_one_alert(checked):
    db, service, member, access, client = checked
    now = service.store.now()
    client.post(BASE + "/check", json={"network": "mobile", "main_ok": False, "backup_ok": False})
    assert ops.check_reachability(db, "s1", now=now) == []  # one person is not enough
    other = service.store.record_membership(Identity(2, "member"), "active", source="admin_import", now=now)
    db.execute("INSERT INTO reachability_checks VALUES ('x',?, 's1', ?, 0, 0, 0, 'home')", (other, ops._iso(now)))
    db.commit()
    alerts = ops.check_reachability(db, "s1", now=now)
    assert len(alerts) == 1 and alerts[0][0] == "reachability" and "2 members" in alerts[0][1]
    sent = []
    assert ops.run_checks(db, alerts, lambda text: sent.append(text) or True, now=now)["sent"] == 1
    assert ops.run_checks(db, alerts, lambda text: sent.append(text) or True, now=now + timedelta(minutes=10))["skipped"] == 1
    assert ops.run_checks(db, alerts, lambda text: sent.append(text) or True, now=now + timedelta(hours=2))["sent"] == 1
    assert len(sent) == 2
    events = ops.journal(db, "s1", now=now + timedelta(hours=2))
    assert {e["kind"] for e in events} >= {"member_checks", "alert"}


def test_certificate_backup_and_pool_alerts(tmp_path, checked):
    db, service, member, access, client = checked
    now = service.store.now()
    deployment = service.deployment
    assert ops.check_certificates(deployment, now=now, probe=lambda h, p, now: 90) == []
    soon = ops.check_certificates(deployment, now=now, probe=lambda h, p, now: 12)
    assert soon[0][0] == "cert:s1" and "12 days" in soon[0][1]
    def broken(h, p, now):
        raise OSError("refused")
    assert "could not be checked" in ops.check_certificates(deployment, now=now, probe=broken)[0][1]
    stamp = tmp_path / "backup.ok"
    assert ops.check_backup(str(stamp), now=now)[0][0] == "backup"
    stamp.write_text("")
    os.utime(stamp, (now.timestamp(), now.timestamp()))
    assert ops.check_backup(str(stamp), now=now) == []
    assert "30 hours" in ops.check_backup(str(stamp), now=now + timedelta(hours=30))[0][1]
    assert ops.check_pool(db, deployment, "s1", low=3, now=now) == []
    assert ops.check_pool(db, deployment, "s1", low=7, now=now)[0][0] == "pool"


def test_cli_dry_run_and_journal(tmp_path):
    assert run_cli("init", "--dir", tmp_path / "site")[0] == 0
    config = tmp_path / "site" / "config.yaml"
    code, sink = run_cli("ops", "check", "--dry-run", "--config", config)
    assert code == 0 and "dry run" in sink.text
    code, sink = run_cli("journal", "--config", config)
    assert code == 0 and "nothing" in sink.text


def test_one_broken_check_does_not_silence_the_others(tmp_path, monkeypatch):
    assert run_cli("init", "--dir", tmp_path / "site")[0] == 0
    config = tmp_path / "site" / "config.yaml"
    def broken(*args, **kwargs):
        raise PermissionError("stamp")
    monkeypatch.setattr(ops, "check_backup", broken)
    monkeypatch.setattr(ops, "check_pool", lambda *a, **k: [("pool", "few addresses left")])
    code, sink = run_cli("ops", "check", "--dry-run", "--config", config)
    assert code == 0
    assert "ops:backup: the backup check failed: PermissionError" in sink.text
    assert "pool: few addresses left" in sink.text


def test_old_checks_are_swept(checked):
    db, service, member, access, client = checked
    now = service.store.now()
    client.post(BASE + "/check", json={"network": "home", "main_ok": True, "backup_ok": True})
    db.execute("INSERT INTO reachability_checks VALUES ('old',?, 's1', ?, 0, 0, 0, 'home')",
               (member, ops._iso(now - timedelta(days=31))))
    db.commit()
    assert service.store.sweep(now)["reachability_checks"] == 1
    assert db.execute("SELECT count(*) FROM reachability_checks").fetchone()[0] == 1


def test_journal_keeps_one_interval_per_transport(checked):
    """XHTTP failing while Reality answers is one ongoing XHTTP interval, not pieces of zero length."""
    import json
    db, service, member, access, client = checked
    now = service.store.now()
    def run(minutes, error=None, **checks):
        moment = ops._iso(now - timedelta(minutes=minutes))
        result = "failure" if "failure" in checks.values() else "success"
        db.execute("INSERT INTO observations(id,server_id,source_kind,network_scope,observed_at,received_at,result,"
                   "fresh_until,confidence,metrics_json,error_code) VALUES (?,?,'abroad','abroad',?,?,?,?,'high',?,?)",
                   (f"run-{minutes}", "s1", moment, moment, result, moment, json.dumps({"checks": checks}), error))
    ok = "success"
    run(10, "XHTTP_NO_ANSWER", handshake=ok, https="failure", tcp=ok)
    run(8, "XHTTP_NO_ANSWER", handshake=ok, https="failure", tcp=ok)
    run(6, "XHTTP_NO_ANSWER", handshake=ok, https="failure", tcp="failure")
    run(4, "XHTTP_NO_ANSWER", handshake="not_run", https="failure", tcp="not_run")
    run(2, "XHTTP_NO_ANSWER", handshake=ok, https="failure", tcp=ok)
    db.commit()
    failures = [e for e in ops.journal(db, "s1", now=now) if e["kind"] == "probe_failure"]
    xhttp = [e for e in failures if e["transport"] == "XHTTP"]
    reality = [e for e in failures if e["transport"] == "REALITY"]
    assert len(xhttp) == 1 and xhttp[0]["ongoing"] and xhttp[0]["errors"] == ["XHTTP_NO_ANSWER"]
    assert xhttp[0]["from"] < xhttp[0]["to"]
    assert len(reality) == 1 and not reality[0].get("ongoing") and reality[0]["errors"] == ["REALITY_FAILED"]
    assert not [e for e in failures if e["transport"] == "AWG"]


def test_one_port_blocked_for_two_members_raises_its_own_alert(checked):
    db, service, member, access, client = checked
    now = service.store.now()
    client.post(BASE + "/check", json={"network": "mobile", "main_ok": True, "backup_ok": False})
    other = service.store.record_membership(Identity(2, "member"), "active", source="admin_import", now=now)
    db.execute("INSERT INTO reachability_checks VALUES ('y',?, 's1', ?, 0, 1, 0, 'home')", (other, ops._iso(now)))
    db.commit()
    alerts = ops.check_reachability(db, "s1", now=now)
    assert [key for key, _ in alerts] == ["reachability:backup"] and "backup port" in alerts[0][1]
