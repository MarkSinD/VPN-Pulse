"""Revocation after leave/ban must run to completion: no attempt limit, no lost jobs."""
from datetime import datetime, timedelta

from test_browser_issuing import env  # noqa: F401  (env is a fixture)
from test_profile_service import KEY, NOW, FakeProvisioner, setup
from vpnpulse.auth import Identity


def clocked(service):
    clock = [NOW]
    service.store.now = lambda: clock[0]
    return clock


def job_row(db):
    return db.execute("SELECT state,attempts,due_at,updated_at FROM access_lifecycle_jobs "
                      "ORDER BY created_at DESC").fetchone()


def test_revoke_is_retried_without_attempt_limit_and_pause_stops_at_60_minutes(tmp_path):
    provisioner = FakeProvisioner()
    db, service, member = setup(tmp_path, provisioner)
    clock = clocked(service)
    service.issue(member_id=member, server_id="s1", public_key=KEY, idempotency_key="issue")
    service.store.record_membership(Identity(1, "member"), "banned", source="chat_member", now=NOW)
    provisioner.failure = RuntimeError("offline")
    pauses = []
    for _ in range(12):
        assert service.process_lifecycle_jobs() == {"processed": 0, "failed": 1}
        state, _, due_at, updated_at = job_row(db)
        assert state == "failed"
        pause = datetime.fromisoformat(due_at.replace("Z", "+00:00")) - clock[0]
        pauses.append(int(pause.total_seconds() // 60))
        clock[0] += pause
    assert pauses[:7] == [1, 2, 4, 8, 16, 32, 60] and set(pauses[7:]) == {60}
    provisioner.failure = None
    assert service.process_lifecycle_jobs() == {"processed": 1, "failed": 0}
    assert service.store.member_profiles(member)[0]["state"] == "revoked"


def test_ban_moves_a_waiting_leave_job_to_now(tmp_path):
    db, service, member = setup(tmp_path, FakeProvisioner())
    service.config["access"]["leave_grace_hours"] = 24
    service.issue(member_id=member, server_id="s1", public_key=KEY, idempotency_key="issue")
    service.store.record_membership(Identity(1, "member"), "left", source="chat_member", now=NOW)
    assert service.process_lifecycle_jobs() == {"processed": 0, "failed": 0}
    service.store.record_membership(Identity(1, "member"), "banned", source="chat_member", now=NOW)
    assert db.execute("SELECT count(*) FROM access_lifecycle_jobs").fetchone()[0] == 1
    assert service.process_lifecycle_jobs() == {"processed": 1, "failed": 0}
    assert service.store.member_profiles(member)[0]["state"] == "revoked"


def test_repeated_ban_reopens_revocation_for_a_profile_that_is_live_again(tmp_path):
    db, service, member = setup(tmp_path, FakeProvisioner())
    service.issue(member_id=member, server_id="s1", public_key=KEY, idempotency_key="issue")
    service.store.record_membership(Identity(1, "member"), "banned", source="chat_member",
                                    external_event_id="ban-1", now=NOW)
    assert service.process_lifecycle_jobs() == {"processed": 1, "failed": 0}
    # A restored copy of the database brings the revoked profile back.
    db.execute("UPDATE vpn_profiles SET state='applied',revoked_at=NULL")
    db.commit()
    service.store.record_membership(Identity(1, "member"), "banned", source="chat_member",
                                    external_event_id="ban-2", now=NOW)
    assert db.execute("SELECT state FROM access_lifecycle_jobs ORDER BY state").fetchall() == [
        ("completed",), ("pending",)]
    assert service.process_lifecycle_jobs() == {"processed": 1, "failed": 0}
    assert service.store.member_profiles(member)[0]["state"] == "revoked"


def test_revoke_left_in_applying_is_retried_not_trusted(tmp_path):
    provisioner = FakeProvisioner()
    db, service, member = setup(tmp_path, provisioner)
    issued = service.issue(member_id=member, server_id="s1", public_key=KEY, idempotency_key="issue")
    reserved = service.store.reserve_profile_revoke(member, issued["profile_id"], idempotency_key="stuck")
    service.store.set_profile_operation(reserved["operation_id"], "applying")
    calls = provisioner.calls
    result = service.revoke(member_id=member, profile_id=issued["profile_id"], idempotency_key="stuck")
    assert provisioner.calls == calls + 1
    assert result["profile_state"] == "revoked"
    assert service.store.member_profiles(member)[0]["state"] == "revoked"


def test_interrupted_running_job_is_claimed_again_after_ten_minutes(tmp_path):
    db, service, member = setup(tmp_path, FakeProvisioner())
    clock = clocked(service)
    service.issue(member_id=member, server_id="s1", public_key=KEY, idempotency_key="issue")
    service.store.record_membership(Identity(1, "member"), "banned", source="chat_member", now=NOW)
    assert len(service.store.due_lifecycle_jobs()) == 1  # claimed, then the worker dies
    clock[0] += timedelta(minutes=9)
    assert service.store.due_lifecycle_jobs() == []
    clock[0] += timedelta(minutes=1)
    assert service.process_lifecycle_jobs() == {"processed": 1, "failed": 0}
    assert service.store.member_profiles(member)[0]["state"] == "revoked"


def test_running_job_returns_to_queue_when_the_worker_starts(tmp_path):
    db, service, member = setup(tmp_path, FakeProvisioner())
    service.issue(member_id=member, server_id="s1", public_key=KEY, idempotency_key="issue")
    service.store.record_membership(Identity(1, "member"), "banned", source="chat_member", now=NOW)
    assert len(service.store.due_lifecycle_jobs()) == 1
    assert service.store.requeue_running_lifecycle_jobs() == 1
    assert job_row(db)[0] == "pending"
    assert service.process_lifecycle_jobs() == {"processed": 1, "failed": 0}


def test_duplicate_open_jobs_from_older_releases_do_not_stop_revocation(tmp_path):
    db, service, member = setup(tmp_path, FakeProvisioner())
    service.issue(member_id=member, server_id="s1", public_key=KEY, idempotency_key="issue")
    service.store.record_membership(Identity(1, "member"), "banned", source="chat_member", now=NOW)
    # The old INSERT OR IGNORE added a second open job next to an abandoned failed one.
    with db:
        db.execute("UPDATE access_lifecycle_jobs SET state='failed',attempts=5")
        db.execute("INSERT INTO access_lifecycle_jobs(id,member_id,kind,due_at,state,created_at,updated_at) "
                   "VALUES ('second',?,'revoke_all',?,'pending',?,?)", (member, *[NOW.isoformat()] * 3))
    assert service.process_lifecycle_jobs()["processed"] == 1
    assert service.store.member_profiles(member)[0]["state"] == "revoked"


def test_a_return_during_the_job_stops_it_before_the_next_device(env):
    db, service, member, access, issuer, remote = env
    for name in ("first", "second"):
        issuer.issue(member, access.add_device(member, name), "s1", f"browser:return-{name}")
    service.store.record_membership(Identity(1, "member"), "banned", source="chat_member", now=NOW)
    original = remote.revoke

    def return_meanwhile(**kwargs):
        service.store.record_membership(Identity(1, "member"), "active", source="admin_import", now=NOW)
        return original(**kwargs)
    remote.revoke = return_meanwhile
    service.process_lifecycle_jobs()
    remote.revoke = original
    states = sorted(p["state"] for p in service.store.member_profiles(member))
    assert states == ["applied", "revoked"] and job_row(db)[0] == "cancelled"
    service.process_lifecycle_jobs()
    assert sorted(p["state"] for p in service.store.member_profiles(member)) == ["applied", "revoked"]


def test_a_return_while_the_job_is_claimed_survives_a_restart(tmp_path):
    db, service, member = setup(tmp_path, FakeProvisioner())
    service.issue(member_id=member, server_id="s1", public_key=KEY, idempotency_key="issue")
    service.store.record_membership(Identity(1, "member"), "banned", source="chat_member", now=NOW)
    assert len(service.store.due_lifecycle_jobs()) == 1
    service.store.record_membership(Identity(1, "member"), "active", source="admin_import", now=NOW)
    assert service.store.requeue_running_lifecycle_jobs() == 0
    assert service.process_lifecycle_jobs() == {"processed": 0, "failed": 0}
    assert service.store.member_profiles(member)[0]["state"] == "applied"
