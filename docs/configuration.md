# Configuration

The public configuration file is `config.yaml`, validated against
[`contracts/config.schema.json`](../contracts/config.schema.json). A complete example is
[`contracts/config.example.yaml`](../contracts/config.example.yaml). **Secrets are never in this
file** — the Telegram bot token, collector keys and probe tokens live in separate files with
`0600` permissions (see [privacy.md](privacy.md)).

Validation errors name the JSON path and the rule that failed; the service refuses to start on
an invalid file. Changing the file requires a restart of the API and the collector.

[Русская версия](configuration.ru.md)

## Self-service access switches

The optional `access` block and each `servers[].access` block are circuit breakers for profile
management. Every switch defaults to off when the block is absent. Turn them on only after the
member registry, grants, provisioner and private address-pool map are configured and tested.
Address pools, SSH hosts, key paths and provisioner commands are private deployment data and never
belong in this public file. Setting `maintenance: true` stops new operations for one server without
changing existing VPN peers.

## `version`

| Field | Type | Default | Notes |
|---|---|---|---|
| `version` | const `1` | — | schema version of the file |

## `app`

| Field | Type | Default | Notes |
|---|---|---|---|
| `default_language` | `ru` \| `en` | — | the language the Mini App opens in, the bot answers in and the notifications use; a visitor's own choice (the switch in the header) is remembered on their device. The phone's or Telegram's language setting is not consulted |
| `languages` | list of `ru` \| `en` | — | enabled languages; the UI switch shows only these |
| `timezone` | IANA name | `UTC` | used for event grouping and note expiry display |
| `admin_contact_url` | `https://t.me/…` | — | target of the "Contact administrator" button; omit to hide the button |
| `public_url` | `https://…` | — | where the Mini App is served (`https://<domain>/app/mvp.html`); the bot's `/start` button points here |

## `storage` (optional)

| Field | Type | Default | Notes |
|---|---|---|---|
| `database` | path | `./vpnpulse.sqlite3` | the SQLite file shared by the API and `vpn-pulse run`; `vpn-pulse init` creates it |
| `collectors_file` | path | — | the private collectors map ([`contracts/collectors.schema.json`](../contracts/collectors.schema.json)): hosts, users, key and pinned-host-key paths; `vpn-pulse collector keygen` writes `secrets/collectors.yaml` and sets this field. Relative paths are resolved from the config file's directory |

## `telegram` (optional)

Without this block `vpn-pulse run` prints the messages it would send instead of delivering them.

| Field | Type | Default | Notes |
|---|---|---|---|
| `bot_token_file` | path | — | a `0600` file holding the bot token; the token itself is never in `config.yaml` |
| `group_chat_id` | string or integer | — | the members' chat: confirmed outages and recoveries |
| `open_url` | `https://t.me/…` | — | the link a button under every bot message opens. Telegram allows a Web App button only in private chats, so a channel needs the app's direct link (`t.me/<bot>/<app>`, created in BotFather); without the field there is no button |
| `admin_chat_id` | string or integer | the group | unconfirmed problems and data gaps, sent silently |

## `access` (optional)

Every switch is off by default. Self-service requires the member registry, grants and issuance
switches together; private server parameters stay in `secrets/access-deployment.json`.

| Field | Type | Default | Notes |
|---|---|---|---|
| `member_registry_enabled` | boolean | `false` | keep members by protected Telegram identity and list them in Admin |
| `grants_enabled` | boolean | `false` | allow server grants and revocation |
| `issuance_enabled` | boolean | `false` | global emergency switch for profile creation |
| `preprovisioned_profiles_enabled` | boolean | `false` | enable admin/owner batches and durable Reality artifacts |
| `preprovision_new_members_enabled` | boolean | `false` | after roster rollout, prepare a durable Reality artifact for newly observed active members; keep off during owner-only rollout |
| `admin_directory_engine` | `sql_v2`, `shadow`, `python_v1` | `sql_v2` | read-only Admin query layer; `python_v1` is a temporary rollback path and never changes keys |
| `auto_grant_members` | boolean | `false` | an active Telegram group member gets grants for every available server |
| `address_quarantine_hours` | 1–720 | `24` | delay before a revoked profile address may be reused |
| `leave_grace_hours` | 0–720 | `24` | delay before automatic revocation after leaving the group |
| `orphan_profile_ttl_minutes` | 5–1440 | `30` | lifetime before cleanup when non-delivery is certain; pending/network timeouts are kept for explicit recovery |
| `pool_low_percent` | 1–50 | `10` | free-address percentage that raises an Admin warning |
| `pool_low_free_addresses` | 0–1000 | `3` | absolute free-address threshold for the Admin warning |

