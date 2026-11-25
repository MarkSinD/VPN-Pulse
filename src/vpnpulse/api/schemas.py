"""Response models for the read routes — the OpenAPI components as strict pydantic models.

FastAPI validates every read response against these before it leaves the process, so a read
model that drifts from contracts/openapi.yaml fails loudly instead of reaching the Mini App.
`extra="forbid"` mirrors `additionalProperties: false`; optional fields keep their `null` default
so members always receive the same keys.
"""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

State = Literal["operational", "degraded", "unavailable", "unknown"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Freshness(Strict):
    observed_at: datetime | None
    fresh_until: datetime | None
    is_stale: bool


class EvidenceSummary(Strict):
    source: Literal["collector", "pc", "mobile", "abroad", "human_activity"]
    state: State
    freshness: Freshness
    reason_code: str | None = Field(default=None, max_length=80)
    via_server_id: str | None = None


class ServerCard(Strict):
    id: str
    name: str = Field(min_length=1, max_length=80)
    country_code: str = Field(pattern=r"^[A-Z]{2}$")
    state: State
    freshness: Freshness
    recommended: bool
    uptime_24h: float | None = Field(ge=0, le=1)
    coverage_24h: float | None = Field(default=None, ge=0, le=1)
    # when the current state began, and when the last spell of trouble ended: the screens say
    # "not working for 12 min" and "failed 40 min ago" instead of a ratio nobody can read
    state_since: datetime | None = None
    last_incident_at: datetime | None = None
    sources: list[EvidenceSummary]


class AdminNote(Strict):
    id: str
    server_id: str | None = None
    text: str = Field(min_length=1, max_length=500)
    expires_at: datetime | None = None
    created_at: datetime


class SourceAvailability(Strict):
    source: Literal["pc", "mobile", "abroad"]
    state: Literal["active", "silent"]
    last_report_at: datetime | None


class StatusResponse(Strict):
    state: State
    freshness: Freshness
    coverage: float = Field(ge=0, le=1)
    mode: Literal["live", "demo"] = "live"
    observing_since: datetime | None = None
    recommended_server_id: str | None = None
    note: AdminNote | None = None
    servers: list[ServerCard]
    sources: list[SourceAvailability] = Field(default_factory=list, max_length=3)


class ProtocolSummary(Strict):
    kind: Literal["amneziawg", "xray_reality"]
    state: State
    coverage: float = Field(ge=0, le=1)
    connections: int | None = Field(ge=0)


class SoftwareComponent(Strict):
    id: Literal["amneziawg", "xray", "hiddify", "ddns", "tuning", "other"]
    name: str = Field(max_length=40)
    version: str | None = Field(default=None, max_length=32)
    note_key: str | None = Field(default=None, pattern=r"^server[.]software[.]")
    note: str | None = Field(default=None, max_length=60)


class ResourceSnapshot(Strict):
    traffic_mbps: float | None = Field(ge=0)
    cpu_percent: float | None = Field(ge=0, le=100)
    memory_percent: float | None = Field(ge=0, le=100)
    swap_percent: float | None = Field(default=None, ge=0, le=100)
    peak_connections_24h: int | None = Field(default=None, ge=0)


class ProfileStats(Strict):
    issued: int | None = Field(ge=0)
    ever_connected: int | None = Field(ge=0)
    active_24h: int | None = Field(ge=0)
    last_connection_at: datetime | None = None


class ServiceCheck(Strict):
    check: Literal["ssh", "engine", "port", "dns", "ddns"]
    ok: bool | None


class ServerDetail(ServerCard):
    protocols: list[ProtocolSummary]
    checks: list[EvidenceSummary]
    uptime_7d: float | None = Field(default=None, ge=0, le=1)
    coverage_7d: float | None = Field(default=None, ge=0, le=1)
    components: list[SoftwareComponent] = Field(default_factory=list, max_length=12)
    resources: ResourceSnapshot | None = None
    profiles: ProfileStats | None = None
    service_checks: list[ServiceCheck] = Field(default_factory=list, max_length=8)


class AttentionItem(Strict):
    severity: Literal["high", "medium", "low"]
    code: str = Field(pattern=r"^[A-Z][A-Z0-9_]+$")
    message: str = Field(max_length=240)
    server_id: str | None = None


class AdminServerDetail(ServerDetail):
    attention: list[str]
    attention_items: list[AttentionItem] = Field(default_factory=list, max_length=50)
    diagnostics: dict


class MetricPoint(Strict):
    at: datetime
    state: State
    coverage: float = Field(ge=0, le=1)
    connections: int | None = Field(ge=0)


class MetricsResponse(Strict):
    server_id: str
    period: Literal["24h", "7d"]
    coverage: float = Field(ge=0, le=1)
    points: list[MetricPoint] = Field(max_length=672)


class Event(Strict):
    id: str
    kind: Literal["state_change", "recovery", "note", "configuration", "monitoring"]
    severity: Literal["info", "warning", "critical"]
    server_id: str | None = None
    title_key: str = Field(pattern=r"^events\.")
    params: dict[str, str | float | int | bool | None]
    occurred_at: datetime


class EventPage(Strict):
    items: list[Event]
    next_cursor: str | None = None


class HelpResponse(Strict):
    step_keys: list[str] = Field(min_length=4, max_length=4)
    contact_available: bool
    contact_url: str | None = None
    bot_url: str | None = None


class ProbeSummary(Strict):
    id: str
    kind: Literal["pc", "android", "abroad", "watchdog"]
    status: Literal["active", "stale", "stopped", "revoked"]
    last_seen_at: datetime | None
    capabilities: list[str]
    agent_version: str | None = Field(default=None, max_length=64)
    route_verified: bool | None = None
    queued_reports: int | None = Field(default=None, ge=0)
    network_type: Literal["home", "cellular", "abroad", "unknown"] | None = None


class DoctorItem(Strict):
    check: Literal["servers", "probes", "collector", "storage", "bot", "https", "telegram", "queue", "backup"]
    state: Literal["ok", "warn", "fail"]
    next: str = Field(max_length=200)
    command: str | None = Field(default=None, max_length=120)


class DoctorSummary(Strict):
    result: Literal["ok", "warn", "fail"]
    items: list[DoctorItem] = Field(max_length=20)


class AdminOverview(Strict):
    attention_items: list[AttentionItem] = Field(max_length=100)
    doctor: DoctorSummary
    next_command: str | None = Field(default=None, max_length=120)


class ReadinessCheck(BaseModel):
    ok: bool
    age_seconds: int | None = Field(default=None, ge=0)


class Readiness(Strict):
    ready: bool
    checks: dict[str, ReadinessCheck]


class SessionInfo(Strict):
    role: Literal["member", "admin"]
    member_id: str | None = None
    expires_at: datetime


class AccessRequest(Strict):
    id: str
    state: Literal["pending", "approved", "denied", "cancelled"]
    created_at: datetime


class AccessGrant(Strict):
    id: str
    server_id: str
    state: Literal["active", "suspended", "revoked", "expired"]
    valid_until: datetime | None = None
    reason: str = Field(max_length=240)


class BotContact(Strict):
    state: Literal["unknown", "ready", "blocked"]
    source: Literal["unknown", "bot_start", "write_access", "delivery_success", "delivery_failure", "admin_import"]
    checked_at: datetime | None = None


class MemberAccess(Strict):
    grants: list[AccessGrant]
    request: AccessRequest | None = None
    bot_contact: BotContact


class AccessServer(Strict):
    id: str
    name: str
    country_code: str = Field(min_length=2, max_length=2)
    purpose: str | None = Field(default=None, max_length=160)
    recommended: bool
    availability: Literal["available", "low", "exhausted", "maintenance", "disabled"]
    ru_connectivity: Literal["unknown", "unavailable", "stale"] = "unknown"
    ru_connectivity_checked_at: datetime | None = None
    profile_mode: Literal["one_time", "preprovisioned"] = "one_time"


class AccessServers(Strict):
    items: list[AccessServer]


class ProfileDelivery(Strict):
    address: str
    preshared_key: str | None = None
    server_public_key: str
    endpoint: str | None = None
    dns: list[str] = Field(default_factory=list)
    extra: dict = Field(default_factory=dict)


class ProfileIssueResponse(Strict):
    profile_id: str
    address: str
    profile_state: str
    operation_id: str | None = None
    operation_state: str
    replayed: bool
    delivery: ProfileDelivery | None = None
    recoverability: Literal["client_memory", "regenerate_required"]


class ProfileSummary(Strict):
    id: str
    server_id: str
    address: str
    state: str
    created_at: datetime
    first_handshake_at: datetime | None = None
    delivery_state: Literal["none", "pending", "succeeded", "failed", "unknown_legacy"]
    delivery_updated_at: datetime | None = None
    connection_state: Literal["never", "confirmed"]
    profile_kind: Literal["awg", "reality"] = "awg"
    artifact_state: Literal["none", "ready"] = "none"
    artifact_version: int | None = Field(default=None, ge=1)
    artifact_updated_at: datetime | None = None
    recovery_action: Literal["none", "connected", "contact_owner", "wait", "check_import", "regenerate"]


class ProfileList(Strict):
    items: list[ProfileSummary]


class ProfileRevokeResponse(Strict):
    operation_id: str | None = None
    operation_state: str
    server_id: str
    profile_state: str
    replayed: bool


class ReconciliationResult(Strict):
    server_id: str
    managed: int = Field(ge=0)
    observed: int = Field(ge=0)
    missing_managed: list[str]
    unmanaged: list[str]
    connected_updated: int = Field(ge=0)
    inventory: dict | None = None
    ok: bool


class MemberSummary(Strict):
    id: str
    support_id: str = Field(min_length=6, max_length=12)
    display_name: str | None = Field(default=None, max_length=160)
    username: str | None = Field(default=None, max_length=64)
    membership_state: Literal["active", "left", "banned", "unknown"]
    first_seen_at: datetime
    last_seen_at: datetime
    bot_contact: BotContact
    grants: list[AccessGrant] = Field(default_factory=list)
    profiles: list[ProfileSummary] = Field(default_factory=list)
    access_request: AccessRequest | None = None
    present_key_count: int = Field(default=0, ge=0)
    managed_key_count: int = Field(default=0, ge=0)
    legacy_key_count: int = Field(default=0, ge=0)
    server_ids: list[str] = Field(default_factory=list)
    last_vpn_activity_at: datetime | None = None
    activity_bucket: Literal["24h", "7d", "30d", "inactive", "never"] = "never"
    usage_30d_bytes: int | None = Field(default=None, ge=0)
    usage_observed_days: int = Field(default=0, ge=0, le=30)
    usage_complete_days: int = Field(default=0, ge=0, le=30)
    usage_covered_peer_count: int = Field(default=0, ge=0)
    usage_present_peer_count: int = Field(default=0, ge=0)
    usage_period_start: str | None = None
    usage_period_end: str | None = None
    usage_coverage_state: Literal["collecting", "partial", "complete"] = "collecting"
    traffic_bucket: Literal["collecting", "partial", "zero", "lt_1gb", "1_10gb", "gt_10gb"] = "collecting"
    attention_score: int = Field(default=0, ge=0)
    attention_reasons: list[str] = Field(default_factory=list)


class MemberCoverage(Strict):
    known: int = Field(ge=0)
    active: int = Field(ge=0)
    left: int = Field(ge=0)
    banned: int = Field(ge=0)
    unknown: int = Field(ge=0)
    known_total: int = Field(ge=0)
    known_active: int = Field(ge=0)
    known_stale: int = Field(ge=0)
    group_member_count_estimate: int | None = Field(default=None, ge=0)
    group_count_checked_at: datetime | None = None


class AdminMembers(Strict):
    coverage: MemberCoverage
    items: list[MemberSummary]
    total: int = Field(default=0, ge=0)
    next_cursor: str | None = None
    facets: dict[str, int] = Field(default_factory=dict)
    query_revision: str = ""
    as_of: datetime | None = None


class AdminDashboardSummary(Strict):
    people_total: int = Field(ge=0)
    people_active: int = Field(ge=0)
    pending_requests: int = Field(ge=0)
    peers_total: int = Field(ge=0)
    peers_present: int = Field(ge=0)
    peers_missing: int = Field(ge=0)
    peers_unlinked: int = Field(ge=0)
    attention_total: int = Field(ge=0)
    traffic_30d_bytes: int | None = Field(default=None, ge=0)
    traffic_state: Literal["ready", "collecting"]


class PeerSummary(Strict):
    id: str
    server_id: str
    fingerprint: str
    allowed_ips: list[str]
    client_label: str | None = None
    source: Literal["managed", "legacy"]
    state: Literal["present", "missing", "revoked"]
    profile_id: str | None = None
    first_seen_at: datetime
    last_seen_at: datetime
    missing_since: datetime | None = None
    latest_handshake_at: datetime | None = None
    member_id: str | None = None
    assignment_role: Literal["primary", "reserve", "legacy"] | None = None
    assignment_method: Literal["managed", "manual", "imported"] | None = None
    member_display_name: str | None = None
    member_username: str | None = None
    member_support_id: str | None = None
    usage_30d_bytes: int | None = Field(default=None, ge=0)
    usage_observed_days: int = Field(default=0, ge=0, le=30)
    usage_period_start: str | None = None
    usage_period_end: str | None = None
    usage_state: Literal["ready", "collecting"]
    usage_coverage_state: Literal["collecting", "partial", "complete"] = "collecting"
    activity_bucket: Literal["24h", "7d", "30d", "inactive", "never"] = "never"
    traffic_bucket: Literal["collecting", "partial", "zero", "lt_1gb", "1_10gb", "gt_10gb"] = "collecting"
    attention_score: int = Field(default=0, ge=0)
    attention_reasons: list[str] = Field(default_factory=list)
    conflict_flags: list[str] = Field(default_factory=list)


class PeerPage(Strict):
    items: list[PeerSummary]
    total: int = Field(ge=0)
    next_cursor: str | None = None
    facets: dict[str, int] = Field(default_factory=dict)
    query_revision: str = ""
    as_of: datetime | None = None


class PeerUsageDay(Strict):
    day: str
    rx_bytes: int = Field(ge=0)
    tx_bytes: int = Field(ge=0)
    samples: int = Field(ge=0)
    reset_count: int = Field(ge=0)


class PeerDetail(PeerSummary):
    usage: list[PeerUsageDay]


class PeerAssignment(Strict):
    id: str
    peer_id: str
    member_id: str
    role: Literal["primary", "reserve", "legacy"]
    method: Literal["managed", "manual", "imported"]
    replayed: bool


class UsageDay(Strict):
    day: str
    rx_bytes: int = Field(ge=0)
    tx_bytes: int = Field(ge=0)


class MemberUsage(Strict):
    range_days: int = Field(ge=1, le=90)
    state: Literal["ready", "collecting"]
    coverage_state: Literal["collecting", "partial", "complete"] = "collecting"
    observed_days: int = Field(default=0, ge=0, le=90)
    complete_days: int = Field(default=0, ge=0, le=90)
    covered_peer_count: int = Field(default=0, ge=0)
    present_peer_count: int = Field(default=0, ge=0)
    period_start: str | None = None
    period_end: str | None = None
    items: list[UsageDay]
    rx_bytes: int | None = Field(default=None, ge=0)
    tx_bytes: int | None = Field(default=None, ge=0)
    total_bytes: int | None = Field(default=None, ge=0)


class AdminMemberDetail(Strict):
    member: MemberSummary
    peers: list[PeerSummary]
    usage: MemberUsage


class ProbeTarget(Strict):
    id: str
    checks: list[Literal["control_internet", "handshake", "https", "dns", "tcp"]]


class ProbeConfig(Strict):
    schema_version: Literal[1] = 1
    interval_seconds: int = Field(ge=60, le=3600)
    targets: list[ProbeTarget]
