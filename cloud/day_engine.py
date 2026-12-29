"""DAY TRADE engine (user's method, 29 Dec 2026): 4H gives the direction, the same reading is repeated on 1H, 30M and 15M.

  Direction   the last two confirmed 4H swings: higher highs + higher lows = buys only, lower highs + lower lows = sells only.
  Move        on 1H / 30M / 15M: the last strong move in that direction (at least LEG_ATR x ATR of that timeframe).
  POC         the most traded price inside that move (volume; time-at-price where a market has no volume).
  FVG         an untouched fair value gap of that move, at or near the POC.
  Entry       'confirm': price comes back to the POC, then a 15M candle closes on the right side of it
                         (the user's "second candle closes bearish under it"), within CONFIRM_BARS candles.
              'limit'  : a waiting order at the POC.
  SL          behind the FVG / POC and the candle wick, plus a buffer.  TP1 = 1x the risk, TP2 = TP2_R x the risk.
Only 15-minute candles are needed, so the backtest (backtest/day_test.py) and the live scanner run exactly the same code.
"""
import numpy as np
import pandas as pd

CFG = dict(piv=2, leg_atr=3.0, near_atr=0.5, buf_atr=0.25, confirm_bars=4, tp2_r=2.0, max_age=24, min_risk_atr=0.4, max_risk_atr=3.0, entry="confirm",
           bias="swing", hold=96)
TFS = {"1H": 4, "30M": 2, "15M": 1}


def group(m15, rule, ny):
    """Bigger candles from 15m candles. 4H candles start at 17:00 New York for gold and forex, UTC for crypto."""
    if ny and rule == "4h":
        k = (m15.index.tz_convert("America/New_York").tz_localize(None) + pd.Timedelta(hours=7)).floor("4h")
    else:
        k = m15.index.tz_localize(None).floor(rule)
    pos = np.flatnonzero(np.r_[True, k[1:] != k[:-1]])
    end = np.r_[pos[1:], len(m15)]
    o, h, l, c = (m15[x].values for x in "ohlc")
    return dict(o=o[pos], h=np.maximum.reduceat(h, pos), l=np.minimum.reduceat(l, pos), c=c[end - 1], a=pos, b=end)   # candle = 15m rows a..b-1


def atr(B, n=14):
    pc = np.r_[B["o"][0], B["c"][:-1]]
    tr = np.maximum(B["h"] - B["l"], np.maximum(abs(B["h"] - pc), abs(B["l"] - pc)))
    return pd.Series(tr).ewm(alpha=1 / n, adjust=False, min_periods=n).mean().values


def swings(h, l, k):
    """Swing highs and lows (k candles each side). They are only known k candles later."""
    H = pd.Series(h).rolling(2 * k + 1, center=True).max().values
    L = pd.Series(l).rolling(2 * k + 1, center=True).min().values
    return h == H, l == L


def direction(B, mode, piv=3):
    """+1 / -1 / 0 after each closed 4H candle."""
    n = len(B["c"]); out = np.zeros(n, int)
    if mode == "ema":
        e = pd.Series(B["c"]).ewm(span=50, adjust=False).mean().values
        up = (B["c"] > e) & (e > np.r_[[np.inf] * 3, e[:-3]]); dn = (B["c"] < e) & (e < np.r_[[-np.inf] * 3, e[:-3]])
        return up.astype(int) - dn.astype(int)
    ph, pl = swings(B["h"], B["l"], piv); H, L = [], []
    for j in range(n):
        q = j - piv
        if q >= 0:
            if ph[q]: H.append(B["h"][q])
            if pl[q]: L.append(B["l"][q])
        if len(H) > 1 and len(L) > 1:
            out[j] = 1 if H[-1] > H[-2] and L[-1] > L[-2] and B["c"][j] > L[-1] else -1 if H[-1] < H[-2] and L[-1] < L[-2] and B["c"][j] < H[-1] else 0
    return out


