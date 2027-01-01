// /api/chat : the user's own trades and the trading assistant. Everything here needs X-Journal-Key.
// GET  -> { trades }                       POST { action:'add'|'update'|'close'|'delete', ... } -> { trades }
// POST { messages:[{role:'user'|'bot', text}] } -> { reply, ai, draft? }
// The AI is Google Gemini (GEMINI_API_KEY on Vercel, free tier). Without it, answers come from the app's own numbers.
import { timingSafeEqual, randomUUID } from 'node:crypto';
import { put, get } from '@vercel/blob';
import { readStore, readBody } from './_store.js';
import { liveQuotes } from './quotes.js';
import { candles15 } from './_candles.js';
import { KNOWLEDGE } from './_knowledge.js';
import { verdict, planCheck, dayLosses } from './_rules.js';
import { tradeFacts, tradeText, parseTrade, parsePlan, checkTrade, symbolIn, fmt } from '../public/lib/trade.js';

export const config = { maxDuration: 45 };
const MPATH = 'gold-crawler/my-trades.json';        // its own file, so the scanner's saves can never touch it
const MODELS = () => [process.env.GEMINI_MODEL, 'gemini-3.5-flash-lite', 'gemini-3.8-flash'].filter(Boolean).slice(0, 2);
const same = (a, b) => { const x = Buffer.from(String(a || '')), y = Buffer.from(String(b || '')); return x.length > 0 && x.length === y.length && timingSafeEqual(x, y); };
const n = v => v === '' || v === null || v === undefined ? null : Number(String(v).replace(/,/g, ''));

async function readMine() {                          // a storage error must throw: never save over trades we could not read
  const r = await get(MPATH, { access: 'private', useCache: false });
  if (!r) return { trades: [], balance: null };
  if (r.statusCode !== 200) throw new Error('storage ' + r.statusCode);
  const j = JSON.parse(await new Response(r.stream).text()); return { trades: j.trades || [], balance: j.balance ?? null };
}
const saveMine = (trades, balance) => put(MPATH, JSON.stringify({ trades, balance }), { access: 'private', allowOverwrite: true, addRandomSuffix: false, contentType: 'application/json' });

function change(trades, b) {                         // returns an error text, or null after changing the list
  const now = new Date().toISOString(), t = trades.find(x => x.id === b.id);
  if (b.action === 'add') {
    const x = { symbol: String(b.symbol || ''), side: b.side, entry: n(b.entry), sl: n(b.sl), tp: n(b.tp), lots: n(b.lots) };
    const err = checkTrade(x); if (err) return err;
    if (trades.length >= 500) return 'Too many trades saved. Delete some old ones';
    const o = Date.parse(b.opened), opened = o > Date.now() - 60 * 864e5 && o <= Date.now() ? new Date(o).toISOString() : now;
    trades.unshift({ id: randomUUID(), ...x, sl0: x.sl, opened, slAt: opened, tpAt: opened, status: 'open' });
    return null;
  }
  if (!t) return 'Trade not found';
  if (b.action === 'delete') { trades.splice(trades.indexOf(t), 1); return null; }
  if (b.action === 'close') { const e = n(b.exit); if (!(e > 0)) return 'Type the price it closed at'; Object.assign(t, { status: 'closed', exit: e, closed: now }); return null; }
  if (b.action === 'update') {
    const x = { ...t, sl: n(b.sl), tp: n(b.tp), lots: n(b.lots) }, err = checkTrade(x, false); if (err) return err;
    if (x.sl !== t.sl) x.slAt = now; if (x.tp !== t.tp) x.tpAt = now;
    Object.assign(t, x); return null;
  }
  return 'Unknown action';
}

