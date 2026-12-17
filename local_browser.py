"""
Fallback browser: runs the same vm/probe.mjs on this machine with a local Chrome.

Used when the Luxor VM is not available (for example while the Luxor workspace
network is restricted) and for local development. Screenshots are written to
./shots/r/<run_id>/ and get public links only when PUBLIC_BASE_URL is set
(the deployed agent serves ./shots at that address).
"""

from __future__ import annotations

import asyncio
import os
import shutil
import uuid
from pathlib import Path

from luxor_browser import BrowserUnavailable, parse_probe_output

ROOT = Path(__file__).resolve().parent
PROBE = ROOT / "vm" / "probe.mjs"
SHOTS_DIR = ROOT / "shots"

_CANDIDATES = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
)


def find_chrome() -> str:
    env = os.getenv("CHROME_PATH", "").strip()
    if env == "bundled":  # Playwright's own Chromium (the Docker image ships it)
        return env
    if env and Path(env).exists():
        return env
    for path in _CANDIDATES:
        if Path(path).exists():
            return path
    local = os.getenv("LOCALAPPDATA")
    if local:
        p = Path(local) / "Google" / "Chrome" / "Application" / "chrome.exe"
        if p.exists():
            return str(p)
    return ""


class LocalBrowser:
    engine = "local-chrome"

    def __init__(self) -> None:
        self.chrome = find_chrome()
        self.node = shutil.which("node") or ""

    @property
    def available(self) -> bool:
        return bool(self.chrome and self.node and (ROOT / "vm" / "node_modules" / "playwright-core").exists())

    @property
    def public_url(self) -> str:
        return os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")

    async def probe(self, url: str, budget_ms: int = 9000) -> dict:
        if not self.available:
            raise BrowserUnavailable("no local Chrome/Node/playwright-core found")
        run_id = uuid.uuid4().hex[:16]
        env = {**os.environ, "SD_CHROME": self.chrome, "SD_WWW": str(SHOTS_DIR / "r")}
        proc = await asyncio.create_subprocess_exec(
            self.node, str(PROBE), url, run_id, str(int(budget_ms)),
            cwd=str(ROOT / "vm"), env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=budget_ms / 1000 + 5)
        except asyncio.TimeoutError as exc:
            proc.kill()
            raise BrowserUnavailable("local probe timed out") from exc
        data = parse_probe_output(stdout.decode("utf-8", errors="replace"))
        # Absolute when PUBLIC_BASE_URL is known; otherwise relative to the web API,
        # which serves ./shots and turns these into absolute links per request.
        base = self.public_url
        data["shots"] = {
            kind: f"{base}/r/{run_id}/{kind}.jpg"
            for kind in ("desktop", "mobile")
            if data.get(f"{kind}Jpeg")
        }
        return data
