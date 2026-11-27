# Provisioner boundary

Install this command for a dedicated account with an `authorized_keys` forced command. The account
must not have an interactive shell or share the read-only collector key. The root-owned
`/etc/vpn-pulse-provisioner/config.json` selects fixed persistent paths and starts with
`"writes_enabled": false`.

SSH input is one JSON object on stdin. The only accepted command is exactly
`vpn-pulse-provisioner`; paths, interfaces and shell fragments are rejected. R-39 supports
`inspect`, dry-run and atomic `issue`/`revoke`. Live writes require `writes_enabled: true`; every
change is locked, backed up, applied to persistent config and optional `clientsTable`, applied live,
read back and journaled by idempotency key. A failed apply restores persistent files. Start with
false and enable one server only after its inspect and owner test pass.

```json
{
  "kind": "awg-host",
  "persistent_config": "/path/chosen-by-the-owner",
  "clients_table": null,
  "live_command": ["awg", "set", "awg0"],
  "writes_enabled": false
}
```

For a Docker server use host-visible mounted paths, set `container`, and use a fixed command such as
`["docker", "exec", "vpn-container", "awg", "set", "awg0"]`. The provisioner copies the temporary
0600 PSK file into that container and deletes both copies after apply. The container name and every
command element are root-owned configuration; request JSON can never select a path or command.

`install-provisioner.sh` writes this file. For `awg-host` pass `--awg-bin` with the absolute path of
the host `awg` binary (default `/usr/bin/awg`; the file must exist) and `--managed-subnet` with the
IPv4 network the helper may issue from. A repeated installation without these two options keeps their
previous values; every other option, including `--enable-writes`, must be given again. `--dry-run`
prints the values it would write. Before every change the helper copies
the persistent file to `<file>.bak-<UTC stamp>` and keeps only its 20 newest copies; other files in
that directory are never touched.

Inspect responses contain no private keys or PSKs, but they are operator data, not public output:
counts, public-key fingerprints and scoped peer IDs, each peer's allowed IPs, the client label and
creation date from `clientsTable`, live traffic counters and the latest handshake time. Do not write
them to shared logs. A change response may carry `"backup_cleanup": "failed"` when old backups could
not be removed; the change itself succeeded. Issue returns the newly generated
PSK once to the application for client delivery; it is not written to logs or the application DB.
