/* VPN Pulse — API client for contracts/openapi.yaml (v2.3).
   One fetch wrapper: same-origin cookies, Accept-Language, problem+json errors.
   `scenario` is a dev-server affordance (?scenario=…); a real deployment ignores it. */
window.VPNPulseApi = function (opts) {
  'use strict';
  const base = (opts.base || '/api/v1').replace(/\/$/, '');
  function ApiError(status, code, message, details) {
    this.status = status; this.code = code || 'HTTP_ERROR'; this.message = message || this.code;
    this.action = details && details.action; this.retryable = details && details.retryable;
    this.traceId = details && details.trace_id;
  }
  ApiError.prototype = Object.create(Error.prototype);

  function url(path, params) {
    const p = new URLSearchParams();
    Object.keys(params || {}).forEach(k => { if (params[k] !== undefined && params[k] !== null) p.set(k, String(params[k])); });
    const sc = opts.scenario && opts.scenario(); if (sc) p.set('scenario', sc);
    const qs = p.toString();
    return base + path + (qs ? (path.indexOf('?') === -1 ? '?' : '&') + qs : '');
  }
  async function call(method, path, params, body, options) {
    const headers = { 'Accept': 'application/json', 'Accept-Language': opts.lang() };
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    Object.assign(headers, (options && options.headers) || {});
    let res;
    try {
      res = await fetch(url(path, params), { method, headers, credentials: 'same-origin', keepalive: !!(options && options.keepalive), signal: options && options.signal, body: body === undefined ? undefined : JSON.stringify(body) });
    } catch (e) { throw new ApiError(0, e && e.name === 'AbortError' ? 'ABORTED' : 'NETWORK', String(e && e.message || e)); }
    if (res.status === 204) return null;
    let data = null;
    const ct = res.headers.get('content-type') || '';
    if (ct.indexOf('json') !== -1) { try { data = await res.json(); } catch (e) { data = null; } }
    if (!res.ok) throw new ApiError(res.status, data && data.code, data && data.title, data);
    return data;
  }
  return {
    ApiError,
    // sessions
    session: initData => call('POST', '/sessions', null, { init_data: initData }),
    devSession: role => call('POST', '/dev/session', { role }),
    me: () => call('GET', '/sessions/current'),
    logout: () => call('DELETE', '/sessions/current'),
    // member reads
    status: () => call('GET', '/status'),
    server: id => call('GET', '/servers/' + encodeURIComponent(id)),
    metrics: (id, period) => call('GET', '/servers/' + encodeURIComponent(id) + '/metrics', { period }),
    events: (filter, limit, cursor) => call('GET', '/events', { filter, limit, cursor }),
    help: () => call('GET', '/help'),
    ready: () => call('GET', '/health/ready'),
    access: () => call('GET', '/access'),
    accessServers: () => call('GET', '/access/servers'),
    checkDeliveryChannel: () => call('POST', '/access/delivery-channel:check'),
    requestAccess: () => call('POST', '/access/requests'),
    issueProfile: (serverId, publicKey, idempotencyKey) => call('POST', '/access/servers/' + encodeURIComponent(serverId) + '/profiles', null, { public_key: publicKey }, { headers: { 'Idempotency-Key': idempotencyKey } }),
    profiles: () => call('GET', '/access/profiles'),
    sendProfile: (profileId, config) => call('POST', '/access/profiles/' + encodeURIComponent(profileId) + '/send', null, config === undefined ? undefined : { config }),
    profileFileUrl: profileId => url('/access/profiles/' + encodeURIComponent(profileId) + '/file'),
    confirmProfileDownload: profileId => call('POST', '/access/profiles/' + encodeURIComponent(profileId) + '/download-confirmation'),
    recoverProfile: (profileId, idempotencyKey) => call('POST', '/access/profiles/' + encodeURIComponent(profileId) + '/recover', null, undefined, { headers: { 'Idempotency-Key': idempotencyKey } }),
    revokeProfile: (profileId, idempotencyKey) => call('DELETE', '/access/profiles/' + encodeURIComponent(profileId), null, undefined, { headers: { 'Idempotency-Key': idempotencyKey } }),
    // admin
    adminServer: id => call('GET', '/admin/servers/' + encodeURIComponent(id)),
    adminProbes: () => call('GET', '/admin/probes'),
    adminOverview: () => call('GET', '/admin/overview'),
    adminDashboardSummary: () => call('GET', '/admin/dashboard/summary'),
    adminMembers: (params, signal) => call('GET', '/admin/members', params, undefined, { signal }),
    adminMember: id => call('GET', '/admin/members/' + encodeURIComponent(id)),
    adminMemberUsage: (id, range) => call('GET', '/admin/members/' + encodeURIComponent(id) + '/usage', { range }),
    adminPeers: (params, signal) => call('GET', '/admin/peers', params, undefined, { signal }),
    adminPeer: id => call('GET', '/admin/peers/' + encodeURIComponent(id)),
    assignPeer: (id, memberId, role) => call('POST', '/admin/peers/' + encodeURIComponent(id) + '/assignment', null, { member_id: memberId, role: role || 'legacy' }),
    unassignPeer: id => call('DELETE', '/admin/peers/' + encodeURIComponent(id) + '/assignment'),
    grantAccess: (memberId, serverId, reason, validUntil) => call('POST', '/admin/members/' + encodeURIComponent(memberId) + '/grants', null, { server_id: serverId, reason, valid_until: validUntil || null }),
    denyAccessRequest: requestId => call('DELETE', '/admin/access-requests/' + encodeURIComponent(requestId)),
    setGrantState: (grantId, state) => call('PATCH', '/admin/grants/' + encodeURIComponent(grantId), null, { state }),
    createEnrollment: (kind, capabilities) => call('POST', '/admin/probe-enrollments', null, { kind, capabilities }),
    revokeProbe: id => call('POST', '/admin/probes/' + encodeURIComponent(id) + '/revoke'),
    putNote: (text, expiresAt) => call('PUT', '/admin/note', null, { text, expires_at: expiresAt || null }),
    deleteNote: () => call('DELETE', '/admin/note'),
    // analytics
    analytics: (events, keepalive) => call('POST', '/analytics/events:batch', null, { events }, { keepalive })
  };
};
