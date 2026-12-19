# GOLD CRAWLER cloud scanner

Signals only: it places no trades. Every 15 minutes GitHub runs `cloud/cloud_tv_crawler.py` for free.
It checks XAUUSD, USDJPY, BTCUSD and ETHUSD with the tested rules (1D trend, 4H breakout of the
100-candle high, 15m buy limit at the broken level, stop 1 ATR below, trailing 1.5 ATR). New setups,
fills, stop moves and exits go to your Telegram and to https://gold-crawler-live.vercel.app.

## Secrets (Settings > Secrets and variables > Actions > New repository secret)
| Name | Value |
|---|---|
| TELEGRAM_BOT_TOKEN | from @BotFather (paste it ONLY into GitHub secrets, never into a file) |
| TELEGRAM_CHAT_ID | your own chat id (not the bot's): message the bot, then read it from getUpdates or @userinfobot |
| VERCEL_WEBHOOK_URL | https://gold-crawler-live.vercel.app/api/tv-webhook |
| WEBHOOK_SECRET | the same password as WEBHOOK_SECRET on Vercel |

Optional variable (Variables tab): `CONFIRM_30M` = `1` for the 30-minute confirmation entry.

## Files
- `cloud/cloud_tv_crawler.py`: the scanner. `python cloud_tv_crawler.py --test-telegram` sends a test message; `DRY_RUN=1` sends nothing.
- `.github/workflows/crawler.yml`: the 15-minute schedule (repo must be **public** to stay free).
- `cloud/Dockerfile` + `cloud/app.py`: optional Hugging Face Space (Docker) that scans every 60 s. Free Spaces sleep after ~48 h without visits, so GitHub stays the main runner. Running both is safe: alerts are never sent twice.
- `web/`: the Vercel website (dashboard, /api/tv-webhook, /api/status, /api/quotes).
- `gold_crawler_tv.pine`: the TradingView indicator (paste into the Pine Editor, use a 15m chart).

## Prices
Free public feeds: Yahoo (gold futures GC=F shifted to the live spot price, USDJPY), Binance (BTC, ETH),
Swissquote (live spot bid/ask), ForexFactory weekly calendar (news filter). Gold levels can differ
from your broker by a few dollars, more on futures roll days: always check the TradingView chart.
Not financial advice.