def poc(h, l, v, step):
    """Most traded price: each candle's volume is spread evenly over its range."""
    lo, hi = l.min(), h.max(); n = int(min(400, max(8, (hi - lo) / step + 1))); w = (hi - lo) / n
    if w <= 0:
        return None
    a = np.clip(((l - lo) / w).astype(int), 0, n - 1); b = np.clip(((h - lo) / w).astype(int), 0, n - 1)
    add = v / (b - a + 1); d = np.zeros(n + 1); np.add.at(d, a, add); np.add.at(d, b + 1, -add)
    return lo + (int(np.cumsum(d)[:n].argmax()) + 0.5) * w


def zone(B, A, j, s, s0, M, cfg):
    """The POC + FVG of the move that started at swing s0, seen after candle j has closed. None when there is no clean setup."""
    seg = B["h"][s0:j + 1] if s == 1 else -B["l"][s0:j + 1]
    e = s0 + int(np.argmax(seg)); a = A[j]
    if e <= s0 or e >= j or not a > 0:
        return None, e
    top, bot = B["h"][s0:e + 1].max(), B["l"][s0:e + 1].min()
    if top - bot < cfg["leg_atr"] * a:
        return None, e
    r0, r1 = B["a"][s0], B["b"][e]
    P = poc(M["h"][r0:r1], M["l"][r0:r1], M["v"][r0:r1], a / 10)
    if P is None:
        return None, e
    best = None
    for k in range(max(s0 + 1, 2), min(e + 1, j) + 1):
        lo, hi = (B["h"][k - 2], B["l"][k]) if s == 1 else (B["h"][k], B["l"][k - 2])
        if hi <= lo:
            continue
        far = 0 if lo <= P <= hi else min(abs(P - lo), abs(P - hi))
        after = slice(k + 1, j + 1)
        if far > cfg["near_atr"] * a or (B["l"][after].min(initial=np.inf) <= lo if s == 1 else B["h"][after].max(initial=-np.inf) >= hi):
            continue
        if best is None or far < best[0]:
            best = (far, lo, hi)
    if best is None:
        return None, e
    back = B["l"][e + 1:j + 1].min() if s == 1 else B["h"][e + 1:j + 1].max()
    if (back - P) * s <= 0:                            # price already came back to the POC: too late for this one
        return None, e
    return dict(side=s, poc=P, lo=min(best[1], P), hi=max(best[2], P), fvg=(best[1], best[2]), atr=a, end=top if s == 1 else bot), e