const kla = t => new Date(t).toLocaleString('en-GB', { timeZone: 'Africa/Kampala', weekday: 'short', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
function marketText(sym, m, q) {
  if (!m?.available) return `${sym}: no scan data.`;
  const f = v => fmt(v, sym), L = [`${sym}: price ${f(q ? (q.bid + q.ask) / 2 : m.price)}.`, `Trend ${m.watchBias || (m.trend === 'UP' ? 'up' : m.trend === 'DOWN' ? 'down' : 'not clear')}.`];
  const px = q ? (q.bid + q.ask) / 2 : m.price;
  if (m.day) L.push(`${m.day.engine === 'sd' ? 'ZONE TRADE' : 'DAY TRADE'} OPEN (${m.day.tf}): ${m.day.side} given ${kla(m.day.setup)}, entry ${f(m.day.entry)}, SL ${f(m.day.sl)}, TP1 ${f(m.day.tp1)}, TP2 ${f(m.day.tp)}.${m.day.hit1 ? ' TP1 already hit, SL at entry.' : ''} ${Math.abs(px - m.day.entry) > 0.25 * Math.abs(m.day.entry - m.day.sl) ? 'TOO LATE to join.' : 'Price is still near the entry.'}`);
  for (const z of m.dayZones || []) L.push(`Day-trade plan on ${z.tf}: ${z.side} at the POC ${f(z.poc)} (FVG ${f(z.fvg[0])} to ${f(z.fvg[1])}). ${z.touched ? 'Price HAS REACHED the POC: now wait for the 15M close.' : 'Price has not come back to it yet.'} Enter only when a 15M candle closes ${z.side === 'sell' ? 'below' : 'above'} the POC. SL near ${f(z.sl)}, TP1 near ${f(z.tp1)}, TP2 near ${f(z.tp)}.`);
  if (m.bias) L.push(`Direction: 4H ${m.bias.h4}, 1H ${m.bias.h1}, 15M ${m.bias.m15}.`);
  for (const z of m.sdZones || []) L.push(`${z.tf} ${z.zone} zone ${f(z.near)} to ${f(z.far)} (${z.form}), ${z.ok ? 'agrees with 4H' : 'WEAK: against the 4H or 1H direction, no trade from it'}${z.touched ? ', price is in it now' : ''}. ${z.ok ? `Plan: ${z.side} only after a 15M candle closes ${z.side === 'sell' ? 'below' : 'above'} ${f(z.near)}; SL near ${f(z.sl)}, TP1 near ${f(z.tp1)}, TP2 near ${f(z.tp)}${z.rr < 2 ? ' (target too close: NO TRADE)' : ''}.` : ''}`);
  if (!m.day && !(m.dayZones || []).length) L.push('No clean POC + FVG zone right now.');
  if (m.watch) L.push(`Open ${m.watch.side} signal (setup watch) given ${kla(m.watch.since)}: entry ${f(m.watch.entry)}, SL ${f(m.watch.sl)}, TP ${f(m.watch.tp)}. ${Math.abs(px - m.watch.entry) > 0.25 * Math.abs(m.watch.entry - m.watch.sl) ? `TOO LATE to enter: price has moved ${f(Math.abs(px - m.watch.entry))} away from the entry.` : 'Price is still near the entry.'}`);
  else if (m.watchZone) L.push(`Waiting for a ${m.watchZone.side} setup between ${f(m.watchZone.lo)} and ${f(m.watchZone.hi)}.`);
  if (m.position) L.push(`Core buy open: entry ${f(m.position.entry)}, SL ${f(m.position.sl)}.`);
  if (m.pending) L.push(`Core buy limit waiting: entry ${f(m.pending.price)}, SL ${f(m.pending.sl)}, TP ${f(m.pending.tp)}, until ${kla(m.pending.until)}.`);
  if (!m.watch && !m.watchZone && !m.position && !m.pending) L.push('No setup.');
  const lv = m.levels || {}, pair = (x, a, b) => x && L.push(`${a} ${x[1] === null ? 'none near' : f(x[1])}, ${b} ${x[0] === null ? 'none near' : f(x[0])}.`);
  pair(lv.asia, 'Asia high', 'Asia low'); pair(lv.yday, 'Previous day high', 'low'); pair(lv.h4, '4H level above', 'below'); pair(lv.h1, '1H level above', 'below');
  if (m.atr) L.push(`A normal 4H candle moves ${f(m.atr)}.`);
  if (m.newsText) L.push(`News: ${m.newsText}.`);
  return L.join(' ');
}

// The AI may miscopy a price (it once turned a TP of 3590 into 3690). Every price in an answer must exist in the
// facts, the rules or the user's own words (rounding is fine). Returns the first price that does not, or null.
const numbers = t => [...String(t).replace(/(\d),(?=\d{3}(\D|$))/g, '$1').matchAll(/(\$?)(\d+(?:\.\d+)?)/g)].map(x => ({ cash: !!x[1], raw: x[2], v: Number(x[2]), dec: (x[2].split('.')[1] || '').length }));
export function wrongPrice(answer, known, prices) {
  const ok = numbers(known).map(x => x.v);
  for (const x of numbers(answer)) {
    if (x.cash) continue;
    const isPrice = Object.entries(prices).some(([sym, p]) => p > 0 && x.v > p * 0.75 && x.v < p * 1.25 && (sym === 'EURUSD' ? x.dec >= 3 : sym === 'USDJPY' ? x.dec >= 1 : true));
    if (isPrice && !ok.some(v => Math.abs(v - x.v) < 1e-9 || Number(v.toFixed(x.dec)) === x.v || Math.floor(v * 10 ** x.dec) / 10 ** x.dec === x.v)) return x.raw;
  }
  return null;
}

function signalsOf(sym, m) {
  if (!m?.available) return []; const f = v => fmt(v, sym), out = [], add = (head, e, sl, tps, note) => out.push(`${sym} ${head}\nENTRY: ${f(e)}\nSL: ${f(sl)}\n${tps.map((v, i) => `TP${tps.length > 1 ? i + 1 : ''}: ${f(v)}`).join('\n')}${note ? '\n' + note : ''}`);
  const late = x => Math.abs(m.price - x.entry) > 0.25 * Math.abs(x.entry - x.sl) ? 'Too late to join: price has moved away.' : '';
  if (m.day) add(m.day.side.toUpperCase() + (m.day.engine === 'sd' ? ' (zone trade)' : ' (day trade)'), m.day.entry, m.day.sl, [m.day.tp1, m.day.tp], late(m.day));
  if (m.watch) add(m.watch.side.toUpperCase() + ' (setup watch)', m.watch.entry, m.watch.sl, [m.watch.tp], late(m.watch));
  if (m.pending) add('BUY LIMIT (core buy)', m.pending.price, m.pending.sl, [m.pending.tp], `Not a buy now. Wait for price to reach the entry. Valid until ${kla(m.pending.until)}.`);
  return out;
}
async function telegram(text) {
  const tok = process.env.TELEGRAM_BOT_TOKEN, chat = process.env.TELEGRAM_CHAT_ID; if (!tok || !chat) return false;
  try { return (await fetch(`https://api.telegram.org/bot${tok}/sendMessage`, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ chat_id: chat, text }), signal: AbortSignal.timeout(6000) })).ok; } catch { return false; }
}

