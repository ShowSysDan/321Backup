/**
 * Night explorer: files + checksums of a night copy, and per-database TOC
 * (pg_restore -l) with a filterable schema tree and per-table CSV download.
 */
(() => {
  'use strict';
  const B = window.B321;
  const { el, icon, clear } = B;
  const select = document.getElementById('copy-select');
  if (!select) return;
  const night = select.dataset.night;
  const TYPE_ICONS = {
    TABLE: 'table', VIEW: 'eye', 'MATERIALIZED VIEW': 'layers', SEQUENCE: '123',
    FUNCTION: 'braces', TYPE: 'type',
  };
  let currentDb = null;
  let tocData = null;

  function query(params) {
    const q = new URLSearchParams({ night, ...params });
    if (select.value) q.set('drive_id', select.value);
    return q.toString();
  }

  function loading(node, text) {
    clear(node).appendChild(el('div', { class: 'loader-overlay' }, [
      el('span', { class: 'spinner-border spinner-border-sm me-2' }), text || 'Loading…']));
  }

  function errorBox(node, msg) {
    clear(node).appendChild(el('div', { class: 'alert alert-danger py-2 small mb-0' }, [icon('exclamation-triangle', 'me-1'), msg]));
  }

  // ── Files ───────────────────────────────────────────────────────────────
  async function loadFiles() {
    const box = document.getElementById('files');
    const dbList = clear(document.getElementById('db-list'));
    document.getElementById('toc').classList.add('d-none');
    loading(box, select.value ? 'Mounting the drive and reading the night folder…' : 'Reading the night folder…');
    let data;
    try {
      data = await B.api('GET', `/api/explore/files?${query({})}`);
    } catch (e) {
      errorBox(box, e.message);
      return;
    }
    clear(box);
    if (data.problems && data.problems.length) {
      const ul = el('ul', { class: 'mb-0 ps-3' });
      data.problems.forEach((p) => ul.appendChild(el('li', { text: p })));
      box.appendChild(el('div', { class: 'alert alert-warning py-2 small' }, [ul]));
    }
    const originText = { manifest: 'manifest.json', SHA256SUMS: 'SHA256SUMS', script: 'SHA256SUMS from the refresh script',
      app: 'computed by 321Backup', none: 'no checksums known' }[data.sums_origin] || data.sums_origin;
    box.appendChild(el('div', { class: 'small text-secondary mb-1' }, [`Checksums: ${originText}`,
      data.manifest && data.manifest.verified_at ? ` · verified ${B.fmtDate(data.manifest.verified_at)}` : '']));
    const tbody = el('tbody');
    (data.files || []).forEach((f) => {
      const sha = f.sha256 || '';
      tbody.appendChild(el('tr', {}, [
        el('td', { class: 'font-monospace small text-break', text: f.name }),
        el('td', { class: 'tabular small text-nowrap', text: B.fmtBytes(f.size) }),
        el('td', { class: 'text-nowrap' }, sha ? [
          el('span', { class: 'sha-short', title: sha, text: `${sha.slice(0, 12)}…` }),
          el('button', { class: 'btn btn-xs btn-outline-secondary ms-1', title: 'Copy full SHA-256',
            onclick: () => B.copyText(sha) }, [icon('clipboard')]),
        ] : [el('span', { class: 'text-secondary small', text: '—' })]),
      ]));
    });
    if (!tbody.children.length) {
      tbody.appendChild(el('tr', {}, [el('td', { colspan: 3, class: 'text-secondary small', text: 'No files.' })]));
    }
    box.appendChild(el('div', { class: 'table-responsive' }, [
      el('table', { class: 'table table-sm mb-0 align-middle' }, [
        el('thead', {}, [el('tr', {}, [el('th', { text: 'File' }), el('th', { text: 'Size' }), el('th', { text: 'SHA-256' })])]),
        tbody,
      ]),
    ]));

    (data.databases || []).forEach((db) => {
      dbList.appendChild(el('button', { class: 'btn btn-sm btn-outline-info db-btn', dataset: { db },
        onclick: () => loadToc(db) }, [icon('database', 'me-1'), db]));
    });
    if (!dbList.children.length) dbList.appendChild(el('span', { class: 'text-secondary small', text: 'No database dumps in this night.' }));
    if (currentDb && (data.databases || []).includes(currentDb)) loadToc(currentDb);
  }

  // ── TOC ─────────────────────────────────────────────────────────────────
  async function loadToc(db) {
    currentDb = db;
    document.querySelectorAll('.db-btn').forEach((b) => {
      b.classList.toggle('active', b.dataset.db === db);
    });
    const toc = document.getElementById('toc');
    toc.classList.remove('d-none');
    const tree = document.getElementById('toc-tree');
    clear(document.getElementById('toc-header'));
    clear(document.getElementById('toc-counts'));
    loading(tree, `Reading the table of contents of ${db}.dump (pg_restore -l)…`);
    try {
      tocData = await B.api('GET', `/api/explore/toc?${query({ db })}`);
    } catch (e) {
      tocData = null;
      errorBox(tree, e.message);
      return;
    }
    renderHeader(tocData);
    renderTree();
  }

  function renderHeader(t) {
    const h = t.header || {};
    const dl = clear(document.getElementById('toc-header'));
    const rows = [
      ['Database', h.dbname || t.db],
      ['Dumped from server', h.server_version],
      ['pg_dump version', h.pg_dump_version],
      ['Archive created', h.archive_created],
      ['Compression', h.compression],
      ['Dump size', B.fmtBytes(t.size_bytes)],
      ['TOC entries', h.toc_entries || t.entry_count],
    ];
    rows.forEach(([k, v]) => {
      dl.append(el('dt', { class: 'col-5 text-secondary fw-normal', text: k }),
        el('dd', { class: 'col-7 mb-1 text-break', text: v === undefined || v === null || v === '' ? '—' : v }));
    });
    const counts = clear(document.getElementById('toc-counts'));
    Object.entries(t.counts || {}).sort((a, b) => b[1] - a[1]).forEach(([type, n]) => {
      counts.appendChild(el('span', { class: 'badge bg-dark border border-secondary', text: `${type}: ${n}` }));
    });
  }

  function csvUrl(schema, table) {
    return `/api/explore/csv?${query({ db: currentDb, schema, table })}`;
  }

  function renderTree() {
    const tree = clear(document.getElementById('toc-tree'));
    if (!tocData) return;
    const f = (document.getElementById('toc-filter').value || '').trim().toLowerCase();
    let shown = 0;
    tocData.tree.forEach((s, idx) => {
      const schemaMatch = !f || s.schema.toLowerCase().includes(f);
      const groups = [];
      let n = 0;
      Object.entries(s.objects || {}).forEach(([type, objs]) => {
        const list = schemaMatch ? objs : objs.filter((o) => String(o.name).toLowerCase().includes(f));
        if (!list.length) return;
        n += list.length;
        groups.push([type, list]);
      });
      if (!schemaMatch && !n) return;
      shown++;
      const bodyId = `schema-${idx}`;
      const open = !!f || tocData.tree.length <= 3;
      const body = el('div', { class: `collapse ${open ? 'show' : ''} ps-3 pb-2`, id: bodyId });
      groups.forEach(([type, list]) => {
        body.appendChild(el('div', { class: 'small-label mt-2 mb-1', text: `${type} (${list.length})` }));
        list.forEach((o) => {
          const row = el('div', { class: 'obj-row d-flex align-items-center gap-2' }, [
            icon(TYPE_ICONS[type] || 'dot', 'text-secondary'),
            el('span', { class: 'obj-name font-monospace', text: o.name }),
            o.owner ? el('span', { class: 'text-secondary small d-none d-md-inline', text: o.owner }) : null,
          ]);
          if (type === 'TABLE') {
            if (o.has_data) {
              row.appendChild(el('a', { class: 'btn btn-xs btn-outline-success ms-auto', href: csvUrl(s.schema, o.name),
                title: `Download ${s.schema}.${o.name} as CSV`, rel: 'nofollow' }, [icon('filetype-csv', 'me-1'), 'CSV']));
            } else {
              row.appendChild(el('span', { class: 'ms-auto small text-secondary', text: 'no data' }));
            }
          }
          body.appendChild(row);
        });
      });
      const head = el('div', { class: 'schema-head d-flex align-items-center gap-2 py-1 border-bottom border-secondary-subtle',
        'data-bs-toggle': 'collapse', 'data-bs-target': `#${bodyId}`, role: 'button',
        'aria-expanded': open ? 'true' : 'false' }, [
        icon('folder2', 'text-warning'),
        el('span', { class: 'fw-semibold font-monospace', text: s.schema }),
        el('span', { class: 'badge bg-secondary ms-auto', text: String(n) }),
      ]);
      tree.append(head, body);
    });
    if (!shown) tree.appendChild(el('div', { class: 'text-secondary small', text: f ? 'Nothing matches the filter.' : 'The dump has no objects.' }));
  }

  let filterTimer = null;
  document.getElementById('toc-filter').addEventListener('input', () => {
    clearTimeout(filterTimer);
    filterTimer = setTimeout(renderTree, 150);
  });
  select.addEventListener('change', () => {
    const u = new URL(location.href);
    if (select.value) u.searchParams.set('drive', select.value); else u.searchParams.delete('drive');
    history.replaceState(null, '', u.toString());
    tocData = null;
    loadFiles();
  });

  if (!document.getElementById('no-copy')) loadFiles();
})();