def run(m15, ny=True, cfg=None, tfs=None):
    """Replays every setup. Returns (trades, live) where live = {timeframe: zone still waiting}. Results are filled in by follow()."""
    cfg = {**CFG, **(cfg or {})}
    M = {x: m15[x].values.astype(float) for x in "ohlcv"}; n = len(m15)
    if M["v"].sum() <= 0:
        M["v"] = np.ones(n)
    H4 = group(m15, "4h", ny); D4 = direction(H4, cfg["bias"])
    dirn = np.zeros(n, int)                            # direction known when 15m row i closes (last CLOSED 4H candle)
    for q in range(len(D4)):
        dirn[H4["b"][q] - 1:(H4["b"][q + 1] - 1 if q + 1 < len(D4) else n)] = D4[q]
    if len(H4["b"]) and cfg.get("live_partial", True):
        step = 16; last = len(D4) - 1
        if H4["b"][last] - H4["a"][last] < step - 1:   # the newest 4H candle is still open
            dirn[H4["b"][last] - 1:] = D4[last - 1] if last else 0
    trades, live = [], {}
    for tf in (tfs or TFS):
        B = group(m15, {"1H": "1h", "30M": "30min", "15M": "15min"}[tf], ny); A = atr(B); size = TFS[tf]; piv = cfg["piv"]
        ph, pl = swings(B["h"], B["l"], piv)
        lastH = lastL = None; z = None; used = set(); touch = None; busy = -1
        for j in range(len(B["c"])):
            a0, b0 = B["a"][j], B["b"][j]
            for i in range(a0, b0):                    # 15m candles inside this candle: look for the entry in the zone we already had
                if z is None:
                    break
                s = z["side"]; h, l, c, o = M["h"][i], M["l"][i], M["c"][i], M["o"][i]
                if i <= z["row"]:
                    continue
                if dirn[i - 1] != s or i - z["row"] > cfg["max_age"] * max(size, 1) * 2:
                    z = None; break
                edge = z["lo"] if s == 1 else z["hi"]
                sl0 = edge - s * cfg["buf_atr"] * z["atr"]
                if cfg["entry"] == "limit":
                    if (l <= z["poc"]) if s == 1 else (h >= z["poc"]):
                        ent = min(o, z["poc"]) if s == 1 else max(o, z["poc"])
                        add = _trade(trades, tf, z, i, ent, sl0, cfg, True); z = None; break
                    continue
                if touch is None and ((l <= z["poc"]) if s == 1 else (h >= z["poc"])):
                    touch = [i, l if s == 1 else h]
                if touch is not None:
                    touch[1] = min(touch[1], l) if s == 1 else max(touch[1], h)
                    if (c - sl0) * s <= 0 or i - touch[0] > cfg["confirm_bars"]:     # closed through the zone, or no answer in time
                        z = None; break
                    if (c - z["poc"]) * s > 0 and (c - o) * s > 0 and i > touch[0]:
                        sl = touch[1] - s * cfg["buf_atr"] * z["atr"] if (touch[1] - edge) * s < 0 else sl0
                        _trade(trades, tf, z, i, c, sl, cfg, False); z = None; break
            q = j - piv
            if q >= 0:
                if ph[q]: lastH = q
                if pl[q]: lastL = q
            i = b0 - 1; s = dirn[i]
            if b0 == n and b0 - a0 < size:             # candle still open
                break
            s0 = lastL if s == 1 else lastH if s == -1 else None
            if s0 is None or (z is not None and touch is not None and z["side"] == s):
                continue
            nz, e = zone(B, A, j, s, s0, M, cfg)
            if nz is None or (s, s0, e) in used:
                continue
            used.add((s, s0, e)); nz.update(row=i, tf=tf); z, touch = nz, None
        if z is not None:
            if dirn[n - 1] == z["side"]:
                live[tf] = {**z, "touched": touch[0] if touch else None}
    trades.sort(key=lambda t: t["i"])
    return trades, live


def _trade(out, tf, z, i, entry, sl, cfg, limit):
    s = z["side"]; risk = (entry - sl) * s
    if not cfg["min_risk_atr"] * z["atr"] <= risk <= cfg["max_risk_atr"] * z["atr"]:
        return
    out.append(dict(tf=tf, side=s, i=i, zrow=z["row"], entry=entry, sl=sl, risk=risk, tp1=entry + s * risk, tp2=entry + s * cfg["tp2_r"] * risk,
                    poc=z["poc"], fvg=z["fvg"], end=z["end"], limit=limit))


