"""
Public HTTP API for the Site Doctor companion page (built in Shelled AI) and for judges.

    GET  /api/health                    -> {"ok": true, "browser": ..., "model": ...}
    GET  /api/check?url=yourshop.com&lang=en[&prev=<id>] -> full report as JSON (with its id and page link;
                                        compared with the previous report of the same site)
    GET  /api/check?url=yourshop.com&vs=competitor.com -> the same, with "versus": both sites side by side
    POST /api/check  {"url": "...", "lang": "en|ru|kk", "prev": "<id>", "vs": "<competitor>"}
    POST /api/feedback {"id": "<report id>", "vote": "up|down", "note": "..."} -> rate a report
    GET  /api/feedback/stats -> how many 👍 / 👎 reports got (counts only)
    GET  /api/report/<id>               -> a saved report as JSON
    GET  /report/<id>                   -> the saved report as a page (to share and re-check)
    GET  /r/<run_id>/<desktop|mobile>.jpg  screenshots of local-Chrome checks
    GET  /sample/<name>.jpg|.json       the sample report (bluebottlecoffee.com) and its screenshots
    GET  /brand/<avatar|banner>.png     profile pictures (Agentverse)
    GET  /fonts/<name>.woff2            the page's fonts (Playfair, Golos Text, Caveat; SIL OFL)
    GET  /                              -> public page: sample report + "check a site", no sign-in

CORS is open so a page on another domain (app.shelled.ai previews) can call it.
Checks are limited per visitor and run at most two at a time (one real Chrome each).
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import os
import re
import threading
import time
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from local_browser import SHOTS_DIR
from luxor_browser import BrowserUnavailable, ProbeTimeout
import reports_store
from report import candidate_models
from report import SITE_TYPES
from site_doctor import COMPARE_SLA_S, DOCTOR, BrowserBusy, extract_url, extract_urls, page_name

LOGGER = logging.getLogger("site_doctor.web")

LANGS = {"en": "English", "ru": "Russian", "kk": "Kazakh", "kz": "Kazakh"}
MAX_PARALLEL = int(os.getenv("WEB_MAX_PARALLEL", "2") or 2)
PER_MINUTE = int(os.getenv("WEB_CHECKS_PER_MINUTE", "6") or 6)
DEADLINE_S = 15.0
_SHOT_RE = re.compile(r"^/r/([a-f0-9]{8,32})/(desktop|mobile)\.jpg$")
_SAMPLE_RE = re.compile(r"^/sample/([a-z0-9-]{1,40})\.(jpg|json)$")  # no dots or slashes: no way out
STATIC_DIR = Path(__file__).resolve().parent / "static"
SAMPLE_DIR = STATIC_DIR / "sample"
_SAMPLE_TYPES = {"jpg": "image/jpeg", "json": "application/json; charset=utf-8"}
_BRAND_RE = re.compile(r"^/brand/(avatar|banner)\.png$")  # profile pictures for Agentverse
_REPORT_PAGE_RE = re.compile(r"^/report/([A-Za-z0-9_-]{12})$")
_REPORT_API_RE = re.compile(r"^/api/report/([A-Za-z0-9_-]{12})$")
BRAND_DIR = STATIC_DIR / "brand"
_FONT_RE = re.compile(r"^/fonts/([a-z0-9-]{1,40})\.woff2$")  # the page's own fonts (OFL), no third-party requests
FONT_DIR = STATIC_DIR / "fonts"

_slots = threading.BoundedSemaphore(MAX_PARALLEL)
_loop: asyncio.AbstractEventLoop | None = None
_loop_lock = threading.Lock()


def _checks_loop() -> asyncio.AbstractEventLoop:
    """One long-lived event loop for all web checks. A probe returns as soon as its result is
    printed and closes Chrome in the background; with a fresh asyncio.run() per request that
    background step was cut off when the loop closed ("Event loop is closed")."""
    global _loop
    with _loop_lock:
        if _loop is None:
            _loop = asyncio.new_event_loop()
            threading.Thread(target=_loop.run_forever, name="web-checks", daemon=True).start()
        return _loop
_recent: dict[str, deque] = defaultdict(deque)
_recent_lock = threading.Lock()

# The public page: a real sample report, plus "check your own site" without any sign-in.
# The tiny page below is only a fallback if static/index.html is missing.
FALLBACK_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Site Doctor API</title>
<style>body{font:16px/1.5 system-ui,sans-serif;max-width:640px;margin:40px auto;padding:0 16px;color:#1d2433}
input,button{font:inherit;padding:10px 12px;border-radius:8px;border:1px solid #c9cfdb}button{background:#1d6ef2;color:#fff;border:0;cursor:pointer}
pre{background:#f4f6fa;padding:12px;border-radius:8px;overflow:auto;max-height:420px;font-size:13px}</style></head>
<body><h1>🩺 Site Doctor API</h1>
<p>Checks any public website in Chrome (desktop + a phone-sized screen): can visitors reach you or buy, and what slows them down. Returns a score with 3 concrete fixes.
Chat with the agent in ASI:One, or try the API here.</p>
<form id="f"><input id="u" placeholder="yourshop.com" size="32" required> <button>Check</button></form>
<p id="s"></p><pre id="o">GET /api/check?url=example.com&amp;lang=en</pre>
<script>
f.onsubmit=async e=>{e.preventDefault();s.textContent='Checking in Chrome… (~10 s)';o.textContent='';
const r=await fetch('/api/check?url='+encodeURIComponent(u.value));const j=await r.json();
s.textContent=j.score!=null?('Score '+j.score+'/100 — '+j.verdict):(j.message||j.error||'');o.textContent=JSON.stringify(j,null,1)};
</script></body></html>"""


