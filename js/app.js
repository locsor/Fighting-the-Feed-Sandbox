// The feed page: a TikTok-style vertical feed of embedded TikTok players,
// with our own controls on top, the wellbeing interventions and logging.
//
// Each video sits in a ".video-slot" div. The slot on screen is "active".
// TikTok's player is an iframe we control with postMessage commands
// (play, pause, seekTo, mute, unMute) and that reports back with messages
// (onPlayerReady, onStateChange, onCurrentTime, onMute, onPlayerError).

// ---- Setup -------------------------------------------------------------------

const PID = StudySession.pidFromUrl();
const log = createLog('feed');
const settings = Wellbeing.load(PID);
let SEED = null;
let FOLDER = null;
let personalFeed = false;   // personal feed: smaller batches, fetched later, so it reacts sooner

const sessionReady = StudySession.ensure(PID).then((s) => {
  log.setFolder(s.id);
  SEED = s.seed;
  FOLDER = s.id;
  personalFeed = s.feedMode === 'personal';
  StudySession.watchEnd(PID, onStudyEnd);
});

const PRELOAD_AHEAD = 3;          // players kept loaded below the active one
const PRELOAD_BEHIND = 1;         // ...and above it
const PRELOAD_STAGGER_MS = 500;   // load them one by one, nearest first
const feedBatch = () => (personalFeed ? 5 : 10);              // videos per /recommend call
const loadMoreWhenRemaining = () => PRELOAD_AHEAD + (personalFeed ? 2 : 4);
const WARMUP_TIMEOUT_MS = 8000;   // a player that never starts by then is broken
const MAX_CONSECUTIVE_FAILURES = 3;

const container = document.getElementById('videoContainer');
const startButton = document.getElementById('recommendButton');

const watchState = new Map();     // slot -> its playback and watch-time state
let activeSlot = null;
let activeIndex = 0;
let tokenCounter = 0;             // tags timers so stale ones can tell they're stale
let soundBlocked = false;         // the browser refuses sound: play muted from now on
let consecutiveFailures = 0;

const idOf = (slot) => (slot ? slot.dataset.videoId : '');
// Log an event about a video (its TikTok ID goes in the tiktok_id column).
const logVideo = (event, slot, detail) => log.event(event, detail, idOf(slot));


// ---- Loading the feed --------------------------------------------------------
// The server picks the videos: the pool shuffled with this experiment's seed
// (random feed) or the recommender (personal feed). `offset` numbers them.

let nextOffset = 0;
let isLoadingMore = false;
let feedStarted = false;

const feedResume = () => Number(tabStore.get('feedResume:' + PID)) || 0;

async function fetchFeed(count) {
  await sessionReady;
  const offset = nextOffset;
  nextOffset += count;
  const res = await fetch(`/recommend?seed=${SEED}&offset=${offset}&count=${count}&folder=${FOLDER}`);
  if (!res.ok) throw new Error('recommend failed: ' + res.status);
  return res.json();
}

function appendVideos(videos) {
  const existing = container.querySelectorAll('.video-slot').length;
  videos.tiktok_id.forEach((id, i) => {
    const slot = document.createElement('div');
    slot.className = 'video-slot';
    slot.dataset.index = String(existing + i);
    slot.dataset.videoId = String(id);
    slot.dataset.order = String(videos.order[i]);   // place in this seed's feed
    slot.dataset.mounted = 'false';
    container.appendChild(slot);
    observer.observe(slot);
  });
  syncNearbyPlayers(activeIndex);
}

async function startFeed() {
  if (feedStarted) return;
  feedStarted = true;
  await sessionReady;
  log.event('page_open', { window: `${innerWidth}x${innerHeight}` });
  log.meta({ browser: navigator.userAgent, screen: `${screen.width}x${screen.height}`,
             window: `${innerWidth}x${innerHeight}` });
  nextOffset = feedResume();      // carry on after the last video seen in this tab
  window.scrollTo({ top: 0, behavior: 'instant' });
  appendVideos(await fetchFeed(feedBatch()));
}

