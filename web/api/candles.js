// GET /api/candles?s=XAUUSD : the last 3 days of 15-minute candles, including the one still forming. Shared at the edge for 20 seconds.
import { candles15, CANDLE_SYMBOLS } from './_candles.js';
import { DIGITS } from '../public/lib/trade.js';
export const config = { maxDuration: 20 };
export default async function handler(req, res) {
  const s = String(req.query.s || ''); if (!CANDLE_SYMBOLS.includes(s)) return res.status(400).json({ error: 'unknown market' });
  try {
    const r = await candles15(s), d = DIGITS[s];
    res.setHeader('Cache-Control', 'public, max-age=0, s-maxage=20, stale-while-revalidate=20');
    return res.status(200).json({ s, src: r.src, late: !!r.late, at: Math.floor(Date.now() / 1000), c: r.c.map(([t, ...p]) => [t, ...p.map(v => +v.toFixed(d))]) });
  } catch (e) { console.error('candles', s, e.message); res.setHeader('Cache-Control', 'no-store'); return res.status(502).json({ error: 'price feed did not answer' }); }
}
