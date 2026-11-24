// Small DOM helpers shared by the apps' front ends.

export const $ = (s, el = document) => el.querySelector(s);
export const $$ = (s, el = document) => [...el.querySelectorAll(s)];
export const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

/** localStorage with a key prefix and JSON values. */
export function store(prefix) {
  return {
    get: (k, d) => { try { return JSON.parse(localStorage.getItem(`${prefix}.${k}`)) ?? d; } catch { return d; } },
    set: (k, v) => localStorage.setItem(`${prefix}.${k}`, JSON.stringify(v)),
  };
}

/** A short message at the bottom of the screen (needs an element with id="toast"). */
export function toast(msg, isError = false) {
  const t = document.getElementById('toast');
  if (!t) return;
  t.textContent = msg;
  t.className = isError ? 'error' : '';
  t.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { t.hidden = true; }, isError ? 7000 : 3000);
}

/**
 * Tabs: buttons with data-tab inside `nav`, sections with the same data-tab directly inside `root`.
 * Returns show(name). onShow(name) runs after switching.
 */
export function tabs(nav, root, onShow) {
  const show = (name) => {
    $$('[data-tab]', nav).forEach((b) => b.classList.toggle('on', b.dataset.tab === name));
    $$(':scope > [data-tab]', root).forEach((s) => { s.hidden = s.dataset.tab !== name; });
    if (onShow) onShow(name);
  };
  nav.addEventListener('click', (e) => {
    const b = e.target.closest('[data-tab]');
    if (b) show(b.dataset.tab);
  });
  return show;
}

export const pct = (v, d = 1) => (v === null || v === undefined || Number.isNaN(v) ? '–' : `${(v * 100).toFixed(d)}%`);
export const num = (v, d = 2) => (v === null || v === undefined || Number.isNaN(+v) ? '–' : (+v).toFixed(d));

/** Save text as a file in the browser. */
export function download(filename, text, type = 'text/plain') {
  const a = document.createElement('a');
  a.href = URL.createObjectURL(new Blob([text], { type }));
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  setTimeout(() => { URL.revokeObjectURL(a.href); document.body.removeChild(a); }, 500);
}

export function debounce(fn, ms = 250) {
  let t;
  return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); };
}

/** "3 min ago" style relative time for a unix time in seconds. */
export function ago(t) {
  if (!t) return '';
  const s = Math.max(0, Date.now() / 1000 - t);
  if (s < 60) return 'just now';
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  return `${Math.round(s / 86400)} d ago`;
}
