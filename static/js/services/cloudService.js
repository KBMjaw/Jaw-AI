/**
 * Cloud adapter — reads the crusher's data from AWS (API Gateway + Lambda +
 * DynamoDB), so the owner can watch the site from anywhere on mobile data.
 *
 * The site device (Raspberry Pi) uploads with sync_agent.py; this app only
 * READS, with the READ token the user enters at login. Nothing here can
 * change the VFD: control works only on the site WiFi.
 *
 * AWS routes used (see aws/README.md):
 *   GET /sites                               — sites with last_seen / online
 *   GET /live?site=                          — live snapshot + docs (today's analytics, config, camera)
 *   GET /records?site=&kind=&since=&order=&limit=  — history rows
 *
 * The last good data is kept on the phone, so the app still opens and shows
 * "last update …" when there is no signal.
 */

import { APP } from '../config.js';
import { local, session } from '../core/storage.js';

const TOKEN_KEY = 'cloudToken';
const CACHE_KEY = 'cloudCache';
const POLL_MS = (APP.cloud?.pollSec || 5) * 1000;
const ALERT_POLL_MS = 30000;

let handlers = {};
let pollTimer = null;
let alertTimer = null;
let site = null;
let lastLiveKey = '';
let docs = {};
let knownAlertIds = null;

