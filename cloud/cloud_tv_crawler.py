#!/usr/bin/env python3
"""
GOLD CRAWLER cloud scanner: signals only, no broker, no MT5.

Rules (the tested GOLD CRAWLER buys, same as gold_crawler_tv.pine):
  1D  plans:    only buy when the last closed daily close is above its 50-day EMA.
  4H  signals:  a closed 4-hour candle closes above the highest high of the 100 candles before it.
  15m executes: a BUY LIMIT waits at that broken level for 24 hours.
                Stop = level - 1.0 x ATR(14, 4H). After the fill the stop trails 1.5 x ATR
                behind the best 4-hour close. No fixed target: "TP" is a 2R reference only.
  Optional:     CONFIRM_30M=1 -> after the level is touched, buy on a 30-minute close back above it.
  News filter:  XAUUSD and USDJPY, 15 minutes either side of high-impact USD (and JPY) news.

Every run it re-builds the last ~6 weeks of setups from the candles, so it needs no memory of its own.
New events (setup, fill, stop raised, exit, expiry) are sent ONCE: the website (/api/tv-webhook)
remembers which ones it has seen, and a small local file (.crawler_state.json) is the backup.

Environment:
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID   Telegram bot (optional)
  VERCEL_WEBHOOK_URL                     e.g. https://gold-crawler-live.vercel.app/api/tv-webhook
  WEBHOOK_SECRET                         same value as on Vercel
  CONFIRM_30M=1                          use the 30-minute confirmation entry
  DRY_RUN=1                              print what would be sent, send nothing
"""
import json
import math
import os
import sys
import time
import datetime as dt
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests

# ---------------------------------------------------------------- settings (tested values)
LOOKBACK = 100          # 4H candles for the breakout level
ATR_LEN = 14
LEVEL_STOP_ATR = 1.0    # stop below the broken level, in 4H ATRs
TRAIL_ATR = 1.5         # trailing distance behind the best 4H close
EMA_LEN = 50            # daily trend filter
ENTRY_HOURS = 24        # buy limit lifetime
TP_R = 2.0              # reference target only (the strategy trails)
NEWS_MIN = 15
ALERT_HOURS = 3         # only events newer than this go to Telegram (older ones are history)
CONFIRM_30M = os.getenv("CONFIRM_30M", "0") == "1"
DRY_RUN = os.getenv("DRY_RUN", "0") == "1"
STATE_FILE = os.getenv("STATE_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), ".crawler_state.json"))

MARKETS = {
    "XAUUSD": dict(name="Gold", digits=2, news=("USD",), yahoo="GC=F", spot="XAU/USD", fx=True, max_spread=1.0),
    "USDJPY": dict(name="Dollar / Yen", digits=3, news=("USD", "JPY"), yahoo="JPY=X", spot="USD/JPY", fx=True),
    "BTCUSD": dict(name="Bitcoin", digits=2, news=(), binance="BTCUSDT", yahoo="BTC-USD", fx=False),
    "ETHUSD": dict(name="Ethereum", digits=2, news=(), binance="ETHUSDT", yahoo="ETH-USD", fx=False),
}
NY = ZoneInfo("America/New_York")
KLA = ZoneInfo("Africa/Kampala")
UA = {"User-Agent": "Mozilla/5.0 (GOLD CRAWLER signal scanner)"}
S = requests.Session()
S.headers.update(UA)
_cache = {}


def log(*a):
    print(dt.datetime.now(dt.timezone.utc).strftime("%H:%M:%S"), *a, flush=True)


def cached(key, ttl, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    val = fn()
    _cache[key] = (time.time(), val)
    return val


# ---------------------------------------------------------------- data
def yahoo(sym, interval, rng):
    last = None
    for host in ("query2", "query1"):
        try:
            r = S.get(f"https://{host}.finance.yahoo.com/v8/finance/chart/{sym}",
                      params=dict(interval=interval, range=rng), timeout=25)
            j = r.json()["chart"]["result"][0]
            q = j["indicators"]["quote"][0]
            df = pd.DataFrame({"o": q["open"], "h": q["high"], "l": q["low"], "c": q["close"],
                               "v": q.get("volume") or [0] * len(j["timestamp"])},
                              index=pd.to_datetime(j["timestamp"], unit="s", utc=True)).dropna(subset=["o", "h", "l", "c"])
            df["v"] = df["v"].fillna(0)
            return df[~df.index.duplicated(keep="last")].sort_index()
        except Exception as e:  # try the other host
            last = e
    raise RuntimeError(f"Yahoo {sym} {interval}: {last}")


def binance(sym, interval, pages=1):
    rows, end = [], None
    for _ in range(pages):
        p = dict(symbol=sym, interval=interval, limit=1000)
        if end:
            p["endTime"] = end
        got = None
        for host in ("https://data-api.binance.vision", "https://api.binance.com"):
            try:
                r = S.get(host + "/api/v3/klines", params=p, timeout=20)
                if r.status_code == 200:
                    got = r.json()
                    break
            except Exception:
                pass
        if not got:
            raise RuntimeError(f"Binance {sym} {interval} unavailable")
        rows = got + rows
        end = got[0][0] - 1
        if len(got) < 1000:
            break
    df = pd.DataFrame([[k[0], float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5])] for k in rows],
                      columns=["t", "o", "h", "l", "c", "v"])
    df.index = pd.to_datetime(df.pop("t"), unit="ms", utc=True)
    return df[~df.index.duplicated(keep="last")].sort_index()


