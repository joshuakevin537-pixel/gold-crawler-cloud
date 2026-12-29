// Trade maths shared by the page and /api/chat, so both always show the same numbers. No AI in here.
export const DIGITS = { XAUUSD: 2, EURUSD: 5, USDJPY: 3, BTCUSD: 2, ETHUSD: 2 };
const NAMES = [['XAUUSD', /\b(xau\s?\/?\s?usd|xau|gold)\b/i], ['EURUSD', /\b(eur\s?\/?\s?usd|euro?)\b/i], ['USDJPY', /\b(usd\s?\/?\s?jpy|yen|jpy)\b/i],
  ['BTCUSD', /\b(btc\s?\/?\s?(usdt?)?|bitcoin)\b/i], ['ETHUSD', /\b(eth\s?\/?\s?(usdt?)?|ethereum)\b/i]];
export const symbolIn = t => NAMES.find(([, re]) => re.test(t))?.[0] || null;
export const fmt = (v, sym) => Number(v).toFixed(DIGITS[sym] ?? 2);
const kla = ms => new Date(ms).toLocaleString('en-GB', { timeZone: 'Africa/Kampala', weekday: 'short', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });

// Profit in dollars. Only for markets where 1 lot is the same at nearly every broker.
function dollars(t, move, price) {
  if (!(t.lots > 0)) return null;
  if (t.symbol === 'XAUUSD') return move * 100 * t.lots;
  if (t.symbol === 'EURUSD') return move * 100000 * t.lots;
  if (t.symbol === 'USDJPY') return move * 100000 * t.lots / price;
  return null;
}

// First time price touched SL or TP, from the scanner's candles. A level is only checked from the moment it was set.
function touched(t, m) {
  const c15 = m?.candles15 || [], from15 = c15.length ? c15[0][0] : Infinity;
  const bars = [...(m?.candles || []).filter(c => c[0] + 14400 <= from15).map(c => [c, 14400]), ...c15.map(c => [c, 900])];
  const at = x => Date.parse(x) / 1000, s = t.side === 'sell' ? -1 : 1;
  const slFrom = at(t.slAt || t.opened), tpFrom = at(t.tpAt || t.opened);
  for (const [[start, , h, l], len] of bars) {
    const sl = start >= slFrom && (s === 1 ? l <= t.sl : h >= t.sl), tp = t.tp && start >= tpFrom && (s === 1 ? h >= t.tp : l <= t.tp);
    if (sl || tp) return { what: sl && tp ? 'both' : sl ? 'sl' : 'tp', at: (start + len) * 1000 };
  }
  return null;
}

export function tradeFacts(t, q, m) {
  const s = t.side === 'sell' ? -1 : 1, risk = Math.abs(t.entry - (t.sl0 ?? t.sl)), closed = t.status === 'closed';
  const price = closed ? t.exit : q ? (s === 1 ? q.bid : q.ask) : m?.price;       // a buy closes at the bid, a sell at the ask
  if (!(price > 0)) return { ok: false };
  const move = s * (price - t.entry), r = risk > 0 ? move / risk : 0, money = dollars(t, move, price);
  const out = { ok: true, price, move, r, money, closed, live: !!q && !closed, stale: !!q?.t && Date.now() / 1000 - q.t > 1800 };
  if (closed) return out;
  out.toSl = s * (price - t.sl); out.toTp = t.tp ? s * (t.tp - price) : null;
  out.locked = s * (t.sl - t.entry) >= 0;                                        // stop at entry or better: no risk left
  out.hit = out.toSl <= 0 ? { what: 'sl', at: null } : out.toTp !== null && out.toTp <= 0 ? { what: 'tp', at: null } : touched(t, m);
  const last = m?.candles15?.at(-1); out.checkedTo = last ? (last[0] + 900) * 1000 : null;
  return out;
}

// The same facts as short plain sentences.
export function tradeText(t, f) {
  const n = v => fmt(v, t.symbol), name = `${t.symbol} ${t.side.toUpperCase()} from ${n(t.entry)}`;
  if (!f.ok) return `${name}: no price right now. Try again in a minute.`;
  const cash = f.money === null ? '' : ` (about ${f.money < 0 ? '-' : '+'}$${Math.abs(f.money).toFixed(2)})`;
  const res = Math.abs(f.r) < 0.05 ? 'about break-even' : `${f.move > 0 ? 'in profit' : 'in loss'} by ${n(Math.abs(f.move))}${cash}, ${Math.abs(f.r).toFixed(1)}x your risk`;
  if (f.closed) return `${name}: closed at ${n(t.exit)}, ${res}.`;
  const L = [`${name}: ${res}.`, `Price now ${n(f.price)}.`];
  if (f.hit) {
    const w = { sl: 'your SL', tp: 'your TP', both: 'both your SL and TP' }[f.hit.what];
    L.push(`Price has reached ${w}${f.hit.at ? ` (around ${kla(f.hit.at)})` : ''}. Check MT5: the trade is probably closed. If so, tap Close here.`);
  } else {
    L.push(`${n(f.toSl)} away from SL ${n(t.sl)}${f.toTp !== null ? `, ${n(f.toTp)} away from TP ${n(t.tp)}` : ', no TP set'}.`);
    if (f.locked) L.push('Your SL is at the entry or better, so the first risk is gone.');
  }
  if (f.stale) L.push('The market looks closed, so this is the last known price.');
  return L.join(' ');
}