def follow(t, M, hold, start=None):
    """Follows one trade candle by candle (stop first when a candle touches both). Plan: half off at TP1 and stop to entry, rest at TP2.
    Returns the result in x risk for that plan and for 'all at TP2', and how it ended."""
    s, n = t["side"], len(M["c"]); i0 = start if start is not None else t["i"] + (0 if t["limit"] else 1)
    hit1 = None; plan = full = None; end = min(n, i0 + hold)
    for i in range(i0, end):
        h, l = M["h"][i], M["l"][i]; lo, hi = (l, h) if s == 1 else (-h, -l)
        S, T1, T2, E = t["sl"] * s, t["tp1"] * s, t["tp2"] * s, t["entry"] * s; k = t["risk"]
        gap = lambda lvl: (min(M["o"][i] * s, lvl) if i > i0 else lvl)
        if full is None and lo <= S: full = (gap(S) - E) / k, i
        if plan is None and hit1 is None and lo <= S: plan = (gap(S) - E) / k, i, "sl"
        if plan is None and hit1 is not None and lo <= E: plan = 0.5 * t.get("r1", 1.0) + 0.5 * (gap(E) - E) / k, i, "be"
        entry_bar = t["limit"] and i == i0             # a waiting order can fill after the high: do not count a target in that candle
        if not entry_bar:
            if plan is None and hit1 is None and hi >= T1: hit1 = i
            if full is None and hi >= T2: full = (T2 - E) / k, i
            if plan is None and hit1 is not None and hi >= T2: plan = 0.5 * t.get("r1", 1.0) + 0.5 * (T2 - E) / k, i, "tp2"
        if plan is not None and full is not None: break
    if end == i0 + hold:                               # day trade: out at the close when time is up
        x = (M["c"][end - 1] * s - t["entry"] * s) / t["risk"]
        full = full or (x, end - 1); plan = plan or ((0.5 * t.get("r1", 1.0) + 0.5 * x if hit1 is not None else x), end - 1, "time")
    return dict(hit1=hit1, plan=plan, full=full)


# ---------------------------------------------------------------- SUPPLY AND DEMAND (the user's rule sheet, 29 Dec 2026)
SD = dict(base_max=3, small=0.6, leave=1.5, buf_atr=0.15, wait=4, min_r=2.0, open_r=3.0, tfs=("4H", "1H", "30M"), days={"4H": 30, "1H": 12, "30M": 6}, one_hour="not_against",
          min_risk_atr=0.3, max_risk_atr=3.0, need_break=True, hold=96, engulf=False)


def sd_zones(B, A, tf, cfg):
    """A base of 1-3 small candles, then big candles that leave it and break the last swing. Known when candle j closes."""
    out = []; o, h, l, c = B["o"], B["h"], B["l"], B["c"]; n = len(c); piv = 2
    ph, pl = swings(h, l, piv); lastH = lastL = np.nan
    for j in range(4, n):
        q = j - piv
        a = A[j - 1]
        for s in (1, -1):
            if not a > 0:
                break
            if (c[j] - o[j]) * s < 0.6 * (h[j] - l[j]) or (c[j] - o[j]) * s < 0.7 * a:           # the last leaving candle is big and clean
                continue
            for first in (j, j - 1):                                                             # it left in one or two candles
                if first < j and (c[first] - o[first]) * s <= 0:
                    continue
                k = first - 1; m = 0
                while m < cfg["base_max"] and k - m >= 1 and abs(c[k - m] - o[k - m]) <= cfg["small"] * a and h[k - m] - l[k - m] <= 1.2 * a:
                    m += 1
                if not m:
                    continue
                b = slice(k - m + 1, k + 1)
                near = np.maximum(o[b], c[b]).max() if s == 1 else np.minimum(o[b], c[b]).min()  # proximal: body edge of the base
                far = min(l[b].min(), l[first]) if s == 1 else max(h[b].max(), h[first])         # distal: wicks included
                brk = lastH if s == 1 else lastL
                if (c[j] - near) * s < cfg["leave"] * a or (cfg["need_break"] and not (c[j] - brk) * s > 0):
                    continue
                before = c[max(0, k - m - 3)]
                kind = ("Drop" if (before - near) * s > 0 else "Rally") if s == 1 else ("Rally" if (before - near) * s > 0 else "Drop")
                out.append(dict(side=s, near=near, far=far, atr=a, born=int(B["b"][j] - 1), tf=tf, base=m, kind=f"{kind}-Base-{'Rally' if s == 1 else 'Drop'}"))
                break
        if q >= 0:
            if ph[q]: lastH = h[q]
            if pl[q]: lastL = l[q]
    return out


def known_direction(B, n, size, piv=3):
    """Direction for every 15m row, using only closed bigger candles."""
    D = direction(B, "swing", piv); out = np.zeros(n, int)
    for q in range(len(D)):
        out[B["b"][q] - 1:(B["b"][q + 1] - 1 if q + 1 < len(D) else n)] = D[q]
    if B["b"][-1] - B["a"][-1] < size:
        out[B["b"][-1] - 1:] = D[-2] if len(D) > 1 else 0
    return out