def resample_ny(h1, hours):
    """Group 1-hour candles into 4H or 1D candles that start at 17:00 New York (TradingView forex/gold sessions)."""
    local = h1.index.tz_convert(NY).tz_localize(None)
    shifted = local - pd.Timedelta(hours=17)
    start = (shifted.floor(f"{hours}h") if hours < 24 else shifted.floor("1D")) + pd.Timedelta(hours=17)
    g = h1.groupby(start)
    out = pd.DataFrame({"o": g["o"].first(), "h": g["h"].max(), "l": g["l"].min(), "c": g["c"].last(), "v": g["v"].sum()})
    out.index = pd.DatetimeIndex(out.index).tz_localize(NY, ambiguous=False, nonexistent="shift_forward").tz_convert("UTC")
    return out.sort_index()


def spot_quote(pair):
    """Live bid/ask from Swissquote's public feed (spot gold and forex)."""
    j = S.get("https://forex-data-feed.swissquote.com/public-quotes/bboquotes/instrument/" + pair, timeout=15).json()
    best = min((sp for row in j for sp in row["spreadProfilePrices"]), key=lambda sp: sp["ask"] - sp["bid"])
    return best["bid"], best["ask"], max(row["ts"] for row in j) / 1000


def crypto_quote(sym):
    for host in ("https://data-api.binance.vision", "https://api.binance.com"):
        try:
            j = S.get(host + "/api/v3/ticker/bookTicker", params=dict(symbol=sym), timeout=15).json()
            return float(j["bidPrice"]), float(j["askPrice"]), time.time()
        except Exception:
            pass
    raise RuntimeError("no crypto quote")


def load_market(sym, cfg):
    """Returns (d1, h4, m15, quote, source). Candle index = candle OPEN time in UTC."""
    if cfg["fx"]:
        h1 = cached(sym + "h1", 600, lambda: yahoo(cfg["yahoo"], "1h", "730d"))
        m15 = cached(sym + "m15", 50, lambda: yahoo(cfg["yahoo"], "15m", "60d"))
        h4, d1 = resample_ny(h1, 4), resample_ny(h1, 24)
        source = "Yahoo " + cfg["yahoo"]
        try:
            bid, ask, qt = spot_quote(cfg["spot"])
        except Exception:
            bid = ask = float(m15["c"].iloc[-1]); qt = m15.index[-1].timestamp()
        if sym == "XAUUSD":
            # Yahoo only has COMEX gold futures (GC=F), which trade above spot. Shift every candle by
            # today's gap so the levels match spot XAUUSD (TradingView / your broker) within a few dollars.
            basis = (bid + ask) / 2 - float(m15["c"].iloc[-1])
            if abs(basis) < 0.05 * float(m15["c"].iloc[-1]):
                for df in (d1, h4, m15):
                    df[["o", "h", "l", "c"]] += basis
                source += f" shifted {basis:+.2f} to spot"
    else:
        try:
            d1 = cached(sym + "d1", 600, lambda: binance(cfg["binance"], "1d"))
            h4 = cached(sym + "h4", 300, lambda: binance(cfg["binance"], "4h"))
            m15 = cached(sym + "m15", 50, lambda: binance(cfg["binance"], "15m", pages=4))
            source = "Binance " + cfg["binance"]
            bid, ask, qt = crypto_quote(cfg["binance"])
        except Exception as e:
            log(sym, "Binance failed, using Yahoo:", e)
            d1 = yahoo(cfg["yahoo"], "1d", "5y")
            h4 = yahoo(cfg["yahoo"], "1h", "730d").resample("4h", origin="epoch").agg(
                {"o": "first", "h": "max", "l": "min", "c": "last", "v": "sum"}).dropna()
            m15 = yahoo(cfg["yahoo"], "15m", "60d")
            source = "Yahoo " + cfg["yahoo"]
            bid = ask = float(m15["c"].iloc[-1]); qt = time.time()
    return d1, h4, m15, (bid, ask, qt), source


