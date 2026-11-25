/* VPN Pulse — Mini App logic.
   Renders one view model (window.VPNPulseModel) that comes either from the API
   (window.VPNPulseApi, live or dev server) or from the inlined demo scenarios
   (prototype opened as a file, showcase). Strings: window.__I18N (RU/EN). No secrets. */
(function () {
  'use strict';
  const I18N = window.__I18N, FX = window.__FIXTURES, Model = window.VPNPulseModel;
  const q = new URLSearchParams(location.search);
  // telegram-web-app.js (vendored, loaded from the page's own origin) defines window.Telegram.WebApp
  // everywhere; only a non-empty initData means the page really runs inside Telegram
  const tg = window.Telegram && window.Telegram.WebApp && window.Telegram.WebApp.initData ? window.Telegram.WebApp : null;
  // data source: the API when served next to it (/app/) or inside Telegram, demo scenarios otherwise
  const MODE = q.get('data') || ((tg && tg.initData) || location.pathname.indexOf('/app/') !== -1 ? 'api' : 'fixtures');

  // ---------- state ----------
  const store = {
    get(k, d) { try { const v = localStorage.getItem('vpnpulse.' + k); return v === null ? d : v; } catch (e) { return d; } },
    set(k, v) { try { localStorage.setItem('vpnpulse.' + k, v); } catch (e) { /* private mode */ } }
  };
  const ADMIN_FILTERS = {
    people: ['membership_state', 'attention', 'key_count', 'server_id', 'bot_state', 'activity', 'source', 'traffic', 'grant_state'],
    keys: ['assignment', 'owner_id', 'server_id', 'state', 'activity', 'source', 'role', 'method', 'traffic', 'conflict']
  };
  function emptyAdminList(section) {
    const raw = store.get('admin.' + section, null);
    let saved = raw;
    if (typeof raw === 'string') { try { saved = JSON.parse(raw); } catch (e) { saved = null; } }
    const base = saved && typeof saved === 'object' ? saved : {};
    return { q: '', preset: 'all', sort: 'attention', direction: 'desc', filters: {}, cursor: null, scroll: 0,
      anchorId: null, loadedCount: 0, ...base,
      filters: Object.assign({}, base.filters || {}) };
  }
  const initialAdminSection = q.get('admin') || 'overview';
  const adminLists = { people: emptyAdminList('people'), keys: emptyAdminList('keys') };
  if (initialAdminSection === 'people' || initialAdminSection === 'keys') {
    const list = adminLists[initialAdminSection];
    list.q = q.get('q') || list.q; list.preset = q.get('preset') || list.preset;
    list.sort = q.get('sort') || list.sort; list.direction = q.get('direction') || list.direction;
    ADMIN_FILTERS[initialAdminSection].forEach(key => { if (q.has(key)) list.filters[key] = q.get(key); });
  }
  const S = {
    scenario: q.get('scenario') || 'operational',
    role: q.get('role') || 'member',
    theme: q.get('theme') || 'auto',
    // the installation's default language (the served page carries it in <html lang>), then the visitor's own
    // choice from the switch in the header — never the phone's or Telegram's setting
    lang: q.get('lang') || store.get('lang', document.documentElement.lang === 'en' ? 'en' : 'ru'),
    tab: 'status', server: null,
    filter: 'all', range: '24h', open: 'checks',
    hintDismissed: store.get('hint', '') === '1',
    scrollPos: 0, originRow: null, eventsPage: 1, noteExpanded: false, eventsState: 'ok',
    text200: q.get('text') === '200',
    sessionRole: null, memberId: null, help: null, access: null, accessServers: null,
    profiles: null, profilesState: MODE === 'api' ? 'loading' : 'ready', profilesError: null, adminMembers: null,
    adminSummary: null, adminPeers: null, adminSection: initialAdminSection, adminLists,
    adminMemberId: q.get('member'), adminMemberDetail: null, adminPeerId: q.get('peer'), adminPeerDetail: null,
    adminListBusy: false, adminListError: null, adminSnapshotChanged: false, adminOwnerOptions: [], adminBusy: false,
    adminRestoreScroll: initialAdminSection === 'people' || initialAdminSection === 'keys',
    initialRouteResolved: false,
    keyStep: 1, keyServer: null, keyBusy: false, keyOperation: null, keyResult: null,
    keyMaterial: null, keyDeliveryError: null, keySuccessServer: null,
    keySuccessMethod: null, keyDownloadStarted: false
  };
  if (!I18N[S.lang]) S.lang = 'ru';
  const screenParam = q.get('screen');
  if (screenParam) { const m = screenParam.match(/^server:([a-z][a-z0-9-]{1,63})$/); if (m) { S.tab = 'status'; S.server = m[1]; } else if (['status', 'events', 'keys', 'help', 'admin'].includes(screenParam)) S.tab = screenParam; }
  if (S.adminMemberId || S.adminPeerId) {
    S.tab = 'admin';
    const detailUrl = location.pathname + location.search, listUrl = new URL(location.href);
    listUrl.searchParams.delete('member'); listUrl.searchParams.delete('peer');
    history.replaceState({ adminList: true }, '', listUrl.pathname + '?' + listUrl.searchParams.toString());
    history.pushState({ adminDetail: S.adminMemberId ? 'member' : 'peer' }, '', detailUrl);
  }
  // the showcase bar belongs to the prototype opened as a file; next to the API (dev server, production,
  // Telegram) it stays hidden unless asked for with ?showcase=visible
  if (q.get('showcase') === 'hidden' || (MODE === 'api' && q.get('showcase') !== 'visible')) document.body.setAttribute('data-showcase', 'hidden');
  // the dev server accepts ?scenario= — only ever sent when a scenario was asked for or the showcase is visible
  const devScenarios = q.has('scenario') || document.body.getAttribute('data-showcase') !== 'hidden';
  const api = MODE === 'api' ? window.VPNPulseApi({ base: q.get('api') || '/api/v1', lang: () => S.lang, scenario: () => (devScenarios ? S.scenario : null) }) : null;

  // ---------- analytics (allowlisted, no identity) ----------
  // Every event stays on the page (showcase counter, QA). With the API it is also shaped per
  // contracts/analytics-events.schema.json and sent in batches once a session exists — after the
  // render or the interaction that caused it, never in its way. The queue is in-memory (≤ 200);
  // a rejected batch (400) is dropped; any other failure waits — next trigger or a growing back-off
  // (2 s, 4 s, … up to 60 s) — so an unreachable or restarting API never sees a tight loop; a lost
  // session (401/403) stops the flushes until the next refresh signs in again.
  const events = window.__vpnPulseEvents = [];
  const analytics = { queue: [], timer: null, session: uuid(), inflight: false, sent: 0, failures: 0 };
  function uuid() {
    if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
    const b = new Uint8Array(16);
    if (window.crypto && crypto.getRandomValues) crypto.getRandomValues(b); else for (let i = 0; i < 16; i++) b[i] = Math.random() * 256 | 0;
    b[6] = (b[6] & 0x0f) | 0x40; b[8] = (b[8] & 0x3f) | 0x80;
    const h = Array.from(b, x => ('0' + x.toString(16)).slice(-2)).join('');
    return h.slice(0, 8) + '-' + h.slice(8, 12) + '-' + h.slice(12, 16) + '-' + h.slice(16, 20) + '-' + h.slice(20);
  }
  function track(name, props) {
    const e = { name, at: Date.now(), props: props || {} }; events.push(e);
    if (window.console && q.get('debug')) console.debug('analytics', e);
    const c = document.getElementById('sc-events'); if (c) c.textContent = String(events.length);
    if (!api) return;
    analytics.queue.push({ event_id: uuid(), name, occurred_at: new Date(e.at).toISOString(), schema_version: 1, session_id: analytics.session, surface: 'mini_app', properties: e.props });
    if (analytics.queue.length > 200) analytics.queue.splice(0, analytics.queue.length - 200);
    scheduleFlush(1500);
  }
  function scheduleFlush(delay) {
    if (!api) return;
    if (analytics.timer) clearTimeout(analytics.timer);
    analytics.timer = setTimeout(() => { analytics.timer = null; flushAnalytics(); }, delay);
  }
  async function flushAnalytics(keepalive) {
    if (!api || !S.sessionRole || analytics.inflight || !analytics.queue.length) return;
    const batch = analytics.queue.slice(0, 50);
    analytics.inflight = true;
    let ok = false;
    try { await api.analytics(batch, keepalive); analytics.queue.splice(0, batch.length); analytics.sent += batch.length; ok = true; }
    catch (e) {
      if (e && e.status === 400) { analytics.queue.splice(0, batch.length); ok = true; }   // the batch itself is wrong: drop it
      else if (e && (e.status === 401 || e.status === 403)) { S.sessionRole = null; }        // the session is gone: the next refresh signs in again
    }
    finally { analytics.inflight = false; }
    if (ok) analytics.failures = 0; else analytics.failures = Math.min(analytics.failures + 1, 6);
    if (!analytics.queue.length || !S.sessionRole) return;
    // drain a long queue right away after a success; after a failure wait 2 s, 4 s, … 60 s at most
    scheduleFlush(ok ? 0 : Math.min(60000, 1000 * Math.pow(2, analytics.failures)));
  }
  document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'hidden') flushAnalytics(true); });

  // ---------- i18n ----------
  function t(key, params) {
    let s = I18N[S.lang][key];
    if (s === undefined) { s = I18N.ru[key] !== undefined ? I18N.ru[key] : key; }
    if (params) Object.keys(params).forEach(k => { s = s.split('{' + k + '}').join(String(params[k])); });
    return s;
  }
  const L = o => (o && typeof o === 'object') ? (o[S.lang] || o.ru) : o;
  function dur(min) { if (min === null || min === undefined) return '—'; if (min < 1) return t('duration.now'); if (min < 60) return t('duration.min', { n: min }); if (min < 48 * 60) return t('duration.hour', { n: Math.round(min / 60) }); return t('duration.day', { n: Math.round(min / 1440) }); }
  const esc = s => String(s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  const ico = (n, cls) => '<svg class="i ' + (cls || '') + '" aria-hidden="true"><use href="#i-' + n + '"/></svg>';
  const fmtTime = Model.fmtTime;
  // calendar label for a Date in the viewer's time zone: today / yesterday / "9 сентября"
  function dayLabel(d) {
    if (!d) return '';
    const now = new Date(), today = new Date(now.getFullYear(), now.getMonth(), now.getDate()), that = new Date(d.getFullYear(), d.getMonth(), d.getDate());
    const diff = Math.round((today - that) / 86400000);
    if (diff === 0) return t('events.today'); if (diff === 1) return t('events.yesterday');
    try { return new Intl.DateTimeFormat(S.lang === 'ru' ? 'ru-RU' : 'en-GB', { day: 'numeric', month: 'long' }).format(d); } catch (e) { return d.toISOString().slice(0, 10); }
  }

  // ---------- data ----------
  const ctx = () => ({ lang: S.lang, now: Date.now(), scenario: S.scenario });
  let SC = MODE === 'api' ? Model.loading() : Model.fromFixtures(FX, S.scenario, ctx());
  let lastGood = null, lastGoodAt = null, loadSeq = 0, refreshTimer = null;
  const kinds = () => ['pc', 'mobile', 'abroad'].filter(k => SC.presence[k] !== 'none');
  const byId = id => SC.list.find(s => s.id === id);
  function sname(s) {
    if (s && typeof s === 'object') return s.name;
    const found = byId(s); if (found) return found.name;
    const fx = FX && FX.servers.find(x => x.id === s); return fx ? L(fx.name) : (s || '—');
  }
  async function ensureSession() {
    if (S.sessionRole) return;
    if (tg && tg.initData) { await api.session(tg.initData); const me = await api.me(); S.role = me.role; S.memberId = me.member_id; S.sessionRole = S.role; }
    else {
      // no Telegram around us: the dev server hands out a session; production has no such route (404),
      // which means "open this from Telegram" rather than "the service is down"
      try { await api.devSession(S.role); }
      catch (e) { if (e && e.status === 404) { const denied = new Error('open from Telegram'); denied.status = 401; denied.code = 'TELEGRAM_REQUIRED'; throw denied; } throw e; }
    }
    S.sessionRole = S.role;
  }
  const BUNDLE = { metrics: {} };  // week-long series already fetched, kept across refreshes

  async function ensureWeek(serverId) {
    const cached = BUNDLE.metrics[serverId] && BUNDLE.metrics[serverId]['7d'];
    if (cached || !api) return cached || null;
    const week = await api.metrics(serverId, '7d');
    BUNDLE.metrics[serverId] = Object.assign(BUNDLE.metrics[serverId] || {}, { '7d': week });
    // draw it without another round of the whole bundle: the view model wants the same two arrays
    const view = byId(serverId);
    if (view) { view.series7 = week.points.map(p => p.connections); view.segs7 = week.points.map(p => p.state); }
    return week;
  }

  function adminListParams(section, cursor) {
    const list = S.adminLists[section], params = { q: list.q || undefined, preset: list.preset,
      sort: list.sort, direction: list.direction, limit: 25, cursor: cursor || undefined };
    Object.keys(list.filters).forEach(key => { if (list.filters[key]) params[key] = list.filters[key]; });
    return params;
  }
  function persistAdminList(section) {
    const list = S.adminLists[section];
    store.set('admin.' + section, JSON.stringify({ q: list.q, preset: list.preset, sort: list.sort,
      direction: list.direction, filters: list.filters, scroll: list.scroll || 0,
      anchorId: list.anchorId || null, loadedCount: list.loadedCount || 0 }));
    if (S.adminSection !== section || S.adminMemberId || S.adminPeerId) return;
    const url = new URL(location.href);
    ['q', 'preset', 'sort', 'direction', ...ADMIN_FILTERS.people, ...ADMIN_FILTERS.keys].forEach(key => url.searchParams.delete(key));
    if (list.q) url.searchParams.set('q', list.q);
    if (list.preset !== 'all') url.searchParams.set('preset', list.preset);
    if (list.sort !== 'attention') url.searchParams.set('sort', list.sort);
    if (list.direction !== 'desc') url.searchParams.set('direction', list.direction);
    Object.keys(list.filters).forEach(key => { if (list.filters[key]) url.searchParams.set(key, list.filters[key]); });
    history.replaceState(history.state, '', url.pathname + '?' + url.searchParams.toString());
  }
  async function requestAdminPage(section, cursor, signal) {
    return section === 'people' ? api.adminMembers(adminListParams(section, cursor), signal) : api.adminPeers(adminListParams(section, cursor), signal);
  }
  async function loadAdminOwnerOptions(query, signal) {
    const page = await api.adminMembers({ q: query || undefined, membership_state: 'active', sort: 'name', direction: 'asc', limit: 20 }, signal);
    return page.items || [];
  }
  let adminDirectorySeq = 0, adminDirectoryController = null, adminOwnerController = null;
  async function refreshAdminList(section, append) {
    if (!['people', 'keys'].includes(section) || (append && S.adminListBusy)) return;
    if (!api) { persistAdminList(section); render(); return; }
    const seq = ++adminDirectorySeq;
    if (adminDirectoryController) adminDirectoryController.abort();
    adminDirectoryController = new AbortController();
    const signal = adminDirectoryController.signal;
    const current = section === 'people' ? S.adminMembers : S.adminPeers;
    const cursor = append && current ? current.next_cursor : null;
    S.adminListBusy = true; S.adminListError = null; S.adminSnapshotChanged = false; render();
    try {
      let page = await requestAdminPage(section, cursor, signal);
      if (seq !== adminDirectorySeq) return;
      if (append && cursor && current && page.query_revision === current.query_revision) {
        page.items = current.items.concat(page.items || []);
      }
      const list = S.adminLists[section];
      if (!append && list.anchorId && list.loadedCount > page.items.length) {
        const targetCount = Math.min(Math.max(list.loadedCount, 25), 250);
        while (page.next_cursor && page.items.length < targetCount && !page.items.some(item => item.id === list.anchorId)) {
          const next = await requestAdminPage(section, page.next_cursor, signal);
          if (next.query_revision !== page.query_revision) break;
          page.items = page.items.concat(next.items || []); page.next_cursor = next.next_cursor;
        }
      }
      list.loadedCount = page.items.length;
      if (section === 'people') S.adminMembers = page; else S.adminPeers = page;
      persistAdminList(section);
    } catch (e) {
      if (seq !== adminDirectorySeq) return;
      if (e && e.code === 'ABORTED') return;
      if (append && e && (e.code === 'DIRECTORY_SNAPSHOT_CHANGED' || /_CURSOR_STALE$/.test(e.code || ''))) {
        S.adminSnapshotChanged = true; return;
      }
      S.adminListError = (e && e.code) || 'NETWORK';
      track('admin_list_error', { surface: section, error_code: S.adminListError });
    } finally { if (seq === adminDirectorySeq) { S.adminListBusy = false; adminDirectoryController = null; render(); } }
  }

  async function fetchMonitoringBundle() {
    const status = await api.status();
    const details = {}, metrics = {}, adminDetails = {};
    await Promise.all(status.servers.map(async c => {
      // the week-long series is the slowest thing the API has to build and most people never open it,
      // so it is fetched when the range is switched (see ensureWeek) instead of on every load
      const [d, m24] = await Promise.all([api.server(c.id), api.metrics(c.id, '24h')]);
      details[c.id] = d; metrics[c.id] = { '24h': m24, '7d': (BUNDLE.metrics[c.id] || {})['7d'] || null };
      if (S.role === 'admin') adminDetails[c.id] = await api.adminServer(c.id);
    }));
    const ev = await api.events('all', 100);
    let admin = null;
    if (S.role === 'admin') {
      const membersRequest = S.adminSection === 'keys' ? Promise.resolve(S.adminMembers) :
        S.adminSection === 'people' ? requestAdminPage('people', null) :
          api.adminMembers({ sort: 'last_activity', direction: 'desc', limit: 4 });
      const peersRequest = S.adminSection === 'keys' ? requestAdminPage('keys', null) : Promise.resolve(S.adminPeers);
      const [overview, probes, readiness, members, summary, peers] = await Promise.all([
        api.adminOverview(), api.adminProbes(), api.ready(),
        membersRequest.catch(() => null),
        api.adminDashboardSummary().catch(() => null),
        peersRequest.catch(() => null)
      ]);
      admin = { overview, probes, readiness, members, summary, peers, details: adminDetails };
    }
    return { status, details, metrics, events: ev, admin };
  }
  async function fetchAccessBundle() {
    const [help, access, accessServers] = await Promise.all([
      api.help(), api.access().catch(e => e && e.status === 409 ? null : Promise.reject(e)), api.accessServers()
    ]);
    let profiles = null, profilesError = null;
    if (access) {
      try { profiles = await api.profiles(); }
      catch (e) { if (e && (e.status === 401 || e.status === 403)) throw e; profilesError = e; }
    }
    return { help, access, accessServers, profiles, profilesError };
  }
  async function load(authRetried) {
    if (MODE !== 'api') { SC = Model.fromFixtures(FX, S.scenario, ctx()); render(); document.body.setAttribute('data-load', 'ready'); return; }
    const seq = ++loadSeq;
    document.body.setAttribute('data-load', 'loading');
    try {
      await ensureSession();
      // Start both domains together, but apply access data as soon as it arrives. A slow or broken
      // monitoring bundle must never hold the key screen behind status/metrics requests.
      const monitoringPromise = fetchMonitoringBundle();
      let accessBundle = null, monitoring = null;
      try {
        accessBundle = await fetchAccessBundle();
        if (seq !== loadSeq) return;
        S.help = accessBundle.help; S.access = accessBundle.access; S.accessServers = accessBundle.accessServers;
        S.profiles = accessBundle.profiles; S.profilesError = accessBundle.profilesError;
        S.profilesState = accessBundle.profilesError ? 'error' : 'ready';
      } catch (e) {
        if (e && (e.status === 401 || e.status === 403)) { monitoringPromise.catch(() => {}); throw e; }
        S.profilesState = 'error'; S.profilesError = e;
        if (S.tab === 'keys') track('ui_error_shown', { surface: 'keys', error_code: (e && e.code) || 'PROFILE_LOAD_FAILED', recoverable: true });
      }
      if (!S.initialRouteResolved) {
        S.initialRouteResolved = true;
        const activeGrants = ((S.access && S.access.grants) || []).filter(g => g.state === 'active');
        const activeProfiles = ((S.profiles && S.profiles.items) || []).filter(p => !['revoked', 'failed'].includes(p.state));
        // First-time members following the generic bot/group link need the setup action immediately.
        // Explicit ?screen=... links always keep their requested destination.
        if (!screenParam && S.role !== 'admin' && activeGrants.length && !activeProfiles.length) S.tab = 'keys';
      }
      if (S.tab === 'keys') {
        render(); document.body.setAttribute('data-load', 'ready'); scheduleFlush(0);
      }
      try { monitoring = await monitoringPromise; }
      catch (e) { if (e && (e.status === 401 || e.status === 403)) throw e; }
      if (seq !== loadSeq) return;
      S.adminMembers = monitoring && monitoring.admin && monitoring.admin.members;
      S.adminSummary = monitoring && monitoring.admin && monitoring.admin.summary;
      S.adminPeers = monitoring && monitoring.admin && monitoring.admin.peers;
      if (monitoring) { SC = Model.fromApi(monitoring, ctx()); lastGood = SC; lastGoodAt = new Date(); }
      else { SC = Model.offline(lastGood, { lastGoodAt }); }
      if (S.role === 'admin' && S.adminMemberId) {
        try { S.adminMemberDetail = await api.adminMember(S.adminMemberId); }
        catch (e) { S.adminMemberId = null; S.adminListError = 'MEMBER_DETAIL_FAILED'; }
      } else if (S.role === 'admin' && S.adminPeerId) {
        try { S.adminPeerDetail = await api.adminPeer(S.adminPeerId); }
        catch (e) { S.adminPeerId = null; S.adminListError = 'PEER_DETAIL_FAILED'; }
      }
      if (S.server && !byId(S.server)) S.server = null;
    } catch (e) {
      if (seq !== loadSeq) return;
      if (e && (e.status === 401 || e.status === 403) && !authRetried && S.sessionRole) {
        S.sessionRole = null;
        return load(true);
      }
      if (e && (e.status === 401 || e.status === 403)) SC = Model.authFailed(e.code);
      else { SC = Model.offline(lastGood, { lastGoodAt }); if (window.console && e && e.status !== 503) console.warn('vpnpulse: status unavailable', e); }
    }
    render();
    document.body.setAttribute('data-load', 'ready');
    scheduleFlush(0);
  }
  function scheduleRefresh() {
    if (MODE !== 'api' || refreshTimer) return;
    refreshTimer = setInterval(() => { if (document.visibilityState === 'visible') load(); }, 60000);
  }

  // ---------- DOM ----------
  const $ = sel => document.querySelector(sel);
  const root = $('#app-scroll'), header = $('#app-header'), nav = $('#app-nav');
  let adminScrollTimer = null;
  root.addEventListener('scroll', () => {
    if (S.tab !== 'admin' || !['people', 'keys'].includes(S.adminSection) || S.adminMemberId || S.adminPeerId) return;
    const section = S.adminSection;
    S.adminLists[section].scroll = root.scrollTop;
    clearTimeout(adminScrollTimer);
    adminScrollTimer = setTimeout(() => {
      const rootBox = root.getBoundingClientRect();
      const candidates = Array.from(root.querySelectorAll('[data-admin-anchor]')).filter(node => node.offsetParent !== null);
      const visible = candidates.find(node => node.getBoundingClientRect().bottom >= rootBox.top + 8);
      if (visible) S.adminLists[section].anchorId = visible.getAttribute('data-admin-anchor');
      persistAdminList(section);
    }, 250);
  }, { passive: true });
  let noteDraft = null;

  function applyTheme() {
    const html = document.documentElement;
    if (S.theme === 'auto') html.removeAttribute('data-theme'); else html.setAttribute('data-theme', S.theme);
    html.style.fontSize = S.text200 ? '200%' : '';
    document.documentElement.lang = S.lang;
    if (tg) { try { const bg = getComputedStyle(html).getPropertyValue('--color-bg').trim(); if (tg.setHeaderColor) tg.setHeaderColor(bg); if (tg.setBackgroundColor) tg.setBackgroundColor(bg); } catch (e) { /* older clients */ } }
  }

  // ---------- header / nav ----------
  function renderHeader() {
    const inServer = S.tab === 'status' && S.server;
    const inAdminDetail = S.tab === 'admin' && (S.adminMemberId || S.adminPeerId);
    const inSubscreen = inServer || inAdminDetail;
    const s = inServer ? byId(S.server) : null;
    const titleHtml = inServer && s
      ? '<span class="t">' + esc(sname(s)) + '</span><span class="st">' + esc(t('status.state.' + s.state)) + '</span>'
      : ico('pulse', 'logo') + '<span class="t">' + esc(t('app.title')) + '</span>' + (SC.demo ? '<span class="demo-mark">' + esc(t('app.demo')) + '</span>' : '');
    header.innerHTML =
      '<button type="button" class="icon-btn ' + (inSubscreen ? '' : 'hidden') + '" id="back-btn" aria-label="' + esc(t('action.back')) + '" data-event="back">' + ico('back') + '</button>' +
      '<div class="ttl">' + titleHtml + '</div>' +
      '<button type="button" class="lang-btn" id="lang-btn" aria-label="' + esc(t('app.lang.switch', { language: S.lang === 'ru' ? 'English' : 'русский' })) + '" data-event="language_changed">' + esc(t('app.lang.other')) + '</button>';
    $('#back-btn').addEventListener('click', () => history.back());
    $('#lang-btn').addEventListener('click', () => { const from = S.lang; S.lang = S.lang === 'ru' ? 'en' : 'ru'; store.set('lang', S.lang); track('language_changed', { from, to: S.lang }); load(); });
    if (tg) { if (inSubscreen) { tg.BackButton.show(); } else { tg.BackButton.hide(); } }
  }
  function renderNav() {
    const tabs = [['status', 'pulse'], ['events', 'clock'], ['keys', 'key'], ['help', 'help']];
    if (S.role === 'admin') tabs.push(['admin', 'shield']);
    nav.style.setProperty('--nav-count', tabs.length);
    const pending = S.adminMembers ? S.adminMembers.items.filter(m => !!m.access_request).length : 0;
    nav.innerHTML = tabs.map(([id, ic]) => '<button type="button" data-tab="' + id + '" ' + (S.tab === id ? 'aria-current="page"' : '') + '>' + ico(ic) + '<span>' + esc(t('app.nav.' + id)) + (id === 'admin' && pending ? '<b class="nav-badge" aria-label="' + esc(t('admin.pendingCount', { n: pending })) + '">' + pending + '</b>' : '') + '</span></button>').join('');
    nav.querySelectorAll('button').forEach(b => b.addEventListener('click', () => { const id = b.getAttribute('data-tab'); if (S.tab === id && !S.server) { root.scrollTop = 0; return; } S.tab = id; S.server = null; history.replaceState({ tab: id }, ''); render(); root.scrollTop = 0; if (MODE === 'api' && id === 'keys' && S.profilesState === 'error') load(); if (id === 'events') track('events_viewed', { filter: S.filter, result_bucket: SC.eventsList.length ? 'some' : 'empty' }); if (id === 'help') track('help_viewed', { entry_point: 'nav', overall_state: SC.overall }); }));
  }

  // ---------- components ----------
  // flags: inline SVG (30x20) for simple geometric flags keyed by ISO code; anything else shows the code.
  // Emoji flags are not used: Windows renders them as letters and colours differ between platforms.
  const H = (c, w) => { w = w || c.map(() => 1); const total = w.reduce((a, b) => a + b, 0); let y = 0; return c.map((col, i) => { const h = 20 * w[i] / total, r = '<rect x="0" y="' + y.toFixed(2) + '" width="30" height="' + (h + 0.2).toFixed(2) + '" fill="' + col + '"/>'; y += h; return r; }).join(''); };
  const V = c => c.map((col, i) => '<rect x="' + (30 * i / c.length).toFixed(2) + '" y="0" width="' + (30 / c.length + 0.2).toFixed(2) + '" height="20" fill="' + col + '"/>').join('');
  const N = (bg, cross, inner) => '<rect width="30" height="20" fill="' + bg + '"/><rect x="8" y="0" width="5" height="20" fill="' + cross + '"/><rect x="0" y="7.5" width="30" height="5" fill="' + cross + '"/>' + (inner ? '<rect x="9.5" y="0" width="2" height="20" fill="' + inner + '"/><rect x="0" y="9" width="30" height="2" fill="' + inner + '"/>' : '');
  const FLAGS = {
    lv: H(['#9e3039', '#ffffff', '#9e3039'], [2, 1, 2]), nl: H(['#ae1c28', '#ffffff', '#21468b']), fi: N('#ffffff', '#003580'),
    se: N('#006aa7', '#fecc00'), no: N('#ba0c2f', '#ffffff', '#00205b'), dk: N('#c8102e', '#ffffff'), is: N('#02529c', '#ffffff', '#dc1e35'),
    de: H(['#000000', '#dd0000', '#ffce00']), ee: H(['#0072ce', '#000000', '#ffffff']), lt: H(['#fdb913', '#006a44', '#c1272d']), at: H(['#ed2939', '#ffffff', '#ed2939']),
    hu: H(['#ce2939', '#ffffff', '#477050']), bg: H(['#ffffff', '#00966e', '#d62612']), pl: H(['#ffffff', '#dc143c']), ua: H(['#0057b7', '#ffd700']),
    fr: V(['#0055a4', '#ffffff', '#ef4135']), it: V(['#009246', '#ffffff', '#ce2b37']), ie: V(['#169b62', '#ffffff', '#ff883e']), be: V(['#000000', '#fae042', '#ed2939']), ro: V(['#002b7f', '#fcd116', '#ce1126']),
    ch: '<rect width="30" height="20" fill="#d52b1e"/><rect x="13" y="4" width="4" height="12" fill="#fff"/><rect x="9" y="8" width="12" height="4" fill="#fff"/>',
    jp: '<rect width="30" height="20" fill="#fff"/><circle cx="15" cy="10" r="6" fill="#bc002d"/>'
  };
  const flagSvg = cc => FLAGS[cc] ? '<svg viewBox="0 0 30 20" aria-hidden="true">' + FLAGS[cc] + '</svg>' : '';
  // gauge ring: a 300-degree scale open at the bottom, engraved ticks, the flag in the centre and the
  // country code in the gap. Arc length = availability over 24 h (dashed when unknown); colour = state;
  // the mark repeats the state for colour-blind users.
  const gauge = arc => '<svg class="r" viewBox="0 0 64 64"><path class="track" d="M18 56.25A28 28 0 1 1 46 56.25"/><path class="ticks" d="M21 51.05A22 22 0 1 1 43 51.05" pathLength="300"/><path class="arc" d="M18 56.25A28 28 0 1 1 46 56.25" pathLength="300"' + arc + '/></svg>';
  function ring(s, cls) {
    const cc = (s.cc || '').toLowerCase();
    const face = flagSvg(cc) || (cc ? '<span class="cc-txt">' + esc(cc.toUpperCase()) + '</span>' : '<span class="emoji">' + (s.flag || '') + '</span>');
    const mark = s.state === 'unavailable' ? '<span class="mark">' + ico('x') + '</span>' : s.state === 'degraded' ? '<span class="mark">' + ico('alert') + '</span>' : '';
    const up = parseFloat(String(s.uptime24 || '').replace(',', '.'));
    const arc = s.state === 'unknown' || isNaN(up) ? '' : ' style="stroke-dasharray:' + Math.max(6, Math.min(300, up * 3)).toFixed(1) + ' 300"';
    return '<span class="ring r-' + s.state + ' ' + (cls || '') + '" aria-hidden="true">' + gauge(arc) + '<span class="flag">' + face + '</span>' + (cc ? '<span class="cc">' + esc(cc.toUpperCase()) + '</span>' : '') + mark + '</span>';
  }
  const sevIcon = { high: 'x', medium: 'alert', low: 'info' };
  // summary gauge for the status headline: arc = share of servers that work, colour = overall state,
  // glyph repeats the state (check / alert / x / clock = no fresh data). No flag, no country code.
  const stateGlyph = { operational: 'check', degraded: 'alert', unavailable: 'x', unknown: 'clock' };
  function summaryGauge(state, fraction) {
    const arc = state === 'unknown' || fraction === null ? '' : ' style="stroke-dasharray:' + Math.max(6, Math.min(300, fraction * 300)).toFixed(1) + ' 300"';
    return '<span class="ring xs r-' + state + '" aria-hidden="true">' + gauge(arc) + '<span class="glyph">' + ico(stateGlyph[state] || 'clock') + '</span></span>';
  }
  const srcIcon = { pc: 'pc', mobile: 'signal', abroad: 'globe' };
  function sources(s, withLabels) {
    return '<span class="srcs">' + kinds().map(k => { const r = s.sources[k].r; return '<span class="src s-' + r + '"><span class="sr-only">' + esc(t('source.' + k)) + ': ' + esc(t('source.result.' + r)) + '</span>' + ico(srcIcon[k]) + '<span class="d" aria-hidden="true"></span>' + (withLabels ? '<span class="lbl">' + esc(t('source.' + k)) + '</span>' : '') + '</span>'; }).join('') + '</span>';
  }
  function segsHtml(segs, extra) { return '<span class="segs ' + (extra || '') + '" aria-hidden="true"' + (segs.length !== 48 ? ' style="grid-template-columns:repeat(' + segs.length + ',1fr)"' : '') + '>' + segs.map(x => '<i class="' + x + '"></i>').join('') + '</span>'; }
  // The 24 half-hour (or 168 hourly) blocks of state, as one bar: green worked, yellow trouble,
  // red did not pass its check, hollow no data. This is what a member came to see, so it is the
  // element that gets the width; the count of connected members moved to the load section.
  function strip(s, big) {
    const week = big && S.range === '7d' && s.segs7;
    const segs = (week ? s.segs7 : s.segs) || [];
    const spoken = breakdownText(segs, week ? 60 : 30);
    return '<span class="' + (big ? 'bigstrip' : 'strip') + '" role="img" aria-label="' + esc(t('server.stripSummary', { range: t(week ? 'server.range7d' : 'server.range24'), breakdown: spoken })) + '">' + segsHtml(segs, 'bar') + '</span>';
  }
  // the same three numbers the percentage was built from, in words and without weighting
  function breakdown(segs, minutesPerSeg) {
    const total = { operational: 0, degraded: 0, unavailable: 0, unknown: 0 };
    (segs || []).forEach(state => { total[state in total ? state : 'unknown'] += minutesPerSeg; });
    return total;
  }
  function breakdownText(segs, minutesPerSeg) {
    const total = breakdown(segs, minutesPerSeg);
    const parts = [];
    if (total.operational) parts.push(t('server.day.operational', { duration: dur(total.operational) }));
    if (total.degraded) parts.push(t('server.day.degraded', { duration: dur(total.degraded) }));
    if (total.unavailable) parts.push(t('server.day.unavailable', { duration: dur(total.unavailable) }));
    if (total.unknown) parts.push(t('server.day.unknown', { duration: dur(total.unknown) }));
    return parts.join(' · ');
  }
  // the right-hand side of a row speaks only when it has something to say
  function sinceText(s) {
    if (s.state === 'unavailable' && s.sinceMin !== null && s.sinceMin !== undefined) return t('status.since.unavailable', { duration: dur(s.sinceMin) });
    if (s.state === 'degraded' && s.sinceMin !== null && s.sinceMin !== undefined) return t('status.since.degraded', { duration: dur(s.sinceMin) });
    if (s.state === 'unknown') return t('status.since.unknown', { duration: dur(s.sinceMin === null || s.sinceMin === undefined ? s.staleMin || 0 : s.sinceMin) });
    if (s.state === 'operational' && s.incidentMin !== null && s.incidentMin !== undefined && s.incidentMin <= 48 * 60) return t('status.since.incident', { duration: dur(s.incidentMin) });
    return '';
  }

  function chart(s, big) {
    const week = big && S.range === '7d' && s.series7;
    const series = week ? s.series7 : s.series, segs = week ? s.segs7 : s.segs;
    return '<span class="' + (big ? 'bigchart' : 'chart') + '" role="img" aria-label="' + esc(t('server.chartSummary', { range: t(S.range === '7d' ? 'server.range7d' : 'server.range24') })) + '"><canvas data-series="' + series.map(v => v === null ? '' : v).join(',') + '" data-state="' + s.state + '"></canvas>' + segsHtml(segs) + '</span>';
  }
  function drawCharts() {
    const cs = getComputedStyle(document.documentElement);
    const col = { operational: cs.getPropertyValue('--color-operational').trim(), degraded: cs.getPropertyValue('--color-degraded').trim(), unavailable: cs.getPropertyValue('--color-unavailable').trim(), unknown: cs.getPropertyValue('--color-unknown').trim() };
    root.querySelectorAll('canvas[data-series]').forEach(c => {
      const w = c.clientWidth, h = c.clientHeight; if (!w || !h) return;
      const dpr = window.devicePixelRatio || 1; c.width = w * dpr; c.height = h * dpr;
      const ctx2 = c.getContext('2d'); ctx2.scale(dpr, dpr);
      const raw = c.getAttribute('data-series').split(','), series = raw.map(v => v === '' ? null : Number(v));
      if (series.length < 2) return;
      const color = col[c.getAttribute('data-state')] || col.operational, bottom = h - 9, pad = 1;
      const max = Math.max(1, ...series.filter(v => v !== null));
      const x = i => pad + i * (w - pad * 2) / (series.length - 1), y = v => bottom - (v / max) * (bottom - 3);
      ctx2.lineWidth = 1.5; ctx2.strokeStyle = color; ctx2.fillStyle = color; ctx2.lineJoin = 'round';
      let run = [];
      const flush = () => { if (run.length < 2) { run = []; return; } ctx2.beginPath(); run.forEach((p, i) => i ? ctx2.lineTo(p[0], p[1]) : ctx2.moveTo(p[0], p[1])); ctx2.lineTo(run[run.length - 1][0], bottom); ctx2.lineTo(run[0][0], bottom); ctx2.closePath(); ctx2.globalAlpha = .10; ctx2.fill(); ctx2.globalAlpha = 1; ctx2.beginPath(); run.forEach((p, i) => i ? ctx2.lineTo(p[0], p[1]) : ctx2.moveTo(p[0], p[1])); ctx2.stroke(); run = []; };
      series.forEach((v, i) => { if (v === null) flush(); else run.push([x(i), y(v)]); }); flush();
      const last = series[series.length - 1]; if (last !== null) { ctx2.beginPath(); ctx2.arc(x(series.length - 1), y(last), 2.5, 0, Math.PI * 2); ctx2.fill(); }
    });
  }
  function toast(msg) { const el = $('#toast'); el.textContent = msg; el.classList.add('show'); clearTimeout(toast.h); toast.h = setTimeout(() => el.classList.remove('show'), 2200); }
  function copy(text) { try { navigator.clipboard && navigator.clipboard.writeText(text); } catch (e) { /* mock */ } toast(t('action.copied')); }
  function copyRow(cmd) { return '<div class="copy-row"><code>' + esc(cmd) + '</code><button type="button" class="btn btn-ghost" data-copy="' + esc(cmd) + '">' + ico('copy') + esc(t('action.copy')) + '</button></div>'; }
  function bindCopy() { root.querySelectorAll('[data-copy]').forEach(b => b.addEventListener('click', () => copy(b.getAttribute('data-copy')))); }
  // API-backed actions fall back to a demo toast when there is no API (prototype opened as a file)
  function apiAction(run, fallbackKey) {
    if (!api) { toast(t(fallbackKey || 'admin.demoAction')); return Promise.resolve(false); }
    return run().then(() => true).catch(e => { toast(t('error.generic', { code: (e && e.code) || 'HTTP_ERROR' })); return false; });
  }

  // ---------- status ----------
  function ruState(id) { const server = accessServer(id); return server ? server.ru_connectivity : 'unknown'; }
  function ruUnavailable(id) { return ruState(id) === 'unavailable' || ruState(id) === 'stale'; }
  function ruLabel(id) { return t(ruState(id) === 'stale' ? 'status.ruStale' : 'status.ruUnavailable'); }
  function ruProfileHint(id) { return t(ruState(id) === 'stale' ? 'keys.ruStaleHint' : 'keys.ruUnavailableHint'); }
  function recommendedForUser(id) { const server = accessServer(id); return !ruUnavailable(id) && !!server && server.recommended; }
  function profileRing(server, id) { return ruUnavailable(id) ? '<span class="route-icon" aria-hidden="true">' + ico('alert') + '</span>' : ring(server, 'sm'); }
  function keyRing(server, id) { return ruUnavailable(id) ? '<span class="route-icon" aria-hidden="true">' + ico('alert') + '</span>' : ring(server); }
  function overallBlock() {
    const rec = SC.list.find(s => recommendedForUser(s.id)) || null;
    // freshness as a chip: short duration visible, full sentence for screen readers; amber once stale (> 3 min)
    const fresh = SC.freshnessMin === null || SC.freshnessMin === undefined ? '' : '<span class="chip chip-fresh' + (SC.freshnessMin > 3 ? ' stale' : '') + '"><span aria-hidden="true">' + ico('clock') + '<span class="num">' + esc(dur(SC.freshnessMin)) + '</span></span><span class="sr-only">' + esc(t('status.updatedAgo', { duration: dur(SC.freshnessMin) })) + '</span></span>';
    // the recommendation lives on the server row (chip); here only the absence of one is worth a line
    const recHtml = !SC.empty && !rec && SC.list.length ? '<p class="small muted">' + esc(t('status.noRecommendation')) + '</p>' : '';
    const routeProblem = SC.list.some(s => ruUnavailable(s.id));
    const title = SC.empty ? t('status.settingUp') : routeProblem ? t('status.ruConnectionProblem') : t('status.' + SC.overall);
    const okShare = SC.list.length ? SC.list.filter(x => x.state === 'operational').length / SC.list.length : null;
    const lamp = SC.empty || !SC.overall ? '' : summaryGauge(routeProblem ? 'degraded' : SC.overall, okShare);
    return '<div class="overall"><div class="ov-row"><h1 class="title" id="screen-title" tabindex="-1">' + lamp + esc(title) + '</h1>' + fresh + '</div>' + recHtml + '</div>';
  }
  function noteBlock() {
    if (!SC.note) return '';
    const txt = SC.note.text, long = txt.length > 140;
    return '<section class="note-box" aria-label="' + esc(t('events.note')) + '"><div class="txt ' + (long && !S.noteExpanded ? 'clamp' : '') + '" id="note-txt">' + esc(txt) + '</div><div class="who">' + esc(t('status.noteFrom', { time: fmtTime(SC.note.at) })) + '</div>' + (long ? '<button type="button" class="btn btn-text" id="note-more" aria-expanded="' + S.noteExpanded + '" aria-controls="note-txt">' + esc(t(S.noteExpanded ? 'action.less' : 'action.more')) + '</button>' : '') + '</section>';
  }
  function serverRow(s) {
    if (ruUnavailable(s.id)) {
      const label = sname(s) + ': ' + ruLabel(s.id);
      return '<button type="button" class="srow srow-route-unavailable" data-server="' + esc(s.id) + '" data-event="server_row_pressed" aria-label="' + esc(label) + '"><span class="route-icon" aria-hidden="true">' + ico('alert') + '</span><span class="main"><span class="name"><span class="t">' + esc(sname(s)) + '</span></span><span class="route-state">' + esc(ruLabel(s.id)) + '</span></span><span class="side">' + ico('chevron', 'chev') + '</span></button>';
    }
    const label = t('status.rowLabel', { server: sname(s), state: t('status.state.' + s.state), since: sinceText(s) || t('status.since.calm') });
    const since = sinceText(s);
    return '<button type="button" class="srow" data-server="' + s.id + '" data-event="server_row_pressed" aria-label="' + esc(label) + '">' + ring(s) +
      '<span class="main"><span class="name"><span class="t">' + esc(sname(s)) + '</span>' + (recommendedForUser(s.id) ? '<span class="chip chip-rec">' + ico('star') + esc(t('status.recommended')) + '</span>' : '') + '</span>' +
      '<span class="stl"><b>' + esc(t('status.state.' + s.state)) + '</b><span>· ' + esc(s.country) + '</span>' + (since ? '<span class="since">· ' + esc(since) + '</span>' : '') + '</span>' + sources(s, true) + strip(s, false) +
      '<span class="axis2 axis-row"><span>' + esc(t('status.axisStart')) + '</span><span>' + esc(t('status.axisEnd')) + '</span></span></span>' +
      '<span class="side">' + ico('chevron', 'chev') + '</span></button>';
  }
  function statusScreen() {
    if (SC.loading) return skeleton();
    if (SC.api === 'auth') return errorScreen('auth');
    const parts = [];
    if (SC.api === 'offline') parts.push('<div class="banner banner-warn" role="status">' + ico('offline') + '<div><b>' + esc(t('status.offline')) + '</b><br>' + esc(t('status.offlineBody', { time: SC.lastKnownTime })) + '</div><div class="act"><button type="button" class="btn btn-ghost" data-retry="status" data-event="retry_pressed">' + ico('refresh') + esc(t('action.retry')) + '</button></div></div>');
    parts.push(overallBlock());
    parts.push(noteBlock());
    parts.push(accessCard());
    if (SC.empty) {
      parts.push('<div class="empty">' + ico('pulse') + '<p>' + esc(t('status.settingUpBody')) + '</p></div>');
      if (S.role === 'admin' && SC.adminData) parts.push('<section class="admin-block"><span class="admin-tag">' + esc(t('app.nav.admin')) + '</span><h2 class="sub">' + esc(t('admin.serverAdd')) + '</h2><p class="small muted">' + esc(t('admin.serverAddBody')) + '</p>' + copyRow(SC.adminData.nextCommand || 'vpn-pulse server add') + '<a class="btn btn-text" href="#quick-start" data-event="quick_start_opened" style="justify-self:start">' + ico('ext') + esc(t('action.quickStart')) + '</a></section>');
      return '<div class="screen">' + parts.join('') + '</div>';
    }
    if (!S.hintDismissed) parts.push('<div class="hint" id="hint"><span>' + esc(t('status.hint')) + '</span><button type="button" class="btn btn-text" id="hint-ok">' + esc(t('status.hintDismiss')) + '</button></div>');
    const ks = kinds();
    if (ks.length) parts.push('<div class="legend" role="list" aria-label="' + esc(t('status.legend')) + '">' + ks.map(k => { const on = SC.presence[k] === 'active'; return '<span role="listitem"><span class="src ' + (on ? 's-ok' : 's-unknown') + '">' + ico(srcIcon[k]) + '<span class="d" aria-hidden="true"></span></span><span class="lg-t">' + esc(t('source.' + k)) + '</span><span class="sr-only">' + esc(t(on ? 'status.sourceOn' : 'status.sourceOff')) + '</span></span>'; }).join('') + '</div>');
    parts.push('<div class="servers" id="servers">' + SC.list.map(serverRow).join('') + '</div>');
    const side = window.innerWidth >= 1024 ? '<aside class="ctx">' + (SC.eventsList.length ? '<div class="panel"><h3>' + esc(t('events.title')) + '</h3>' + eventRow(SC.eventsList[0]) + '</div>' : '') + '<div class="panel"><h3>' + esc(t('status.legend')) + '</h3><div class="stack small muted">' + kinds().map(k => '<span>' + ico(srcIcon[k]) + ' ' + esc(t('source.' + k + '.full')) + '</span>').join('') + '</div></div></aside>' : '';
    return '<div class="status-layout"><div class="screen">' + parts.join('') + '</div>' + side + '</div>';
  }
  function accessCard() {
    const access = S.access;
    if (!access) return '';
    const grants = access.grants || [];
    const active = grants.filter(g => g.state === 'active');
    const issuable = active.filter(g => { const server = accessServer(g.server_id); return server && ['available', 'low'].includes(server.availability) && !ruUnavailable(g.server_id); });
    if (issuable.length) return '<button type="button" class="btn btn-primary btn-block access-create-key" data-access="setup">' + ico('key') + esc(t('access.setupAction')) + '</button>';
    if (active.length) return '<section class="access-card" role="status"><div><h2>' + esc(t('keys.noAvailableTitle')) + '</h2><p>' + esc(t('keys.noAvailableBody')) + '</p></div></section>';
    if (access.request && access.request.state === 'pending') return '<section class="access-card" aria-labelledby="access-card-title"><div><h2 id="access-card-title">' + esc(t('access.pendingTitle')) + '</h2><p>' + esc(t('access.pendingBody')) + '</p></div><span class="chip chip-fresh">' + esc(t('access.pendingBadge')) + '</span></section>';
    return '<section class="access-card" aria-labelledby="access-card-title"><div><h2 id="access-card-title">' + esc(t('access.requestTitle')) + '</h2><p>' + esc(t('access.requestBody')) + '</p></div><button type="button" class="btn btn-primary" data-access="request">' + esc(t('access.requestAction')) + '</button></section>';
  }
  function skeleton() {
    const row = '<div class="srow" aria-hidden="true"><span class="sk" style="width:64px;height:64px;border-radius:50%"></span><span class="main"><span class="sk" style="height:20px;width:40%"></span><span class="sk" style="height:14px;width:60%"></span><span class="sk" style="height:30px;width:100%"></span></span><span class="sk" style="width:48px;height:20px"></span></div>';
    return '<div class="screen skeleton" aria-busy="true" aria-live="polite"><div class="overall"><div class="ov-row"><span class="sk" style="height:29px;width:56%"></span><span class="sk" style="height:28px;width:72px;border-radius:999px"></span></div></div><p class="sr-only">' + esc(t('app.loading')) + '</p><div class="servers">' + row + row + row + '</div></div>';
  }
  function errorScreen(kind) {
    const code = SC.code || 'MEMBERSHIP_REQUIRED';
    track('ui_error_shown', { surface: 'status', error_code: code, recoverable: kind !== 'auth' });
    return '<div class="error-screen" role="alert">' + ico('lock') + '<h1 class="title" id="screen-title" tabindex="-1">' + esc(t('error.auth')) + '</h1><p>' + esc(t('error.authBody', { code })) + '</p></div>';
  }
  function bindStatus() {
    root.querySelectorAll('.srow[data-server]').forEach(b => b.addEventListener('click', e => openServer(b.getAttribute('data-server'), e.detail === 0 ? 'keyboard' : 'pointer', b)));
    const hk = $('#hint-ok'); if (hk) hk.addEventListener('click', () => { S.hintDismissed = true; store.set('hint', '1'); $('#hint').remove(); });
    const nm = $('#note-more'); if (nm) nm.addEventListener('click', () => { S.noteExpanded = !S.noteExpanded; render(); });
    root.querySelectorAll('[data-retry]').forEach(b => b.addEventListener('click', () => {
      track('retry_pressed', { surface: b.getAttribute('data-retry'), error_code: 'STATUS_UNAVAILABLE' });
      b.classList.add('loading');
      if (api) load(); else setTimeout(() => { b.classList.remove('loading'); toast(t('error.offline')); }, 700);
    }));
    root.querySelectorAll('[data-event="quick_start_opened"]').forEach(a => a.addEventListener('click', () => track('quick_start_opened', { entry_point: 'status' })));
    bindCopy();
    root.querySelectorAll('[data-access]').forEach(b => b.addEventListener('click', () => {
      if (b.getAttribute('data-access') === 'setup') { S.tab = 'keys'; render(); root.scrollTop = 0; return; }
      if (!api) { toast(t('access.requested')); return; }
      b.disabled = true; api.requestAccess().then(() => { toast(t('access.requested')); return load(); }).catch(e => { b.disabled = false; toast(t('error.generic', { code: (e && e.code) || 'HTTP_ERROR' })); });
    }));
  }

  // ---------- server ----------
  function openServer(id, input) {
    const s = byId(id); if (!s) return;
    S.scrollPos = root.scrollTop; S.originRow = id; S.open = 'checks';
    if (!S.hintDismissed) { S.hintDismissed = true; store.set('hint', '1'); }
    track('server_row_pressed', { server_public_id: id, state: s.state, recommended: SC.recommended === id, input });
    history.pushState({ tab: 'status', server: id }, '');
    S.server = id; render(); root.scrollTop = 0;
    const h = $('#screen-title'); if (h) h.focus({ preventScroll: true });
    track('server_detail_viewed', { server_public_id: id, state: s.state, load_ms: 0 });
  }
  function acc(id, icon, title, mini, body) {
    const open = S.open === id;
    return '<section class="acc"><button type="button" class="acc-btn" id="acc-' + id + '" aria-expanded="' + open + '" aria-controls="panel-' + id + '" data-acc="' + id + '" data-event="detail_group_toggled">' + ico(icon, 'lead') + '<span>' + esc(title) + '</span><span class="mini">' + esc(mini || '') + '</span>' + ico('chevron-down', 'chev') + '</button><div class="acc-panel" id="panel-' + id + '" role="region" aria-labelledby="acc-' + id + '" ' + (open ? '' : 'hidden') + '>' + body + '</div></section>';
  }
  function srcRow(s, k) {
    const src = s.sources[k], r = src.r, cls = { ok: 'ok', fail: 'bad', partial: 'warn', unknown: 'unk' }[r];
    const via = k === 'abroad' && s.abroadFrom ? t('source.detail.viaServer', { server: sname(s.abroadFrom) }) + ' · ' : '';
    const detail = via + t(src.detailKey) + (src.age === null || src.age === undefined ? '' : ' · ' + t('source.ago', { duration: dur(src.age) }));
    return '<div><span class="k">' + ico(srcIcon[k]) + ' ' + esc(t('source.' + k)) + '<small>' + esc(t('source.' + k + '.full')) + '</small><small>' + esc(detail) + '</small></span><span class="v ' + cls + '">' + { ok: ico('check'), fail: ico('x'), partial: ico('alert'), unknown: '—' }[r] + esc(t('source.result.' + r)) + '</span></div>';
  }
  const num = v => (v === null || v === undefined ? '—' : v);
  function serverScreen(id) {
    const s = byId(id); if (!s) { if (SC.loading) return skeleton(); S.server = null; return statusScreen(); }
    const by = t(s.state === 'unavailable' ? 'server.failedBy' : 'server.confirmedBy', { by: t('server.by.' + s.confirmedBy) });
    const stale = s.staleMin ? '<div class="banner banner-info">' + ico('clock') + '<div>' + esc(t('server.stale', { duration: dur(s.staleMin) })) + '</div></div>' : '';
    const conflict = s.conflict ? '<div class="banner banner-warn">' + ico('alert') + '<div>' + esc(t('server.conflict', { a: t(s.conflict.a), b: t(s.conflict.b) })) + '</div></div>' : '';
    const diag = s.diag && S.role === 'admin' ? '<div class="diag"><b>' + esc(t('admin.diag.blocked')) + '</b><span>' + esc(t('admin.diag.action')) + '</span></div>' : '';
    const history = '<div class="history">' +
      '<div class="seg-ctl" role="group" aria-label="' + esc(t('server.range')) + '"><button type="button" data-range="24h" aria-pressed="' + (S.range === '24h') + '">' + esc(t('server.range24')) + '</button><button type="button" data-range="7d" aria-pressed="' + (S.range === '7d') + '">' + esc(t('server.range7d')) + '</button></div>' +
      strip(s, true) + '<div class="axis2"><span>' + esc(S.range === '7d' ? t('server.axisStart7d') : t('status.axisStart')) + '</span><span>' + esc(t('status.axisEnd')) + '</span></div>' +
      '<p class="small">' + esc(t('server.dayBreakdown', { range: t(S.range === '7d' ? 'server.range7d' : 'server.range24'), breakdown: breakdownText(S.range === '7d' && s.segs7 ? s.segs7 : s.segs, S.range === '7d' ? 60 : 30) })) + '</p></div>';
    const ks = kinds();
    const checks = (ks.length ? '<div class="kv">' + ks.map(k => srcRow(s, k)).join('') + '</div>' : '<p class="small muted">' + esc(t('server.checksNone')) + '</p>') + '<p class="small muted">' + esc(by) + '</p>';
    const ld = s.load, xr = s.protocols.includes('xray');
    const load = '<div class="metrics"><div class="metric"><div class="k">' + esc(t('server.connections')) + '</div><div class="v num">' + (xr && !ld.xrayKnown ? ld.awg + '+' : ld.awg + (ld.xray || 0)) + '</div><div class="s">' + esc(t('server.awg')) + ' ' + ld.awg + (xr ? ' · ' + esc(t('server.xray')) + ' ' + (ld.xrayKnown ? ld.xray : '—') : '') + '</div></div>' +
      '<div class="metric"><div class="k">' + esc(t('server.traffic')) + '</div><div class="v num">' + num(ld.mbit) + '<small>' + esc(t('server.mbit')) + '</small></div><div class="s">' + esc(t('server.peak', { n: num(ld.peak) })) + '</div></div>' +
      '<div class="metric"><div class="k">' + esc(t('server.cpu')) + '</div><div class="v num">' + num(ld.cpu) + '<small>%</small></div></div>' +
      '<div class="metric"><div class="k">' + esc(t('server.memory')) + '</div><div class="v num">' + num(ld.ram) + '<small>%</small></div><div class="s">' + esc(t('server.swap')) + ' ' + num(ld.swap) + '%</div></div></div>' +
      (xr && !ld.xrayKnown ? '<p class="small muted">' + esc(t('server.xrayUnknown')) + '</p>' : '') +
      '<h3 class="sub">' + esc(t('server.connectionsChart')) + '</h3><p class="small muted">' + esc(t('server.connectionsPeak', { n: Math.max(0, ...(s.series || [0]).filter(v => v !== null)) })) + '</p>' +
      chart(s, true) + '<div class="axis2"><span>' + esc(t('status.axisStart')) + '</span><span>' + esc(t('status.axisEnd')) + '</span></div>';
    const soft = s.software.length ? '<div class="kv">' + s.software.map(w => '<div><span class="k">' + esc(w.name) + '<small>' + esc(w.noteKey ? t(w.noteKey) : (w.note || '')) + '</small></span><span></span></div>').join('') + '</div>' : '<p class="small muted">—</p>';
    const keys = '<div class="metrics" style="grid-template-columns:repeat(3,1fr)"><div class="metric"><div class="k">' + esc(t('server.keysIssued')) + '</div><div class="v num">' + num(s.keys.issued) + '</div></div><div class="metric"><div class="k">' + esc(t('server.keysEver')) + '</div><div class="v num">' + num(s.keys.ever) + '</div></div><div class="metric"><div class="k">' + esc(t('server.keysActive')) + '</div><div class="v num">' + num(s.keys.active) + '</div></div></div>';
    const yes = '<span class="v ok">' + ico('check') + esc(t('server.yes')) + '</span>';
    const sys = '<div class="kv"><div><span class="k">' + esc(t('server.sshOk')) + '</span>' + yes + '</div><div><span class="k">' + esc(t(s.system.engine === 'module' ? 'server.moduleOk' : 'server.containerOk')) + '</span>' + yes + '</div><div><span class="k">' + esc(t('server.portOk')) + '</span>' + yes + '</div>' + (s.system.dns ? '<div><span class="k">' + esc(t('server.dnsOk')) + '</span>' + yes + '</div><div><span class="k">' + esc(t('server.ddnsOk')) + '</span>' + yes + '</div>' : '') + '</div>';
    const evs = SC.eventsList.filter(e => e.server === s.id);
    const evHtml = evs.length ? '<div>' + evs.slice(0, 5).map(eventRow).join('') + '</div>' : '<p class="small muted">' + esc(t('events.empty')) + '</p>';
    let adminHtml = '';
    if (S.role === 'admin' && SC.adminData) {
      const att = SC.adminData.attention.filter(a => a.server === s.id);
      adminHtml = acc('admin', 'shield', t('server.admin'), att.length ? String(att.length) : '', '<div class="admin-block">' + (att.length ? '<div class="attn">' + att.map(a => '<div><span class="lp ' + a.sev + '" aria-hidden="true">' + ico(sevIcon[a.sev]) + '</span><span>' + esc(a.text) + '<div class="sev">' + esc(t('admin.severity.' + a.sev)) + '</div></span></div>').join('') + '</div>' : '<p class="small muted">' + esc(t('admin.noAttention')) + '</p>') + '</div>');
    }
    return '<div class="screen">' +
      '<div class="detail-top">' + (ruUnavailable(s.id) ? '<span class="route-icon" aria-hidden="true">' + ico('alert') + '</span>' : ring(s, 'sm')) + '<div class="h"><h1 id="screen-title" tabindex="-1">' + esc(sname(s)) + (recommendedForUser(s.id) ? '<span class="chip chip-rec">' + ico('star') + esc(t('status.recommended')) + '</span>' : '') + '</h1><div class="st"><b>' + esc(ruUnavailable(s.id) ? ruLabel(s.id) : t('status.state.' + s.state)) + '</b><span>· ' + esc(s.country) + '</span><span>· ' + esc(s.protocols.map(p => p === 'awg' ? t('server.awg') : t('server.xray')).join(' + ')) + '</span>' + (SC.freshnessMin !== null && SC.freshnessMin !== undefined ? '<span>· ' + esc(t('status.updatedAgo', { duration: dur(SC.freshnessMin) })) + '</span>' : '') + '</div></div></div>' +
      (ruUnavailable(s.id) ? '<div class="banner banner-warn ru-route-notice" role="status">' + ico('alert') + '<div>' + esc(t(ruState(s.id) === 'stale' ? 'status.ruStaleDetail' : 'status.ruDetail')) + '</div></div>' : '') + history + stale + conflict + diag +
      '<div class="detail-cols"><div>' + acc('checks', 'search', t('server.checks'), '', checks) + acc('load', 'chart', t('server.load'), t('server.head.load', { n: (xr && !ld.xrayKnown ? ld.awg + '+' : String(ld.awg + (ld.xray || 0))) }), load) + '</div><div>' + acc('software', 'layers', t('server.software'), (s.software[0] && s.software[0].name) || '', soft) + acc('keys', 'key', t('server.keys'), t('server.head.keys', { n: num(s.keys.issued) }), keys) + acc('system', 'server', t('server.system'), '', sys) + acc('events', 'clock', t('server.events'), t('server.head.events', { n: evs.length }), evHtml) + adminHtml + '</div></div></div>';
  }
  function bindServer() {
    root.querySelectorAll('.acc-btn').forEach(b => b.addEventListener('click', () => toggleAcc(b)));
    root.querySelectorAll('[data-range]').forEach(b => b.addEventListener('click', async () => { S.range = b.getAttribute('data-range');
      if (S.range === '7d' && S.server && api) { try { await ensureWeek(S.server); } catch (e) { /* the chart falls back to the day */ } }
      render(); const nb = root.querySelector('[data-range="' + S.range + '"]'); if (nb) nb.focus({ preventScroll: true }); }));
  }
  function toggleAcc(btn) {
    const id = btn.getAttribute('data-acc'), wasOpen = S.open === id;
    const topBefore = btn.getBoundingClientRect().top;
    S.open = wasOpen ? null : id;
    root.querySelectorAll('.acc-btn').forEach(b => { const on = b.getAttribute('data-acc') === S.open; b.setAttribute('aria-expanded', String(on)); const p = document.getElementById('panel-' + b.getAttribute('data-acc')); if (p) p.hidden = !on; });
    drawCharts();
    btn.focus({ preventScroll: true });
    // keep the pressed header where it was: a group above may have collapsed
    const shift = btn.getBoundingClientRect().top - topBefore;
    if (shift) root.scrollTop = Math.max(0, root.scrollTop + shift);
    const r = btn.getBoundingClientRect(), sr = root.getBoundingClientRect();
    if (r.top < sr.top || r.bottom > sr.bottom) btn.scrollIntoView({ block: 'nearest' });
    track('detail_group_toggled', { group: id, expanded: !wasOpen, input: 'pointer' });
  }

  // ---------- events ----------
  function eventText(e) {
    if (e.kind === 'note') return '<b>' + esc(t('events.note')) + '</b> · ' + esc(e.text || '');
    if (e.kind === 'probeSilent') return esc(t('events.probeSilent', { source: t('source.' + e.source) }));
    const p = { server: ' ', state: e.state ? t('status.state.' + e.state) : '', source: e.source ? t('source.' + e.source) : '' };
    return esc(t('events.' + e.kind, p)).replace(' ', '<b>' + esc(sname(e.server)) + '</b>');
  }
  function eventRow(e) { const ic = { ok: 'check', problem: 'x', note: 'note', info: 'info' }[e.sev] || 'info'; return '<div class="ev"><span class="ic ' + e.sev + '" aria-hidden="true">' + ico(ic) + '</span><span class="t">' + eventText(e) + '</span><time>' + esc(fmtTime(e.at)) + '</time></div>'; }
  function eventsScreen() {
    if (SC.api === 'auth') return errorScreen('auth');
    const filters = ['all', 'problems', 'notes'];
    const ctl = '<div class="seg-ctl" role="group" aria-label="' + esc(t('events.title')) + '">' + filters.map(f => '<button type="button" data-filter="' + f + '" aria-pressed="' + (S.filter === f) + '" data-event="events_filter_changed">' + esc(t('events.filter.' + f)) + '</button>').join('') + '</div>';
    let body;
    if (S.eventsState === 'loading' || SC.loading) body = '<p class="small muted" aria-live="polite">' + esc(t('events.loading')) + '</p>';
    else if (S.eventsState === 'error' || SC.api === 'offline') body = '<div class="banner banner-bad" role="alert">' + ico('alert') + '<div>' + esc(t('events.error')) + '<br><span class="xs">STATUS_UNAVAILABLE</span></div><div class="act"><button type="button" class="btn btn-ghost" id="ev-retry" data-event="retry_pressed">' + ico('refresh') + esc(t('action.retry')) + '</button></div></div>';
    else {
      const list = SC.eventsList.filter(e => S.filter === 'all' || (S.filter === 'problems' && e.sev === 'problem') || (S.filter === 'notes' && e.sev === 'note'));
      if (!list.length) body = '<div class="empty">' + ico('clock') + '<h2 class="sub">' + esc(t('events.empty')) + '</h2><p>' + esc(t('events.emptyBody', { date: dayLabel(SC.since) })) + '</p></div>';
      else {
        const page = list.slice(0, S.eventsPage * 6); let day = null, h = '';
        page.forEach(e => { const dl = dayLabel(e.at); if (dl !== day) { day = dl; h += '<div class="evday">' + esc(dl) + '</div>'; } h += eventRow(e); });
        if (list.length > page.length) h += '<button type="button" class="btn btn-ghost btn-block" id="ev-more" style="margin-top:12px">' + esc(t('events.more')) + '</button>';
        body = '<div>' + h + '</div>';
      }
    }
    return '<div class="screen"><h1 class="title" id="screen-title" tabindex="-1">' + esc(t('events.title')) + '</h1>' + ctl + body + '</div>';
  }
  function bindEvents() {
    root.querySelectorAll('[data-filter]').forEach(b => b.addEventListener('click', () => { const from = S.filter; S.filter = b.getAttribute('data-filter'); S.eventsPage = 1; track('events_filter_changed', { from, to: S.filter }); render(); const nb = root.querySelector('[data-filter="' + S.filter + '"]'); if (nb) nb.focus({ preventScroll: true }); }));
    const more = $('#ev-more'); if (more) more.addEventListener('click', () => { S.eventsPage++; render(); });
    const rt = $('#ev-retry'); if (rt) rt.addEventListener('click', () => {
      track('retry_pressed', { surface: 'events', error_code: 'STATUS_UNAVAILABLE' });
      if (api) { load(); return; }
      S.eventsState = 'loading'; render(); setTimeout(() => { S.eventsState = SC.api === 'offline' ? 'error' : 'ok'; render(); }, 700);
    });
  }

  // ---------- keys / help ----------
  function contactAvailable() { return !S.help || S.help.contact_available !== false; }
  function accessServer(id) { return ((S.accessServers && S.accessServers.items) || []).find(x => x.id === id); }
  function serverPresentation(id) {
    const monitored = byId(id), catalog = accessServer(id);
    if (monitored) return monitored;
    if (!catalog) return { id, name: id, country: '', cc: '', state: 'unknown', uptime24: null };
    return { id, name: catalog.name, country: catalog.country_code, cc: catalog.country_code,
      state: 'unknown', uptime24: null, availability: catalog.availability, recommended: catalog.recommended };
  }
  function protectSecret(on) {
    if (!tg) return;
    try {
      if (on && tg.enableClosingConfirmation) tg.enableClosingConfirmation();
      if (!on && tg.disableClosingConfirmation) tg.disableClosingConfirmation();
    } catch (e) { /* old Telegram clients */ }
  }
  function destroyMaterial() {
    if (S.keyMaterial) S.keyMaterial.destroy();
    S.keyMaterial = null; S.keyResult = null; protectSecret(false);
  }
  async function deliveryPreflight() {
    track('profile_delivery_preflight_started', { server_public_id: S.keyServer });
    if (tg && tg.requestWriteAccess && (!S.access || !S.access.bot_contact || S.access.bot_contact.state !== 'ready')) {
      await new Promise(resolve => {
        let settled = false;
        const done = () => { if (!settled) { settled = true; resolve(); } };
        const timer = setTimeout(done, 5000);
        try { tg.requestWriteAccess(() => { clearTimeout(timer); done(); }); }
        catch (e) { clearTimeout(timer); done(); }
      });
    }
    const result = await api.checkDeliveryChannel();
    if (S.access) S.access.bot_contact = result;
    track('profile_delivery_preflight_succeeded', { server_public_id: S.keyServer });
  }
  function keysScreen() {
    if (SC.api === 'auth') return errorScreen('auth');
    if (S.profilesState === 'loading') return '<div class="screen keys-screen"><h1 class="title" id="screen-title" tabindex="-1">' + esc(t('keys.title')) + '</h1><div class="key-operation" role="status"><span class="spinner" aria-hidden="true"></span><div><b>' + esc(t('keys.loadingProfiles')) + '</b></div></div></div>';
    if (S.profilesState === 'error') return '<div class="screen keys-screen"><h1 class="title" id="screen-title" tabindex="-1">' + esc(t('keys.title')) + '</h1><section class="access-empty">' + ico('alert') + '<h2>' + esc(t('keys.loadError')) + '</h2><p>' + esc(t('keys.loadErrorBody')) + '</p><button type="button" class="btn btn-primary" id="keys-retry-load">' + esc(t('action.retry')) + '</button></section></div>';
    const profiles = (S.profiles && S.profiles.items) || [];
    const live = profiles.filter(p => !['revoked', 'failed'].includes(p.state));
    const order = new Map(((S.accessServers && S.accessServers.items) || []).map((server, index) => [server.id, index]));
    const missing = ((S.access && S.access.grants) || []).filter(g => g.state === 'active' && !live.some(p => p.server_id === g.server_id));
    const preparing = missing.filter(g => { const server = accessServer(g.server_id); return server && server.profile_mode === 'preprovisioned'; });
    const grants = missing.filter(g => { const server = accessServer(g.server_id); return server && ['available', 'low'].includes(server.availability) && !ruUnavailable(g.server_id) && server.profile_mode !== 'preprovisioned'; }).sort((a, b) => (order.get(a.server_id) ?? 999) - (order.get(b.server_id) ?? 999));
    const operation = S.keyBusy ? '<div class="key-operation" role="status" aria-live="polite" aria-busy="true"><span class="spinner" aria-hidden="true"></span><div><b>' + esc(t(S.keyOperation === 'checking' ? 'keys.checkingBot' : S.keyOperation === 'sending' ? 'keys.sendingTitle' : 'keys.creatingTitle')) + '</b><p>' + esc(t('keys.operationBody')) + '</p></div></div>' : '';
    const current = live.length ? '<section class="stack"><h2 class="sub">' + esc(t('keys.current')) + '</h2>' + live.map(p => { const s = serverPresentation(p.server_id); if (p.profile_kind === 'reality') { const ready = p.artifact_state === 'ready'; return '<article class="profile-row">' + profileRing(s, p.server_id) + '<div><b>' + esc(s.name) + '</b><span class="small muted">' + esc(s.country || '') + '</span><span class="small ' + (ready ? 'c-operational' : 'muted') + '">' + esc(t(ready ? 'keys.durableReady' : 'keys.durablePreparing')) + '</span>' + (ready ? '<span class="xs muted">' + esc(t('keys.durableUpdated', { version: p.artifact_version || 1 })) + '</span>' : '') + '</div>' + (ready ? '<span class="profile-actions"><button type="button" class="btn btn-primary" data-reality-send="' + esc(p.id) + '">' + esc(t('keys.sendAgain')) + '</button><button type="button" class="btn btn-ghost" data-reality-download="' + esc(p.id) + '">' + esc(t('keys.downloadAgain')) + '</button></span>' : '') + '</article>'; } const recovery = p.recovery_action === 'regenerate' ? '<button type="button" class="btn btn-primary" data-profile-recover="' + esc(p.id) + '">' + esc(t('keys.regenerate')) + '</button>' : ''; const stateKey = p.connection_state === 'confirmed' ? 'connected' : p.delivery_state === 'succeeded' ? 'delivered' : p.state; return '<article class="profile-row">' + profileRing(s, p.server_id) + '<div><b>' + esc(s.name) + '</b><span class="small muted">' + esc((s.country ? s.country + ' · ' : '') + t('keys.profileState.' + stateKey)) + '</span>' + (ruUnavailable(p.server_id) ? '<span class="xs c-degraded">' + esc(ruProfileHint(p.server_id)) + '</span>' : '') + (p.recovery_action === 'regenerate' ? '<span class="xs c-degraded">' + esc(t('keys.regenerateHint')) + '</span>' : '') + '</div><span class="profile-actions">' + recovery + '<button type="button" class="btn btn-ghost btn-danger" data-profile-revoke="' + esc(p.id) + '">' + esc(t('keys.revoke')) + '</button></span></article>'; }).join('') + '</section><div class="divider"></div>' : '';
    if (!grants.length) {
      const pending = S.access && S.access.request && S.access.request.state === 'pending';
      const empty = !live.length && !preparing.length && ((S.access && S.access.grants) || []).some(g => g.state === 'active') ? '<section class="access-empty"><h2>' + esc(t('keys.noAvailableTitle')) + '</h2><p>' + esc(t('keys.noAvailableBody')) + '</p></section>' : !live.length ? (preparing.length ? '<section class="access-empty">' + ico('clock') + '<h2>' + esc(t('keys.durablePreparing')) + '</h2></section>' : '<section class="access-empty">' + ico(pending ? 'clock' : 'key') + '<h2>' + esc(t(pending ? 'access.pendingTitle' : 'access.requestTitle')) + '</h2><p>' + esc(t(pending ? 'access.pendingBody' : 'keys.noAccess')) + '</p>' + (pending ? '<span class="chip chip-fresh">' + esc(t('access.pendingBadge')) + '</span>' : '<button type="button" class="btn btn-primary" id="keys-request">' + esc(t('access.requestAction')) + '</button>') + '</section>') : '';
      if (S.keyStep !== 4) return '<div class="screen keys-screen"><h1 class="title" id="screen-title" tabindex="-1">' + esc(t('keys.title')) + '</h1>' + current + empty + '</div>';
    }
    let body = '';
    if (S.keyStep === 1) body = operation + '<h2 class="sub">' + esc(t('keys.chooseServer')) + '</h2><p class="small muted key-hint">' + esc(t('keys.chooseHint')) + '</p><div class="key-servers">' + grants.map(g => { const s = serverPresentation(g.server_id), cat = accessServer(g.server_id); const busy = S.keyBusy && S.keyServer === g.server_id; const unavailable = ruUnavailable(g.server_id) || cat && !['available', 'low'].includes(cat.availability); const label = t('keys.serverLabel', { server: s.name, country: s.country || '', state: ruUnavailable(g.server_id) ? ruLabel(g.server_id) : s.state === 'unknown' ? '' : t('status.state.' + s.state) }); return '<button type="button" class="key-server-card" data-key-server="' + esc(g.server_id) + '" aria-label="' + esc(label) + '" ' + (S.keyBusy || unavailable ? 'disabled' : '') + '>' + keyRing(s, g.server_id) + '<span class="key-server-main"><span class="key-server-name"><b>' + esc(s.name) + '</b>' + (recommendedForUser(g.server_id) ? '<span class="chip chip-rec">' + ico('star') + esc(t('status.recommended')) + '</span>' : '') + '</span><span class="key-server-meta">' + esc([s.country, cat && cat.purpose, ruUnavailable(g.server_id) ? ruLabel(g.server_id) : unavailable ? t('keys.availability.' + cat.availability) : (s.state !== 'unknown' ? t('status.state.' + s.state) : '')].filter(Boolean).join(' · ')) + '</span></span><span class="key-server-action">' + (busy ? '<span class="spinner spinner-small" aria-hidden="true"></span>' : '') + esc(busy ? t('keys.wait') : t('keys.receive')) + (busy ? '' : ico('chevron', 'chev')) + '</span></button>'; }).join('') + '</div>';
    else if (S.keyStep === 2) body = '<h2 class="sub">' + esc(t('keys.botStartTitle')) + '</h2><p>' + esc(t('keys.botStartBody')) + '</p>' + (S.help && S.help.bot_url ? '<button type="button" class="btn btn-primary btn-block" id="key-open-bot">' + esc(t('keys.openBot')) + '</button>' : '') + '<button type="button" class="btn btn-ghost btn-block" id="key-check-bot">' + esc(t('keys.checkAgain')) + '</button>';
    else if (S.keyStep === 4) body = '<div class="key-success" role="status">' + ico('check') + '<h2 class="sub">' + esc(t(S.keySuccessMethod === 'download' ? 'keys.savedTitle' : 'keys.sentTitle')) + '</h2><p>' + esc(t('keys.importSteps')) + '</p><ol><li>' + esc(t('keys.import1')) + '</li><li>' + esc(t('keys.import2')) + '</li><li>' + esc(t('keys.import3')) + '</li></ol></div>' + (grants.length ? '<button type="button" class="btn btn-primary btn-block" id="key-continue">' + esc(t('keys.continue')) + '</button>' : '') + '<button type="button" class="btn btn-ghost btn-block" id="key-help">' + esc(t('keys.openHelp')) + '</button>';
    else { const startRequired = S.keyDeliveryError === 'TELEGRAM_BOT_START_REQUIRED'; body = '<h2 class="sub">' + esc(t(startRequired ? 'keys.botStartTitle' : 'keys.deliveryProblem')) + '</h2><p>' + esc(t(startRequired ? 'keys.botStartBody' : 'keys.deliveryProblemBody')) + '</p>' + (startRequired && S.help && S.help.bot_url ? '<button type="button" class="btn btn-primary btn-block" id="key-open-bot">' + esc(t('keys.openBot')) + '</button>' : '') + '<button type="button" class="btn ' + (startRequired ? 'btn-ghost' : 'btn-primary') + ' btn-block" id="key-send">' + esc(t('keys.sendTelegram')) + '</button>' + (S.keyDownloadStarted ? '<div class="banner banner-info" role="status">' + ico('info') + '<div>' + esc(t('keys.downloadStarted')) + '</div></div><button type="button" class="btn btn-primary btn-block" id="key-confirm-saved">' + esc(t('keys.confirmSaved')) + '</button>' : '<button type="button" class="btn btn-ghost btn-block" id="key-download">' + esc(t('keys.download')) + '</button>') + '<p class="small muted">' + esc(t('keys.once')) + '</p>'; }
    return '<div class="screen keys-screen"><h1 class="title" id="screen-title" tabindex="-1">' + esc(t('keys.title')) + '</h1>' + current + '<section class="stack key-wizard">' + body + '</section></div>';
  }
  function profileText() {
    const d = S.keyResult && S.keyResult.delivery, extra = (d && d.extra) || {};
    return S.keyMaterial.buildConfig({ address: d.address, dns: d.dns, serverPublicKey: d.server_public_key,
      presharedKey: d.preshared_key, endpoint: d.endpoint, allowedIPs: extra.allowed_ips,
      persistentKeepalive: extra.persistent_keepalive, MTU: extra.MTU,
      Jc: extra.Jc, Jmin: extra.Jmin, Jmax: extra.Jmax, S1: extra.S1, S2: extra.S2, S3: extra.S3, S4: extra.S4,
      H1: extra.H1, H2: extra.H2, H3: extra.H3, H4: extra.H4,
      I1: extra.I1, I2: extra.I2, I3: extra.I3, I4: extra.I4, I5: extra.I5,
      HeaderProtectionKey: extra.HeaderProtectionKey, ContentPaddingAddition: extra.ContentPaddingAddition,
      RekeyAfterTime: extra.RekeyAfterTime, RekeyTimeout: extra.RekeyTimeout,
      RejectAfterTime: extra.RejectAfterTime, KeepaliveTimeout: extra.KeepaliveTimeout,
      MaxHandshakeAttempts: extra.MaxHandshakeAttempts, RandomTrailers: extra.RandomTrailers,
      DisableCookies: extra.DisableCookies });
  }
  function bindKeys() {
    const retryLoad = $('#keys-retry-load'); if (retryLoad) retryLoad.addEventListener('click', () => { S.profilesState = 'loading'; render(); load(); });
    const request = $('#keys-request'); if (request) request.addEventListener('click', async () => {
      if (!api) return toast(t('access.requested'));
      request.disabled = true;
      try { await api.requestAccess(); toast(t('access.requested')); await load(); }
      catch (e) { request.disabled = false; toast(t('error.generic', { code: (e && e.code) || 'HTTP_ERROR' })); }
    });
    root.querySelectorAll('[data-profile-revoke]').forEach(b => b.addEventListener('click', () => openSheet('<h2>' + esc(t('keys.revoke')) + '</h2><p>' + esc(t('keys.revokeConfirm')) + '</p><div class="acts"><button type="button" class="btn btn-ghost" data-close>' + esc(t('action.cancel')) + '</button><button type="button" class="btn btn-primary" data-confirm data-busy-label="' + esc(t('keys.revokingTitle')) + '">' + esc(t('action.confirm')) + '</button></div><p class="sheet-progress" data-progress hidden aria-live="polite">' + esc(t('keys.revokeOperationBody')) + '</p>', b,
      async () => { const ok = await apiAction(() => api.revokeProfile(b.getAttribute('data-profile-revoke'), uuid())); if (!ok) return false; S.keyStep = 1; await load(); return true; })));
    root.querySelectorAll('[data-profile-recover]').forEach(b => b.addEventListener('click', async () => {
      b.disabled = true; track('profile_recovery_started', {});
      try { await api.recoverProfile(b.getAttribute('data-profile-recover'), uuid()); S.keyStep = 1; await load(); track('profile_recovery_succeeded', {}); }
      catch (e) { b.disabled = false; toast(t('error.generic', { code: (e && e.code) || 'RECOVERY_FAILED' })); }
    }));
    root.querySelectorAll('[data-reality-send]').forEach(b => b.addEventListener('click', async () => {
      b.disabled = true;
      try { await api.sendProfile(b.getAttribute('data-reality-send')); toast(t('keys.sentTelegram')); await load(); }
      catch (e) { b.disabled = false; toast(t((e && e.code) === 'TELEGRAM_BOT_START_REQUIRED' ? 'keys.botStartToast' : 'error.generic', { code: (e && e.code) || 'TELEGRAM_DELIVERY_FAILED' })); }
    }));
    root.querySelectorAll('[data-reality-download]').forEach(b => b.addEventListener('click', () => {
      const a = document.createElement('a'); a.href = api.profileFileUrl(b.getAttribute('data-reality-download'));
      a.download = ''; document.body.appendChild(a); a.click(); a.remove(); toast(t('keys.downloadStartedToast'));
    }));
    root.querySelectorAll('[data-key-server]').forEach(b => b.addEventListener('click', async () => {
      if (!api || !window.VpnPulseAccessKeys) return toast(t('error.generic', { code: 'KEYGEN_UNAVAILABLE' }));
      S.keyServer = b.getAttribute('data-key-server');
      S.keyBusy = true; S.keyOperation = 'checking'; S.keyDeliveryError = null; S.keyDownloadStarted = false; render();
      try {
        await deliveryPreflight();
        S.keyOperation = 'creating'; render();
        const material = window.VpnPulseAccessKeys.generate();
        S.keyMaterial = material; protectSecret(true);
        const result = await api.issueProfile(S.keyServer, material.publicKey, uuid());
        if (!result.delivery) throw { code: 'PROFILE_ALREADY_DELIVERED' };
        S.keyResult = result; S.keyOperation = 'sending'; render(); track('profile_issued', { server_public_id: S.keyServer });
        await api.sendProfile(result.profile_id, profileText());
        const successServer = S.keyServer; destroyMaterial(); S.keyBusy = false; S.keyOperation = null;
        S.keySuccessServer = successServer; S.keySuccessMethod = 'telegram'; S.keyStep = 4; track('profile_delivery_succeeded', { server_public_id: successServer });
        toast(t('keys.sentTelegram')); await load();
        return;
      } catch (e) {
        S.keyBusy = false; S.keyOperation = null;
        if (S.keyMaterial && S.keyResult) { S.keyDeliveryError = e && e.code; S.keyStep = 3; render(); toast(t(S.keyDeliveryError === 'TELEGRAM_BOT_START_REQUIRED' ? 'keys.botStartToast' : 'keys.deliveryRetry')); return; }
        destroyMaterial(); S.keyDeliveryError = e && e.code;
        if (S.keyDeliveryError === 'TELEGRAM_BOT_START_REQUIRED') { S.keyStep = 2; track('profile_delivery_preflight_failed', { server_public_id: S.keyServer, error_code: S.keyDeliveryError }); }
        else S.keyStep = 1;
        render(); toast(t(S.keyDeliveryError === 'TELEGRAM_BOT_START_REQUIRED' ? 'keys.botStartToast' : 'error.generic', { code: S.keyDeliveryError || 'HTTP_ERROR' }));
      }
    }));
    const send = $('#key-send'); if (send) send.addEventListener('click', async () => {
      try {
        send.disabled = true;
        await api.sendProfile(S.keyResult.profile_id, profileText());
        const successServer = S.keyServer; destroyMaterial(); S.keyBusy = false; S.keyStep = 4; S.keySuccessServer = successServer; S.keySuccessMethod = 'telegram';
        track('profile_delivery_succeeded', { server_public_id: successServer }); toast(t('keys.sentTelegram')); await load();
      } catch (e) { S.keyDeliveryError = e && e.code; send.disabled = false; if (S.keyDeliveryError === 'TELEGRAM_BOT_START_REQUIRED') render(); toast(t(S.keyDeliveryError === 'TELEGRAM_BOT_START_REQUIRED' ? 'keys.botStartToast' : 'error.generic', { code: S.keyDeliveryError || 'TELEGRAM_DELIVERY_FAILED' })); }
    });
    const openBot = $('#key-open-bot'); if (openBot) openBot.addEventListener('click', () => { const url = S.help && S.help.bot_url; if (!url) return; if (tg && tg.openTelegramLink) tg.openTelegramLink(url); else window.location.href = url; });
    const checkBot = $('#key-check-bot'); if (checkBot) checkBot.addEventListener('click', async () => {
      checkBot.disabled = true;
      try { await deliveryPreflight(); S.keyStep = 1; S.keyDeliveryError = null; render(); }
      catch (e) { checkBot.disabled = false; S.keyDeliveryError = e && e.code; toast(t('keys.botStartToast')); }
    });
    const continueKey = $('#key-continue'); if (continueKey) continueKey.addEventListener('click', () => { S.keyStep = 1; S.keyServer = null; S.keySuccessServer = null; S.keySuccessMethod = null; S.keyDownloadStarted = false; render(); });
    const keyHelp = $('#key-help'); if (keyHelp) keyHelp.addEventListener('click', () => { S.tab = 'help'; render(); root.scrollTop = 0; track('help_viewed', { entry_point: 'profile_success', overall_state: SC.overall }); });
    const download = $('#key-download'); if (download) download.addEventListener('click', () => {
      try {
        const text = profileText();
        const a = document.createElement('a'); a.href = URL.createObjectURL(new Blob([text], { type: 'text/plain' }));
        a.download = 'vpn-' + S.keyServer + '.conf'; a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 1000);
        S.keyDownloadStarted = true; track('profile_fallback_download_started', { server_public_id: S.keyServer });
        toast(t('keys.downloadStartedToast')); render();
      } catch (e) { toast(t('error.generic', { code: 'CONFIG_BUILD_FAILED' })); }
    });
    const confirmSaved = $('#key-confirm-saved'); if (confirmSaved) confirmSaved.addEventListener('click', async () => {
      confirmSaved.disabled = true;
      try {
        await api.confirmProfileDownload(S.keyResult.profile_id);
        const successServer = S.keyServer; destroyMaterial(); S.keySuccessServer = successServer;
        S.keySuccessMethod = 'download'; S.keyDownloadStarted = false; S.keyStep = 4;
        track('profile_fallback_download_confirmed', { server_public_id: successServer }); toast(t('keys.saved')); render();
      } catch (e) {
        confirmSaved.disabled = false;
        toast(t('error.generic', { code: (e && e.code) || 'DOWNLOAD_CONFIRMATION_FAILED' }));
      }
    });
  }
  function helpScreen() {
    const steps = [1, 2, 3, 4].map(n => '<div class="step"><button type="button" class="step-btn" aria-expanded="' + (S.open === 'h' + n) + '" aria-controls="hs-' + n + '" data-step="' + n + '" data-event="help_step_opened"><span class="n">' + n + '</span><span>' + esc(t('help.step' + n + '.title')) + '</span>' + ico('chevron-down', 'chev') + '</button><div class="step-body" id="hs-' + n + '" ' + (S.open === 'h' + n ? '' : 'hidden') + '>' + esc(t('help.step' + n + '.body')) + '</div></div>').join('');
    const why = SC.overall === 'unavailable' ? t('help.whyIncident') : SC.overall === 'unknown' ? t('help.whyUnknown') : t('help.whyOk');
    return '<div class="screen"><h1 class="title" id="screen-title" tabindex="-1">' + esc(t('help.title')) + '</h1><div class="small"><span class="muted">' + esc(t('help.current')) + ':</span> <span class="c-' + SC.overall + '"><span class="state-dot"></span></span> <b>' + esc(t('status.' + SC.overall)) + '</b></div><div>' + steps + '</div>' + (contactAvailable() ? '<button type="button" class="btn btn-primary btn-block" data-contact="help" data-event="contact_admin_pressed">' + ico('send') + esc(t('help.contact')) + '</button>' : '') + '<details class="why"><summary>' + ico('help') + esc(t('help.why')) + '</summary><p>' + esc(why) + '</p></details></div>';
  }
  function bindHelp() {
    root.querySelectorAll('[data-step]').forEach(b => b.addEventListener('click', () => { const id = 'h' + b.getAttribute('data-step'); const was = S.open === id; S.open = was ? null : id; root.querySelectorAll('.step-btn').forEach(x => { const on = 'h' + x.getAttribute('data-step') === S.open; x.setAttribute('aria-expanded', String(on)); document.getElementById('hs-' + x.getAttribute('data-step')).hidden = !on; }); if (!was) track('help_step_opened', { step_id: id }); b.focus({ preventScroll: true }); }));
    root.querySelectorAll('[data-contact]').forEach(b => b.addEventListener('click', () => {
      track('contact_admin_pressed', { entry_point: b.getAttribute('data-contact'), overall_state: SC.overall });
      const url = S.help && S.help.contact_url;
      if (url) { if (tg && tg.openTelegramLink) tg.openTelegramLink(url); else window.open(url, '_blank', 'noopener'); }
      else toast(t('admin.demoAction'));
    }));
  }

  // ---------- admin ----------
  const adminSections = ['overview', 'people', 'keys', 'system'];
  function adminBytes(value) {
    if (value === null || value === undefined) return t('admin.usageCollecting');
    const units = S.lang === 'ru' ? ['Б', 'КБ', 'МБ', 'ГБ', 'ТБ'] : ['B', 'KB', 'MB', 'GB', 'TB'];
    let n = Number(value), i = 0;
    while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
    return (n >= 10 || i === 0 ? Math.round(n) : n.toFixed(1).replace('.', S.lang === 'ru' ? ',' : '.')) + ' ' + units[i];
  }
  function adminUsageText(record) {
    const state = record && record.usage_coverage_state;
    if (!record || state === 'collecting' || !record.usage_observed_days) return t('admin.usageCollecting');
    if (state === 'partial') {
      if (record.usage_present_peer_count) return adminBytes(record.usage_30d_bytes) + ' · ' + t('admin.usagePartialPeers', { covered: record.usage_covered_peer_count || 0, total: record.usage_present_peer_count });
      return adminBytes(record.usage_30d_bytes) + ' · ' + t('admin.usagePartial');
    }
    return adminBytes(record.usage_30d_bytes) + ' · ' + t('admin.observedDays', { n: record.usage_observed_days });
  }
  function adminSets() {
    const demoMembers = [], demoPeers = [];
    const registry = S.adminMembers || { coverage: { known_total: demoMembers.length, known_active: 0, group_member_count_estimate: demoMembers.length }, total: demoMembers.length, items: demoMembers };
    const peers = S.adminPeers || { total: demoPeers.length, items: demoPeers };
    const summary = S.adminSummary || {
      people_total: registry.coverage.known_total || registry.items.length,
      people_active: registry.coverage.known_active || registry.items.filter(m => m.membership_state === 'active').length,
      pending_requests: registry.items.filter(m => m.access_request).length,
      peers_total: peers.total || peers.items.length,
      peers_present: peers.items.filter(p => p.state === 'present').length,
      peers_missing: peers.items.filter(p => p.state === 'missing').length,
      peers_unlinked: peers.items.filter(p => !p.member_id && p.state === 'present').length,
      attention_total: registry.items.filter(m => m.access_request).length + peers.items.filter(p => !p.member_id || p.state === 'missing').length,
      traffic_30d_bytes: peers.items.some(p => p.usage_30d_bytes !== null) ? peers.items.reduce((n, p) => n + (p.usage_30d_bytes || 0), 0) : null
    };
    return { registry, peers, summary };
  }
  function memberName(m) { return m.display_name || (m.username ? '@' + m.username : t('admin.memberUnnamed')); }
  function adminNav() {
    const count = adminSets().summary.peers_unlinked;
    return '<nav class="admin-tabs" aria-label="' + esc(t('admin.sections')) + '">' + adminSections.map(id =>
      '<button type="button" data-admin-section="' + id + '" aria-current="' + (S.adminSection === id ? 'page' : 'false') + '">' + esc(t('admin.section.' + id)) + (id === 'keys' && count ? '<span class="admin-tab-badge">' + count + '</span>' : '') + '</button>'
    ).join('') + '</nav>';
  }
  function adminShell(title, body) {
    return '<div class="screen admin-screen"><div class="admin-heading"><span class="admin-eyebrow">' + esc(t('app.nav.admin')) + '</span><h1 class="title" id="screen-title" tabindex="-1">' + esc(title) + '</h1></div>' + adminNav() + body + '</div>';
  }
  function adminPersonRow(m) {
    const reason = (m.attention_reasons || [])[0];
    const flag = reason ? '<span class="admin-status warn">' + esc(t('admin.attentionReason.' + reason)) + '</span>' : m.membership_state !== 'active' ? '<span class="admin-status neutral">' + esc(t('admin.memberState.' + m.membership_state)) + '</span>' : '';
    const keys = m.present_key_count === undefined ? (m.profiles || []).length : m.present_key_count;
    const usage = adminUsageText(m);
    return '<button type="button" class="admin-person-row" data-admin-member="' + esc(m.id) + '" data-admin-anchor="' + esc(m.id) + '"><span class="admin-avatar" aria-hidden="true">' + esc(memberName(m).slice(0, 1).toUpperCase()) + '</span><span class="admin-person-main"><span><b>' + esc(memberName(m)) + '</b>' + flag + '</span><small>' + esc([m.username ? '@' + m.username : null, t('admin.supportCode', { code: m.support_id })].filter(Boolean).join(' · ')) + '</small></span><span class="admin-person-metrics"><b>' + esc(t('admin.keyCount', { n: keys })) + '</b><small>' + esc(usage) + '</small></span>' + ico('chevron', 'chev') + '</button>';
  }
  function adminOverview(A, data) {
    const s = data.summary;
    const cards = [['people', s.people_active + ' / ' + s.people_total, 'people'], ['key', s.peers_total, 'keys'], ['alert', s.attention_total, 'attention'], ['chart', adminBytes(s.traffic_30d_bytes), 'traffic']].map(x => '<div class="admin-kpi">' + ico(x[0]) + '<b>' + esc(x[1]) + '</b><span>' + esc(t('admin.kpi.' + x[2])) + '</span></div>').join('');
    const tasks = [];
    if (s.pending_requests) tasks.push(['people', 'attention', 'warn', t('admin.task.requests', { n: s.pending_requests })]);
    if (s.peers_unlinked) tasks.push(['keys', 'active_unlinked', 'warn', t('admin.task.unlinked', { n: s.peers_unlinked })]);
    if (s.peers_missing) tasks.push(['keys', 'problems', 'danger', t('admin.task.missing', { n: s.peers_missing })]);
    const attention = tasks.length ? tasks.map(x => '<button class="admin-task ' + x[2] + '" data-admin-section="' + x[0] + '" data-admin-preset-target="' + x[1] + '">' + ico(x[2] === 'danger' ? 'x' : 'alert') + '<b>' + esc(x[3]) + '</b>' + ico('chevron', 'chev') + '</button>').join('') : '<div class="admin-ok">' + ico('check') + '<div><b>' + esc(t('admin.noAttention')) + '</b><span>' + esc(t('admin.noAttentionBody')) + '</span></div></div>';
    const recent = data.registry.items.slice(0, 4).map(adminPersonRow).join('');
    return adminShell(t('admin.section.overview'), '<label class="admin-search admin-global-search">' + ico('search') + '<span class="sr-only">' + esc(t('admin.globalSearch')) + '</span><input id="admin-global-search" type="search" placeholder="' + esc(t('admin.globalSearchPlaceholder')) + '"></label><section class="admin-kpis">' + cards + '</section><section class="admin-panel"><div class="section-head"><h2>' + esc(t('admin.attention')) + '</h2></div><div class="admin-tasks">' + attention + '</div></section><section class="admin-panel"><div class="section-head"><h2>' + esc(t('admin.recentPeople')) + '</h2><button class="btn btn-text" data-admin-section="people">' + esc(t('admin.viewAll')) + '</button></div><div class="admin-people-list">' + (recent || '<p class="muted">' + esc(t('admin.noPeople')) + '</p>') + '</div></section>');
  }
  const adminPresets = { people: ['all', 'attention', 'no_keys', 'inactive', 'left'], keys: ['all', 'active_unlinked', 'unlinked', 'never', 'problems'] };
  const adminSorts = { people: ['attention:desc', 'last_activity:desc', 'last_activity:asc', 'traffic:desc', 'key_count:desc', 'name:asc', 'first_seen:desc'], keys: ['attention:desc', 'last_handshake:desc', 'last_handshake:asc', 'traffic:desc', 'owner:asc', 'server:asc', 'label:asc', 'first_seen:desc', 'address:asc'] };
  function adminFilterDefs(section) {
    const common = [
      ['server_id', SC.list.map(server => [server.id, server.name])],
      ['activity', ['24h', '7d', '30d', 'inactive', 'never'].map(v => [v, t('admin.option.activity.' + v)])],
      ['source', ['managed', 'legacy'].map(v => [v, t('admin.option.source.' + v)])],
      ['traffic', ['collecting', 'partial', 'zero', 'lt_1gb', '1_10gb', 'gt_10gb'].map(v => [v, t('admin.option.traffic.' + v)])]
    ];
    if (section === 'people') return [
      ['membership_state', ['active', 'left', 'banned', 'unknown'].map(v => [v, t('admin.memberState.' + v)])],
      ['attention', ['managed_peer_missing', 'revocation_needs_review', 'delivery_failed', 'pending_access_request', 'active_member_without_key', 'left_member_with_present_key', 'bot_not_ready_for_pending_delivery', 'inactive_review'].map(v => [v, t('admin.attentionReason.' + v)])],
      ['key_count', ['none', '1', '2_3', '4_plus'].map(v => [v, t('admin.option.key_count.' + v)])], ...common,
      ['bot_state', ['ready', 'blocked', 'unknown'].map(v => [v, t('admin.option.bot_state.' + v)])],
      ['grant_state', ['active', 'suspended', 'none'].map(v => [v, t('admin.option.grant_state.' + v)])]
    ];
    return [
      ['assignment', ['linked', 'unlinked'].map(v => [v, t('admin.option.assignment.' + v)])],
      ...common,
      ['state', ['present', 'missing', 'revoked'].map(v => [v, t('admin.option.state.' + v)])],
      ['role', ['primary', 'reserve', 'legacy'].map(v => [v, t('admin.option.role.' + v)])],
      ['method', ['managed', 'manual', 'imported'].map(v => [v, t('admin.option.method.' + v)])],
      ['conflict', ['same_server', 'duplicate_address'].map(v => [v, t('admin.option.conflict.' + v)])]
    ];
  }
  function adminAppliedFilters(section) {
    const list = S.adminLists[section], defs = adminFilterDefs(section), labels = Object.fromEntries(defs);
    if (section === 'keys') labels.owner_id = S.adminOwnerOptions.map(member => [member.id, memberName(member) + ' · ' + member.support_id]);
    const chips = Object.keys(list.filters).filter(key => list.filters[key]).map(key => {
      const values = list.filters[key].split(',').map(value => ((labels[key] || []).find(item => item[0] === value) || [value, value])[1]);
      return '<button type="button" class="admin-filter-chip" data-admin-remove-filter="' + esc(key) + '">' + esc(t('admin.filterLabel.' + key) + ': ' + values.join(', ')) + ' ×</button>';
    });
    return chips.length ? '<div class="admin-applied">' + chips.join('') + '<button type="button" class="btn btn-text" data-admin-clear-filters>' + esc(t('admin.clearFilters')) + '</button></div>' : '';
  }
  function adminDirectoryHeader(section, title, placeholder, page) {
    const list = S.adminLists[section], facets = page.facets || {}, filterCount = Object.values(list.filters).filter(Boolean).length;
    const presets = adminPresets[section].map(id => '<button type="button" data-admin-preset="' + id + '" aria-pressed="' + (list.preset === id) + '">' + esc(t('admin.preset.' + section + '.' + id)) + (facets[id] !== undefined ? ' <span>' + facets[id] + '</span>' : '') + '</button>').join('');
    const status = S.adminListBusy ? t('admin.updating') : t('admin.resultCount', { n: page.total || 0 });
    return '<div class="section-head"><div><h2>' + esc(title) + '</h2><p aria-live="polite">' + esc(status) + '</p></div></div><label class="admin-search">' + ico('search') + '<span class="sr-only">' + esc(placeholder) + '</span><input id="admin-search" type="search" autocomplete="off" value="' + esc(list.q) + '" placeholder="' + esc(placeholder) + '"></label><div class="admin-filters" role="group">' + presets + '</div><div class="admin-directory-tools"><button type="button" class="btn btn-ghost" data-admin-open-filters>' + esc(t('admin.filters') + (filterCount ? ' · ' + filterCount : '')) + '</button><button type="button" class="btn btn-ghost" data-admin-open-sort>' + esc(t('admin.sort.' + list.sort + '.' + list.direction)) + '</button></div>' + adminAppliedFilters(section);
  }
  function adminSortHeader(section, key, label) {
    const list = S.adminLists[section], active = list.sort === key;
    return '<th scope="col" aria-sort="' + (active ? (list.direction === 'asc' ? 'ascending' : 'descending') : 'none') + '"><button type="button" data-admin-direct-sort="' + esc(key) + '">' + esc(label) + (active ? ' ' + (list.direction === 'asc' ? '↑' : '↓') : '') + '</button></th>';
  }
  function adminPeopleTable(items) {
    const rows = items.map(m => '<tr data-admin-anchor="' + esc(m.id) + '"><td><button type="button" class="admin-table-link" data-admin-member="' + esc(m.id) + '"><b>' + esc(memberName(m)) + '</b><small>' + esc([m.username ? '@' + m.username : null, m.support_id].filter(Boolean).join(' · ')) + '</small></button></td><td>' + esc(t('admin.memberState.' + m.membership_state)) + '</td><td>' + esc(String(m.present_key_count || 0)) + '</td><td>' + esc(adminUsageText(m)) + '</td><td>' + esc(m.last_vpn_activity_at ? adminDate(m.last_vpn_activity_at) : t('admin.activity.never')) + '</td></tr>').join('');
    return '<div class="admin-table-wrap"><table class="admin-directory-table"><thead><tr>' + adminSortHeader('people', 'name', t('admin.owner')) + '<th scope="col">' + esc(t('admin.status')) + '</th>' + adminSortHeader('people', 'key_count', t('admin.kpi.keys')) + adminSortHeader('people', 'traffic', t('admin.trafficObserved')) + adminSortHeader('people', 'last_activity', t('admin.lastHandshake')) + '</tr></thead><tbody>' + rows + '</tbody></table></div>';
  }
  function adminPeersTable(items) {
    const rows = items.map(p => '<tr data-admin-anchor="' + esc(p.id) + '"><td>' + esc(sname(p.server_id)) + '</td><td><button type="button" class="admin-table-link" data-admin-peer="' + esc(p.id) + '"><b>' + esc(p.client_label || '•••• ' + p.fingerprint.slice(-6)) + '</b><small>' + esc((p.allowed_ips || []).join(', ') || '—') + '</small></button></td><td>' + esc(p.member_display_name || p.member_username || p.member_support_id || t('admin.unlinked')) + '</td><td>' + esc(adminUsageText(p)) + '</td><td>' + esc(p.state === 'missing' ? t('admin.peerState.missing') : t('admin.peerState.' + p.state)) + '</td></tr>').join('');
    return '<div class="admin-table-wrap"><table class="admin-directory-table"><thead><tr>' + adminSortHeader('keys', 'server', t('admin.server')) + adminSortHeader('keys', 'label', t('admin.peerLabel')) + adminSortHeader('keys', 'owner', t('admin.owner')) + adminSortHeader('keys', 'traffic', t('admin.trafficObserved')) + '<th scope="col">' + esc(t('admin.status')) + '</th></tr></thead><tbody>' + rows + '</tbody></table></div>';
  }
  function adminListFooter(page) {
    if (S.adminSnapshotChanged) return '<div class="admin-list-message" role="status"><span>' + esc(t('admin.snapshotChanged')) + '</span><button class="btn btn-primary" data-admin-refresh-list>' + esc(t('admin.refreshList')) + '</button></div>';
    if (S.adminListError) return '<div class="admin-list-message"><span>' + esc(t('admin.listError')) + '</span><button class="btn btn-ghost" data-admin-retry>' + esc(t('action.retry')) + '</button></div>';
    if (S.adminListBusy) return '<div class="admin-list-message" role="status"><span class="spinner" aria-hidden="true"></span>' + esc(t('admin.updating')) + '</div>';
    return page.next_cursor ? '<button type="button" class="btn btn-ghost admin-load-more" data-admin-load-more>' + esc(t('admin.loadMore')) + '</button>' : '';
  }
  function adminPeople(data) {
    const rows = data.registry.items.map(adminPersonRow).join('');
    return adminShell(t('admin.section.people'), '<section class="admin-panel admin-directory">' + adminDirectoryHeader('people', t('admin.peopleTitle'), t('admin.memberSearchPlaceholder'), data.registry) + '<div class="admin-people-list admin-mobile-directory">' + rows + '</div>' + adminPeopleTable(data.registry.items) + (!rows && !S.adminListBusy ? '<p class="admin-empty">' + esc(t('admin.searchEmpty')) + '</p>' : '') + adminListFooter(data.registry) + '</section>');
  }
  function adminServerVisual(serverId) {
    const s = byId(serverId) || { id: serverId, name: sname(serverId), cc: '', country: serverId, state: 'unknown', uptime24: '—' };
    return '<span class="admin-server-visual">' + ring(s, 'sm') + '<span><b>' + esc(s.name) + '</b><small>' + esc(s.country || serverId) + '</small></span></span>';
  }
  function adminPeerRow(p) {
    const badge = p.state === 'missing' ? '<span class="admin-status danger">' + esc(t('admin.peerState.missing')) + '</span>' : p.member_id ? '<span class="admin-status ok">' + esc(p.member_display_name || p.member_username || p.member_support_id || t('admin.linked')) + '</span>' : '<span class="admin-status warn">' + esc(t('admin.unlinked')) + '</span>';
    const action = !p.member_id ? '<button class="btn btn-primary admin-peer-action" data-link-peer="' + esc(p.id) + '">' + esc(t('admin.link')) + '</button>' : p.assignment_method === 'manual' ? '<button class="btn btn-ghost admin-peer-action" data-unlink-peer="' + esc(p.id) + '">' + esc(t('admin.unlink')) + '</button>' : '';
    const traffic = adminUsageText(p);
    return '<article class="admin-peer-row" data-admin-anchor="' + esc(p.id) + '"><button type="button" class="admin-peer-open" data-admin-peer="' + esc(p.id) + '"><span class="admin-peer-top">' + adminServerVisual(p.server_id) + badge + '</span><span class="admin-peer-info"><span><small>' + esc(t('admin.peerLabel')) + '</small><b>' + esc(p.client_label || '•••• ' + p.fingerprint.slice(-6)) + '</b></span><span><small>' + esc(t('admin.address')) + '</small><b>' + esc((p.allowed_ips || []).join(', ') || '—') + '</b></span><span><small>' + esc(t('admin.lastHandshake')) + '</small><b>' + esc(p.latest_handshake_at ? adminDate(p.latest_handshake_at) : t('admin.activity.never')) + '</b></span><span><small>' + esc(t('admin.trafficObserved')) + '</small><b>' + esc(traffic) + '</b></span></span></button>' + action + '</article>';
  }
  function adminKeys(data) {
    const rows = data.peers.items.map(adminPeerRow).join('');
    return adminShell(t('admin.section.keys'), '<section class="admin-panel admin-directory">' + adminDirectoryHeader('keys', t('admin.keysTitle'), t('admin.keysSearchPlaceholder'), data.peers) + '<div class="admin-peer-list admin-mobile-directory">' + rows + '</div>' + adminPeersTable(data.peers.items) + (!rows && !S.adminListBusy ? '<p class="admin-empty">' + esc(t('admin.searchEmpty')) + '</p>' : '') + adminListFooter(data.peers) + '</section>');
  }
  function adminMember(data, id) {
    const detail = S.adminMemberDetail;
    if (!detail || !detail.member || detail.member.id !== id) return adminShell(t('admin.section.people'), '<button class="btn btn-text admin-back" data-admin-back>' + ico('chevron') + esc(t('action.back')) + '</button><div class="admin-list-message" role="status"><span class="spinner" aria-hidden="true"></span>' + esc(t('admin.loadingDetails')) + '</div>');
    const m = detail.member, mine = detail.peers || [], total = detail.usage && detail.usage.total_bytes;
    const request = m.access_request ? '<div class="admin-request"><div><b>' + esc(t('admin.accessRequested')) + '</b><span>' + esc(t('admin.requestMeta', { id: m.access_request.id.slice(0, 8), time: new Date(m.access_request.created_at).toLocaleString() })) + '</span></div><button class="btn btn-ghost btn-danger" data-deny-request="' + esc(m.access_request.id) + '">' + esc(t('admin.requestDeny')) + '</button></div>' : '';
    const grants = SC.list.map(s => { const g = (m.grants || []).find(x => x.server_id === s.id && x.state !== 'revoked'), p = mine.find(x => x.server_id === s.id); let buttons = '';
      if (!g) buttons = '<button class="btn btn-primary" data-grant-member="' + esc(id) + '" data-grant-server="' + esc(s.id) + '">' + esc(t('admin.grant')) + '</button>';
      else if (g.state === 'suspended') buttons = '<button class="btn btn-primary" data-grant-state="active" data-grant-id="' + esc(g.id) + '" data-grant-server="' + esc(s.id) + '">' + esc(t('admin.resume')) + '</button>';
      else buttons = '<button class="btn btn-ghost" data-grant-state="suspended" data-grant-id="' + esc(g.id) + '" data-grant-server="' + esc(s.id) + '">' + esc(t('admin.suspend')) + '</button><button class="btn btn-ghost btn-danger" data-grant-state="revoked" data-grant-id="' + esc(g.id) + '" data-grant-server="' + esc(s.id) + '">' + esc(t('admin.revoke')) + '</button>';
      return '<div class="admin-grant-row">' + adminServerVisual(s.id) + '<div class="admin-grant-state"><b>' + esc(g ? (p ? t('admin.profileReady') : t('admin.profileNotCreated')) : t('admin.noAccess')) + '</b><small>' + esc(p ? adminBytes(p.usage_30d_bytes) : t('admin.noKey')) + '</small></div><div class="admin-grant-actions">' + buttons + '</div></div>'; }).join('');
    return adminShell(memberName(m), '<button class="btn btn-text admin-back" data-admin-back>' + ico('chevron') + esc(t('action.back')) + '</button><section class="admin-profile-card"><span class="admin-avatar large">' + esc(memberName(m).slice(0, 1)) + '</span><div><h2>' + esc(memberName(m)) + '</h2><p>' + esc([m.username ? '@' + m.username : null, t('admin.supportCode', { code: m.support_id }), t('admin.memberState.' + m.membership_state)].filter(Boolean).join(' · ')) + '</p></div><div class="admin-profile-stat"><b>' + esc(adminBytes(total)) + '</b><span>' + esc(t('admin.trafficObserved')) + '</span></div></section>' + request + '<section class="admin-panel"><div class="section-head"><h2>' + esc(t('admin.accessAndKeys')) + '</h2></div><div class="admin-grants">' + grants + '</div></section>');
  }
  function adminDate(value) { if (!value) return '—'; try { return new Date(value).toLocaleString(S.lang === 'ru' ? 'ru-RU' : 'en-GB'); } catch (e) { return value; } }
  function adminPeer(data, id) {
    const cached = data.peers.items.find(x => x.id === id), p = (S.adminPeerDetail && S.adminPeerDetail.id === id) ? S.adminPeerDetail : cached;
    if (!p) { S.adminPeerId = null; S.adminPeerDetail = null; return adminKeys(data); }
    const owner = p.member_id ? (p.member_display_name || (p.member_username ? '@' + p.member_username : p.member_support_id)) : t('admin.unlinked');
    const days = (p.usage || []).slice(0, 14).map(day => '<div class="admin-usage-day"><span>' + esc(day.day) + '</span><b>' + esc(adminBytes((day.rx_bytes || 0) + (day.tx_bytes || 0))) + '</b></div>').join('');
    const action = !p.member_id ? '<button class="btn btn-primary" data-link-peer="' + esc(p.id) + '">' + esc(t('admin.link')) + '</button>' : p.assignment_method === 'manual' ? '<button class="btn btn-ghost btn-danger" data-unlink-peer="' + esc(p.id) + '">' + esc(t('admin.unlink')) + '</button>' : '';
    const fields = [[t('admin.peerLabel'), p.client_label || '•••• ' + p.fingerprint.slice(-6)], [t('admin.fingerprint'), p.fingerprint], [t('admin.address'), (p.allowed_ips || []).join(', ') || '—'], [t('admin.owner'), owner], [t('admin.peerSource'), t('admin.peerSource.' + p.source)], [t('admin.firstSeen'), adminDate(p.first_seen_at)], [t('admin.lastSeen'), adminDate(p.last_seen_at)], [t('admin.lastHandshake'), adminDate(p.latest_handshake_at)]];
    return adminShell(t('admin.keyDetail'), '<button class="btn btn-text admin-back" data-admin-peer-back>' + ico('chevron') + esc(t('action.back')) + '</button><section class="admin-panel admin-peer-detail"><div class="admin-peer-top">' + adminServerVisual(p.server_id) + '<span class="admin-status ' + (p.state === 'missing' ? 'danger' : p.member_id ? 'ok' : 'warn') + '">' + esc(p.state === 'missing' ? t('admin.peerState.missing') : owner) + '</span></div><div class="admin-detail-grid">' + fields.map(x => '<div><small>' + esc(x[0]) + '</small><b>' + esc(x[1]) + '</b></div>').join('') + '</div><div class="admin-inline-actions">' + action + '</div></section><section class="admin-panel"><div class="section-head"><h2>' + esc(t('admin.trafficHistory')) + '</h2><b>' + esc(adminBytes(p.usage_30d_bytes)) + '</b></div><div class="admin-usage-list">' + (days || '<p class="muted">' + esc(t('admin.usageCollecting')) + '</p>') + '</div></section>');
  }
  function adminSystem(A) {
    const att = A.attention.length ? '<div class="attn">' + A.attention.map(a => '<div><span class="lp ' + a.sev + '">' + ico(sevIcon[a.sev]) + '</span><span>' + esc(a.text) + '</span></div>').join('') + '</div>' : '<p class="muted">' + esc(t('admin.noAttention')) + '</p>';
    const probes = ['pc', 'android', 'abroad'].map(k => { const p = A.probes[k] || {}, name = t('admin.probe.' + k); return '<div class="probe-row"><div><div class="pn"><span class="state-dot"></span>' + esc(name) + '</div><div class="pm">' + esc(p.enrolled === false ? t('admin.notEnrolled') : (p.lastMin !== undefined ? t('admin.lastReport', { duration: dur(p.lastMin) }) : t('status.unknown'))) + '</div></div>' + (p.enrolled === false ? '<button class="btn btn-ghost" data-enroll="' + k + '">' + esc(t('admin.enroll')) + '</button>' : '<button class="btn btn-ghost" data-revoke="' + esc(name) + '" data-probe="' + esc(p.id || '') + '">' + esc(t('admin.revoke')) + '</button>') + '</div>'; }).join('');
    const services = '<div class="svc">' + Object.keys(A.services).map(k => '<div><span class="state-dot"></span><span>' + esc(k) + '</span><small class="muted">' + esc(t('admin.state.' + A.services[k])) + '</small></div>').join('') + '</div>';
    const doctor = '<div class="doctor"><div class="res"><b>' + esc(t('admin.doctor.' + A.doctor.result)) + '</b></div>' + A.doctor.items.map(item => '<div class="item"><b>' + esc(item.name) + '</b><span class="muted">' + esc(item.next) + '</span>' + (item.cmd ? copyRow(item.cmd) : '') + '</div>').join('') + (A.nextCommand && !A.doctor.items.length ? copyRow(A.nextCommand) : '') + '</div>';
    const noteVal = noteDraft !== null ? noteDraft : (SC.note ? SC.note.text : '');
    const note = '<textarea class="note-input" id="note-input" maxlength="' + SC.noteMax + '" placeholder="' + esc(t('admin.note.placeholder')) + '">' + esc(noteVal) + '</textarea><div class="admin-inline-actions"><button class="btn btn-primary" id="note-save">' + esc(t('action.save')) + '</button>' + (SC.note ? '<button class="btn btn-ghost btn-danger" id="note-del">' + esc(t('admin.note.delete')) + '</button>' : '') + '</div>';
    return adminShell(t('admin.section.system'), '<section class="admin-panel"><div class="section-head"><h2>' + esc(t('admin.attention')) + '</h2></div>' + att + '</section><section class="admin-panel"><div class="section-head"><h2>' + esc(t('admin.probes')) + '</h2></div>' + probes + '</section><section class="admin-panel"><div class="section-head"><h2>' + esc(t('admin.services')) + '</h2></div>' + services + '</section><section class="admin-panel"><div class="section-head"><h2>' + esc(t('admin.doctor')) + '</h2></div>' + doctor + '</section><section class="admin-panel"><div class="section-head"><h2>' + esc(t('admin.note')) + '</h2></div>' + note + '</section>');
  }
  function adminScreen() {
    const A = SC.adminData; if (!A) return '<div class="screen"><h1 class="title">' + esc(t('admin.title')) + '</h1></div>';
    const data = adminSets(); if (S.adminPeerId) return adminPeer(data, S.adminPeerId); if (S.adminMemberId) return adminMember(data, S.adminMemberId);
    if (S.adminSection === 'people') return adminPeople(data); if (S.adminSection === 'keys') return adminKeys(data); if (S.adminSection === 'system') return adminSystem(A); return adminOverview(A, data);
  }
  const probeKinds = { pc: 'pc', android: 'android', abroad: 'abroad' }, probeCaps = { pc: ['report_pc'], android: ['report_mobile'], abroad: ['report_abroad'] };
  let adminSearchTimer = null;
  function resetAdminListPosition(section) {
    const list = S.adminLists[section]; if (!list) return;
    list.scroll = 0; list.anchorId = null; list.loadedCount = 0;
  }
  function adminDetailUrl(kind, id) {
    const url = new URL(location.href); url.searchParams.delete('member'); url.searchParams.delete('peer');
    url.searchParams.set('admin', S.adminSection); if (kind && id) url.searchParams.set(kind, id);
    return url.pathname + '?' + url.searchParams.toString();
  }
  function openAdminDetail(kind, id) {
    const section = kind === 'member' ? 'people' : 'keys', list = S.adminLists[section];
    if (list) { list.scroll = root.scrollTop; list.anchorId = id; list.loadedCount = (kind === 'member' ? S.adminMembers : S.adminPeers)?.items?.length || list.loadedCount; persistAdminList(section); }
    S.adminMemberId = kind === 'member' ? id : null; S.adminMemberDetail = null;
    S.adminPeerId = kind === 'peer' ? id : null; S.adminPeerDetail = kind === 'peer' ? (adminSets().peers.items.find(x => x.id === id) || null) : null;
    history.pushState({ adminDetail: kind, id }, '', adminDetailUrl(kind, id)); render();
    const request = kind === 'member' ? api.adminMember(id) : api.adminPeer(id);
    request.then(detail => { if ((kind === 'member' ? S.adminMemberId : S.adminPeerId) === id) { if (kind === 'member') S.adminMemberDetail = detail; else S.adminPeerDetail = detail; render(); } })
      .catch(() => { if ((kind === 'member' ? S.adminMemberId : S.adminPeerId) !== id) return; history.back(); S.adminListError = kind === 'member' ? 'MEMBER_DETAIL_FAILED' : 'PEER_DETAIL_FAILED'; });
  }
  function setAdminSection(section, preset) {
    S.adminSection = section; S.adminMemberId = null; S.adminMemberDetail = null; S.adminPeerId = null; S.adminPeerDetail = null; S.adminListError = null;
    if (preset && S.adminLists[section]) { S.adminLists[section].preset = preset; resetAdminListPosition(section); }
    if (S.adminLists[section]) S.adminRestoreScroll = true;
    const url = new URL(location.href); url.searchParams.set('admin', section); url.searchParams.delete('member'); url.searchParams.delete('peer'); history.replaceState(history.state, '', url.pathname + '?' + url.searchParams.toString());
    track('admin_section_opened', { surface: section });
    if (['people', 'keys'].includes(section)) {
      persistAdminList(section);
      if (api) refreshAdminList(section, false); else render();
    } else render();
  }
  function adminFilterSheet(origin) {
    const section = S.adminSection, list = S.adminLists[section], defs = adminFilterDefs(section);
    const ownerChoices = () => S.adminOwnerOptions.map(member => '<label><input type="radio" name="owner-filter" value="' + esc(member.id) + '"' + (list.filters.owner_id === member.id ? ' checked' : '') + '><span>' + esc(memberName(member) + ' · ' + member.support_id) + '</span></label>').join('');
    const ownerField = section === 'keys' ? '<fieldset class="admin-filter-group admin-owner-filter"><legend>' + esc(t('admin.filterLabel.owner_id')) + '</legend><label class="admin-owner-search"><span class="sr-only">' + esc(t('admin.ownerSearchPlaceholder')) + '</span><input id="admin-owner-search" type="search" autocomplete="off" placeholder="' + esc(t('admin.ownerSearchPlaceholder')) + '"></label><div id="admin-owner-results">' + ownerChoices() + '</div></fieldset>' : '';
    const fields = ownerField + defs.map(def => { const selected = new Set((list.filters[def[0]] || '').split(',').filter(Boolean)); return '<fieldset class="admin-filter-group"><legend>' + esc(t('admin.filterLabel.' + def[0])) + '</legend>' + def[1].map(option => '<label><input type="checkbox" data-filter-key="' + esc(def[0]) + '" value="' + esc(option[0]) + '"' + (selected.has(option[0]) ? ' checked' : '') + '><span>' + esc(option[1]) + '</span></label>').join('') + '</fieldset>'; }).join('');
    const bd = openSheet('<h2>' + esc(t('admin.filters')) + '</h2><div class="admin-filter-sheet">' + fields + '</div><div class="acts"><button class="btn btn-ghost" data-admin-filter-reset>' + esc(t('admin.clearFilters')) + '</button><button class="btn btn-ghost" data-close>' + esc(t('action.cancel')) + '</button><button class="btn btn-primary" data-confirm>' + esc(t('admin.showResults')) + '</button></div>', origin, () => {
      const filters = {}; defs.forEach(def => { const values = Array.from(bd.querySelectorAll('[data-filter-key="' + def[0] + '"]:checked')).map(input => input.value); if (values.length) filters[def[0]] = values.join(','); });
      const owner = bd.querySelector('input[name="owner-filter"]:checked'); if (owner) filters.owner_id = owner.value;
      list.filters = filters; resetAdminListPosition(section); track('admin_filter_applied', { surface: section, filter: Object.keys(filters).join(',') || 'none' }); refreshAdminList(section, false); return true;
    });
    bd.querySelector('[data-admin-filter-reset]').addEventListener('click', () => bd.querySelectorAll('input[type="checkbox"],input[type="radio"]').forEach(input => { input.checked = false; }));
    const ownerSearch = bd.querySelector('#admin-owner-search');
    if (ownerSearch) {
      let timer = null;
      ownerSearch.addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(async () => {
        if (adminOwnerController) adminOwnerController.abort(); adminOwnerController = new AbortController();
        const results = bd.querySelector('#admin-owner-results'); results.innerHTML = '<span class="spinner spinner-small" aria-hidden="true"></span>' + esc(t('admin.updating'));
        try { S.adminOwnerOptions = await loadAdminOwnerOptions(ownerSearch.value, adminOwnerController.signal); results.innerHTML = ownerChoices() || '<p class="muted">' + esc(t('admin.searchEmpty')) + '</p>'; }
        catch (e) { if (!e || e.code !== 'ABORTED') results.innerHTML = '<p class="muted">' + esc(t('admin.listError')) + '</p>'; }
      }, 250); });
    }
  }
  function adminSortSheet(origin) {
    const section = S.adminSection, list = S.adminLists[section], selected = list.sort + ':' + list.direction;
    const options = adminSorts[section].map(value => { const parts = value.split(':'); return '<label class="admin-sort-option"><input type="radio" name="admin-sort" value="' + value + '"' + (value === selected ? ' checked' : '') + '><span>' + esc(t('admin.sort.' + parts[0] + '.' + parts[1])) + '</span></label>'; }).join('');
    const bd = openSheet('<h2>' + esc(t('admin.sortTitle')) + '</h2><div class="admin-sort-list">' + options + '</div><div class="acts"><button class="btn btn-ghost" data-close>' + esc(t('action.cancel')) + '</button><button class="btn btn-primary" data-confirm>' + esc(t('action.apply')) + '</button></div>', origin, () => { const choice = bd.querySelector('input[name="admin-sort"]:checked'); if (!choice) return false; const parts = choice.value.split(':'); list.sort = parts[0]; list.direction = parts[1]; resetAdminListPosition(section); track('admin_sort_changed', { surface: section, result: list.sort, to: list.direction }); refreshAdminList(section, false); return true; });
  }
  function bindAdmin() {
    bindCopy();
    root.querySelectorAll('[data-admin-section]').forEach(b => b.addEventListener('click', () => setAdminSection(b.getAttribute('data-admin-section'), b.getAttribute('data-admin-preset-target'))));
    root.querySelectorAll('[data-admin-member]').forEach(b => b.addEventListener('click', () => { const id = b.getAttribute('data-admin-member'); track('admin_member_opened', { from: S.adminSection }); if (api) openAdminDetail('member', id); }));
    root.querySelectorAll('[data-admin-peer]').forEach(b => b.addEventListener('click', () => { const id = b.getAttribute('data-admin-peer'); track('admin_peer_opened', { from: S.adminSection }); if (api) openAdminDetail('peer', id); }));
    const back = $('[data-admin-back]'); if (back) back.addEventListener('click', () => history.back());
    const peerBack = $('[data-admin-peer-back]'); if (peerBack) peerBack.addEventListener('click', () => history.back());
    const globalSearch = $('#admin-global-search'); if (globalSearch) globalSearch.addEventListener('change', () => { S.adminLists.people.q = globalSearch.value; track('admin_search_used', { surface: 'overview', input: globalSearch.value.length }); setAdminSection('people'); });
    const search = $('#admin-search'); if (search) { search.addEventListener('input', () => { const list = S.adminLists[S.adminSection]; list.q = search.value; resetAdminListPosition(S.adminSection); clearTimeout(adminSearchTimer); adminSearchTimer = setTimeout(() => { track('admin_search_used', { surface: S.adminSection, input: list.q.length }); refreshAdminList(S.adminSection, false); }, 300); }); search.addEventListener('keydown', e => { if (e.key === 'Enter') { clearTimeout(adminSearchTimer); resetAdminListPosition(S.adminSection); refreshAdminList(S.adminSection, false); } }); }
    root.querySelectorAll('[data-admin-preset]').forEach(b => b.addEventListener('click', () => { S.adminLists[S.adminSection].preset = b.getAttribute('data-admin-preset'); resetAdminListPosition(S.adminSection); track('admin_filter_applied', { surface: S.adminSection, filter: b.getAttribute('data-admin-preset') }); refreshAdminList(S.adminSection, false); }));
    root.querySelectorAll('[data-admin-remove-filter]').forEach(b => b.addEventListener('click', () => { delete S.adminLists[S.adminSection].filters[b.getAttribute('data-admin-remove-filter')]; resetAdminListPosition(S.adminSection); refreshAdminList(S.adminSection, false); }));
    const clear = $('[data-admin-clear-filters]'); if (clear) clear.addEventListener('click', () => { const list = S.adminLists[S.adminSection]; list.q = ''; list.filters = {}; resetAdminListPosition(S.adminSection); refreshAdminList(S.adminSection, false); });
    const filterButton = $('[data-admin-open-filters]'); if (filterButton) filterButton.addEventListener('click', async () => { if (S.adminSection === 'keys' && api) { try { S.adminOwnerOptions = await loadAdminOwnerOptions(''); } catch (e) { S.adminOwnerOptions = []; } } adminFilterSheet(filterButton); });
    const sortButton = $('[data-admin-open-sort]'); if (sortButton) sortButton.addEventListener('click', () => adminSortSheet(sortButton));
    root.querySelectorAll('[data-admin-direct-sort]').forEach(button => button.addEventListener('click', () => {
      const list = S.adminLists[S.adminSection], key = button.getAttribute('data-admin-direct-sort');
      list.direction = list.sort === key && list.direction === 'asc' ? 'desc' : 'asc'; list.sort = key;
      resetAdminListPosition(S.adminSection); refreshAdminList(S.adminSection, false);
    }));
    const more = $('[data-admin-load-more]'); if (more) more.addEventListener('click', () => refreshAdminList(S.adminSection, true));
    const retry = $('[data-admin-retry]'); if (retry) retry.addEventListener('click', () => refreshAdminList(S.adminSection, false));
    const refreshList = $('[data-admin-refresh-list]'); if (refreshList) refreshList.addEventListener('click', () => refreshAdminList(S.adminSection, false));
    root.querySelectorAll('[data-link-peer]').forEach(b => b.addEventListener('click', async () => { const peer = b.getAttribute('data-link-peer'), record = adminSets().peers.items.find(x => x.id === peer) || S.adminPeerDetail || {}; let members = []; try { members = (await api.adminMembers({ membership_state: 'active', sort: 'name', direction: 'asc', limit: 100 })).items; } catch (e) { /* sheet explains the empty state */ } const options = members.map(m => '<option value="' + esc(m.id) + '">' + esc(memberName(m) + ' · ' + m.support_id) + '</option>').join(''); openSheet('<h2>' + esc(t('admin.linkTitle')) + '</h2><p><b>' + esc(sname(record.server_id)) + ' · ' + esc(record.client_label || record.fingerprint || '') + '</b></p><p>' + esc(t('admin.linkBody')) + '</p><label class="sheet-field">' + esc(t('admin.choosePerson')) + '<select id="peer-member-select">' + options + '</select></label><label class="sheet-field">' + esc(t('admin.keyRole')) + '<select id="peer-role-select"><option value="legacy">' + esc(t('admin.keyRole.legacy')) + '</option><option value="reserve">' + esc(t('admin.keyRole.reserve')) + '</option><option value="primary">' + esc(t('admin.keyRole.primary')) + '</option></select></label><p data-progress hidden>' + esc(t('admin.saving')) + '</p><div class="acts"><button class="btn btn-ghost" data-close>' + esc(t('action.cancel')) + '</button><button class="btn btn-primary" data-confirm data-busy-label="' + esc(t('admin.saving')) + '"' + (options ? '' : ' disabled') + '>' + esc(t('admin.link')) + '</button></div>', b, () => { track('admin_peer_link_started', { from: 'keys' }); return apiAction(() => api.assignPeer(peer, $('#peer-member-select').value, $('#peer-role-select').value)).then(ok => { track(ok ? 'admin_peer_link_completed' : 'admin_peer_link_failed', { result: ok ? 'ok' : 'failed' }); if (ok) { S.adminPeerId = null; S.adminPeerDetail = null; load(); } return ok; }); }); }));
    root.querySelectorAll('[data-unlink-peer]').forEach(b => b.addEventListener('click', () => openSheet('<h2>' + esc(t('admin.unlinkTitle')) + '</h2><p>' + esc(t('admin.unlinkBody')) + '</p><div class="acts"><button class="btn btn-ghost" data-close>' + esc(t('action.cancel')) + '</button><button class="btn btn-primary" data-confirm>' + esc(t('admin.unlink')) + '</button></div>', b, () => apiAction(() => api.unassignPeer(b.getAttribute('data-unlink-peer'))).then(ok => { if (ok) { S.adminPeerDetail = null; load(); } return ok; }))));
    root.querySelectorAll('[data-deny-request]').forEach(b => b.addEventListener('click', () => openSheet('<h2>' + esc(t('admin.requestDeny')) + '</h2><p>' + esc(t('admin.requestDenyConfirm')) + '</p><div class="acts"><button class="btn btn-ghost" data-close>' + esc(t('action.cancel')) + '</button><button class="btn btn-primary" data-confirm>' + esc(t('action.confirm')) + '</button></div>', b, () => apiAction(() => api.denyAccessRequest(b.getAttribute('data-deny-request'))).then(ok => { if (ok) load(); return ok; }))));
    root.querySelectorAll('[data-grant-member]').forEach(b => b.addEventListener('click', () => { const server = b.getAttribute('data-grant-server'), member = S.adminMemberDetail && S.adminMemberDetail.member; openSheet('<h2>' + esc(t('admin.grantConfirmTitle')) + '</h2><p>' + esc(t('admin.grantConfirmBodyNamed', { person: memberName(member || {}), server: sname(server) })) + '</p><div class="acts"><button class="btn btn-ghost" data-close>' + esc(t('action.cancel')) + '</button><button class="btn btn-primary" data-confirm>' + esc(t('action.confirm')) + '</button></div>', b, () => { track('admin_access_action_started', { result: 'grant' }); return apiAction(() => api.grantAccess(b.getAttribute('data-grant-member'), server, 'owner_admin')).then(ok => { track(ok ? 'admin_access_action_completed' : 'admin_access_action_failed', { result: ok ? 'grant' : 'failed' }); if (ok) load(); return ok; }); }); }));
    root.querySelectorAll('[data-grant-state]').forEach(b => b.addEventListener('click', () => { const state = b.getAttribute('data-grant-state'), member = S.adminMemberDetail && S.adminMemberDetail.member; openSheet('<h2>' + esc(t('admin.grantStateTitle')) + '</h2><p><b>' + esc(memberName(member || {})) + ' · ' + esc(sname(b.getAttribute('data-grant-server'))) + '</b></p><p>' + esc(t('admin.grantStateBody.' + state)) + '</p><div class="acts"><button class="btn btn-ghost" data-close>' + esc(t('action.cancel')) + '</button><button class="btn btn-primary" data-confirm>' + esc(t('action.confirm')) + '</button></div>', b, () => { track('admin_access_action_started', { result: state }); return apiAction(() => api.setGrantState(b.getAttribute('data-grant-id'), state)).then(ok => { track(ok ? 'admin_access_action_completed' : 'admin_access_action_failed', { result: ok ? state : 'failed' }); if (ok) load(); return ok; }); }); }));
    root.querySelectorAll('[data-enroll]').forEach(b => b.addEventListener('click', () => { const k = b.getAttribute('data-enroll'); if (!api) return enrollSheet(SC.adminData.enrollCode || '—', b); api.createEnrollment(probeKinds[k], probeCaps[k]).then(r => enrollSheet(r.code, b)); }));
    root.querySelectorAll('[data-revoke]').forEach(b => b.addEventListener('click', () => openSheet('<h2>' + esc(t('admin.revoke')) + '</h2><p>' + esc(t('admin.revokeConfirm', { name: b.getAttribute('data-revoke') })) + '</p><div class="acts"><button class="btn btn-ghost" data-close>' + esc(t('action.cancel')) + '</button><button class="btn btn-primary" data-confirm>' + esc(t('action.confirm')) + '</button></div>', b, () => apiAction(() => api.revokeProbe(b.getAttribute('data-probe'))).then(ok => { if (ok) load(); return ok; }))));
    const ni = $('#note-input'); if (ni) ni.addEventListener('input', () => { noteDraft = ni.value; }); const ns = $('#note-save'); if (ns) ns.addEventListener('click', () => { const value = ni.value.trim(); if (value) apiAction(() => api.putNote(value)).then(ok => { if (ok) { noteDraft = null; load(); } }); }); const nd = $('#note-del'); if (nd) nd.addEventListener('click', () => apiAction(() => api.deleteNote()).then(ok => { if (ok) load(); }));
  }
  function enrollSheet(code, origin) {
    openSheet('<h2>' + esc(t('admin.enroll.title')) + '</h2><div class="code" aria-live="polite">' + esc(code) + '</div><p class="small muted">' + esc(t('admin.enroll.body')) + '</p><div class="acts"><button type="button" class="btn btn-ghost" data-copy="' + esc(code) + '">' + ico('copy') + esc(t('action.copy')) + '</button><button type="button" class="btn btn-primary" data-close>' + esc(t('action.close')) + '</button></div>', origin);
  }
  function openSheet(html, origin, onConfirm) {
    const bd = document.createElement('div'); bd.className = 'sheet-backdrop'; bd.innerHTML = '<div class="sheet" role="dialog" aria-modal="true">' + html + '</div>';
    document.body.appendChild(bd);
    const close = () => { bd.remove(); document.removeEventListener('keydown', onKey); if (origin) origin.focus({ preventScroll: true }); };
    const onKey = e => { if (e.key === 'Escape') close(); };
    document.addEventListener('keydown', onKey);
    bd.addEventListener('click', e => { if (e.target === bd) close(); });
    bd.querySelectorAll('[data-close]').forEach(b => b.addEventListener('click', close));
    bd.querySelectorAll('[data-confirm]').forEach(b => b.addEventListener('click', async () => {
      if (!onConfirm) { toast(t('admin.demoAction')); close(); return; }
      const original = b.innerHTML, busyLabel = b.getAttribute('data-busy-label');
      bd.setAttribute('aria-busy', 'true');
      bd.querySelectorAll('button').forEach(button => { button.disabled = true; });
      const progress = bd.querySelector('[data-progress]'); if (progress) progress.hidden = false;
      if (busyLabel) b.innerHTML = '<span class="spinner spinner-small" aria-hidden="true"></span>' + esc(busyLabel);
      const ok = await onConfirm();
      if (ok === false) { bd.removeAttribute('aria-busy'); bd.querySelectorAll('button').forEach(button => { button.disabled = false; }); if (progress) progress.hidden = true; b.innerHTML = original; return; }
      close();
    }));
    bd.querySelectorAll('[data-copy]').forEach(b => b.addEventListener('click', () => copy(b.getAttribute('data-copy'))));
    const f = bd.querySelector('button'); if (f) f.focus();
    return bd;
  }

  // ---------- render / routing ----------
  function render() {
    applyTheme(); renderHeader(); renderNav();
    let html;
    if (S.tab === 'status') html = S.server ? serverScreen(S.server) : statusScreen();
    else if (S.tab === 'events') html = eventsScreen();
    else if (S.tab === 'keys') html = keysScreen();
    else if (S.tab === 'help') html = helpScreen();
    else html = adminScreen();
    root.innerHTML = html;
    if (S.tab === 'status') { S.server ? bindServer() : bindStatus(); }
    else if (S.tab === 'events') bindEvents(); else if (S.tab === 'help') bindHelp(); else if (S.tab === 'admin') bindAdmin(); else if (S.tab === 'keys') bindKeys();
    if (S.tab === 'admin' && ['people', 'keys'].includes(S.adminSection) && !S.adminMemberId && !S.adminPeerId && S.adminRestoreScroll) {
      const list = S.adminLists[S.adminSection], target = Number(list.scroll || 0), anchor = list.anchorId;
      S.adminRestoreScroll = false;
      requestAnimationFrame(() => {
        const matches = anchor ? Array.from(root.querySelectorAll('[data-admin-anchor]')).filter(node => node.offsetParent !== null && node.getAttribute('data-admin-anchor') === anchor) : [];
        if (matches.length) matches[0].scrollIntoView({ block: 'center' }); else root.scrollTop = target;
      });
    }
    drawCharts();
    document.body.setAttribute('data-scenario', SC.id); document.body.setAttribute('data-source', SC.source || MODE);
    try { document.dispatchEvent(new CustomEvent('vpnpulse:render', { detail: { lang: S.lang, scenario: S.scenario, role: S.role, tab: S.tab, server: S.server, source: SC.source } })); } catch (e) { /* old webview */ }
  }
  window.addEventListener('popstate', async () => {
    if (S.server) {
      S.server = null; render();
      root.scrollTop = S.scrollPos;
      const row = root.querySelector('.srow[data-server="' + S.originRow + '"]'); if (row) row.focus({ preventScroll: true });
      return;
    }
    const route = new URL(location.href), member = route.searchParams.get('member'), peer = route.searchParams.get('peer');
    S.adminMemberId = member; S.adminPeerId = peer; S.adminMemberDetail = null; S.adminPeerDetail = null;
    if (member || peer) {
      S.tab = 'admin'; S.adminSection = route.searchParams.get('admin') || (member ? 'people' : 'keys'); render();
      try { if (member) S.adminMemberDetail = await api.adminMember(member); else S.adminPeerDetail = await api.adminPeer(peer); } catch (e) { S.adminListError = member ? 'MEMBER_DETAIL_FAILED' : 'PEER_DETAIL_FAILED'; }
    } else if (S.tab === 'admin') { S.adminRestoreScroll = true; }
    render();
  });
  if (tg) { try { tg.ready(); tg.expand(); tg.BackButton.onClick(() => history.back()); if (S.theme === 'auto' && tg.colorScheme) document.documentElement.setAttribute('data-theme', tg.colorScheme); } catch (e) { /* not in Telegram */ } }
  window.addEventListener('resize', drawCharts);
  const mq = window.matchMedia('(prefers-color-scheme: dark)'); if (mq.addEventListener) mq.addEventListener('change', drawCharts);

  // ---------- showcase controls (not part of the product) ----------
  function applyShowcase(o) {
    let reload = false;
    if (o.scenario) { S.scenario = o.scenario; S.eventsState = 'ok'; S.eventsPage = 1; noteDraft = null; reload = true; }
    if (o.role) { S.role = o.role; S.sessionRole = null; if (S.role !== 'admin' && S.tab === 'admin') S.tab = 'status'; reload = true; }
    if (o.theme) S.theme = o.theme;
    if (o.lang) { S.lang = o.lang; store.set('lang', S.lang); reload = true; }
    if (o.text200 !== undefined) S.text200 = o.text200;
    if (o.showcase) document.body.setAttribute('data-showcase', o.showcase);
    if (o.screen) { const m = o.screen.match(/^server:(\w+)$/); if (m) { S.tab = 'status'; S.server = m[1]; S.open = 'checks'; } else { S.tab = o.screen; S.server = null; } }
    const p = reload ? load() : (render(), Promise.resolve());
    syncShowcase();
    return p;
  }
  function syncShowcase() {
    const sc = document.getElementById('sc-scenario'); if (sc) sc.value = S.scenario;
    document.querySelectorAll('[data-sc-role]').forEach(b => b.setAttribute('aria-pressed', String(b.getAttribute('data-sc-role') === S.role)));
    document.querySelectorAll('[data-sc-theme]').forEach(b => b.setAttribute('aria-pressed', String(b.getAttribute('data-sc-theme') === S.theme)));
    const tx = document.getElementById('sc-text'); if (tx) tx.setAttribute('aria-pressed', String(S.text200));
  }
  window.VPNPulseShowcase = { apply: applyShowcase, reload: load, mode: MODE, state: () => JSON.parse(JSON.stringify({ scenario: S.scenario, role: S.role, theme: S.theme, lang: S.lang, tab: S.tab, server: S.server, open: S.open, scrollPos: S.scrollPos, source: SC.source })), events, analytics: () => ({ queued: analytics.queue.length, sent: analytics.sent }), flush: flushAnalytics };
  const scSel = document.getElementById('sc-scenario');
  if (scSel) { Object.keys(FX.scenarios).forEach(id => { if (MODE === 'api' && id === 'loading') return; const o = document.createElement('option'); o.value = id; o.textContent = id; scSel.appendChild(o); }); scSel.addEventListener('change', () => applyShowcase({ scenario: scSel.value })); }
  document.querySelectorAll('[data-sc-role]').forEach(b => b.addEventListener('click', () => applyShowcase({ role: b.getAttribute('data-sc-role') })));
  document.querySelectorAll('[data-sc-theme]').forEach(b => b.addEventListener('click', () => applyShowcase({ theme: b.getAttribute('data-sc-theme') })));
  const scText = document.getElementById('sc-text'); if (scText) scText.addEventListener('click', () => applyShowcase({ text200: !S.text200 }));
  const scHide = document.getElementById('sc-hide'); if (scHide) scHide.addEventListener('click', () => applyShowcase({ showcase: 'hidden' }));
  const scLabel = document.querySelector('.showcase .sc-label'); if (scLabel && MODE === 'api') scLabel.textContent = 'Showcase · API';

  // ---------- boot ----------
  // When Telegram briefly hides the WebView to open the bot, keep the in-memory one-time secret.
  // A real WebView unload destroys its JS context anyway; while the secret exists Telegram's own
  // closing confirmation protects the user from an accidental close.
  history.replaceState({ tab: S.tab, server: S.server }, '');
  if (S.server) history.pushState({ tab: 'status', server: S.server }, '');
  render(); syncShowcase();
  if (MODE !== 'api') document.body.setAttribute('data-load', 'ready');
  ensureSession().catch(() => {}).finally(() => track('app_opened', { role: S.role, language: S.lang, theme: S.theme, viewport_bucket: window.innerWidth < 480 ? 'phone' : window.innerWidth < 1024 ? 'tablet' : 'desktop' }));
  if (MODE === 'api') { load().then(() => { if (!SC.loading && SC.api !== 'auth') track('status_ready', { overall_state: SC.overall, freshness_bucket: SC.freshnessMin === null ? 'none' : SC.freshnessMin <= 3 ? 'fresh' : 'stale', load_ms: 0, coverage: SC.coverageMissing ? 'partial' : 'full' }); }); scheduleRefresh(); }
  else if (!SC.loading && SC.api !== 'auth') track('status_ready', { overall_state: SC.overall, freshness_bucket: SC.freshnessMin === null ? 'none' : SC.freshnessMin <= 3 ? 'fresh' : 'stale', load_ms: 0, coverage: SC.coverageMissing ? 'partial' : 'full' });
})();
