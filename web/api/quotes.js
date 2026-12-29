// GET /api/quotes : live bid/ask for the five markets (no storage used; shared for 2 s at the edge).
// Spot gold, EURUSD and USDJPY from Swissquote's public feed, Bitcoin and Ethereum from Binance's public market data.
const SQ = { XAUUSD: 'XAU/USD', EURUSD: 'EUR/USD', USDJPY: 'USD/JPY' };
const BN = { BTCUSD: 'BTCUSDT', ETHUSD: 'ETHUSDT' };
const get = async url => { const r = await fetch(url, { signal: AbortSignal.timeout(6000) }); if (!r.ok) throw new Error(r.status); return r.json(); };

async function swiss(pair) {
  const j = await get('https://forex-data-feed.swissquote.com/public-quotes/bboquotes/instrument/' + pair);
  let best = null, ts = 0;
  for (const row of j) { ts = Math.max(ts, row.ts);
    for (const p of row.spreadProfilePrices) if (!best || p.ask - p.bid < best.ask - best.bid) best = p; }
  return { bid: best.bid, ask: best.ask, t: Math.round(ts / 1000) };
}
async function binance(sym) {
  for (const host of ['https://data-api.binance.vision', 'https://api.binance.com']) {
    try { const j = await get(`${host}/api/v3/ticker/bookTicker?symbol=${sym}`);
      return { bid: +j.bidPrice, ask: +j.askPrice, t: Math.round(Date.now() / 1000) }; } catch { }
  }
  throw new Error('binance');
}

export async function liveQuotes(only) {
  const out = {}, want = ([k]) => !only || only.includes(k);
  await Promise.all([
    ...Object.entries(SQ).filter(want).map(async ([k, p]) => { try { out[k] = await swiss(p); } catch { out[k] = null; } }),
    ...Object.entries(BN).filter(want).map(async ([k, p]) => { try { out[k] = await binance(p); } catch { out[k] = null; } }),
  ]);
  return out;
}

export default async function handler(req, res) {
  const out = await liveQuotes(req.query?.fx ? Object.keys(SQ) : null);     // ?fx=1: gold and forex only (the page streams crypto itself)
  res.setHeader('Cache-Control', 'public, max-age=0, s-maxage=2');
  return res.status(200).json(out);
}
