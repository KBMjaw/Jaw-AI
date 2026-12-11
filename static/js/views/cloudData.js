/** Cloud Data — every table stored in AWS, one at a time, row by row. */

import { cloudService } from '../services/cloudService.js';
import { icon } from '../ui/icons.js';
import { $ } from '../ui/components.js';
import { setHTML } from '../ui/widgets.js';
import { esc, toISODate } from '../core/format.js';
import { local } from '../core/storage.js';

const PAGE = 100;
const showTs = (t) => String(t || '').replace('T', ' ').slice(0, 19);
const pct = (v) => (v == null || v === '' ? '—' : `${Number(v).toFixed(1)}%`);
const yes = (v) => (v ? 'Yes' : 'No');
const AI = { 'jaw filled': 'Full', 'jaw partially filled': 'Partial', 'jaw empty': 'Empty' };
const ai = (v) => AI[v] || v || '—';

/** Table per kind: [label, value getter, key that must exist for this layout]. */
const KINDS = [
  { id: 'live', label: 'Live status', ic: 'pulse' },
  {
    id: 'vfd_logs', label: 'VFD logs', ic: 'zap',
    cols: [['Hz', (r) => cloudService.rowHz(r)], ['AI state', (r) => ai(r.jaw_label)], ['Machine', (r) => r.machine_status]],
    needs: 'vfd_hz',
  },
  {
    id: 'alerts', label: 'Alerts', ic: 'bell',
    cols: [['Level', (r) => r.level], ['Alert', (r) => r.alert_id], ['Message', (r) => r.message], ['Resolved', (r) => yes(r.resolved)], ['Resolved at', (r) => r.resolved_at || '—']],
    needs: 'alert_id',
  },
  {
    id: 'shift_reports', label: 'Shift reports', ic: 'file',
    cols: [['Shift', (r) => r.shift_type], ['Start', (r) => r.shift_start], ['Runtime', (r) => r.total_runtime], ['Stuck', (r) => r.total_stuck], ['No feed', (r) => r.total_no_feed], ['Availability', (r) => pct(r.availability_pct)], ['Tonnage', (r) => r.tonnage_actual], ['Alerts', (r) => r.total_alerts]],
    needs: 'shift_type',
  },
  {
    id: 'oee_history', label: 'OEE history', ic: 'gauge',
    cols: [['Shift', (r) => r.shift], ['Availability', (r) => pct(r.availability_pct)], ['Run', (r) => r.timer_run], ['Stuck', (r) => r.timer_stuck], ['No feed', (r) => r.timer_no_feed], ['Tonnage', (r) => r.tonnage_actual]],
    needs: 'availability_pct',
  },
  {
    id: 'audit_log', label: 'Audit log', ic: 'shield',
    cols: [['User', (r) => r.username], ['Role', (r) => r.role], ['IP', (r) => r.ip], ['Action', (r) => r.action], ['Details', (r) => r.details], ['Change', (r) => (r.prev || r.next ? `${r.prev || '—'} → ${r.next || '—'}` : '')]],
    needs: 'action',
  },
  {
    id: 'jaw_states', label: 'AI states', ic: 'camera',
    cols: [['AI state', (r) => ai(r.jaw_label)], ['Confidence', (r) => (r.confidence != null ? `${Math.round(r.confidence * 100)}%` : '—')], ['Machine', (r) => r.machine_status], ['Target RPM', (r) => r.target_vfd_hz]],
    needs: 'jaw_label',
  },
];

let kind = 'live';
let site = '';
let day = '';
let rows = [];
let next = null;

/** Flatten nested objects one level: {vfd:{outputHz:37}} → {"vfd.outputHz": 37}. */
function flat(obj, prefix = '', out = {}) {
  Object.entries(obj || {}).forEach(([k, v]) => {
    const key = prefix ? `${prefix}.${k}` : k;
    if (v && typeof v === 'object' && !Array.isArray(v)) flat(v, key, out);
    else out[key] = Array.isArray(v) ? `[${v.length} items]` : v;
  });
  return out;
}

function columnsFor(def, list) {
  if (def.cols && (!list.length || list.some((r) => def.needs in r))) {
    return [['Time', (r) => showTs(r.timestamp)], ...def.cols];
  }
  // Rows in another layout (e.g. uploaded by the demo app): show every field.
  const keys = [];
  list.slice(0, 50).forEach((r) => Object.keys(flat(r)).forEach((k) => { if (!keys.includes(k) && !['id', 'src_id', 'timestamp'].includes(k)) keys.push(k); }));
  return [['Time', (r) => showTs(r.timestamp)], ...keys.slice(0, 12).map((k) => [k, (r) => flat(r)[k]])];
}

function cell(v) {
  if (v == null || v === '') return '<span class="subtle">—</span>';
  return esc(String(v));
}

function tableHTML(cols, list) {
  return `<div class="table-scroll"><table class="data-table">
    <thead><tr>${cols.map(([h]) => `<th>${esc(h)}</th>`).join('')}</tr></thead>
    <tbody>${list.map((r) => `<tr>${cols.map(([, get]) => `<td>${cell(get(r))}</td>`).join('')}</tr>`).join('')}</tbody>
  </table></div>`;
}

function kvHTML(obj) {
  const f = flat(obj);
  const keys = Object.keys(f).filter((k) => !k.startsWith('_'));
  if (!keys.length) return '<div class="subtle">No data.</div>';
  return keys.map((k) => `<div class="kv"><span>${esc(k)}</span><strong style="text-align:right;word-break:break-word">${cell(f[k])}</strong></div>`).join('');
}