# ---------------------------------------------------------------- indicators
def wilder_atr(df, n=ATR_LEN):
    pc = df["c"].shift(1)
    tr = pd.concat([df["h"] - df["l"], (df["h"] - pc).abs(), (df["l"] - pc).abs()], axis=1).max(axis=1)
    tr.iloc[0] = df["h"].iloc[0] - df["l"].iloc[0]
    atr = np.full(len(tr), np.nan)
    if len(tr) > n:
        atr[n - 1] = tr.iloc[:n].mean()
        for i in range(n, len(tr)):
            atr[i] = (atr[i - 1] * (n - 1) + tr.iloc[i]) / n
    return pd.Series(atr, index=df.index)


def closed(df, minutes, now):
    return df[df.index + pd.Timedelta(minutes=minutes) <= now]


# ---------------------------------------------------------------- news
def news_events():
    def get():
        try:
            r = S.get("https://nfs.faireconomy.media/ff_calendar_thisweek.json", timeout=15)
            out = []
            for e in r.json():
                if e.get("impact") == "High":
                    out.append((pd.Timestamp(e["date"]).tz_convert("UTC"), e.get("country", ""), e.get("title", "")))
            return out
        except Exception as e:
            log("news calendar unavailable:", e)
            return None
    return cached("news", 900, get)


def news_block(cfg, t, news):
    """The high-impact event within NEWS_MIN minutes of time t, or None."""
    if not cfg["news"] or not news:
        return None
    for when, cur, title in news:
        if cur in cfg["news"] and abs((when - t).total_seconds()) <= NEWS_MIN * 60:
            return when, cur, title
    return None


