import json
import sys
from pathlib import Path

from vpnpulse import provisioner as P

HERE = Path(__file__).parent


class RealHelper:
    """Same JSON boundary as SshProvisioner._call, but executes the real helper code locally."""

    def __init__(self, tmp, subnet="192.0.2.0/24"):
        self.state = Path(tmp) / "awg-state.json"
        self.conf = Path(tmp) / "awg0.conf"
        if not self.conf.exists():
            self.conf.write_text("[Interface]\nPrivateKey = x\nListenPort = 51820\n", encoding="utf-8")
        awg = [sys.executable, str(HERE / "fake_awg.py"), str(self.state)]
        self.config = {"persistent_config": str(self.conf), "writes_enabled": True,
                       "live_command": [*awg, "set", "awg0"], "inspect_command": [*awg, "show", "awg0", "dump"],
                       "managed_subnet": subnet}
        self.offline = False
        self.calls = []

    def _call(self, request):
        self.calls.append(request["operation"])
        if self.offline:
            raise TimeoutError("provisioner timeout")
        remote = P.execute(json.loads(json.dumps(request)), self.config)
        if remote.get("ok") is not True or remote.get("dry_run") is True:
            raise RuntimeError("provisioner did not apply request")
        return remote

    def issue(self, *, server_id, public_key, address, idempotency_key):
        r = self._call({"operation": "issue", "public_key": public_key, "allowed_ip": address,
                        "idempotency_key": idempotency_key, "dry_run": False})
        if not r.get("preshared_key"):
            raise RuntimeError("provisioner omitted one-time secret")
        return {"address": address, "preshared_key": r["preshared_key"]}

    def revoke(self, *, server_id, public_key, idempotency_key):
        return self._call({"operation": "revoke", "public_key": public_key,
                           "idempotency_key": idempotency_key, "dry_run": False})

    def inspect(self, *, server_id):
        return self._call({"operation": "inspect"})

    def live(self):
        return json.loads(self.state.read_text()) if self.state.exists() else {}

    def disk(self):
        return [p.public_key for p in P.parse_awg_config(self.conf.read_text(encoding="utf-8"))]
