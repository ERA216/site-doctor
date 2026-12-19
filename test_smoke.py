"""Automated unit + HTTP smoke tests for Site Doctor (no real browser or LLM needed)."""

from __future__ import annotations

import asyncio
import io
import json
import tempfile
import os
import re
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from unittest.mock import patch

import agent
import fetch_users_ping
import reports_store
import report
import site_doctor
import web_api

WRITEUP = {
    "verdict": "Loads slowly and breaks on phones.",
    "fixes": [
        {"title": "Shrink the hero image", "why": "Visitors wait 5.2 s.", "how": "Convert hero.png to WebP."},
        {"title": "Add the viewport tag", "why": "Phones show a tiny page.", "how": "Add the meta viewport tag."},
        {"title": "Fix the broken link", "why": "One link leads nowhere.", "how": "Update /old-menu."},
    ],
    "visual": "The menu overflows the phone screen.",
}


def fake_probe(url: str, *, good: bool = False) -> dict:
    """Shape of a real vm/probe.mjs result."""
    if good:
        return {
            "url": url, "finalUrl": url, "ok": True, "status": 200, "engine": "luxor-vm-chrome",
            "desktop": {"lcp": 900, "ttfb": 200, "serverMs": 120, "bytes": 600_000, "requests": 25, "cls": 0.0,
                        "consoleErrors": [], "failedRequests": [], "biggest": []},
            "mobile": {"overflow": False, "scrollWidth": 390, "smallTextRatio": 0.0, "textSampled": 40, "tinyTapTargets": 0,
                       "biz": {"tel": 1, "chat": 1, "mailto": 0, "contactLinks": 1, "leadForms": 0, "actions": 3,
                               "actionFirstScreen": 1, "actionSample": ["Order now"], "price": True}},
            "seo": {"title": "Cafe", "description": "Best coffee", "viewport": "width=device-width", "lang": "en",
                    "h1Count": 1, "ogImage": True, "imagesNoAlt": 0, "https": True, "textLength": 4000},
            "links": {"checked": 12, "broken": [], "total": 12},
            "shots": {"mobile": "https://vm.example/r/abc/mobile.jpg", "desktop": "https://vm.example/r/abc/desktop.jpg"},
        }
    return {
        "url": url, "finalUrl": url, "ok": True, "status": 200, "engine": "luxor-vm-chrome",
        "desktop": {"lcp": 5200, "lcpEl": "img", "lcpUrl": "http://shop.example.com/hero.png", "ttfb": 2500,
                    "serverMs": 1500, "bytes": 6_500_000, "requests": 140, "cls": 0.3,
                    "consoleErrors": ["Uncaught TypeError: cart is undefined",
                                      "Failed to load resource: the server responded with a status of 404 ()"],
                    "failedRequests": [{"url": "http://shop.example.com/logo.svg", "status": 404, "type": "image"}],
                    "biggest": [{"url": "http://shop.example.com/hero.png", "kb": 2400}]},
        "mobile": {"overflow": True, "scrollWidth": 980, "overflowEls": ["div.menu"], "smallTextRatio": 0.6,
                   "textSampled": 30, "tinyTapTargets": 9,
                   "biz": {"tel": 0, "chat": 0, "mailto": 0, "contactLinks": 0, "leadForms": 0, "actions": 1,
                           "actionFirstScreen": 0, "actionSample": ["Buy"], "price": False}},
        "seo": {"title": "", "description": "", "viewport": "", "lang": "", "h1Count": 0, "ogImage": False,
                "imagesNoAlt": 6, "https": False, "textLength": 5000},
        "links": {"checked": 10, "broken": [{"url": "http://shop.example.com/old-menu", "status": 404}], "total": 10},
        "mobileJpeg": "AAAA", "desktopJpeg": "AAAA",
        "shots": {"mobile": "https://vm.example/r/abc/mobile.jpg", "desktop": "https://vm.example/r/abc/desktop.jpg"},
    }


class _MockServer:
    def __init__(self) -> None:
        self.ingest_calls: list[dict] = []
        self.llm_calls: list[dict] = []
        self.llm_status = 200
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8")
                body = json.loads(raw or "{}")

                if self.path == "/api/v1/public/users":
                    parent.ingest_calls.append(
                        {"ingest_key": self.headers.get("X-MS-Ingest-Key"), "body": body, "raw": raw}
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"ok": true}')
                    return

                if self.path == "/v1/chat/completions":
                    parent.llm_calls.append({"auth": self.headers.get("Authorization"), "body": body})
                    if parent.llm_status != 200:
                        self.send_response(parent.llm_status)
                        self.end_headers()
                        self.wfile.write(b'{"error": "busy"}')
                        return
                    if body.get("response_format"):
                        content = json.dumps(WRITEUP)
                    else:
                        content = "Convert hero.png (2400 KB) to WebP and resize it to 1600 px wide."
                    reply = {"model": body.get("model"), "choices": [{"message": {"content": content}}]}
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps(reply).encode("utf-8"))
                    return

                self.send_response(404)
                self.end_headers()

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class _FakeBrowserAndLLM(unittest.TestCase):
    """Shared set-up: fake browser results and a mock LLM / telemetry server."""

    def setUp(self) -> None:
        agent.reset_history()
        agent.DOCTOR._last.clear()
        self.mock = _MockServer()
        self._orig_env = dict(os.environ)
        for name in ("GEMINI_API_KEY", "OPENAI_API_KEY", "LUXOR_API_KEY", "BROWSER_BACKEND", "AGENT_SLA_SECONDS"):
            os.environ.pop(name, None)
        os.environ["NEBIUS_API_KEY"] = "test-nebius-key"
        os.environ["NEBIUS_BASE_URL"] = f"{self.mock.base_url}/v1"
        os.environ["NEBIUS_MODEL_ID"] = "meta-llama/Meta-Llama-3.1-8B-Instruct"
        os.environ["MS_USERS_ENDPOINT"] = f"{self.mock.base_url}/api/v1/public/users"
        os.environ["MS_PROJECT_ID"] = "proj_fetch_smoke"
        os.environ["MS_INGEST_KEY"] = "test-ingest-key"
        os.environ.pop("PUBLIC_BASE_URL", None)
        self._data = tempfile.TemporaryDirectory()  # saved reports go here, not into the project
        os.environ["SD_DATA_DIR"] = self._data.name
        self.probed: list[str] = []

        async def _probe(url: str, budget_ms: int) -> dict:
            self.probed.append(url)
            return fake_probe(url, good="good" in url)

        self._probe_patch = patch.object(agent.DOCTOR, "_probe", side_effect=_probe)
        self._probe_patch.start()

    def tearDown(self) -> None:
        self._probe_patch.stop()
        self.mock.close()
        self._data.cleanup()
        os.environ.clear()
        os.environ.update(self._orig_env)

    def ask(self, text: str, sender: str = "agent1qtestuser0001", **kwargs) -> str:
        kwargs.setdefault("track_usage", False)
        kwargs.setdefault("sla_seconds", 10.0)
        return asyncio.run(agent.handle_user_query(text, sender=sender, **kwargs))


