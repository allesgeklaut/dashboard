"""Forward GET /<server>/metrics (Pyroclast: /stats too) to one LLM server.

Radiance has no key and the dashboard's actions have no login, so the two must
not share a network. This process is the only part of the dashboard stack on
radiance_llm: it takes no address, header or body from the caller, and follows
no redirect, so neither side can use it to reach the other.

Pyroclast has no key either and is treated like Radiance. Its /stats holds the
live counts: numbers only, no text of any request.

Strata's Nano (on the LAN) is read the same way. Its /metrics needs the service
key, which is added here so the dashboard does not need it in its configuration.
"""
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

UPSTREAMS = {
    "/glimmer/metrics": "http://radiance-glimmer:8000/metrics",
    "/qwen4/metrics": "http://radiance-qwen4:8000/metrics",
    "/pyroclast-qwen4/metrics": "http://pyroclast-qwen4:8083/metrics",
    "/pyroclast-qwen4/stats": "http://pyroclast-qwen4:8083/stats",
    "/pyroclast/metrics": "http://pyroclast-nano:8083/metrics",
    "/pyroclast/stats": "http://pyroclast-nano:8083/stats",
    "/nano/metrics": os.environ.get("STRATA_METRICS_URL", ""),
}
KEYED_PATH = "/nano/metrics"  # the only upstream that gets API_KEY
MAX_BYTES = 4 * 1024 * 1024
PORT = 8000


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None  # a 3xx then raises instead of being followed


_OPENER = build_opener(ProxyHandler({}), _NoRedirect)


class Handler(BaseHTTPRequestHandler):
    timeout = 10  # seconds a caller may take to send its request

    def do_GET(self):
        url = UPSTREAMS.get(self.path)
        key = os.environ.get("API_KEY", "").strip() if self.path == KEYED_PATH else None
        if not url or key == "":
            self.send_error(404)
            return
        headers = {"Authorization": "Bearer " + key} if key else {}
        try:
            with _OPENER.open(Request(url, headers=headers), timeout=2) as response:
                body = response.read(MAX_BYTES + 1)
                cut_short = bool(response.length)  # bytes announced but not sent
        # stopped, unreachable, redirect (ValueError if its Location is garbage), 4xx/5xx
        except (OSError, HTTPException, ValueError):
            self.send_error(502)
            return
        if cut_short or len(body) > MAX_BYTES:
            self.send_error(502)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass  # the dashboard polls every two seconds


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
