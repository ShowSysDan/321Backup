/**
 * Drives list + drive detail: rename / notes, sync / verify files / eject, forget.
 */
(() => {
  'use strict';
  const B = window.B321;
  const nameRe = /^[A-Za-z0-9_-]{1,12}$/;
  const modalEl = document.getElementById('driveEditModal');
  const modal = modalEl ? new bootstrap.Modal(modalEl) : null;

  // Sync / verify files / eject buttons; reload so badges reflect the new state.
  // Identify / Stop blinking only update the banner; the others reload the page.
  B.bindDriveButtons(document, (res) => {
    if (res && 'identify' in res) B.refreshIdentify();
    else setTimeout(() => location.reload(), 800);
  });
  B.watchIdentify();

  document.querySelectorAll('.btn-edit').forEach((btn) => {
    btn.addEventListener('click', () => {
      document.getElementById('edit-drive-id').value = btn.dataset.driveId;
      document.getElementById('edit-name').value = btn.dataset.name || '';
      document.getElementById('edit-notes').value = btn.dataset.notes || '';
      document.getElementById('edit-name').classList.remove('is-invalid');
      modal.show();
    });
  });

  document.getElementById('drive-edit-form')?.addEventListener('submit', async (ev) => {
    ev.preventDefault();
    const id = document.getElementById('edit-drive-id').value;
    const nameIn = document.getElementById('edit-name');
    const name = nameIn.value.trim();
    if (!nameRe.test(name)) {
      nameIn.classList.add('is-invalid');
      B.toast('Name must be 1-12 characters: letters, digits, _ or -', 'warning');
      return;
    }
    const res = await B.action(document.getElementById('btn-edit-save'), 'PATCH', `/api/drives/${id}`,
      { name, notes: document.getElementById('edit-notes').value }, 'Saved');
    if (res) {
      modal.hide();
      setTimeout(() => location.reload(), 400);
    }
  });

  document.querySelectorAll('.btn-forget').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const name = btn.dataset.name;
      if (!window.confirm(`Forget drive "${name}"?\n\nIts record and the list of nights it holds are removed from 321Backup. `
        + 'Nothing on the SSD itself is touched; if it comes back to the dock it will be recognised again.')) return;
      const res = await B.action(btn, 'DELETE', `/api/drives/${btn.dataset.driveId}`, {}, `${name} forgotten`);
      if (res) {
        if (btn.dataset.redirect) location.href = btn.dataset.redirect;
        else btn.closest('tr')?.remove();
      }
    });
  });
})();
