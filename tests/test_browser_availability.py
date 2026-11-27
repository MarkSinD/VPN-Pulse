"""An unreachable VPN server must not hold up anything but the device being changed."""
import threading
import time

from test_browser_issuing import BASE, client_for, env, login  # noqa: F401  (env is a fixture)


def device(client, name):
    return client.post(BASE + "/devices", json={"name": name}).json()["id"]


def issue(client, device_id, key):
    response = client.post(f"{BASE}/devices/{device_id}/profile", headers={"Idempotency-Key": key})
    assert response.status_code == 201, response.text
    return response.json()


def timed(call):
    started = time.monotonic()
    response = call()
    return time.monotonic() - started, response.status_code


def test_reads_downloads_and_sign_in_do_not_wait_for_a_stuck_issue(env):
    db, service, member, access, issuer, remote = env
    client = client_for(service)
    login(client, access, member)
    stuck, ready = device(client, "stuck"), device(client, "ready")
    operation = issue(client, ready, "ready-device")["operation_id"]
    original, entered = remote.issue, threading.Event()

    def slow(**kwargs):
        entered.set()
        time.sleep(2)
        return original(**kwargs)
    remote.issue = slow
    worker = threading.Thread(target=lambda: client.post(
        f"{BASE}/devices/{stuck}/profile", headers={"Idempotency-Key": "stuck-device"}))
    worker.start()
    assert entered.wait(5)
    second = client_for(service)
    _, token = access.invitation(member)
    timings = {
        "devices": timed(lambda: client.get(BASE + "/devices")),
        "operation": timed(lambda: client.get(f"{BASE}/operations/{operation}")),
        "file": timed(lambda: client.get(f"{BASE}/devices/{ready}/file")),
        "sign_in": timed(lambda: second.post(BASE + "/session", json={"token": token})),
    }
    worker.join()
    assert {name: code for name, (_, code) in timings.items()} == {
        "devices": 200, "operation": 200, "file": 200, "sign_in": 204}
    assert all(seconds < 1 for seconds, _ in timings.values()), timings


def test_a_stuck_removal_does_not_hold_up_issuing_another_device(env):
    db, service, member, access, issuer, remote = env
    client = client_for(service)
    login(client, access, member)
    first, second = device(client, "first"), device(client, "second")
    issue(client, first, "first-device")
    original, entered = remote.revoke, threading.Event()

    def slow(**kwargs):
        entered.set()
        time.sleep(2)
        raise TimeoutError()
    remote.revoke = slow
    worker = threading.Thread(target=lambda: client.delete(f"{BASE}/devices/{first}"))
    worker.start()
    assert entered.wait(5)
    seconds, code = timed(lambda: client.post(f"{BASE}/devices/{second}/profile",
                                              headers={"Idempotency-Key": "second-device"}))
    worker.join()
    remote.revoke = original
    assert code == 201 and seconds < 1


def test_removing_one_device_leaves_other_unfinished_work_to_the_worker(env):
    db, service, member, access, issuer, remote = env
    client = client_for(service)
    login(client, access, member)
    first, second = device(client, "first"), device(client, "second")
    issue(client, first, "first-device")
    other = issue(client, second, "second-device")
    with db:
        db.execute("UPDATE profile_operations SET state='needs_review' WHERE id=?", (other["operation_id"],))
        db.execute("UPDATE vpn_profiles SET state='needs_review' WHERE id=?", (other["profile_id"],))
    keys, original = [], remote.revoke

    def record(**kwargs):
        keys.append(kwargs["public_key"])
        return original(**kwargs)
    remote.revoke = record
    assert client.delete(f"{BASE}/devices/{first}").json()["state"] == "revoked"
    first_key = db.execute("SELECT public_key FROM vpn_profiles WHERE device_id=?", (first,)).fetchone()[0]
    assert keys == [first_key]
    assert db.execute("SELECT state FROM profile_operations WHERE id=?",
                      (other["operation_id"],)).fetchone()[0] == "needs_review"


def test_a_revoke_during_the_file_read_closes_the_file(env, monkeypatch):
    db, service, member, access, issuer, remote = env
    client = client_for(service)
    login(client, access, member)
    phone = device(client, "phone")
    issue(client, phone, "phone-device")
    read = service.artifact_store.read

    def revoke_meanwhile(*args, **kwargs):
        content = read(*args, **kwargs)
        access.mark_revoked(member, phone)
        return content
    monkeypatch.setattr(service.artifact_store, "read", revoke_meanwhile)
    assert client.get(f"{BASE}/devices/{phone}/file").status_code == 404


def test_an_unknown_device_never_reaches_the_lock_map(env):
    db, service, member, access, issuer, remote = env
    client = client_for(service)
    login(client, access, member)
    for i in range(5):
        response = client.post(f"{BASE}/devices/00000000-0000-4000-8000-00000000000{i}/profile",
                               headers={"Idempotency-Key": f"unknown-{i:04d}"})
        assert response.status_code == 404
    assert len(service._device_locks) == 0
