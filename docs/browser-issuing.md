# First profile in a browser

The owner sends one HTTPS link privately. The link opens a local sign-in page. Its fragment stays
in the browser until the visitor chooses Sign in. One invitation lasts seven days and creates one
revocable 90-day member session. A new browser needs a new invitation. The same session can download
the same encrypted profile again. Send each person their own link.

## Links through the bot

Set `access.browser_account_origin` to the public HTTPS origin of the account (with
`browser_server_id` and the member registry). Then `/start` in a private chat with the bot asks
Telegram whether the person is in the configured group or channel. A member gets a one-time account
link in that chat, without a link preview and with forwarding protected. A new link revokes the
member's unused older links, including ones the owner created, and a member gets at most five links a
day, the owner's included; a link Telegram did not deliver is deleted and does not count. The member
needs access to the selected server: enable `grants_enabled` and `auto_grant_members` or grant it
by hand, otherwise the member gets the neutral text. Anyone else, a banned member, and everyone while
Telegram cannot answer get the same neutral text without the account address. One person gets one
Telegram question per 30 seconds. A person the registry does not know is stored only when Telegram
confirms the membership, and in this mode the bot records no `/start` contacts. The answer follows
the membership rules below and is dated when Telegram was asked: a leave or a ban of a known member is
recorded, and the bot never lifts a ban. The Mini App button is not shown in this mode,
so `app.public_url` is not needed. The bot must be an administrator of the channel to see joins and leaves.
With the member registry but neither `browser_account_origin` nor `app.public_url`, the bot records joins
and leaves from Telegram updates, stores nobody on `/start` and answers it with the neutral text, for
example before the account opens.

## Owner commands

Run these commands on the application host as the service user (`vpn-pulse` with the standard
installer), never as root: a command run as root creates SQLite `-wal`/`-shm` files that the service
can no longer write. Use the normal service configuration and the exact member ID from the directory.
The credential appears only in invite-create output.

```text
sudo -u vpn-pulse vpn-pulse account find <support-code-or-name> --config <config>
sudo -u vpn-pulse vpn-pulse account invite-create <member-id> https://example.invalid --config <config>
sudo -u vpn-pulse vpn-pulse account invite-list <member-id> --config <config>
sudo -u vpn-pulse vpn-pulse account invite-revoke <invitation-id> --config <config>
sudo -u vpn-pulse vpn-pulse account devices <member-id> --config <config>
sudo -u vpn-pulse vpn-pulse account device-revoke <member-id> <device-id> --config <config>
sudo -u vpn-pulse vpn-pulse account sessions-revoke <member-id> --config <config>
sudo -u vpn-pulse vpn-pulse access import-member --telegram-id <id> --name <name> --config <config>
```

## Membership

Select one AWG entry using `access.browser_server_id`. Set `access.browser_device_limit` (default 3).
Enable member registry, grants, global issuance and server issuance. Disable maintenance and
admin-only issuance for this entry. Enable auto-grant for group members or create an active grant.
The selected AWG entry issues new profiles through the device flow. Other Mini App entries keep their
existing issuance mode.

Keep the bot identity key stable. Sign-in, issuance and download ask Telegram directly, and so does
any account request from a member stored as out of the group. The answer goes through the same rules
as a bot event: a leave blocks access at once and removes peers after `access.leave_grace_hours`; a ban
removes peers and ends sessions at once. A fresh "member" answer restores a member who left and cancels
the pending removal, also while it is running. An unavailable check keeps the stored state.
The API and the bot may write at the same time: a site answer is applied only if nothing (such as a
ban from the bot) was recorded while Telegram was asked, and it is dated when Telegram was asked. A
bot leave or return older than the newest recorded leave, ban or return is kept in the journal without
changing access; a ban is always applied, since a later unban reaches the bot after it. The bot
acknowledges a membership update only after it is written: a busy database or a disk error makes it
fetch the update again.
The site never lifts a ban, and a Mini App login never undoes a recorded leave or ban; only a bot event
or `vpn-pulse access import-member`, which always records the return, can. A suspended or revoked grant
also blocks delivery.

## Deployment file

Use the existing private access deployment file. Configure `artifact_store.enabled/root/key_file`,
the bounded SSH provisioner and its pinned host key using the existing transport. The server entry needs
`addresses` (individual IPv4 host CIDRs), `ula_prefix` (a prefix inside `fc00::/7` with at least 32 host
bits), `endpoint_revision`, `endpoint`, `server_public_key` and `dns` (a list). Under `profile` supply
`MTU, Jc, Jmin, Jmax, S1, S2, S3, S4, H1, H2, H3, H4, HeaderProtectionKey, ContentPaddingAddition,
allowed_ips, persistent_keepalive`. Use the actual interface settings.

