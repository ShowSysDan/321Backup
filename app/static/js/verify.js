/**
 * Verify page: start a manual verify restore and follow it on its job page.
 */
(() => {
  'use strict';
  const B = window.B321;
  document.getElementById('btn-verify-run')?.addEventListener('click', async (ev) => {
    const driveId = document.getElementById('v-drive').value;
    const body = driveId ? { drive_id: Number(driveId) } : {};
    const res = await B.action(ev.currentTarget, 'POST', '/api/verify/run', body, 'Verify restore queued');
    if (res && res.job) location.href = `/jobs/${res.job.id}`;
  });
})();
