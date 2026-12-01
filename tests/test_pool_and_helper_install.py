"""Failed attempts do not drain the pool; the helper and its installer keep their settings tidy."""
import base64
from datetime import timedelta
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from realhelper import RealHelper
from test_browser_issuing import env  # noqa: F401  (env is a fixture)
from vpnpulse import provisioner as P

ROOT = Path(__file__).parents[1]
INSTALLER = ROOT / "deploy" / "provisioner" / "install-provisioner.sh"
BASH = shutil.which("bash")
KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExampleOnlyNotARealKey000000000000000000"


def lease(db):
    return db.execute("SELECT state,quarantine_until FROM address_leases").fetchone()


@pytest.mark.parametrize("answer,immediate", [
    ({"ok": True, "changed": False}, True),
    ({"ok": True, "changed": True}, False),
    ({"ok": True}, False),
])
def test_only_an_untouched_failed_attempt_returns_its_address_at_once(env, answer, immediate):
    db, service, member, access, issuer, remote = env
    remote.issue = lambda **kw: (_ for _ in ()).throw(RuntimeError("rejected"))
    remote.revoke = lambda **kw: answer
    assert issuer.issue(member, access.add_device(member, "Phone"), "s1", "browser:pool-test")["state"] == "failed"
    state, until = lease(db)
    now = service.store.now()
    assert state == "quarantine"
    assert (until <= now.isoformat().replace("+00:00", "Z")) is immediate
    if not immediate:
        assert until >= (now + timedelta(hours=23)).isoformat().replace("+00:00", "Z")


def test_unconfirmed_removal_keeps_the_address_leased(env):
    db, service, member, access, issuer, remote = env
    remote.issue = lambda **kw: (_ for _ in ()).throw(RuntimeError("rejected"))
    remote.revoke = lambda **kw: {"ok": True, "changed": False}
    remote.inspect = lambda **kw: {"ok": True, "live_checked": False}
    assert issuer.issue(member, access.add_device(member, "Phone"), "s1", "browser:pool-test")["state"] == "needs_review"
    assert lease(db)[0] == "leased"


def test_helper_keeps_only_its_twenty_newest_backups(tmp_path, monkeypatch):
    helper = RealHelper(tmp_path)
    foreign = [tmp_path / "awg0.conf.bak-manual", tmp_path / "other.conf.bak-20200101T000000Z"]
    for path in foreign:
        path.write_text("keep", encoding="utf-8")
    stamps = iter(f"2026010{d}T0000{s:02d}Z" for d in range(1, 4) for s in range(10))
    real = P._backup_target
    monkeypatch.setattr(P, "_backup_target", lambda config, value, stamp: real(config, value, next(stamps)))
    keys = []
    for i in range(25):
        key = base64.b64encode(bytes([i + 1]) * 32).decode()
        keys.append(key)
        helper.issue(server_id="s1", public_key=key, address=f"192.0.2.{i + 1}/32",
                     idempotency_key=f"browser:backup-{i:03d}")
    own = sorted(p.name for p in tmp_path.glob("awg0.conf.bak-2*"))
    assert len(own) == 20 and own[0] == "awg0.conf.bak-20260101T000005Z"
    assert all(path.exists() for path in foreign)


def posix(path):
    text = str(path).replace("\\", "/")
    return "/" + text[0].lower() + text[2:] if len(text) > 1 and text[1] == ":" else text


def install(tmp_path, *args, dry=True):
    env = {**os.environ, "PYTHON": sys.executable.replace("\\", "/"),
           "VPN_PULSE_PROVISIONER_CONFIG": str(tmp_path / "config.json")}
    return subprocess.run([BASH, str(INSTALLER), "--public-key", KEY, "--kind", "awg-host",
                           "--config", "/etc/amnezia/amneziawg/awg0.conf", *(["--dry-run"] if dry else []), *args],
                          capture_output=True, text=True, env=env, timeout=60)


