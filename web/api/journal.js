// /api/journal : the trade journal.
// GET  -> { trades:[...], since } for everyone (signal results are public on this site anyway).
//         With header X-Journal-Key = JOURNAL_KEY also { reports:[...] } (your own money: private).
// POST -> add or change a weekly report: { week:"YYYY-MM-DD" (Monday), made:number, taken:number, notes:string }
//         or delete one: { delete:"YYYY-MM-DD" }. Needs X-Journal-Key.
import { timingSafeEqual } from 'node:crypto';
import { readJournal, writeJournal, readBody } from './_store.js';

const same = (a, b) => { const x = Buffer.from(String(a || '')), y = Buffer.from(String(b || ''));
  return x.length > 0 && x.length === y.length && timingSafeEqual(x, y); };
const isDay = s => /^\d{4}-\d{2}-\d{2}$/.test(s) && !isNaN(new Date(s + 'T00:00:00Z'));

export default async function handler(req, res) {
  res.setHeader('Cache-Control', 'private, no-store');
  const key = process.env.JOURNAL_KEY;
  const ok = !!key && same(req.headers['x-journal-key'], key);
  if (req.method === 'GET') {
    const j = await readJournal();
    const out = { trades: Object.values(j.trades).sort((a, b) => b.setup.localeCompare(a.setup)), since: j.since, unlocked: ok };
    if (ok) out.reports = Object.values(j.reports).sort((a, b) => b.week.localeCompare(a.week));
    return res.status(200).json(out);
  }
  if (req.method !== 'POST') { res.setHeader('Allow', 'GET, POST'); return res.status(405).json({ ok: false }); }
  if (!ok) return res.status(401).json({ ok: false, error: 'wrong password' });
  let b; try { b = await readBody(req); } catch { return res.status(400).json({ ok: false, error: 'bad json' }); }
  const j = await readJournal();
  if (b.check) return res.status(200).json({ ok: true });
  if (b.delete) { if (!isDay(b.delete)) return res.status(400).json({ ok: false, error: 'bad week' }); delete j.reports[b.delete]; }
  else {
    if (!isDay(b.week)) return res.status(400).json({ ok: false, error: 'Pick the week' });
    const made = Number(b.made); if (!isFinite(made) || Math.abs(made) > 1e9) return res.status(400).json({ ok: false, error: 'Amount must be a number' });
    const taken = b.taken === '' || b.taken === undefined ? null : Math.max(0, Math.round(Number(b.taken)) || 0);
    j.reports[b.week] = { week: b.week, made: Math.round(made * 100) / 100, taken, notes: String(b.notes || '').slice(0, 500), saved: new Date().toISOString() };
  }
  if (Object.keys(j.reports).length > 600) return res.status(400).json({ ok: false, error: 'too many reports' });
  await writeJournal(j);
  return res.status(200).json({ ok: true, reports: Object.values(j.reports).sort((a, b) => b.week.localeCompare(a.week)) });
}
