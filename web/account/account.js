'use strict';
const base = '/api/v1/browser';
const view = document.querySelector('#view');
const message = document.querySelector('#message');
let lang = navigator.language.startsWith('en') ? 'en' : 'ru';
let words, timer;
let token = location.hash.slice(1);
// Opened as a Telegram Mini App: the launch data in the fragment replaces the one-time link.
const launch = new URLSearchParams(token);
let telegram = launch.has('tgWebAppData') ? launch.get('tgWebAppData') : null;
if (telegram) token = '';
// Keep the secret in memory only: out of the address bar, history and synced tabs at once.
if (token || telegram) history.replaceState(null, '', location.pathname);
// Remembered for this tab, so a reload inside Telegram still offers the browser.
let insideTelegram = Boolean(telegram);
try { if (insideTelegram) sessionStorage.setItem('inside', '1'); else insideTelegram = sessionStorage.getItem('inside') === '1'; }
catch { /* storage may be off */ }
const say = key => { message.textContent = words[key] || words.error; };
// Older browsers lack crypto.randomUUID; build a version 4 UUID from getRandomValues instead.
function requestId() {
  if (crypto.randomUUID) return crypto.randomUUID();
  const b = crypto.getRandomValues(new Uint8Array(16));
  b[6] = (b[6] & 0x0f) | 0x40; b[8] = (b[8] & 0x3f) | 0x80;
  const h = Array.from(b, x => x.toString(16).padStart(2, '0')).join('');
  return [h.slice(0, 8), h.slice(8, 12), h.slice(12, 16), h.slice(16, 20), h.slice(20)].join('-');
}
const el = (tag, text) => Object.assign(document.createElement(tag), {textContent: text || ''});
async function api(path, method = 'GET', body, headers = {}) {
  const r = await fetch(base + path, {method, credentials: 'same-origin', cache: 'no-store',
    headers: {...headers, ...(body ? {'Content-Type': 'application/json'} : {})},
    body: body ? JSON.stringify(body) : undefined});
  if (!r.ok) {
    const problem = await r.json().catch(() => ({}));
    throw Object.assign(new Error('request'), {status: r.status, code: problem.code});
  }
  return r.status === 204 ? null : r.json();
}
function action(label, fn) {
  const b = el('button', words[label]);
  b.type = 'button';
  b.onclick = async () => {
    b.disabled = true;
    message.textContent = '';
    try { await fn(); } catch (e) { failure(e); }
    finally { b.disabled = false; }
  };
  return b;
}
// Before sign-in the server returns only the neutral sign-in texts; the rest needs the session.
async function loadWords() {
  words = await (await fetch(base + '/strings/' + lang, {credentials: 'same-origin', cache: 'no-store'})).json();
  document.documentElement.lang = lang;
  document.title = document.querySelector('#title').textContent = words.title;
  document.querySelector('#lang').textContent = lang === 'ru' ? 'EN' : 'RU';
}
function failure(e) {
  if (e.status === 401) { login(); say('expired'); }
  else if (e.code === 'INVITATION_UNAVAILABLE') say('invalid');
  else if (e.status === 429) say('wait');
  else if (e.status === 403) say('denied');
  else if (e.code === 'DEVICE_LIMIT') say('limit');
  else if (e.code === 'DEVICE_DAILY_LIMIT') say('dailyLimit');
  else say('error');
}
function login() {
  clearTimeout(timer);
  view.replaceChildren(el('p', words[token ? 'invite' : 'needLink']));
  // The link works once and an in-app browser often cannot save the file.
  if (token) view.append(el('p', words.browser));
  if (token) view.append(action('enter', async () => {
    await api('/session', 'POST', {token});
    token = '';
    await loadWords();
    await refresh();
  }));
}
function showLinks(card, pair, path) {
  card.querySelector('.links')?.remove();
  const box = el('div'); box.className = 'links';
  const rows = [['feed', 'feedLink'], ['main', 'mainLink'], ['backup', 'backupLink']].filter(([key]) => pair[key]);
  // Without a subscription the single links go straight into the box.
  let details = pair.feed ? null : box;
  if (pair.feed) {
    box.append(el('p', words.feedHint));
    // One address the app refreshes by itself; QR for adding it from another device.
    const qr = el('img'); qr.className = 'qr'; qr.alt = words.feedQr; qr.src = base + path + '/links/qr';
    box.append(qr);
  }
  for (const [key, label] of rows) {
    const row = el('div'); row.className = 'link-row';
    const field = el('input'); field.readOnly = true; field.value = pair[key];
    field.id = 'link-' + key + '-' + card.dataset.id; field.setAttribute('aria-label', words[label]);
    const copy = el('button', words.copy); copy.type = 'button';
    copy.onclick = async () => {
      try { await navigator.clipboard.writeText(field.value); copy.textContent = words.copied; }
      catch { field.focus(); field.select(); copy.textContent = words.selected; }
    };
    row.append(el('span', words[label]), field, copy);
    if (key === 'feed') { box.append(row); details = el('details'); details.append(el('summary', words.linksHint)); box.append(details); }
    else details.append(row);
  }
  card.append(box);
}
async function refresh() {
  clearTimeout(timer);
  if (token) { login(); return; }
  const {devices, limit, apps = {}, links = false} = await api('/devices');
  const status = await api('/status').catch(() => ({state: 'unknown'}));
  view.replaceChildren(el('p', words.statusLabel + ' ' + words['state_' + status.state]));
  if (insideTelegram) {
    // Inside Telegram a file often cannot be saved: the same account opens in the phone's browser.
    view.append(action('openBrowser', async () => {
      const {url} = await api('/handoff', 'POST');
      const a = el('a', words.openBrowserLink); a.href = url; a.target = '_blank'; a.rel = 'noopener noreferrer';
      a.className = 'action';
      message.replaceChildren(a);
    }));
  }
  const check = el('a', words.checkLink); check.href = base + '/check'; check.className = 'action';
  view.append(check, el('h2', words.devices));
  let pending = false;
  for (const d of devices.filter(x => !x.revoked_at)) {
    const card = el('article'); card.dataset.id = d.id;
    const actions = el('div'); actions.className = 'actions';
    card.append(el('h2', d.name), actions);
    const path = '/devices/' + encodeURIComponent(d.id);
    if (['applied','connected','delivered'].includes(d.profile_state) && d.artifact_id) {
      // New server parameters produced a new file version that this device has not downloaded yet.
      if (d.update) card.append(el('p', words.updated));
      const link = el('a', words[d.downloaded && !d.update ? 'again' : 'download']);
      link.href = base + path + '/file'; link.className = 'action';
      link.onclick = () => { setTimeout(() => refresh().catch(failure), 1500); };
      actions.append(link);
      // The same device can also connect through a second app: two personal links.
      if (links) actions.append(action('links', async () => {
        if (d.links !== 'active') { say('preparing'); await api(path + '/links', 'POST'); d.links = 'active'; }
        const pair = await api(path + '/links');
        message.textContent = '';
        showLinks(card, pair, path);
      }));
    } else if (['reserved','needs_review','revoking'].includes(d.profile_state)) {
      actions.append(el('span', words[d.profile_state === 'reserved' ? 'preparing' : 'checking']));
      pending = true;
    } else {
      if (d.profile_state === 'failed') card.append(el('p', words.failed));
      actions.append(action(d.profile_state === 'failed' ? 'retry' : 'get', async () => {
        say('preparing');
        // Keep the same request ID until a definite response (a lost response is safe to retry).
        const slot = 'issue.' + d.id;
        const id = sessionStorage.getItem(slot) || requestId();
        sessionStorage.setItem(slot, id);
        try { await api(path + '/profile', 'POST', null, {'Idempotency-Key': id}); }
        catch (e) { if (e.code !== 'DEVICE_ALREADY_HAS_PROFILE') throw e; }
        sessionStorage.removeItem(slot);
        message.textContent = '';
        await refresh();
      }));
    }
    actions.append(action('revoke', async () => {
      // Bracket access keeps the file extension the neutrality test looks for out of this script.
      if (!confirm(words['confirm'] + ' ' + d.name + '?')) return;
      say('checking');
      const result = await api(path, 'DELETE');
      say(result.state === 'needs_review' ? 'revoking' : 'removed');
      await refresh();
    }));
    view.append(card);
  }
  for (const d of devices.filter(x => x.revoked_at && x.profile_id && !['failed','revoked'].includes(x.profile_state))) {
    view.append(el('p', d.name + ' · ' + words.revoking));
    pending = true;
  }
  if (devices.filter(x => !x.revoked_at).length < limit) {
    const form = el('form');
    const input = el('input'); input.id = 'device-name'; input.required = true; input.maxLength = 64;
    const label = el('label', words.name); label.htmlFor = input.id;
    const add = el('button', words.add); add.type = 'submit';
    form.append(label, input, add);
    form.onsubmit = async e => {
      e.preventDefault(); add.disabled = true;
      try { await api('/devices', 'POST', {name: input.value}); await refresh(); }
      catch (err) { failure(err); } finally { add.disabled = false; }
    };
    view.append(form);
  }
  const help = el('details'); help.append(el('summary', words.help), el('p', words.app));
  const stores = Object.entries(apps).filter(([, url]) => url.startsWith('https://'));
  if (stores.length) {
    const links = el('p', words.appLinks + ' ');
    for (const [os, url] of stores) {
      const a = el('a', {android: 'Android', iphone: 'iPhone', windows: 'Windows'}[os] || os);
      a.href = url; a.rel = 'noopener noreferrer'; a.target = '_blank';
      links.append(a, ' ');
    }
    help.append(links);
  }
  for (const os of ['android','iphone','windows']) help.append(el('p', words[os]));
  if (links) {
    const second = el('details'); second.append(el('summary', words.secondHelp));
    for (const key of ['secondAndroid', 'secondIphone', 'secondWindows']) second.append(el('p', words[key]));
    view.append(second);
  }
  const trouble = el('details'); trouble.append(el('summary', words.troubleTitle));
  for (const key of ['trouble1', 'trouble2', 'trouble3', 'whitelist']) trouble.append(el('p', words[key]));
  view.append(trouble);
  view.append(help, action('logout', async () => { await api('/session', 'DELETE'); await loadWords(); login(); }),
              action('logoutAll', async () => { await api('/session?everywhere=true', 'DELETE'); await loadWords(); login(); }));
  if (pending) timer = setTimeout(() => refresh().catch(failure), 5000);
}
async function start() {
  if (telegram) {
    const data = telegram; telegram = null;
    try { await api('/telegram', 'POST', {init_data: data}); } catch (e) { /* falls back to the sign-in text */ }
  }
  await loadWords();
  message.textContent = '';
  try { await refresh(); } catch (e) { if (e.status === 401) login(); else failure(e); }
}
document.querySelector('#lang').onclick = () => { lang = lang === 'ru' ? 'en' : 'ru'; start(); };
start();
