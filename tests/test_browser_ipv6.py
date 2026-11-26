"""IPv6 always goes into the tunnel; the server keeps one IPv4 per peer."""
import ipaddress

import pytest

from test_browser_issuing import BASE, client_for, env, login  # noqa: F401  (env is a fixture)
from vpnpulse.profile_service import ProfileServiceError


@pytest.mark.parametrize("change,code", [
    (lambda s: s.pop("ula_prefix"), "invalid_config_ula_prefix"),
    (lambda s: s.update(ula_prefix="2001:db8::/64"), "invalid_config_ula_prefix"),
    (lambda s: s.update(ula_prefix="fd00::/112"), "invalid_config_ula_prefix"),
    (lambda s: s["profile"].update(allowed_ips=["0.0.0.0/0"]), "invalid_config_allowed_ips"),
    (lambda s: s["profile"].update(allowed_ips=["::/0"]), "invalid_config_allowed_ips"),
    (lambda s: s["profile"].update(allowed_ips="0.0.0.0/1, 128.0.0.0/1, ::/0"), "invalid_config_allowed_ips"),
])
def test_incomplete_ipv6_capture_stops_before_the_vpn_server(env, change, code):
    db, service, member, access, issuer, remote = env
    change(service.deployment["servers"]["s1"])
    with pytest.raises(ProfileServiceError, match=code):
        issuer.issue(member, access.add_device(member, "Phone"), "s1", "browser:ipv6-check")
    assert not remote.issued
    assert db.execute("SELECT COUNT(*) FROM address_leases").fetchone()[0] == 0


def test_file_captures_both_families_while_the_peer_gets_only_ipv4(env):
    db, service, member, access, issuer, remote = env
    service.deployment["servers"]["s1"]["profile"]["allowed_ips"] = "0.0.0.0/0, ::/0"
    client = client_for(service)
    login(client, access, member)
    device = client.post(BASE + "/devices", json={"name": "Phone"}).json()["id"]
    assert client.post(f"{BASE}/devices/{device}/profile",
                       headers={"Idempotency-Key": "ipv6-capture"}).status_code == 201
    values = dict(line.split(" = ", 1) for line in client.get(f"{BASE}/devices/{device}/file").text.splitlines()
                  if " = " in line)
    v4, v6 = (ipaddress.ip_interface(x.strip()) for x in values["Address"].split(","))
    assert v4.version == 4 and v4.network.prefixlen == 32
    assert v6.version == 6 and v6.network.prefixlen == 128 and v6.ip in ipaddress.ip_network("fd00::/64")
    assert values["AllowedIPs"] == "0.0.0.0/0, ::/0"
    assert remote.issued == [str(v4)]