IPv6 always goes into the tunnel. `ula_prefix` is required and `allowed_ips` must contain both
`0.0.0.0/0` and `::/0`; otherwise issuance stops with `INVALID_CONFIG_ULA_PREFIX` or
`INVALID_CONFIG_ALLOWED_IPS` before the VPN host is contacted. The attachment's IPv6 address (the ULA
prefix combined with the IPv4 address) exists only so the client sends its IPv6 traffic into the tunnel
instead of past it on dual-stack networks. Only IPv4 is leased and sent to the helper: the server peer has
one IPv4 address, tunnelled IPv6 is dropped on the server, and the server needs no IPv6 routing.

```json
{
  "servers": {
    "primary-vpn": {
      "addresses": ["192.0.2.10/32", "192.0.2.11/32"],
      "ula_prefix": "fd00:0:0:1::/64",
      "endpoint": "entry.example.invalid:51820",
      "endpoint_revision": "2026-11-26",
      "server_public_key": "<base64 server public key>",
      "dns": ["192.0.2.53"],
      "profile": {
        "MTU": 1280, "Jc": 4, "Jmin": 40, "Jmax": 70,
        "S1": "<S1>", "S2": "<S2>", "S3": "<S3>", "S4": "<S4>",
        "H1": "<H1>", "H2": "<H2>", "H3": "<H3>", "H4": "<H4>",
        "HeaderProtectionKey": "<key>", "ContentPaddingAddition": "0-16",
        "allowed_ips": ["0.0.0.0/0", "::/0"], "persistent_keepalive": 25
      }
    }
  }
}
```

## Changing the port or other server parameters

1. Apply the new parameters on the VPN host (port, obfuscation values, DNS) and check them there.
2. Put the same values into the server entry and set a new `endpoint_revision`.
3. Restart the API. Nothing changes on the VPN host and no peer is touched.
4. Ask people to open the account and download the file again. The account shows "Settings changed.
   Download the file again" for every device that has not taken the new version yet.

A changed `endpoint_revision` makes the site build a new file version from the stored private key,
PSK and address with the new parameters. The old version stays until the new one is committed, two
simultaneous requests produce one version, repeated downloads return the same bytes, and removal
deletes every version. If the file is missing, damaged or bound to another key, the download explains
that disconnecting and re-adding the device gives a new file; an invalid server entry, a temporary
read error, a disk or database error only asks to try later.

## The account site

The browser site requires HTTPS, local assets and one API process. Serve it on its own neutral domain
with `deploy/caddy/vpn-pulse-account.caddy`: that domain passes only `/account`, `/account/*` and
`/api/v1/browser/*`, sends `/` to `/account/` and answers 404 to everything else, including the Mini App.
Before sign-in the page shows only neutral sign-in texts; the remaining texts come from
`/api/v1/browser/strings/{language}` with the session. The API process serves no interactive
documentation; `contracts/openapi.yaml` is the contract. Keep reverse-proxy and application body/cookie
logging disabled.

The sign-in page asks to open the link in Chrome or Safari rather than inside a messenger: the link
works once and in-app browsers often cannot save the file. After sign-in the instructions start with
installing AmneziaVPN at the minimum version AmneziaWG 3.1 files need
(`MIN_APP_VERSION` in `src/vpnpulse/api/browser.py`). `access.browser_app_links` (`android`, `iphone`, `windows`,
https only) adds store links there. A browser that follows the file link and gets 401, 403, 404, 429 or
503 sees a short page in its language with a link back to the account; API clients get JSON.

## VPN host helper

On the VPN host the fixed helper needs its persistent configuration, live mutation command and
`inspect_command` returning the AWG interface dump. Install it with
`deploy/provisioner/install-provisioner.sh`; for `awg-host` pass `--awg-bin` (absolute path, default
`/usr/bin/awg`) and `--managed-subnet` (the IPv4 network of `addresses`). A repeated installation keeps
these two values when they are omitted; every other option, including `--enable-writes`, must be given
again. `--dry-run` prints what it would write and works without read access to the old file. The helper
keeps its 20 newest backups of the persistent file. Install the matching helper before enabling
issuance. Preserve the SQLite DB, encrypted artifact directory and separate encryption key in the same
recoverable backup generation.

## Xray clients per device (XHTTP and Reality)

An AWG host that also runs Xray with an XHTTP and a Reality inbound can give each device a VLESS
client beside its AWG peer. One UUID per device serves both inbounds. The account shows the button
after the device's AWG file is ready, and returns two links (`/devices/{id}/links`): XHTTP as `main`,
Reality as `backup`. The public account script names neither protocol.

- **Deployment file.** The server entry gets an `xray` block; links are built from it on every
  request, so changing a port or the name needs no new client:

  ```json
  "xray": {"host": "vpn.example.org",
           "xhttp": {"port": 443, "path": "/<random path>/", "mode": "stream-up"},
           "reality": {"port": 8447, "public_key": "<x25519 public key>", "short_id": "<hex>",
                       "flow": "xtls-rprx-vision-udp443"}}
  ```

