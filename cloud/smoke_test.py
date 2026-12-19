#!/usr/bin/env python3
"""
GOLD CRAWLER end-to-end smoke test. Prints PASS/FAIL for:
  A) live data for XAUUSD, USDJPY, BTCUSD, ETHUSD (daily, 4H and 15m candles + live quote)
  B) website: a wrong password is refused, then a real scan posted with the right one updates the dashboard
  C) Telegram: a test message reaches TELEGRAM_CHAT_ID
Needs the same environment as the scanner (TELEGRAM_*, VERCEL_WEBHOOK_URL, WEBHOOK_SECRET).
Exit code 0 only if every check passes. Sends no fake prices: B posts a real scan.
"""
import os
import sys
import time

import pandas as pd
import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cloud_tv_crawler as c  # noqa: E402

results = []


def check(name, fn):
    t = time.time()
    try:
        msg = fn()
        results.append((name, True, msg, time.time() - t))
    except Exception as e:
        results.append((name, False, f"{type(e).__name__}: {e}", time.time() - t))
    ok, msg = results[-1][1], results[-1][2]
    print(f"{'PASS' if ok else 'FAIL'}  {name}: {msg}", flush=True)


# ---------------------------------------------------------------- A) live data
def data_check(sym):
    def run():
        cfg = c.MARKETS[sym]
        d1, h4, m15, (bid, ask, qt), source = c.load_market(sym, cfg)
        now = pd.Timestamp.now(tz="UTC")
        assert len(d1) >= 60, f"only {len(d1)} daily candles"
        assert len(h4) >= c.LOOKBACK + 20, f"only {len(h4)} 4H candles"
        assert len(m15) >= 200, f"only {len(m15)} 15m candles"
        assert bid > 0 and ask >= bid, f"bad quote {bid}/{ask}"
        age_h = (now - m15.index[-1]).total_seconds() / 3600
        weekend_ok = not cfg["fx"] or now.weekday() < 5 or age_h < 72      # gold/forex close at weekends
        assert age_h < 2 or (cfg["fx"] and weekend_ok), f"newest 15m candle is {age_h:.1f} h old"
        d = cfg["digits"]
        return (f"price {(bid + ask) / 2:.{d}f}, spread {ask - bid:.{d}f}, candles 1D {len(d1)} / 4H {len(h4)} / 15m {len(m15)}, "
                f"newest 15m {m15.index[-1]:%a %H:%M} UTC, {source}")
    return run


for s in c.MARKETS:
    check(f"A data {s}", data_check(s))


# ---------------------------------------------------------------- B) website
url = os.getenv("VERCEL_WEBHOOK_URL", "").strip()
base = url.split("/api/")[0] if url else ""


def status():
    return requests.get(f"{base}/api/status", params={"smoke": time.time()}, timeout=20).json()


def web_auth():
    assert url and os.getenv("WEBHOOK_SECRET"), "VERCEL_WEBHOOK_URL or WEBHOOK_SECRET missing"
    r = requests.post(url, json={"events": []}, headers={"X-Webhook-Secret": "wrong-password"}, timeout=20)
    assert r.status_code == 401, f"expected 401 for a wrong password, got {r.status_code}"
    return "wrong password refused with 401"


def web_update():
    before = status().get("receivedAt")
    time.sleep(1)
    c.run_once(force_snapshot=True)                 # real scan, real prices
    t0 = time.time()
    while True:                                     # the site keeps its last read for up to 30 s
        after = status()
        got = after.get("receivedAt")
        if (got and got != before) or time.time() - t0 > 60:
            break
        time.sleep(5)
    assert got and got != before, f"dashboard not updated within 60 s (before {before}, after {got})"
    mk = after["snapshot"]["markets"]
    missing = [s for s in c.MARKETS if not mk.get(s, {}).get("available")]
    assert not missing, f"markets missing on the dashboard: {missing}"
    return f"dashboard updated {before} -> {got} (visible after {time.time() - t0:.0f} s); all 4 markets on it; {len(after.get('events', []))} events in the feed"


check("B website rejects a wrong password", web_auth)
check("B website updated by a real scan", web_update)


# ---------------------------------------------------------------- C) Telegram
def tg():
    tok, chat = os.getenv("TELEGRAM_BOT_TOKEN", "").strip(), os.getenv("TELEGRAM_CHAT_ID", "").strip()
    assert tok and chat, "TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID missing"
    passed = sum(1 for r in results if r[1])
    text = (f"<b>GOLD CRAWLER smoke test</b> ✅\n{passed} of {len(results)} checks passed before this message.\n"
            f"{pd.Timestamp.now(tz='Africa/Kampala'):%a %d %b %H:%M} Kampala")
    r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                      json=dict(chat_id=chat, text=text, parse_mode="HTML"), timeout=20)
    j = r.json()
    assert j.get("ok"), f"Telegram said: {j.get('description')}"
    return f"delivered to chat {chat} (message id {j['result']['message_id']})"


check("C Telegram message delivered", tg)

print("\n========== SUMMARY ==========")
for name, ok, msg, secs in results:
    print(f"{'PASS' if ok else 'FAIL'}  {name}  ({secs:.1f} s)")
failed = [r for r in results if not r[1]]
print(f"{len(results) - len(failed)} passed, {len(failed)} failed")
sys.exit(1 if failed else 0)