def _home_page() -> bytes:
    try:
        page = (STATIC_DIR / "index.html").read_bytes()
    except OSError:
        return FALLBACK_PAGE.encode("utf-8")
    if os.getenv("SD_COUNT_VISITORS", "1") == "0":
        # Local development: the builder's own test visits must not count as real users.
        page = re.sub(rb"<!-- Merry Shipmas visitor counter[^\n]*\n<script src=\"https://app\.merryshipmas\.com/u\.js\"[^\n]*\n", b"", page)
    return page


HOME_PAGE = _home_page()


def report_page(report: dict | None) -> bytes:
    """The public page, with the link preview (Telegram, WhatsApp) naming the site and its score."""
    page = HOME_PAGE.decode("utf-8")
    if not report or report.get("status") != "completed":
        return HOME_PAGE
    name = page_name(report.get("final_url") or report.get("url") or "") or report.get("host")
    title = html.escape(f"Site Doctor: {name}, {report.get('score')}/100", quote=True)
    desc = html.escape(str(report.get("verdict") or "")[:200], quote=True)
    # Functions, not templates: a backslash in a verdict must not be read as a group reference.
    page = re.sub(r"<title>[^<]*</title>", lambda _: f"<title>{title}</title>", page, count=1)
    page = re.sub(r'(<meta property="og:title" content=")[^"]*"', lambda m: f'{m.group(1)}{title}"', page, count=1)
    if desc:
        page = re.sub(r'(<meta property="og:description" content=")[^"]*"', lambda m: f'{m.group(1)}{desc}"', page, count=1)
    return page.encode("utf-8")


def _client_key(handler: BaseHTTPRequestHandler) -> str:
    # The visitor's address as Railway's edge proxy sets it: X-Real-IP is overwritten by the edge,
    # and in X-Forwarded-For only the LAST entry is added by the proxy (the first one is whatever
    # the visitor sent, so a made-up value per request used to skip the limit).
    real = handler.headers.get("X-Real-IP", "").strip()
    forwarded = [p.strip() for p in handler.headers.get("X-Forwarded-For", "").split(",") if p.strip()]
    ip = real or (forwarded[-1] if forwarded else handler.client_address[0])
    return hashlib.sha256(ip.encode()).hexdigest()[:16]  # never keep raw IPs


def _rate_limited(key: str) -> bool:
    now = time.monotonic()
    with _recent_lock:
        q = _recent[key]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= PER_MINUTE:
            return True
        q.append(now)
        if len(_recent) > 2048:  # forget visitors with no check in the last minute
            for k in [k for k, v in _recent.items() if not v or now - v[-1] > 60]:
                del _recent[k]
        return False


def _absolute(shots: dict, base: str) -> dict:
    return {k: (v if str(v).startswith("http") else f"{base}{v}") for k, v in (shots or {}).items()}


def public_report(report: dict, base_url: str) -> dict:
    """A report as the page and API return it: absolute screenshot links and its page link."""
    report = dict(report)
    if report.get("shots"):
        report["shots"] = _absolute(report["shots"], base_url)
    if (report.get("versus") or {}).get("rival_shots"):
        report["versus"] = {**report["versus"], "rival_shots": _absolute(report["versus"]["rival_shots"], base_url)}
    if report.get("id"):
        report["report_url"] = f"{base_url}/report/{report['id']}"
    return report