async function loadMoreVideos() {
  isLoadingMore = true;
  try {
    appendVideos(await fetchFeed(feedBatch()));
  } finally {
    isLoadingMore = false;
  }
}


// ---- Players -----------------------------------------------------------------

function mountPlayer(slot) {
  if (slot.dataset.mounted === 'true') return;
  const iframe = document.createElement('iframe');
  // Muted autoplay is the only way the player starts without a click;
  // we pause it as soon as it plays unless it's the active video.
  iframe.src = `https://www.tiktok.com/player/v1/${slot.dataset.videoId}` +
               '?loop=1&autoplay=1&muted=1&controls=0&rel=0';
  iframe.allow = 'autoplay; fullscreen; picture-in-picture';
  iframe.style.pointerEvents = 'none';   // the mouse goes to our controls instead
  slot.innerHTML = '';
  slot.appendChild(iframe);
  buildControls(slot, iframe);
  Object.assign(slot.dataset, { mounted: 'true', ready: 'false', warmed: 'false' });

  // A player that never starts playing is treated as broken.
  const token = slot.dataset.mountToken = String(++tokenCounter);
  setTimeout(() => {
    const stillWaiting = slot.isConnected && !document.hidden &&
      slot.dataset.mountToken === token &&
      slot.dataset.ready !== 'true' && slot.dataset.warmed !== 'true';
    if (stillWaiting) handleBrokenSlot(slot, 'no-response');
  }, WARMUP_TIMEOUT_MS);
}

function unmountPlayer(slot) {
  if (slot.dataset.mounted !== 'true' || slot === activeSlot) return;
  const iframe = slot.querySelector('iframe');
  if (iframe) {
    iframe.src = 'about:blank';   // frees the player's memory
    iframe.remove();
  }
  Object.assign(slot.dataset, { mounted: 'false', ready: 'false', warmed: 'false', mountToken: '' });
}

function retryPlayer(slot, delayMs) {
  setTimeout(() => {
    if (!slot.isConnected) return;
    slot.dataset.mounted = 'false';
    mountPlayer(slot);
  }, delayMs);
}

// Keep players loaded around the active one; free the rest.
let preloadTimers = [];
function syncNearbyPlayers(centerIdx) {
  const near = (slot, center) => {
    const i = Number(slot.dataset.index);
    return i >= center - PRELOAD_BEHIND && i <= center + PRELOAD_AHEAD;
  };
  const slots = [...container.querySelectorAll('.video-slot')];
  preloadTimers.forEach(clearTimeout);
  preloadTimers = [];

  slots.forEach((slot) => {
    if (!near(slot, centerIdx)) unmountPlayer(slot);
    else if (Number(slot.dataset.index) === centerIdx) mountPlayer(slot);
  });

  // The others, nearest first (next, previous, next+1, ...), one at a time.
  slots
    .filter((s) => near(s, centerIdx) && s.dataset.mounted !== 'true')
    .map((s) => ({ s, d: Number(s.dataset.index) - centerIdx }))
    .filter(({ d }) => d !== 0)
    .sort((a, b) => (Math.abs(a.d) - Math.abs(b.d)) || (b.d - a.d))
    .forEach(({ s }, i) => {
      preloadTimers.push(setTimeout(() => {
        if (s.isConnected && near(s, activeIndex)) mountPlayer(s);
      }, (i + 1) * PRELOAD_STAGGER_MS));
    });
}

