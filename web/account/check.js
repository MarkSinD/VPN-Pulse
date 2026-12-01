'use strict';
// The connection check. The page itself (served only after sign-in) carries the two addresses; this
// public script names nothing. A reachable port answers an opaque request; a blocked one fails.
const page = document.querySelector('#check');
const result = document.querySelector('#result');
const base = '/api/v1/browser';
let words = {};

async function reach(url) {
  if (!url) return null;
  const stop = new AbortController();
  const timer = setTimeout(() => stop.abort(), 8000);
  try {
    await fetch(url + '?r=' + Date.now(), {mode: 'no-cors', cache: 'no-store', credentials: 'omit', signal: stop.signal});
    return true;
  } catch {
    return false;
  } finally {
    clearTimeout(timer);
  }
}

async function run(network, buttons) {
  buttons.forEach(b => { b.disabled = true; });
  result.textContent = words.checkRunning || '…';
  try {
    const [mainOk, backupOk] = await Promise.all([reach(page.dataset.main), reach(page.dataset.backup)]);
    const r = await fetch(base + '/check', {method: 'POST', credentials: 'same-origin', cache: 'no-store',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({network, main_ok: mainOk, backup_ok: backupOk})});
    const answer = await r.json();
    result.textContent = r.ok ? words['verdict_' + answer.verdict] : (words.error || '');
  } catch {
    result.textContent = words.error || '';
  } finally {
    buttons.forEach(b => { b.disabled = false; });
  }
}

(async () => {
  words = await (await fetch(base + '/strings/' + page.dataset.lang, {credentials: 'same-origin', cache: 'no-store'})).json();
  const buttons = Array.from(page.querySelectorAll('button[data-network]'));
  buttons.forEach(b => { b.onclick = () => run(b.dataset.network, buttons); });
})();
