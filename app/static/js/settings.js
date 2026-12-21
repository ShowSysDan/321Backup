/**
 * Settings page: per-group save (PUT /api/settings), syslog test, Uptime Kuma test push, ntfy test.
 * Sensitive fields: left blank → unchanged (never sent); "clear this value" sends null.
 */
(() => {
  'use strict';
  const B = window.B321;

  function markErrors(card, errorKeys) {
    card.querySelectorAll('.setting-input').forEach((input) => {
      const key = input.dataset.key;
      const msg = (errorKeys || {})[key];
      input.classList.toggle('is-invalid', !!msg);
      const fb = document.getElementById(`err-${key}`);
      if (fb) {
        fb.textContent = msg || '';
        fb.style.display = msg ? 'block' : '';
      }
    });
  }

  document.querySelectorAll('.btn-save-group').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const group = btn.dataset.group;
      const card = btn.closest('.card');
      const payload = {};
      card.querySelectorAll('.setting-input').forEach((input) => {
        const key = input.dataset.key;
        if (input.dataset.bool === 'true') {
          payload[key] = input.checked ? 'true' : 'false';
          return;
        }
        const val = input.value.trim();
        if (input.dataset.sensitive === 'true') {
          const clearBox = card.querySelector(`.setting-clear[data-key="${key}"]`);
          if (val && val !== '***') payload[key] = val;
          else if (clearBox && clearBox.checked) payload[key] = null;   // null = clear
          return;
        }
        payload[key] = val;
      });
      if (!Object.keys(payload).length) {
        B.toast('No changes to save', 'info');
        return;
      }
      btn.disabled = true;
      try {
        const resp = await fetch('/api/settings', {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
          body: JSON.stringify(payload),
        });
        let data = {};
        try { data = await resp.json(); } catch (_e) { data = {}; }
        markErrors(card, data.error_keys);
        if (!resp.ok) {
          B.toast(data.error || `Save failed (HTTP ${resp.status})`, 'danger');
          return;
        }
        if (data.errors && data.errors.length) {
          B.toast(`Saved with errors: ${data.errors.join('; ')}`, 'warning');
        } else if (data.updated && data.updated.length) {
          B.toast(`${group} saved (${data.updated.length} changed)`, 'success');
        } else {
          B.toast(`${group}: nothing changed`, 'info');
        }
        card.querySelectorAll('input[data-sensitive="true"]').forEach((input) => {
          const key = input.dataset.key;
          if ((data.saved || []).includes(key)) {
            input.placeholder = payload[key] ? '(set — type to change)' : '(not set)';
          }
          input.value = '';
        });
        card.querySelectorAll('.setting-clear').forEach((c) => { c.checked = false; });
      } catch (_e) {
        B.toast('Network error', 'danger');
      } finally {
        btn.disabled = false;
      }
    });
  });

  document.getElementById('btn-syslog-test')?.addEventListener('click', async (ev) => {
    const btn = ev.currentTarget;
    btn.disabled = true;
    try {
      const data = await B.api('POST', '/api/settings/syslog/test', {});
      if (data.sent) B.toast(`Test sent → ${data.target} (${data.format || ''})`, 'success');
      else B.toast(data.reason || 'Test message could not be sent', 'warning');
    } catch (e) {
      B.toast(e.message, 'danger');
    } finally {
      btn.disabled = false;
    }
  });

  document.getElementById('btn-kuma-test')?.addEventListener('click', async (ev) => {
    const btn = ev.currentTarget;
    btn.disabled = true;
    try {
      const data = await B.api('POST', '/api/settings/kuma/test', {});
      if (data.ok) B.toast(`Pushed status=${data.status}: ${data.health || data.message || ''}`, data.status === 'up' ? 'success' : 'warning');
      else B.toast(data.message || 'Push failed', 'warning');
    } catch (e) {
      B.toast(e.message, 'danger');
    } finally {
      btn.disabled = false;
    }
  });

  document.getElementById('btn-ntfy-test')?.addEventListener('click', async (ev) => {
    const btn = ev.currentTarget;
    btn.disabled = true;
    try {
      const data = await B.api('POST', '/api/settings/ntfy/test', {});
      if (data.ok) B.toast(`Test notification ${data.message}`, 'success');
      else B.toast(data.message || 'Test notification could not be sent', 'warning');
    } catch (e) {
      B.toast(e.message, 'danger');
    } finally {
      btn.disabled = false;
    }
  });
})();
