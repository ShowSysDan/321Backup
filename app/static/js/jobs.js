/**
 * Jobs list: while any listed job is queued/running, re-fetch the list (same
 * filters) every 3 s and rebuild the rows.
 */
(() => {
  'use strict';
  const B = window.B321;
  const { el, clear } = B;
  const tbody = document.getElementById('jobs-body');
  if (!tbody) return;

  function row(j) {
    return el('tr', {}, [
      el('td', {}, [el('a', { href: `/jobs/${j.id}`, text: j.id })]),
      el('td', {}, [j.kind, j.night ? el('div', { class: 'small text-secondary', text: j.night }) : null]),
      el('td', { text: j.drive_name || '—' }),
      el('td', { class: 'small d-none d-md-table-cell', text: j.trigger }),
      el('td', {}, [B.statusBadge(j.status), j.status === 'running' ? el('span', { class: 'small tabular ms-1', text: `${j.progress}%` }) : null]),
      el('td', { class: 'small' }, [B.timeEl(j.created_at)]),
      el('td', { class: 'small tabular d-none d-sm-table-cell', text: B.fmtDuration(j.duration_s) }),
      el('td', { class: 'small text-break d-none d-lg-table-cell', text: j.summary || '' }),
    ]);
  }

  async function refresh() {
    const q = new URLSearchParams({ limit: '200' });
    if (tbody.dataset.kind) q.set('kind', tbody.dataset.kind);
    if (tbody.dataset.status) q.set('status', tbody.dataset.status);
    const data = await B.api('GET', `/api/jobs?${q}`);
    const jobs = data.jobs || [];
    if (!jobs.length) return;
    clear(tbody);
    jobs.forEach((j) => tbody.appendChild(row(j)));
  }

  B.poll(async () => {
    const active = Array.from(tbody.querySelectorAll('.badge')).some((b) => ['running', 'queued'].includes(b.textContent));
    if (active) await refresh();
  }, 3000);
})();
