// Shared storage for the GOLD CRAWLER website (one private Vercel Blob file).
// Not an endpoint: files starting with "_" are not turned into functions.
import { put, get } from '@vercel/blob';

export const PATH = 'gold-crawler/v2.json';
export const SYMBOLS = ['XAUUSD', 'USDJPY', 'BTCUSD', 'ETHUSD'];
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

export async function readBody(req) {
  if (req.body && typeof req.body === 'object') return req.body;
  let raw = typeof req.body === 'string' ? req.body : '';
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