## `servers[]`

May be **empty** right after installation — the UI then shows "Monitoring is being set up"
and the administrator sees the next command.

| Field | Type | Default | Notes |
|---|---|---|---|
| `id` | `^[a-z][a-z0-9-]{1,63}$` | — | public id used in the API and analytics; never a hostname |
| `type` | `awg-host` \| `awg-docker` \| `hiddify` | — | which collector helper is used |
| `name.ru`, `name.en` | 1–80 chars | — | display names shown to members |
| `public_name.ru`, `public_name.en` | 1–80 chars | `name` | clear profile-issuance name |
| `purpose.ru`, `purpose.en` | 1–80 chars | — | short use case such as “Everyday use” |
| `country_code` | ISO 3166-1 alpha-2 | — | flag and country name in the UI |
| `enabled` | boolean | — | disabled servers are not collected or shown |
| `recommended_priority` | integer ≥ 0 | `0` | tie-breaker among equally confirmed servers; lower wins |
| `collector_ref` | string | — | the entry in the collectors map that reads this server (`collector-<id>` by default); no host or credential here |
| `access.issuance_enabled` | boolean | `false` | allow profile issuance on this server |
| `access.maintenance` | boolean | `false` | temporarily remove the server from issuance without disabling monitoring |

Sensitive: none of these fields is secret; the hosts and key paths behind `collector_ref` live in
the collectors map next to the secrets.

### Preprovisioned Reality artifacts

Release B is fail-closed behind `access.preprovisioned_profiles_enabled`. Automatic preparation for
newly observed active members has a second circuit breaker,
`access.preprovision_new_members_enabled`, which stays off during owner-only and confirmed-roster
rollouts. Private paths live only in `secrets/access-deployment.json`:

```json
{
  "artifact_store": {
    "enabled": true,
    "root": "/var/lib/vpn-pulse/profile-artifacts",
    "key_file": "/etc/vpn-pulse/secrets/profile-artifacts.key"
  }
}
```

The key file is base64 for exactly 32 random bytes and must be `0600`; the root is `0700` and must
not be below the web root. SQLite contains only opaque ciphertext names and integrity metadata.
Back up the key separately from the encrypted artifacts. Owner bundles use an additional one-time
recovery key that is returned once and never stored; decrypt them with
`python scripts/decrypt_owner_bundle.py`.

## `monitoring`

| Field | Type | Default | Notes |
|---|---|---|---|
| `collection_interval_seconds` | 30–3600 | `60` | how often the collector asks each server |
| `pc_target_interval_seconds` | 60–3600 | `60` | how often the PC probe tests each target |
| `probe_deadline_seconds` | 5–120 | `20` | a full check must finish within this budget |
| `quiet_notice_seconds` | integer | `600` | how long a `degraded` or «no fresh data» notice waits before it reaches the administrator; a spell that ends first is dropped, and its recovery message with it. Outage messages to the group are never held |
| `confirmations` | 2–5 | `2` | consecutive results needed to change public state |
| `freshness_seconds` | 60–3600 | `180` | evidence older than this cannot confirm `operational` |

## `retention`

| Field | Type | Default | Notes |
|---|---|---|---|
| `observations_days` | 1–30 | `7` | raw evidence |
| `aggregates_days` | 7–365 | `90` | availability and connection series |
| `events_days` | 30–730 | `180` | member-visible events |
| `analytics_raw_days` | 1–90 | `30` | product analytics before aggregation |
| `audit_days` | 30–730 | `365` | administrator actions |

## Example

```yaml
version: 1
app:
  default_language: en
  languages: [en, ru]
  timezone: UTC
  admin_contact_url: https://t.me/example_admin
storage:
  database: /var/lib/vpn-pulse/vpnpulse.sqlite3
telegram:
  bot_token_file: /etc/vpn-pulse/secrets/telegram-bot.token
  group_chat_id: "-1001234567890"
servers:
  - id: primary-vpn
    type: awg-host
    name: { ru: Основной сервер, en: Primary server }
    country_code: NL
    enabled: true
    recommended_priority: 10
    collector_ref: collector-primary
monitoring:
  collection_interval_seconds: 60
  pc_target_interval_seconds: 60
  probe_deadline_seconds: 20
  confirmations: 2
  freshness_seconds: 180
retention:
  observations_days: 7
  aggregates_days: 90
  events_days: 180
  analytics_raw_days: 30
  audit_days: 365
```
