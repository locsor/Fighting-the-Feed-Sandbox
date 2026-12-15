// Wellbeing settings: the intervention popup on the feed and the inbox.
// Settings are saved per participant in localStorage.

const Wellbeing = (() => {
  const DEFAULTS = {
    blockAutoplay: false,   // every video starts paused
    timeout: false,         // breaks on/off
    timeoutAfter: 10,       // break after this many videos
    timeoutSecs: 60,        // break length
    inboxStart: true,       // the experiment opens on the inbox
  };

  const PANEL_URL = '/static/wellbeing-panel.html?v=1';
  const storageKey = (pid) => 'friction:' + pid;

  function load(pid) {
    try {
      return { ...DEFAULTS, ...JSON.parse(localStorage.getItem(storageKey(pid)) || '{}') };
    } catch (_e) {
      return { ...DEFAULTS };
    }
  }

  function save(pid, settings) {
    try { localStorage.setItem(storageKey(pid), JSON.stringify(settings)); } catch (_e) {}
  }

  // "90" -> "1:30 min", "45" -> "45 s"
  function formatSeconds(v) {
    return v < 60 ? `${v} s` : `${Math.floor(v / 60)}:${String(v % 60).padStart(2, '0')} min`;
  }

  function showSliderValues(panel) {
    panel.querySelectorAll('output[data-for]').forEach((out) => {
      const v = Number(panel.querySelector(`[data-k="${out.dataset.for}"]`).value);
      out.textContent = out.dataset.format === 'time' ? formatSeconds(v) : String(v);
    });
  }

  // Builds the popup next to the sidebar's #frictionButton.
  //   settings  object from load(); changed in place
  //   log       log.event, records opening, closing and every change
  //   onChange  optional, called with the setting's name after a change
  async function initPanel({ pid, settings, log, onChange }) {
    const button = document.getElementById('frictionButton');
    const panel = document.createElement('div');
    panel.id = 'frictionPanel';
    panel.className = 'fr-panel';
    panel.setAttribute('role', 'dialog');
    panel.setAttribute('aria-label', 'Wellbeing settings');
    panel.hidden = true;
    panel.innerHTML = await (await fetch(PANEL_URL)).text();
    document.body.appendChild(panel);

    panel.querySelectorAll('[data-k]').forEach((el) => {
      if (el.type === 'checkbox') el.checked = !!settings[el.dataset.k];
      else el.value = settings[el.dataset.k];
    });
    showSliderValues(panel);
    panel.addEventListener('input', () => showSliderValues(panel));

    panel.addEventListener('change', (e) => {
      const k = e.target.dataset.k;
      if (!k) return;
      settings[k] = e.target.type === 'checkbox' ? e.target.checked : Number(e.target.value);
      // A changed break rule counts videos from zero again.
      if (k === 'timeout' || k === 'timeoutAfter') tabStore.set('sinceTimeout:' + pid, 0);
      save(pid, settings);
      log('settings_change', { setting: k, value: settings[k] });
      if (onChange) onChange(k);
    });

    const setOpen = (open) => {
      panel.hidden = !open;
      button.setAttribute('aria-expanded', String(open));
      if (open) {
        // To the right of the button, kept on screen.
        const r = button.getBoundingClientRect();
        panel.style.left = Math.min(r.right + 8, innerWidth - panel.offsetWidth - 16) + 'px';
        panel.style.top = Math.max(8, Math.min(r.top - 100, innerHeight - panel.offsetHeight - 8)) + 'px';
      }
      log(open ? 'settings_open' : 'settings_close');
    };
    button.addEventListener('click', () => setOpen(panel.hidden));
    // Close on a click outside, or on Escape.
    document.addEventListener('mousedown', (e) => {
      if (!panel.hidden && !panel.contains(e.target) && !button.contains(e.target)) setOpen(false);
    });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && !panel.hidden) setOpen(false);
    });
  }

  return { load, initPanel };
})();
