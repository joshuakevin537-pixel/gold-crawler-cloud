// Fresh candles for the charts and the chat, straight from the price feeds (nothing stored). Not an endpoint.
// Gold: Yahoo's futures are 10 minutes late, so the last minutes come from a real-time gold market and everything is moved to the live spot price
// (the same method as gold_live in cloud/cloud_tv_crawler.py).
import { liveQuotes } from './quotes.js';
const YH = { XAUUSD: 'GC=F', EURUSD: 'EURUSD=X', USDJPY: 'JPY=X' }, BN = { BTCUSD: 'BTCUSDT', ETHUSD: 'ETHUSDT' };
export const CANDLE_SYMBOLS = [...Object.keys(YH), ...Object.keys(BN)];
const get = async (url, ms = 7000) => { const r = await fetch(url, { headers: { 'user-agent': 'Mozilla/5.0' }, signal: AbortSignal.timeout(ms) }); if (!r.ok) throw new Error(r.status + ' ' + new URL(url).host); return r.json(); };
const kl = rows => rows.map(k => [Math.floor(k[0] / 1000), +k[1], +k[2], +k[3], +k[4]]).sort((a, b) => a[0] - b[0]);

export function group(rows, step) {
  const out = [];
  for (const [t, o, h, l, c] of rows) { const s = t - t % step, b = out.at(-1);
    if (b && b[0] === s) { b[2] = Math.max(b[2], h); b[3] = Math.min(b[3], l); b[4] = c; } else out.push([s, o, h, l, c]); }
  return out;
}
async function yahoo(sym, interval, range) {
  let err; for (const host of ['query2', 'query1']) try {
    const r = (await get(`https://${host}.finance.yahoo.com/v8/finance/chart/${sym}?interval=${interval}&range=${range}`)).chart.result[0], q = r.indicators.quote[0];
    return r.timestamp.map((t, i) => [t, q.open[i], q.high[i], q.low[i], q.close[i]]).filter(x => x.every(v => v !== null && v !== undefined));
  } catch (e) { err = e; }
  throw err;
}
async function goldMinutes() {
  const ways = [['Binance futures', async () => kl(await get('https://fapi.binance.com/fapi/v1/klines?symbol=XAUUSDT&interval=1m&limit=240', 3000))],
    ['Bybit', async () => kl((await get('https://api.bybit.com/v5/market/kline?category=linear&symbol=XAUUSDT&interval=1&limit=240', 3000)).result.list)],
    ['OKX', async () => kl((await get('https://www.okx.com/api/v5/market/candles?instId=XAU-USDT-SWAP&bar=1m&limit=240', 3000)).data)],
    ['Binance XAUT', async () => kl(await get('https://data-api.binance.vision/api/v3/klines?symbol=XAUTUSDT&interval=1m&limit=240', 3000))]];
  const all = ways.map(w => w[1]().catch(() => null));                // all asked at once; the best one that answers wins
  for (let i = 0; i < all.length; i++) { const v = await all[i]; if (v?.length >= 60 && Date.now() / 1000 - v.at(-1)[0] < 180) return [v, ways[i][0]]; }
  return [null, null];
}
const goldOpen = t => { const p = Object.fromEntries(new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', weekday: 'short', hour: 'numeric', hourCycle: 'h23' }).formatToParts(t * 1000).map(x => [x.type, x.value])), h = +p.hour, d = p.weekday;
  return !(h === 17 || d === 'Sat' || (d === 'Fri' && h >= 17) || (d === 'Sun' && h < 18)); };
const median = a => { const s = [...a].sort((x, y) => x - y), m = s.length >> 1; return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2; };

export function joinGold(m15, m1, ref, spot) {                       // pure, so it can be tested
  const have = m1.at(-1)[0], by = new Map(m1.map(x => [x[0], x[4]])), move = (rows, v) => rows.map(([t, ...p]) => [t, ...p.map(x => x + v)]);
  const gaps = ref ? ref.filter(x => by.has(x[0])).slice(-60).map(x => x[4] - by.get(x[0])) : [];
  if (gaps.length < 15) return { c: move(m15, spot - m1.at(-1)[4]), late: true };
  const off = spot - ref.at(-1)[4], cut = have - have % 900;
  return { c: [...move(m15.filter(x => x[0] < cut), off + median(gaps)), ...group(move(ref.filter(x => x[0] >= cut && goldOpen(x[0])), off), 900)], late: false };
}

export async function candles15(sym) {
  if (BN[sym]) { let err; for (const host of ['https://data-api.binance.vision', 'https://api.binance.com']) try { return { c: kl(await get(`${host}/api/v3/klines?symbol=${BN[sym]}&interval=15m&limit=288`)), src: 'Binance' }; } catch (e) { err = e; } throw err; }
  if (sym !== 'XAUUSD') return { c: group(await yahoo(YH[sym], '15m', '5d'), 900).slice(-288), src: 'Yahoo' };
  const [m15, m1, [ref, src], q] = await Promise.all([yahoo('GC=F', '15m', '5d').then(x => group(x, 900)), yahoo('GC=F', '1m', '1d'), goldMinutes(), liveQuotes(['XAUUSD'])]);
  if (!q.XAUUSD) throw new Error('no spot price');
  const j = joinGold(m15, m1, Date.now() / 1000 - q.XAUUSD.t < 180 ? ref : null, (q.XAUUSD.bid + q.XAUUSD.ask) / 2);
  return { c: j.c.slice(-288), src: j.late ? 'Yahoo, 10 minutes late' : 'Yahoo + ' + src, late: j.late };
}
