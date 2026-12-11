/**
 * PC demo → cloud bridge. When the demo is started with demo_server.py, this
 * sends the live snapshot, new alerts and audit records to that local server
 * every 5 s. The server stores them on the PC and uploads them to AWS when the
 * internet is available. With a plain static server (/local/status missing)
 * this stays off and the demo works as before.
 */

import { store } from '../core/store.js';
import { audit } from './auditService.js';

const EVERY_MS = 5000;
const ANALYTICS_EVERY_MS = 60000;
const MAX_TREND = 300;

let timer = null;
let alerts = [];
let records = [];
let lastAnalytics = 0;
let getAnalytics = null;
let unsubAudit = null;

const today = () => {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
};

async function push() {
  const st = store.state;
  const body = {
    live: {
      timestamp: new Date().toISOString(),
      connection: { source: 'api', online: true },
      crusher: st.crusher, feeder: st.feeder, vfd: st.vfd,
    },
    alerts: alerts.splice(0),
    audit: records.splice(0),
  };
  if (getAnalytics && Date.now() - lastAnalytics >= ANALYTICS_EVERY_MS) {
    try {
      const a = await getAnalytics({ from: today(), to: today(), label: 'Today' });
      const trend = a.vfd?.trend || [];
      const step = Math.max(1, Math.ceil(trend.length / MAX_TREND));
      body.analytics = { ...a, source: 'api', vfd: { ...a.vfd, trend: trend.filter((_, i) => i % step === 0) } };
      lastAnalytics = Date.now();
    } catch { /* next round */ }
  }
  try {
    const res = await fetch('/local/sync', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
    if (res.ok) store.patch('cloudSync', await res.json());
  } catch {
    // Local server stopped: keep the items for the next try.
    alerts.unshift(...body.alerts);
    records.unshift(...body.audit);
  }
}

export const localSync = {
  async start(opts = {}) {
    try {
      const res = await fetch('/local/status', { cache: 'no-store' });
      if (!res.ok) return false;
      store.patch('cloudSync', await res.json());
    } catch {
      return false;
    }
    getAnalytics = opts.getAnalytics || null;
    unsubAudit = audit.subscribe((r) => records.push(r));
    push();
    timer = setInterval(push, EVERY_MS);
    return true;
  },

  alert(a) { alerts.push(a); },

  stop() {
    clearInterval(timer);
    timer = null;
    unsubAudit?.();
  },
};
