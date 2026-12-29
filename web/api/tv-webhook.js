// POST /api/tv-webhook : the cloud scanner (or a TradingView alert) reports setups here.
// Auth: header X-Webhook-Secret (or "secret" in the JSON body, for TradingView alerts) = WEBHOOK_SECRET.
// Body from the scanner: { source:"cloud", events:[{key, symbol, type, t, text, notify, data}], snapshot? }
// Body from a TradingView alert: { secret, symbol, type, entry, sl, tp, time, text? }
// Answers { ok, new:[keys never seen before] } so the scanner sends each Telegram alert only once.
import { timingSafeEqual } from 'node:crypto';
import { readStore, writeStore, readBody, readJournal, writeJournal, mergeTrades } from './_store.js';

const same = (a, b) => { const x = Buffer.from(String(a || '')), y = Buffer.from(String(b || ''));
  return x.length > 0 && x.length === y.length && timingSafeEqual(x, y); };
const clip = (s, n) => String(s ?? '').slice(0, n);

function fromTradingView(b) {
  const sym = clip(b.symbol || b.ticker, 20).toUpperCase().replace(/^.*:/, '');
  const t = b.time ? new Date(isNaN(b.time) ? b.time : Number(b.time)) : new Date();
  const type = clip(b.type || 'signal', 20);
  const f = x => (x === undefined || x === null || x === '') ? '' : String(x);
  return { key: `${sym}:tv:${type}:${Math.floor(t.getTime() / 1000)}`, symbol: sym, type, t: t.toISOString(), notify: true,
    text: clip(b.text || `TradingView: ${type} ${sym} entry ${f(b.entry)} stop ${f(b.sl)} target ${f(b.tp)}`, 400),
    data: { entry: b.entry, sl: b.sl, tp: b.tp, vwap: b.vwap, volRatio: b.volRatio } };
}

async function telegram(text) {
  const tok = process.env.TELEGRAM_BOT_TOKEN, chat = process.env.TELEGRAM_CHAT_ID;
  if (!tok || !chat) return;
  try {
    await fetch(`https://api.telegram.org/bot${tok}/sendMessage`, { method: 'POST', headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ chat_id: chat, text, disable_web_page_preview: true }), signal: AbortSignal.timeout(5000) });
  } catch { /* alerts must never break the webhook */ }
}

export default async function handler(req, res) {
  if (req.method !== 'POST') { res.setHeader('Allow', 'POST'); return res.status(405).json({ ok: false, error: 'POST only' }); }
  let body;
  try { body = await readBody(req); } catch { return res.status(400).json({ ok: false, error: 'bad json' }); }
  if (!process.env.WEBHOOK_SECRET || !same(req.headers['x-webhook-secret'] || body.secret, process.env.WEBHOOK_SECRET))
    return res.status(401).json({ ok: false, error: 'bad secret' });

  const fromTv = !Array.isArray(body.events) && (body.symbol || body.ticker);
  const events = (fromTv ? [fromTradingView(body)] : (body.events || [])).slice(0, 300)
    .filter(e => e && typeof e.key === 'string' && e.key.length <= 120);
  const store = await readStore(true);
  const seen = new Set(store.keys || []);
  const fresh = [];
  for (const e of events) {
    if (seen.has(e.key)) continue;
    seen.add(e.key); fresh.push(e.key);
    store.events = [...(store.events || []), { key: e.key, t: clip(e.t, 40) || new Date().toISOString(), symbol: clip(e.symbol, 20),
      type: clip(e.type, 20), text: clip(e.text, 500), data: e.data && typeof e.data === 'object' ? e.data : undefined }];
  }
  store.events = (store.events || []).sort((a, b) => String(b.t).localeCompare(String(a.t))).slice(0, 100);
  store.keys = [...seen].slice(-1500);
  const snap = body.snapshot && typeof body.snapshot === 'object' && !Array.isArray(body.snapshot);
  if (snap) {
    // one market's price feed failed: keep its last good card (up to 12 hours) instead of showing an empty one
    const old = store.snapshot?.markets || {}, cur = body.snapshot.markets || {};
    for (const [k, m] of Object.entries(cur)) {
      const at = old[k]?.staleSince || store.receivedAt;
      if (m && !m.available && old[k]?.available && Date.now() - Date.parse(at) < 12 * 36e5) cur[k] = { ...old[k], staleSince: at };
    }
    store.snapshot = body.snapshot; store.receivedAt = new Date().toISOString(); }
  if (fresh.length || snap) await writeStore(store);
  if (snap) { try { const j = await readJournal(); if (mergeTrades(j, body.snapshot)) await writeJournal(j); } catch { /* journal must never break the webhook */ } }
  if (fromTv && fresh.length) await telegram(`GOLD CRAWLER (TradingView alert)\n${events[0].text}`);
  return res.status(200).json({ ok: true, new: fresh, saved: fresh.length > 0 || snap });
}
