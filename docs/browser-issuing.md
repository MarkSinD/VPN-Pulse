# First profile in a browser

The owner sends one HTTPS link privately. The link opens a local sign-in page. Its fragment stays
in the browser until the visitor chooses Sign in. One invitation lasts seven days and creates one
revocable 90-day member session. A new browser needs a new invitation. The same session can download
the same encrypted profile again. Send each person their own link.

## Owner commands

Run these commands locally on the application host with the normal service configuration.
Use the exact member ID from the directory. The credential appears only in invite-create output.

```text
vpn-pulse account find <support-code-or-name> --config <config>
vpn-pulse account invite-create <member-id> https://example.invalid --config <config>
vpn-pulse account invite-list <member-id> --config <config>
vpn-pulse account invite-revoke <invitation-id> --config <config>
vpn-pulse account devices <member-id> --config <config>
vpn-pulse account device-revoke <member-id> <device-id> --config <config>
vpn-pulse account sessions-revoke <member-id> --config <config>
```

## Configuration

Select one AWG entry using `access.browser_server_id`. Set `access.browser_device_limit` (default 3).
Enable member registry, grants, global issuance and server issuance. Disable maintenance and
admin-only issuance for this entry. Enable auto-grant for group members or create an active grant.
The selected AWG entry issues new profiles through the device flow. Other Mini App entries keep their existing issuance mode.
Keep the bot identity key stable. A positive online check confirms group membership; an unavailable
check uses the stored state. A recorded leave, ban, suspended or revoked grant blocks delivery.

Use the existing private access deployment file. Configure `artifact_store.enabled/root/key_file`,
the bounded SSH provisioner and its pinned host key using the existing transport. The server entry needs
`addresses` (individual IPv4 host CIDRs), `endpoint_revision`, `endpoint`, `server_public_key`, `dns`
(a list), and optionally `ula_prefix` (a ULA prefix with at least 32 host bits). Under `profile` supply
`MTU, Jc, Jmin, Jmax, S1, S2, S3, S4, H1, H2, H3, H4, HeaderProtectionKey, ContentPaddingAddition,
allowed_ips, persistent_keepalive`. Use the actual interface settings. Only IPv4 is leased and sent to
the helper. An optional derived IPv6 address in the attachment requires separately verified IPv6 routing
on the VPN host before enabling it.

On the VPN host the fixed helper needs its persistent configuration, live mutation command and
`inspect_command` returning the AWG interface dump. `managed_subnet` optionally restricts issue addresses.
Install the matching helper before enabling issuance. The browser site requires HTTPS, local assets and
one API process. Keep reverse-proxy and application body/cookie logging disabled. Preserve the SQLite DB,
encrypted artifact directory and separate encryption key in the same recoverable backup generation.

## Failure and removal

The site generates a client X25519 pair. The helper supplies the PSK. Attachment publication commits
after encrypted storage. The UI can repeat a download without creating a peer. If provisioning or storage
fails after reservation, the worker removes the public key and verifies absence on disk and in the
interface. Confirmed failure quarantines the address and permits another attempt. While removal is
uncertain the operation is `needs_review`, the file stays unavailable and the address stays reserved.

The API worker revisits unfinished operations on startup and every minute. It also checks lifecycle
jobs and reconciles registry, file and interface. The allocator reuses addresses after quarantine expiry.
For a stuck removal check the configured helper, interface dump and persistent file; restore connectivity
and allow the worker to retry. Do not release the lease manually. A revoked device immediately loses
download access, including while its peer removal is pending.

## Rollback

Close new issuance, let pending removals finish, and revoke browser devices before taking the worker
offline. Removing browser access alone does not remove live peers. Restore the previous application
and matching pre-migration backup together if a schema rollback is necessary. A DB restore does not
roll back the VPN host; compare the host and registry before reopening access.
