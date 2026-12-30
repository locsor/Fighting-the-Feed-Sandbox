// The landing page: the participant number starts the experiment, then the
// participant goes to the inbox or the feed (the "Start on inbox" setting).

const log = createLog('landing');
const openedAt = Date.now();
let clicks = 0;
let keys = 0;
document.addEventListener('mousedown', () => { clicks += 1; });
document.addEventListener('keydown', () => { keys += 1; });
log.event('page_open');   // sent once the experiment exists

const pidInput = document.getElementById('pid');
const access = document.getElementById('access');

pidInput.addEventListener('input', () => {
  pidInput.value = onlyDigits(pidInput.value);
  access.disabled = pidInput.value === '';
});

document.getElementById('start').addEventListener('submit', async (e) => {
  e.preventDefault();
  const pid = String(Number(pidInput.value));   // "007" -> "7"
  access.disabled = true;
  try {
    const session = await StudySession.start(pid, document.getElementById('feedMode').value);
    const settings = Wellbeing.load(pid);
    const next = settings.inboxStart ? 'inbox' : 'feed';
    const seconds = Math.round((Date.now() - openedAt) / 100) / 10;

    log.setFolder(session.id);
    log.event('page_left', { clicks, keys, seconds_on_page: seconds, next });
    log.meta({ landing: { clicks, keys, seconds }, first_screen: next, settings_at_start: settings });
    await log.flush();

    if (next === 'inbox') tabStore.set('inboxReason', 'start');
    location.href = `/${next}?pid=${pid}`;
  } catch (err) {
    console.error(err);
    document.getElementById('startError').hidden = false;
    access.disabled = false;
  }
});
