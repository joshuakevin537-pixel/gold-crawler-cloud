// GET /api/status : everything the dashboard shows (snapshot of the 4 markets with candles, last events).
// Written by /api/tv-webhook (cloud scanner). One cached read per 5 minutes keeps Vercel Blob use low.
import { readStore, hideMoney, isOwner, noCache } from './_store.js';

export default async function handler(req, res) {
  if (req.method !== 'GET') { res.setHeader('Allow', 'GET'); return res.status(405).end(); }
  const owner = isOwner(req);
  let store = await readStore();
  if (!owner) store = hideMoney(store);
  delete store.keys;
  noCache(res, owner);
  return res.status(200).json({ ...store, full: owner });
}