// Take out a video that won't play and fetch another in its place.
function handleBrokenSlot(slot, reason) {
  if (slot.dataset.broken === 'true') return;
  if (reason !== 'error-1001') {
    // Several failures in a row means TikTok is unreachable, not that the
    // videos are gone: leave them in place.
    consecutiveFailures += 1;
    if (consecutiveFailures > MAX_CONSECUTIVE_FAILURES) return;
  }
  slot.dataset.broken = 'true';
  if (slot === activeSlot) leaveVideo(slot);
  if (getState(slot).visits) logVideo('video_removed', slot, { reason });
  else log.diag('video_removed_unseen', { reason }, idOf(slot));
  fetch(`/mark_dead/${idOf(slot)}?reason=${encodeURIComponent(reason)}`, { method: 'POST' })
    .catch(() => {});

  observer.unobserve(slot);
  watchState.delete(slot);
  if (activeSlot === slot) activeSlot = null;
  slot.remove();
  container.querySelectorAll('.video-slot').forEach((el, i) => { el.dataset.index = String(i); });
  if (activeSlot) activeIndex = Number(activeSlot.dataset.index);
  syncNearbyPlayers(activeIndex);

  fetchFeed(1).then(appendVideos).catch(() => {});
}

function send(slot, type, value) {
  const iframe = slot.querySelector('iframe');
  if (!iframe || !iframe.contentWindow) return;
  const msg = { type, 'x-tiktok-player': true };
  if (value !== undefined) msg.value = value;
  iframe.contentWindow.postMessage(msg, '*');
}


// ---- Watch state and watch time ----------------------------------------------
// Watch time counts only while the active video is actually playing.

function getState(slot) {
  if (!watchState.has(slot)) {
    watchState.set(slot, { duration: 0, currentTime: 0, accumulated: 0,
                           playStartedAt: null, lastState: null });
  }
  return watchState.get(slot);
}

function stopClock(state) {
  if (state.playStartedAt === null) return;
  state.accumulated += (performance.now() - state.playStartedAt) / 1000;
  state.playStartedAt = null;
}

// A video came on screen: start a new visit.
function showVideo(slot) {
  const state = getState(slot);
  state.userPaused = false;
  slot.classList.remove('is-paused');
  state.visits = (state.visits || 0) + 1;
  state.visitStartAccum = state.accumulated;
  state.visitLoops = 0;
  state.loopGuardUntil = performance.now() + 1500;   // ignore our own seekTo(0)
  state.shownAt = Date.now();
  const order = Number(slot.dataset.order);
  if (order + 1 > feedResume()) tabStore.set('feedResume:' + PID, order + 1);
}

// A video left the screen (or the page is closing): log the visit.
function leaveVideo(slot) {
  const state = getState(slot);
  if (state.visitStartAccum === undefined) return;   // never shown
  const running = state.playStartedAt !== null;
  stopClock(state);
  if (running) state.playStartedAt = performance.now();
  log.view({
    tiktok_id: idOf(slot),
    feed_order: Number(slot.dataset.order),
    visit: state.visits,
    shown: state.shownAt,
    left: Date.now(),
    watch_s: +(state.accumulated - state.visitStartAccum).toFixed(3),
    duration_s: state.duration ? +state.duration.toFixed(3) : '',
    loops: state.visitLoops,
    muted: state.muted === true,
  });
  state.visitStartAccum = undefined;
}


// ---- The active video ------------------------------------------------------------

const observer = new IntersectionObserver(handleIntersection, { threshold: [0, 0.6, 1] });

// A slot at least 60% on screen becomes the active one.
function handleIntersection(entries) {
  for (const entry of entries) {
    const slot = entry.target;
    if (!slot.isConnected) continue;

    if (entry.isIntersecting && entry.intersectionRatio >= 0.6) {
      if (activeSlot === slot) continue;
      if (activeSlot) deactivate(activeSlot);
      activeSlot = slot;
      activeIndex = Number(slot.dataset.index);
      showVideo(slot);
      syncNearbyPlayers(activeIndex);
      playVideo(slot);
      onVideoShown(slot);
      const remaining = container.querySelectorAll('.video-slot').length - 1 - activeIndex;
      if (remaining < loadMoreWhenRemaining() && !isLoadingMore) loadMoreVideos();
    } else if (activeSlot === slot) {
      deactivate(slot);
      activeSlot = null;
    }
  }
}

