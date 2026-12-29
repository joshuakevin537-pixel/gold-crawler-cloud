// The user's rule sheet (supply and demand, 29 Dec 2026), checked in code. Every answer starts with TRADE, WAIT or NO TRADE.
// Not an endpoint. No AI in here: prices, lots and rules are all calculated.
import { fmt } from '../public/lib/trade.js';

const NEWS = 30 * 60e3, FRESH = 45 * 60e3, MAX_LOSSES = 2;
const day = t => new Date(t).toLocaleDateString('en-CA', { timeZone: 'Africa/Kampala' });
const hm = t => new Date(t).toLocaleString('en-GB', { timeZone: 'Africa/Kampala', hour: '2-digit', minute: '2-digit' });
export const dayLosses = (trades, now) => trades.filter(t => t.status === 'closed' && t.closed && day(t.closed) === day(now) && (t.exit - t.entry) * (t.side === 'sell' ? -1 : 1) < 0).length;

// Dollars lost on 1.00 lot. null where lot sizes differ between brokers.
const perLot = (sym, dist, price) => sym === 'XAUUSD' ? dist * 100 : sym === 'EURUSD' ? dist * 100000 : sym === 'USDJPY' ? dist * 100000 / price : null;
export function lotSize(sym, entry, sl, balance) {
  const usd = perLot(sym, Math.abs(entry - sl), entry);
  if (usd === null) return { ok: null, text: 'lot sizes for crypto differ by broker. Check the contract size in MT5' };
  const min = (usd / 100).toFixed(2);
  if (!(balance > 0)) return { ok: null, ask: true, text: `tell me your balance ("my balance is 500"). 0.01 lots risks $${min} here` };
  const lots = Math.floor(balance * 0.01 / usd * 100 + 1e-9) / 100;
  if (lots < 0.01) return { ok: false, text: `even 0.01 lots risks $${min}, more than 1% of $${balance} ($${(balance / 100).toFixed(2)})` };
  return { ok: true, lots, text: `${lots.toFixed(2)} lots risks $${(lots * usd).toFixed(2)} (1% of $${balance} is $${(balance / 100).toFixed(2)})` };
}

// [true pass | false fail | null unknown, text]
function filters(sym, m, q, { trades, now, scanned }) {
  const open = trades.filter(t => t.status === 'open'), lost = dayLosses(trades, now), spread = q ? q.ask - q.bid : m.spread;
  const near = (m.newsAt || []).find(([t]) => Math.abs(t * 1000 - now) <= NEWS), out = [];
  out.push([!open.length, open.length ? `You already have a trade open (${open.map(t => t.symbol).join(', ')})` : 'No other trade open in the app (a trade copied from a signal group counts too)']);
  out.push([lost < MAX_LOSSES, lost >= MAX_LOSSES ? `${lost} losses today: stop until tomorrow` : `${lost} of 2 losses used today`]);
  if (m.news) out.push(/unavailable/.test(m.newsText || '') ? [null, 'News calendar is offline: check it yourself first'] : [!near, near ? `Big news within 30 minutes: ${near[1]} at ${hm(near[0] * 1000)}` : 'No big news within 30 minutes']);
  if (spread > 0 && m.spreadLimit) out.push([spread <= m.spreadLimit, spread <= m.spreadLimit ? 'Spread is normal' : 'Spread is unusually wide']);
  if (m.thin) out.push([false, 'Holiday: the market is thin']);
  if (m.news && q?.t && now / 1000 - q.t > 1800) out.push([false, 'The market looks closed']);
  if (now - scanned > 100 * 60e3) out.push([null, `The last scan was at ${hm(scanned)}, so zones may be old`]);
  return out;
}
const list = rules => 'Rules:\n' + rules.map(([ok, t]) => `${ok === true ? '✅' : ok === false ? '❌' : '❓'} ${t}`).join('\n');
const biasLine = m => m.bias ? `Bias: 4H ${m.bias.h4}, 1H ${m.bias.h1}, 15M ${m.bias.m15}` : 'Bias: not scanned yet';
const zoneLine = (z, f) => `Zone: ${z.tf} ${z.zone || (z.side === 'sell' ? 'supply' : 'demand')} (${z.form}), near edge ${f(z.near)}, far edge ${f(z.far)}. ` +
  (z.ok === false ? 'Weak: against the 4H or 1H direction.' : 'Strong: fresh, price left it fast and broke the last ' + (z.side === 'sell' ? 'low' : 'high') + ', 4H agrees.');
