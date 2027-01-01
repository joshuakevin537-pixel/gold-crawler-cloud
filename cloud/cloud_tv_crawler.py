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
  EXTRA_MARKETS=GBPUSD,US100,AAPL extra markets for the SETUP WATCH engine (off when empty)
  DRY_RUN=1                              print what would be sent, send nothing
"""
import json
import math
import os
import sys
import time
import datetime as dt
from zoneinfo import ZoneInfo

from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd
import requests

import day_engine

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
    "EURUSD": dict(name="Euro / Dollar", digits=5, news=("USD", "EUR"), yahoo="EURUSD=X", spot="EUR/USD", fx=True, core=False),
    "USDJPY": dict(name="Dollar / Yen", digits=3, news=("USD", "JPY"), yahoo="JPY=X", spot="USD/JPY", fx=True),
    "BTCUSD": dict(name="Bitcoin", digits=2, news=(), binance="BTCUSDT", yahoo="BTC-USD", fx=False),
    "ETHUSD": dict(name="Ethereum", digits=2, news=(), binance="ETHUSDT", yahoo="ETH-USD", fx=False),
}
# Optional extra markets, SETUP WATCH engine only (GitHub repo variable EXTRA_MARKETS, e.g. "GBPUSD,US100,AAPL").
EXTRA_KNOWN = {
    "GBPUSD": dict(name="Pound / Dollar", digits=5, news=("USD", "GBP"), yahoo="GBPUSD=X", spot="GBP/USD", fx=True),
    "US100": dict(name="Nasdaq 100", digits=2, news=("USD",), yahoo="^NDX", fx=True),
}
for _x in [x.strip().upper() for x in os.getenv("EXTRA_MARKETS", "").split(",") if x.strip()]:
    if _x not in MARKETS:
        MARKETS[_x] = dict(EXTRA_KNOWN.get(_x) or dict(name=_x + " (stock)", digits=2, news=("USD",), yahoo=_x, fx=True), core=False)
NY = ZoneInfo("America/New_York")
KLA = ZoneInfo("Africa/Kampala")
LONDON = ZoneInfo("Europe/London")
ROUTINE = ("XAUUSD", "EURUSD")      # markets in the daily session messages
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
def yahoo(sym, interval, rng, wider=None):
    """wider: a longer range to try when Yahoo answers with no candles (it did that for short gold ranges from 30 Dec 2026)."""
    last = None
    for host, pause, rng in (("query2", 0, rng), ("query1", 0, wider or rng), ("query2", 5, rng), ("query1", 12, wider or rng)):     # Yahoo sometimes refuses GitHub's shared servers for a moment
        time.sleep(pause)
        try:
            r = S.get(f"https://{host}.finance.yahoo.com/v8/finance/chart/{sym}",
                      params=dict(interval=interval, range=rng), timeout=25)
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code}")
            j = r.json()["chart"]["result"][0]
            q = j["indicators"]["quote"][0]
            if not j.get("timestamp") or "open" not in q:
                raise RuntimeError(f"no candles for range {rng}")
            df = pd.DataFrame({"o": q["open"], "h": q["high"], "l": q["low"], "c": q["close"],
                               "v": q.get("volume") or [0] * len(j["timestamp"])},
                              index=pd.to_datetime(j["timestamp"], unit="s", utc=True)).dropna(subset=["o", "h", "l", "c"])
            df["v"] = df["v"].fillna(0)
            df = df.sort_index()
            step = {"1m": "1min", "15m": "15min", "1h": "1h"}.get(interval)
            # Yahoo adds the newest trade as an extra row at an odd time: fold it into its candle, or it looks like a candle of its own
            return df.groupby(df.index.floor(step)).agg(dict(o="first", h="max", l="min", c="last", v="sum")) if step else df[~df.index.duplicated(keep="last")]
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


def gold_minutes():
    """Real-time 1-minute gold from exchanges that trade it around the clock (follows spot within about $0.30 over 10 minutes).
    Used only to fill the last minutes: Yahoo's gold futures arrive 10 minutes late. Returns (candles, name)."""
    def bn(host, sym):
        return lambda: [[int(k[0]) // 1000] + [float(v) for v in k[1:5]] for k in S.get(host, params=dict(symbol=sym, interval="1m", limit=240), timeout=8).json()]
    ways = (("Binance futures", bn("https://fapi.binance.com/fapi/v1/klines", "XAUUSDT")),
            ("Bybit", lambda: [[int(k[0]) // 1000] + [float(v) for v in k[1:5]] for k in S.get("https://api.bybit.com/v5/market/kline", params=dict(category="linear", symbol="XAUUSDT", interval="1", limit=240), timeout=8).json()["result"]["list"]]),
            ("OKX", lambda: [[int(k[0]) // 1000] + [float(v) for v in k[1:5]] for k in S.get("https://www.okx.com/api/v5/market/candles", params=dict(instId="XAU-USDT-SWAP", bar="1m", limit=240), timeout=8).json()["data"]]),
            ("Binance XAUT", bn("https://data-api.binance.vision/api/v3/klines", "XAUTUSDT")))
    for name, way in ways:
        try:
            df = pd.DataFrame(way(), columns=["t", "o", "h", "l", "c"])
            df.index = pd.to_datetime(df.pop("t"), unit="s", utc=True)
            df = df.sort_index()
            if len(df) >= 60 and time.time() - df.index[-1].timestamp() < 180:
                return df, name
        except Exception:
            pass
    return None, None


def fx_open(idx):
    """False when brokers are closed: weekends, and 17:00 New York on 24 and 31 December until 17:00 the next day.
    Yahoo still prints a few prices then; a fill or a stop on those is not real."""
    t = idx.tz_convert(NY); d, h = t.weekday, t.hour; x = (t + pd.Timedelta(hours=7))          # the trading day starts at 17:00
    holiday = ((x.month == 12) & (x.day == 25)) | ((x.month == 1) & (x.day == 1))
    return np.asarray(~((d == 5) | ((d == 4) & (h >= 17)) | ((d == 6) & (h < 17)) | holiday))


def gold_open(idx):
    """Like fx_open, and also closed in gold's daily break (17:00-18:00 New York)."""
    return fx_open(idx) & np.asarray(idx.tz_convert(NY).hour != 17)


def okx_gold(bar, minutes, count):
    """Gold candles from OKX, the backup when Yahoo has none (100 a page, asked in parallel)."""
    step = minutes * 60000; end = (int(time.time() * 1000) // step + 1) * step
    def page(k):
        for wait in (0, 1, 3):
            time.sleep(wait)
            try:
                return S.get("https://www.okx.com/api/v5/market/history-candles", params=dict(instId="XAU-USDT-SWAP", bar=bar, limit=100, after=end - k * 100 * step), timeout=15).json()["data"]
            except Exception:
                pass
        raise RuntimeError(f"OKX gold {bar} unavailable")
    with ThreadPoolExecutor(4) as pool:
        rows = [x for p in pool.map(page, range(math.ceil(count / 100))) for x in p]
    df = pd.DataFrame([[int(k[0])] + [float(v) for v in k[1:6]] for k in rows], columns=["t", "o", "h", "l", "c", "v"])
    df.index = pd.to_datetime(df.pop("t"), unit="ms", utc=True)
    return df[~df.index.duplicated()].sort_index()


def gold_backup(spot, quote_time):
    """Everything from OKX, moved to spot at the moment of the last spot quote."""
    h1, m15 = okx_gold("1H", 60, 2400), okx_gold("15m", 15, 4000)
    at = pd.Timestamp(quote_time, unit="s", tz="UTC"); ref, _ = gold_minutes()
    near = ref["c"][ref.index <= at] if ref is not None else []
    off = spot - float(near.iloc[-1] if len(near) else m15["c"][m15.index + pd.Timedelta(minutes=15) <= at + pd.Timedelta(minutes=15)].iloc[-1])
    for df in (h1, m15):
        df[["o", "h", "l", "c"]] += off
    return h1[gold_open(h1.index)], m15[gold_open(m15.index)], f"OKX gold shifted {off:+.2f} to spot (backup)"


def gold_live(h1, m15, m1, spot, quote_time, live=None):
    """Moves futures candles to spot and rebuilds the minutes Yahoo does not have yet. Returns (h1, m15, note)."""
    q, hr = pd.Timedelta(minutes=15), pd.Timedelta(hours=1); agg = dict(o="first", h="max", l="min", c="last", v="sum")
    need = 15
    if m1 is None:                                                            # no 1-minute futures: the closes of the finished 15M candles will do
        m1 = m15.iloc[:-1].copy(); m1.index = m1.index + pd.Timedelta(minutes=14); need = 8
    have = m1.index[-1]                                                      # futures are complete up to this minute
    ref, name = live if live else gold_minutes()
    fresh = time.time() - quote_time < 180
    if ref is not None and fresh:
        both = pd.concat([m1["c"], ref["c"]], axis=1, keys=["f", "r"]).dropna().iloc[-60:]
        if len(both) >= need:
            off = spot - float(ref["c"].iloc[-1]); basis = off + float((both["r"] - both["f"]).median())
            if abs(basis) < 0.05 * spot:
                for df in (h1, m15):
                    df[["o", "h", "l", "c"]] += basis
                cut = have.floor("15min"); tail = ref[(ref.index >= cut) & gold_open(ref.index)] + off
                if len(tail):
                    tail = tail.assign(v=0.0); new = tail.groupby(tail.index.floor("15min")).agg(agg)
                    new["v"] = float(m15["v"].iloc[-9:-1].median()) if len(m15) > 9 else 0.0
                    m15 = pd.concat([m15[m15.index < cut], new]).sort_index()
                    hc = cut.floor("1h"); part = m15[m15.index >= hc]
                    h1 = pd.concat([h1[h1.index < hc], part.groupby(part.index.floor("1h")).agg(agg)]).sort_index()
                return h1, m15, f"shifted {basis:+.2f} to spot, last minutes from {name}"
    # no real-time source: keep only candles Yahoo has in full, so a half-finished candle can never count as closed
    if fresh:
        m15 = m15[m15.index + q <= have + pd.Timedelta(minutes=1)]; h1 = h1[h1.index + hr <= have + pd.Timedelta(minutes=1)]
    basis = spot - float(m1["c"].iloc[-1])
    if abs(basis) < 0.05 * spot:
        h1, m15 = h1.copy(), m15.copy()
        for df in (h1, m15):
            df[["o", "h", "l", "c"]] += basis
    return h1, m15, f"shifted {basis:+.2f} to spot, " + ("10 minutes late" if fresh else "market closed")


def load_market(sym, cfg):
    """Returns (d1, h4, m15, quote, source). Candle index = candle OPEN time in UTC."""
    if cfg["fx"]:
        source = "Yahoo " + cfg["yahoo"]
        try:
            h1 = cached(sym + "h1", 600, lambda: yahoo(cfg["yahoo"], "1h", "730d"))
            m15 = cached(sym + "m15", 50, lambda: yahoo(cfg["yahoo"], "15m", "60d", "1mo"))
            h1, m15 = h1[fx_open(h1.index)], m15[fx_open(m15.index)]
        except Exception as e:
            if sym != "XAUUSD":
                raise
            log("Yahoo gold failed, using OKX:", e)
            bid, ask, qt = spot_quote(cfg["spot"])
            h1, m15, source = gold_backup((bid + ask) / 2, qt)
            return resample_ny(h1, 24), resample_ny(h1, 4), m15, (bid, ask, qt), source
        try:
            if not cfg.get("spot"):
                raise ValueError("no live quote feed")
            bid, ask, qt = spot_quote(cfg["spot"])
        except Exception:
            bid = ask = float(m15["c"].iloc[-1]); qt = m15.index[-1].timestamp()
        if sym == "XAUUSD":
            # Yahoo only has COMEX gold futures (GC=F): above spot, and 10 minutes late. See gold_live.
            try:
                m1 = cached(sym + "m1", 50, lambda: yahoo(cfg["yahoo"], "1m", "1d", "7d"))
                m1 = m1[gold_open(m1.index)]
                m1 = m1 if len(m1) else None
            except Exception as e:                     # one missing feed must never take gold down
                log("1-minute gold unavailable:", e); m1 = None
            h1, m15, note = gold_live(h1, m15, m1, (bid + ask) / 2, qt)
            source += " " + note
        h4, d1 = resample_ny(h1, 4), resample_ny(h1, 24)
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


def news_block(cfg, t, news, minutes=NEWS_MIN):
    """The high-impact event within that many minutes of time t, or None."""
    if not cfg["news"] or not news:
        return None
    for when, cur, title in news:
        if cur in cfg["news"] and abs((when - t).total_seconds()) <= minutes * 60:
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
        data["engine"] = "core"
        events.append(dict(key=key, symbol=sym, type=kind, t=t.isoformat(), text="[CORE BUY] " + text,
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



# ---------------------------------------------------------------- engine 2: SETUP WATCH (buys AND sells)
# The user's video setups (user's decision, 20 Dec 2026; backtest numbers in TRADING.md):
#   Bias at each 4H close: daily close vs 50 SMA + 4H swing structure (HH/HL or LH/LL), or a sweep of the
#     previous day's low/high that a 4H candle rejects back inside (lasts 24 h).
#   Zone: Point of Control (most-traded price) of the last 4H impulse leg + an untouched 30m FVG / order block
#     within 0.3 ATR of it. A 15m close through the zone cancels it.
#   Signal: a strong 15m rejection candle in the zone, in the bias direction. Entry = its close.
#   Stop: behind the zone / rejection wick + 0.25 ATR(4H). Target: nearest untaken 4H or daily swing level
#     (or the previous day's high/low) giving at least 1:2.5; else 2.5R.
W_PIV, W_SWEEP_BARS, W_CONF_ATR, W_MIN_LEG_ATR, W_SL_BUF, W_MIN_RR, W_SMA = 3, 6, 0.3, 2.0, 0.25, 2.5, 50


def pivots(h, l, k):
    n = len(h)
    ph = np.zeros(n, bool); pl = np.zeros(n, bool)
    for i in range(k, n - k):
        if h[i] == h[i - k:i + k + 1].max() and h[i] > h[i - k:i].max():
            ph[i] = True
        if l[i] == l[i - k:i + k + 1].min() and l[i] < l[i - k:i].min():
            pl[i] = True
    return ph, pl


def setup_watch(sym, cfg, d1, h4, m15, now, news):
    """Replays the two-way SETUP WATCH rules over the 15m history. Returns (events, history, live)."""
    d = cfg["digits"]
    h4 = closed(h4, 240, now).copy(); d1 = closed(d1, 1440, now).copy(); m15 = closed(m15, 15, now)
    if len(h4) < 60 or len(d1) < W_SMA + 2 or len(m15) < 200:
        return [], [], dict(pos=None, zone=None, bias=0, why="")
    h4["atr"] = wilder_atr(h4)
    H0 = h4.index; H1 = H0 + pd.Timedelta(hours=4)
    hh, hl, hc, ho, ha = (h4[c].values.astype(float) for c in ("h", "l", "c", "o", "atr"))
    D0 = d1.index; D1 = D0 + pd.Timedelta(days=1)
    dh, dl, dc = d1["h"].values.astype(float), d1["l"].values.astype(float), d1["c"].values.astype(float)
    dsma = d1["c"].rolling(W_SMA).mean().values
    ph, pl = pivots(hh, hl, W_PIV)
    dph, dpl = pivots(dh, dl, 2)
    di = np.searchsorted(D1.values, H0.values, side="right") - 1          # last completed day
    cd = np.searchsorted(D0.values, H0.values, side="right") - 1          # day the 4H candle belongs to
    day_lo = np.empty(len(h4)); day_hi = np.empty(len(h4)); prev, lo_, hi_ = None, np.inf, -np.inf
    for j in range(len(h4)):
        if cd[j] != prev:
            prev, lo_, hi_ = cd[j], np.inf, -np.inf
        lo_, hi_ = min(lo_, hl[j]), max(hi_, hh[j]); day_lo[j], day_hi[j] = lo_, hi_
    vol = m15["v"].values.astype(float) if m15["v"].sum() > 0 else np.ones(len(m15))
    tp15 = ((m15["h"] + m15["l"] + m15["c"]) / 3).values
    T15 = m15.index
    m30 = m15.resample("30min", origin="epoch").agg({"o": "first", "h": "max", "l": "min", "c": "last"}).dropna()
    m30 = m30[m30.index + pd.Timedelta(minutes=30) <= now]
    T30 = m30.index; o3, h3, l3, c3 = (m30[c].values.astype(float) for c in ("o", "h", "l", "c"))
    f = lambda x: f"{x:,.{d}f}"

    events, history = [], []
    st = dict(bull_until=-1, bear_until=-1, bull_px=None, bear_px=None)
    cph, cpl, used = [], [], set()
    zone = pos = None
    bias, why = 0, ""

    def ev(kind, t, text, **data):
        key = f"{sym}:watch:{kind}:{int(data.get('setup', t).timestamp())}:{int(t.timestamp())}"
        data["engine"] = "watch"
        events.append(dict(key=key, symbol=sym, type="watch_" + kind, t=t.isoformat(), text=text,
                           data={k: (v.isoformat() if isinstance(v, pd.Timestamp) else v) for k, v in data.items()}))

    def bias_at(j):
        k = di[j]
        if k < W_SMA or np.isnan(dsma[k]):
            return 0, ""
        hs, ls = cph[-2:], cpl[-2:]
        up = len(hs) == 2 and len(ls) == 2 and hh[hs[1]] > hh[hs[0]] and hl[ls[1]] > hl[ls[0]]
        dn = len(hs) == 2 and len(ls) == 2 and hh[hs[1]] < hh[hs[0]] and hl[ls[1]] < hl[ls[0]]
        tb, tr = dc[k] > dsma[k] and up, dc[k] < dsma[k] and dn
        sb, sr = j <= st["bull_until"], j <= st["bear_until"]
        bull, bear = tb or sb, tr or sr
        if bull and not bear:
            return 1, (f"price swept yesterday's low {f(st['bull_px'])} and got rejected back above it" if sb else
                       "daily close above the 50 SMA with higher highs and higher lows on 4H")
        if bear and not bull:
            return -1, (f"price swept yesterday's high {f(st['bear_px'])} and got rejected back below it" if sr else
                        "daily close below the 50 SMA with lower highs and lower lows on 4H")
        return 0, ""

    def build_zone(side, j):
        a = ha[j]
        if not a > 0:
            return None
        pv = cpl if side == 1 else cph
        if not pv:
            return None
        s0 = pv[-1]
        e = s0 + int(np.argmax(hh[s0:j + 1]) if side == 1 else np.argmin(hl[s0:j + 1]))
        if e <= s0:
            return None
        lo_leg, hi_leg = (hl[s0], hh[e]) if side == 1 else (hl[e], hh[s0])
        if hi_leg - lo_leg < W_MIN_LEG_ATR * a or (side, s0, e) in used:
            return None
        t0, t1 = H0[s0], H1[e]
        if t0 < T15[0]:
            return None                                       # leg older than our 15m history
        msk = (T15 >= t0) & (T15 < t1)
        if msk.sum() < 8:
            return None
        x, w = tp15[msk], vol[msk]
        nb = max(5, int((x.max() - x.min()) / (a / 20)) + 1)
        hist, edges = np.histogram(x, bins=nb, range=(x.min(), x.max() + 1e-9), weights=w)
        b = int(hist.argmax()); P = (edges[b] + edges[b + 1]) / 2
        k0, k1 = np.searchsorted(T30, t0), np.searchsorted(T30 + pd.Timedelta(minutes=30), t1, side="right")
        now30 = np.searchsorted(T30 + pd.Timedelta(minutes=30), H1[j], side="right")
        best = None
        for k in range(max(k0 + 2, 2), k1):
            if side == 1 and l3[k] > h3[k - 2]:
                cands = [("FVG", h3[k - 2], l3[k])]
                ob = next((q for q in range(k - 1, max(k0, k - 6) - 1, -1) if c3[q] < o3[q]), None)
            elif side == -1 and h3[k] < l3[k - 2]:
                cands = [("FVG", h3[k], l3[k - 2])]
                ob = next((q for q in range(k - 1, max(k0, k - 6) - 1, -1) if c3[q] > o3[q]), None)
            else:
                continue
            if ob is not None:
                cands.append(("order block", l3[ob], h3[ob]))
            for kind, zl, zh in cands:
                dist = 0 if zl <= P <= zh else min(abs(P - zl), abs(P - zh))
                if dist > W_CONF_ATR * a:
                    continue
                if side == 1 and ((c3[k + 1:now30] < zl).any() or (l3[k1:now30] <= zh).any()):
                    continue
                if side == -1 and ((c3[k + 1:now30] > zh).any() or (h3[k1:now30] >= zl).any()):
                    continue
                if best is None or dist < best[0]:
                    best = (dist, kind, zl, zh)
        if best is None:
            return None
        zl, zh = min(best[2], P), max(best[3], P)
        if not (lo_leg < zl and zh < hi_leg):
            return None
        return dict(side=side, lo=zl, hi=zh, poc=P, kind=best[1], atr=a, key=(side, s0, e), j=j)

    def target(side, entry, risk, j):
        need = entry + side * W_MIN_RR * risk
        c = []
        for p in (cph if side == 1 else cpl):                 # untaken 4H swing levels
            lvl = hh[p] if side == 1 else hl[p]
            later = hh[p + 1:j + 1].max() if side == 1 else hl[p + 1:j + 1].min()
            if (side == 1 and later < lvl) or (side == -1 and later > lvl):
                c.append((lvl, "4H swing " + ("high" if side == 1 else "low")))
        k = di[j]
        for q in range(max(2, k - 120), k - 1):               # untaken daily swing levels
            if (side == 1 and dph[q] and dh[q + 1:k + 1].max() < dh[q] and day_hi[j] < dh[q]) or \
               (side == -1 and dpl[q] and dl[q + 1:k + 1].min() > dl[q] and day_lo[j] > dl[q]):
                c.append((dh[q] if side == 1 else dl[q], "daily swing " + ("high" if side == 1 else "low")))
        if k >= 0:
            if side == 1 and day_hi[j] < dh[k]:
                c.append((dh[k], "previous day high"))
            if side == -1 and day_lo[j] > dl[k]:
                c.append((dl[k], "previous day low"))
        ok = sorted([x for x in c if (x[0] - need) * side >= 0], key=lambda x: side * x[0])
        return ok[0] if ok else (need, f"{W_MIN_RR}R, no swing level further {'up' if side == 1 else 'down'}")

    jn = 0
    for i in range(len(m15) + 1):
        t = T15[i] if i < len(m15) else now
        while jn < len(h4) and H1[jn] <= t:
            j = jn; jn += 1
            if j - W_PIV >= 0:
                if ph[j - W_PIV]: cph.append(j - W_PIV)
                if pl[j - W_PIV]: cpl.append(j - W_PIV)
            k = di[j]
            if k >= 0:
                rng = hh[j] - hl[j]
                if rng > 0 and day_lo[j] < dl[k] and hc[j] > dl[k] and hc[j] > ho[j] and hc[j] - hl[j] >= 0.6 * rng:
                    st["bull_until"], st["bull_px"] = j + W_SWEEP_BARS, dl[k]
                if rng > 0 and day_hi[j] > dh[k] and hc[j] < dh[k] and hc[j] < ho[j] and hh[j] - hc[j] >= 0.6 * rng:
                    st["bear_until"], st["bear_px"] = j + W_SWEEP_BARS, dh[k]
            if H1[j] <= T15[0]:
                continue
            bias, why = bias_at(j)
            if zone is not None and zone["side"] != bias:
                zone = None
            if bias and pos is None:
                z = build_zone(bias, j)
                if z is not None:
                    z["why"], z["jz"] = why, j
                    zone = z
        if i >= len(m15):
            break
        b = m15.iloc[i]; tc = t + pd.Timedelta(minutes=15)
        if pos is not None:
            s = pos["side"]
            hit_sl = (b.l <= pos["sl"]) if s == 1 else (b.h >= pos["sl"])
            hit_tp = (b.h >= pos["tp"]) if s == 1 else (b.l <= pos["tp"])
            if hit_sl or hit_tp:
                px = pos["sl"] if hit_sl else pos["tp"]
                r = round(s * (px - pos["entry"]) / pos["risk"], 2)
                history[-1].update(status="won" if r > 0 else "lost", r=r, exit=round(px, d), closed=tc)
                ev("exit", tc, f"[SETUP WATCH - {'BUY' if s == 1 else 'SELL'}] {'Target' if not hit_sl else 'Stop'} hit at {f(px)}: {r:+.2f}R.", setup=pos["setup"],
                   side="buy" if s == 1 else "sell", entry=pos["entry"], exit=round(px, d), r=r)
                pos = None
            continue
        if zone is None:
            continue
        z, s = zone, zone["side"]
        if (s == 1 and b.c < z["lo"]) or (s == -1 and b.c > z["hi"]):
            used.add(z["key"]); zone = None
            continue
        rng = b.h - b.l
        if rng <= 0:
            continue
        if s == 1 and b.l <= z["hi"] and b.c > b.o and b.c - b.l >= 0.6 * rng and b.c >= z["poc"]:
            sl = min(b.l, z["lo"]) - W_SL_BUF * z["atr"]
        elif s == -1 and b.h >= z["lo"] and b.c < b.o and b.h - b.c >= 0.6 * rng and b.c <= z["poc"]:
            sl = max(b.h, z["hi"]) + W_SL_BUF * z["atr"]
        else:
            continue
        if news_block(cfg, tc, news):
            continue
        entry = float(b.c); risk = abs(entry - sl)
        used.add(z["key"]); zone = None
        if not (0.2 * z["atr"] <= risk <= 2.5 * z["atr"]):
            continue
        tp, tp_why = target(s, entry, risk, jn - 1)
        side = "buy" if s == 1 else "sell"
        pos = dict(side=s, entry=round(entry, d), sl=round(sl, d), tp=round(tp, d), risk=risk, setup=tc,
                   rr=round(abs(tp - entry) / risk, 1), why=z["why"], tpWhy=tp_why,
                   zone=f"volume PoC {f(z['poc'])} + {z['kind']} {f(z['lo'])}-{f(z['hi'])}")
        history.append(dict(setup=tc, side=side, engine="watch", entry=pos["entry"], sl=pos["sl"], tp=pos["tp"],
                            status="open", r=None, filled=tc))
        ev("signal", tc, f"[SETUP WATCH - {side.upper()}] at {f(entry)}, stop {f(sl)}, target {f(tp)} "
                         f"({tp_why}, 1:{pos['rr']}). {z['why'][0].upper() + z['why'][1:]}; rejection at the {pos['zone']}.",
           setup=tc, side=side, entry=pos["entry"], sl=pos["sl"], tp=pos["tp"], rr=pos["rr"], why=z["why"],
           tpWhy=tp_why, zone=pos["zone"])
    live = dict(pos=pos, zone=zone, bias=bias, why=why)
    return events, history, live


# ---------------------------------------------------------------- engine 3: DAY TRADE and ZONE TRADE (15M entries, the user's own methods)
DAY_ALERTS = [x.strip().upper() for x in (os.getenv("DAY_ALERTS") or ",".join(MARKETS)).split(",") if x.strip()]   # Telegram: all markets (user, 29 Dec 2026)
DAY_FRESH_MIN = 45          # a day-trade alert older than this is useless
DAY_NAMES = {1: "buy", -1: "sell"}


SD_NEWS_MIN = 30            # rule sheet: no zone trades 30 minutes either side of big news
MAX_LOSSES = 2              # rule sheet: stop for the day after two losses
THIN_DAYS = {(12, 24), (12, 25), (12, 31), (1, 1)}      # holidays: thin market, no zone trades


def thin_day(t):
    x = t.tz_convert(NY)
    return (x.month, x.day) in THIN_DAYS


def day_trades(sym, cfg, m15, now, news):
    """Two 15M methods over the same candles, one trade at a time and at most two losses a day (Kampala day):
    'day' = POC + FVG, session hours only; 'sd' = supply/demand zones (the user's rule sheet), day and night."""
    m = closed(m15, 15, now); d = cfg["digits"]; t15 = m.index; q = pd.Timedelta(minutes=15); ny = cfg["fx"]
    trades, zones = day_engine.run(m, ny)
    sd, book = day_engine.run_sd(m, ny)
    M = {x: m[x].values.astype(float) for x in "ohlc"}; C = day_engine.CFG; X = day_engine.SD
    events, history, pos, free, losses = [], [], None, -1, {}
    kday = lambda t: t.tz_convert(KLA).date()

    def ev(kind, t, text, key, eng, **data):
        data = {k: (v.isoformat() if isinstance(v, pd.Timestamp) else v) for k, v in data.items()}
        events.append(dict(key=f"{sym}:day_{kind}:{key}", symbol=sym, type="day_" + kind, t=t.isoformat(),
                           text=("[ZONE TRADE] " if eng == "sd" else "[DAY TRADE] ") + text, data={**data, "engine": eng}))

    blocked = lambda at, eng: (news_block(cfg, at, news, SD_NEWS_MIN) or (cfg["fx"] and thin_day(at))) if eng == "sd" else (not in_trading_hours(at) or news_block(cfg, at, news))
    for t, eng in sorted([(t, "sd") for t in sd] + [(t, "day") for t in trades], key=lambda x: (x[0]["i"], x[1] != "sd")):
        at = t15[t["i"]] + q
        if t["i"] <= free or losses.get(kday(at), 0) >= MAX_LOSSES or blocked(at, eng):
            continue
        r = day_engine.follow(t, M, C["hold"]); key = f"{'SD' if eng == 'sd' else ''}{t['tf']}:{int(at.timestamp())}"; side = DAY_NAMES[t["side"]]
        lv = dict(setup=at, side=side, tf=t["tf"], entry=round(t["entry"], d), sl=round(t["sl"], d), tp1=round(t["tp1"], d), tp=round(t["tp2"], d), night=not in_trading_hours(at))
        if eng == "sd":
            lv.update(near=round(t["near"], d), far=round(t["far"], d), form=t["kind"], engulf=bool(t["engulf"]), rr=round(t["rr"], 1), openTarget=not t["opp"])
            zone_name = "demand" if t["side"] == 1 else "supply"
            ev("signal", at, f"{side.upper()} from {t['tf']} {zone_name} {lv['near']:.{d}f}-{lv['far']:.{d}f}: 15M closed out of the zone at {t['entry']:.{d}f}.", key, eng, **lv)
        else:
            lv["poc"] = round(t["poc"], d)
            ev("signal", at, f"{side.upper()} on {t['tf']}: POC {t['poc']:.{d}f} held, 15M closed at {t['entry']:.{d}f}.", key, eng, **lv)
        h = dict(setup=at, side=side, engine=eng, entry=lv["entry"], sl=lv["sl"], tp=lv["tp"], status="open", r=None, filled=at)
        history.append(h)
        end = r["plan"]
        if r["hit1"] is not None:
            ev("tp1", t15[r["hit1"]] + q, f"TP1 hit at {lv['tp1']:.{d}f}.", key, eng, **lv)
        if end is None:
            pos = {**lv, "engine": eng, "hit1": r["hit1"] is not None}; free = len(m)
            continue
        free = end[1]; res = round(end[0], 2); shut = t15[end[1]] + q
        if res < 0:
            losses[kday(shut)] = losses.get(kday(shut), 0) + 1
        px = {"sl": lv["sl"], "be": lv["entry"], "tp2": lv["tp"], "time": round(M["c"][end[1]], d)}[end[2]]
        h.update(status="won" if res > 0 else "lost", r=res, exit=px, closed=shut)
        ev("exit", shut, f"{ {'sl': 'SL hit', 'be': 'Closed at entry after TP1', 'tp2': 'TP2 hit', 'time': 'Closed after 24 hours'}[end[2]] } at {px:.{d}f}: {res:+.2f}R.", key, eng, **lv, exit=px, r=res, how=end[2])
    today = losses.get(kday(now), 0); idle = pos is None and today < MAX_LOSSES
    waiting = []
    for tf, z in zones.items():
        s = z["side"]; edge = z["lo"] if s == 1 else z["hi"]
        risk = max(abs(z["poc"] - (edge - s * C["buf_atr"] * z["atr"])), C["min_risk_atr"] * z["atr"]); sl = z["poc"] - s * risk
        w = dict(tf=tf, side=DAY_NAMES[s], poc=round(z["poc"], d), fvg=[round(float(x), d) for x in z["fvg"]], sl=round(sl, d),
                 tp1=round(z["poc"] + s * risk, d), tp=round(z["poc"] + s * C["tp2_r"] * risk, d), touched=z["touched"] is not None)
        waiting.append(w)
        if z["touched"] is not None and idle and in_trading_hours(now):
            at = t15[z["touched"]] + q
            ev("ready", at, f"Price is at the {tf} POC {w['poc']:.{d}f}: wait for a 15M close {'above' if s == 1 else 'below'} it.", f"{tf}:{int(t15[z['row']].timestamp())}", "day", **{k: v for k, v in w.items() if k != "fvg"}, setup=at)
    price = float(M["c"][-1]); sheet = []; seen = set()
    reach = 3 * float(day_engine.atr(day_engine.group(m, "4h", ny))[-1])      # further than this is not a day trade today
    for z in book["zones"]:
        if (z["tf"], z["side"], round(float(z["near"]), d)) in seen:
            continue
        seen.add((z["tf"], z["side"], round(float(z["near"]), d)))
        s = z["side"]; near, far = float(z["near"]), float(z["far"])
        sl = float(min(z.get("ext", far), far) if s == 1 else max(z.get("ext", far), far)) - s * X["buf_atr"] * float(z["atr"]); risk = (near - sl) * s
        opp = [float(y["near"]) for y in book["all"] if y["side"] == -s and (y["near"] - near) * s > 0]
        tgt = (min(opp) if s == 1 else max(opp)) if opp else near + s * X["open_r"] * risk
        w = dict(tf=z["tf"], side=DAY_NAMES[s], zone="demand" if s == 1 else "supply", near=round(near, d), far=round(far, d), form=z["kind"], base=int(z["base"]), ok=bool(z["ok"]),
                 touched=z.get("touch") is not None, sl=round(sl, d), tp1=round(near + s * X["min_r"] * risk, d), tp=round(tgt, d), rr=round((tgt - near) * s / risk, 1), openTarget=not opp, close=bool(abs(price - near) <= reach))
        sheet.append((abs(price - near), w))
        if w["touched"] and w["ok"] and w["rr"] >= X["min_r"] and idle and not blocked(now, "sd"):
            at = t15[z["touch"]] + q
            ev("ready", at, f"Price is in the {w['tf']} {w['zone']} zone {w['near']:.{d}f}-{w['far']:.{d}f}: wait for a 15M candle to close {'above' if s == 1 else 'below'} it.",
               f"SD{w['tf']}:{int(t15[z['born']].timestamp())}", "sd", **w, setup=at, night=not in_trading_hours(at))
    sheet = [w for _, w in sorted(sheet, key=lambda x: x[0])]
    good = [w for w in sheet if w["ok"] and w["rr"] >= X["min_r"]][:3]
    weak = [next((w for w in sheet if w["side"] == k and w not in good), None) for k in ("buy", "sell")]      # nearest others, for the map only
    d15 = int(day_engine.known_direction(day_engine.group(m, "15min", ny), len(m), 1)[-1])
    names = {1: "bullish", -1: "bearish", 0: "not clear"}
    return events, history, dict(pos=pos, waiting=waiting, zones=good + [w for w in weak if w], losses=today,
                                 bias=dict(h4=names[book["d4"]], h1=names[book["d1"]], m15=names[d15]))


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


def session_times(now):
    """Today's trading times (UTC), from the London and New York clocks, so daylight saving is automatic.
    Kampala winter: London 11:00-20:00, New York 16:00-01:00, no new entries after 23:00 (all 1 h earlier in summer)."""
    day = now.tz_convert(KLA).date()
    at = lambda tz, h: pd.Timestamp(dt.datetime.combine(day, dt.time(h)), tz=tz).tz_convert("UTC")
    return dict(asia=pd.Timestamp(day, tz="UTC"), london=at(LONDON, 8), ny=at(NY, 8), london_end=at(LONDON, 17),
                last_entry=at(NY, 15), ny_end=at(NY, 17))


def session_name(now):
    if now.tz_convert(NY).weekday() >= 5 or now.weekday() >= 5:
        return "Weekend"
    x = session_times(now)
    if x["london"] <= now < x["london_end"]:
        return "London + New York" if now >= x["ny"] else "London"
    if 8 <= now.tz_convert(NY).hour < 17:             # New York runs past midnight in Kampala
        return "New York"
    return "Asia" if x["asia"] <= now < x["london"] else "Late"


def in_trading_hours(now):
    """The user's own hours: London open until 'no new entries' (about 11 AM - 11 PM Kampala)."""
    x = session_times(now)
    return x["london"] <= now < x["last_entry"]


def key_levels(m15, h4, now, price, d):
    """Asian range, yesterday's range, and the nearest untouched 4H / 1H swing above and below the price."""
    x = session_times(now)
    out = {}
    asia = m15[(m15.index >= x["asia"]) & (m15.index < min(x["london"], now))]
    if len(asia) >= 8:
        out["asia"] = [round(float(asia["l"].min()), d), round(float(asia["h"].max()), d)]
    day = (m15.index.tz_convert(NY).tz_localize(None) - pd.Timedelta(hours=17)).floor("1D")     # day starts 17:00 New York
    today = (now.tz_convert(NY).tz_localize(None) - pd.Timedelta(hours=17)).floor("1D")
    prev = [k for k in day.unique() if k < today and (day == k).sum() >= 20]
    if prev:
        y = m15[day == prev[-1]]
        out["yday"] = [round(float(y["l"].min()), d), round(float(y["h"].max()), d)]
    h1 = m15.resample("1h").agg({"h": "max", "l": "min"}).dropna()
    for name, df in (("h4", h4.iloc[-180:]), ("h1", h1.iloc[-120:])):
        h, l = df["h"].values, df["l"].values
        ph, pl = pivots(h, l, W_PIV)
        up = [h[i] for i in np.flatnonzero(ph) if h[i] > price and h[i + 1:].max() <= h[i]]
        dn = [l[i] for i in np.flatnonzero(pl) if l[i] < price and l[i + 1:].min() >= l[i]]
        out[name] = [round(float(max(dn)), d) if dn else None, round(float(min(up)), d) if up else None]
    return out


def session_reminders(now, markets, news, done):
    """The daily routine as (key, text) messages: London open, main window, wrap-up. Each once a day, trading days only."""
    x = session_times(now)
    if now.tz_convert(KLA).weekday() >= 5:
        return []
    H, M = pd.Timedelta(hours=1), pd.Timedelta(minutes=1)
    k = lambda t: t.tz_convert(KLA).strftime("%H:%M")
    # London waits 10 minutes: the free gold candles arrive about 10 minutes late, and the Asian range must be complete
    due = [n for n, a, b in (("london", x["london"] + 10 * M, x["ny"] - H), ("main", x["ny"], x["ny"] + 2 * H),
                             ("wrap", x["london_end"], x["last_entry"])) if a <= now < b]
    day = now.tz_convert(KLA).strftime("%Y-%m-%d")
    out = []
    for name in due:
        key = f"{day}:{name}"
        # quotes stand still on holidays: then stay silent
        live = {s: m for s, m in markets.items() if s in ROUTINE and m.get("available") and m.get("quoteAge", 10 ** 9) < 1800}
        if key in done or not live:
            continue
        if name == "wrap":
            out.append((key, f"🌙 <b>MAIN SESSION IS OVER</b>\n\nManage your open trades only.\n"
                             f"No new entries after {k(x['last_entry'])}."))
            continue
        lines = []
        for sym, m in live.items():
            d, lv = m["digits"], m.get("levels") or {}
            f = lambda v: f"<code>{v:.{d}f}</code>" if v is not None else "none near"
            lines.append(f"<b>{sym}</b> now {f(m['price'])}")
            if lv.get("asia"):
                lo, hi = lv["asia"]
                lines.append(f"Asia high {f(hi)}\nAsia low {f(lo)}")
                if name == "main":
                    lines.append("Price is " + ("ABOVE the Asia high" if m["price"] > hi else "BELOW the Asia low" if m["price"] < lo
                                                else "still inside the Asia range"))
            if name == "london":
                if lv.get("yday"):
                    lines.append(f"Previous day high {f(lv['yday'][1])}\nPrevious day low {f(lv['yday'][0])}")
                for n, lab in (("h4", "4H"), ("h1", "1H")):
                    if lv.get(n):
                        lines.append(f"{lab} level above {f(lv[n][1])}\n{lab} level below {f(lv[n][0])}")
            lines.append("")
        cur = {c for s in live for c in MARKETS[s]["news"]}
        today = [n for n in (news or []) if n[1] in cur and now - 15 * M <= n[0] < x["ny_end"]]
        if news is None:
            lines.append("⚠️ News calendar not available. Check it yourself.")
        elif today:
            lines.append("⚠️ Big news today:\n" + "\n".join(f"{k(w)} {c} {html_escape(t)}" for w, c, t in today[:6]))
            lines.append("Wait for the first 15m candle after the news to close.")
        else:
            lines.append("No big news left today.")
        if name == "london":
            head = f"🇬🇧 <b>LONDON IS OPEN</b> ({k(x['london'])} - {k(x['london_end'])})\n\nMark these levels on your chart:"
            tail = f"Main trading window: {k(x['ny'])} - {k(x['london_end'])}. Wait for your setups."
        else:
            head = f"🔥 <b>MAIN TRADING WINDOW</b> ({k(x['ny'])} - {k(x['london_end'])})\n\nLondon and New York are both open."
            tail = "Wait for your setup. No setup, no trade."
        out.append((key, head + "\n\n" + "\n".join(lines) + "\n\n" + tail))
    return out


# ---------------------------------------------------------------- outputs
def kla(t):
    return pd.Timestamp(t).tz_convert(KLA).strftime("%a %d %b %H:%M")


def telegram_card(e, m, now=None):
    """Short signal-channel style: BUY/SELL, ENTRY, SL, TPs. The small last line says which engine it came from."""
    cfg = MARKETS[e["symbol"]]
    d = cfg["digits"]
    x = e["data"]
    f = lambda v: f"{v:.{d}f}"                        # no thousands commas: numbers get typed into MT5
    sym, t = e["symbol"], e["type"]
    watch = t.startswith("watch_")
    if t.startswith("day_"):
        return day_card(e, m, now)
    side = x.get("side", "buy").upper()
    foot = f"<i>{'Setup watch' if watch else 'Core buy'} · {kla(e['t'])} Kampala</i>"
    risk_line = "Use proper risk management"
    paused = f"⚠️ News: {html_escape(m['newsText'])}\n" if m and str(m.get("newsText") or "").startswith("PAUSED") else ""

    if t in ("signal", "watch_signal"):
        now = now if now is not None else pd.Timestamp.now(tz="UTC")
        if in_trading_hours(now):
            hours = "🔥 London + New York: busiest hours\n" if session_name(now) == "London + New York" else ""
        else:
            hours = "🌙 Outside your trading hours. It is fine to skip this one.\n"
        s = -1 if side == "SELL" else 1
        entry, sl, tp = x["entry"], x["sl"], x["tp"]
        risk = abs(entry - sl)
        rr = abs(tp - entry) / risk
        tps = [entry + s * risk * k for k in (1, 2) if k < rr - 0.25] + [tp]   # 1x and 2x the risk, then the real target
        price = (m or {}).get("price")
        if t == "signal":
            order, note = "BUY LIMIT", (f"⏳ Not a buy now. Place a Buy Limit and wait for price to drop to {f(entry)}.\n"
                                        f"Delete it if not filled by {kla(x['expires'])}.\n"
                                        f"Have an older {sym} buy limit still waiting? Delete that one.\n")
        elif price and abs(price - entry) > 0.25 * risk:       # alert arrived late: never say NOW at a stale price
            order, note = side, f"⚠️ Price has moved to {f(price)}. Skip it if that is far from the entry.\n"
        else:
            order, note = f"{side} NOW", ""
        return (f"{'🔴' if s < 0 else '🟢'} <b>{sym} {order}</b>\n\n"
                f"✅ ENTRY: <code>{f(entry)}</code>\n"
                f"❌ STOP LOSS (SL): <code>{f(sl)}</code>\n"
                + "".join(f"🎯 TAKE PROFIT (TP{i}): <code>{f(v)}</code>\n" for i, v in enumerate(tps, 1))
                + f"\n{note}{paused}{hours}{risk_line}\n{foot}")
    if t == "fill":
        return (f"🔵 <b>{sym} BUY IS ACTIVE</b>\n\nPrice reached the entry.\n"
                f"✅ ENTRY: <code>{f(x['entry'])}</code>\n❌ STOP LOSS (SL): <code>{f(x['sl'])}</code>\n\n{paused}{foot}")
    if t == "trail":
        return f"⬆️ <b>{sym} BUY: MOVE YOUR SL</b>\n\n❌ NEW STOP LOSS (SL): <code>{f(x['sl'])}</code>\n\n{foot}"
    if t in ("exit", "watch_exit"):
        r = x.get("r", 0)
        head = ("TP HIT ✅" if watch else "CLOSED IN PROFIT ✅") if r > 0 else "SL HIT ❌" if r < 0 else "CLOSED AT ENTRY"
        result = f"{'Profit' if r > 0 else 'Loss'}: {abs(r):.1f}x the amount risked\n" if r else ""
        return f"<b>{sym} {side} {head}</b>\n\nClosed at {f(x['exit'])}\n{result}\n{foot}"
    if t == "expired":
        return f"⚪ <b>{sym} BUY LIMIT CANCELLED</b>\n\nPrice did not reach the entry. Delete the order if you placed it.\n\n{foot}"
    return f"<b>{sym}</b>\n{html_escape(e['text'])}\n{foot}"


def lot_line(sym, entry, sl):
    """What 0.01 lots risks, and the smallest balance that keeps it at 1%. Only where a lot is the same at nearly every broker."""
    dist = abs(entry - sl)
    usd = {"XAUUSD": dist, "EURUSD": dist * 1000, "USDJPY": dist * 1000 / entry}.get(sym)
    return f"💰 0.01 lots risks ${usd:.2f}. That is 1% of ${math.ceil(usd * 100):,}.\n" if usd else ""


def day_card(e, m, now=None):
    x, sym, t = e["data"], e["symbol"], e["type"]; d = MARKETS[sym]["digits"]; sell = x["side"] == "sell"; side = x["side"].upper(); sd = x.get("engine") == "sd"
    f = lambda v: f"<code>{v:.{d}f}</code>"; foot = f"<i>{'Zone trade' if sd else 'Day trade'} · {x['tf']} · {kla(e['t'])} Kampala</i>"
    zone = f"{x['tf']} {'supply' if sell else 'demand'} zone {f(x['near'])} to {f(x['far'])}" if sd else ""
    if sym == "XAUUSD":
        night = "🌙 Night trade: this method lost at night in past tests. Go smaller or skip.\n" if x.get("night") else ""
    elif sym == "USDJPY" and sd:
        night = "ℹ️ This method only broke even on USDJPY in past tests. Go smaller.\n"
    elif sym in ("EURUSD", "USDJPY", "BTCUSD", "ETHUSD"):
        night = f"⚠️ This method lost on {sym} in past tests. Go smaller or skip.\n"
    else:
        night = f"ℹ️ This method is not tested on {sym}.\n"
    if t == "day_ready":
        return (f"👀 <b>{sym} GET READY TO {side}</b>\n\nPrice is {'in the ' + zone if sd else 'at the ' + x['tf'] + ' POC: ' + f(x['poc'])}\n"
                f"Wait for a 15M candle to close {'BELOW' if sell else 'ABOVE'} {f(x['near']) if sd else 'it'}.\n\n"
                f"❌ SL would be near: {f(x['sl'])}\n🎯 TP1 near: {f(x['tp1'])}\n🎯 TP2 near: {f(x['tp'])}\n\n{night}Not a signal yet. I will send it if the candle confirms.\n{foot}")
    if t == "day_signal":
        price = (m or {}).get("price"); late = price and abs(price - x["entry"]) > 0.25 * abs(x["entry"] - x["sl"])
        wide = m and m.get("spreadOk") is False
        return (f"{'🔴' if sell else '🟢'} <b>{sym} {side}{'' if late or wide else ' NOW'}</b>\n\n✅ ENTRY: {f(x['entry'])}\n❌ STOP LOSS (SL): {f(x['sl'])}\n"
                f"🎯 TAKE PROFIT (TP1): {f(x['tp1'])}\n🎯 TAKE PROFIT (TP2): {f(x['tp'])}\n\n"
                + (f"📍 From the {zone}\n" if sd else "") + ("🕯 Engulfing candle: the stronger kind of confirmation\n" if x.get("engulf") else "") + lot_line(sym, x["entry"], x["sl"])
                + (f"⚠️ Price has moved to {f(price)}. Skip it if that is far from the entry.\n" if late else "")
                + ("⚠️ The spread is wide now: NO TRADE until it is normal.\n" if wide else "") + night
                + f"At TP1: close half and move SL to entry.\nUse proper risk management\n{foot}")
    if t == "day_tp1":
        return f"🎯 <b>{sym} {side} TP1 HIT ✅</b>\n\nClose half and move your SL to entry: {f(x['entry'])}\nThe rest runs to TP2: {f(x['tp'])}\n\n{foot}"
    r = x["r"]; head = {"tp2": "TP2 HIT ✅✅", "be": "CLOSED AT ENTRY after TP1 ✅", "sl": "SL HIT ❌", "time": "TIME IS UP: CLOSE IT"}[x["how"]]
    return f"<b>{sym} {side} {head}</b>\n\nClosed at {f(x['exit'])}\n{'Profit' if r > 0 else 'Loss'}: {abs(r):.1f}x the amount risked\n\n{foot}"


def send_telegram(text, silent=False):
    tok, chat = os.getenv("TELEGRAM_BOT_TOKEN", "").strip(), os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not tok or not chat:
        return False
    try:
        r = S.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                   json=dict(chat_id=chat, text=text, parse_mode="HTML", disable_web_page_preview=True,
                             disable_notification=silent), timeout=15)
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
        if h.get("broken") and h.get("at"):                      # only when the problem was reported
            send_telegram("✅ <b>GOLD CRAWLER recovered</b>\nAll health checks pass again.\n"
                          f"{now.tz_convert(KLA):%a %d %b %H:%M} Kampala")
        state["health"] = {"broken": False}
        return
    if not h.get("broken"):                          # one bad scan is usually a hiccup: warn only if the next one fails too
        log("HEALTH CHECK: FAILED once (alert if the next scan fails too) -> " + " ; ".join(problems))
        state["health"] = {"broken": True}
        return
    sig = "|".join(sorted(p.split(":")[0] for p in problems))
    due = sig != h.get("sig") or time.time() - h.get("at", 0) > HEALTH_REPEAT_HOURS * 3600
    log("HEALTH CHECK: FAILED -> " + " ; ".join(problems))
    if due:
        text = ("🚨 <b>GOLD CRAWLER HEALTH ALERT</b>\n" + "\n".join("• " + html_escape(p) for p in problems[:12]) +
                f"\n{now.tz_convert(KLA):%a %d %b %H:%M} Kampala · next reminder in {HEALTH_REPEAT_HOURS} h if still broken")
        if send_telegram(text):
            log("HEALTH ALERT sent to Telegram")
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
            if cfg.get("core", True):
                events, history, live = simulate(sym, cfg, d1, h4, m15, now, news)
            else:                                     # extra markets: SETUP WATCH only
                h4x = closed(h4, 240, now).copy(); h4x["atr"] = wilder_atr(h4x)
                events, history = [], []
                live = dict(pending=None, pos=None, trend=None, next_level=None, atr=float(h4x["atr"].iloc[-1]),
                            h4=h4x, m15=closed(m15, 15, now))
        except Exception as e:
            log(sym, "FAILED:", type(e).__name__, e)
            markets[sym] = dict(available=False, error=f"{type(e).__name__}: {e}"[:200], digits=d)
            continue
        try:
            wev, whist, wl = setup_watch(sym, cfg, d1, h4, m15, now, news)
        except Exception as e:                        # engine 2 must never stop engine 1
            log(sym, "setup watch failed:", type(e).__name__, e)
            wev, whist, wl = [], [], dict(pos=None, zone=None, bias=0, why="")
        try:
            dev, dhist, day = day_trades(sym, cfg, m15, now, news)
        except Exception as e:                        # engine 3 must never stop the others
            log(sym, "day trade engine failed:", type(e).__name__, e)
            dev, dhist, day = [], [], dict(pos=None, waiting=[], zones=[], losses=0, bias=None)
        events = events + wev + dev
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
        elif not cfg.get("core", True):
            state_txt = "Setup watch only"
        elif live["trend"] is False:
            state_txt = "Core: daily trend down, no core buys"
        else:
            state_txt = f"Core: waiting for a 4H close above {live['next_level']:.{d}f}"
        wp, wz = wl["pos"], wl["zone"]
        if wp:
            watch_txt = f"WATCH {'SELL' if wp['side'] < 0 else 'BUY'} open from {wp['entry']:.{d}f}"
        elif wz:
            watch_txt = f"Watch: {'sell' if wz['side'] < 0 else 'buy'} zone {wz['lo']:.{d}f}-{wz['hi']:.{d}f}"
        else:
            watch_txt = "Watch: " + ("bias up" if wl["bias"] > 0 else "bias down" if wl["bias"] < 0 else "no bias")
        state_txt = f"{state_txt} · {watch_txt}"
        done = [h for h in history if h["r"] is not None]
        won, lost = sum(h["r"] for h in done if h["r"] > 0), -sum(h["r"] for h in done if h["r"] < 0)
        h4c = live["h4"].iloc[-130:]
        m15c = live["m15"].iloc[-96 * 3:]
        markers = []
        for h in history + whist + dhist:
            if h.get("filled") is not None:
                markers.append(dict(t=int(h["filled"].timestamp()), kind="in", side=h.get("side", "buy")))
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
            history=sorted([dict(setup=h["setup"].isoformat(), side=h.get("side", "buy"), engine=h.get("engine", "core"),
                                 entry=h["entry"], sl=h["sl"], tp=h["tp"], status=h["status"], r=h["r"],
                                 filled=iso(h.get("filled")), closed=iso(h.get("closed")), exit=h.get("exit"))
                            for h in history[-12:] + whist[-12:] + dhist[-20:]], key=lambda h: h["setup"], reverse=True),
            watch=dict(side="sell" if wp["side"] < 0 else "buy", entry=wp["entry"], sl=wp["sl"], tp=wp["tp"], rr=wp["rr"],
                       since=wp["setup"].isoformat(), why=wp["why"], tpWhy=wp["tpWhy"], zone=wp["zone"]) if wp else None,
            watchZone=dict(side="sell" if wz["side"] < 0 else "buy", lo=round(wz["lo"], d), hi=round(wz["hi"], d),
                           poc=round(wz["poc"], d), kind=wz["kind"]) if wz else None,
            levels=key_levels(live["m15"], live["h4"], now, price, d) if cfg["fx"] else None,
            day={k: (v.isoformat() if isinstance(v, pd.Timestamp) else v) for k, v in day["pos"].items()} if day["pos"] else None, dayZones=day["waiting"],
            sdZones=day["zones"], bias=day["bias"], dayLosses=day["losses"], thin=bool(cfg["fx"] and thin_day(now)),
            newsAt=[[int(n[0].timestamp()), f"{n[1]} {n[2]}"] for n in sorted(news or [], key=lambda n: n[0]) if n[1] in cfg["news"] and n[0] > now - pd.Timedelta(hours=1)][:4],
            watchBias="up" if wl["bias"] > 0 else "down" if wl["bias"] < 0 else None, core=cfg.get("core", True),
            candles=[[int(t.timestamp()), round(r.o, d), round(r.h, d), round(r.l, d), round(r.c, d)] for t, r in h4c.iterrows()],
            candles15=[[int(t.timestamp()), round(r.o, d), round(r.h, d), round(r.l, d), round(r.c, d)] for t, r in m15c.iterrows()],
            deals=markers)
        for e in events:
            # a buy limit that is still waiting is still useful, however late the scan runs
            waiting = e["type"] == "signal" and p is not None and pd.Timestamp(e["t"]) == p["setup"]
            e["fresh"] = waiting or pd.Timestamp(e["t"]) >= now - pd.Timedelta(hours=ALERT_HOURS)
            if e["type"].startswith("day_"):
                x = e["data"]; late = (now - pd.Timestamp(e["t"])).total_seconds() / 60 > DAY_FRESH_MIN
                s = 1 if x["side"] == "buy" else -1
                gone = e["type"] == "day_signal" and ((price - x["sl"]) * s <= 0 or (price - x["tp1"]) * s >= 0)     # already at SL or TP1
                e["notify"] = sym in DAY_ALERTS and not gone and (not late or (e["type"] in ("day_tp1", "day_exit") and e["fresh"]))
                continue
            e["notify"] = e["fresh"] and e["type"] in ("signal", "fill", "trail", "exit", "expired", "watch_signal", "watch_exit")
        all_events += events
        log(f"{sym}: {price:.{d}f}  {state_txt}  ({len(history)} core + {len(whist)} watch + {len(dhist)} day setups in {len(live['m15']) // 96} days, {source})")

    fresh = [e for e in all_events if e["fresh"] and e["key"] not in sent]
    last_snap = state.get("last_snapshot", 0)
    # fresh charts when they matter, few saves otherwise (the free storage allows about 2,000 a month)
    gap = 55 * 60 if now.weekday() >= 5 else 28 * 60 if not in_trading_hours(now) else 13 * 60 if session_name(now) == "London + New York" else 28 * 60
    snap_due = force_snapshot or (time.time() - last_snap >= gap if last_snap else now.minute < 15) or bool(fresh)
    snapshot = dict(mode="Signals only: [CORE BUY] + [SETUP WATCH] + [DAY TRADE] + [ZONE TRADE]", session=session_name(now), generatedAt=now.isoformat(),
                    entry="30m confirmation" if CONFIRM_30M else "15m buy limit at the broken level",
                    markets=markets)
    all_events.sort(key=lambda e: e["t"])                      # the website takes the newest 300
    payload = dict(source="cloud", events=[{k: v for k, v in e.items() if k != "fresh"} for e in all_events][-280:])
    if snap_due:
        payload["snapshot"] = snapshot

    if DRY_RUN:
        log("DRY RUN: would send", len(payload["events"]), "events,", "snapshot" if snap_due else "no snapshot")
        for e in fresh:
            print("\n" + telegram_card(e, markets.get(e["symbol"]), now))
        for _, text in session_reminders(now, markets, news, state.get("routine", [])):
            print("\n" + text)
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
        quiet = e["type"] in ("signal", "watch_signal", "day_ready") and not in_trading_hours(now)      # night signals arrive without a sound
        if send_telegram(telegram_card(e, markets.get(e["symbol"]), now), silent=quiet) or not os.getenv("TELEGRAM_BOT_TOKEN"):
            sent.add(e["key"])
        log("ALERT", e["symbol"], e["type"], e["text"])
    for e in fresh:                                           # never alert an event twice, even if Telegram is off
        sent.add(e["key"])
    state["sent"] = sorted(sent)[-500:]
    try:
        for key, text in session_reminders(now, markets, news, state.get("routine", [])):
            if send_telegram(text):
                state["routine"] = (state.get("routine", []) + [key])[-12:]
                log("ROUTINE", key)
    except Exception as e:                           # reminders must never stop the scanner
        log("session reminder failed:", type(e).__name__, e)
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
        t0 = pd.Timestamp.now(tz="UTC")
        samples = [
            dict(symbol="XAUUSD", type="watch_signal", t=t0.isoformat(), text="",
                 data=dict(side="sell", entry=3598.0, sl=3606.0, tp=3576.0)),
            dict(symbol="USDJPY", type="signal", t=t0.isoformat(), text="",
                 data=dict(entry=162.289, sl=162.037, tp=162.793, expires=(t0 + pd.Timedelta(hours=24)).isoformat()))]
        ok = all([send_telegram("🧪 <b>TEST ONLY, DO NOT TRADE THIS</b>\n\n" + telegram_card(e, None)) for e in samples])
        print("Telegram test:", "sent" if ok else "FAILED (check TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID)")
        sys.exit(0 if ok else 1)
    run_once(force_snapshot="--snapshot" in sys.argv)
