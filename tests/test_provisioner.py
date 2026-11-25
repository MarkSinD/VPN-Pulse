import json
import hashlib
import sys

import pytest

from vpnpulse.provisioner import ProvisionerError, execute, parse_awg_config, validate_clients_table, validate_request

KEY1 = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
KEY2 = "BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBA="
PSK = "CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCA="
REALITY_ID = "123e4567-e89b-42d3-a456-426614174000"


def fixture(tmp_path, *, clients=False):
    config = tmp_path / "awg0.conf"
    config.write_text(f"""[Interface]\nPrivateKey = secret\n[Peer]\nPublicKey = {KEY1}\nPresharedKey = {PSK}\nAllowedIPs = fd00::1/128\n""", encoding="utf-8")
    result = {"persistent_config": str(config), "writes_enabled": False}
    if clients:
        table = tmp_path / "clientsTable"
        table.write_text(json.dumps([{"clientId": KEY1}]), encoding="utf-8")
        result["clients_table"] = str(table)
    return result


def test_inspect_returns_only_counts_and_fingerprints(tmp_path):
    result = execute({"operation": "inspect"}, fixture(tmp_path, clients=True))
    assert result["peer_count"] == 1 and result["clients_table_count"] == 1
    assert "secret" not in json.dumps(result) and "AAAAAAAA" not in json.dumps(result)


def test_inspect_compares_persistent_and_live_peers(tmp_path):
    live = tmp_path / "inspect.py"
    live.write_text(
        "import sys\n"
        f"print('{KEY1}\\tpublic\\t1\\toff')\n"
        f"print('{KEY1}\\tpsk\\tendpoint\\tfd00::1/128\\t0\\t0\\t0\\t25')\n",
        encoding="utf-8",
    )
    cfg = fixture(tmp_path)
    cfg["inspect_command"] = [sys.executable, str(live)]
    result = execute({"operation": "inspect"}, cfg)
    assert result["live_checked"] is True
    assert result["live_peer_count"] == 1
    assert result["persistent_live_match"] is True
    peer = result["live_peers"][0]
    assert peer["fingerprint"] == result["live_fingerprints"][0]
    assert peer["allowed_ips"] == ["fd00::1/128"]
    assert peer["latest_handshake"] == peer["rx_bytes"] == peer["tx_bytes"] == 0
    assert len(peer["peer_id"]) == 64 and result["persistent_peers"][0]["peer_id"] == peer["peer_id"]


def test_inspect_combines_read_only_inventory_sources_without_changing_primary_write_target(tmp_path):
    cfg = fixture(tmp_path)
    primary_live = tmp_path / "primary-live.py"
    primary_live.write_text(
        f"print('{KEY1}\\tpublic\\t1\\toff')\n"
        f"print('{KEY1}\\tpsk\\tendpoint\\tfd00::1/128\\t10\\t20\\t30\\t25')\n",
        encoding="utf-8",
    )
    legacy_config = tmp_path / "legacy.conf"
    legacy_config.write_text(
        f"[Interface]\nPrivateKey = legacy-secret\n[Peer]\nPublicKey = {KEY2}\n"
        f"PresharedKey = {PSK}\nAllowedIPs = fd00::2/128\n",
        encoding="utf-8",
    )
    legacy_live = tmp_path / "legacy-live.py"
    legacy_live.write_text(
        f"print('{KEY1}\\tpublic\\t1\\toff')\n"
        f"print('{KEY2}\\tpsk\\tendpoint\\tfd00::2/128\\t40\\t50\\t60\\t25')\n",
        encoding="utf-8",
    )
    cfg["inspect_command"] = [sys.executable, str(primary_live)]
    cfg["inventory_sources"] = [{
        "id": "legacy-awg0",
        "label": "Legacy AWG 3.0",
        "persistent_config": str(legacy_config),
        "inspect_command": [sys.executable, str(legacy_live)],
    }]

    result = execute({"operation": "inspect"}, cfg)

    assert result["peer_count"] == result["live_peer_count"] == 2
    assert result["persistent_live_match"] is True
    assert len({peer["peer_id"] for peer in result["persistent_peers"]}) == 2
    legacy = next(peer for peer in result["persistent_peers"] if peer.get("client_label"))
    assert legacy["client_label"].startswith("Legacy AWG 3.0")
    assert "legacy-secret" not in json.dumps(result)
    issue = execute({"operation": "issue", "public_key": KEY2, "allowed_ip": "fd00::2/128",
                     "idempotency_key": "legacy-remains-read-only", "dry_run": True}, cfg)
    assert issue["would_change"] is True


def test_inspect_rejects_duplicate_inventory_source_ids(tmp_path):
    cfg = fixture(tmp_path)
    source = {"id": "duplicate", "persistent_config": cfg["persistent_config"]}
    cfg["inventory_sources"] = [source, source]
    with pytest.raises(ProvisionerError, match="duplicate inventory source id"):
        execute({"operation": "inspect"}, cfg)


