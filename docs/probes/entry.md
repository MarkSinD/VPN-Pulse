# Entry probe ("from abroad", every transport)

`deploy/probe-entry/vpn-pulse-probe-entry` checks one VPN entry from a host outside the members'
country, through each transport the entry offers, and passes a transport only when an HTTPS echo
answers with the **exit** address:

| Check in the report | Transport | Fails when |
|---|---|---|
| `handshake` | AmneziaWG: a probe peer in a network namespace whose only route is the tunnel; DNS through the server's own resolver | the entry, AWG, the resolver or the exit is down, or traffic leaves from the entry address |
| `https` | VLESS over XHTTP/TLS through a local Xray client | nginx, Xray, the certificate or the exit is down |
| `tcp` | VLESS over Reality through a local Xray client | Xray or the exit is down |

Error codes name the transport and the reason: `NO_ANSWER`, `WRONG_EXIT`, `LEFT_FROM_ENTRY`,
`TUNNEL_SETUP_FAILED`, `CLIENT_START_FAILED`. The report goes to `POST /api/v1/probe/reports` as an
`abroad` probe; any failed check makes that observation a failure, and the server becomes
`degraded`. The administrator is told after `monitoring.quiet_notice_seconds` (default 600) of
continuous degradation, so short spells stay quiet.

## Setting it up

- Binaries: `xray`, `awg` and `amneziawg-go` of the same releases as the entry, checked by hash.
- Credentials of its own: an AWG peer outside the address pool the site hands out, and an Xray
  client with its own label, both added through the VPN host helper. They never belong to a member.
- `/etc/vpn-pulse-probe-entry/config.json` (0600): `api_url`, `token_file`, `target`, `entry_ip`,
  `expected_exit_ip`, `echo_url`, the three binary paths, `awg` (`setconf`, `address`, `dns`) and
  `xray` (`main`, `backup`: client configs whose inbounds the probe replaces with its own SOCKS).
- `vpn-pulse probe enroll abroad --via <server>` on the application host, then
  `vpn-pulse-probe-entry enroll CODE`; a systemd timer every two minutes. `--dry-run` prints the
  three results without reporting.

Running it on the application host keeps the probe API off the public site; it adds a connection
from that host to the entry, of the same kind the issuing helper already makes.