function exportCsv(cols, list) {
  const q = (v) => `"${String(v ?? '').replace(/"/g, '""')}"`;
  const csv = [cols.map(([h]) => q(h)).join(','), ...list.map((r) => cols.map(([, g]) => q(g(r))).join(','))].join('\r\n');
  const a = document.createElement('a');
  a.href = URL.createObjectURL(new Blob([`﻿${csv}`], { type: 'text/csv;charset=utf-8' }));
  a.download = `${site}-${kind}${day ? `-${day}` : ''}.csv`;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 2000);
}

async function loadSites(root) {
  const sel = $('[data-site]', root);
  try {
    const sites = await cloudService.listSites();
    sites.sort((a, b) => String(b.last_seen).localeCompare(String(a.last_seen)));
    site = site || local.get('cloudSite') || cloudService.site || sites[0]?.site || '';
    if (site && !sites.some((s) => s.site === site)) sites.unshift({ site, online: false });
    sel.innerHTML = sites.map((s) => `<option value="${esc(s.site)}" ${s.site === site ? 'selected' : ''}>${esc(s.site)} · ${s.online ? 'online' : 'offline'}</option>`).join('')
      || '<option value="">No sites yet</option>';
  } catch (e) {
    sel.innerHTML = `<option value="">${esc(e.message)}</option>`;
  }
}

async function load(root, more = false) {
  const body = $('[data-body]', root);
  const def = KINDS.find((k) => k.id === kind);
  if (!site) { setHTML(body, '<div class="subtle">No site has uploaded data yet.</div>'); return; }
  body.classList.add('loading');
  try {
    if (kind === 'live') {
      const d = await cloudService.getLiveRaw(site);
      const docs = d.docs || {};
      setHTML(body, `
        <div class="subtle" style="margin-bottom:10px">Site ${d.online ? 'online' : 'offline'} · last seen ${d.last_seen ? esc(new Date(d.last_seen).toLocaleString()) : '—'}</div>
        <h3 class="eyebrow" style="margin:6px 0">Live status</h3>${kvHTML(d.live)}
        ${Object.entries(docs).map(([name, doc]) => `<h3 class="eyebrow" style="margin:18px 0 6px">${esc(name)} · ${esc(doc._received_at || '')}</h3>${kvHTML(doc)}`).join('')}`);
      $('[data-count]', root).textContent = '';
      $('[data-more]', root).hidden = true;
      $('[data-csv]', root).hidden = true;
      return;
    }
    const res = await cloudService.fetchRecords(site, kind, {
      since: day, order: day ? 'asc' : 'desc', limit: PAGE, next: more ? next : '',
    });
    let got = res.records || [];
    let done = false;
    if (day) {
      const end = toISODate(new Date(Date.parse(day) + 864e5));
      if (got.some((r) => String(r.timestamp) >= end)) done = true;
      got = got.filter((r) => String(r.timestamp) < end);
    }
    rows = more ? [...rows, ...got] : got;
    next = done ? null : res.next;
    const cols = columnsFor(def, rows);
    setHTML(body, rows.length ? tableHTML(cols, rows) : `<div class="subtle">No ${esc(def.label.toLowerCase())} ${day ? 'on this day' : 'yet'}.</div>`);
    $('[data-count]', root).textContent = `${rows.length} row${rows.length === 1 ? '' : 's'}${next ? '+' : ''} · ${day ? `from ${day}, oldest first` : 'newest first'}`;
    $('[data-more]', root).hidden = !next;
    const csv = $('[data-csv]', root);
    csv.hidden = !rows.length;
    csv.onclick = () => exportCsv(cols, rows);
  } catch (e) {
    setHTML(body, `<div class="banner soft-red">${icon('fault', { size: 16 })}<span>${esc(e.message)} · check internet</span></div>`);
  } finally {
    body.classList.remove('loading');
  }
}

export default {
  id: 'data',
  head: () => ({ title: 'Cloud Data', subtitle: 'Everything stored in AWS, table by table' }),

  async render(root) {
    root.innerHTML = `
      <div class="stack-y">
        <section class="card">
          <div class="audit-filters">
            <label><span>Site</span><select class="select" data-site><option>Loading…</option></select></label>
            <label><span>Day (empty = latest)</span><input type="date" data-day value="${day}" max="${toISODate(new Date())}"></label>
          </div>
          <div class="tabs" data-kinds style="margin-top:12px">
            ${KINDS.map((k) => `<button type="button" class="tab ${k.id === kind ? 'on' : ''}" data-k="${k.id}">${icon(k.ic, { size: 15 })}${k.label}</button>`).join('')}
          </div>
        </section>
        <section class="card">
          <div class="audit-bar" style="margin-bottom:10px">
            <span class="subtle" data-count></span>
            <span style="display:flex;gap:8px">
              <button class="btn btn-ghost btn-sm" data-refresh>${icon('refresh', { size: 15 })}Refresh</button>
              <button class="btn btn-primary btn-sm" data-csv hidden>${icon('download', { size: 15 })}CSV</button>
            </span>
          </div>
          <div data-body><div class="subtle">Loading…</div></div>
          <button class="btn btn-ghost btn-block" data-more hidden style="margin-top:12px">Load more</button>
        </section>
      </div>`;

    $('[data-kinds]', root).addEventListener('click', (e) => {
      const b = e.target.closest('[data-k]');
      if (!b) return;
      kind = b.dataset.k;
      root.querySelectorAll('[data-k]').forEach((x) => x.classList.toggle('on', x === b));
      load(root);
    });
    $('[data-site]', root).addEventListener('change', (e) => { site = e.target.value; load(root); });
    $('[data-day]', root).addEventListener('change', (e) => { day = e.target.value; load(root); });
    $('[data-refresh]', root).addEventListener('click', () => load(root));
    $('[data-more]', root).addEventListener('click', () => load(root, true));

    await loadSites(root);
    load(root);
  },
};