# ---------------------------------------------------------------- the strategy, candle by candle
def simulate(sym, cfg, d1, h4, m15, now, news):
    """Re-plays the rules over the 15m history. Returns (events, history, live_state)."""
    d = cfg["digits"]
    h4 = closed(h4, 240, now).copy()
    d1 = closed(d1, 1440, now).copy()
    h4["atr"] = wilder_atr(h4)
    h4["hh"] = h4["h"].rolling(LOOKBACK).max().shift(1)        # highest high of the 100 candles BEFORE this one
    h4["close_t"] = h4.index + pd.Timedelta(hours=4)
    d1["ema"] = d1["c"].ewm(span=EMA_LEN, adjust=False).mean()
    d1["close_t"] = d1.index + pd.Timedelta(days=1)
    m15 = closed(m15, 15, now)

    def trend_up(t):
        done = d1[d1["close_t"] <= t]
        if len(done) < EMA_LEN:
            return None
        return bool(done["c"].iloc[-1] > done["ema"].iloc[-1])

    events, history = [], []
    pending = pos = None
    start = m15.index[0]
    bars4 = h4[h4["close_t"] > start]
    j4 = 0

    def ev(kind, t, text, **data):
        key = f"{sym}:{kind}:{int(data.get('setup', t).timestamp())}:{int(t.timestamp())}"
        events.append(dict(key=key, symbol=sym, type=kind, t=t.isoformat(), text=text,
                           data={k: (v.isoformat() if isinstance(v, pd.Timestamp) else v) for k, v in data.items()}))

    def on_4h(row):
        nonlocal pending, pos
        t = row.close_t
        if pos:
            pos["best"] = max(pos["best"], row.c)
            new_sl = round(pos["best"] - TRAIL_ATR * row.atr, d)
            if new_sl > pos["sl"]:
                pos["sl"] = new_sl
                ev("trail", t, f"Stop raised to {new_sl:.{d}f} (best 4H close {pos['best']:.{d}f} - {TRAIL_ATR} ATR).",
                   setup=pos["setup"], entry=pos["entry"], sl=new_sl)
            return
        if math.isnan(row.hh) or math.isnan(row.atr) or row.c <= row.hh:
            return
        up = trend_up(t)
        if not up:
            ev("skip", t, f"4H close {row.c:.{d}f} broke the 100-candle high {row.hh:.{d}f}, but the daily trend is "
                          f"{'DOWN' if up is False else 'unknown'}. No buy.", setup=t, level=round(row.hh, d))
            return
        level = round(row.hh, d)
        sl = round(level - LEVEL_STOP_ATR * row.atr, d)
        tp = round(level + TP_R * (level - sl), d)
        if pending:                                   # a newer breakout replaces an unfilled buy limit
            history[-1]["status"] = "replaced"
        pending = dict(setup=t, level=level, sl=sl, tp=tp, atr=row.atr, end=t + pd.Timedelta(hours=ENTRY_HOURS),
                       touched=False, close4=row.c)
        history.append(dict(setup=t, entry=level, sl=sl, tp=tp, status="waiting", r=None))
        ev("signal", t, f"BUY LIMIT setup: 4H close {row.c:.{d}f} broke the 100-candle high {level:.{d}f}.",
           setup=t, entry=level, sl=sl, tp=tp, atr=round(row.atr, d), close4=round(row.c, d), expires=pending["end"])

    def fill(t, price):
        nonlocal pending, pos
        pos = dict(setup=pending["setup"], entry=round(price, d), sl=pending["sl"], sl0=pending["sl"], best=price,
                   tp=pending["tp"], t=t)
        history[-1].update(status="open", entry=pos["entry"], filled=t)
        ev("fill", t, f"BUY LIMIT FILLED at {pos['entry']:.{d}f}. Stop {pos['sl']:.{d}f}; it will trail.",
           setup=pos["setup"], entry=pos["entry"], sl=pos["sl"], tp=pos["tp"])
        pending = None

    for t, b in m15.iterrows():
        while j4 < len(bars4) and bars4["close_t"].iloc[j4] <= t:
            on_4h(bars4.iloc[j4]); j4 += 1
        if pending and t >= pending["end"]:
            history[-1]["status"] = "expired"
            ev("expired", pending["end"], f"Buy limit {pending['level']:.{d}f} not filled in {ENTRY_HOURS} h. Cancelled.",
               setup=pending["setup"])
            pending = None
        if pending and t >= pending["setup"] and not news_block(cfg, t, news):
            if not CONFIRM_30M and b.l <= pending["level"]:
                fill(t, min(b.o, pending["level"]))
            elif CONFIRM_30M:
                if b.l <= pending["level"]:
                    pending["touched"] = True
                if pending["touched"] and t.minute % 30 == 15 and b.c > pending["level"]:
                    fill(t + pd.Timedelta(minutes=15), b.c)
                    continue
        if pos and t >= pos["t"] and b.l <= pos["sl"]:
            px = round(min(b.o, pos["sl"]), d) if t > pos["t"] else pos["sl"]
            r = (px - pos["entry"]) / (pos["entry"] - pos["sl0"])
            how = "STOP-LOSS HIT" if px < pos["entry"] else "TRAILING STOP HIT (profit locked)"
            history[-1].update(status="won" if r > 0 else "lost", r=round(r, 2), exit=px, closed=t)
            ev("exit", t, f"{how} at {px:.{d}f}: {r:+.2f}R.", setup=pos["setup"], entry=pos["entry"], exit=px, r=round(r, 2))
            pos = None
    while j4 < len(bars4):
        on_4h(bars4.iloc[j4]); j4 += 1
    if pending and now >= pending["end"]:
        history[-1]["status"] = "expired"
        ev("expired", pending["end"], f"Buy limit {pending['level']:.{d}f} not filled in {ENTRY_HOURS} h. Cancelled.",
           setup=pending["setup"])
        pending = None

    last = h4.iloc[-1]
    live = dict(pending=pending, pos=pos, trend=trend_up(now),
                next_level=round(float(h4["h"].iloc[-LOOKBACK:].max()), d),
                atr=float(last.atr), h4=h4, m15=m15)
    return events, history, live