const rpmToHz = (rpm) => parseFloat(((Number(rpm) || 0) * 50 / 1500).toFixed(1));
/** Device timestamps are plant-local without a zone: "2026-12-10 17:00:00". */
const toMs = (ts) => Date.parse(String(ts || '').replace(' ', 'T'));
const toISO = (ts) => { const ms = toMs(ts); return Number.isFinite(ms) ? new Date(ms).toISOString() : new Date().toISOString(); };
const hms = (s) => String(s || '0:0:0').split(':').reduce((acc, v) => acc * 60 + (Number(v) || 0), 0);
const pad = (n) => String(n).padStart(2, '0');
const localDay = (ms) => { const d = new Date(ms); return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`; };
/** Same text format the device stores: "YYYY-MM-DD HH:MM:SS" (plant-local time). */
const localStamp = (ms) => { const d = new Date(ms); return `${localDay(ms)} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`; };

export const cloudAuth = {
  get token() { return APP.cloud.readKey || session.get(TOKEN_KEY) || local.get(TOKEN_KEY, ''); },

  /** True when the hosted copy carries the key, so login does not ask for it. */
  get builtIn() { return !!APP.cloud.readKey; },

  /** Check the key against AWS, then keep it (on this device only if remember). */
  async verify(token, remember) {
    const t = String(token || '').trim();
    if (!t) throw new Error('Enter the cloud access key');
    let res;
    try {
      res = await fetch(`${APP.cloud.apiUrl}/sites`, { headers: { Authorization: `Bearer ${t}` }, cache: 'no-store' });
    } catch {
      throw new Error('No internet. Connect and try again.');
    }
    if (res.status === 401) throw new Error('Cloud access key is not correct');
    if (!res.ok) throw new Error(`Cloud error (${res.status}). Try again.`);
    session.set(TOKEN_KEY, t);
    if (remember) local.set(TOKEN_KEY, t); else local.remove(TOKEN_KEY);
  },

  /** Logout: forget the key and the cached business data. */
  clear() {
    session.remove(TOKEN_KEY);
    local.remove(TOKEN_KEY);
    local.remove(CACHE_KEY);
  },
};

async function request(path) {
  const ctrl = new AbortController();
  const timeout = setTimeout(() => ctrl.abort(), 10000);
  try {
    const res = await fetch(`${APP.cloud.apiUrl}${path}`, {
      headers: { Authorization: `Bearer ${cloudAuth.token}` },
      cache: 'no-store',
      signal: ctrl.signal,
    });
    if (res.status === 401) {
      document.dispatchEvent(new CustomEvent('cm:logout'));
      throw new Error('Cloud access key expired');
    }
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return await res.json();
  } finally {
    clearTimeout(timeout);
  }
}

async function records(kind, { since = '', order = 'asc', limit = 500 } = {}) {
  const q = new URLSearchParams({ site, kind, order, limit: String(limit) });
  if (since) q.set('since', since);
  return (await request(`/records?${q}`)).records || [];
}

/** Hz from a vfd_logs row: device rows store RPM in vfd_hz; app-shaped rows carry vfd.outputHz. */
const rowHz = (r) => (r.vfd && r.vfd.outputHz != null ? Number(r.vfd.outputHz) : rpmToHz(r.vfd_hz));

async function pickSite() {
  const fromUrl = new URLSearchParams(location.search).get('site');
  if (fromUrl) local.set('cloudSite', fromUrl);
  const chosen = fromUrl || local.get('cloudSite') || APP.cloud.site;
  if (chosen) return chosen;
  const { sites = [] } = await request('/sites');
  if (!sites.length) throw new Error('No site has uploaded data yet');
  sites.sort((a, b) => String(b.last_seen).localeCompare(String(a.last_seen)));
  return sites[0].site;
}

const JAW_TO_AI = { 'jaw filled': 'FULL', 'jaw partially filled': 'PARTIAL', 'jaw empty': 'EMPTY' };
const MACHINE_TO_CRUSHER = { NORMAL: 'RUNNING', RUNNING: 'RUNNING', 'STONE STUCK': 'WARNING', 'NO RAW MATERIAL': 'RUNNING', STOPPED: 'STOPPED', FAULT: 'FAULT' };

/** Accept the dashboard shape, or a flat one ({jaw_label, machine_status, vfd_hz}) from other uploaders. */
function normalizeLive(raw) {
  const live = { ...(raw || {}) };
  if (!live.feeder && live.jaw_label) {
    live.feeder = { aiState: JAW_TO_AI[live.jaw_label] || 'EMPTY', confidence: Math.round((live.jaw_conf || 0) * 100) || null, detecting: true };
  }
  if (!live.crusher && live.machine_status) {
    live.crusher = { status: MACHINE_TO_CRUSHER[live.machine_status] || 'STOPPED', motorCurrentA: null };
  }
  if (!live.vfd && live.vfd_hz != null) {
    const v = Number(live.vfd_hz);
    const hz = v > 60 ? rpmToHz(v) : v;   // device logs RPM; some uploaders send Hz
    live.vfd = { requestedMode: 'AUTO', mode: 'AUTO', commandHz: hz, outputHz: hz, autoHz: hz, manualHz: hz, driveStatus: 'Running' };
  }
  return live;
}

function emitLive(body, fromCache = false) {
  const live = normalizeLive(body.live);
  docs = body.docs || docs;
  const lastSeenMs = Date.parse(body.last_seen || body.live_received_at || '') || null;
  const snap = {
    ...live,
    timestamp: live.timestamp || body.live_received_at || new Date().toISOString(),
    connection: {
      source: 'cloud',
      online: !fromCache && !!body.online,
      site: body.site,
      lastSeen: lastSeenMs,
    },
  };
  const key = JSON.stringify(live);
  handlers.onLive?.(snap, { trendSample: !fromCache && key !== lastLiveKey });
  lastLiveKey = key;
}

async function pollLive() {
  let body;
  try {
    body = await request(`/live?site=${encodeURIComponent(site)}`);
    local.set(CACHE_KEY, { site, body, savedAt: Date.now() });
  } catch (e) {
    const cached = local.get(CACHE_KEY);
    handlers.onConnection?.({
      online: false, source: 'cloud',
      lastSeen: cached?.body?.last_seen ? Date.parse(cached.body.last_seen) : null,
      error: e.message,
    });
    return;
  }
  try {
    emitLive(body);
  } catch (e) {
    // Unexpected data shape must not look like "site offline".
    console.warn('cloudService: could not show live data:', e.message);
    handlers.onConnection?.({ online: !!body.online, source: 'cloud', lastSeen: Date.parse(body.last_seen) || null });
  }
}

function mapAlert(r) {
  if (r.title && r.severity) {   // already in app shape (uploaded by the demo app)
    return { ...r, id: String(r.src_id ?? r.id), time: r.time || toISO(r.timestamp), read: !!r.read };
  }
  const alertId = r.alert_id || 'UNKNOWN';
  return {
    id: String(r.src_id ?? r.id),
    severity: { critical: 'fault', error: 'fault' }[r.level] || r.level || 'info',
    type: alertId.toUpperCase().replace(/-/g, '_'),
    title: alertId.replace(/[-_]/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase()),
    description: r.message || '',
    time: toISO(r.timestamp),
    read: !!r.resolved,
    source: 'Jaw Crusher',
  };
}

async function pollAlerts() {
  try {
    const list = (await records('alerts', { order: 'desc', limit: 100 })).map(mapAlert);
    if (knownAlertIds) {
      list.filter((a) => !knownAlertIds.has(a.id)).reverse().forEach((a) => handlers.onAlert?.(a));
    }
    knownAlertIds = new Set(list.map((a) => a.id));
  } catch { /* next poll retries */ }
}

/** Same shape as the device's /api/v1/analytics, built from synced history. */
async function analyticsFromHistory({ from, to, label }) {
  const end = `${to}~`; // '~' sorts after any time on that day
  const [shifts, vfd, alerts] = await Promise.all([
    records('shift_reports', { since: from, limit: 2000 }),
    records('vfd_logs', { since: from, limit: 2000 }),
    records('alerts', { since: from, limit: 2000 }),
  ]);
  const inRange = (r) => String(r.timestamp) <= end;
  const sh = shifts.filter(inRange);
  const run = sh.reduce((t, r) => t + hms(r.total_runtime), 0);
  const stuck = sh.reduce((t, r) => t + hms(r.total_stuck), 0);
  const noFeed = sh.reduce((t, r) => t + hms(r.total_no_feed), 0);
  const avail = sh.length ? sh.reduce((t, r) => t + (Number(r.availability_pct) || 0), 0) / sh.length : 0;
  const trend = vfd.filter(inRange).map((r) => ({ t: toMs(r.timestamp), hz: rowHz(r) }))
    .filter((p) => Number.isFinite(p.t));
  const hzs = trend.map((p) => p.hz).filter((h) => h > 0);
  const al = alerts.filter(inRange);
  const count = (lvl) => al.filter((a) => a.level === lvl).length;
  const days = Math.max(1, Math.round((Date.parse(to) - Date.parse(from)) / 864e5) + 1);
  return {
    period: { from, to, label, days, generatedAt: new Date().toISOString() },
    source: 'cloud',
    runtimeSec: run,
    elapsedSec: run + stuck + noFeed,
    downtimeSec: stuck + noFeed,
    feederRuntimeSec: run,
    vfdRuntimeSec: run,
    outputT: sh.reduce((t, r) => t + (Number(r.tonnage_actual) || 0), 0),
    avgTph: 0,
    states: { EMPTY: noFeed, PARTIAL: stuck, FULL: run },
    detections: { EMPTY: 0, PARTIAL: 0, FULL: 0 },
    vfd: {
      avgHz: hzs.length ? +(hzs.reduce((a, b) => a + b, 0) / hzs.length).toFixed(1) : 0,
      minHz: hzs.length ? Math.min(...hzs) : 0,
      maxHz: hzs.length ? Math.max(...hzs) : 0,
      trend,
      manualPeriods: [],
    },
    stopEvents: [],
    alerts: { total: al.length, fault: count('critical') + count('fault'), warning: count('warning'), info: count('info'), manual: 0 },
    oee: { availability: avail, performance: 0, quality: 0, overall: 0 },
    days: [],
  };
}

export const cloudService = {
  name: 'cloud',
  demo: null,

  async start(h) {
    handlers = h;
    const cached = local.get(CACHE_KEY);
    if (cached?.body) {           // show last known data straight away (offline too)
      site = cached.site;
      emitLive(cached.body, true);
    }
    try {
      site = await pickSite();
    } catch (e) {
      handlers.onConnection?.({ online: false, source: 'cloud', error: e.message });
      if (!site) { pollTimer = setTimeout(() => this.start(h), POLL_MS * 4); return; }
    }
    await pollLive();
    try {
      const rows = await records('vfd_logs', { since: localStamp(Date.now() - 3600e3), limit: 720 });
      handlers.onTrendSeed?.(rows.map((r) => ({ t: toMs(r.timestamp), hz: rowHz(r) })).filter((p) => Number.isFinite(p.t)));
    } catch { /* trend fills from live updates */ }
    await pollAlerts();
    const loop = async () => { await pollLive(); pollTimer = setTimeout(loop, POLL_MS); };
    pollTimer = setTimeout(loop, POLL_MS);
    alertTimer = setInterval(pollAlerts, ALERT_POLL_MS);
  },

  stop() {
    clearTimeout(pollTimer);
    clearInterval(alertTimer);
    pollTimer = alertTimer = null;
    knownAlertIds = null;
    lastLiveKey = '';
  },

  async getAlerts() {
    if (!site) return [];
    return (await records('alerts', { order: 'desc', limit: 100 })).map(mapAlert);
  },

  async getAnalytics({ from, to, label }) {
    const today = localDay(Date.now());
    const doc = docs.analytics_today;
    if (from === today && to === today && doc) {
      return { ...doc, period: { ...(doc.period || {}), label }, source: 'cloud' };
    }
    return analyticsFromHistory({ from, to, label });
  },

  /** Audit log rows uploaded by the site device, newest first. */
  async getAudit(limit = 2000) {
    if (!site) return [];
    const rows = await records('audit_log', { order: 'desc', limit });
    return rows.map((r) => ({
      id: String(r.src_id), ts: toISO(r.timestamp), username: r.username, role: r.role,
      ip: r.ip, action: r.action, details: r.details, prev: r.prev, next: r.next,
      source: 'server', verified: true, ipSimulated: false,
    }));
  },

  /** Raw access for the Cloud Data page. */
  async listSites() { return (await request('/sites')).sites || []; },
  async getLiveRaw(siteId) { return request(`/live?site=${encodeURIComponent(siteId)}`); },
  async fetchRecords(siteId, kind, { since = '', order = 'desc', limit = 100, next = '' } = {}) {
    const q = new URLSearchParams({ site: siteId, kind, order, limit: String(limit) });
    if (since) q.set('since', since);
    if (next) q.set('next', next);
    return request(`/records?${q}`);
  },
  rowHz,

  get docs() { return docs; },
  get site() { return site; },

  async setControl() {
    return { ok: false, error: 'Remote view only. Machine control works only on the site WiFi.' };
  },

  refresh() { pollLive(); },
};
