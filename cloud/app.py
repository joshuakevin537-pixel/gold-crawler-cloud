"""
Optional always-on runner for Hugging Face Spaces (Docker, free CPU, no card).
Scans every 60 seconds and serves a tiny status page on port 7860 (Spaces needs a web page).
Space secrets: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, VERCEL_WEBHOOK_URL, WEBHOOK_SECRET.
Free Spaces go to sleep after ~48 hours without visitors: keep the GitHub Actions scanner as the main one.
Running both is safe: the website makes sure each alert is sent only once.
"""
import html
import os
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import cloud_tv_crawler as crawler

STATUS = {"last": "starting…", "ok": None, "runs": 0}


def loop():
    while True:
        try:
            out = crawler.run_once()
            mk = out["snapshot"]["markets"]
            STATUS.update(ok=time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()), runs=STATUS["runs"] + 1,
                          last=" | ".join(f"{s}: {m.get('state', m.get('error', '?'))}" for s, m in mk.items()))
        except Exception:
            STATUS["last"] = "error: " + traceback.format_exc(limit=2)
        time.sleep(int(os.getenv("SCAN_SECONDS", "60")))


class Page(BaseHTTPRequestHandler):
    def do_GET(self):
        body = (f"<h3>GOLD CRAWLER scanner</h3><p>Last scan: {STATUS['ok']} · scans: {STATUS['runs']}</p>"
                f"<p>{html.escape(STATUS['last'])}</p>").encode()
        self.send_response(200)
        self.send_header("content-type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    threading.Thread(target=loop, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", 7860), Page).serve_forever()
