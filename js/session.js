// Shared by every page: the experiment session, tab storage and logging.
// Load before wellbeing.js and the page's own script.

// sessionStorage that never throws (it can be blocked in private windows).
const tabStore = {
  get: (key) => { try { return sessionStorage.getItem(key); } catch (_e) { return null; } },
  set: (key, value) => { try { sessionStorage.setItem(key, String(value)); } catch (_e) {} },
  del: (key) => { try { sessionStorage.removeItem(key); } catch (_e) {} },
};

const onlyDigits = (text) => [...String(text || '')].filter((c) => c >= '0' && c <= '9').join('');


// ---- Experiment session ----------------------------------------------------
// One experiment per browser tab: its folder name, seed and start time are kept
// in sessionStorage, so they survive reloads and trips between feed and inbox.

const StudySession = (() => {
  const keyOf = (pid) => 'study:' + pid;

  function pidFromUrl() {
    return onlyDigits(new URLSearchParams(location.search).get('pid')) || 'anon';
  }

  function current(pid) {
    try {
      const s = JSON.parse(tabStore.get(keyOf(pid)) || 'null');
      return s && s.id ? s : null;
    } catch (_e) {
      return null;
    }
  }

  // Ask the server for a new experiment (seed + data folder).
  // feedMode: 'random' or 'personal' (chosen on the landing page).
  async function start(pid, feedMode = 'random') {
    const q = new URLSearchParams({ pid, feed_mode: feedMode,
                                    tz_offset_min: new Date().getTimezoneOffset() });
    try { q.set('tz', Intl.DateTimeFormat().resolvedOptions().timeZone || ''); } catch (_e) {}
    const res = await fetch('/start?' + q, { method: 'POST' });
    if (!res.ok) throw new Error('could not start the session (' + res.status + ')');
    const info = await res.json();
    const s = { id: info.folder, seed: info.seed, feedMode: info.feed_mode,
                startedMs: info.started_ms, minutes: info.session_minutes };

    // Forget anything left in this tab by a previous experiment.
    try {
      Object.keys(sessionStorage)
        .filter((k) => k.endsWith(':' + pid) || k === 'returnFromInbox' || k === 'inboxReason')
        .forEach(tabStore.del);
    } catch (_e) {}
    tabStore.set(keyOf(pid), JSON.stringify(s));
    return s;
  }

  // The running experiment, or a new one if the page was opened directly.
  async function ensure(pid) {
    return current(pid) || start(pid);
  }

  // When the session's time is up: show the end screen and call onEnd once.
  // onEnd(alreadyOver) is true when the end was already logged before a reload.
  function watchEnd(pid, onEnd) {
    const check = () => {
      const s = current(pid);
      if (!s) return;
      const left = s.startedMs + s.minutes * 60000 - Date.now();
      if (left > 0) { setTimeout(check, Math.min(left, 1000)); return; }
      const alreadyOver = tabStore.get('ended:' + pid) === '1';
      tabStore.set('ended:' + pid, '1');
      showEndScreen();
      onEnd(alreadyOver);
    };
    check();
  }

  function showEndScreen() {
    const el = document.createElement('div');
    el.id = 'studyEnd';
    el.innerHTML = '<div><h1>Thank you!</h1><p>This part of the study is finished.<br>' +
                   'Please let the facilitator know.</p></div>';
    document.body.appendChild(el);
    document.documentElement.style.overflow = 'hidden';
    const block = (e) => { e.preventDefault(); e.stopImmediatePropagation(); };
    window.addEventListener('keydown', block, { capture: true });
    window.addEventListener('wheel', block, { capture: true, passive: false });
    window.addEventListener('touchmove', block, { capture: true, passive: false });
  }

  return { pidFromUrl, current, start, ensure, watchEnd };
})();


// ---- Logging ---------------------------------------------------------------
// Records are queued and sent to /log every 2 s. Until the page knows its
// session folder (setFolder), the queue just waits.
//   event  something happened          -> events.csv
//   diag   technical problem           -> diagnostics.csv
//   view   a video was on screen       -> views.csv
//   mouse  pointer move or click       -> mouse.csv
//   meta   a fact about the session    -> session.json

function createLog(page) {
  let folder = null;
  let queue = { events: [], views: [], mouse: [] };
  let meta = {};

  const isEmpty = () => !queue.events.length && !queue.views.length &&
                        !queue.mouse.length && !Object.keys(meta).length;

  // beacon = true when the page is closing (the browser still delivers it).
  function flush(beacon = false) {
    if (!folder || isEmpty()) return Promise.resolve();
    const batch = { folder, ...queue, meta };
    queue = { events: [], views: [], mouse: [] };
    meta = {};
    const body = JSON.stringify(batch);
    if (beacon && navigator.sendBeacon) {
      navigator.sendBeacon('/log', new Blob([body], { type: 'application/json' }));
      return Promise.resolve();
    }
    return fetch('/log', { method: 'POST', body, keepalive: body.length < 60000,
                           headers: { 'Content-Type': 'application/json' } })
      .catch(() => {
        // Server unreachable: put the batch back and try again next time.
        queue.events.unshift(...batch.events);
        queue.views.unshift(...batch.views);
        queue.mouse.unshift(...batch.mouse);
        meta = { ...batch.meta, ...meta };
      });
  }
  setInterval(flush, 2000);

  return {
    setFolder: (f) => { folder = f; },
    event: (event, detail, tiktok_id = '') =>
      queue.events.push({ t: Date.now(), page, event, tiktok_id, detail }),
    diag: (event, detail, tiktok_id = '') =>
      queue.events.push({ t: Date.now(), page, event, tiktok_id, detail, diag: true }),
    view: (view) => queue.views.push(view),
    mouse: (sample) => queue.mouse.push({ t: Date.now(), page, ...sample }),
    meta: (facts) => { meta = { ...meta, ...facts }; },
    flush,
  };
}
