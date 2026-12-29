/**
 * GOLD CRAWLER -> Google Sheets (optional live copy of the trade journal).
 *
 * Setup (once):
 *  1. Make a new Google Sheet. Extensions > Apps Script. Delete what is there, paste this whole file, click Save.
 *  2. Deploy > New deployment > type "Web app". Execute as: Me. Who has access: Anyone. Deploy, allow access.
 *  3. Copy the Web app URL (ends in /exec). Put it in Vercel: project gold-crawler > Settings > Environment Variables,
 *     name GOOGLE_SHEET_URL, then redeploy. Keep the URL private: anyone with it can write to this sheet.
 * The website then rewrites three tabs on every change: Signals, Weekly reports, Summary.
 */
function doPost(e) {
  var data = JSON.parse(e.postData.contents);
  var ss = SpreadsheetApp.getActiveSpreadsheet();
  var trades = (data.trades || []).sort(function (a, b) { return String(b.setup).localeCompare(String(a.setup)); });
  var reports = (data.reports || []).sort(function (a, b) { return String(b.week).localeCompare(String(a.week)); });

  write_(ss, 'Signals', ['Market', 'Engine', 'Side', 'Setup (UTC)', 'Entry', 'Stop', 'Target', 'Status', 'Filled (UTC)', 'Closed (UTC)', 'Exit', 'Result R'],
    trades.map(function (t) { return [t.symbol, t.engine === 'day' ? 'DAY TRADE' : t.engine === 'watch' ? 'SETUP WATCH' : 'CORE BUY', t.side, t.setup, t.entry, t.sl, t.tp, t.status, t.filled || '', t.closed || '', t.exit === null ? '' : t.exit, t.r === null ? '' : t.r]; }));
  write_(ss, 'Weekly reports', ['Week starting', 'Made ($)', 'Trades taken', 'Notes'],
    reports.map(function (r) { return [r.week, r.made, r.taken === null ? '' : r.taken, r.notes || '']; }));

  var now = new Date(), day = (now.getDay() + 6) % 7;
  var periods = [
    ['This week', new Date(now.getFullYear(), now.getMonth(), now.getDate() - day), new Date(8.64e15)],
    ['This month', new Date(now.getFullYear(), now.getMonth(), 1), new Date(8.64e15)],
    ['Last month', new Date(now.getFullYear(), now.getMonth() - 1, 1), new Date(now.getFullYear(), now.getMonth(), 1)],
    ['All', new Date(0), new Date(8.64e15)]];
  var rows = periods.map(function (p) {
    var inP = function (s) { var d = new Date(s); return d >= p[1] && d < p[2]; };
    var done = trades.filter(function (t) { return (t.status === 'won' || t.status === 'lost') && inP(t.closed || t.setup); });
    var R = done.map(function (t) { return Number(t.r) || 0; });
    var won = R.filter(function (x) { return x > 0; }), gw = sum_(won), gl = -sum_(R.filter(function (x) { return x <= 0; }));
    var reps = reports.filter(function (r) { var d = new Date(r.week + 'T00:00:00'); return d >= p[1] && d < p[2]; });
    return [p[0], trades.filter(function (t) { return inP(t.setup); }).length, done.length, won.length,
      done.length ? Math.round(won.length / done.length * 100) + '%' : '', Math.round(sum_(R) * 100) / 100,
      gl > 0 ? Math.round(gw / gl * 100) / 100 : (gw > 0 ? 'no losses' : ''), reps.length,
      Math.round(sum_(reps.map(function (r) { return r.made; })) * 100) / 100];
  });
  write_(ss, 'Summary', ['Period', 'Signals', 'Closed', 'Won', 'Win rate', 'Signal result (R)', 'Profit factor', 'Weeks reported', 'I made ($)'], rows);
  return ContentService.createTextOutput(JSON.stringify({ ok: true })).setMimeType(ContentService.MimeType.JSON);
}

function write_(ss, name, head, rows) {
  var sh = ss.getSheetByName(name) || ss.insertSheet(name);
  sh.clearContents();
  sh.getRange(1, 1, 1, head.length).setValues([head]).setFontWeight('bold');
  if (rows.length) sh.getRange(2, 1, rows.length, head.length).setValues(rows);
  sh.setFrozenRows(1);
}

function sum_(a) { return a.reduce(function (s, x) { return s + (Number(x) || 0); }, 0); }