function deactivate(slot) {
  leaveVideo(slot);
  send(slot, 'pause');
  getState(slot).lastState = 2;
  stopClock(getState(slot));
}

function playVideo(slot) {
  mountPlayer(slot);
  const state = getState(slot);
  state.wantSound = !soundBlocked;
  state.unmuteTries = 0;
  startWatchdog(slot);

  if (playbackHeld()) { holdPaused(slot); return; }

  if (slot.dataset.warmed === 'true') {
    // Already loaded and parked at 0:00.
    send(slot, 'seekTo', 0);
    if (soundBlocked) send(slot, 'mute');
    send(slot, 'play');
    if (!soundBlocked) send(slot, 'unMute');
  } else if (slot.dataset.ready === 'true') {
    send(slot, 'play');
  }
}

// Keep nudging the active video with "play" until it actually plays.
function startWatchdog(slot) {
  const token = slot.dataset.activationToken = String(++tokenCounter);
  let checks = 0;
  const check = () => {
    if (slot !== activeSlot || slot.dataset.activationToken !== token) return;
    const state = getState(slot);
    if (state.lastState === 1 || state.userPaused) return;
    send(slot, 'play');
    if (++checks < 10) setTimeout(check, 1000);
  };
  setTimeout(check, 2000);
}

// Paused by us or by the participant: stays paused until they press play.
function holdPaused(slot) {
  const state = getState(slot);
  state.userPaused = true;
  stopClock(state);
  state.lastState = 2;
  slot.classList.add('is-paused');
  send(slot, 'pause');
}

function togglePause(slot, via = 'click') {
  const state = getState(slot);
  const detail = { at_s: +state.currentTime.toFixed(3), via };
  if (state.userPaused) {
    state.userPaused = false;
    slot.classList.remove('is-paused');
    send(slot, 'play');
    if (!soundBlocked) send(slot, 'unMute');   // the click lets sound play
    logVideo('video_play', slot, detail);
  } else {
    holdPaused(slot);
    logVideo('video_pause', slot, detail);
  }
}


// ---- Sound -------------------------------------------------------------------------
// Videos start muted (browser rule). We unmute the active one after any click
// or key press, and repeat a few times because the player may drop early
// requests. If unmuting stops the video, the browser blocks sound for this page.

function unMuteSoon(delays) {
  for (const ms of delays) {
    setTimeout(() => { if (activeSlot && !soundBlocked) send(activeSlot, 'unMute'); }, ms);
  }
}

function unMuteChecked(slot) {
  const state = getState(slot);
  const timeBefore = state.currentTime;
  send(slot, 'unMute');
  setTimeout(() => {
    if (slot !== activeSlot || soundBlocked) return;
    if (state.currentTime > timeBefore + 0.2) return;   // still playing: fine
    soundBlocked = true;
    logVideo('video_sound_blocked', slot);
    log.meta({ sound_blocked: true });
    state.wantSound = false;
    send(slot, 'mute');
    send(slot, 'play');
  }, 1500);
}

document.addEventListener('click', () => {
  if (activeSlot && !soundBlocked) send(activeSlot, 'unMute');
});


// ---- Messages from the players -------------------------------------------------------

window.addEventListener('message', (event) => {
  const data = event.data;
  if (!data || typeof data !== 'object') return;
  const slot = [...container.querySelectorAll('.video-slot')]
    .find((s) => s.querySelector('iframe')?.contentWindow === event.source);
  if (!slot) return;

  if (data.type === 'onPlayerError') { onPlayerError(slot, data.value || {}); return; }
  if (!data['x-tiktok-player']) return;

  // Any message proves the player loaded, even if onPlayerReady got lost.
  if (slot.dataset.ready !== 'true') onReady(slot);

  if (data.type === 'onCurrentTime' && data.value) onTimeUpdate(slot, data.value);
  else if (data.type === 'onMute') onMute(slot, data.value === true);
  else if (data.type === 'onStateChange') onStateChange(slot, data.value);
});

