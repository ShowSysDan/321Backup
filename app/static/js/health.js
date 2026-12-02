/**
 * Drive page: "Health (SMART)" card. Reads GET /api/drives/<id>/health and draws the
 * verdict, the key numbers, the life forecast and small history charts (inline SVG, no
 * libraries). "Read SMART now" / "Run short self-test" call the POST endpoints.
 * A value the drive does not report is shown as "not reported".
 */
(() => {
  'use strict';
  const B = window.B321;
  const { el, icon } = B;
  const card = document.getElementById('health-card');
  if (!card) return;
  const driveId = card.dataset.driveId;
  const body = document.getElementById('health-body');
  const NR = 'not reported';
  const SVG = 'http://www.w3.org/2000/svg';

  const num = (v) => (v === null || v === undefined ? null : Number(v));
  const fmtInt = (v) => (num(v) === null ? NR : Number(v).toLocaleString());

  function fmtBytesDec(b) {
    const v = num(b);
    if (v === null) return NR;
    if (v >= 1e12) return `${(v / 1e12).toFixed(2)} TB`;
    if (v >= 1e9) return `${(v / 1e9).toFixed(1)} GB`;
    return `${(v / 1e6).toFixed(0)} MB`;
  }

  function fmtHours(h) {
    const v = num(h);
    if (v === null) return NR;
    if (v < 48) return `${v} h`;
    const days = v / 24;
    if (days < 365) return `${v.toLocaleString()} h (${Math.round(days)} days)`;
    return `${v.toLocaleString()} h (${(days / 365).toFixed(1)} years)`;
  }

  function kv(label, value, warn) {
    return el('div', { class: 'col-6 col-md-4 col-xl-3' }, [
      el('div', { class: 'small-label', text: label }),
      el('div', { class: `tabular ${value === NR ? 'text-secondary' : ''} ${warn ? 'text-warning fw-semibold' : ''}`.trim(),
        text: value }),
    ]);
  }

  // ── Sparkline (inline SVG) ──────────────────────────────────────────────
  function sparkline(points, key, label, fmt, color) {
    const pts = points.filter((p) => num(p[key]) !== null).map((p) => ({ t: B.parseUtc(p.t), v: Number(p[key]) }));
    const wrap = el('div', { class: 'col-md-4' }, [el('div', { class: 'small-label mb-1', text: label })]);
    if (pts.length < 2 || pts[pts.length - 1].t - pts[0].t < 3600 * 1000) {
      wrap.appendChild(el('div', { class: 'small text-secondary',
        text: pts.length ? `${fmt(pts[pts.length - 1].v)} — the chart starts once readings span more than an hour` : NR }));
      return wrap;
    }
    const W = 260; const H = 56; const P = 3;
    const t0 = pts[0].t.getTime(); const t1 = pts[pts.length - 1].t.getTime();
    let lo = Math.min(...pts.map((p) => p.v)); let hi = Math.max(...pts.map((p) => p.v));
    if (hi === lo) { hi += 1; lo -= lo > 0 ? 1 : 0; }
    const x = (t) => P + ((t.getTime() - t0) / Math.max(1, t1 - t0)) * (W - 2 * P);
    const y = (v) => H - P - ((v - lo) / (hi - lo)) * (H - 2 * P);
    const d = pts.map((p, i) => `${i ? 'L' : 'M'}${x(p.t).toFixed(1)},${y(p.v).toFixed(1)}`).join(' ');
    const svg = document.createElementNS(SVG, 'svg');
    svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
    svg.setAttribute('class', 'spark w-100');
    svg.setAttribute('role', 'img');
    const last = pts[pts.length - 1];
    svg.setAttribute('aria-label', `${label}: ${fmt(pts[0].v)} to ${fmt(last.v)}`);
    const area = document.createElementNS(SVG, 'path');
    area.setAttribute('d', `${d} L${x(last.t).toFixed(1)},${H - P} L${P},${H - P} Z`);
    area.setAttribute('fill', color);
    area.setAttribute('fill-opacity', '0.12');
    const line = document.createElementNS(SVG, 'path');
    line.setAttribute('d', d);
    line.setAttribute('fill', 'none');
    line.setAttribute('stroke', color);
    line.setAttribute('stroke-width', '1.6');
    line.setAttribute('vector-effect', 'non-scaling-stroke');
    const dot = document.createElementNS(SVG, 'circle');
    dot.setAttribute('cx', x(last.t).toFixed(1));
    dot.setAttribute('cy', y(last.v).toFixed(1));
    dot.setAttribute('r', '2.5');
    dot.setAttribute('fill', color);
    const title = document.createElementNS(SVG, 'title');
    title.textContent = `${label}: ${fmt(pts[0].v)} (${B.fmtDate(pts[0].t.toISOString())}) → ${fmt(last.v)} (${B.fmtDate(last.t.toISOString())})`;
    svg.append(title, area, line, dot);
    wrap.appendChild(svg);
    wrap.appendChild(el('div', { class: 'd-flex justify-content-between cap-legend' }, [
      el('span', { text: B.fmtDate(pts[0].t.toISOString()).split(/[ ,]/)[0] }),
      el('span', { class: 'text-secondary', text: `${fmt(lo)} – ${fmt(hi)}` }),
      el('span', { text: fmt(last.v) }),
    ]));
    return wrap;
  }

  // ── Card ────────────────────────────────────────────────────────────────
  function problemList(problems) {
    const shown = (problems || []).filter((p) => p.level !== 'info');
    const notes = (problems || []).filter((p) => p.level === 'info');
    const out = [];
    for (const p of shown) {
      out.push(el('div', { class: `alert ${p.level === 'error' ? 'alert-danger' : 'alert-warning'} py-2 mb-2` }, [
        icon(p.level === 'error' ? 'exclamation-octagon-fill' : 'exclamation-triangle-fill', 'me-1'), p.message, '.',
      ]));
    }
    for (const p of notes) out.push(el('div', { class: 'text-secondary mb-1' }, [icon('info-circle', 'me-1'), `${p.message}.`]));
    return out;
  }

  function selftestText(st) {
    if (!st) return NR;
    if (st.in_progress) return `running${st.remaining_pct !== null && st.remaining_pct !== undefined ? `, ${st.remaining_pct}% left` : ''}`;
    if (!st.last) return 'none logged';
    const at = st.last.hours !== null && st.last.hours !== undefined ? ` at ${st.last.hours} h` : '';
    return `${st.last.type || 'test'}: ${st.last.status || '?'}${at}`;
  }

  function attributesTable(attrs) {
    if (!attrs || !attrs.length) return null;
    const rows = attrs.map((a) => el('tr', { class: a.when_failed ? 'table-danger' : '' }, [
      el('td', { class: 'tabular', text: a.id }), el('td', { class: 'text-break', text: a.name }),
      el('td', { class: 'tabular', text: a.value ?? '' }), el('td', { class: 'tabular', text: a.worst ?? '' }),
      el('td', { class: 'tabular', text: a.thresh ?? '' }), el('td', { class: 'tabular text-break', text: a.raw ?? '' }),
      el('td', { text: a.when_failed || '' }),
    ]));
    return el('details', { class: 'mt-3' }, [
      el('summary', { class: 'text-secondary', text: `All SMART attributes (${attrs.length})` }),
      el('div', { class: 'table-responsive mt-2' }, [el('table', { class: 'table table-sm mb-0' }, [
        el('thead', {}, [el('tr', {}, ['ID', 'Attribute', 'Value', 'Worst', 'Threshold', 'Raw', 'Failed'].map((h) => el('th', { text: h })))]),
        el('tbody', {}, rows),
      ])]),
    ]);
  }

  function render(h) {
    B.clear(body);
    const verdict = document.getElementById('health-verdict');
    B.clear(verdict);
    const badge = B.smartBadge(h.summary, false);
    if (badge) verdict.appendChild(badge);
    document.getElementById('health-checked').textContent =
      h.summary && h.summary.checked_at ? `read ${B.fmtAgo(h.summary.checked_at)}` : '';
    if (!h.enabled) {
      body.appendChild(el('div', { class: 'text-secondary mb-2' }, [icon('pause-circle', 'me-1'),
        'Automatic SMART monitoring is off (Settings → Drive health). "Read SMART now" still works.']));
    }
    if (h.summary && h.summary.error) {
      body.appendChild(el('div', { class: 'alert alert-secondary py-2 mb-2' }, [icon('plug', 'me-1'),
        `The last reading failed (${B.fmtAgo(h.summary.error_at)}): ${h.summary.error}`]));
    }
    const s = h.latest;
    if (!s) {
      body.appendChild(el('div', { class: 'text-secondary', text: h.present
        ? 'No SMART reading yet. It is read when the drive is inserted, after each sync and once a day; or press "Read SMART now".'
        : 'No SMART reading yet. It is read the next time the drive is in the dock.' }));
      return;
    }
    if (s.verdict === 'fail' && s.passed === false) {
      body.appendChild(el('div', { class: 'alert alert-danger fw-semibold py-2 mb-2' }, [icon('x-octagon-fill', 'me-1'),
        'Replace this drive. Its own health check says it is failing; it is no longer offered by "Which drive do I take?".']));
    }
    body.append(...problemList(s.problems));
    if (s.verdict === 'ok') {
      body.appendChild(el('div', { class: 'text-success mb-2' }, [icon('check-circle-fill', 'me-1'), 'Healthy: nothing to report.']));
    } else if (s.verdict === 'unknown') {
      body.appendChild(el('div', { class: 'text-secondary mb-2' }, [icon('question-circle', 'me-1'),
        'The drive (or the dock\'s bridge) reports no SMART data.']));
    }

    const fc = h.forecast || {};
    const tbw = fc.tbw || {};
    const rated = num(fc.rated_tbw_bytes);
    const th = h.thresholds || {};
    const grid = el('div', { class: 'row g-3 mt-1' }, [
      kv('Power-on time', fmtHours(s.power_on_hours)),
      kv('Power cycles', fmtInt(s.power_cycles)),
      kv('Life used (wear)', num(s.wear_pct_used) === null ? NR : `${s.wear_pct_used} %`,
        num(s.wear_pct_used) !== null && s.wear_pct_used >= (th.wear_warn_pct || 80)),
      kv('Written', num(s.bytes_written) === null ? NR
        : `${fmtBytesDec(s.bytes_written)}${rated ? ` of ${fmtBytesDec(rated)} rated` : ''}`),
      kv('Temperature', num(s.temp_c) === null ? NR
        : `${s.temp_c} °C${num(s.temp_max_c) !== null ? ` (highest ${s.temp_max_c} °C)` : ''}`,
        num(s.temp_c) !== null && s.temp_c > (th.temp_warn_c || 60)),
      kv('Reallocated sectors', fmtInt(s.reallocated), num(s.reallocated) > 0),
      kv('Pending sectors', fmtInt(s.pending), num(s.pending) > 0),
      kv('Uncorrectable errors', fmtInt(s.uncorrectable), num(s.uncorrectable) > 0),
      kv('Link (CRC) errors', fmtInt(s.crc_errors)),
      kv('Unexpected power losses', fmtInt(s.unsafe_shutdowns)),
      kv('Last self-test', selftestText(s.selftest),
        s.selftest && s.selftest.last && s.selftest.last.passed === false),
      kv('Model / firmware', [s.model, s.firmware].filter(Boolean).join(' · ') || NR),
    ]);
    body.appendChild(grid);

    body.appendChild(el('div', { class: 'mt-3' }, [
      el('div', { class: 'small-label', text: 'Life forecast' }),
      el('div', { class: fc.enough_history ? '' : 'text-secondary', text: fc.text || '' }),
      tbw.per_day_bytes ? el('div', { class: 'text-secondary',
        text: `Writing about ${fmtBytesDec(tbw.per_day_bytes)} a day`
          + (tbw.date ? `; rated endurance reached around ${tbw.date}` : '')
          + (fc.wear && fc.wear.date ? `; 100 % wear around ${fc.wear.date}` : '') + '.' }) : null,
    ]));

    const pts = h.history || [];
    body.appendChild(el('div', { class: 'row g-3 mt-1' }, [
      sparkline(pts, 'wear', 'Life used (%)', (v) => `${Math.round(v)} %`, '#ffc107'),
      sparkline(pts, 'written', 'Written', fmtBytesDec, '#0dcaf0'),
      sparkline(pts, 'temp', 'Temperature (°C)', (v) => `${Math.round(v)} °C`, '#fd7e14'),
    ]));
    const at = attributesTable(s.attributes);
    if (at) body.appendChild(at);
    body.appendChild(el('div', { class: 'form-text text-secondary mt-3',
      text: `${h.count} reading(s) in the last two years. SMART is read when the drive is inserted, after each `
        + 'sync and once a day — never while a job is using the drive. Reading it only asks the SSD; nothing is written.' }));
  }

  async function load() {
    try {
      render(await B.api('GET', `/api/drives/${driveId}/health`));
    } catch (e) {
      B.clear(body).appendChild(el('div', { class: 'text-danger', text: `Cannot load health: ${e.message}` }));
    }
  }

  document.getElementById('btn-smart-read')?.addEventListener('click', async (ev) => {
    const res = await B.action(ev.currentTarget, 'POST', `/api/drives/${driveId}/health/read`, {}, 'SMART read');
    if (res) load();
  });
  document.getElementById('btn-smart-test')?.addEventListener('click', async (ev) => {
    if (!window.confirm(`Run a short self-test on ${card.dataset.driveName}?\n\nThe SSD tests itself for about 2 minutes. `
      + 'It changes no data and backups can continue. The result is read automatically afterwards.')) return;
    const res = await B.action(ev.currentTarget, 'POST', `/api/drives/${driveId}/health/selftest`, {}, 'Self-test started');
    if (res) setTimeout(load, 1500);
  });
  load();
})();
