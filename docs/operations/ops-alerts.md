# Owner alerts and the blocking journal

Server monitoring sees the servers. These checks see what it cannot: members who cannot reach the
entry from their own networks, a certificate that is about to expire, a nightly backup that did not
happen, an address pool that is running out.

## The members' connection check

The account has «Check the connection». The page is served only after sign-in, because it names the
entry; the public script `web/account/check.js` names nothing. With the VPN off, the browser opens
the entry's two TLS ports (XHTTP and Reality) from the member's own network; the result and the
network kind the member chose (mobile or home) are stored, **never an address**. A check that arrives
from one of `access.exit_addresses` came through the VPN and is shown as «working». UDP (AmneziaWG)
cannot be tested from a web page.

## `vpn-pulse ops check`

Run it from `deploy/systemd/vpn-pulse-ops.timer` (every five minutes, as the service user). It sends to
`telegram.admin_chat_id`, never to the group, and repeats the same alert only after an interval:

| Alert | When | Repeats after |
|---|---|---|
| `reachability` | at least `ops.reachability_members` (2) members failed from their own networks within `ops.reachability_minutes` (30) | 1 hour |
| `reachability:main`, `reachability:backup` | at least `ops.reachability_members` members reached one port of the entry but not the other within `ops.reachability_minutes`: that transport may be filtered | 1 hour |
| `cert:<server>` | the certificate on the entry's XHTTP port expires within `ops.cert_days` (30), or cannot be checked | 1 day |
| `backup` | the file `ops.backup_stamp` is older than `ops.backup_max_hours` (26) or missing; the backup script touches it after a successful upload | 6 hours |
| `pool` | free addresses of the browser server at or below `access.pool_low_free_addresses` | 1 day |

`--dry-run` prints the alerts without sending.

## `vpn-pulse journal`

Blocking evidence of the last `--days` (14): failed checks from abroad as intervals with their error
codes, members' own checks per hour (counts, never who), and the alerts that were sent. `--json` for
the raw list.