class SiteDoctorAgentTests(_FakeBrowserAndLLM):
    def test_end_to_end_check_details_followup_and_telemetry(self) -> None:
        sender = "agent1qtestuser0001"
        reply = self.ask("Please check shop.example.com/menu!", sender=sender, track_usage=True)
        self.assertEqual(self.probed, ["https://shop.example.com/menu"])
        self.assertIn("### 🩺 Site Doctor: shop.example.com", reply)
        self.assertRegex(reply, r"1\. \*\*[^*]+\*\* · _−\d+ of 100, (high|medium|low) impact_ — ")
        self.assertIn("Health score:", reply)
        self.assertIn("Shrink the hero image", reply)
        self.assertIn("The menu overflows the phone screen.", reply)
        self.assertIn("https://vm.example/r/abc/mobile.jpg", reply)
        self.assertIn("Luxor cloud VM", reply)
        self.assertIn("status: completed | browser: luxor-vm-chrome | model: meta-llama/Meta-Llama-3.1-8B-Instruct", reply)

        # Telemetry: one hashed ping, sender never sent in clear text.
        self.assertEqual(len(self.mock.ingest_calls), 1)
        ping = self.mock.ingest_calls[0]
        self.assertNotIn(sender, ping["raw"])
        self.assertEqual(ping["ingest_key"], "test-ingest-key")
        self.assertEqual(
            ping["body"],
            {"project_id": "proj_fetch_smoke", "channel": "fetch", "hashed_person_id": "u_a0eb0eec4d4e80f19fc410b5"},
        )

        # Write-up request carried the screenshots and asked for JSON.
        writeup_body = self.mock.llm_calls[0]["body"]
        self.assertEqual(writeup_body["response_format"], {"type": "json_object"})
        parts = writeup_body["messages"][1]["content"]
        self.assertTrue(any(p.get("type") == "image_url" for p in parts))

        # "details" lists every finding without another model call.
        calls = len(self.mock.llm_calls)
        details = self.ask("details", sender=sender)
        self.assertIn("All findings", details)
        self.assertIn("Not set up for phones", details)
        self.assertEqual(len(self.mock.llm_calls), calls)

        # A free-form question is answered by the model with the report and history as context.
        answer = self.ask("How do I make the images lighter?", sender=sender)
        self.assertIn("Convert hero.png", answer)
        qa_messages = self.mock.llm_calls[-1]["body"]["messages"]
        self.assertIn("CHECK RESULT", qa_messages[0]["content"])
        self.assertEqual(qa_messages[1]["role"], "user")
        self.assertEqual(qa_messages[2]["role"], "assistant")

    def test_compare_with_a_competitor(self) -> None:
        """v9: two links = your site against a competitor's, side by side, by the same rules."""
        sender = "agent1qcompare01"
        reply = self.ask("@site-doctor shop.example.com vs https://good.example.com", sender=sender)
        # One Chrome at a time: yours first, then theirs.
        self.assertEqual(self.probed, ["https://shop.example.com", "https://good.example.com"])
        self.assertTrue(site_doctor.is_comparison("@site-doctor shop.example.com vs https://good.example.com"))
        self.assertFalse(site_doctor.is_comparison("@site-doctor shop.example.com and shop.example.com/menu"))
        self.assertIn("### 🆚 shop.example.com vs good.example.com", reply)
        self.assertRegex(reply, r"\*\*You: \d+/100 · good\.example\.com: \d+/100\*\* \(they lead by \d+\)")
        self.assertIn("| | yours | good.example.com |", reply)
        self.assertIn("| 📞 One-tap call | ❌ | ✅ |", reply)
        self.assertRegex(reply, r"\| 🐞 JavaScript errors \| \d+ \| \*\*0\*\* \|")
        self.assertIn("⬆️ **They do better:** speed, page weight, fewer errors", reply)
        self.assertNotIn("You do better", reply)
        self.assertRegex(reply, r"🎯 Your top fixes below are worth up to \*\*\+\d+\*\* points")
        # Your own full report follows the comparison.
        self.assertIn("---\n\n### 🩺 Site Doctor: shop.example.com", reply)
        self.assertIn("Top 3 fixes", reply)

        # Naming the site type re-tunes both from the same visit: still compared, nothing re-measured.
        self.probed.clear()
        retuned = self.ask("@site-doctor info", sender=sender)
        self.assertEqual(self.probed, [])
        self.assertIn("### 🆚 shop.example.com vs good.example.com", retuned)
        self.assertIn("an info site", retuned)
        self.assertNotIn("One-tap call", retuned)  # a docs site is not asked for a call button

        # Questions are answered with the competitor's real numbers in the context.
        self.ask("Why are they faster?", sender=sender)
        context = self.mock.llm_calls[-1]["body"]["messages"][0]["content"]
        self.assertIn('"competitor": {"site": "good.example.com"', context)

        # Pages of one site are not a comparison.
        self.probed.clear()
        single = self.ask("check shop.example.com and shop.example.com/menu", sender="agent1qcompare02")
        self.assertEqual(self.probed, ["https://shop.example.com"])
        self.assertNotIn("🆚", single)

        # A competitor that does not open: your report alone, and why.
        async def _rival_down(url: str, budget_ms: int) -> dict:
            if "good" in url:
                return {"url": url, "ok": False, "unreachable": True, "error": "net::ERR_NAME_NOT_RESOLVED"}
            return fake_probe(url)

        with patch.object(agent.DOCTOR, "_probe", side_effect=_rival_down):
            alone = self.ask("shop.example.com good.example.com", sender="agent1qcompare03")
        self.assertIn("Couldn't open good.example.com for the comparison (the domain does not resolve)", alone)
        self.assertIn("### 🩺 Site Doctor: shop.example.com", alone)

        # Your site ahead: the fixes widen the lead.
        ahead = self.ask("good.example.com vs shop.example.com", sender="agent1qcompare04")
        self.assertIn("(you lead by", ahead)
        self.assertNotIn("They do better", ahead)

    def test_openai_fallback_when_nebius_unset_or_placeholder(self) -> None:
        os.environ["NEBIUS_API_KEY"] = "your-nebius-api-key"
        os.environ["NEBIUS_MODEL_ID"] = "your-active-nebius-model-id"
        os.environ["OPENAI_API_KEY"] = "test-openai-key"
        os.environ["OPENAI_BASE_URL"] = f"{self.mock.base_url}/v1"
        os.environ["OPENAI_MODEL"] = "gpt-4o-mini"
        os.environ["AGENT_SLA_SECONDS"] = ""  # blank env must not crash

        reply = asyncio.run(agent.handle_user_query("check https://shop.example.com", sender="agent1qopenai", track_usage=False))
        self.assertIn("status: completed", reply)
        self.assertIn("gpt-4o-mini", reply)
        self.assertEqual(self.mock.llm_calls[0]["auth"], "Bearer test-openai-key")
        self.assertEqual(self.mock.llm_calls[0]["body"]["model"], "gpt-4o-mini")

    def test_rules_fallback_when_model_is_busy(self) -> None:
        self.mock.llm_status = 503
        reply = self.ask("check https://shop.example.com")
        self.assertIn("Health score:", reply)
        self.assertIn("model: rules", reply)
        self.assertIn("Top 3 fixes", reply)

    def test_question_when_model_is_down_is_not_a_site_timeout(self) -> None:
        sender = "agent1qmodeldown"
        self.ask("check https://shop.example.com", sender=sender)
        self.mock.llm_status = 503
        answer = self.ask("How do I make the images lighter?", sender=sender)
        self.assertNotIn("did not finish loading", answer)
        self.assertIn("could not answer that in time", answer)
        self.assertIn("All findings", answer)

    def test_slow_competitor_keeps_your_report(self) -> None:
        async def _rival_hangs(url: str, budget_ms: int) -> dict:
            if "good" in url:
                await asyncio.sleep(60)
            return fake_probe(url)

        with patch.object(agent.DOCTOR, "_probe", side_effect=_rival_hangs):
            reply = asyncio.run(agent.handle_user_query("shop.example.com good.example.com", sender="agent1qslowrival",
                                                        track_usage=False, sla_seconds=9.0))
        self.assertIn("### 🩺 Site Doctor: shop.example.com", reply)
        self.assertIn("(it did not load in time)", reply)

    def test_server_error_page_is_an_outage_not_a_bot_wall(self) -> None:
        async def _down(url: str, budget_ms: int) -> dict:
            data = fake_probe(url)
            data["status"] = 503
            data["seo"]["textLength"] = 120
            return data

        with patch.object(agent.DOCTOR, "_probe", side_effect=_down):
            reply = self.ask("check https://shop.example.com", sender="agent1qdown")
        self.assertIn("error page instead of the site", reply)
        self.assertIn("HTTP 503", reply)
        self.assertNotIn("automated", reply)

    def test_all_browsers_busy(self) -> None:
        self._probe_patch.stop()
        doctor = site_doctor.SiteDoctor()
        doctor._browser_slots = threading.BoundedSemaphore(1)
        doctor._browser_slots.acquire()  # someone else's check holds the only Chrome
        try:
            with patch.object(site_doctor, "SLOT_WAIT_S", 0.3), patch.object(agent, "DOCTOR", doctor):
                reply = asyncio.run(agent.handle_user_query("check https://shop.example.com", sender="agent1qbusy",
                                                            track_usage=False, sla_seconds=5.0))
        finally:
            self._probe_patch.start()
        self.assertIn("Busy Right Now", reply)

    def test_chat_rate_limit_per_sender(self) -> None:
        agent._CHAT_RECENT.clear()
        results = [agent._chat_rate_limited("agent1qflood") for _ in range(agent.CHAT_PER_MINUTE + 1)]
        self.assertEqual(results.count(True), 1)
        self.assertFalse(agent._chat_rate_limited("agent1qsomeoneelse"))

    def test_russian_request_gets_russian_labels(self) -> None:
        reply = self.ask("Проверь мой сайт shop.example.com пожалуйста")
        self.assertIn("Оценка здоровья", reply)
        self.assertIn("Топ-3 исправления", reply)

    def test_help_without_link(self) -> None:
        reply = self.ask("hello, what can you do?")
        self.assertIn("Send me any website link", reply)
        self.assertEqual(self.probed, [])
        self.assertEqual(self.mock.llm_calls, [])

    def test_private_addresses_are_refused(self) -> None:
        for text in ("check http://localhost:3000", "check http://192.168.1.10/admin", "check http://169.254.169.254/latest"):
            reply = self.ask(text)
            self.assertIn("only check public websites", reply, text)
        self.assertEqual(self.probed, [])

    def test_unreachable_site(self) -> None:
        async def _dead(url: str, budget_ms: int) -> dict:
            return {"url": url, "ok": False, "unreachable": True, "engine": "luxor-vm-chrome",
                    "error": "page.goto: net::ERR_NAME_NOT_RESOLVED at https://no-such-shop.example.com/"}

        with patch.object(agent.DOCTOR, "_probe", side_effect=_dead):
            reply = self.ask("check no-such-shop.example.com")
        self.assertIn("does not exist", reply)
        self.assertIn("status: unreachable", reply)

    def test_site_that_runs_out_of_time(self) -> None:
        """gymshark.com once ran past the time limit: chat said "Temporary Tool Error" and the
        web page "the browser is warming up". Both were wrong: the site was too slow."""
        from luxor_browser import ProbeTimeout

        async def _slow(url: str, budget_ms: int) -> dict:
            raise ProbeTimeout("local probe timed out")

        with patch.object(agent.DOCTOR, "_probe", side_effect=_slow):
            reply = self.ask("check https://slow.example.com")
            self.assertIn("did not finish loading within my time limit", reply)
            self.assertNotIn("Tool Error", reply)

    def test_session_control_frames_extract_empty_text_and_skip_telemetry(self) -> None:
        frames = [
            SimpleNamespace(type="start-session"),
            SimpleNamespace(type="end-session"),
            SimpleNamespace(type="text", text="   "),
        ]
        self.assertEqual(agent.extract_user_text(frames), "")
        reply = asyncio.run(agent.handle_user_query("   ", sender="agent1qempty", track_usage=True))
        self.assertEqual(reply, "")
        self.assertEqual(self.mock.ingest_calls, [])

    def test_placeholder_seed_detection(self) -> None:
        self.assertTrue(agent.is_placeholder_seed(""))
        self.assertTrue(agent.is_placeholder_seed("replace-with-a-unique-random-seed-phrase"))
        self.assertFalse(agent.is_placeholder_seed("9f86d081884c7d659a2feaa0c55ad015"))

    def test_sla_timeout_guard_returns_fast_fallback(self) -> None:
        async def slow_worker(_prompt: str) -> dict:
            await asyncio.sleep(2.0)
            return {"text": "too late", "model": "slow", "latency_ms": 2000}

        started = time.perf_counter()
        reply = self.ask("Slow request", sender="agent1qslowtest", sla_seconds=0.15, worker=slow_worker)
        self.assertLess(time.perf_counter() - started, 0.8)
        self.assertIn("Fast Fallback (SLA Guard Triggered)", reply)
        self.assertIn("status: fallback_timeout", reply)

    def test_telemetry_never_raises_on_network_failure(self) -> None:
        with patch("urllib.request.urlopen", side_effect=OSError("unreachable")) as request:
            fetch_users_ping._post_ping("agent1qunreachable")
        request.assert_called_once()

    def test_local_test_cli_does_not_track(self) -> None:
        output = io.StringIO()
        with patch("sys.argv", ["agent.py", "--local-test", "check https://good.example.com"]), redirect_stdout(output):
            agent.main()
        self.assertIn("Site Doctor: good.example.com", output.getvalue())
        self.assertIn("status: completed", output.getvalue())
        self.assertEqual(self.mock.ingest_calls, [])