def run_sd(m15, ny=True, cfg=None):
    """Replays the supply/demand rules. Returns (trades, live zones)."""
    cfg = {**SD, **(cfg or {})}; M = {x: m15[x].values.astype(float) for x in "ohlc"}; n = len(m15)
    G = {tf: group(m15, r, ny) for tf, r in (("4H", "4h"), ("1H", "1h"), ("30M", "30min"))}
    d4, d1 = known_direction(G["4H"], n, 16), known_direction(G["1H"], n, 4); born = {}
    size = {"4H": 16, "1H": 4, "30M": 2}
    for tf in cfg["tfs"]:
        B = G[tf]
        for z in sd_zones(B, atr(B), tf, cfg):
            if z["born"] == n - 1 and B["b"][-1] - B["a"][-1] < size[tf]:                         # candle still open
                continue
            z["die"] = z["born"] + cfg["days"][tf] * 96; born.setdefault(z["born"], []).append(z)
    O, H, L, C = (M[x].tolist() for x in "ohlc"); act, trades = [], []
    for i in range(n):
        o, h, l, c = O[i], H[i], L[i], C[i]; drop = False
        for z in act:
            s = z["side"]
            if (c - z["far"]) * s < 0 or i > z["die"]:                                            # closed beyond the distal line: failed
                z["dead"] = drop = True; continue
            if z.get("used"):
                continue
            t = z.get("touch")
            if t is None:
                if (l <= z["near"]) if s == 1 else (h >= z["near"]):
                    t = z["touch"] = i; z["ext"] = l if s == 1 else h
                    bias = d4[i - 1] == s and (d1[i - 1] == s or (cfg["one_hour"] == "not_against" and d1[i - 1] == 0) or cfg["one_hour"] == "any")
                    if not bias:
                        z["used"] = True; continue
                else:
                    continue
            z["ext"] = min(z["ext"], l) if s == 1 else max(z["ext"], h)
            if i - t >= cfg["wait"]:
                z["used"] = True; continue
            if (c - o) * s > 0 and (c - z["near"]) * s > 0 and ((c - l) if s == 1 else (h - c)) >= 0.6 * (h - l) and (not cfg["engulf"] or (c - O[i - 1]) * s >= 0 and (C[i - 1] - O[i - 1]) * s < 0):      # closed out of the zone as a rejection
                z["used"] = True
                sl = (min(z["ext"], z["far"]) if s == 1 else max(z["ext"], z["far"])) - s * cfg["buf_atr"] * z["atr"]; risk = (c - sl) * s
                opp = [y["near"] for y in act if y["side"] == -s and not y.get("dead") and (y["near"] - c) * s > 0]
                tgt = (min(opp) if s == 1 else max(opp)) if opp else c + s * cfg["open_r"] * risk
                rr = (tgt - c) * s / risk
                if rr < cfg["min_r"] or not cfg["min_risk_atr"] * z["atr"] <= risk <= cfg["max_risk_atr"] * z["atr"]:
                    continue
                trades.append(dict(tf=z["tf"], side=s, i=i, zrow=z["born"], entry=c, sl=sl, risk=risk, tp1=c + s * cfg["min_r"] * risk, tp2=tgt, r1=cfg["min_r"], rr=rr, near=z["near"], far=z["far"],
                                   kind=z["kind"], base=z["base"], opp=bool(opp), limit=False, engulf=(c - O[i - 1]) * s >= 0 and (C[i - 1] - O[i - 1]) * s < 0))
        if drop:
            act = [z for z in act if not z.get("dead")]
        if i in born:
            act += born[i]
    live = [{**z, "ok": bool(d4[-1] == z["side"] and d1[-1] != -z["side"])} for z in act if not z.get("used")]
    return trades, dict(zones=live, all=act, d4=int(d4[-1]), d1=int(d1[-1]))