def run_check(url_text: str, lang: str, client: str, base_url: str, prev: str = "", kind: str = "",
              vs: str = "") -> tuple[int, dict]:
    """Run one website check for the API (with `vs`: against a competitor's site).
    Returns (http_status, json_body)."""
    url = extract_url(url_text or "")
    if not url:
        return 400, {"status": "error", "error": "bad_url", "message": "Send a website address, e.g. yourshop.com"}
    rival = extract_url(vs or "") if (vs or "").strip() else ""
    if (vs or "").strip() and not rival:
        return 400, {"status": "error", "error": "bad_rival", "message": "Send the competitor's address, e.g. theirshop.com"}
    if rival and len(extract_urls(f"{url} {rival}")) < 2:
        return 400, {"status": "error", "error": "same_site", "message": "That is the same website: send a competitor's site."}
    language = LANGS.get((lang or "en").lower()[:2], "English")
    if not _slots.acquire(timeout=20):
        return 429, {"status": "error", "error": "busy", "message": "Too many checks right now, try again in a minute."}
    # A comparison opens the two sites one after the other: a longer limit, still under 20 s.
    limit = COMPARE_SLA_S if rival else DEADLINE_S
    started = time.perf_counter()
    try:
        sender = f"web:{client}"
        if rival:
            job = DOCTOR.compare(url, rival, url_text, sender, limit - 0.5, language=language,
                                 kind=kind if kind in SITE_TYPES else None)
        else:
            job = DOCTOR.check(url, url_text, sender, limit - 0.5, language=language,
                               previous_id=prev if reports_store.valid_id(prev) else None,
                               kind=kind if kind in SITE_TYPES else None)
        future = asyncio.run_coroutine_threadsafe(asyncio.wait_for(job, timeout=limit), _checks_loop())
        try:
            result = future.result(timeout=limit + 2)
        except BaseException:
            future.cancel()  # do not leave the check running in the background
            raise
    except (asyncio.TimeoutError, TimeoutError):
        return 504, {"status": "error", "error": "timeout", "url": url,
                     "message": f"The website did not finish loading within {int(limit)} seconds."}
    except ProbeTimeout as exc:
        # The browser worked; the site did not answer in time. Saying "warming up" here was wrong.
        LOGGER.warning("Probe timed out: %s", exc)
        return 504, {"status": "error", "error": "site_timeout",
                     "message": "The site did not finish loading within the time limit. Very slow sites lose most "
                                "phone visitors too. Try again (a second visit is often faster) or a lighter page."}
    except BrowserBusy:
        return 429, {"status": "error", "error": "busy", "message": "Too many checks right now, try again in a minute."}
    except BrowserUnavailable as exc:
        LOGGER.warning("Browser unavailable: %s", exc)
        return 503, {"status": "error", "error": "browser_unavailable", "message": "The browser is warming up, try again shortly."}
    except Exception as exc:  # noqa: BLE001
        LOGGER.error("API check failed: %s: %s", type(exc).__name__, exc)
        return 500, {"status": "error", "error": "internal", "message": "The check failed, please try again."}
    finally:
        _slots.release()
    report = public_report(result.get("report") or {}, base_url)
    report["latency_ms"] = int((time.perf_counter() - started) * 1000)
    return 200, report


