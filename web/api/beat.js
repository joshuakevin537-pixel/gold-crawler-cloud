// GET /api/beat : when the scanner last finished. Asked here (shared for a minute) because GitHub limits how often phones on one network may ask.
const URL_ = 'https://api.github.com/repos/joshuakevin537-pixel/gold-crawler-cloud/actions/workflows/crawler.yml/runs?per_page=1&status=success';
let last = null;
export default async function handler(req, res) {
  try { const r = await fetch(URL_, { headers: { 'user-agent': 'gold-crawler' }, signal: AbortSignal.timeout(5000) }); if (r.ok) last = (await r.json()).workflow_runs?.[0]?.updated_at || last; } catch { }
  res.setHeader('Cache-Control', 'public, max-age=0, s-maxage=90, stale-while-revalidate=60');
  return res.status(200).json({ scanAt: last });
}
