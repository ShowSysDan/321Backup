/**
 * 321Backup — shared front-end helpers (window.B321).
 *
 * Security rule for every script in this app: server- or device-supplied
 * strings (drive names, notes, error messages, log lines, table names...) are
 * only ever put into the page with textContent / DOM building, never innerHTML.
 */
window.B321 = (() => {
  'use strict';

  // ── Toast ───────────────────────────────────────────────────────────────
  function toast(message, type = 'success') {
    const container = document.getElementById('toast-container');
    if (!container) return;
    const colours = {
      success: 'bg-success',
      danger: 'bg-danger',
      warning: 'bg-warning text-dark',
      info: 'bg-info text-dark',
    };
    const el = document.createElement('div');
    el.className = `toast align-items-center text-white ${colours[type] || 'bg-secondary'} border-0`;
    el.setAttribute('role', 'alert');
    const wrap = document.createElement('div');
    wrap.className = 'd-flex';
    const body = document.createElement('div');
    body.className = 'toast-body';
    body.textContent = String(message);
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'btn-close btn-close-white me-2 m-auto';
    btn.setAttribute('data-bs-dismiss', 'toast');
    btn.setAttribute('aria-label', 'Close');
    wrap.append(body, btn);
    el.appendChild(wrap);
    container.appendChild(el);
    const t = new bootstrap.Toast(el, { delay: type === 'danger' ? 8000 : 4000 });
    t.show();
    el.addEventListener('hidden.bs.toast', () => el.remove());
  }

  // ── API ─────────────────────────────────────────────────────────────────
  // Non-GET requests ALWAYS carry Content-Type: application/json and a JSON
  // body ({} when there is nothing to send): the server rejects anything else
  // (CSRF guard, app/routes/guard.py).
  async function api(method, url, body) {
    method = (method || 'GET').toUpperCase();
    const opts = { method, headers: { Accept: 'application/json' }, cache: 'no-store' };
    if (method !== 'GET' && method !== 'HEAD') {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(body === undefined || body === null ? {} : body);
    }
    let resp;
    try {
      resp = await fetch(url, opts);
    } catch (_e) {
      throw new Error('Network error — is 321Backup running?');
    }
    let data = null;
    try { data = await resp.json(); } catch (_e) { data = null; }
    if (!resp.ok) {
      const msg = (data && (data.error || data.message)) || `HTTP ${resp.status}`;
      const e = new Error(msg);
      e.status = resp.status;
      e.data = data;
      throw e;
    }
    return data || {};
  }

  // ── Formatting ──────────────────────────────────────────────────────────
  function fmtBytes(n) {
    if (n === null || n === undefined || n === '' || isNaN(Number(n))) return '—';
    let v = Number(n);
    const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
    let i = 0;
    while (Math.abs(v) >= 1024 && i < units.length - 1) { v /= 1024; i++; }
    return i === 0 ? `${v.toFixed(0)} B` : `${v.toFixed(1)} ${units[i]}`;
  }

  function parseUtc(iso) {
    if (!iso) return null;
    let s = String(iso);
    // Naive timestamps from the server are UTC.
    if (!/[zZ]$|[+-]\d\d:?\d\d$/.test(s) && s.includes('T')) s += 'Z';
    const d = new Date(s);
    return isNaN(d.getTime()) ? null : d;
  }

  function fmtDate(iso, withSeconds = false) {
    const d = parseUtc(iso);
    if (!d) return '—';
    const opts = { year: 'numeric', month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit', hour12: false };
    if (withSeconds) opts.second = '2-digit';
    return d.toLocaleString(undefined, opts);
  }

  function fmtAgo(iso) {
    const d = parseUtc(iso);
    if (!d) return '—';
    const s = Math.round((Date.now() - d.getTime()) / 1000);
    const abs = Math.abs(s);
    let txt;
    if (abs < 45) txt = `${abs}s`;
    else if (abs < 3600) txt = `${Math.round(abs / 60)} min`;
    else if (abs < 86400 * 2) txt = `${Math.round(abs / 3600)} h`;
    else txt = `${Math.round(abs / 86400)} days`;
    return s >= 0 ? `${txt} ago` : `in ${txt}`;
  }

  function fmtDuration(sec) {
    if (sec === null || sec === undefined) return '—';
    const s = Math.max(0, Math.round(sec));
    if (s < 60) return `${s}s`;
    if (s < 3600) return `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, '0')}s`;
    return `${Math.floor(s / 3600)}h ${String(Math.floor((s % 3600) / 60)).padStart(2, '0')}m`;
  }

  const BADGE = {
    ok: 'bg-success', done: 'bg-success', warning: 'bg-warning text-dark',
    partial: 'bg-warning text-dark', failed: 'bg-danger', corrupt: 'bg-danger',
    running: 'bg-primary', queued: 'bg-secondary', cancelled: 'bg-secondary',
    skipped: 'bg-info text-dark', missing: 'bg-secondary', unknown: 'bg-secondary',
  };

  function statusBadge(status) {
    const span = document.createElement('span');
    span.className = `badge ${BADGE[status] || 'bg-secondary'}`;
    span.textContent = status || '—';
    return span;
  }

  // ── DOM building ────────────────────────────────────────────────────────
  // el('div', {class: 'x', title: 't', dataset: {id: 1}, onclick: fn}, ['text', childNode])
  function el(tag, attrs, children) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === null || v === undefined || v === false) continue;
      if (k === 'class') node.className = v;
      else if (k === 'text') node.textContent = String(v);
      else if (k === 'dataset') Object.assign(node.dataset, v);
      else if (k === 'style' && typeof v === 'object') Object.assign(node.style, v);
      else if (k.startsWith('on') && typeof v === 'function') node.addEventListener(k.slice(2), v);
      else if (v === true) node.setAttribute(k, '');
      else node.setAttribute(k, String(v));
    }
    for (const c of [].concat(children === undefined ? [] : children)) {
      if (c === null || c === undefined || c === false) continue;
      node.appendChild(c instanceof Node ? c : document.createTextNode(String(c)));
    }
    return node;
  }

  function icon(name, extra = '') {
    return el('i', { class: `bi bi-${name} ${extra}`.trim() });
  }

  function clear(node) {
    if (node) node.replaceChildren();
    return node;
  }

  function setText(id, value) {
    const n = typeof id === 'string' ? document.getElementById(id) : id;
    if (n) n.textContent = value === null || value === undefined || value === '' ? '—' : String(value);
    return n;
  }

  // Convert server-rendered <time data-utc="..."> to local time (optionally "x ago").
  function localizeTimes(root) {
    (root || document).querySelectorAll('time[data-utc]').forEach((t) => {
      const iso = t.dataset.utc;
      t.textContent = t.dataset.ago ? fmtAgo(iso) : fmtDate(iso);
      t.title = fmtDate(iso, true);
    });
  }

  function timeEl(iso, ago = false) {
    if (!iso) return el('span', { class: 'text-secondary', text: '—' });
    return el('time', { datetime: iso, title: fmtDate(iso, true), text: ago ? fmtAgo(iso) : fmtDate(iso) });
  }

  // ── Shared actions ──────────────────────────────────────────────────────
  // Run a button-triggered API call: disables the button, toasts the result,
  // and follows {"job": ...} replies with a link-like toast.
  async function action(btn, method, url, body, okMsg) {
    if (btn) btn.disabled = true;
    try {
      const data = await api(method, url, body);
      if (data.job) toast(`${okMsg || 'Queued'} — job #${data.job.id} (${data.job.status})`, 'success');
      else toast(data.message || okMsg || 'Done', 'success');
      return data;
    } catch (e) {
      toast(e.message, e.status === 409 ? 'warning' : 'danger');
      return null;
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  function driveAction(btn, driveId, what, driveName) {
    const name = driveName || `drive #${driveId}`;
    const map = {
      sync: ['POST', `/api/drives/${driveId}/sync`, `Sync of ${name} queued`],
      scrub: ['POST', `/api/drives/${driveId}/scrub`, `File verification of ${name} queued`],
      eject: ['POST', `/api/drives/${driveId}/eject`, `${name} is safe to remove`],
      fsck: ['POST', `/api/drives/${driveId}/fsck`, `Filesystem check of ${name} queued`],
      identify: ['POST', '/api/identify', `${name} is blinking`, { drive_id: Number(driveId) }],
      'identify-stop': ['POST', '/api/identify/stop', 'Stopped blinking'],
    };
    const m = map[what];
    if (!m) return Promise.resolve(null);
    if (what === 'fsck' && !window.confirm(`Check and repair the filesystem of ${name}?\n\n`
      + 'This runs e2fsck -p on the unmounted drive: it only makes repairs that are safe to do '
      + 'automatically. It can take several minutes; do not remove the drive until it has finished.')) {
      return Promise.resolve(null);
    }
    return action(btn, m[0], m[1], m[3] || {}, m[2]);
  }

  // Identify (blink a bay's light): by device key, for devices without a drive record.
  function identifyDevice(btn, deviceKey, label) {
    return action(btn, 'POST', '/api/identify', { device_key: deviceKey }, `${label || 'The bay'} is blinking`);
  }

  // SMART verdict badge from a {verdict, wear_pct_used, summary} summary (null → nothing).
  const SMART_BADGE = {
    ok: ['bg-success', 'SMART OK'], warn: ['bg-warning text-dark', 'SMART WARN'],
    fail: ['bg-danger', 'SMART FAIL'], unknown: ['bg-secondary', 'SMART not reported'],
  };
  function smartBadge(smart, withWear = true) {
    if (!smart || !smart.verdict) return null;
    const [cls, label] = SMART_BADGE[smart.verdict] || ['bg-secondary', 'SMART ?'];
    const wear = withWear && smart.wear_pct_used !== null && smart.wear_pct_used !== undefined
      ? ` · wear ${smart.wear_pct_used}%` : '';
    return el('span', { class: `badge ${cls}`, title: smart.summary || '' }, [icon('heart-pulse', 'me-1'), label + wear]);
  }

  function stopIdentify(btn) {
    return action(btn, 'POST', '/api/identify/stop', {}, 'Stopped blinking');
  }

  // The identify banner (_identify_banner.html): what is blinking, with Stop, or why the
  // last blink ended early. The dashboard feeds it from /api/status; other pages call
  // watchIdentify(), which polls /api/identify.
  function renderIdentifyBanner(idf, error) {
    const banner = document.getElementById('identify-banner');
    if (!banner) return;
    const showErr = !idf && !!error;
    banner.classList.toggle('d-none', !idf && !showErr);
    banner.classList.toggle('alert-info', !showErr);
    banner.classList.toggle('alert-warning', showErr);
    document.getElementById('identify-text')?.classList.toggle('d-none', !idf);
    document.getElementById('btn-identify-stop')?.classList.toggle('d-none', !idf);
    const errNode = document.getElementById('identify-error');
    if (errNode) {
      errNode.classList.toggle('d-none', !showErr);
      errNode.textContent = showErr ? error : '';
    }
    if (idf) {
      setText('identify-label', idf.label || idf.dev_path || '');
      setText('identify-left', idf.starting ? 'starting…' : `${idf.seconds_left ?? 0} s`);
    }
  }

  async function refreshIdentify() {
    try {
      const r = await api('GET', '/api/identify');
      renderIdentifyBanner(r.identify, r.last_error);
      return r.identify;
    } catch (_e) {
      return null;
    }
  }

  function watchIdentify() {
    if (!document.getElementById('identify-banner')) return;
    document.getElementById('btn-identify-stop')?.addEventListener('click',
      (ev) => stopIdentify(ev.currentTarget).then(refreshIdentify));
    refreshIdentify();
    poll(refreshIdentify, 2000);
  }

  // Delegated handler: any <button data-drive-action="sync|scrub|eject|fsck|identify|identify-stop"
  // data-drive-id data-drive-name>
  function bindDriveButtons(root, after) {
    (root || document).addEventListener('click', async (ev) => {
      const btn = ev.target.closest('[data-drive-action]');
      if (!btn) return;
      ev.preventDefault();
      const res = await driveAction(btn, btn.dataset.driveId, btn.dataset.driveAction, btn.dataset.driveName);
      if (res && typeof after === 'function') after(res);
    });
  }

  async function setHold(on, reason) {
    try {
      const st = await api('POST', '/api/hold', { on, reason: reason || '' });
      toast(on ? 'The 02:00 refresh is now HELD' : 'Hold released — the 02:00 refresh will run normally',
        on ? 'warning' : 'success');
      return st;
    } catch (e) {
      toast(e.message, 'danger');
      return null;
    }
  }

  // setInterval that skips ticks while the tab is hidden or a tick is in flight.
  function poll(fn, ms) {
    let busy = false;
    const tick = async () => {
      if (busy || document.hidden) return;
      busy = true;
      try { await fn(); } catch (_e) { /* next tick retries */ } finally { busy = false; }
    };
    const id = setInterval(tick, ms);
    document.addEventListener('visibilitychange', () => { if (!document.hidden) tick(); });
    return id;
  }

  async function copyText(text) {
    try {
      await navigator.clipboard.writeText(text);
      toast('Copied', 'info');
    } catch (_e) {
      const ta = el('textarea', { class: 'visually-hidden' });
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      try { document.execCommand('copy'); toast('Copied', 'info'); } catch (_e2) { toast('Copy failed', 'warning'); }
      ta.remove();
    }
  }

  function initTooltips(root) {
    if (!window.bootstrap || !bootstrap.Tooltip) return;
    (root || document).querySelectorAll('[data-bs-toggle="tooltip"]').forEach((n) => {
      bootstrap.Tooltip.getOrCreateInstance(n);
    });
  }

  document.addEventListener('DOMContentLoaded', () => {
    localizeTimes(document);
    initTooltips(document);
  });

  return {
    toast, api, fmtBytes, fmtDate, fmtAgo, fmtDuration, parseUtc, statusBadge,
    el, icon, clear, setText, localizeTimes, timeEl, action, driveAction, bindDriveButtons,
    identifyDevice, stopIdentify, smartBadge, renderIdentifyBanner, refreshIdentify, watchIdentify, setHold, poll, copyText, initTooltips,
  };
})();