# ---------------------------------------------------------------- telemetry
def session_vwap(m15, now):
    day = now.normalize()
    s = m15[m15.index >= day]
    if s.empty or s["v"].sum() <= 0:
        return None
    tp = (s["h"] + s["l"] + s["c"]) / 3
    return float((tp * s["v"]).sum() / s["v"].sum())


def volume_ratio(h4):
    v = h4["v"].iloc[-21:]
    if len(v) < 21 or v.iloc[:20].mean() <= 0:
        return None
    return float(v.iloc[-1] / v.iloc[:20].mean())


def session_name(now):
    if now.weekday() >= 5:
        return "Weekend"
    h = now.hour
    return "Asia" if h < 7 else "London" if h < 12 else "London + New York" if h < 16 else "New York" if h < 21 else "Late"


# ---------------------------------------------------------------- outputs
def kla(t):
    return pd.Timestamp(t).tz_convert(KLA).strftime("%a %d %b %H:%M")


def telegram_card(e, m):
    d = MARKETS[e["symbol"]]["digits"]
    x = e["data"]
    f = lambda v: f"{v:,.{d}f}"
    head = f"<b>GOLD CRAWLER · {e['symbol']}</b> ({MARKETS[e['symbol']]['name']})\n"
    tele = ""
    if m:
        bits = []
        if m.get("vwap"):
            bits.append(f"VWAP {f(m['vwap'])} ({'above' if m['price'] >= m['vwap'] else 'below'})")
        if m.get("volRatio"):
            bits.append(f"Vol {m['volRatio']:.1f}x")
        bits.append("News: " + (m.get("newsText") or "off (crypto)"))
        tele = "\n<i>" + " · ".join(bits) + "</i>"
    if e["type"] == "signal":
        risk = x["entry"] - x["sl"]
        return (head + "🟡 <b>NEW BUY LIMIT SETUP</b>\n"
                f"Entry (buy limit): <b>{f(x['entry'])}</b>\n"
                f"Stop-loss: <b>{f(x['sl'])}</b>  (risk {f(risk)})\n"
                f"Take-profit: {f(x['tp'])}  <i>(2R reference; the tested exit is a trailing stop)</i>\n"
                f"Valid until: {kla(x['expires'])} Kampala\n"
                f"Why: 4H close {f(x['close4'])} broke the 100-candle high; daily trend UP.{tele}\n"
                "Check it on your TradingView chart first. Not financial advice.")
    icon = {"fill": "🔵", "exit": "🟢" if x.get("r", 0) > 0 else "🔴", "trail": "⬆️", "expired": "⚪"}.get(e["type"], "•")
    return head + f"{icon} {e['text']}\n{kla(e['t'])} Kampala{tele if e['type'] == 'fill' else ''}"


def send_telegram(text):
    tok, chat = os.getenv("TELEGRAM_BOT_TOKEN", "").strip(), os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not tok or not chat:
        return False
    try:
        r = S.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                   json=dict(chat_id=chat, text=text, parse_mode="HTML", disable_web_page_preview=True), timeout=15)
        if r.status_code != 200:
            log("Telegram refused:", r.status_code, r.text[:200])
        return r.status_code == 200
    except Exception as e:
        log("Telegram error:", type(e).__name__)
        return False


def post_webhook(payload):
    url, secret = os.getenv("VERCEL_WEBHOOK_URL", "").strip(), os.getenv("WEBHOOK_SECRET", "").strip()
    if not url or not secret:
        return None
    for attempt in range(3):
        try:
            r = S.post(url, json=payload, headers={"X-Webhook-Secret": secret}, timeout=30)
            if r.status_code == 200:
                return r.json()
            log("website answered", r.status_code, r.text[:200])
            if r.status_code in (400, 401, 403):
                return None
        except Exception as e:
            log("website error:", type(e).__name__)
        time.sleep(3 * (attempt + 1))
    return None


def load_state():
    try:
        with open(STATE_FILE) as fh:
            return json.load(fh)
    except Exception:
        return {}


def save_state(st):
    try:
        with open(STATE_FILE, "w") as fh:
            json.dump(st, fh)
    except Exception as e:
        log("could not save state:", e)


# ---------------------------------------------------------------- core-purpose health watchdog
HEALTH_REPEAT_HOURS = 3      # while something stays broken, remind at most every 3 hours


