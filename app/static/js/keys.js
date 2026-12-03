/**
 * 321Backup — Keys page and the "Encryption & keys" card on a drive page.
 *
 * Generated passphrases arrive once in an API response, are shown in the
 * passphrase modal and dropped from the page as soon as it closes. They are
 * never written to storage, the URL or the console. Text goes in with
 * textContent only (B321.el), never innerHTML.
 */
(() => {
  'use strict';
  const { api, toast, el, icon, clear, fmtDate } = window.B321;

  // ── passphrase modal ───────────────────────────────────────────────────
  function showPassphrase({ title, intro, passphrase, confirm, cancel }) {
    const node = document.getElementById('passphrase-modal');
    if (!node) return;
    const modal = bootstrap.Modal.getOrCreateInstance(node);
    const text = document.getElementById('passphrase-text');
    const input = document.getElementById('passphrase-confirm');
    const error = document.getElementById('passphrase-error');
    const ok = document.getElementById('passphrase-ok');
    const no = document.getElementById('passphrase-cancel');
    document.getElementById('passphrase-title').textContent = title;
    document.getElementById('passphrase-intro').textContent = intro;
    text.textContent = passphrase;
    input.value = '';
    error.textContent = '';
    const wipe = () => { text.textContent = ''; input.value = ''; };
    const finish = () => { ok.onclick = null; no.onclick = null; input.onkeydown = null; wipe(); modal.hide(); };
    ok.onclick = async () => {
      ok.disabled = true;
      error.textContent = '';
      try {
        await confirm(input.value.trim().toUpperCase());
        finish();
      } catch (e) {
        error.textContent = e.message;
      } finally {
        ok.disabled = false;
      }
    };
    input.onkeydown = (ev) => { if (ev.key === 'Enter') { ev.preventDefault(); ok.click(); } };
    no.onclick = () => { finish(); if (cancel) cancel(); };
    modal.show();
    node.addEventListener('shown.bs.modal', () => input.focus(), { once: true });
  }

  const reload = (ms = 600) => setTimeout(() => window.location.reload(), ms);

  async function run(btn, fn) {
    if (btn) btn.disabled = true;
    try {
      await fn();
    } catch (e) {
      toast(e.message, 'danger');
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  function jobToast(r, what) {
    if (r && r.job) toast(`${what}: job #${r.job.id} queued`, 'info');
    else if (r && r.message) toast(r.message, 'info');
  }

  // ── Keys page ──────────────────────────────────────────────────────────
  function initKeysPage() {
    const bind = (id, fn) => {
      const b = document.getElementById(id);
      if (b) b.addEventListener('click', () => run(b, () => fn(b)));
    };

    bind('btn-init', async () => {
      const r = await api('POST', '/api/keys/init');
      toast(r.message);
      reload();
    });

    bind('btn-recovery-new', async (b) => {
      if (b.textContent.includes('new') && !window.confirm(
        'Make a NEW recovery passphrase?\n\nDrives in the dock get it now and drives that are away get it when '
        + 'they come back; the old passphrase is removed from each drive at that moment. Until then the old '
        + 'paper copy still opens the drives that are away, so keep it until they have all been back.')) return;
      const r = await api('POST', '/api/keys/recovery/new');
      showPassphrase({
        title: 'Recovery passphrase',
        intro: 'This passphrase opens every 321Backup drive, on any Linux computer, even without headset.',
        passphrase: r.passphrase,
        confirm: async (last) => {
          const c = await api('POST', '/api/keys/recovery/confirm', { token: r.token, last_group: last });
          toast(`Recovery passphrase ${c.id} stored` + (c.queued && c.queued.length
            ? `; ${c.queued.length} drive(s) in the dock are being updated` : ''));
          reload(1200);
        },
        cancel: () => api('POST', '/api/keys/recovery/cancel', { token: r.token }).catch(() => {}),
      });
      r.passphrase = null;
    });

    bind('btn-recovery-adopt', async () => {
      const pw = window.prompt('Type the recovery passphrase you already have (6 groups of 4):');
      if (!pw) return;
      const c = await api('POST', '/api/keys/recovery/adopt', { passphrase: pw });
      toast(`Recovery passphrase ${c.id} stored`);
      reload(1200);
    });

    bind('btn-rotate', async () => {
      if (!window.confirm('Replace headset\'s key?\n\nDrives in the dock get the new key now; drives that are away '
        + 'get it when they come back. The previous key is kept until then.')) return;
      const r = await api('POST', '/api/keys/headset/rotate');
      toast(r.message);
      reload(1200);
    });

    bind('btn-forget-prev', async (b) => {
      const left = b.dataset.outstanding;
      let body = {};
      if (left) {
        const typed = window.prompt(`${left} may still need the previous key (they have not been back since it `
          + 'was replaced). Afterwards only the recovery passphrase (or a personal key) opens them, and their '
          + 'headset key is renewed through it when they come back.\n\nType FORGET to delete it anyway:');
        if (typed !== 'FORGET') return;
        body = { confirm: 'FORGET' };
      } else if (!window.confirm('Delete the previous headset key? Every drive has the new one.')) {
        return;
      }
      const r = await api('POST', '/api/keys/headset/forget-prev', body);
      toast(r.message);
      reload();
    });

    const form = document.getElementById('test-form');
    if (form) {
      form.addEventListener('submit', (ev) => {
        ev.preventDefault();
        const pass = document.getElementById('test-pass');
        const drive = document.getElementById('test-drive');
        const out = document.getElementById('test-result');
        const btn = form.querySelector('button[type=submit]');
        run(btn, async () => {
          clear(out);
          out.appendChild(el('span', { class: 'text-secondary' }, [
            el('span', { class: 'spinner-border spinner-border-sm me-2' }), 'testing (a few seconds per key slot)…']));
          try {
            const r = await api('POST', '/api/keys/test', { passphrase: pass.value, drive_id: drive.value });
            clear(out);
            out.appendChild(el('span', { class: r.ok ? 'text-success' : 'text-danger' }, [
              icon(r.ok ? 'check-circle-fill' : 'x-circle-fill', 'me-1'), r.message]));
          } catch (e) {
            clear(out);
            throw e;
          } finally {
            pass.value = '';
          }
        });
      });
    }
  }

  // ── drive page card ────────────────────────────────────────────────────
  const STATE_CLASS = {
    ok: 'bg-success', update: 'bg-warning text-dark', problem: 'bg-danger', pending: 'bg-warning text-dark',
    scheduled: 'bg-secondary',
    unchecked: 'bg-secondary', off: 'bg-secondary',
  };
  const ROLE_TEXT = {
    headset: 'headset\'s key', recovery: 'recovery passphrase', extra: 'personal key', unknown: 'not added by 321Backup',
  };

  function slotRow(card, s, k) {
    const name = card.dataset.driveName;
    let what = ROLE_TEXT[s.role] || s.role;
    if (s.role === 'extra' && s.label) what = `personal key “${s.label}”`;
    const statusText = { current: 'current', previous: 'previous key (removed when no longer needed)',
      old: 'replaced (removed at the next key check)', personal: '', unknown: '' }[s.status] || '';
    const removable = k.present && (s.role === 'extra' || s.role === 'unknown' || s.status === 'old'
      || s.status === 'previous');
    const btn = removable ? el('button', {
      class: 'btn btn-xs btn-outline-danger',
      onclick: (ev) => run(ev.currentTarget, async () => {
        if (!window.confirm(`Remove ${what} (slot ${s.slot}) from ${name}?\n\nThat passphrase will no longer open `
          + 'this drive. Copies of the drive made earlier are not affected.')) return;
        await api('POST', `/api/drives/${card.dataset.driveId}/keys/remove`, { slot: s.slot });
        toast(`Removed ${what} from ${name}`);
        loadCard(card);
      }),
    }, [icon('trash', 'me-1'), 'Remove']) : null;
    return el('tr', {}, [
      el('td', { class: 'tabular', text: s.slot }),
      el('td', {}, [what, statusText ? el('div', { class: 'text-secondary', text: statusText }) : null]),
      el('td', { class: 'd-none d-sm-table-cell', text: s.created ? fmtDate(s.created) : '—' }),
      el('td', { class: 'text-end' }, [btn]),
    ]);
  }

  async function loadCard(card) {
    const body = document.getElementById('keys-body');
    const badge = document.getElementById('keys-state');
    const id = card.dataset.driveId;
    const name = card.dataset.driveName;
    let k;
    try {
      k = await api('GET', `/api/drives/${id}/keys`);
    } catch (e) {
      clear(body);
      body.appendChild(el('div', { class: 'text-danger', text: e.message }));
      return;
    }
    clear(badge);
    badge.appendChild(el('span', { class: `badge ${STATE_CLASS[k.state] || 'bg-secondary'}` }, [
      k.state !== 'off' ? icon('lock-fill', 'me-1') : null, k.text]));
    clear(body);

    const buttons = el('div', { class: 'd-flex flex-wrap gap-2 mt-3' });
    const button = (cls, ic, label, title, fn, disabled) => buttons.appendChild(el('button', {
      class: `btn btn-sm ${cls}`, title, disabled: !!disabled,
      onclick: (ev) => run(ev.currentTarget, fn),
    }, [icon(ic, 'me-1'), label]));

    if (k.keystore_problem) {
      body.appendChild(el('div', { class: 'alert alert-warning py-1 px-2 mb-2',
        text: `The key store could not be read (${k.keystore_problem}); what is shown may be incomplete.` }));
    }
    const cancelButton = (label, question) => button('btn-outline-secondary', 'x-circle', label, '', async () => {
      if (!window.confirm(question)) return;
      const r = await api('POST', `/api/drives/${id}/encrypt/cancel`);
      toast(r.message);
      setTimeout(() => loadCard(card), 600);
    });
    if (k.state === 'scheduled') {
      body.appendChild(el('p', { class: 'mb-1' }, [`${name} is encrypted in place when it is next in the dock. `
        + 'Nothing has been changed on it yet.']));
      if (k.error) body.appendChild(el('div', { class: 'text-danger', text: k.error }));
      cancelButton('Cancel scheduled encryption', `Cancel the scheduled encryption of ${name}? It stays unencrypted.`);
    } else if (k.state === 'pending') {
      const what = k.crypt_pending === 'encrypt' ? 'encryption' : 'new master key';
      body.appendChild(el('p', { class: 'mb-1' }, [k.busy
        ? `The ${what} of ${name} is in progress. `
        : `The ${what} of ${name} has not finished. The drive is not used until it has finished; it resumes by `
          + 'itself when the drive is in the dock. ',
      el('strong', { text: 'Until then only headset\'s key opens it, not the recovery passphrase.' })]));
      if (k.error) body.appendChild(el('div', { class: 'text-danger', text: k.error }));
      if (k.present && !k.busy) {
        button('btn-outline-warning', 'play-fill', 'Resume now', '', async () => {
          const r = k.crypt_pending === 'encrypt'
            ? await api('POST', `/api/drives/${id}/encrypt`)
            : await api('POST', `/api/drives/${id}/rekey`, { confirm: name });
          jobToast(r, `Resuming ${what}`);
          setTimeout(() => loadCard(card), 1500);
        });
        // The server refuses once cryptsetup has started on the SSD.
        if (k.can_cancel) {
          cancelButton(`Cancel ${what}`, `Cancel the ${what} of ${name}? This only works if it has not started `
            + 'on the SSD yet.');
        }
      }
    } else if (!k.encrypted) {
      body.appendChild(el('p', { class: 'mb-1' }, [`${name} is not encrypted: anyone who has the SSD can read its `
        + 'backups.']));
      if (!k.ready) {
        body.appendChild(el('div', { class: 'text-secondary' }, ['Set a recovery passphrase on the ',
          el('a', { href: '/keys', text: 'Keys page' }), ' first.']));
      }
      button('btn-outline-warning', 'lock', k.present ? 'Encrypt in place' : 'Encrypt when back in the dock',
        'Its backups stay on it. The whole SSD is read and rewritten: this takes hours for a large drive', async () => {
          if (!window.confirm(`Encrypt ${name} in place?\n\nIts backups stay on it. Every block is read and `
            + 'rewritten, which takes a few hours on a large SSD; nothing else uses the drive meanwhile. If it is '
            + 'interrupted (power, unplugged) it resumes when the drive is back.\n\nAfterwards it opens with '
            + 'headset\'s key or the recovery passphrase.')) return;
          const r = await api('POST', `/api/drives/${id}/encrypt`);
          jobToast(r, `Encrypting ${name}`);
          setTimeout(() => loadCard(card), 1500);
        }, !k.ready);
    } else {
      if (k.error) body.appendChild(el('div', { class: 'alert alert-danger py-1 px-2 mb-2', text: k.error }));
      const table = el('table', { class: 'table table-sm align-middle mb-1' }, [
        el('thead', {}, [el('tr', {}, [el('th', { text: 'Slot' }), el('th', { text: 'Key' }),
          el('th', { class: 'd-none d-sm-table-cell', text: 'Added' }), el('th')])]),
        el('tbody', {}, (k.slots || []).map((s) => slotRow(card, s, k))),
      ]);
      if ((k.slots || []).length) body.appendChild(el('div', { class: 'table-responsive' }, [table]));
      else body.appendChild(el('p', { class: 'text-secondary', text: 'Key slots are read at the next key check.' }));
      body.appendChild(el('div', { class: 'text-secondary' }, [
        `Master key made ${k.master_key_at ? fmtDate(k.master_key_at) : 'before 321Backup recorded it'}`,
        k.header_backup_at ? ` · header backup ${fmtDate(k.header_backup_at)}` : '']));
      if (k.present) {
        button('btn-outline-info', 'arrow-repeat', 'Check keys now', 'Add missing keys, remove replaced ones', async () => {
          const r = await api('POST', `/api/drives/${id}/keys/sync`);
          jobToast(r, `Checking the keys of ${name}`);
          setTimeout(() => loadCard(card), 1500);
        });
        button('btn-outline-primary', 'person-plus', 'Add personal key', 'A passphrase that opens only this drive',
          async () => {
            const label = window.prompt(`Name for the new key on ${name} (who has it, or what it is for):`);
            if (!label) return;
            const r = await api('POST', `/api/drives/${id}/keys/add`, { label });
            showPassphrase({
              title: `Personal key for ${name}`,
              intro: `“${r.label}” opens only ${name}. It is removed if the drive gets a new master key.`,
              passphrase: r.passphrase,
              confirm: async (last) => {
                const c = await api('POST', `/api/drives/${id}/keys/add/confirm`, { token: r.token, last_group: last });
                toast(`Personal key “${c.label}” added to ${name} (slot ${c.slot})`);
                loadCard(card);
              },
            });
          });
        button('btn-outline-warning', 'shuffle', 'New master key',
          'Re-encrypt every block with a new data key; personal keys are removed', async () => {
            const typed = window.prompt(`NEW MASTER KEY for ${name}\n\nEvery block is decrypted and encrypted again `
              + 'with a new data key (hours on a large SSD; the backups stay). Use it if an old copy of the drive\'s '
              + 'header (with a key you no longer trust) may exist. Personal keys are REMOVED; headset\'s key and '
              + `the recovery passphrase are kept.\n\nType ${name} to confirm:`);
            if (typed === null) return;
            const r = await api('POST', `/api/drives/${id}/rekey`, { confirm: typed });
            jobToast(r, `New master key for ${name}`);
            setTimeout(() => loadCard(card), 1500);
          });
        button('btn-outline-danger', 'fire', 'Crypto-erase', 'Destroy every key: the backups on it are gone for good',
          async () => {
            const typed = window.prompt(`CRYPTO-ERASE ${name}\n\nEvery key slot is destroyed in seconds. The backups `
              + 'on this SSD can NEVER be read again, by anyone. Use it before you retire or hand over the drive.'
              + `\n\nType ${name} to confirm:`);
            if (typed === null) return;
            const r = await api('POST', `/api/drives/${id}/erase`, { confirm: typed });
            jobToast(r, `Crypto-erasing ${name}`);
            setTimeout(() => window.location.reload(), 2500);
          });
      } else {
        body.appendChild(el('div', { class: 'text-secondary mt-2', text: 'Keys can be changed when the drive is in the dock.' }));
      }
    }
    if (buttons.childElementCount) body.appendChild(buttons);
  }

  document.addEventListener('DOMContentLoaded', () => {
    if (document.getElementById('btn-recovery-new') || document.getElementById('btn-init')) initKeysPage();
    const card = document.getElementById('keys-card');
    if (card) loadCard(card);
  });
})();