const pairNote = sym => sym === 'USDJPY' ? '\n\nNote: this method only broke even on USDJPY in past tests. Go smaller.' : ['EURUSD', 'BTCUSD', 'ETHUSD'].includes(sym) ? `\n\nNote: this method lost on ${sym} in past tests. Go smaller or skip.` : '';
const say = (word, sym, parts) => `**${word}** · ${sym}\n\n` + parts.filter(Boolean).join('\n\n');

export function verdict(sym, m, q, ctx) {
  if (!m?.available) return say('NO TRADE', sym, ['There is no scan data for this market right now, so I cannot check the rules.']);
  if (!m.bias) return say('WAIT', sym, ['The new zone check has not run on this market yet. Ask again after the next scan.']);
  const f = v => fmt(v, sym), x = m.day, px = q ? (q.bid + q.ask) / 2 : m.price, rules = filters(sym, m, q, ctx), stop = () => rules.filter(r => r[0] === false);
  const plan = (side, e, sl, tp1, tp2, about) => `${side.toUpperCase()}\nENTRY: ${about}${f(e)}\nSL: ${f(sl)}\nTP1: ${f(tp1)}\nTP2: ${f(tp2)} (${(Math.abs(tp2 - e) / Math.abs(e - sl)).toFixed(1)}R)`;
  const zones = (m.sdZones || []).filter(z => z.ok && z.rr >= 2 && z.close), z = zones.find(v => v.touched) || zones[0], poc = (m.dayZones || [])[0];
  let late = '';
  if (x) {
    const s = x.side === 'sell' ? -1 : 1, e = q ? (s === 1 ? q.ask : q.bid) : px, best = (x.tp + 2 * x.sl) / 3, r = (x.tp - e) * s / ((e - x.sl) * s);     // best = worst price that still gives 2R
    const fresh = ctx.now - Date.parse(x.setup) <= FRESH && !x.hit1, near = Math.abs(e - x.entry) <= 0.25 * Math.abs(x.entry - x.sl) && (e - x.sl) * s > 0;
    if (fresh && near) {
      const lot = lotSize(sym, e, x.sl, ctx.balance), good = r >= 1.95;
      rules.unshift([true, `4H direction agrees with the ${x.side}`], [true, 'Price came back into the zone'], [true, 'A 15M candle closed as a rejection'], [true, 'SL is beyond the zone'],
        [good ? true : null, good ? `Target is ${r.toFixed(1)}R from the price now` : `Target is only ${r.toFixed(1)}R from the price now. Needs 2R`]);
      rules.push([lot.ok, 'Lots: ' + lot.text]);
      const bad = stop(), word = bad.length ? 'NO TRADE' : !good || lot.ask ? 'WAIT' : 'TRADE';
      return say(word, sym, [bad.length ? `Broken rule: ${bad.map(b => b[1]).join('. ')}.` : '', biasLine(m), x.engine === 'sd' ? zoneLine(x, f) : `Zone: ${x.tf} POC ${f(x.poc)} with a fair value gap.`,
        plan(x.side, x.entry, x.sl, x.tp1, x.tp, ''), lot.ok ? `Lot size: ${lot.text}.` : '', x.night && sym === 'XAUUSD' ? '🌙 Night trade: this method lost at night in past tests. Go smaller or skip.' : '', list(rules),
        'Next: ' + (bad.length ? 'leave this one.' : !good ? `enter only at ${f(best)} or ${s === 1 ? 'lower' : 'higher'}. Do not chase.` : lot.ask ? 'tell me your balance and I will finish the check.' : 'at TP1 close half and move the SL to your entry. Never move the SL further away.')]) + pairNote(sym);
    }
    late = `The last ${x.side} signal (entry ${f(x.entry)}, ${hm(x.setup)}) is too late to join. Never chase.`;
  }
  if (m.dayLosses >= MAX_LOSSES) rules.push([false, 'The scanner already had 2 losing signals on this market today']);
  const bad = stop();
  if (z) {
    const up = z.side === 'buy', lot = lotSize(sym, z.near, z.sl, ctx.balance); if (lot.ok === false) { rules.push([false, 'Lots: ' + lot.text]); bad.push(rules.at(-1)); } else rules.push([lot.ok, 'Lots: ' + lot.text]);
    rules.unshift([true, `4H direction agrees with a ${z.side}`], [z.touched || null, z.touched ? 'Price is in the zone' : `Price is not in the zone yet (${f(Math.abs(px - z.near))} away)`], [null, 'No 15M rejection close yet'], [true, `Target is ${z.rr.toFixed(1)}R from the zone edge`]);
    return say(bad.length ? 'NO TRADE' : 'WAIT', sym, [bad.length ? `Broken rule: ${bad.map(b => b[1]).join('. ')}.` : '', late, biasLine(m), zoneLine(z, f), 'Plan, not a signal yet:\n' + plan(z.side, z.near, z.sl, z.tp1, z.tp, 'about '), list(rules),
      `Next: ${z.touched ? '' : `price must ${up ? 'drop' : 'rise'} to ${f(z.near)}, then `}a 15M candle must close ${up ? 'above' : 'below'} ${f(z.near)}. A close ${up ? 'below' : 'above'} ${f(z.far)} means the zone failed.`]) + pairNote(sym);
  }
  const far = (m.sdZones || []).find(v => v.ok && v.rr >= 2), weak = far || (m.sdZones || [])[0];
  if (poc) rules.unshift([null, poc.touched ? 'No 15M close on the right side of the POC yet' : 'Price has not come back to the POC yet']);
  return say(poc && !bad.length ? 'WAIT' : 'NO TRADE', sym, [bad.length ? `Broken rule: ${bad.map(b => b[1]).join('. ')}.` : '', late, far ? `The nearest good zone is too far away for today (${f(Math.abs(px - far.near))} from the price).` : 'No fresh zone agrees with the 4H and 1H direction right now.', biasLine(m), weak ? zoneLine(weak, f) + (weak.ok && weak.rr < 2 ? ' But the target is under 2R.' : '') : '',
    poc ? `Your other method (POC): ${poc.tf} ${poc.side} at ${f(poc.poc)}, only after a 15M candle closes ${poc.side === 'sell' ? 'below' : 'above'} it. SL near ${f(poc.sl)}, TP1 near ${f(poc.tp1)}, TP2 near ${f(poc.tp)}.` : '', list(rules), poc && !bad.length ? `Next: ${poc.touched ? '' : `price must come back to ${f(poc.poc)}, then `}a 15M candle must close ${poc.side === 'sell' ? 'below' : 'above'} it.` : 'Next: wait. I check every 15 minutes and new signals go to your Telegram.']);
}