function onReady(slot) {
  slot.dataset.ready = 'true';
  if (slot === activeSlot && soundBlocked) send(slot, 'mute');
  // Active: start. Others: start muted so the video loads (paused once playing).
  if (slot === activeSlot || slot.dataset.warmed !== 'true') send(slot, 'play');
}

// Error codes: 1001 video doesn't exist, 2005 too many requests, 3002 autoplay refused.
function onPlayerError(slot, error) {
  log.diag('player_error', { code: error.errorCode, type: error.errorType }, idOf(slot));
  if (error.errorCode === 2005) {
    slot.dataset.ready = 'true';   // not the video's fault: don't time it out
    log.diag('rate_limited', {}, idOf(slot));
    retryPlayer(slot, 30000);
    return;
  }
  if (error.errorCode === 3002) {
    if (slot === activeSlot) { send(slot, 'mute'); send(slot, 'play'); }
    return;
  }
  const played = getState(slot).currentTime > 0 || slot.dataset.warmed === 'true';
  if (error.errorCode === 1001 || !played) handleBrokenSlot(slot, `error-${error.errorCode}`);
}

function onTimeUpdate(slot, { currentTime: t, duration }) {
  const state = getState(slot);
  if (duration) state.duration = duration;
  if (typeof t !== 'number') return;

  // Jumped back from near the end = the video looped.
  const looped = slot === activeSlot && performance.now() > (state.loopGuardUntil || 0) &&
    state.duration > 0 && state.currentTime > state.duration * 0.7 &&
    state.currentTime - t > Math.min(2, state.duration * 0.5);
  if (looped) {
    state.visitLoops += 1;
    logVideo('video_loop', slot, { loop: state.visitLoops });
  }
  // Time moving forward = playing, whether or not onStateChange said so.
  if (t > state.currentTime && state.lastState !== 1) {
    state.lastState = 1;
    onPlaying(slot);
  }
  state.currentTime = t;
  updateTimeline(slot);
}

function onMute(slot, muted) {
  const state = getState(slot);
  state.muted = muted;
  if (slot !== activeSlot || !state.wantSound) return;
  if (!muted || state.unmuteTries >= 5) {
    state.wantSound = false;   // sound is on, or the player won't allow it
  } else {
    state.unmuteTries += 1;
    setTimeout(() => { if (slot === activeSlot) send(slot, 'unMute'); }, 250);
  }
}

// TikTok states: 1 playing, 2 paused, 0 ended (others: buffering etc.)
function onStateChange(slot, raw) {
  const state = getState(slot);
  const v = Number(raw && typeof raw === 'object' ? (raw.state ?? raw.value) : raw);
  const prev = state.lastState;
  state.lastState = v;
  if (v === 1) {
    if (prev !== 1) onPlaying(slot);
    return;
  }
  stopClock(state);
  // Restart it ourselves if loop=1 didn't.
  const nearEnd = state.duration > 0 && state.currentTime >= state.duration - 0.5;
  if (slot === activeSlot && prev === 1 && (v === 0 || nearEnd)) {
    send(slot, 'seekTo', 0);
    send(slot, 'play');
  }
}

function onPlaying(slot) {
  const state = getState(slot);
  const firstPlay = slot.dataset.warmed !== 'true';
  slot.dataset.warmed = 'true';
  consecutiveFailures = 0;

  if (slot !== activeSlot) {
    // Preloaded player has loaded: park it at the start.
    send(slot, 'pause');
    send(slot, 'seekTo', 0);
    state.lastState = 2;
    return;
  }
  if (state.userPaused) {
    send(slot, 'pause');
    state.lastState = 2;
    return;
  }
  if (state.playStartedAt === null) state.playStartedAt = performance.now();
  if (!soundBlocked && (firstPlay || state.wantSound)) {
    unMuteChecked(slot);
    unMuteSoon([300, 800, 1500, 3000]);
  }
}


// ---- Our controls over the player: click to pause, timeline to seek ---------------------

