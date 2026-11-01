# Security policy

VPN Pulse observes VPN servers and lets authorized Telegram group members issue and revoke one
profile per enabled server. Client private keys are generated in the Mini App and never leave the
device. The backend applies only the public peer through a constrained provisioner and returns
one-time configuration material for immediate delivery. Because this service sits on an access
control boundary, we treat security reports seriously.

## Reporting a vulnerability

Please **do not** open a public issue for security problems.

Use GitHub's private vulnerability reporting on this repository
("Security" → "Report a vulnerability"). Include: affected component (API, Mini App, probe,
collector, installer), a reproduction, and the impact you see. You will get an acknowledgement
within 7 days and a status update within 30 days.

## Scope

In scope:

- authentication of Telegram `initData` and session handling (`/sessions`);
- role separation — a member must never receive administrator fields;
- membership, grants, profile ownership, address allocation and revoke lifecycle;
- one-time profile delivery and the rule that client private keys/configuration contents are never persisted;
- the SSH forced-command provisioner, including input validation, rollback and server selection;
- probe enrollment codes and tokens, report idempotency and rate limits;
- analytics ingestion (allowlist, no identity, no free text);
- installer and CLI (planned) — secret handling, file permissions, redaction in logs;
- unauthorized VPN-server mutation or disclosure of infrastructure details outside the owning
  member's one-time profile response.

Out of scope: the VPN protocols themselves (AmneziaWG, Xray), Telegram, and third-party
hosting providers.

## Design commitments

- Monitoring collectors are read-only and run as a dedicated unprivileged helper.
- Profile changes pass through a forced-command provisioner that accepts only validated issue,
  revoke and inspect operations for configured servers.
- Operator secrets live in files with `0600` permissions, never in the repository, logs or the UI.
- Client private keys are generated only in the browser. Private keys, preshared keys and rendered
  profiles are never persisted or logged; one-time responses use `Cache-Control: no-store`.
- Monitoring responses contain no IPs, domains, ports, hostnames or raw error text. The required
  endpoint and peer material are disclosed only in the owning member's one-time profile flow.
- Every profile operation is bound to its member, active grant and server policy; lifecycle jobs
  may complete only after the remote mutation succeeds or is conclusively replayed.
- Probe tokens are per device and revocable; enrollment codes are single-use and expire.
- Product analytics carry an allowlist of properties and no Telegram identifiers.

See [docs/privacy.md](docs/privacy.md) and [docs/architecture.md](docs/architecture.md).