- **VPN host.** Xray needs its API on loopback with the HandlerService
  (`"api": {"tag": "api", "listen": "127.0.0.1:10085", "services": ["HandlerService"]}`). Install the
  helper with `--xray-config /etc/vpn-v3/xray-server.json --xray-tags user-xhttp,user-reality
  --xray-flow user-reality=xtls-rprx-vision`. The helper writes the client into both inbounds of the
  file (owner and group kept), adds it to the running Xray and checks with `xray api inbounduser`.
  Xray's own `adu`/`rmu` exit 0 even when nothing changed, so their exit code is never trusted.
- **Secrets.** The UUID exists only in the encrypted artifact store and on the VPN host. The
  database keeps a one-way reference and a neutral label (`vpnpulse-d-…` as the Xray "email").
- **Removal.** Removing the device, a ban or a leave after the grace removes the client from the
  file and from the running Xray. An unreachable host leaves the client `removing`; the background
  pass finishes it, and the leave job stays open until no client is live.
- **Subscription.** Each device with a client also has a subscription address
  (`/api/v1/browser/feed/<token>`, under the same path the account site already proxies). Xray clients
  such as Happ add it once and refresh it every hour (`profile-update-interval: 1`); it lists the XHTTP
  and the Reality link. After a removal, a ban or a leave it answers an empty list, so the client drops
  the servers on its next refresh. The account shows the address, a copy button and an SVG QR code
  (`segno`, rendered on the server: the account's CSP admits images from its own origin only). The token
  is a bearer secret: the database keeps its sha256; the token itself sits encrypted in the artifact
  store. `access.feed_title` sets the title shown in the client (default `Connection`; a title outside
  printable ASCII is sent as `base64:` of its UTF-8). The subscription is empty as soon as the member is
  out of the group, also during the leave grace in which the AWG peer still works: a client that
  refreshes then stops offering the servers. One API process is assumed (the token is created under the
  in-process device lock).
- **Return to the group.** Unlike the AWG peer, which a member who comes back within the grace keeps,
  the Xray client is removed when the leave is due; the member asks for the links again.

## The account as a Telegram Mini App

The bot's reply to `/start` carries the one-time link and a button that opens the same account
inside Telegram (`web_app` with the account URL, never the link's secret). Telegram passes signed
launch data in the fragment (`#tgWebAppData=…`); the page sends it to `POST /api/v1/browser/telegram`,
which checks the signature with the bot token (at most ten minutes old, each copy once), takes only a
known member who is still in the group, and sets the usual account session cookie (an account session,
never one of the main app). Strangers are not stored; an open session is reused.

- Inside Telegram a file often cannot be saved, so the page offers «Open in the browser»: a one-time
  link (`POST /handoff`, five a day, counted apart from the bot's links; only the newest one works).
- The page shows one status word for the account's server (`GET /status`: working, partly working,
  not working, no fresh data) and help for AmneziaVPN, the subscription client, what to do when it stops
  working, and an honest line about mobile whitelists.
- Telegram Web (in a desktop browser) embeds Mini Apps in a cross-site frame where the session cookie
  is not kept; there the one-time link in the message is the way in. The Telegram apps use their own
  web view and work.
- The older Mini App (`web/src`, status and administration) is not published on the account domain:
  its build inlines every text, which would name the service to any visitor.

## Failure and removal

The site generates a client X25519 pair. The helper supplies the PSK. Attachment publication commits
after encrypted storage. The UI can repeat a download without creating a peer. If provisioning or storage
fails after reservation, the worker removes the public key and verifies absence on disk and in the
interface. Confirmed failure quarantines the address and permits another attempt; when the helper reports
that it changed nothing (`changed: false`) and the peer is absent from both places, the address is
reusable at once. While removal is uncertain the operation is `needs_review`, the file stays unavailable
and the address stays reserved.

The API worker revisits unfinished operations on startup and every minute. It also checks lifecycle
jobs and reconciles registry, file and interface. Every remote change locks only its own device:
sign-in, the device list, downloads and operation status never wait for the VPN host, and removing a
device in the account handles only that device. Lifecycle removal handles each device on its own and has
no attempt limit; the pause grows to 60 minutes, and a job interrupted by a restart is picked up again on
startup or after ten minutes. A return to the group stops it; a later leave starts its own job with its
own grace, and an unconfirmed removal from the earlier leave waits for that grace too. Old duplicate
jobs of one member are merged. If the member returns while a removal is unconfirmed, the worker inspects the server: a peer
still present in both the file and the interface is kept with its profile and file, and a peer already
gone is removed for good, so that device needs a new file. Reality profiles have no removal path and do
not hold up AWG removal. The
allocator reuses addresses after quarantine expiry. For a stuck removal check the configured helper,
interface dump and persistent file; restore connectivity and allow the worker to retry. Do not release
the lease manually. A revoked device immediately loses download access, including while its peer removal
is pending.

## Rollback

Close new issuance, let pending removals finish, and revoke browser devices before taking the worker
offline. Removing browser access alone does not remove live peers. Restore the previous application
and matching pre-migration backup together if a schema rollback is necessary (migrations 0014 and 0015
belong to this feature). A DB restore does not roll back the VPN host; compare the host and registry
before reopening access.
