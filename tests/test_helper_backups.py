"""Helper backups: one copy per change, even within a second; a failed cleanup is reported."""
import base64
from pathlib import Path

from realhelper import RealHelper
from vpnpulse import provisioner as P


def issue(helper, i):
    key = base64.b64encode(bytes([i + 1]) * 32).decode()
    return P.execute({"operation": "issue", "public_key": key, "allowed_ip": f"192.0.2.{i + 1}/32",
                      "idempotency_key": f"browser:backup-{i:03d}", "dry_run": False}, helper.config)


def test_two_changes_within_one_second_keep_two_copies(tmp_path, monkeypatch):
    helper = RealHelper(tmp_path)
    issue(helper, 0)
    issue(helper, 1)
    assert len(list(tmp_path.glob("awg0.conf.bak-*"))) == 2


def test_a_failed_cleanup_is_reported_and_the_change_still_applies(tmp_path, monkeypatch):
    helper = RealHelper(tmp_path)
    for i in range(25):
        (tmp_path / f"awg0.conf.bak-202601{i + 1:02d}T000000Z").write_text("old", encoding="utf-8")
    real_unlink = Path.unlink

    def refuse(self, *args, **kwargs):
        if ".bak-" in self.name:
            raise PermissionError()
        return real_unlink(self, *args, **kwargs)
    monkeypatch.setattr(Path, "unlink", refuse)
    result = issue(helper, 0)
    assert result["ok"] is True and result["changed"] is True and result["backup_cleanup"] == "failed"
    assert len(helper.live()) == 1
