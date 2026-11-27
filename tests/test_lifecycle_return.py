"""A return to the group during a removal keeps what still works and never revokes too early."""
from datetime import timedelta

from test_browser_issuing import BASE, client_for, env, login  # noqa: F401  (env is a fixture)
from vpnpulse.auth import Identity


def profiles(service, member):
    return sorted(p["state"] for p in service.store.member_profiles(member))


def stuck_removal(env):
    """Ban, then a removal whose answer is lost: the operation stays needs_review."""
    db, service, member, access, issuer, remote = env
    device = access.add_device(member, "Phone")
    issuer.issue(member, device, "s1", "browser:return-keep")
    service.store.record_membership(Identity(1, "member"), "banned", source="chat_member")
    original = remote.revoke
    remote.revoke = lambda **kw: (_ for _ in ()).throw(TimeoutError())
    service.process_lifecycle_jobs()
    remote.revoke = original
    assert profiles(service, member) == ["needs_review"]
    service.store.record_membership(Identity(1, "member"), "active", source="admin_import")
    return device


def test_a_peer_still_on_the_server_is_kept_when_the_member_returns(env):
    db, service, member, access, issuer, remote = env
    device = stuck_removal(env)
    issuer.recover()
    assert profiles(service, member) == ["applied"] and len(remote.peers) == 1
    client = client_for(service)
    login(client, access, member)
    assert client.get(f"{BASE}/devices/{device}/file").status_code == 200


def test_a_peer_already_gone_is_removed_for_good_when_the_member_returns(env):
    db, service, member, access, issuer, remote = env
    stuck_removal(env)
    remote.peers.clear()  # the helper removed it; only the answer was lost
    issuer.recover()
    assert profiles(service, member) == ["revoked"]


def test_a_leave_after_a_return_waits_for_its_own_grace(env):
    db, service, member, access, issuer, remote = env
    service.config["access"]["leave_grace_hours"] = 24
    clock = [service.store.now()]
    service.store.now = lambda: clock[0]
    for name in ("first", "second"):
        issuer.issue(member, access.add_device(member, name), "s1", f"browser:grace-{name}")
    service.store.record_membership(Identity(1, "member"), "left", source="chat_member", now=clock[0])
    clock[0] += timedelta(hours=24)
    original = remote.revoke

    def return_and_leave_again(**kwargs):
        service.store.record_membership(Identity(1, "member"), "active", source="chat_member", now=clock[0])
        service.store.record_membership(Identity(1, "member"), "left", source="chat_member", now=clock[0])
        remote.revoke = original
        return original(**kwargs)
    remote.revoke = return_and_leave_again
    service.process_lifecycle_jobs()
    assert profiles(service, member) == ["applied", "revoked"]
    due = db.execute("SELECT due_at FROM access_lifecycle_jobs WHERE state='pending'").fetchone()[0]
    assert due > clock[0].isoformat()


def test_old_duplicates_cannot_fill_the_page_of_due_jobs(env):
    db, service, member, access, issuer, remote = env
    store, now = service.store, service.store.now().isoformat()
    others = [store.record_membership(Identity(10 + i, "member"), "active", source="admin_import") for i in range(3)]
    with db:
        for i, other in enumerate(others[:2]):
            db.execute("INSERT INTO access_lifecycle_jobs(id,member_id,kind,due_at,state,attempts,created_at,updated_at) "
                       "VALUES (?,?,'revoke_all','2000-01-01T00:00:00Z','failed',5,?,?)", (f"old-{i}", other, now, now))
            db.execute("INSERT INTO access_lifecycle_jobs(id,member_id,kind,due_at,state,created_at,updated_at) "
                       "VALUES (?,?,'revoke_all',?,'running',?,?)", (f"busy-{i}", other, now, now, now))
        db.execute("INSERT INTO access_lifecycle_jobs(id,member_id,kind,due_at,state,created_at,updated_at) "
                   "VALUES ('waiting',?,'revoke_all',?,'pending',?,?)", (others[2], now, now, now))
    assert [job["id"] for job in store.due_lifecycle_jobs(limit=2)] == ["waiting"]