@pytest.mark.skipif(BASH is None, reason="bash is not available")
def test_installer_dry_run_shows_awg_path_and_managed_subnet(tmp_path):
    awg = tmp_path / "awg"
    awg.write_text("", encoding="utf-8")
    result = install(tmp_path, "--awg-bin", posix(awg), "--managed-subnet", "10.8.1.0/24")
    assert result.returncode == 0, result.stderr
    # Git Bash may hand the path to a Windows Python as C:/...; compare the tail.
    assert f"{tmp_path.name}/awg; managed_subnet=10.8.1.0/24" in result.stdout


@pytest.mark.skipif(BASH is None, reason="bash is not available")
def test_installer_keeps_previous_values_when_options_are_omitted(tmp_path):
    awg = tmp_path / "awg"
    awg.write_text("", encoding="utf-8")
    (tmp_path / "config.json").write_text(json.dumps({
        "kind": "awg-host", "live_command": [posix(awg), "set", "awg0"],
        "managed_subnet": "10.8.1.128/25"}), encoding="utf-8")
    result = install(tmp_path)
    assert result.returncode == 0, result.stderr
    assert f"awg_bin={posix(awg)}" in result.stdout and "managed_subnet=10.8.1.128/25" in result.stdout


@pytest.mark.skipif(BASH is None, reason="bash is not available")
@pytest.mark.parametrize("args,message", [
    (("--awg-bin", "awg"), "usage"),
    (("--awg-bin", "/no/such/awg"), "awg binary not found"),
    ((), "awg binary not found"),  # the default /usr/bin/awg is absent on the test machine
    (("--managed-subnet", "10.8.1.1/24"), "managed-subnet"),
])
def test_installer_rejects_a_bad_awg_path_or_subnet(tmp_path, args, message):
    if not args and Path("/usr/bin/awg").exists():
        pytest.skip("awg is installed here")
    awg = tmp_path / "awg"
    awg.write_text("", encoding="utf-8")
    extra = ("--awg-bin", posix(awg)) if args and args[0] == "--managed-subnet" else ()
    result = install(tmp_path, *args, *extra)
    assert result.returncode != 0 and message in result.stderr


@pytest.mark.skipif(BASH is None, reason="bash is not available")
def test_installer_dry_run_works_without_reading_the_previous_file(tmp_path):
    awg = tmp_path / "awg"
    awg.write_text("", encoding="utf-8")
    (tmp_path / "config.json").mkdir()  # unreadable like a root-only 0600 file for a normal user
    result = install(tmp_path, "--awg-bin", posix(awg), "--managed-subnet", "10.8.1.0/24")
    assert result.returncode == 0, result.stderr
    assert "managed_subnet=10.8.1.0/24" in result.stdout and "unreadable" in result.stderr


@pytest.mark.skipif(BASH is None, reason="bash is not available")
def test_installer_accepts_the_config_path_override_only_in_a_dry_run(tmp_path):
    result = install(tmp_path, dry=False)
    assert result.returncode == 2 and "only with --dry-run" in result.stderr


@pytest.mark.skipif(BASH is None, reason="bash is not available")
def test_installer_keeps_the_xray_block_unless_asked_to_remove_it(tmp_path):
    """Review finding 2: losing the block silently would make every Xray removal fail."""
    awg = tmp_path / "awg"
    awg.write_text("", encoding="utf-8")
    (tmp_path / "config.json").write_text(json.dumps({
        "kind": "awg-host", "live_command": [posix(awg), "set", "awg0"], "managed_subnet": "10.8.1.0/24",
        "xray": {"persistent_config": "/etc/xray.json", "inbound_tags": ["a"]}}), encoding="utf-8")
    assert "xray=keep" in install(tmp_path).stdout
    assert "xray=none" in install(tmp_path, "--remove-xray").stdout
    assert "xray=new" in install(tmp_path, "--xray-config", "/etc/x.json", "--xray-tags", "a,b").stdout