function buildControls(slot, iframe) {
  const hit = document.createElement('div');
  hit.className = 'ui-hit';
  hit.innerHTML = '<div class="ui-paused"></div>' +
                  '<div class="ui-bar"><div class="ui-track"><div class="ui-fill"></div></div></div>';
  slot.appendChild(hit);
  fitControls(slot);
  iframe.addEventListener('load', () => fitControls(slot));

  hit.addEventListener('click', (e) => {
    if (!e.target.closest('.ui-bar') && slot === activeSlot) togglePause(slot);
  });

  // Timeline: drag shows the position, release seeks there.
  const bar = hit.querySelector('.ui-bar');
  const fractionAt = (e) => {
    const r = bar.getBoundingClientRect();
    return r.width ? Math.min(1, Math.max(0, (e.clientX - r.left) / r.width)) : 0;
  };
  bar.addEventListener('pointerdown', (e) => {
    if (slot !== activeSlot) return;
    e.preventDefault();
    bar.setPointerCapture?.(e.pointerId);
    bar.classList.add('dragging');
    slot._dragFraction = fractionAt(e);
    updateTimeline(slot);
  });
  bar.addEventListener('pointermove', (e) => {
    if (!bar.classList.contains('dragging')) return;
    slot._dragFraction = fractionAt(e);
    updateTimeline(slot);
  });
  const endDrag = (e) => {
    if (!bar.classList.contains('dragging')) return;
    bar.classList.remove('dragging');
    slot._dragFraction = undefined;
    if (e.type === 'pointerup') seekToFraction(slot, fractionAt(e));
  };
  bar.addEventListener('pointerup', endDrag);
  bar.addEventListener('pointercancel', endDrag);
}

// The controls cover exactly the player.
function fitControls(slot) {
  const iframe = slot.querySelector('iframe');
  const hit = slot.querySelector('.ui-hit');
  if (!iframe || !hit) return;
  Object.assign(hit.style, { left: iframe.offsetLeft + 'px', top: iframe.offsetTop + 'px',
                             width: iframe.offsetWidth + 'px', height: iframe.offsetHeight + 'px' });
}
window.addEventListener('resize', () => container.querySelectorAll('.video-slot').forEach(fitControls));

function updateTimeline(slot) {
  const fill = slot.querySelector('.ui-fill');
  if (!fill) return;
  const state = getState(slot);
  const f = slot._dragFraction ?? (state.duration > 0 ? state.currentTime / state.duration : 0);
  fill.style.width = (Math.min(1, Math.max(0, f)) * 100).toFixed(2) + '%';
}

function seekToFraction(slot, fraction) {
  const state = getState(slot);
  if (!(state.duration > 0)) return;
  const to = fraction * state.duration;
  logVideo('video_seek', slot, { from_s: +state.currentTime.toFixed(3), to_s: +to.toFixed(3) });
  state.loopGuardUntil = performance.now() + 1500;   // a jump back isn't a loop
  state.currentTime = to;
  updateTimeline(slot);
  send(slot, 'seekTo', to);
}

// Space pauses/plays (not while using a form control); arrow keys scroll.
const SCROLL_KEYS = new Set(['ArrowDown', 'ArrowUp', 'PageDown', 'PageUp']);
document.addEventListener('keydown', (e) => {
  logVideo('key', activeSlot, { key: e.key });
  const typing = e.target.closest('input, textarea, select, button, label, [contenteditable]');
  if (e.key === ' ' && activeSlot && !typing) {
    e.preventDefault();
    if (!e.repeat) togglePause(activeSlot, 'space');
  } else if (SCROLL_KEYS.has(e.key) && !soundBlocked) {
    unMuteSoon([400, 900, 1600, 2500]);   // the key press lets the next video play with sound
  }
});


// ---- Interventions: block autoplay and breaks -------------------------------------------

Wellbeing.initPanel({ pid: PID, settings, log: log.event, onChange: (k) => {
  if (k === 'blockAutoplay' && settings.blockAutoplay && activeSlot) holdPaused(activeSlot);
} });