async function askAI(system, messages, prices) {
  const key = process.env.GEMINI_API_KEY; if (!key) return null;
  const contents = messages.map(x => ({ role: x.role === 'bot' ? 'model' : 'user', parts: [{ text: x.text }] }));
  while (contents.length && contents[0].role === 'model') contents.shift();
  const call = async (model, stop) => {
    const lite = /lite/.test(model), r = await fetch(`https://generativelanguage.googleapis.com/v1beta/models/${encodeURIComponent(model)}:generateContent`, {
      method: 'POST', headers: { 'content-type': 'application/json', 'x-goog-api-key': key }, signal: AbortSignal.any([stop, AbortSignal.timeout(25000)]),
      body: JSON.stringify({ systemInstruction: { parts: [{ text: system }] }, contents,
        generationConfig: { maxOutputTokens: 3000, temperature: 0.2, ...(lite ? {} : { thinkingConfig: { thinkingLevel: 'low' } }) } }) });
    if (!r.ok) throw new Error(`${r.status} ${(await r.text()).slice(0, 200)}`);
    const j = await r.json(), text = (j.candidates?.[0]?.content?.parts || []).filter(p => !p.thought).map(p => p.text || '').join('').trim();
    if (!text) throw new Error('empty answer');
    const bad = wrongPrice(text, system + '\n' + messages.filter(x => x.role === 'user').map(x => x.text).join('\n'), prices);
    if (bad) throw new Error('answer dropped: unknown price ' + bad);
    return { text, model };
  };
  // Ask the fast model first (3.8-flash took 7-20+ s on the free tier, Dec 2026). If it fails, or is quiet for 7 seconds, ask the second one too: the first good answer wins.
  const [main, backup] = MODELS(), stop = new AbortController(), note = m => e => { console.error('gemini', m, e.message); throw e; };
  const first = call(main, stop.signal).catch(note(main));
  let timer; const wait = new Promise(r => { timer = setTimeout(r, 7000); });
  const second = Promise.race([wait, first.then(() => new Promise(() => {}), () => {})]).then(() => call(backup, stop.signal).catch(note(backup)));
  try { return await Promise.any([first, second]); } catch { return null; } finally { clearTimeout(timer); stop.abort(); }
}

