// The mock inbox. Only "For You" (back to the feed) and the wellbeing button
// work; everything marked data-dead looks clickable but does nothing.

const PID = StudySession.pidFromUrl();
const log = createLog('inbox');
const arrivedAt = Date.now();

StudySession.ensure(PID).then((s) => {
  log.setFolder(s.id);
  StudySession.watchEnd(PID, (alreadyOver) => {
    if (!alreadyOver) {
      log.event('study_complete');
      log.meta({ status: 'completed', ended_ms: Date.now() });
    }
    log.flush(true);
  });
});

// Why they are here: 'start' (the experiment opened on the inbox), 'sidebar'
// (Messages clicked on the feed) or 'direct' (address bar, back button, reload).
log.event('page_open', { reason: tabStore.get('inboxReason') || 'direct',
                         window: `${innerWidth}x${innerHeight}` });
tabStore.del('inboxReason');

Wellbeing.initPanel({ pid: PID, settings: Wellbeing.load(PID), log: log.event });

// Every click: what was clicked and what happened.
//   navigated  For You -> feed      settings  the wellbeing button
//   blocked    a dead element       none      empty space
// Clicks inside the popup are logged by the popup itself.
document.addEventListener('click', (e) => {
  if (e.target.closest('#frictionPanel')) return;
  const el = e.target.closest('#backToFeed, #frictionButton, [data-dead]');
  const where = { x: e.clientX, y: e.clientY };
  if (!el) {
    log.event('inbox_click', { target: 'background', outcome: 'none', ...where });
    return;
  }
  const dead = el.hasAttribute('data-dead');
  if (dead) e.preventDefault();
  const label = el.getAttribute('title') || el.textContent.trim() || el.className;
  const outcome = dead ? 'blocked' : el.id === 'backToFeed' ? 'navigated' : 'settings';
  const destination = { navigated: 'feed', settings: 'settings panel' }[outcome] || null;
  log.event('inbox_click', { target: label, outcome, destination, ...where });
}, { capture: true });

// For You goes back to the feed (which then skips its start screen).
const back = document.getElementById('backToFeed');
back.href = '/feed' + location.search;
back.addEventListener('click', () => tabStore.set('returnFromInbox', '1'));

window.addEventListener('pagehide', () => {
  log.event('page_left', { seconds_on_page: Math.round((Date.now() - arrivedAt) / 100) / 10 });
  log.flush(true);
});
