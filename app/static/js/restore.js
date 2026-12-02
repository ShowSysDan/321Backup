/**
 * Restore page: source → night → databases form, typed REPLACE confirmation,
 * hold flag controls, and the (informational) manual push-to-production commands.
 */
(() => {
  'use strict';
  const B = window.B321;
  const { el, clear } = B;
  const PROD_VIP = '10.201.2.150';
  const srcSel = document.getElementById('r-source');
  const nightSel = document.getElementById('r-night');
  const dbBox = document.getElementById('r-dbs');
  const replaceBox = document.getElementById('r-replace-box');
  const confirmIn = document.getElementById('r-confirm');
  let matrix = { nights: [], drives: [] };

  function mode() {
    return document.querySelector('input[name="r-mode"]:checked')?.value || 'suffix';
  }

  function source() {
    const v = srcSel.value;
    return v.startsWith('drive:') ? { source: 'drive', drive_id: Number(v.slice(6)) } : { source: 'headset', drive_id: null };
  }

  function nightsForSource() {
    const s = source();
    return matrix.nights.filter((n) => {
      if (s.source === 'headset') return n.on_headset;
      const c = n.drives[String(s.drive_id)];
      return c && c.status === 'ok';
    });
  }

  function fillNights() {
    const keep = nightSel.value || nightSel.dataset.preselect;
    clear(nightSel);
    const list = nightsForSource();
    if (!list.length) {
      nightSel.appendChild(el('option', { value: '', text: 'no nights available from this source' }));
    }
    list.forEach((n) => {
      let label = n.night;
      if (srcSel.value === 'headset' && n.source) {
        label += n.source.valid ? '' : ' — INVALID';
        if (n.source.log_status && n.source.log_status !== 'done') label += ` (refresh ${n.source.log_status})`;
      }
      label += n.size_bytes ? `  ·  ${B.fmtBytes(n.size_bytes)}` : '';
      nightSel.appendChild(el('option', { value: n.night, text: label }));
    });
    if (keep && list.some((n) => n.night === keep)) nightSel.value = keep;
    fillDbs();
  }

  function fillDbs() {
    clear(dbBox);
    const n = matrix.nights.find((x) => x.night === nightSel.value);
    const dbs = (n && n.databases) || [];
    if (!dbs.length) {
      dbBox.appendChild(el('span', { class: 'small text-secondary', text: n
        ? 'Database list not known for this night (not in the headset catalog): every database in the night will be restored.'
        : 'Choose a night.' }));
    }
    dbs.forEach((db, i) => {
      const id = `r-db-${i}`;
      dbBox.appendChild(el('div', { class: 'form-check' }, [
        el('input', { class: 'form-check-input r-db', type: 'checkbox', id, value: db, checked: true }),
        el('label', { class: 'form-check-label font-monospace small', for: id, text: db }),
      ]));
    });
    update();
  }

  function selectedDbs() {
    return Array.from(document.querySelectorAll('.r-db:checked')).map((c) => c.value);
  }

  function targetName(db) {
    const n = nightSel.value.replaceAll('-', '');
    if (mode() === 'replace') return db;
    const suffix = `_r${n}`;
    return db.slice(0, 63 - suffix.length) + suffix;
  }

  function update() {
    const m = mode();
    replaceBox.classList.toggle('d-none', m !== 'replace');
    const dbs = selectedDbs();
    const anyKnown = document.querySelectorAll('.r-db').length > 0;
    const parts = [];
    if (nightSel.value) parts.push(nightSel.value);
    parts.push(anyKnown ? `${dbs.length} database(s)` : 'all databases');
    parts.push(m === 'replace' ? 'REPLACING the test copy' : 'side by side');
    B.setText('r-summary', parts.join(' · '));
    const submit = document.getElementById('r-submit');
    submit.classList.toggle('btn-danger', m === 'replace');
    submit.classList.toggle('btn-warning', m !== 'replace');
    submit.disabled = !nightSel.value || (anyKnown && !dbs.length)
      || (m === 'replace' && confirmIn.value.trim() !== 'REPLACE');
    renderCommands(dbs.length ? dbs : ((matrix.nights.find((x) => x.night === nightSel.value) || {}).databases || []));
  }

  function renderCommands(dbs) {
    const box = document.getElementById('push-cmds');
    const list = dbs.length ? dbs : ['<db>'];
    const lines = ['# On headset, as the user 321Backup runs as (or postgres).',
      '# 1. Check the restored copy first (the job log names it: _2, _3... when an earlier',
      '#    restore of that night already existed); then, for each database:'];
    list.forEach((db) => {
      const restored = nightSel.value ? targetName(db) : `${db}_rYYYYMMDD`;
      lines.push('');
      lines.push(`pg_dump -Fc -d "${restored}" \\`);
      lines.push(`  | pg_restore -h ${PROD_VIP} -U postgres --clean --if-exists --no-acl -d "${db}"`);
    });
    lines.push('');
    lines.push('# 2. Re-apply grants on production if --no-acl was used, then start the applications.');
    box.textContent = lines.join('\n');
  }

  async function load() {
    try {
      matrix = await B.api('GET', '/api/nights');
    } catch (e) {
      B.toast(`Cannot load nights: ${e.message}`, 'danger');
    }
    fillNights();
  }

  srcSel.addEventListener('change', fillNights);
  nightSel.addEventListener('change', fillDbs);
  dbBox.addEventListener('change', update);
  confirmIn.addEventListener('input', update);
  document.querySelectorAll('input[name="r-mode"]').forEach((r) => r.addEventListener('change', update));
  document.getElementById('r-all').addEventListener('click', () => {
    document.querySelectorAll('.r-db').forEach((c) => { c.checked = true; });
    update();
  });
  document.getElementById('r-none').addEventListener('click', () => {
    document.querySelectorAll('.r-db').forEach((c) => { c.checked = false; });
    update();
  });
  document.getElementById('btn-copy-cmds').addEventListener('click', () => {
    B.copyText(document.getElementById('push-cmds').textContent);
  });

  document.getElementById('restore-form').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    const m = mode();
    const s = source();
    const anyKnown = document.querySelectorAll('.r-db').length > 0;
    const body = {
      source: s.source,
      drive_id: s.drive_id,
      night: nightSel.value,
      databases: anyKnown ? selectedDbs() : [],
      mode: m,
      include_globals: document.getElementById('r-globals').checked,
      hold: document.getElementById('r-hold').checked,
      confirm: m === 'replace' ? confirmIn.value.trim() : '',
    };
    if (m === 'replace' && !window.confirm('Replace the local test copy of the selected databases? Testers using them will lose their work.')) return;
    const btn = document.getElementById('r-submit');
    btn.disabled = true;
    try {
      for (let attempt = 0; attempt < 3; attempt += 1) {
        try {
          const res = await B.api('POST', '/api/restore', body);
          if (res && res.job) {
            B.toast(`Restore queued — job #${res.job.id}`, 'success');
            location.href = `/jobs/${res.job.id}`;
          }
          return;
        } catch (e) {
          const need = e.data && e.data.needs_confirm;
          if (e.status !== 409 || !need) {
            B.toast(e.message, e.status === 409 ? 'warning' : 'danger');
            return;
          }
          // The night is not known to be good (unchecked/invalid headset night, or a drive
          // copy 321Backup cannot vouch for): ask for a second, typed confirmation.
          const typed = window.prompt(`${e.message}.`, '');
          if (typed === null) return;
          if (typed.trim() !== e.data.confirm_text) {
            B.toast('The text did not match; nothing was restored.', 'warning');
            return;
          }
          body[need === 'unchecked' ? 'confirm_unchecked' : 'confirm_untrusted'] = typed.trim();
        }
      }
    } finally {
      btn.disabled = false;
    }
  });

  async function hold(on) {
    let reason = '';
    if (on) {
      reason = window.prompt('Why is the 02:00 refresh being held?', 'recovery in progress');
      if (reason === null) return;
    }
    const st = await B.setHold(on, reason);
    if (st) setTimeout(() => location.reload(), 400);
  }
  document.getElementById('btn-hold-on')?.addEventListener('click', () => hold(true));
  document.getElementById('btn-hold-off')?.addEventListener('click', () => hold(false));

  load();
})();