def test_issue_and_revoke_are_dry_run_when_writes_disabled(tmp_path):
    cfg = fixture(tmp_path)
    issue = execute({"operation": "issue", "public_key": KEY2, "allowed_ip": "fd00::2/128", "idempotency_key": "issue-1", "dry_run": True}, cfg)
    revoke = execute({"operation": "revoke", "public_key": KEY1, "idempotency_key": "revoke-1", "dry_run": True}, cfg)
    assert issue["would_change"] is True and revoke["would_change"] is True
    assert "fd00::2" not in cfg["persistent_config"]


def test_request_rejects_injection_paths_and_networks():
    with pytest.raises(ProvisionerError):
        validate_request({"operation": "inspect", "path": "/tmp/other"})
    with pytest.raises(ProvisionerError):
        validate_request({"operation": "issue", "public_key": KEY2, "allowed_ip": "fd00::/64", "idempotency_key": "bad-net", "dry_run": True})
    with pytest.raises(ProvisionerError):
        validate_request({"operation": "revoke", "public_key": "$(id)", "dry_run": True})


def test_parsers_fail_closed():
    with pytest.raises(ProvisionerError):
        parse_awg_config("[Peer]\nAllowedIPs = fd00::1/128")
    with pytest.raises(ProvisionerError):
        validate_clients_table({"not": "a list"})
    with pytest.raises(ProvisionerError, match="duplicate"):
        validate_clients_table([{"clientId": KEY1}, {"clientId": KEY1}])


def test_live_issue_replay_and_revoke_are_atomic(tmp_path):
    live = tmp_path / "live.py"
    live.write_text("import pathlib,sys\npathlib.Path(sys.argv[1]).write_text(' '.join(sys.argv[2:]))\n", encoding="utf-8")
    marker = tmp_path / "live.txt"
    cfg = fixture(tmp_path, clients=True)
    cfg.update({"writes_enabled": True, "live_command": [sys.executable, str(live), str(marker)],
                "journal_file": str(tmp_path / "journal.json")})
    request = {"operation": "issue", "public_key": KEY2, "allowed_ip": "fd00::2/128",
               "idempotency_key": "live-issue", "dry_run": False}
    issued = execute(request, cfg)
    assert issued["changed"] is True and issued["preshared_key"]
    assert KEY2 in (tmp_path / "awg0.conf").read_text(encoding="utf-8")
    assert any(row["clientId"] == KEY2 for row in json.loads((tmp_path / "clientsTable").read_text(encoding="utf-8")))
    replay = execute(request, cfg)
    assert replay["replayed"] is True and "preshared_key" not in replay
    assert issued["preshared_key"] not in (tmp_path / "journal.json").read_text(encoding="utf-8")
    cfg["inspect_command"] = [sys.executable, "-c", "print('private\\tpublic\\t1\\toff')"]
    revoked = execute({"operation": "revoke", "public_key": KEY2, "idempotency_key": "live-revoke", "dry_run": False}, cfg)
    assert revoked["changed"] is True and KEY2 not in (tmp_path / "awg0.conf").read_text(encoding="utf-8")
    assert all(row["clientId"] != KEY2 for row in json.loads((tmp_path / "clientsTable").read_text(encoding="utf-8")))


@pytest.mark.parametrize("disk,live", [(False, True), (True, False), (True, True)])
def test_revoke_repairs_both_copies_and_rechecks_journal(tmp_path, monkeypatch, disk, live):
    from vpnpulse import provisioner as helper
    cfg = fixture(tmp_path)
    cfg["writes_enabled"] = True
    key = KEY1 if disk else KEY2
    interface = {key} if live else set()
    monkeypatch.setattr(helper, "_live_peers", lambda _: [{"peer_id": helper.peer_id(k)} for k in interface])
    monkeypatch.setattr(helper, "_run_live", lambda cfg, op, k, allowed, psk: interface.discard(k))
    request = {"operation": "revoke", "public_key": key, "idempotency_key": "remove-test", "dry_run": False}
    for _ in range(2):
        assert execute(request, cfg)["ok"]
        assert key not in interface
        assert key not in (tmp_path / "awg0.conf").read_text()
        interface.add(key)
    interface.clear()
    with pytest.raises(ProvisionerError, match="already removed"):
        execute({"operation":"issue","public_key":key,"idempotency_key":"browser:late",
                 "allowed_ip":"192.0.2.3/32","dry_run":False}, cfg)


def test_managed_subnet_rejects_outside_address_before_apply(tmp_path):
    cfg = fixture(tmp_path)
    cfg["managed_subnet"] = "192.0.2.0/28"
    with pytest.raises(ProvisionerError, match="outside managed subnet"):
        execute({"operation":"issue","public_key":KEY2,"idempotency_key":"browser:outside",
                 "allowed_ip":"192.0.2.22/32","dry_run":True}, cfg)