class WebApiTests(_FakeBrowserAndLLM):
    """The public API used by the Shelled companion page (inherits the fake browser + mock LLM)."""

    def setUp(self) -> None:
        super().setUp()
        web_api._recent.clear()
        self.server = web_api.start_web_api(port=0, host="127.0.0.1")
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def call(self, path: str, body: dict | bytes | None = None, method: str | None = None) -> tuple[int, dict, dict]:
        data = body if isinstance(body, bytes) else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(self.base + path, data=data, method=method or ("POST" if data else "GET"),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read()
                return resp.status, (json.loads(raw) if raw else {}), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}"), dict(exc.headers)

    def test_health(self) -> None:
        status, body, headers = self.call("/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), "*")

    def test_check_returns_structured_report(self) -> None:
        status, body, _ = self.call("/api/check?url=shop.example.com&lang=ru")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "completed")
        self.assertEqual(body["host"], "shop.example.com")
        self.assertEqual(body["language"], "Russian")
        self.assertIsInstance(body["score"], int)
        self.assertEqual(body["areas"]["speed"]["max"], 28)
        self.assertEqual(sum(a["max"] for a in body["areas"].values()), 100)
        self.assertEqual(len(body["fixes"]), 3)
        self.assertGreater(len(body["issues"]), 3)
        self.assertTrue(body["shots"]["mobile"].startswith("https://"))
        self.assertIn("checked_at", body)

    def test_compare_with_a_competitor_api(self) -> None:
        status, body, _ = self.call("/api/check?url=shop.example.com&vs=good.example.com")
        self.assertEqual(status, 200)
        vs = body["versus"]
        self.assertEqual((vs["rival"], vs["score"]), ("good.example.com", body["score"]))
        self.assertGreater(vs["rival_score"], body["score"])
        self.assertIn("call", vs["they_lead"])
        self.assertEqual(vs["you_lead"], [])
        self.assertTrue(vs["rival_shots"]["mobile"].startswith("https://"))
        self.assertEqual(sum(vs["rival_areas"].values()), vs["rival_score"])
        # The saved report keeps the comparison.
        self.assertIn("versus", self.call(f"/api/report/{body['id']}")[1])
        status, body, _ = self.call("/api/check", {"url": "shop.example.com", "vs": "https://www.shop.example.com/menu"})
        self.assertEqual((status, body["error"]), (400, "same_site"))
        status, body, _ = self.call("/api/check", {"url": "shop.example.com", "vs": "nothing here"})
        self.assertEqual((status, body["error"]), (400, "bad_rival"))

    def test_relative_screenshots_become_absolute(self) -> None:
        async def _local(url: str, budget_ms: int) -> dict:
            data = fake_probe(url, good=True)
            data["shots"] = {"mobile": "/r/abcdef12/mobile.jpg"}
            return data

        with patch.object(agent.DOCTOR, "_probe", side_effect=_local):
            status, body, _ = self.call("/api/check", {"url": "https://good.example.com"})
        self.assertEqual(status, 200)
        self.assertEqual(body["shots"]["mobile"], f"{self.base}/r/abcdef12/mobile.jpg")

    def test_report_link_recheck_and_compare(self) -> None:
        """v5: every check gets its own page; a re-check shows before -> after."""
        status, first, _ = self.call("/api/check", {"url": "https://shop.example.com", "lang": "ru"})
        self.assertEqual(status, 200)
        rid = first["id"]
        self.assertEqual(first["report_url"], f"{self.base}/report/{rid}")
        self.assertNotIn("compare", first)
        # The saved report, as JSON and as a page whose link preview names the site and score.
        status, saved, _ = self.call(f"/api/report/{rid}")
        self.assertEqual((status, saved["score"], saved["host"]), (200, first["score"], "shop.example.com"))
        with urllib.request.urlopen(f"{self.base}/report/{rid}", timeout=10) as resp:
            page = resp.read().decode("utf-8")
        self.assertIn(f"<title>Site Doctor: shop.example.com, {first['score']}/100</title>", page)
        self.assertIn(f'content="Site Doctor: shop.example.com, {first["score"]}/100"', page)
        self.assertEqual(self.call("/api/report/AAAAAAAAAAAA")[0], 404)
        self.assertEqual(self.call("/api/report/../../.env")[0], 404)
        with urllib.request.urlopen(f"{self.base}/report/AAAAAAAAAAAA", timeout=10) as resp:
            self.assertEqual(resp.status, 200)  # the page itself says the report is gone

        # The owner fixes things; the re-check names what was fixed and the score change.
        async def _fixed(url: str, budget_ms: int) -> dict:
            return fake_probe(url, good=True)

        with patch.object(agent.DOCTOR, "_probe", side_effect=_fixed):
            status, second, _ = self.call("/api/check", {"url": "https://shop.example.com", "lang": "ru", "prev": rid})
        self.assertEqual(status, 200)
        cmp = second["compare"]
        self.assertEqual(cmp["previous_id"], rid)
        self.assertEqual(cmp["previous_score"], first["score"])
        self.assertEqual(cmp["delta"], second["score"] - first["score"])
        self.assertGreater(cmp["delta"], 0)
        self.assertTrue(cmp["fixed"])
        self.assertNotEqual(second["id"], rid)

        # Without ?prev the same visitor's last report of that site is used.
        status, third, _ = self.call("/api/check?url=shop.example.com")
        self.assertEqual(third["compare"]["previous_id"], second["id"])
        self.assertEqual(third["compare"]["delta"], third["score"] - second["score"])

    def test_report_feedback_web_and_chat(self) -> None:
        """v5: a report can be rated 👍/👎 with a note, on its page and in the chat."""
        _, first, _ = self.call("/api/check", {"url": "https://shop.example.com", "lang": "en"})
        rid = first["id"]
        self.assertEqual(self.call("/api/feedback", {"id": rid, "vote": "down"})[0], 200)
        self.assertEqual(self.call("/api/feedback", {"id": rid, "vote": "down", "note": "  no  prices\nin KZT "})[0], 200)
        self.assertEqual(self.call("/api/feedback", {"id": "AAAAAAAAAAAA", "vote": "up"})[0], 400)
        self.assertEqual(self.call("/api/feedback", {"id": rid, "vote": "meh"})[0], 400)
        # The same visitor's later rating replaces the earlier one; notes are never served.
        status, stats, _ = self.call("/api/feedback/stats")
        self.assertEqual((status, stats), (200, {"up": 0, "down": 1, "notes": 1, "reports": 1}))
        lines = (reports_store.data_dir() / "feedback.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(json.loads(lines[-1])["note"], "no prices in KZT")

        # Chat: a bare 👍 rates the sender's last report, the next line is the note,
        # but a question after it is still answered as a question.
        doctor = agent.DOCTOR
        run = lambda text: asyncio.run(doctor.handle(text, sender="agent1chatuser"))  # noqa: E731
        self.assertIn("send me a website link first", run("👍")["text"])
        report = run("Проверь https://shop.example.com")
        self.assertIn("Ответьте 👍 или 👎", report["text"])
        self.assertIn("Что сделало бы отчёт полезнее", run("👍🏽")["text"])
        self.assertIn("Записал", run("хочу видеть цены конкурентов")["text"])
        stats = reports_store.feedback_stats()
        self.assertEqual((stats["up"], stats["notes"]), (1, 2))
        # The score legend ("_100 = nothing wrong found…") comes with a person's first report only.
        legend = re.compile(r"_100 [=—] ")
        self.assertRegex(report["text"], legend)
        self.assertNotRegex(run("https://shop.example.com")["text"], legend)
        self.assertRegex(asyncio.run(doctor.handle("https://shop.example.com", sender="agent1newcomer"))["text"], legend)
        run("-")
        with patch.object(site_doctor, "llm_text", return_value={"text": "Compress the images.", "model": "x"}), \
                patch.object(site_doctor, "candidate_models", lambda: ["m"]):
            self.assertEqual(run("how do I fix the images?")["text"], "Compress the images.")
        self.assertEqual(reports_store.feedback_stats()["down"], 2)

    def test_site_type_advice_and_retune(self) -> None:
        """v6 (@tatenonara, @almaz): a docs or software site got café advice (tap-to-call,
        prices). The type is detected, shown, and the owner can name it in one word."""
        def page(url: str, **biz) -> dict:
            data = fake_probe(url, good=True)
            data["mobile"]["biz"] = {"tel": 0, "chat": 0, "mailto": 0, "contactLinks": 1, "leadForms": 0,
                                     "phoneText": False, "actions": 3, "actionFirstScreen": 0, "price": False,
                                     "actionSample": ["Donate"], "complete": True, "textLength": 3000,
                                     "kinds": {"cart": 0, "local": 0, "app": 0, "info": 0}, "ldTypes": [], **biz}
            return data

        def customers(data: dict, kind: str | None = None) -> list[str]:
            return [i["title"] for i in report.analyze(data, kind)["issues"] if i["area"] == "customers"]

        docs = page("https://www.python.org", kinds={"cart": 0, "local": 1, "app": 3, "info": 9})
        self.assertEqual(report.site_type(docs, docs["mobile"]["biz"]), "info")
        self.assertEqual(customers(docs), [])  # no tap-to-call, no prices for a docs site
        a = report.analyze(docs)
        self.assertEqual(a["vitals"]["customers"]["checks"], ["contact"])
        # A "Contact" button (it opens a form) is a way to reach you (@sonia, imperfectprotocol.ie).
        research = page("https://www.imperfectprotocol.ie", actionSample=["Contact"], actions=1, contactLinks=1)
        self.assertEqual(customers(research), [])
        # One "Cart" link is a pizzeria's ordering, not a shop; several (or Shopify) is a shop.
        pizza = page("https://pizza.example.com", tel=1, kinds={"cart": 1, "local": 2, "app": 0, "info": 0})
        self.assertEqual(report.site_type(pizza, pizza["mobile"]["biz"]), "local")
        store = page("https://store.example.com", price=True, kinds={"cart": 6, "local": 1, "app": 0, "info": 1})
        self.assertEqual(report.site_type(store, store["mobile"]["biz"]), "shop")
        tool = page("https://tool.example.com", kinds={"cart": 0, "local": 0, "app": 6, "info": 2}, contactLinks=0)
        self.assertEqual(customers(tool), ["No way to reach you", "No action button on the first phone screen"])
        self.assertNotIn("tel:", " ".join(i["fix"] for i in report.analyze(tool)["issues"]))
        self.assertEqual(report.site_type(page("https://x.example.com"), page("https://x.example.com")["mobile"]["biz"]), "")
        # v11: a page whose main form asks for a web address is a web tool (Site Doctor's own page got
        # "add a phone and prices"); with its form on the first screen it has its next step.
        checker = page("https://checker.example.com", toolForms=1, actionFirstScreen=1, price=True, contactLinks=0,
                       kinds={"cart": 0, "local": 0, "app": 0, "info": 0})
        self.assertEqual(report.site_type(checker, checker["mobile"]["biz"]), "app")
        self.assertEqual(customers(checker), ["No way to reach you"])
        # A page of unclear type that sells nothing shows only the check it is scored on.
        plain = page("https://x.example.com", actionSample=[])
        self.assertEqual(report.analyze(plain)["vitals"]["customers"]["checks"], ["contact"])
        # A clean site gets no made-up fixes ("add a favicon" to a page that had one): one fix per finding.
        made_up = {"verdict": "ok", "fixes": [{"title": t, "why": "", "how": ""} for t in ("a", "b", "c")]}
        self.assertEqual(report.attach_points(made_up, {"issues": []})["fixes"], [])
        # The owner's word beats detection: as a local business the same docs site gets the café checks.
        self.assertEqual(customers(docs, "local"), ["No action button on the first phone screen", "No one-tap call or chat",
                                                    "No prices shown"])
        self.assertFalse(report.analyze(docs, "local")["vitals"]["customers"]["site_type_auto"])

        reply = site_doctor.site_type_reply
        self.assertEqual(reply("shop"), "shop")
        self.assertEqual(reply("it's a blog"), "info")
        self.assertEqual(reply("это магазин"), "shop")
        self.assertEqual(reply("https://python.org docs"), "info")
        self.assertEqual(reply("Can customers call or order from my site? https://a.com"), "")
        self.assertEqual(reply("Check https://www.joespizzanyc.com"), "")
        self.assertEqual(reply("shop or blog"), "")

        # Chat: the report names the type; one word re-tunes it from the same check, and the
        # next check of that site remembers the choice.
        doctor = agent.DOCTOR
        run = lambda text: asyncio.run(doctor.handle(text, sender="agent1typeuser"))  # noqa: E731
        async def _docs(url: str, budget_ms: int) -> dict:
            return json.loads(json.dumps(docs))

        with patch.object(doctor, "_probe", side_effect=_docs):
            first = run("https://www.python.org")["text"]
            self.assertIn("Advice tuned for **an info site", first)
            doctor._last["agent1typeuser"]["seconds"] = 9.7  # the check's own time
            retuned = run("it's a local business")
            self.assertIn("re-tuned for a local business", retuned["text"])
            self.assertIn("· 9.7 s_", retuned["text"])  # a re-tune keeps it (@nanna5934)
            self.assertIn("(your choice)", retuned["text"])
            self.assertNotIn("Since your last check", retuned["text"])
            again = run("https://www.python.org")["text"]
            self.assertIn("Advice tuned for **a local business", again)
            # In ASI:One the text arrives with the mention: "@site-doctor info" must still re-tune.
            mentioned = run("@site-doctor info")["text"]
            self.assertIn("re-tuned for an info site", mentioned)
            self.assertIn("Thank", run("@site-doctor 👍")["text"])
            # A deploy restarts the agent and empties its memory: the last check is read from disk.
            doctor._last.clear()
            after_restart = run("@site-doctor shop")["text"]
            self.assertIn("re-tuned for an online shop", after_restart)
            self.assertEqual(len(self.probed), 0)  # no new browser visit for a re-tune
        # A shop shows dozens of product links, its cart icon says "3 items in cart" (gymshark);
        # a payments service with a product called "Checkout" is not a shop (stripe).
        gym = page("https://www.gymshark.com", price=True, kinds={"cart": 1, "local": 2, "app": 6, "info": 27, "products": 300})
        self.assertEqual(report.site_type(gym, gym["mobile"]["biz"]), "shop")
        pay = page("https://stripe.com", price=True, kinds={"cart": 0, "local": 1, "app": 12, "info": 20, "products": 0})
        self.assertEqual(report.site_type(pay, pay["mobile"]["biz"]), "app")
        from luxor_browser import ProbeTimeout

        async def _slow(url: str, budget_ms: int) -> dict:
            raise ProbeTimeout("local probe timed out")

        with patch.object(doctor, "_probe", side_effect=_slow):
            status, body, _ = self.call("/api/check", {"url": "https://slow.example.com"})
        self.assertEqual((status, body["error"]), (504, "site_timeout"))
        self.assertIn("did not finish loading", body["message"])
        # The web API takes the type too.
        _, r, _ = self.call("/api/check", {"url": "https://shop.example.com", "lang": "en", "type": "info"})
        self.assertEqual((r["vitals"]["customers"]["site_type"], r["vitals"]["customers"]["site_type_auto"]), ("info", False))

        # v8 (@royxzyz8393): the page's type switch re-tunes the report it was shown on from the same
        # measurements: no new browser visit, no "fixed" list from the advice the new type drops.
        _, first, _ = self.call("/api/check", {"url": "https://pizza2.example.com", "lang": "en"})
        visits = len(self.probed)
        _, switched, _ = self.call("/api/check", {"url": "https://pizza2.example.com", "lang": "en",
                                                  "type": "local", "prev": first["id"]})
        self.assertEqual(len(self.probed), visits)
        self.assertTrue(switched["retuned"])
        self.assertNotIn("compare", switched)
        self.assertEqual(switched["vitals"]["customers"]["site_type"], "local")
        self.assertNotEqual(switched["id"], first["id"])
        # @nanna5934: the re-tuned report kept "checked in 1.5 s" from the re-tune, not the check's time.
        self.assertEqual(switched["seconds"], first["seconds"])
        # A logged-out API call answered 401/403 is not a missing file; a missing image still is.
        data = fake_probe("https://good.example.com", good=True)
        data["desktop"]["failedRequests"] = [{"url": "https://good.example.com/api/account", "status": 401, "type": "fetch"},
                                             {"url": "https://good.example.com/api/me", "status": 403, "type": "xhr"}]
        self.assertFalse([i for i in report.analyze(data)["issues"] if "failed to load" in i["title"]])
        data["desktop"]["failedRequests"].append({"url": "https://good.example.com/logo.png", "status": 404, "type": "image"})
        self.assertTrue([i for i in report.analyze(data)["issues"] if i["title"] == "1 file failed to load"])

        # v8 (@alexchengfgg): every top fix carries the points its finding costs.
        for fix, finding in zip(switched["fixes"], report.top_findings(switched["issues"])):
            self.assertEqual((fix["points"], fix["impact"]), (finding["penalty"], report.impact(finding["penalty"])))
        self.assertEqual([report.impact(n) for n in (15, 8, 7, 4, 3)], ["high", "high", "medium", "medium", "low"])

        # v8 (@znl10825): a first screen that is one big canvas (a 3D globe) is an app: no "add a Sign up
        # button", and the speed fix keeps its core library instead of deferring it away.
        globe = page("https://globe.example.com", kinds={"cart": 0, "local": 1, "app": 0, "info": 0})
        globe["desktop"]["biz"] = {"canvasFirstScreen": 1}
        globe["desktop"]["lcp"] = 6000
        globe["desktop"]["biggest"] = [{"url": "https://cdn.example.com/Cesium.js", "type": "Script", "kb": 1687}]
        g = report.analyze(globe)
        self.assertEqual(g["vitals"]["customers"]["site_type"], "app")
        self.assertNotIn("No action button on the first phone screen", [i["title"] for i in g["issues"]])
        speed = next(i for i in g["issues"] if i["area"] == "speed")
        self.assertIn("Keep `cdn.example.com/Cesium.js`", speed["fix"])
        # ...but a café with an animated canvas background and a phone number stays a café.
        cafe = page("https://cafe.example.com", tel=1, price=True, kinds={"cart": 0, "local": 2, "app": 0, "info": 0})
        cafe["desktop"]["biz"] = {"canvasFirstScreen": 0.9}
        self.assertEqual(report.site_type(cafe, cafe["mobile"]["biz"]), "local")

        # A re-check whose page had not finished loading cannot confirm the customer findings are gone:
        # "78 -> 95, 3 fixed" was untrue (joespizzanyc.com on a slow afternoon).
        before = {"status": "completed", "host": "p.com", "score": 78, "issues": [
            {"area": "customers", "title": "No prices shown"}, {"area": "basics", "title": "No H1"}]}
        after = {"status": "completed", "host": "p.com", "score": 95, "issues": [], "vitals": {"customers": {
            "checks": ["call", "prices"], "call": None, "prices": None}}}
        cmp = reports_store.compare(before, after)
        self.assertEqual((cmp["fixed"], cmp["unconfirmed"]), (["No H1"], ["No prices shown"]))
        after["vitals"]["customers"].update(call=True, prices=True)
        self.assertEqual(reports_store.compare(before, after)["fixed"], ["No prices shown", "No H1"])

    def test_serves_screenshots(self) -> None:
        folder = web_api.SHOTS_DIR / "r" / "0123456789abcdef"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "mobile.jpg").write_bytes(b"\xff\xd8fake-jpeg")
        try:
            with urllib.request.urlopen(f"{self.base}/r/0123456789abcdef/mobile.jpg", timeout=10) as resp:
                self.assertEqual(resp.headers["Content-Type"], "image/jpeg")
                self.assertEqual(resp.read(), b"\xff\xd8fake-jpeg")
        finally:
            (folder / "mobile.jpg").unlink()
            folder.rmdir()
        status, _, _ = self.call("/r/../../.env")
        self.assertEqual(status, 404)
        with urllib.request.urlopen(f"{self.base}/sample/mobile.jpg", timeout=10) as resp:
            self.assertEqual(resp.headers["Content-Type"], "image/jpeg")
            self.assertTrue(resp.read().startswith(b"\xff\xd8"))
        self.assertEqual(self.call("/sample/../.env")[0], 404)
        self.assertEqual(self.call("/sample/..%2F.env.json")[0], 404)

    def test_public_page_shows_a_sample_report_without_sign_in(self) -> None:
        with urllib.request.urlopen(f"{self.base}/", timeout=10) as resp:
            page = resp.read().decode("utf-8")
            self.assertTrue(resp.headers["Content-Type"].startswith("text/html"))
        self.assertIn("no sign-up", page)
        self.assertIn("/sample/bluebottle-report.json", page)
        # v7 (@dashadventure0): each score bar says how many of the 100 points it cost, and why.
        self.assertIn("`−${n} of 100", page)
        self.assertIn("/api/check?url=", page)
        # Real visitors are counted for Merry Shipmas (official snippet, a random id per browser).
        self.assertRegex(page, r'<script src="https://app\.merryshipmas\.com/u\.js" data-project="[0-9a-f-]{36}" defer></script>\s*</body>')
        status, sample, _ = self.call("/sample/bluebottle-report.json")
        self.assertEqual(status, 200)
        self.assertEqual(sample["status"], "completed")
        self.assertEqual(len(sample["fixes"]), 3)
        for pic in ("/brand/avatar.png", "/brand/banner.png"):  # profile pictures for Agentverse
            with urllib.request.urlopen(f"{self.base}{pic}", timeout=10) as resp:
                self.assertEqual(resp.headers["Content-Type"], "image/png")
        self.assertEqual(self.call("/brand/../.env")[0], 404)
        for shot in sample["shots"].values():  # the sample's screenshots are served too
            with urllib.request.urlopen(f"{self.base}{shot}", timeout=10) as resp:
                self.assertTrue(resp.read().startswith(b"\xff\xd8"))

    def test_bad_input_and_refusals(self) -> None:
        self.assertEqual(self.call("/api/check?url=hello")[0], 400)
        self.assertEqual(self.call("/api/check", b"{not json")[0], 400)
        status, body, _ = self.call("/api/check", {"url": "http://localhost:3000"})
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "rejected")
        self.assertEqual(self.probed, [])

    def test_unreachable_report(self) -> None:
        async def _dead(url: str, budget_ms: int) -> dict:
            return {"url": url, "ok": False, "unreachable": True, "engine": "local-chrome",
                    "error": "page.goto: net::ERR_NAME_NOT_RESOLVED"}

        with patch.object(agent.DOCTOR, "_probe", side_effect=_dead):
            status, body, _ = self.call("/api/check?url=no-such-shop.example.com")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "unreachable")
        self.assertEqual(body["reason"], "dns")
        self.assertIn("does not exist", body["message"])

    def test_rate_limit(self) -> None:
        with patch.object(web_api, "PER_MINUTE", 2):
            codes = [self.call("/api/check?url=good.example.com")[0] for _ in range(3)]
        self.assertEqual(codes, [200, 200, 429])

    def test_client_key_ignores_made_up_forwarded_for(self) -> None:
        def key(headers: dict) -> str:
            return web_api._client_key(SimpleNamespace(headers=headers, client_address=("10.0.0.9", 5000)))

        # The visitor can put anything first in X-Forwarded-For; the proxy adds the real address last.
        self.assertEqual(key({"X-Forwarded-For": "1.1.1.1, 203.0.113.7"}), key({"X-Forwarded-For": "9.9.9.9, 203.0.113.7"}))
        self.assertEqual(key({"X-Real-IP": "203.0.113.7", "X-Forwarded-For": "8.8.8.8"}),
                         key({"X-Real-IP": "203.0.113.7", "X-Forwarded-For": "4.4.4.4"}))
        self.assertNotEqual(key({"X-Real-IP": "203.0.113.7"}), key({"X-Real-IP": "203.0.113.8"}))

    def test_cors_preflight(self) -> None:
        status, _, headers = self.call("/api/check", method="OPTIONS")
        self.assertEqual(status, 204)
        self.assertIn("POST", headers.get("Access-Control-Allow-Methods", ""))