// "sold gold at 3598 sl 3606 tp 3576 0.02 lots" -> a trade to confirm. Questions are never turned into trades.
export function parseTrade(text) {
  const t = String(text).replace(/(\d),(?=\d{3}(\D|$))/g, '$1');
  if (/\b(if|wait(ing)?|going (in|to)|will|want|plan(ning)?|looking|maybe|signal|find|send)\b/i.test(t)) return null;    // a plan, not a trade yet
  if (/\?|\b(should|can|could|would|what if|if i|shall|is it|do i|thinking|how|what|why|when|closed?|exit(ed)?)\b/i.test(t)) return null;
  const side = /\b(sell|sold|short(ed)?)\b/i.test(t) ? 'sell' : /\b(buy|bought|long)\b/i.test(t) ? 'buy' : null, symbol = symbolIn(t);
  if (!side || !symbol) return null;
  const N = '(\\d+(?:\\.\\d+)?)', g = re => { const x = new RegExp(re, 'i').exec(t); return x ? Number(x[1]) : null; };
  const sl = g(`\\b(?:sl|s\\/l|stop(?:\\s?loss)?)\\b[^\\d]{0,12}${N}`), tp = g(`\\b(?:tp\\s?1?|t\\/p|target|take\\s?profit)\\b[^\\d]{0,12}${N}`);
  const lots = g(`${N}\\s*lots?\\b`) ?? g(`\\blots?(?:\\s?size)?\\b[^\\d]{0,6}${N}`);
  let entry = g(`(?:\\bat\\b|@|\\bentry\\b|\\bfrom\\b)[^\\d]{0,8}${N}`);
  if (entry === null) entry = (t.match(/\d+(?:\.\d+)?/g) || []).map(Number).find(v => v !== sl && v !== tp && v !== lots) ?? null;
  return entry === null ? null : { symbol, side, entry, sl, tp, lots };
}

// "Can I sell gold at 3603, SL 3610, TP 3585?" -> a plan to check against the rules (needs side, market, entry and SL).
export function parsePlan(text) {
  const t = String(text).replace(/(\d),(?=\d{3}(\D|$))/g, '$1');
  if (/\b(sold|bought|my trade|already in)\b/i.test(t)) return null;
  const buy = /\b(buy|long)\b/i.test(t), sell = /\b(sell|short)\b/i.test(t), symbol = symbolIn(t); if (buy === sell || !symbol) return null;
  const N = '(\\d+(?:\\.\\d+)?)', g = re => { const x = new RegExp(re, 'i').exec(t); return x ? Number(x[1]) : null; };
  const sl = g(`\\b(?:sl|s\\/l|stop(?:\\s?loss)?)\\b[^\\d]{0,12}${N}`), tp = g(`\\b(?:tp\\s?2|tp|t\\/p|target|take\\s?profit)\\b[^\\d]{0,12}${N}`), entry = g(`(?:\\bat\\b|@|\\bentry\\b|\\bfrom\\b)[^\\d]{0,12}${N}`);
  return entry && sl ? { symbol, side: buy ? 'buy' : 'sell', entry, sl, tp } : null;
}

// Returns an error in plain words, or null when the trade makes sense.
export function checkTrade(t, isNew = true) {
  if (!DIGITS[t.symbol]) return 'Pick a market';
  if (t.side !== 'buy' && t.side !== 'sell') return 'Pick buy or sell';
  if (!(t.entry > 0)) return 'Type the entry price';
  if (!(t.sl > 0)) return 'Type the stop loss (SL)';
  if (t.tp !== null && !(t.tp > 0)) return 'The target (TP) is not a number';
  if (t.lots !== null && !(t.lots > 0 && t.lots <= 100)) return 'The lot size does not look right';
  const s = t.side === 'sell' ? -1 : 1;
  if (isNew && s * (t.entry - t.sl) <= 0) return `For a ${t.side}, the SL must be ${s === 1 ? 'below' : 'above'} the entry`;
  if (isNew && Math.abs(t.entry - t.sl) > t.entry * 0.3) return 'The SL is very far from the entry. Check the numbers';
  if (t.tp && s * (t.tp - t.entry) <= 0) return `For a ${t.side}, the TP must be ${s === 1 ? 'above' : 'below'} the entry`;
  return null;
}