// A running break survives a reload, so its end time is kept in the tab.
let breakUntil = Number(tabStore.get('timeoutUntil:' + PID)) || 0;
const breakOverlay = document.getElementById('timeoutOverlay');
const breakShowing = () => !breakOverlay.hidden;

function playbackHeld() {
  return settings.blockAutoplay || Date.now() < breakUntil;
}

// Every video that comes on screen counts towards the next break.
function onVideoShown(slot) {
  if (settings.blockAutoplay) logVideo('video_autoplay_blocked', slot);
  const seen = Number(tabStore.get('sinceTimeout:' + PID) || 0) + 1;
  tabStore.set('sinceTimeout:' + PID, seen);
  if (settings.timeout && seen >= settings.timeoutAfter) startBreak(settings.timeoutSecs);
}

function startBreak(seconds) {
  tabStore.set('sinceTimeout:' + PID, 0);
  breakUntil = Date.now() + seconds * 1000;
  tabStore.set('timeoutUntil:' + PID, breakUntil);
  logVideo('break_start', activeSlot, { after_videos: settings.timeoutAfter, seconds });
  showBreak();
}

// "Come back in 01:30", then "Time's up!" and Continue becomes clickable.
function showBreak() {
  if (activeSlot) holdPaused(activeSlot);
  document.documentElement.style.overflow = 'hidden';   // stops the mouse wheel
  const count = breakOverlay.querySelector('.to-count');
  const button = breakOverlay.querySelector('button');
  breakOverlay.querySelector('.to-limit').textContent = settings.timeoutAfter;
  breakOverlay.hidden = false;
  button.disabled = true;
  const tick = () => {
    const left = Math.ceil((breakUntil - Date.now()) / 1000);
    if (left > 0) {
      const mmss = `${String(Math.floor(left / 60)).padStart(2, '0')}:${String(left % 60).padStart(2, '0')}`;
      count.textContent = `Come back in ${mmss}`;
      setTimeout(tick, 250);
      return;
    }
    count.textContent = "Time's up!";
    button.disabled = false;
    // Logged once per break, even if the page is reloaded afterwards.
    if (tabStore.get('countdownDone:' + PID) !== String(breakUntil)) {
      tabStore.set('countdownDone:' + PID, breakUntil);
      logVideo('break_countdown_done', activeSlot);
    }
  };
  tick();
}

function endBreak() {
  breakOverlay.hidden = true;
  const waited = Math.max(0, Date.now() - breakUntil);   // countdown end -> Continue
  breakUntil = 0;
  tabStore.del('timeoutUntil:' + PID);
  document.documentElement.style.overflow = '';
  logVideo('break_end', activeSlot, { continue_after_s: Math.round(waited / 100) / 10 });
  if (activeSlot && !settings.blockAutoplay && getState(activeSlot).userPaused) togglePause(activeSlot);
}
breakOverlay.querySelector('button').addEventListener('click', endBreak);

// During a break: no scrolling. Keys are blocked until the countdown ends,
// then only the scrolling keys until Continue is clicked.
const BREAK_BLOCKED_KEYS = new Set([...SCROLL_KEYS, ' ', 'Home', 'End']);
window.addEventListener('keydown', (e) => {
  if (!breakShowing()) return;
  if (Date.now() >= breakUntil && !BREAK_BLOCKED_KEYS.has(e.key)) return;
  e.preventDefault();
  e.stopImmediatePropagation();
}, { capture: true });
for (const type of ['wheel', 'touchmove']) {
  window.addEventListener(type, (e) => { if (breakShowing()) e.preventDefault(); },
                          { capture: true, passive: false });
}


// ---- TikTok's cookie banner ----------------------------------------------------------------
// Shown inside the player on first use (UK/EU). A one-time step lets clicks
// through to the player so the participant can answer it.