def health_check(markets, posted, reply, snap_sent, now):
    """Checks the things the system exists for. Returns a list of problems (empty = healthy)."""
    problems = []
    url = os.getenv("VERCEL_WEBHOOK_URL", "").strip()
    base = url.split("/api/")[0] if url else ""

    # 1. the scanner's own data: every market fetched, sane prices, fresh candles
    for sym, m in markets.items():
        if not m.get("available"):
            problems.append(f"{sym}: price data failed ({m.get('error', 'unknown')[:120]})")
            continue
        if not m.get("price") or m["price"] <= 0:
            problems.append(f"{sym}: no valid price")
        last15 = (m.get("candles15") or [[0]])[-1][0]
        age_h = (now.timestamp() - last15) / 3600 - 0.25
        quote_fresh = m.get("quoteAge", 10 ** 9) < 1800
        # gold and USDJPY close at weekends and holidays: stale candles are only a problem while the live quote moves
        if age_h > 2 and (not MARKETS[sym]["fx"] or quote_fresh):
            problems.append(f"{sym}: newest 15m candle is {age_h:.1f} h old while the market is open")

    if not base:
        problems.append("VERCEL_WEBHOOK_URL is not set: cannot check the website")
        return problems
    if posted and reply is None:
        problems.append("the website did not accept this scan's update (/api/tv-webhook)")

    # 2. the page itself (what you open on your phone)
    try:
        r = S.get(base + "/", timeout=20)
        if r.status_code != 200:
            problems.append(f"website page answered HTTP {r.status_code}")
        else:
            page = r.text
            if 'id="markets"' not in page:
                problems.append("website page is missing the market cards")
            libs = [s for s in __import__("re").findall(r'<script src="([^"]+)"', page)]
            for src in libs:
                lr = S.get(src if src.startswith("http") else base + src, timeout=20)
                if lr.status_code != 200 or len(lr.content) < 10000:
                    problems.append(f"chart library {src} answered HTTP {lr.status_code}: page would hang on 'Connecting…'")
    except Exception as e:
        problems.append(f"website page unreachable ({type(e).__name__})")

    # 3. the data API behind the page: 4 markets with prices, recent "last scan"
    try:
        st, t0 = None, time.time()
        while True:
            # right after an hourly save: bypass the CDN with a new address each try; otherwise use the cached page data
            params = {"hc": f"{time.time():.3f}"} if snap_sent else None
            st = S.get(base + "/api/status", params=params, timeout=20).json()
            got = st.get("receivedAt")
            age_min = (now - pd.Timestamp(got)).total_seconds() / 60 if got else 10 ** 6
            if not snap_sent or age_min < 3 or time.time() - t0 > 45:
                break
            time.sleep(5)
        if snap_sent and age_min >= 3:
            problems.append(f"'Last scan' did not update: the website still shows data from {got}")
        elif age_min > 75:
            problems.append(f"website data is {age_min:.0f} min old (should refresh at least hourly)")
        wm = (st.get("snapshot") or {}).get("markets") or {}
        for sym in MARKETS:
            m = wm.get(sym) or {}
            if not m.get("available") or not m.get("price"):
                problems.append(f"{sym} card has no live data on the website")
            elif len(m.get("candles") or []) < 50:
                problems.append(f"{sym} chart has only {len(m.get('candles') or [])} candles on the website")
    except Exception as e:
        problems.append(f"website data API /api/status failed ({type(e).__name__})")
    try:
        q = S.get(base + "/api/quotes", timeout=20).json()
        bad = [s for s in MARKETS if not (q.get(s) or {}).get("bid")]
        if bad:
            problems.append(f"live price feed on the website is missing {', '.join(bad)}")
    except Exception as e:
        problems.append(f"website live prices /api/quotes failed ({type(e).__name__})")
    return problems


def report_health(problems, state, now):
    h = state.get("health", {})
    if not problems:
        log("HEALTH CHECK: OK")
        if h.get("broken"):
            send_telegram("✅ <b>GOLD CRAWLER recovered</b>\nAll health checks pass again.\n"
                          f"{now.tz_convert(KLA):%a %d %b %H:%M} Kampala")
        state["health"] = {"broken": False}
        return
    sig = "|".join(sorted(p.split(":")[0] for p in problems))
    due = sig != h.get("sig") or time.time() - h.get("at", 0) > HEALTH_REPEAT_HOURS * 3600
    log("HEALTH CHECK: FAILED -> " + " ; ".join(problems))
    if due:
        text = ("🚨 <b>GOLD CRAWLER HEALTH ALERT</b>\n" + "\n".join("• " + html_escape(p) for p in problems[:12]) +
                f"\n{now.tz_convert(KLA):%a %d %b %H:%M} Kampala · next reminder in {HEALTH_REPEAT_HOURS} h if still broken")
        if send_telegram(text):
            state["health"] = {"broken": True, "sig": sig, "at": time.time()}
            return
    state["health"] = {**h, "broken": True}