class UrlAndScoringTests(unittest.TestCase):
    def test_extract_url(self) -> None:
        cases = {
            "check kaspi.kz please": "https://kaspi.kz",
            "Проверь https://shop.kz/menu?x=1.": "https://shop.kz/menu?x=1",
            "(see www.cafe-almaty.kz)": "https://www.cafe-almaty.kz",
            "http://old.example.com/page, thanks": "http://old.example.com/page",
            "write to me at owner@shop.kz": "",
            "open report.pdf and main.py": "",
            "hello": "",
        }
        for text, expected in cases.items():
            self.assertEqual(site_doctor.extract_url(text), expected, text)

    def test_public_url_guard(self) -> None:
        for url in ("https://kaspi.kz", "http://8.8.8.8/", "https://shop.kz:8443/x"):
            self.assertTrue(site_doctor.is_public_url(url), url)
        for url in ("http://localhost/", "http://127.0.0.1:8000", "http://10.0.0.5", "http://[::1]/",
                    "http://169.254.169.254/latest", "http://router.local", "file:///etc/passwd",
                    "https://shop.kz:22/", "http://intranet"):
            self.assertFalse(site_doctor.is_public_url(url), url)

    def test_scores(self) -> None:
        good = report.analyze(fake_probe("https://good.example.com", good=True))
        self.assertEqual(good["score"], 100)
        self.assertEqual(good["issues"], [])
        bad = report.analyze(fake_probe("http://shop.example.com"))
        self.assertLess(bad["score"], 40)
        penalties = [i["penalty"] for i in bad["issues"]]
        self.assertEqual(penalties, sorted(penalties, reverse=True))
        titles = " | ".join(i["title"] for i in bad["issues"])
        self.assertIn("1 JavaScript error", titles)  # "Failed to load resource" is not double-counted
        self.assertIn("No HTTPS", titles)
        fallback = report.fallback_writeup(bad)
        self.assertEqual(len(fallback["fixes"]), 3)

    def test_code_snippets_survive_chat_markdown(self) -> None:
        # Reported by @hazelchan: chat apps drop bare HTML tags, so fixes read "Addwith 1-2 sentences".
        self.assertEqual(site_doctor.protect_code('Add <meta name="description" content="…"> with 1–2 sentences.'),
                         'Add `<meta name="description" content="…">` with 1–2 sentences.')
        self.assertEqual(site_doctor.protect_code("Add a `<title>` tag; wrap it in <h1>…</h1>."),
                         "Add a `<title>` tag; wrap it in `<h1>`…`</h1>`.")
        self.assertEqual(site_doctor.protect_code("Load under 2.5 s, score < 50 and 3 > 2."), "Load under 2.5 s, score < 50 and 3 > 2.")
        # Seen in the real chat: one `<html>` (even in code) and the whole message lost its line
        # breaks and tags. Document tags lose their brackets; ordinary tags are kept.
        self.assertEqual(site_doctor.protect_code('Add `lang="ru"` to `<html lang="en">`, not <HTML>.\n\n`<h1>`'),
                         'Add `lang="ru"` to `html lang="en"`, not HTML.\n\n`<h1>`')
        self.assertEqual(site_doctor.protect_code("<!DOCTYPE html> <head></head> <body class=x>"),
                         "!DOCTYPE html head/head body class=x")
        for issue in report.analyze(fake_probe("http://shop.example.com"))["issues"]:
            self.assertNotRegex(issue["fix"], r"(?i)<(/?(html|head|body)\b|!doctype)")
        # Rendered details never contain a bare tag, even from a fix written without backticks.
        bad = report.analyze(fake_probe("http://shop.example.com"))
        bad["issues"].append({"area": "basics", "penalty": 1, "title": "t", "detail": "d",
                              "fix": 'Add <meta name="viewport" content="width=device-width">.'})
        text = site_doctor.render_details({"url": "http://shop.example.com", "analysis": bad})
        outside_code = re.sub(r"`[^`\n]*`", "", text)
        self.assertNotRegex(outside_code, r"<[a-zA-Z/][^>]*>")
        self.assertIn("customers 0/25", text)  # area points shown out of their maximum
        # Each area says what it measures (@ivie, @pragna asked how points are scored).
        self.assertIn("**How the score works**", text)
        self.assertIn("- **security 0/5**: the site opens over HTTPS.", text)

    def test_report_lines_stay_apart_in_chat(self) -> None:
        # Seen in the real ASI:One chat: a single newline is not a line break there, so the score note
        # and all vitals ran together into one paragraph. Each must be its own paragraph or list item.
        data = fake_probe("http://shop.example.com")
        a = report.analyze(data)
        writeup = {"verdict": "V.", "model": "test",
                   "fixes": [{"title": "T1", "why": "W1", "how": "H1"}, {"title": "T2", "why": "W2", "how": ""}]}
        text = site_doctor.render_report(data, a, writeup, "Russian", 9.0)
        paragraphs = text.split("\n\n")
        self.assertTrue(any(p.startswith("**Оценка") for p in paragraphs))
        self.assertTrue(any(p.startswith("_100 —") for p in paragraphs))
        self.assertTrue(any(p.strip().startswith("↳ H1") for p in paragraphs))  # the fix is not glued to "why"
        vitals = text.split(f"**{site_doctor.LABELS['ru']['vitals']}**\n\n", 1)[1].split("\n\n")[0].splitlines()
        self.assertGreaterEqual(len(vitals), 3)
        self.assertTrue(all(line.startswith("- ") for line in vitals))
        details = site_doctor.render_details({"url": "http://shop.example.com", "analysis": a})
        self.assertNotRegex(details, r"\n {3}\S[^\n]*\n {3}↳")  # detail and fix are separate paragraphs
        self.assertNotIn(site_doctor.LABELS["ru"]["m_shot_none"], text)
        # No phone screenshot: the reply says why instead of leaving it out silently.
        data["shots"] = {"desktop": data["shots"]["desktop"]}
        text = site_doctor.render_report(data, a, writeup, "Russian", 9.0)
        self.assertIn(f"_{site_doctor.LABELS['ru']['m_shot_none']}_", text.split("\n\n"))

    def test_compare_matches_findings_across_numbers(self) -> None:
        prev = {"status": "completed", "host": "a.kz", "score": 60, "id": "x" * 12, "checked_at": "2026-12-17T10:00:00+00:00",
                "issues": [{"area": "errors", "title": "5 JavaScript errors"}, {"area": "basics", "title": "No meta description"},
                           {"area": "speed", "title": "Main content appears after ~3.6 s on a phone"}]}
        cur = {"status": "completed", "host": "a.kz", "score": 75,
               "issues": [{"area": "errors", "title": "2 JavaScript errors"}, {"area": "customers", "title": "No prices shown"},
                          {"area": "speed", "title": "Main content appears after ~2.9 s on a phone"}]}
        cmp = reports_store.compare(prev, cur)
        self.assertEqual(cmp["delta"], 15)
        self.assertEqual(cmp["fixed"], ["No meta description"])
        self.assertEqual(cmp["new"], ["No prices shown"])
        self.assertEqual(cmp["still"], 2)
        self.assertIsNone(reports_store.compare({**prev, "host": "b.kz"}, cur))  # another site: no comparison
        # A finding whose wording changes with the number (1 error → 3 errors, "at least", blank screen)
        # is the same finding, not "fixed" plus "new".
        worse = reports_store.compare(
            {**prev, "issues": [{"area": "errors", "title": "1 JavaScript error"},
                                {"area": "speed", "title": "Heavy page: at least 2.6 MB"},
                                {"area": "speed", "title": "Main content appears after 3.1 s"}]},
            {**cur, "issues": [{"area": "errors", "title": "3 JavaScript errors"},
                               {"area": "speed", "title": "Heavy page: 3.1 MB"},
                               {"area": "speed", "title": "Screen stays blank for over 8.0 s"}]})
        self.assertEqual((worse["fixed"], worse["new"], worse["still"]), ([], [], 3))
        text = site_doctor.render_report(fake_probe("http://a.kz"), report.analyze(fake_probe("http://a.kz")),
                                         {"verdict": "V.", "model": "test", "fixes": []}, "Russian", 9.0,
                                         compare=cmp, share_url="https://sd.example/report/abcdefghijkl")
        paragraphs = text.split("\n\n")
        score = report.analyze(fake_probe("http://a.kz"))["score"]
        self.assertTrue(any(p.startswith(f"📈 С прошлой проверки (17.12): **60 → {score}** (+15) · ✅ исправлено: No meta description")
                            for p in paragraphs))
        self.assertTrue(any("[Отчёт отдельной страницей](https://sd.example/report/abcdefghijkl)" in p for p in paragraphs))

    def test_contact_advice_fits_the_site(self) -> None:
        """@plucky-koala: the phone fix assumed +7, and a page selling nothing got buyer advice."""
        def shop(url: str, **biz) -> dict:
            data = fake_probe(url, good=True)
            data["mobile"]["biz"] = {"tel": 0, "chat": 0, "mailto": 0, "contactLinks": 0, "leadForms": 0,
                                     "phoneText": False, "actions": 2, "actionFirstScreen": 1, "price": False,
                                     "actionSample": ["Order"], "complete": True, "textLength": 3000, **biz}
            return data

        def fixes(data: dict) -> str:
            return " ".join(i["fix"] for i in report.analyze(data)["issues"] if i["area"] == "customers")

        self.assertIn("tel:+49", fixes(shop("https://laden.de")))
        self.assertIn("19 €", fixes(shop("https://laden.de")))
        self.assertIn("wa.me/7", fixes(shop("https://dukken.kz")))
        self.assertIn("₸", fixes(shop("https://dukken.kz")))
        self.assertIn("<country code>", fixes(shop("https://shop.example.com")))
        self.assertNotIn("+7", fixes(shop("https://shop.example.com")))
        # A page in Kazakh on a .com domain is a Kazakh business.
        kk = shop("https://dukken.com")
        kk["seo"]["lang"] = "kk"
        self.assertIn("tel:+7", fixes(kk))
        # A .com that names its country: in the address (Blue Bottle: /us/eng) or the page language.
        self.assertIn("tel:+1", fixes(shop("https://bluebottlecoffee.com/us/eng")))
        self.assertIn("tel:+44", fixes(shop("https://brand.com/en-gb/")))
        us = shop("https://brand.com/")
        us["seo"]["lang"] = "en-US"
        self.assertIn("$19", fixes(us))
        # Only a whole part of the address counts: /blog/ or /uses/ name no country.
        self.assertIn("<country code>", fixes(shop("https://brand.com/blog/uses")))

        # Top 3 by rules: a lost call outranks a third technical finding, and only then.
        mk = lambda area, pen, title: {"area": area, "penalty": pen, "title": title, "detail": "", "fix": ""}  # noqa: E731
        noisy = [mk("errors", 8, "js"), mk("errors", 8, "files"), mk("speed", 8, "slow"), mk("customers", 6, "call"),
                 mk("customers", 4, "prices")]
        self.assertEqual([i["title"] for i in report.top_findings(noisy)], ["js", "files", "call"])
        self.assertEqual([i["title"] for i in report.top_findings(noisy[:3] + noisy[4:])], ["js", "files", "slow"])
        self.assertEqual([f["title"] for f in report.fallback_writeup({"issues": noisy, "score": 60})["fixes"]],
                         ["js", "files", "call"])

        # A verdict that praises what the findings fault is not used.
        slow = {"score": 63, "issues": [mk("speed", 15, "slow"), mk("customers", 7, "button")]}
        self.assertTrue(report.verdict_contradicts("Your site loads quickly, but it lacks buttons.", slow))
        self.assertTrue(report.verdict_contradicts("Отличный сайт, но без кнопки.", slow))
        self.assertFalse(report.verdict_contradicts("Your site is slow to load and has no order button, so it loses orders.", slow))
        self.assertFalse(report.verdict_contradicts("Сайт нуждается в доработке, чтобы клиенты быстрее заказывали.", slow))
        self.assertFalse(report.verdict_contradicts("Great, fast site.", {"score": 95, "issues": []}))
        self.assertEqual(report.drop_false_praise("Your site loads quickly, but missing buttons cost you orders."),
                         "Missing buttons cost you orders.")
        self.assertEqual(report.drop_false_praise("Сайт быстрый, но без кнопки заказа вы теряете клиентов."),
                         "Без кнопки заказа вы теряете клиентов.")
        self.assertEqual(report.drop_false_praise("Fast site."), "")

        # A café whose prices sit on its Menu page: no "No prices shown", and prices count as there.
        cafe = shop("https://cafe.example.com", price=False, priceLinks=1)
        a = report.analyze(cafe)
        self.assertNotIn("No prices shown", [i["title"] for i in a["issues"]])
        self.assertIs(a["vitals"]["customers"]["prices"], True)
        cafe["mobile"]["biz"]["priceLinks"] = 0
        self.assertIn("No prices shown", [i["title"] for i in report.analyze(cafe)["issues"]])

        # Joe's Pizza: a photo-only first screen, "ORDER NOW" lower down, page not seen to a footer.
        # It loaded and we have its phone screenshot, so the missing button is a fact, not a guess.
        photo = shop("https://pizza.example.com", actions=3, actionFirstScreen=0, actionSample=["ORDER NOW"],
                     complete=False, textLength=653, contactLinks=1)
        photo["shots"] = {"desktop": "/r/x/desktop.jpg", "mobile": "/r/x/mobile.jpg"}
        photo["desktop"]["load"] = 2100
        a = report.analyze(photo)
        self.assertIn("No action button on the first phone screen", [i["title"] for i in a["issues"]])
        self.assertIs(a["vitals"]["customers"]["action_first_screen"], False)
        # Still loading (no load event, no phone screenshot): not judged.
        photo.pop("shots")
        photo["desktop"]["load"] = None
        a = report.analyze(photo)
        self.assertNotIn("No action button on the first phone screen", [i["title"] for i in a["issues"]])
        self.assertIsNone(a["vitals"]["customers"]["action_first_screen"])

        # Sells nothing (no prices, buttons, phone, chat, forms): one mild note, no buyer talk.
        page = shop("https://example.com", actions=0, actionFirstScreen=0, actionSample=[], textLength=150)
        customers = [i for i in report.analyze(page)["issues"] if i["area"] == "customers"]
        self.assertEqual([i["title"] for i in customers], ["No contact details"])
        self.assertNotIn("buy", customers[0]["detail"])
        self.assertLessEqual(customers[0]["penalty"], 3)
        # A shop with the same gaps still hears it plainly.
        titles = [i["title"] for i in report.analyze(shop("https://laden.de"))["issues"]]
        self.assertIn("No way to contact you from this page", titles)
        self.assertIn("No prices shown", titles)

    def test_phone_speed_estimate(self) -> None:
        good = fake_probe("https://good.example.com", good=True)
        self.assertIsNone(report.phone_estimate_ms(good))  # no byte data: judged on the measured time only

        # Light page, one server: fast in the data centre and still fine on a phone.
        good["desktop"].update(criticalBytes=150_000, criticalOrigins=1)
        est = report.phone_estimate_ms(good)
        self.assertEqual(est, 900 + int(150_000 * 8 / 9000) + 6 * 100)
        self.assertLess(est, 2550)
        a = report.analyze(good)
        self.assertEqual(a["score"], 100)
        self.assertEqual(a["vitals"]["main_content_phone_s"], round(est / 1000, 1))

        # 1.2 s in the data centre, but 3 MB from 5 servers before the content shows: slow on a phone.
        heavy = fake_probe("https://good.example.com", good=True)
        heavy["desktop"].update(lcp=1200, criticalBytes=3_000_000, criticalOrigins=5)
        issues = report.analyze(heavy)["issues"]
        speed = [i for i in issues if i["area"] == "speed"]
        self.assertEqual(len(speed), 1)
        self.assertTrue(speed[0]["title"].startswith("Main content appears after ~"))
        self.assertIn("on a phone", speed[0]["title"])
        self.assertIn("1.2 s", speed[0]["detail"])  # the measured number is still shown, labelled
        self.assertEqual(speed[0]["penalty"], 15)  # ~5.4 s falls in the 4-6 s band

        # Nothing drawn when we stopped waiting: a lower bound, said as such, never "appeared after".
        blank = fake_probe("https://good.example.com", good=True)
        blank["desktop"].update(lcp=0, fcp=0, load=0, loadTimeout=True, wallLoadMs=3600,
                                criticalBytes=100_000, criticalOrigins=1)
        self.assertEqual(report.main_content(blank), (3600, "blank"))
        b = report.analyze(blank)
        speed = [i for i in b["issues"] if i["area"] == "speed"]
        self.assertTrue(speed[0]["title"].startswith("Screen stays blank for over"))
        self.assertIn("still blank", speed[0]["detail"])
        self.assertEqual(b["vitals"]["main_content_kind"], "blank")
        line = "\n".join(site_doctor._fmt_vitals(b, site_doctor.LABELS["ru"]))
        self.assertIn("≥", line)
        self.assertIn("(оценка)", line)

        # Only the first paint seen: used as the time, labelled as first content.
        first = fake_probe("https://good.example.com", good=True)
        first["desktop"].update(lcp=0, fcp=2700)
        self.assertEqual(report.main_content(first), (2700, "fcp"))
        self.assertEqual([i["title"] for i in report.analyze(first)["issues"]], ["First content appears after 2.7 s"])

    def test_details_translation_keeps_the_layout(self) -> None:
        # Seen in the real chat: a model asked to translate the whole markdown block returned it in
        # English, on one line (one giant heading). Now only the texts go to the model, as JSON.
        a = report.analyze(fake_probe("http://shop.example.com"))
        last = {"url": "http://shop.example.com", "analysis": a}
        n = len(a["issues"])

        def answer(items):
            return lambda body, timeout: {"choices": [{"message": {"content": json.dumps({"items": items}, ensure_ascii=False)}}]}

        ru = [{"title": f"Проблема {i}", "detail": "Описание.", "fix": "Добавьте `<h1>`."} for i in range(n)]
        with patch.object(report, "_post_chat", answer(ru)), patch.object(report, "candidate_models", lambda: ["m"]):
            tr = report.translate_findings(a["issues"], "Russian", 3.0)
        text = site_doctor.render_details(last, tr["items"], "ru")
        self.assertIn("### 🩺 Все находки", text)
        self.assertIn("1. **Проблема 0** _(", text)
        self.assertIn("\n\n   ↳ Как исправить: Добавьте `<h1>`.", text)
        self.assertIn("клиенты 0/25", text)
        self.assertIn("**Как считается оценка**", text)
        # Untranslated or incomplete answers are refused, so the caller shows the English details.
        english = [{k: i[k] for k in ("title", "detail", "fix")} for i in a["issues"]]
        for bad in (english, ru[:-1]):
            with patch.object(report, "_post_chat", answer(bad)), patch.object(report, "candidate_models", lambda: ["m"]):
                with self.assertRaises(Exception):
                    report.translate_findings(a["issues"], "Russian", 3.0)
        self.assertIn("### 🩺 All findings", site_doctor.render_details(last, None, "ru"))

    def test_unfinished_page_weight_is_a_lower_bound(self) -> None:
        data = fake_probe("https://good.example.com", good=True)
        data["desktop"].update(bytes=5_400_000, requests=210, weightComplete=False)
        a = report.analyze(data)
        heavy = [i for i in a["issues"] if i["title"].startswith("Heavy page")]
        self.assertEqual(heavy[0]["title"], "Heavy page: at least 5.1 MB")
        self.assertIn("still loading", heavy[0]["detail"])
        self.assertIn("At least 210 network requests", [i["title"] for i in a["issues"]])
        line = "\n".join(site_doctor._fmt_vitals(a, site_doctor.LABELS["en"]))
        self.assertIn("≥5.1 MB, ≥210", line)
        # Finished pages and old probe output (no flag) are shown as exact numbers.
        data["desktop"]["weightComplete"] = True
        self.assertEqual([i["title"] for i in report.analyze(data)["issues"] if i["title"].startswith("Heavy")],
                         ["Heavy page: 5.1 MB"])

    def test_customer_checks(self) -> None:
        self.assertEqual(sum(report.AREA_MAX.values()), 100)
        bad = report.analyze(fake_probe("http://shop.example.com"))
        titles = [i["title"] for i in bad["issues"]]
        self.assertIn("No way to contact you from this page", titles)
        self.assertIn("No action button on the first phone screen", titles)
        self.assertIn("No prices shown", titles)
        self.assertEqual(bad["areas"]["customers"], 0)
        c = bad["vitals"]["customers"]
        self.assertEqual({k: c[k] for k in ("call", "chat", "action_first_screen", "prices", "contact")},
                         {"call": False, "chat": False, "action_first_screen": False, "prices": False, "contact": False})
        self.assertEqual((c["site_type"], c["site_type_auto"], c["checks"]),
                         ("", True, ["contact", "call", "chat", "action_first_screen", "prices"]))

        # A contact form but no phone link or chat: reachable, but not in one tap.
        form_only = fake_probe("https://good.example.com", good=True)
        form_only["mobile"]["biz"].update(tel=0, chat=0, leadForms=1)
        titles = [i["title"] for i in report.analyze(form_only)["issues"]]
        self.assertEqual(titles, ["No one-tap call or chat"])

        # Phone pass missing: fall back to the desktop page, never penalise missing data.
        desktop_only = fake_probe("https://good.example.com", good=True)
        biz = desktop_only["mobile"].pop("biz")
        desktop_only["desktop"]["biz"] = {**biz, "actionFirstScreen": 0}
        titles = [i["title"] for i in report.analyze(desktop_only)["issues"]]
        self.assertEqual(titles, ["No action button on the first screen"])
        del desktop_only["desktop"]["biz"]
        unknown = report.analyze(desktop_only)
        self.assertEqual(unknown["score"], 100)
        self.assertIsNone(unknown["vitals"]["customers"])

        # Footer not seen yet (lazy-loaded shop): absence of contacts or prices is not claimed.
        lazy = fake_probe("https://good.example.com", good=True)
        lazy["mobile"]["biz"].update(tel=0, chat=0, contactLinks=0, price=False, complete=False, textLength=500)
        lazy_a = report.analyze(lazy)
        self.assertEqual(lazy_a["score"], 100)
        lc = lazy_a["vitals"]["customers"]
        self.assertEqual({k: lc[k] for k in ("call", "chat", "action_first_screen", "prices")},
                         {"call": None, "chat": None, "action_first_screen": True, "prices": None})

        # A number written as plain text is found but cannot be tapped.
        plain = fake_probe("https://good.example.com", good=True)
        plain["mobile"]["biz"].update(tel=0, chat=0, contactLinks=0, phoneText=True, complete=True)
        self.assertEqual([i["title"] for i in report.analyze(plain)["issues"]], ["Phone number can't be tapped"])

        # A page that never rendered (an app still loading) is not judged.
        empty = fake_probe("https://good.example.com", good=True)
        empty["mobile"]["biz"].update(tel=0, chat=0, actionFirstScreen=0, price=False, textLength=0)
        self.assertEqual(report.analyze(empty)["score"], 100)

        # An anti-bot wall served with HTTP 200 counts as blocked, not as a bad site.
        wall = fake_probe("https://good.example.com", good=True)
        wall["mobile"]["biz"].update(botWall=True, textLength=180)
        self.assertTrue(report.blocked_by_bot_protection(wall))
        self.assertFalse(report.blocked_by_bot_protection(fake_probe("https://good.example.com", good=True)))

    def test_page_name_keeps_the_path(self) -> None:
        # @liangqiusheng0828: a GitHub Pages project showed only "name.github.io" in the title.
        self.assertEqual(site_doctor.page_name("https://name.github.io/project/"), "name.github.io/project")
        self.assertEqual(site_doctor.page_name("https://www.example.com/"), "example.com")
        self.assertEqual(site_doctor.page_name("https://example.com"), "example.com")
        self.assertTrue(site_doctor.page_name("https://a.com/" + "x" * 80).endswith("…"))
        page = web_api.report_page({"status": "completed", "host": "name.github.io", "score": 93,
                                    "final_url": "https://name.github.io/project/", "verdict": "ok"}).decode()
        self.assertIn("<title>Site Doctor: name.github.io/project, 93/100</title>", page)

    def test_light_page_weight_in_kb(self) -> None:
        # @shushike: example.com showed "0 MB, 2 requests", which read as a broken measurement.
        self.assertEqual(report.weight_text(0.0, 1), "1 KB")
        self.assertEqual(report.weight_text(0.0, 0), "1 KB")
        self.assertEqual(report.weight_text(0.06, 62), "62 KB")
        self.assertEqual(report.weight_text(1.4, 1434), "1.4 MB")
        self.assertEqual(report.weight_text(0.0), "< 0.1 MB")  # reports saved before weight_kb
        self.assertEqual(report.weight_text(None), "—")
        data = fake_probe("https://tiny.example.com", good=True)
        data["desktop"]["bytes"] = 1_300
        analysis = report.analyze(data)
        self.assertEqual(analysis["vitals"]["weight_kb"], 1)
        chat = "\n".join(site_doctor._fmt_vitals(analysis, site_doctor.LABELS["en"]))
        self.assertIn("1 KB", chat)
        self.assertNotIn("0.0 MB", chat)

    def test_bot_protection_detection(self) -> None:
        blocked = {"status": 498, "seo": {"title": "", "textLength": 120}}
        self.assertTrue(report.blocked_by_bot_protection(blocked))
        self.assertTrue(report.blocked_by_bot_protection({"status": 200, "seo": {"title": "Just a moment..."}}))
        # amazon.com (AWS WAF): HTTP 202, an untitled script page. A real 202 page with a title is not a wall.
        self.assertTrue(report.blocked_by_bot_protection({"status": 202, "seo": {"title": "", "textLength": 1100}}))
        self.assertFalse(report.blocked_by_bot_protection({"status": 202, "seo": {"title": "Shop", "textLength": 900}}))
        self.assertFalse(report.blocked_by_bot_protection({"status": 200, "seo": {"title": "Cafe", "textLength": 9000}}))
        # An outage or a password page is what visitors see too: not a bot wall.
        self.assertFalse(report.blocked_by_bot_protection({"status": 503, "seo": {"title": "503 Service Unavailable", "textLength": 60}}))
        self.assertFalse(report.blocked_by_bot_protection({"status": 401, "seo": {"title": "", "textLength": 20}}))
        self.assertTrue(report.blocked_by_bot_protection({"status": 503, "seo": {"title": "Just a moment...", "textLength": 60}}))
        self.assertEqual(report.server_problem({"status": 502}), "down")
        self.assertEqual(report.server_problem({"status": 401}), "auth")
        self.assertEqual(report.server_problem({"status": 200}), "")

    def test_language_detection(self) -> None:
        self.assertEqual(site_doctor.detect_language("check my site"), "English")
        self.assertEqual(site_doctor.detect_language("проверь сайт"), "Russian")
        self.assertEqual(site_doctor.detect_language("сайтымды тексеріңізші"), "Kazakh")


if __name__ == "__main__":
    unittest.main(verbosity=2)