export default async function handler(req, res) {
  res.setHeader('Cache-Control', 'private, no-store');
  if (!['GET', 'POST'].includes(req.method)) { res.setHeader('Allow', 'GET, POST'); return res.status(405).json({ error: 'GET or POST only' }); }
  if (!process.env.JOURNAL_KEY || !same(req.headers['x-journal-key'], process.env.JOURNAL_KEY)) return res.status(401).json({ error: 'Wrong password' });
  let b = {}; if (req.method === 'POST') { try { b = await readBody(req); } catch { return res.status(400).json({ error: 'bad json' }); } }
  let trades, balance; try { ({ trades, balance } = await readMine()); } catch (e) { console.error('my trades', e.message); return res.status(503).json({ error: 'Could not open your saved trades. Try again.' }); }
  if (req.method === 'GET') return res.status(200).json({ trades, balance, ai: !!process.env.GEMINI_API_KEY });
  if (b.action === 'balance') {
    const v = n(b.balance); if (v !== null && !(v > 0 && v < 1e8)) return res.status(400).json({ error: 'Type your balance as a number, for example 500' });
    await saveMine(trades, v); return res.status(200).json({ balance: v });
  }
  if (b.action) {
    const err = change(trades, b); if (err) return res.status(400).json({ error: err });
    await saveMine(trades, balance); return res.status(200).json({ trades });
  }

  const messages = (Array.isArray(b.messages) ? b.messages : []).slice(-12).filter(x => x && typeof x.text === 'string' && x.text.trim())
    .map(x => ({ role: x.role === 'bot' ? 'bot' : 'user', text: x.text.slice(0, 1500) }));
  const ask = messages.at(-1); if (!ask || ask.role !== 'user') return res.status(400).json({ error: 'Type a message' });
  const draft = parseTrade(ask.text);
  if (draft) return res.status(200).json({ ai: false, draft, reply: draft.sl ? 'Got it. Check these numbers and tap Save, then I can follow the trade with you.' : 'Got it. Add your stop loss and tap Save, then I can follow the trade with you.' });

  const [store, quotes] = await Promise.all([readStore(), liveQuotes().catch(() => ({}))]);
  const mk = store.snapshot?.markets || {}, open = trades.filter(t => t.status === 'open'), done = trades.filter(t => t.status === 'closed').slice(0, 10);
  const say = t => tradeText(t, tradeFacts(t, quotes[t.symbol], mk[t.symbol]));
  const marks = t => { const s = t.side === 'sell' ? -1 : 1, k = Math.abs(t.entry - (t.sl0 ?? t.sl)); return `Price at 1 times the risk: ${fmt(t.entry + s * k, t.symbol)}; at 2 times: ${fmt(t.entry + s * 2 * k, t.symbol)}.`; };
  const mine = open.length ? open.map(t => `- ${say(t)} Opened ${kla(t.opened)}. ${marks(t)}${t.lots ? ` ${t.lots} lots.` : ''}`).join('\n') : 'The user has no open trade saved in the app.';
  const facts = `FACTS (live, ${kla(Date.now())} Kampala)\nThe user's open trades:\n${mine}\n\nRecently closed by the user:\n${done.map(t => '- ' + say(t)).join('\n') || 'none'}\n\n` +
    `Markets (levels and setups from the last scan, ${store.receivedAt ? kla(store.receivedAt) : 'unknown'}):\n${Object.keys(mk).map(k => '- ' + marketText(k, mk[k], quotes[k])).join('\n')}`;
  // the last 15M candles of the market the chat is about, so "did it close below 3603?" can be answered
  const topic = [...messages].reverse().map(x => symbolIn(x.text)).find(Boolean) || open[0]?.symbol || 'XAUUSD';

  if (/\btelegram\b/i.test(ask.text) && /\b(send|forward|push|put)\b/i.test(ask.text)) {
    const want = symbolIn(ask.text) || (messages.slice(-5).map(x => symbolIn(x.text)).filter(Boolean).at(-1)), list = Object.keys(mk).filter(k => !want || k === want).flatMap(k => signalsOf(k, mk[k]));
    if (!list.length) return res.status(200).json({ ai: false, reply: `There is no active signal${want ? ' on ' + want : ''} to send. New ones go to your Telegram by themselves when they appear.` });
    const sent = await telegram(list.join('\n\n'));
    return res.status(200).json({ ai: false, reply: sent ? 'Sent to your Telegram ✅\n\n' + list.join('\n\n') : 'I could not send it from the chat, because the Telegram key is not set up on Vercel yet. New signals still go to Telegram by themselves. Here it is:\n\n' + list.join('\n\n') });
  }
  // the rule sheet is checked in code, so the AI can never talk a broken rule into a trade
  const rules = { trades, balance, now: Date.now(), scanned: Date.parse(store.snapshot?.generatedAt || store.receivedAt || 0) };
  const said = /\b(?:balance|account)\b[^\d?]{0,18}\$?\s?(\d[\d,]*(?:\.\d+)?)/i.exec(ask.text);
  if (said && !/\?/.test(ask.text) && n(said[1]) > 0) {
    rules.balance = n(said[1]); await saveMine(trades, rules.balance);
    return res.status(200).json({ ai: false, balance: rules.balance, reply: `Saved. Your balance is $${rules.balance}, so 1% is $${(rules.balance / 100).toFixed(2)} a trade.\n\n` + verdict(topic, mk[topic], quotes[topic], rules) });
  }
  const plan = parsePlan(ask.text);
  if (plan) return res.status(200).json({ ai: false, reply: checkTrade({ ...plan, lots: null }) || planCheck(plan, mk[plan.symbol], quotes[plan.symbol], rules) });
  if (!/\b(my|this|the) (trade|position|sl|stop)\b|\b(move|close|why|explain|what is|how)\b/i.test(ask.text) && (/\b(find|give|show|any|is there|there a|got|take|enter|check|now)\b.*\b(trade|setup|signal|entry|entries|buy|sell)\b/i.test(ask.text) || /\b(should|can|do) i (buy|sell|enter|trade|take)\b/i.test(ask.text)))
    return res.status(200).json({ ai: false, reply: verdict(topic, mk[topic], quotes[topic], rules) });
  const fresh = await Promise.race([candles15(topic).then(x => x.c), new Promise(r => setTimeout(r, 6000))]).catch(() => null);       // straight from the feed; the saved ones can be 30 minutes old
  const c15 = ((fresh?.length ? fresh : mk[topic]?.candles15) || []).filter(c => c[0] + 900 <= Date.now() / 1000).slice(-12);
  const bars = c15.length ? `\n\nLast closed 15M candles of ${topic} (Kampala open time: open high low close):\n` + c15.map(([t, ...p]) => `${kla(t * 1000).slice(-5)}: ${p.map(v => fmt(v, topic)).join(' ')} ${p[3] < p[0] ? 'bearish' : 'bullish'}`).join('\n') : '';
  const check = `\n\nRULE CHECK for ${topic} right now (done in code, never contradict it):\n${verdict(topic, mk[topic], quotes[topic], rules)}\nLosing trades the user closed today: ${dayLosses(trades, rules.now)}.`;
  const reply = await askAI(KNOWLEDGE + '\n\n' + facts + bars + check, messages, Object.fromEntries(Object.keys(mk).map(k => [k, quotes[k]?.bid || mk[k].price])));
  if (reply) return res.status(200).json({ ai: true, reply: reply.text, model: reply.model });

  // built-in answer: the app's own numbers
  const sym = symbolIn(ask.text), about = open.filter(t => !sym || t.symbol === sym), wantsTrade = /\b(trade|position|doing|going|profit|loss|my)\b/i.test(ask.text);
  const out = [];
  if (about.length && (wantsTrade || sym)) out.push(...about.map(say));
  else if (wantsTrade && !sym) out.push('You have no open trade saved. Tell me like this: "sold gold at 3598 sl 3606 tp 3576".');
  if (sym) out.push(marketText(sym, mk[sym], quotes[sym]));
  if (/\bnews\b/i.test(ask.text) && !sym) out.push('Big news for gold: ' + (mk.XAUUSD?.newsText || 'calendar not available') + '. Wait for the first 15m candle after news to close.');
  if (!out.length) out.push('I can tell you how your trade is going, or what a market is doing. Try "how is my trade?" or "what about gold?"');
  return res.status(200).json({ ai: false, reply: out.join('\n\n') + (process.env.GEMINI_API_KEY ? '\n\n(The AI could not give a checked answer right now, so these are the plain numbers.)' : '') });
}
