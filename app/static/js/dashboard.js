/**
 * Dashboard: renders /api/status (embedded on first load, then polled every 5 s).
 * All DOM is built with B321.el / textContent.
 */
(() => {
  'use strict';
  const B = window.B321;
  const { el, icon, clear, setText } = B;
  const BAYS = 4;
  const RUN_LABELS = {
    drive_poll: 'Dock poll',
    daily_sync: 'Daily sync',
    weekly_verify: 'Weekly verify restore',
    kuma_heartbeat: 'Uptime Kuma heartbeat',
    events_trim: 'Event log trim',
    smart_daily: 'Daily SMART reading',
  };
  const KIND_LABELS = {
    drive: null,
    blank: 'Blank drive',
    foreign: 'Foreign drive',
    unrecognized: 'Unrecognized 321Backup drive',
    adoptable: 'Unregistered 321Backup drive',
    conflict: 'Identity conflict',
    duplicate: 'Duplicate drive',
    outside_dock: 'Not on the pinned dock',
  };
  const KIND_NOTES = {
    unrecognized: 'Has a 321Backup label but its marker could not be read. It is not used.',
    adoptable: 'A 321Backup drive this installation does not know (another install, or a lost database). '
      + 'It is not synced, checked or pruned until you adopt it.',
    conflict: 'Carries the marker of a registered drive, but is not the disk recorded for it '
      + '(a copied marker, or the drive restored onto a new SSD). It is not used until you confirm it.',
    duplicate: 'Another device in the dock carries the same filesystem (a byte-for-byte copy). '
      + 'Neither is used until one is removed.',
    outside_dock: 'This disk is not on the pinned dock, so 321Backup ignores it.',
  };
  const NO_INIT = new Set(['conflict', 'duplicate', 'outside_dock']);
  const initModalEl = document.getElementById('initModal');
  const initModal = initModalEl ? new bootstrap.Modal(initModalEl) : null;
  let initDevice = null;

  // ── Helpers ─────────────────────────────────────────────────────────────
  function show(node, on) { if (node) node.classList.toggle('d-none', !on); }

  function kv(label, valueNode) {
    return el('div', { class: 'd-flex justify-content-between gap-2 small' }, [
      el('span', { class: 'text-secondary', text: label }),
      valueNode instanceof Node ? valueNode : el('span', { class: 'text-end tabular', text: valueNode ?? '—' }),
    ]);
  }

  function removalIndicator(safe) {
    return safe
      ? el('div', { class: 'removal-indicator safe' }, [icon('check-circle-fill', 'me-1'), 'SAFE TO REMOVE'])
      : el('div', { class: 'removal-indicator in-use' }, [icon('exclamation-octagon-fill', 'me-1'), 'IN USE — DO NOT REMOVE']);
  }

  function capacityBar(drive, dev) {
    const cap = Number(drive.capacity_bytes || dev.size_bytes || 0);
    const wrap = el('div', { class: 'my-2' });
    if (!cap || drive.free_bytes === null || drive.free_bytes === undefined) {
      wrap.appendChild(el('div', { class: 'small text-secondary', text: `Capacity ${B.fmtBytes(cap || null)} — space not measured yet` }));
      return wrap;
    }
    const free = Number(drive.free_bytes);
    const used = Number(drive.used_bytes ?? Math.max(0, cap - free));
    const reserve = Math.min(Number(drive.reserve_bytes || 0), free);
    const usable = Math.max(0, free - reserve);
    const pct = (n) => `${Math.max(0, Math.min(100, (n / cap) * 100)).toFixed(2)}%`;
    const bar = el('div', { class: 'progress cap-bar', role: 'img',
      'aria-label': `Used ${B.fmtBytes(used)} of ${B.fmtBytes(cap)}` }, [
      el('div', { class: 'progress-bar bg-info', style: { width: pct(used) }, title: `Used ${B.fmtBytes(used)}` }),
      el('div', { class: 'progress-bar bg-success bg-opacity-50', style: { width: pct(usable) }, title: `Free for backups ${B.fmtBytes(usable)}` }),
      el('div', { class: 'progress-bar cap-reserve', style: { width: pct(reserve) }, title: `Reserve ${B.fmtBytes(reserve)}` }),
    ]);
    wrap.append(bar, el('div', { class: 'cap-legend d-flex flex-wrap gap-2 mt-1' }, [
      el('span', {}, [el('span', { class: 'sw bg-info' }), `used ${B.fmtBytes(used)}`]),
      el('span', {}, [el('span', { class: 'sw bg-success bg-opacity-50' }), `free ${B.fmtBytes(usable)}`]),
      el('span', {}, [el('span', { class: 'sw cap-reserve', style: { background: 'rgba(255,193,7,0.45)' } }),
        `reserve ${drive.reserve_percent ?? ''}%`]),
      el('span', { class: 'ms-auto text-secondary', text: `of ${B.fmtBytes(cap)}` }),
    ]));
    return wrap;
  }

  function bayHeader(dev, idx) {
    return el('div', { class: 'card-header d-flex align-items-center gap-2' }, [
      icon('device-ssd'),
      el('span', { class: 'fw-semibold text-nowrap', text: dev && dev.bay ? `Bay ${dev.bay}` : `Slot ${idx + 1}` }),
      dev && dev.identifying ? el('span', { class: 'badge bg-info text-dark' }, [icon('lightbulb-fill', 'me-1'), 'blinking']) : null,
      dev && dev.link_mbps != null && dev.link_mbps < 5000
        ? el('span', { class: 'badge bg-warning text-dark', title: `USB link at ${dev.link_mbps} Mbit/s (USB 2): copies and encryption are about 5× slower. Use a USB 3 port and cable.` },
          [icon('speedometer', 'me-1'), 'USB 2'])
        : null,
      dev ? el('span', { class: 'ms-auto font-monospace small text-secondary text-truncate min-w-0',
        title: dev.dev_path || '', text: dev.dev_path || '' }) : null,
    ]);
  }

  // Identify: blink this bay's light (read-only), or stop it while it blinks.
  function identifyButton(dev, label, busy) {
    if (dev.identifying) {
      return el('button', { class: 'btn btn-sm btn-info', title: 'Stop blinking this bay',
        onclick: (ev) => B.stopIdentify(ev.currentTarget).then(refresh) }, [icon('stop-circle', 'me-1'), 'Stop']);
    }
    return el('button', { class: 'btn btn-sm btn-outline-light', disabled: !!busy,
      title: 'Blink this bay\'s light so you can find the SSD (reads only, never writes)',
      onclick: (ev) => B.identifyDevice(ev.currentTarget, dev.key, label).then(refresh) },
    [icon('lightbulb', 'me-1'), 'Identify']);
  }

  // ── Dock cards ──────────────────────────────────────────────────────────
  function driveCard(dev, idx) {
    const d = dev.drive;
    const safe = !!dev.safe_to_remove;
    const busy = !!dev.busy;
    const card = el('div', { class: `card tile bay-card ${safe ? 'border-success' : 'border-danger'}` });
    card.appendChild(bayHeader(dev, idx));
    const body = el('div', { class: 'card-body d-flex flex-column gap-1' });
    body.appendChild(el('div', { class: 'd-flex align-items-baseline gap-2' }, [
      el('a', { class: 'drive-name text-warning text-decoration-none text-nowrap', href: `/drives/${d.id}`, text: d.name }),
      d.notes ? el('span', { class: 'small text-secondary text-truncate min-w-0', title: d.notes, text: d.notes }) : null,
    ]));
    body.appendChild(el('div', { class: 'dev-meta', text: [dev.model || d.model, dev.serial || d.serial].filter(Boolean).join(' · ') || '—' }));
    body.appendChild(capacityBar(d, dev));
    body.appendChild(kv('Nights', `${d.night_count ?? 0}`));
    body.appendChild(kv('Newest', d.newest_night || '—'));
    body.appendChild(kv('Oldest', d.oldest_night || '—'));
    const syncNode = el('span', { class: 'd-flex align-items-center gap-1' }, [
      d.last_sync_status ? B.statusBadge(d.last_sync_status) : null,
      el('span', { class: 'tabular', text: d.last_sync_at ? B.fmtAgo(d.last_sync_at) : 'never', title: d.last_sync_at ? B.fmtDate(d.last_sync_at, true) : '' }),
    ]);
    body.appendChild(kv('Last sync', syncNode));
    const smart = dev.smart || d.smart;
    body.appendChild(kv('Health', smart && smart.verdict
      ? el('a', { href: `/drives/${d.id}#health-card`, class: 'text-decoration-none' }, [B.smartBadge(smart)])
      : el('span', { class: 'text-secondary small', text: smart && smart.error ? 'SMART unreadable' : 'not read yet',
        title: (smart && smart.error) || '' })));
    body.appendChild(el('div', { class: 'mt-2' }, [removalIndicator(safe)]));
    body.appendChild(el('div', { class: 'd-flex flex-wrap gap-1 mt-2' }, [
      el('button', { class: 'btn btn-sm btn-outline-warning', dataset: { driveAction: 'sync', driveId: d.id, driveName: d.name },
        disabled: busy, title: 'Copy every new night to this drive now' }, [icon('arrow-repeat', 'me-1'), 'Sync now']),
      el('button', { class: 'btn btn-sm btn-outline-info', dataset: { driveAction: 'scrub', driveId: d.id, driveName: d.name },
        disabled: busy, title: 'Re-hash and re-read every night on this drive' }, [icon('shield-check', 'me-1'), 'Verify files']),
      identifyButton(dev, d.name, busy),
      el('button', { class: 'btn btn-sm btn-outline-secondary ms-auto', dataset: { driveAction: 'eject', driveId: d.id, driveName: d.name },
        disabled: busy, title: 'Make sure the drive is unmounted' }, [icon('eject', 'me-1'), 'Eject']),
    ]));
    card.appendChild(body);
    return card;
  }

  function otherCard(dev, idx) {
    const safe = !!dev.safe_to_remove;
    const kind = dev.kind || 'blank';
    const card = el('div', { class: `card tile bay-card ${kind === 'blank' ? 'border-secondary' : 'border-warning'}` });
    card.appendChild(bayHeader(dev, idx));
    const body = el('div', { class: 'card-body d-flex flex-column gap-1' });
    body.appendChild(el('div', { class: 'drive-name', text: KIND_LABELS[kind] || kind }));
    body.appendChild(el('div', { class: 'dev-meta', text: [dev.model, dev.serial].filter(Boolean).join(' · ') || '—' }));
    body.appendChild(kv('Size', B.fmtBytes(dev.size_bytes)));
    body.appendChild(kv('Filesystem', [dev.fs_type, dev.fs_label].filter(Boolean).join(' ') || 'none'));
    if (dev.drive_name && (kind === 'conflict' || kind === 'duplicate' || kind === 'outside_dock')) {
      body.appendChild(kv('Claims to be', dev.drive_name));
    }
    if (dev.marker_name && kind === 'adoptable') body.appendChild(kv('Marker name', dev.marker_name));
    if (KIND_NOTES[kind]) {
      body.appendChild(el('div', { class: 'small text-warning', text: KIND_NOTES[kind] }));
    }
    if (dev.pin_problem) body.appendChild(el('div', { class: 'small text-secondary', text: dev.pin_problem }));
    if (dev.smart && dev.smart.verdict) body.appendChild(kv('Health', B.smartBadge(dev.smart)));
    body.appendChild(el('div', { class: 'mt-2' }, [removalIndicator(safe)]));
    const buttons = [];
    if (kind === 'adoptable') {
      buttons.push(el('button', { class: 'btn btn-sm btn-outline-warning', disabled: !!dev.busy,
        onclick: (ev) => adoptDevice(ev.currentTarget, dev) }, [icon('box-arrow-in-down', 'me-1'), 'Adopt…']));
    }
    if (kind === 'conflict' && dev.drive_name) {
      buttons.push(el('button', { class: 'btn btn-sm btn-outline-warning', disabled: !!dev.busy,
        onclick: (ev) => acceptDevice(ev.currentTarget, dev) }, [icon('patch-question', 'me-1'), `This is ${dev.drive_name}…`]));
    }
    if (!NO_INIT.has(kind)) {
      buttons.push(el('button', { class: 'btn btn-sm btn-outline-danger', disabled: !!dev.busy,
        onclick: () => openInit(dev) }, [icon('eraser', 'me-1'), 'Initialize…']));
    }
    if (kind !== 'outside_dock') {
      buttons.push(identifyButton(dev, KIND_LABELS[kind] || dev.dev_path, dev.busy || dev.mounted));
      buttons.push(el('button', { class: 'btn btn-sm btn-outline-secondary', disabled: !!(dev.busy || dev.mounted),
        title: 'Read this SSD\'s own health report (read-only; not stored for unregistered disks)',
        onclick: (ev) => B.action(ev.currentTarget, 'POST', '/api/devices/health/read', { device_key: dev.key }, 'SMART read')
          .then(refresh) }, [icon('heart-pulse', 'me-1'), 'Read SMART']));
    }
    body.appendChild(el('div', { class: 'd-flex flex-wrap gap-1 mt-2' }, buttons));
    card.appendChild(body);
    return card;
  }

  function emptyCard(idx) {
    const card = el('div', { class: 'card tile bay-card bay-empty border-secondary' });
    card.appendChild(bayHeader(null, idx));
    card.appendChild(el('div', { class: 'card-body text-center text-secondary d-flex flex-column justify-content-center' }, [
      icon('inbox', 'fs-2'), el('div', { class: 'small', text: 'Empty' }),
    ]));
    return card;
  }

  function renderDock(devices) {
    const dock = clear(document.getElementById('dock'));
    const n = Math.max(BAYS, devices.length);
    for (let i = 0; i < n; i++) {
      const dev = devices[i];
      let card;
      if (!dev) card = emptyCard(i);
      else if (dev.kind === 'drive' && dev.drive) card = driveCard(dev, i);
      else card = otherCard(dev, i);
      dock.appendChild(el('div', { class: 'col-12 col-sm-6 col-xl-3' }, [card]));
    }
  }

  // ── Other panels ────────────────────────────────────────────────────────
  function renderHealth(h) {
    const banner = document.getElementById('health-banner');
    if (!h) { show(banner, false); return; }
    banner.classList.remove('alert-success', 'alert-danger');
    banner.classList.add(h.ok ? 'alert-success' : 'alert-danger');
    document.getElementById('health-icon').className = `bi ${h.ok ? 'bi-heart-pulse-fill' : 'bi-exclamation-triangle-fill'}`;
    setText('health-text', h.ok ? h.message : `Attention: ${h.message}`);
    show(banner, true);
  }

  function renderHold(hold) {
    const banner = document.getElementById('hold-banner');
    const on = !!(hold && hold.on);
    show(banner, on);
    if (!on) return;
    setText('hold-reason', hold.reason || 'no reason given');
    setText('hold-since', hold.since ? `${B.fmtDate(hold.since)} (${B.fmtAgo(hold.since)})` : 'unknown');
    show(document.getElementById('hold-unpatched'), !hold.script_patched);
  }

  function logBox(lines, cls) {
    const box = el('div', { class: `log-box ${cls || ''}` });
    if (!lines || !lines.length) box.appendChild(el('span', { class: 'text-secondary', text: 'no log lines yet' }));
    (lines || []).forEach((ln) => {
      box.appendChild(el('div', { class: `log-line lvl-${ln.level}` }, [
        el('span', { class: 'log-ts', text: B.fmtDate(ln.ts, true) }), ln.message,
      ]));
    });
    return box;
  }

  function renderCurrentJob(job, queued) {
    const box = clear(document.getElementById('current-job'));
    setText('queued-count', queued && queued.length ? `${queued.length} queued` : '');
    if (!job) {
      box.appendChild(el('div', { class: 'text-secondary d-flex align-items-center gap-2' }, [icon('cup-hot'), 'Idle — no job running.']));
      if (queued && queued.length) {
        const ul = el('ul', { class: 'small mt-2 mb-0' });
        queued.forEach((q) => ul.appendChild(el('li', {}, [
          el('a', { href: `/jobs/${q.id}`, text: `#${q.id} ${q.kind}` }), q.drive_name ? ` — ${q.drive_name}` : '',
        ])));
        box.appendChild(ul);
      }
      return;
    }
    box.appendChild(el('div', { class: 'd-flex flex-wrap align-items-center gap-2 mb-2' }, [
      el('a', { class: 'fw-semibold', href: `/jobs/${job.id}`, text: `#${job.id} ${job.kind}` }),
      job.drive_name ? el('span', { class: 'badge bg-dark border border-secondary', text: job.drive_name }) : null,
      job.night ? el('span', { class: 'small text-secondary', text: job.night }) : null,
      B.statusBadge(job.status),
      el('span', { class: 'small text-secondary ms-auto', text: `running ${B.fmtDuration(job.duration_s)}` }),
    ]));
    const pct = Number(job.progress || 0);
    box.appendChild(el('div', { class: 'progress mb-2', role: 'progressbar', 'aria-valuenow': pct, 'aria-valuemin': 0, 'aria-valuemax': 100 }, [
      el('div', { class: 'progress-bar progress-bar-striped progress-bar-animated', style: { width: `${pct}%` }, text: `${pct}%` }),
    ]));
    box.appendChild(logBox(job.log, 'short'));
    box.appendChild(el('div', { class: 'd-flex gap-2 mt-2' }, [
      el('a', { class: 'btn btn-sm btn-outline-secondary', href: `/jobs/${job.id}` }, [icon('terminal', 'me-1'), 'Full log']),
      el('button', { class: 'btn btn-sm btn-outline-danger', disabled: job.cancel_requested,
        onclick: (ev) => B.action(ev.currentTarget, 'POST', `/api/jobs/${job.id}/cancel`, {}, 'Cancel requested').then(refresh) },
      [icon('x-octagon', 'me-1'), job.cancel_requested ? 'Cancelling…' : 'Cancel']),
    ]));
  }

  function renderRefresh(sn) {
    const box = clear(document.getElementById('last-refresh'));
    if (!sn) {
      box.appendChild(el('div', { class: 'text-secondary small', text: 'No night folders found yet.' }));
      return;
    }
    box.appendChild(el('div', { class: 'd-flex align-items-center gap-2 mb-2' }, [
      el('a', { class: 'fs-5 fw-semibold text-decoration-none', href: `/nights/${sn.night}`, text: sn.night }),
      B.statusBadge(sn.log_status),
    ]));
    box.appendChild(kv('Valid', el('span', { class: sn.valid ? 'text-success' : 'text-danger fw-semibold', text: sn.valid ? 'yes' : 'NO' })));
    box.appendChild(kv('Size', B.fmtBytes(sn.size_bytes)));
    box.appendChild(kv('Databases', `${(sn.databases || []).length}`));
    box.appendChild(kv('Checked', sn.checked_at ? B.fmtAgo(sn.checked_at) : 'never'));
    if (sn.problems && sn.problems.length) {
      const ul = el('ul', { class: 'small text-danger mt-2 mb-0 ps-3' });
      sn.problems.slice(0, 5).forEach((p) => ul.appendChild(el('li', { text: p })));
      box.appendChild(ul);
    }
  }

  function renderVerify(v) {
    const box = clear(document.getElementById('last-verify'));
    if (!v) {
      box.appendChild(el('div', { class: 'text-secondary small', text: 'No verify restore has run yet.' }));
    } else {
      box.appendChild(el('div', { class: 'd-flex align-items-center gap-2 mb-2' }, [
        el('a', { class: 'fw-semibold', href: `/jobs/${v.job.id}`, text: `#${v.job.id}` }),
        B.statusBadge(v.job.status),
      ]));
      box.appendChild(kv('Night', v.night || '—'));
      box.appendChild(kv('Drive', v.job.drive_name || '—'));
      box.appendChild(kv('Databases OK', v.databases ? `${v.ok} / ${v.databases}` : '—'));
      box.appendChild(kv('Finished', v.job.finished_at ? B.fmtAgo(v.job.finished_at) : '—'));
      if (v.job.summary) box.appendChild(el('div', { class: 'small text-secondary mt-2', text: v.job.summary }));
    }
    box.appendChild(el('a', { class: 'btn btn-sm btn-outline-success mt-2', href: '/verify' }, [icon('clock-history', 'me-1'), 'History']));
  }

  function renderSyncs(drives) {
    const tb = clear(document.getElementById('last-syncs'));
    if (!drives || !drives.length) {
      tb.appendChild(el('tr', {}, [el('td', { colspan: 4, class: 'text-secondary small', text: 'No drives initialized yet.' })]));
      return;
    }
    drives.forEach((d) => {
      tb.appendChild(el('tr', {}, [
        el('td', {}, [el('a', { href: `/drives/${d.id}`, text: d.name })]),
        el('td', { class: 'small' }, d.present
          ? [el('span', { class: 'text-success' }, [icon('hdd-rack', 'me-1'), 'dock'])]
          : [el('span', { class: 'text-secondary', title: d.last_seen ? `last seen ${B.fmtDate(d.last_seen)}` : '' }, [icon('geo-alt', 'me-1'), 'offsite'])]),
        el('td', { class: 'small tabular', title: d.last_sync_at ? B.fmtDate(d.last_sync_at, true) : '', text: d.last_sync_at ? B.fmtAgo(d.last_sync_at) : 'never' }),
        el('td', {}, [d.last_sync_status ? B.statusBadge(d.last_sync_status) : el('span', { class: 'text-secondary', text: '—' })]),
      ]));
    });
  }

  function renderNextRuns(runs) {
    const ul = clear(document.getElementById('next-runs'));
    const keys = Object.keys(runs || {});
    if (!keys.length) {
      ul.appendChild(el('li', { class: 'text-secondary', text: 'Scheduler not running.' }));
      return;
    }
    keys.forEach((k) => {
      const iso = runs[k];
      ul.appendChild(el('li', { class: 'd-flex justify-content-between gap-2 py-1 border-bottom border-secondary-subtle' }, [
        el('span', { text: RUN_LABELS[k] || k }),
        el('span', { class: 'text-end tabular', title: iso ? B.fmtDate(iso, true) : '' , text: iso ? `${B.fmtDate(iso)} (${B.fmtAgo(iso)})` : 'off' }),
      ]));
    });
  }

  function renderEvents(events) {
    const box = clear(document.getElementById('events'));
    if (!events || !events.length) {
      box.appendChild(el('div', { class: 'text-secondary small', text: 'No events yet.' }));
      return;
    }
    const cls = { ERROR: 'text-danger', WARNING: 'text-warning', INFO: 'text-info' };
    events.forEach((e) => {
      box.appendChild(el('div', { class: 'ev' }, [
        el('div', { class: 'd-flex gap-2' }, [
          el('span', { class: 'text-secondary tabular', title: B.fmtDate(e.ts, true), text: B.fmtAgo(e.ts) }),
          el('span', { class: `fw-semibold ${cls[e.level] || ''}`, text: e.code || e.level }),
        ]),
        // The stored line starts with the code shown just above; don't repeat it.
        el('div', { class: 'text-break', text: (e.message || '').startsWith(`${e.code} `)
          ? e.message.slice(e.code.length + 1) : (e.message || '') }),
      ]));
    });
  }

  async function adoptDevice(btn, dev) {
    const suggested = (dev.marker_name || '').slice(0, 12);
    const name = (window.prompt(`Adopt ${dev.dev_path} (${[dev.model, dev.serial].filter(Boolean).join(' · ')}) `
      + 'as a 321Backup drive of this installation?\n\nFrom then on it is synced, checked and its oldest nights '
      + 'are pruned like the other drives. Name for it:', suggested) || '').trim();
    if (!name) return;
    const confirm = (window.prompt(`Type ${name} again to confirm adopting ${dev.dev_path}:`) || '').trim();
    if (!confirm) return;
    const res = await B.action(btn, 'POST', '/api/devices/adopt', { device_key: dev.key, name, confirm },
      `${name} adopted`);
    if (res) refresh();
  }

  async function acceptDevice(btn, dev) {
    const confirm = (window.prompt(`${dev.dev_path} (${[dev.model, dev.serial].filter(Boolean).join(' · ')}) `
      + `carries the marker of ${dev.drive_name}, but it is not the disk recorded for ${dev.drive_name}.\n\n`
      + `Only confirm if it really is ${dev.drive_name} (for example restored onto a new SSD). `
      + `Its nights are then re-checked. Type ${dev.drive_name} to confirm:`) || '').trim();
    if (!confirm) return;
    const res = await B.action(btn, 'POST', '/api/devices/accept', { device_key: dev.key, confirm },
      `${dev.drive_name} confirmed`);
    if (res) refresh();
  }

  function renderAlerts(alerts) {
    const box = document.getElementById('global-alerts');
    if (!box) return;
    clear(box);
    (alerts || []).forEach((a) => {
      box.appendChild(el('div', { class: `alert alert-${a.level === 'danger' ? 'danger' : 'warning'} py-2 mb-2 d-flex gap-2 align-items-start small` }, [
        icon(a.level === 'danger' ? 'exclamation-octagon-fill' : 'exclamation-triangle-fill', 'flex-shrink-0 mt-1'),
        el('div', { class: 'text-break' }, [a.message || '',
          a.link ? ' ' : null, a.link ? el('a', { class: 'alert-link', href: a.link, text: 'Details' }) : null]),
      ]));
    });
  }

  function renderErrors(errors) {
    const box = document.getElementById('status-errors');
    const entries = Object.entries(errors || {});
    clear(box);
    entries.forEach(([k, v]) => box.appendChild(el('div', {}, [el('strong', { text: `${k}: ` }), v])));
    show(box, entries.length > 0);
  }

  // ── Identify banner / "Which drive do I take?" ──────────────────────────
  // take: the drive the card told the person to take, and the card's status line, so
  // render() can keep the text true when the blink ends or the drive is no longer ready.
  let take = null;

  function blinkText(i) {
    return `Its light blinks slowly for ${i.seconds} s: about ${(i.on_ms / 1000).toFixed(1)} s on, `
      + `${(i.off_ms / 1000).toFixed(1)} s off (a drive that is copying flickers fast instead). `
      + 'Take that SSD; nothing needs to be ejected.';
  }

  function setTakeStatus(text, warn) {
    if (!take) return;
    take.status.textContent = text;
    take.status.className = warn ? 'small text-warning mb-2' : 'small text-secondary mb-2';
  }

  async function blinkTake(btn) {
    if (!take) return;
    setTakeStatus('Starting the blink…');
    try {
      const res = btn
        ? await B.action(btn, 'POST', '/api/identify', { drive_id: take.id }, `${take.name} is blinking`)
        : await B.api('POST', '/api/identify', { drive_id: take.id });
      if (res && res.identify) {
        take.blinked = true;
        setTakeStatus(blinkText(res.identify));
      } else {
        setTakeStatus('Not blinking. Press Blink again to find it.', true);
      }
    } catch (e) {
      setTakeStatus(`Could not blink it: ${e.message}`, true);
    }
    refresh();
  }

  // Called on every status refresh while the take card shows a drive.
  function updateTake(st) {
    if (!take || !take.blinked) return;
    const dev = (st.devices || []).find((d) => d.drive && d.drive.id === take.id);
    if (!dev) {
      setTakeStatus(`${take.name} is no longer in the dock. Press "Which drive do I take?" again `
        + 'if you were not the one who took it.', true);
      take.blinked = false;
      return;
    }
    if (dev.drive.busy || dev.busy || dev.mounted) {
      setTakeStatus(`${take.name} is busy now (a job started on it) — do not take it yet. `
        + 'Press "Which drive do I take?" again.', true);
      take.blinked = false;
      return;
    }
    const idf = st.identify;
    if (!idf || idf.drive_id !== take.id) {
      setTakeStatus(`${take.name} (bay ${take.bay || '?'}) is not blinking any more. Press Blink again to find it.`);
      take.blinked = false;
    }
  }

  async function whichDrive(btn) {
    const box = clear(document.getElementById('take-result'));
    take = null;
    show(box, true);
    box.appendChild(el('div', { class: 'text-secondary small', text: 'Checking the drives…' }));
    btn.disabled = true;
    let r;
    try {
      r = await B.api('GET', '/api/take-suggestion');
    } catch (e) {
      clear(box).appendChild(el('div', { class: 'text-danger', text: e.message }));
      return;
    } finally {
      btn.disabled = false;
    }
    clear(box);
    if (r.drive) {
      const d = r.drive;
      const waitFirst = !!r.wait_for;
      if (waitFirst) {
        box.appendChild(el('div', { class: 'fs-5 fw-semibold mb-2', text: r.reason }));
      }
      box.appendChild(el('div', { class: 'd-flex flex-wrap align-items-baseline gap-3 mb-2' }, [
        waitFirst ? el('div', { class: 'text-secondary', text: 'If you cannot wait:' }) : null,
        el('div', { class: `${waitFirst ? 'fs-3' : 'display-6'} fw-bold text-warning`, text: d.name }),
        el('div', { class: 'fs-4', text: d.bay ? `Bay ${d.bay}` : (d.dev_path || '') }),
        el('div', { class: 'text-secondary', text: d.newest_night ? `newest night ${d.newest_night}` : '' }),
      ]));
      if (!waitFirst) box.appendChild(el('div', { class: 'mb-2', text: r.reason }));
      (r.warnings || []).forEach((w) => box.appendChild(el('div', { class: 'alert alert-warning py-2 small mb-2' }, [
        icon('exclamation-triangle-fill', 'me-1'), w])));
      const status = el('div', { class: 'small text-secondary mb-2' });
      box.appendChild(status);
      take = { id: d.id, name: d.name, bay: d.bay, status, blinked: false };
      box.appendChild(el('div', { class: 'd-flex flex-wrap gap-2' }, [
        el('button', { class: 'btn btn-info', onclick: (ev) => B.stopIdentify(ev.currentTarget).then(refresh) },
          [icon('stop-circle', 'me-1'), 'Stop blinking']),
        el('button', { class: 'btn btn-outline-light', onclick: (ev) => blinkTake(ev.currentTarget) },
          [icon('lightbulb', 'me-1'), waitFirst ? `Blink ${d.name} anyway` : 'Blink again']),
      ]));
      if (waitFirst) {
        setTakeStatus(`Not blinking: ${r.wait_for.name} is the better drive to take once it is free.`);
      } else {
        await blinkTake(null);
      }
    } else {
      box.appendChild(el('div', { class: 'fs-5 fw-semibold mb-2', text: r.reason }));
    }
    if (r.others && r.others.length) {
      const ul = el('ul', { class: 'small mb-0 mt-2 ps-3' });
      r.others.forEach((o) => ul.appendChild(el('li', { class: o.ok ? 'text-secondary' : '', text: o.reason })));
      box.appendChild(el('div', { class: 'small text-secondary mt-2', text: r.drive ? 'The other drives:' : 'Why:' }));
      box.appendChild(ul);
    }
    refresh();
  }

  function render(st) {
    if (!st) return;
    B.renderIdentifyBanner(st.identify, st.identify_error);
    updateTake(st);
    renderHealth(st.health);
    renderAlerts(st.alerts);
    renderHold(st.hold);
    renderErrors(st.errors);
    renderDock(st.devices || []);
    renderCurrentJob(st.current_job, st.queued_jobs);
    renderRefresh(st.latest_source);
    renderVerify(st.last_verify);
    renderSyncs(st.drives);
    renderNextRuns(st.next_runs);
    renderEvents(st.events);
    setText('updated-at', new Date().toLocaleTimeString());
  }

  async function refresh() {
    try {
      render(await B.api('GET', '/api/status'));
    } catch (e) {
      renderErrors({ status: e.message });
    }
  }

  // ── Initialize modal ────────────────────────────────────────────────────
  const nameRe = /^[A-Za-z0-9_-]{1,12}$/;
  const nameIn = document.getElementById('init-name');
  const confIn = document.getElementById('init-confirm');
  const goBtn = document.getElementById('btn-init-go');

  const devConfIn = document.getElementById('init-confirm-device');

  function deviceIdent(dev) {
    return (dev && (dev.serial || dev.dev_path || dev.key)) || '';
  }

  function needsDeviceConfirm(dev) {
    return !!dev && dev.kind !== 'blank';
  }

  function validateInit() {
    const n = nameIn.value.trim();
    const okName = nameRe.test(n);
    nameIn.classList.toggle('is-invalid', n !== '' && !okName);
    const okDev = !needsDeviceConfirm(initDevice) || devConfIn.value.trim() === deviceIdent(initDevice);
    goBtn.disabled = !(okName && confIn.value.trim() === n && okDev);
  }

  function openInit(dev) {
    initDevice = dev;
    setText('init-dev', dev.dev_path || dev.key);
    setText('init-devmeta', ` ${[dev.model, dev.serial, B.fmtBytes(dev.size_bytes)].filter(Boolean).join(' · ')}`);
    const foreign = dev.kind !== 'blank';
    show(document.getElementById('init-foreign-warning'), foreign);
    show(document.getElementById('init-blank-note'), !foreign);
    setText('init-fsinfo', [dev.fs_type, dev.fs_label].filter(Boolean).join(' ') || 'partitions');
    show(document.getElementById('init-device-confirm-group'), foreign);
    setText('init-device-ident-kind', dev.serial ? 'serial number' : 'device path');
    setText('init-device-ident', deviceIdent(dev));
    devConfIn.value = '';
    nameIn.value = '';
    confIn.value = '';
    document.getElementById('init-notes').value = '';
    validateInit();
    initModal.show();
  }

  if (initModalEl) {
    nameIn.addEventListener('input', validateInit);
    confIn.addEventListener('input', validateInit);
    devConfIn.addEventListener('input', validateInit);
    initModalEl.addEventListener('shown.bs.modal', () => nameIn.focus());
    document.getElementById('init-form').addEventListener('submit', async (ev) => {
      ev.preventDefault();
      if (!initDevice) return;
      const res = await B.action(goBtn, 'POST', '/api/devices/initialize', {
        device_key: initDevice.key,
        name: nameIn.value.trim(),
        confirm: confIn.value.trim(),
        notes: document.getElementById('init-notes').value,
        force: needsDeviceConfirm(initDevice),
        confirm_device: needsDeviceConfirm(initDevice) ? devConfIn.value.trim() : '',
      }, `Initializing ${nameIn.value.trim()}`);
      if (res) {
        initModal.hide();
        refresh();
      } else {
        validateInit();
      }
    });
  }

  document.getElementById('btn-hold-release')?.addEventListener('click', async (ev) => {
    const btn = ev.currentTarget;
    btn.disabled = true;
    await B.setHold(false);
    btn.disabled = false;
    refresh();
  });
  document.getElementById('btn-refresh')?.addEventListener('click', refresh);
  document.getElementById('btn-take')?.addEventListener('click', (ev) => whichDrive(ev.currentTarget));
  document.getElementById('btn-identify-stop')?.addEventListener('click',
    (ev) => B.stopIdentify(ev.currentTarget).then(refresh));
  B.bindDriveButtons(document.getElementById('dock'), refresh);

  let initial = null;
  try { initial = JSON.parse(document.getElementById('initial-status')?.textContent || 'null'); } catch (_e) { initial = null; }
  if (initial) render(initial); else refresh();
  B.poll(refresh, 5000);
})();
