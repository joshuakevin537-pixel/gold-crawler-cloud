// Shared storage for the GOLD CRAWLER website (one private Vercel Blob file).
// Not an endpoint: files starting with "_" are not turned into functions.
import { put, get } from '@vercel/blob';

export const PATH = 'gold-crawler/v2.json';
export const SYMBOLS = ['XAUUSD', 'EURUSD', 'USDJPY', 'BTCUSD', 'ETHUSD'];
let memo = null, memoAt = 0;                  // warm-function cache: fewer storage reads

export async function readStore(fresh = false) {
  if (!fresh && memo && Date.now() - memoAt < 30000) return structuredClone(memo);
  try {
    const r = await get(PATH, { access: 'private', useCache: false });
    memo = (!r || r.statusCode !== 200) ? { snapshot: null, events: [] } : JSON.parse(await new Response(r.stream).text());
  } catch { memo = { snapshot: null, events: [] }; }
  memoAt = Date.now();
  return structuredClone(memo);
}

export async function writeStore(store) {
  await put(PATH, JSON.stringify(store), { access: 'private', allowOverwrite: true, addRandomSuffix: false, contentType: 'application/json' });
  memo = store; memoAt = Date.now();
}

// ---- Trade journal: its own file, so the live page stays small ----
export const JPATH = 'gold-crawler/journal.json';
export async function readJournal() {
  try {
    const r = await get(JPATH, { access: 'private', useCache: false });
    if (r && r.statusCode === 200) { const j = JSON.parse(await new Response(r.stream).text()); return { trades: j.trades || {}, reports: j.reports || {}, since: j.since }; }
  } catch { }
  return { trades: {}, reports: {}, since: null };
}
export async function writeJournal(j) {
  await put(JPATH, JSON.stringify(j), { access: 'private', allowOverwrite: true, addRandomSuffix: false, contentType: 'application/json' });
  await syncSheet(j);
}
// Optional copy to the user's Google Sheet (Apps Script web app URL in GOOGLE_SHEET_URL). Never breaks the site.
export async function syncSheet(j) {
  const url = process.env.GOOGLE_SHEET_URL; if (!url) return;
  try { await fetch(url, { method: 'POST', headers: { 'content-type': 'text/plain' }, body: JSON.stringify({ trades: Object.values(j.trades), reports: Object.values(j.reports) }),
    redirect: 'follow', signal: AbortSignal.timeout(8000) }); } catch { }
}
// Merge the scanner's latest trade list into the journal. Returns true when something changed.
export function mergeTrades(j, snapshot) {
  let changed = false;
  for (const [sym, m] of Object.entries(snapshot?.markets || {})) {
    for (const h of m?.history || []) {
      if (!h || !h.setup) continue;
      const eng = ['watch', 'day', 'sd'].includes(h.engine) ? h.engine : 'core';
      const key = eng !== 'core' ? `${sym}:${eng}:${h.side}:${h.setup}` : `${sym}:${h.side || 'buy'}:${h.setup}`;
      const row = { key, symbol: sym, engine: eng, side: h.side || 'buy', setup: h.setup, entry: h.entry, sl: h.sl, tp: h.tp, status: h.status,
        r: h.r ?? null, filled: h.filled || null, closed: h.closed || null, exit: h.exit ?? null };
      const old = j.trades[key];
      if (old && ['won', 'lost'].includes(old.status) && !['won', 'lost'].includes(row.status)) continue; // never undo a result
      if (!old || JSON.stringify(old) !== JSON.stringify(row)) { j.trades[key] = row; changed = true; }
    }
  }
  const keys = Object.keys(j.trades);
  if (keys.length > 3000) keys.sort((a, b) => j.trades[a].setup.localeCompare(j.trades[b].setup)).slice(0, keys.length - 3000).forEach(k => delete j.trades[k]);
  if (changed && !j.since) j.since = new Date().toISOString();
  return changed;
}

export async function readBody(req) {
  if (req.body && typeof req.body === 'object' && !Buffer.isBuffer(req.body)) {
    const k = Object.keys(req.body);   // JSON sent as a form (no content-type): { '{"a":1}': '' }
    if (k.length === 1 && req.body[k[0]] === '' && /^\s*[{[]/.test(k[0])) { try { return JSON.parse(k[0]); } catch { } }
    return req.body;
  }
  let raw = typeof req.body === 'string' ? req.body : Buffer.isBuffer(req.body) ? req.body.toString('utf8') : '';
  if (!raw) for await (const c of req) raw += c;
  return JSON.parse(raw.replace(/\u0000+$/, '') || '{}');
}

export const isOwner = req => !!process.env.VIEW_KEY && req.query.key === process.env.VIEW_KEY;

// Without the view key: no money amounts, no lot sizes.
const MONEY_TEXT = /(-?\$?[\d,]*\d(?:\.\d+)?) (USD|USC|EUR|GBP|USDT)\b/g;
export function hideMoney(store) {
  const s = store.snapshot;
  if (s) {
    for (const k of ['balance', 'equity', 'pnl']) delete s[k];
    for (const m of Object.values(s.markets || {})) {
      delete m.pnl;
      if (m.position) { delete m.position.profit; delete m.position.lots; }
      if (m.pending) delete m.pending.lots;
      for (const d of m.deals || []) delete d.pl;
    }
  }
  store.events = (store.events || []).map(e => ({ ...e, text: String(e.text).replace(MONEY_TEXT, '••• $2').replace(/\$[\d.,-]+/g, '$•••').replace(/\b\d+(?:\.\d+)? lots\b/g, '••• lots') }));
  return store;
}

export function noCache(res, owner) {
  // Public view: the CDN may reuse it for 3 minutes (saves storage reads). Owner view: never cached.
  res.setHeader('Cache-Control', owner ? 'private, no-store' : 'public, max-age=0, s-maxage=180, stale-while-revalidate=30');
}