def iso(t):
    return t.isoformat() if hasattr(t, "isoformat") else None


def html_escape(t):
    return str(t).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# ---------------------------------------------------------------- one scan
def run_once(force_snapshot=False):
    now = pd.Timestamp.now(tz="UTC")
    news = news_events()
    state = load_state()
    if news is not None:                          # keep the last good calendar: the feed rate-limits
        state["news"] = [[w.isoformat(), c, t] for w, c, t in news]
    elif state.get("news"):
        news = [(pd.Timestamp(w), c, t) for w, c, t in state["news"]]
        if not any(abs((w - now).days) < 7 for w, _, _ in news):
            news = None
    sent = set(state.get("sent", []))
    all_events, markets = [], {}

    for sym, cfg in MARKETS.items():
        d = cfg["digits"]
        try:
            d1, h4, m15, (bid, ask, qt), source = load_market(sym, cfg)
            events, history, live = simulate(sym, cfg, d1, h4, m15, now, news)
        except Exception as e:
            log(sym, "FAILED:", type(e).__name__, e)
            markets[sym] = dict(available=False, error=f"{type(e).__name__}: {e}"[:200], digits=d)
            continue
        price = round((bid + ask) / 2, d)
        spread = round(ask - bid, d)
        stop_dist = LEVEL_STOP_ATR * live["atr"]
        limit = cfg.get("max_spread") or round(0.15 * stop_dist, d)
        nb = news_block(cfg, now, news) if cfg["news"] else None
        upcoming = [n for n in (news or []) if n[1] in cfg["news"] and n[0] > now - pd.Timedelta(minutes=NEWS_MIN)]
        if not cfg["news"]:
            news_text = None
        elif news is None:
            news_text = "calendar unavailable"
        elif nb:
            news_text = f"PAUSED: {nb[1]} {nb[2]} at {kla(nb[0])[-5:]}"
        else:
            news_text = "clear" + (f" (next: {upcoming[0][1]} {upcoming[0][2]}, {kla(upcoming[0][0])})" if upcoming else "")
        p, pos = live["pending"], live["pos"]
        if pos:
            state_txt = f"IN A BUY from {pos['entry']:.{d}f}, stop {pos['sl']:.{d}f} (trailing)"
        elif p:
            state_txt = f"BUY LIMIT {p['level']:.{d}f} waiting until {kla(p['end'])} Kampala"
        elif live["trend"] is False:
            state_txt = "Daily trend DOWN: no buys"
        else:
            state_txt = f"Waiting for a 4H close above {live['next_level']:.{d}f}"
        done = [h for h in history if h["r"] is not None]
        won, lost = sum(h["r"] for h in done if h["r"] > 0), -sum(h["r"] for h in done if h["r"] < 0)
        h4c = live["h4"].iloc[-130:]
        m15c = live["m15"].iloc[-96 * 3:]
        markers = []
        for h in history:
            if h.get("filled") is not None:
                markers.append(dict(t=int(h["filled"].timestamp()), kind="in", side="buy"))
            if h.get("closed") is not None:
                markers.append(dict(t=int(h["closed"].timestamp()), kind="out", r=h["r"],
                                    reason="Trail" if h["r"] > 0 else "Stop"))
        markets[sym] = dict(
            available=True, name=cfg["name"], digits=d, source=source, price=price, bid=bid, ask=ask, spread=spread,
            spreadLimit=limit, spreadOk=spread <= limit, quoteAge=int(time.time() - qt),
            trend="UP" if live["trend"] else "DOWN" if live["trend"] is False else "?",
            state=state_txt, vwap=round(session_vwap(live["m15"], now), d) if session_vwap(live["m15"], now) else None,
            volRatio=round(volume_ratio(live["h4"]), 2) if volume_ratio(live["h4"]) else None,
            news=bool(cfg["news"]), newsText=news_text, buyLevel=live["next_level"], atr=round(live["atr"], d),
            pending=dict(price=p["level"], sl=p["sl"], tp=p["tp"], until=p["end"].isoformat()) if p else None,
            position=dict(entry=pos["entry"], sl=pos["sl"], tp=pos["tp"]) if pos else None,
            pf=("no closed trades yet" if not done else round(won / lost, 2) if lost else "no losses yet"),
            trades=len(done), sumR=round(sum(h["r"] for h in done), 2),
            history=[dict(setup=h["setup"].isoformat(), side="buy", entry=h["entry"], sl=h["sl"], tp=h["tp"], status=h["status"],
                          r=h["r"], filled=iso(h.get("filled")), closed=iso(h.get("closed")), exit=h.get("exit"))
                     for h in history][-12:][::-1],
            candles=[[int(t.timestamp()), round(r.o, d), round(r.h, d), round(r.l, d), round(r.c, d)] for t, r in h4c.iterrows()],
            candles15=[[int(t.timestamp()), round(r.o, d), round(r.h, d), round(r.l, d), round(r.c, d)] for t, r in m15c.iterrows()],
            deals=markers)
        for e in events:
            e["fresh"] = pd.Timestamp(e["t"]) >= now - pd.Timedelta(hours=ALERT_HOURS)
            e["notify"] = e["fresh"] and e["type"] in ("signal", "fill", "trail", "exit", "expired")
        all_events += events
        log(f"{sym}: {price:.{d}f}  {state_txt}  ({len(history)} setups in {len(live['m15']) // 96} days, {source})")

    fresh = [e for e in all_events if e["fresh"] and e["key"] not in sent]
    last_snap = state.get("last_snapshot", 0)
    snap_due = force_snapshot or (time.time() - last_snap >= 55 * 60 if last_snap else now.minute < 15) or bool(fresh)
    snapshot = dict(mode="Signals only (cloud scanner)", session=session_name(now), generatedAt=now.isoformat(),
                    entry="30m confirmation" if CONFIRM_30M else "15m buy limit at the broken level",
                    markets=markets)
    payload = dict(source="cloud", events=[{k: v for k, v in e.items() if k != "fresh"} for e in all_events][-200:])
    if snap_due:
        payload["snapshot"] = snapshot

    if DRY_RUN:
        log("DRY RUN: would send", len(payload["events"]), "events,", "snapshot" if snap_due else "no snapshot")
        for e in fresh:
            print("\n" + telegram_card(e, markets.get(e["symbol"])))
        return dict(events=all_events, snapshot=snapshot)

    reply = None
    if snap_due or fresh:
        reply = post_webhook(payload)
        if reply is not None and snap_due:
            state["last_snapshot"] = time.time()
    if reply is not None:
        to_send = [e for e in all_events if e["notify"] and e["key"] in set(reply.get("new", []))]
    else:
        to_send = [e for e in fresh if e["notify"]]          # website down: fall back to the local memory
    for e in to_send:
        if e["key"] in sent:
            continue
        if send_telegram(telegram_card(e, markets.get(e["symbol"]))) or not os.getenv("TELEGRAM_BOT_TOKEN"):
            sent.add(e["key"])
        log("ALERT", e["symbol"], e["type"], e["text"])
    for e in fresh:                                           # never alert an event twice, even if Telegram is off
        sent.add(e["key"])
    state["sent"] = sorted(sent)[-500:]
    if os.getenv("HEALTH_CHECK", "1") == "1":
        try:
            report_health(health_check(markets, snap_due or bool(fresh), reply, snap_due and reply is not None, now), state, now)
        except Exception as e:                       # the watchdog must never stop the scanner
            log("health check crashed:", type(e).__name__, e)
    save_state(state)
    log(f"done: {len(all_events)} events, {len(fresh)} new, {len(to_send)} alerts, website "
        f"{'ok' if reply is not None else 'not reached' if (snap_due or fresh) else 'not needed this run'}")
    return dict(events=all_events, snapshot=snapshot)


if __name__ == "__main__":
    if "--test-telegram" in sys.argv:
        ok = send_telegram("<b>GOLD CRAWLER</b>: test message. Your cloud scanner can reach this chat. ✅")
        print("Telegram test:", "sent" if ok else "FAILED (check TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID)")
        sys.exit(0 if ok else 1)
    run_once(force_snapshot="--snapshot" in sys.argv)