class Handler(BaseHTTPRequestHandler):
    server_version = "SiteDoctor/1.0"

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - quiet access log
        return

    def _base_url(self) -> str:
        public = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
        if public:
            return public
        proto = self.headers.get("X-Forwarded-Proto", "http").split(",")[0].strip()
        host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "localhost"
        return f"{proto}://{host}"

    def _cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        # Lets an https page (e.g. a Shelled preview) call this API on the builder's own machine.
        self.send_header("Access-Control-Allow-Private-Network", "true")

    def _send(self, status: int, body: bytes, ctype: str, cache: str = "no-store") -> None:
        self.send_response(status)
        self._cors()
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, payload: dict) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            return self._send(200, HOME_PAGE, "text/html; charset=utf-8", "public, max-age=60")
        if path == "/api/health":
            models = candidate_models()
            return self._json(200, {"ok": True, "service": "site-doctor", "browser": DOCTOR.engine_status(),
                                    "model": models[0] if models else "rules"})
        if path == "/api/feedback/stats":
            return self._json(200, reports_store.feedback_stats())
        if path == "/api/check":
            q = parse_qs(parsed.query)
            return self._check(q.get("url", [""])[0], q.get("lang", ["en"])[0], q.get("prev", [""])[0],
                               q.get("type", [""])[0], q.get("vs", [""])[0])
        match = _REPORT_API_RE.match(path)
        if match:
            saved = reports_store.load(match.group(1))
            if saved:
                return self._json(200, public_report(saved, self._base_url()))
            return self._json(404, {"status": "error", "error": "not_found",
                                    "message": "This report does not exist or has expired."})
        match = _REPORT_PAGE_RE.match(path)
        if match:  # the page loads the report itself; unknown ids get the page with a notice
            return self._send(200, report_page(reports_store.load(match.group(1))), "text/html; charset=utf-8", "no-cache")
        match = _SHOT_RE.match(path)
        if match:
            file = SHOTS_DIR / "r" / match.group(1) / f"{match.group(2)}.jpg"
            if file.is_file():
                return self._send(200, file.read_bytes(), "image/jpeg", "public, max-age=604800, immutable")
        match = _SAMPLE_RE.match(path)
        if match:
            file = SAMPLE_DIR / f"{match.group(1)}.{match.group(2)}"
            if file.is_file():
                return self._send(200, file.read_bytes(), _SAMPLE_TYPES[match.group(2)], "public, max-age=3600")
        match = _BRAND_RE.match(path)
        if match:
            file = BRAND_DIR / f"{match.group(1)}.png"
            if file.is_file():
                return self._send(200, file.read_bytes(), "image/png", "public, max-age=86400")
        match = _FONT_RE.match(path)
        if match:
            file = FONT_DIR / f"{match.group(1)}.woff2"
            if file.is_file():
                return self._send(200, file.read_bytes(), "font/woff2", "public, max-age=604800")
        return self._json(404, {"status": "error", "error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path not in ("/api/check", "/api/feedback"):
            return self._json(404, {"status": "error", "error": "not_found"})
        try:
            length = min(int(self.headers.get("Content-Length", "0") or 0), 4096)
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return self._json(400, {"status": "error", "error": "bad_json"})
        if not isinstance(body, dict):
            return self._json(400, {"status": "error", "error": "bad_json"})
        if path == "/api/feedback":
            return self._feedback(str(body.get("id", "")), str(body.get("vote", "")), str(body.get("note", "")))
        return self._check(str(body.get("url", "")), str(body.get("lang", "en")), str(body.get("prev", "")),
                           str(body.get("type", "")), str(body.get("vs", "")))

    def _feedback(self, report_id: str, vote: str, note: str) -> None:
        client = _client_key(self)
        if _rate_limited(f"feedback:{client}"):
            return self._json(429, {"status": "error", "error": "rate_limited"})
        try:
            line = reports_store.add_feedback(report_id[:20], vote, note[:500], who=reports_store.owner_key(f"web:{client}"))
        except OSError as exc:
            LOGGER.warning("Feedback not saved: %s", exc)
            return self._json(500, {"status": "error", "error": "internal"})
        if not line:
            return self._json(400, {"status": "error", "error": "bad_feedback"})
        LOGGER.info("Feedback %s for %s (%s)%s", line["vote"], line["host"], report_id,
                    f": {line['note'][:200]}" if line["note"] else "")
        return self._json(200, {"status": "ok"})

    def _check(self, url_text: str, lang: str, prev: str = "", kind: str = "", vs: str = "") -> None:
        client = _client_key(self)
        # A comparison checks two sites: it counts as two checks.
        if _rate_limited(client) or (vs.strip() and _rate_limited(client)):
            return self._json(429, {"status": "error", "error": "rate_limited",
                                    "message": f"Up to {PER_MINUTE} checks per minute, please wait a bit."})
        status, payload = run_check(url_text[:500], lang, client, self._base_url(), prev[:20], kind[:10], vs[:500])
        return self._json(status, payload)


def start_web_api(port: int | None = None, host: str | None = None) -> ThreadingHTTPServer | None:
    """Start the API in a background thread. Port: $PORT (hosting) or $WEB_PORT (default 8080).
    Binds to 0.0.0.0 on hosting ($PORT set), otherwise to 127.0.0.1 unless $WEB_HOST says otherwise."""
    if port is None:
        raw = os.getenv("PORT", "").strip() or os.getenv("WEB_PORT", "8080").strip()
        if not raw.isdigit() or raw == "0":
            return None
        port = int(raw)
    if host is None:
        host = os.getenv("WEB_HOST", "").strip() or ("0.0.0.0" if os.getenv("PORT", "").strip() else "127.0.0.1")
    (SHOTS_DIR / "r").mkdir(parents=True, exist_ok=True)
    try:
        removed = reports_store.cleanup()
        if removed:
            LOGGER.info("Removed %d expired reports", removed)
    except OSError:
        pass
    try:
        server = ThreadingHTTPServer((host, port), Handler)
    except OSError as exc:
        LOGGER.error("Web API could not start on %s:%s: %s", host, port, exc)
        return None
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="web-api", daemon=True).start()
    LOGGER.info("Web API listening on http://%s:%s", host, server.server_address[1])
    return server


if __name__ == "__main__":  # run only the web API (no uAgent), for local testing
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parent / ".env")
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(name)s: %(message)s")
    DOCTOR.start()
    srv = start_web_api()
    if srv:
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            srv.shutdown()