def test_failed_live_apply_restores_persistent_files(tmp_path):
    fail = tmp_path / "fail.py"; fail.write_text("raise SystemExit(3)\n", encoding="utf-8")
    cfg = fixture(tmp_path, clients=True)
    before_config = (tmp_path / "awg0.conf").read_text(encoding="utf-8")
    before_table = (tmp_path / "clientsTable").read_text(encoding="utf-8")
    cfg.update({"writes_enabled": True, "live_command": [sys.executable, str(fail)],
                "journal_file": str(tmp_path / "journal.json")})
    with pytest.raises(ProvisionerError, match="live apply failed"):
        execute({"operation": "issue", "public_key": KEY2, "allowed_ip": "fd00::2/128",
                 "idempotency_key": "fail-issue", "dry_run": False}, cfg)
    assert (tmp_path / "awg0.conf").read_text(encoding="utf-8") == before_config
    assert (tmp_path / "clientsTable").read_text(encoding="utf-8") == before_table


def reality_fixture(tmp_path, *, writes=False):
    config_path = tmp_path / "xray.json"
    config_path.write_text(json.dumps({"inbounds": [{"tag": "vless-reality", "protocol": "vless",
        "port": 443, "settings": {"clients": []}}], "outbounds": [{"protocol": "freedom"}]}),
        encoding="utf-8")
    validate = tmp_path / "validate.py"
    validate.write_text("import json,sys; json.load(open(sys.argv[-1],encoding='utf-8'))\n", encoding="utf-8")
    add = tmp_path / "add.py"
    marker = tmp_path / "live.json"
    add.write_text("import pathlib,sys; pathlib.Path(sys.argv[1]).write_text(pathlib.Path(sys.argv[-1]).read_text())\n",
                   encoding="utf-8")
    remove = tmp_path / "remove.py"; remove.write_text("pass\n", encoding="utf-8")
    return {"kind": "xray-reality", "persistent_config": str(config_path), "writes_enabled": writes,
            "inbound_tag": "vless-reality", "flow": "xtls-rprx-vision",
            "test_command": [sys.executable, str(validate)],
            "api_add_command": [sys.executable, str(add), str(marker)],
            "api_remove_command": [sys.executable, str(remove)],
            "journal_file": str(tmp_path / "reality-journal.json")}, config_path, marker


def test_reality_issue_validates_uuid_and_is_dry_run_by_default(tmp_path):
    cfg, config_path, _ = reality_fixture(tmp_path)
    request = {"operation": "reality_issue", "client_id": REALITY_ID, "label": "ABC123",
               "idempotency_key": "r1", "dry_run": False}
    result = execute(request, cfg)
    assert result["dry_run"] is True and result["would_change"] is True
    assert REALITY_ID not in config_path.read_text(encoding="utf-8")
    with pytest.raises(ProvisionerError, match="client id"):
        execute({**request, "client_id": "$(id)"}, cfg)
    with pytest.raises(ProvisionerError, match="label"):
        execute({**request, "label": "../owner"}, cfg)


def test_reality_issue_is_atomic_live_and_idempotent(tmp_path):
    cfg, config_path, marker = reality_fixture(tmp_path, writes=True)
    request = {"operation": "reality_issue", "client_id": REALITY_ID, "label": "ABC123",
               "idempotency_key": "r1", "dry_run": False}
    result = execute(request, cfg)
    assert result["changed"] is True and REALITY_ID not in json.dumps(result)
    document = json.loads(config_path.read_text(encoding="utf-8"))
    client = document["inbounds"][0]["settings"]["clients"][0]
    assert client == {"id": REALITY_ID, "email": "vpnpulse-ABC123", "flow": "xtls-rprx-vision"}
    assert REALITY_ID in marker.read_text(encoding="utf-8")
    assert execute(request, cfg)["replayed"] is True
    assert REALITY_ID not in (tmp_path / "reality-journal.json").read_text(encoding="utf-8")


def test_reality_inspect_returns_only_one_way_credential_references(tmp_path):
    cfg, _config_path, _marker = reality_fixture(tmp_path, writes=True)
    request = {"operation": "reality_issue", "client_id": REALITY_ID, "label": "ABC123",
               "idempotency_key": "r1", "dry_run": False}
    execute(request, cfg)
    result = execute({"operation": "inspect"}, cfg)
    assert result["persistent_checked"] is True and result["client_count"] == 1
    assert result["credential_refs"] == [hashlib.sha256(REALITY_ID.encode()).hexdigest()]
    assert REALITY_ID not in json.dumps(result)


def test_reality_live_failure_restores_persistent_config(tmp_path):
    cfg, config_path, _ = reality_fixture(tmp_path, writes=True)
    fail = tmp_path / "fail-reality.py"; fail.write_text("raise SystemExit(3)\n", encoding="utf-8")
    cfg["api_add_command"] = [sys.executable, str(fail)]
    before = config_path.read_text(encoding="utf-8")
    with pytest.raises(ProvisionerError, match="api_add_command failed"):
        execute({"operation": "reality_issue", "client_id": REALITY_ID, "label": "ABC123",
                 "idempotency_key": "r1", "dry_run": False}, cfg)
    assert config_path.read_text(encoding="utf-8") == before