const COOKIE_STEP_KEY = 'tiktokCookieStepDone';
const cookieStepDone = () => { try { return localStorage.getItem(COOKIE_STEP_KEY) === '1'; } catch (_e) { return false; } };

function startCookieStep() {
  const card = document.getElementById('cookieStep');
  if (cookieStepDone()) return;
  let clickedPlayer = false;
  document.body.classList.add('setup-mode');   // clicks now reach the player
  card.hidden = false;
  log.event('cookie_shown');

  // Clicking inside the player moves focus into its iframe.
  const onBlur = () => {
    if (document.activeElement?.tagName === 'IFRAME') {
      clickedPlayer = true;
      log.event('cookie_player_click');
    }
  };
  window.addEventListener('blur', onBlur);

  document.getElementById('cookieStepDone').addEventListener('click', () => {
    window.removeEventListener('blur', onBlur);
    card.hidden = true;
    document.body.classList.remove('setup-mode');
    // Not answered: ask again next time rather than leave the banner up for good.
    if (clickedPlayer) { try { localStorage.setItem(COOKIE_STEP_KEY, '1'); } catch (_e) {} }
    log.event('cookie_done', { clicked_player: clickedPlayer });
    log.meta({ cookie_step: clickedPlayer ? 'answered in the player' : 'closed without answering' });
    // Reload the other players, which may still show the banner.
    container.querySelectorAll('.video-slot').forEach((s) => { if (s !== activeSlot) unmountPlayer(s); });
    syncNearbyPlayers(activeIndex);
  }, { once: true });
}


// ---- Page wiring and page-level logging ---------------------------------------------------------

function begin() {
  document.body.classList.add('started');   // hides the start screen
  startFeed();
  startCookieStep();
}
startButton.addEventListener('click', begin);

// Back from the inbox: no start screen.
if (tabStore.get('returnFromInbox')) {
  tabStore.del('returnFromInbox');
  begin();
}

// A break that was running before a reload carries on.
if (Date.now() < breakUntil) showBreak();

// Only Messages works in the sidebar; the other links do nothing.
const inboxLink = document.getElementById('openInbox');
inboxLink.href = '/inbox' + location.search;
inboxLink.addEventListener('click', () => tabStore.set('inboxReason', 'sidebar'));
document.querySelectorAll('[data-dead]').forEach((el) => {
  el.addEventListener('click', (e) => e.preventDefault());
});

function onStudyEnd(alreadyOver) {
  if (activeSlot) holdPaused(activeSlot);
  if (alreadyOver) return;
  if (activeSlot) leaveVideo(activeSlot);
  logVideo('study_complete', activeSlot);
  log.meta({ status: 'completed', ended_ms: Date.now() });
  log.flush(true);
}

window.addEventListener('pagehide', () => {
  if (!feedStarted) return;
  if (activeSlot) leaveVideo(activeSlot);
  log.event('page_left', { reason: 'pagehide' });
  log.flush(true);
});
document.addEventListener('visibilitychange', () => {
  log.event(document.hidden ? 'tab_hidden' : 'tab_visible');
  if (document.hidden) log.flush(true);
});
window.addEventListener('blur', () => log.event('window_blur'));
window.addEventListener('focus', () => log.event('window_focus'));

// Mouse: up to 10 samples a second, plus every click.
let lastMouseSample = 0;
const mouseAt = (e, kind) => ({ kind, x: e.clientX, y: e.clientY, vw: innerWidth, vh: innerHeight,
                                tiktok_id: idOf(activeSlot) });
document.addEventListener('mousemove', (e) => {
  if (Date.now() - lastMouseSample < 100) return;
  lastMouseSample = Date.now();
  log.mouse(mouseAt(e, 'move'));
});
document.addEventListener('mousedown', (e) => log.mouse(mouseAt(e, 'click')));
document.addEventListener('wheel', () => {
  if (Date.now() - lastMouseSample < 100) return;
  lastMouseSample = Date.now();
  logVideo('wheel', activeSlot);
}, { passive: true });
