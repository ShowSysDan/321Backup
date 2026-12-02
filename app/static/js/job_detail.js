/**
 * Job detail: incremental log (GET /api/jobs/<id>?after_log_id=N) polled every
 * 2 s while the job is queued or running; progress bar; Cancel.
 */
(() => {
  'use strict';
  const B = window.B321;
  const { el } = B;
  const root = document.getElementById('job');
  if (!root) return;
  const jobId = root.dataset.jobId;
  const logBox = document.getElementById('job-log');
  const follow = document.getElementById('log-follow');
  const cancelBtn = document.getElementById('btn-cancel');
  let lastId = 0;
  let timer = null;
  let finished = false;

  function appendLines(lines) {
    if (!lines.length) return;
    const frag = document.createDocumentFragment();
    lines.forEach((ln) => {
      frag.appendChild(el('div', { class: `log-line lvl-${ln.level}` }, [
        el('span', { class: 'log-ts', text: B.fmtDate(ln.ts, true) }),
        ln.level !== 'INFO' ? el('strong', { text: `${ln.level} ` }) : null,
        ln.message,
      ]));
    });
    logBox.appendChild(frag);
    if (follow.checked) logBox.scrollTop = logBox.scrollHeight;
  }

  function renderJob(job) {
    const status = document.getElementById('job-status');
    status.replaceChildren(B.statusBadge(job.status));
    const bar = document.getElementById('job-progress');
    bar.style.width = `${job.progress}%`;
    bar.textContent = `${job.progress}%`;
    const running = job.status === 'running';
    bar.classList.toggle('progress-bar-striped', running);
    bar.classList.toggle('progress-bar-animated', running);
    bar.classList.toggle('bg-danger', job.status === 'failed');
    bar.classList.toggle('bg-success', job.status === 'ok');
    bar.classList.toggle('bg-warning', job.status === 'warning');
    B.setText('job-summary', job.summary);
    B.setText('job-duration', B.fmtDuration(job.duration_s));
    if (job.started_at) document.getElementById('job-started').replaceChildren(B.timeEl(job.started_at));
    const active = job.status === 'queued' || running;
    cancelBtn.classList.toggle('d-none', !active);
    if (job.cancel_requested) {
      cancelBtn.disabled = true;
      cancelBtn.lastChild.textContent = 'Cancelling…';
    }
    finished = !active;
  }

  async function tick() {
    let more = true;
    while (more) {
      const data = await B.api('GET', `/api/jobs/${jobId}?after_log_id=${lastId}`);
      appendLines(data.log || []);
      lastId = data.last_log_id || lastId;
      renderJob(data.job);
      more = !!data.more;
    }
    if (finished && timer) {
      clearInterval(timer);
      timer = null;
    }
  }

  cancelBtn.addEventListener('click', async () => {
    if (!window.confirm('Cancel this job? A copy in progress is discarded; nothing already verified is touched.')) return;
    const res = await B.action(cancelBtn, 'POST', `/api/jobs/${jobId}/cancel`, {}, 'Cancel requested');
    if (res && res.job) renderJob(res.job);
  });

  tick().catch((e) => B.toast(e.message, 'danger')).finally(() => {
    if (!finished) timer = B.poll(tick, 2000);
  });
})();