// The user's own idea: "can I sell gold at 3603, SL 3610, TP 3585?"
export function planCheck(p, m, q, ctx) {
  const sym = p.symbol; if (!m?.available || !m.bias) return verdict(sym, m, q, ctx);
  const f = v => fmt(v, sym), s = p.side === 'sell' ? -1 : 1, want = s === 1 ? 'bullish' : 'bearish', against = s === 1 ? 'bearish' : 'bullish', risk = Math.abs(p.entry - p.sl), rules = [], b = m.bias || {};
  rules.push([b.h4 === want && b.h1 !== against, `4H is ${b.h4 || 'unknown'} and 1H is ${b.h1 || 'unknown'}: ${b.h4 === want && b.h1 !== against ? 'agrees with' : 'does not agree with'} a ${p.side}`]);
  const slack = 0.1 * (m.atr || risk), z = (m.sdZones || []).find(v => v.side === p.side && (p.entry - v.near) * s <= slack && (p.entry - v.far) * s >= 0), kind = s === 1 ? 'demand' : 'supply';
  rules.push([!!z, z ? `Entry is in the ${z.tf} ${kind} zone ${f(z.near)} to ${f(z.far)}` : `Entry is not in a ${kind} zone I can see`]);
  if (z) rules.push([(p.sl - z.far) * s < 0, (p.sl - z.far) * s < 0 ? 'SL is beyond the zone' : `SL must be ${s === 1 ? 'below' : 'above'} ${f(z.far)}`]);
  const need = p.entry + s * 2 * risk, r = p.tp ? Math.abs(p.tp - p.entry) / risk : null;
  rules.push(r === null ? [null, `No target given. 2R is at ${f(need)}`] : [r >= 1.999, `Target is ${r.toFixed(1)}R${r >= 1.999 ? '' : `. 2R needs ${f(need)}`}`]);
  const lot = lotSize(sym, p.entry, p.sl, ctx.balance); rules.push(...filters(sym, m, q, ctx), [lot.ok, 'Lots: ' + lot.text], [null, 'Wait for a 15M candle to close as a rejection']);
  const bad = rules.filter(x => x[0] === false);
  return say(bad.length ? 'NO TRADE' : 'WAIT', sym, [bad.length ? `Broken rule${bad.length > 1 ? 's' : ''}: ${bad.map(x => x[1]).join('. ')}.` : 'Your plan fits the rules so far.', biasLine(m), `Your plan: ${p.side.toUpperCase()} ${f(p.entry)}, SL ${f(p.sl)}${p.tp ? `, TP ${f(p.tp)}` : ''}`, list(rules),
    'Next: ' + (bad.length ? 'do not take it like this.' : `price must be in the zone, and a 15M candle must close ${s === 1 ? 'above' : 'below'} ${f(z.near)}.`)]) + pairNote(sym);
}
