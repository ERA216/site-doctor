"""
The agent's computer: a sticky Luxor Sandbox VM running real Chrome.

On start-up the agent calls ``ensure_ready()`` once (in the background). It reuses the
VM tagged ``site-doctor-browser`` if one exists, otherwise creates it, uploads the
files from ``vm/`` and runs ``vm/setup.sh`` (installs Chrome, starts Chrome as a
service with CDP on loopback, and a static server for screenshots). Port 8080 is
exposed through a Luxor preview URL so screenshots have public links.

Each check is a single ``exec`` of ``vm/probe.mjs`` inside the VM, so the slow parts
(page load, screenshots, link checks) all happen next to the browser.
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import threading
import time
import uuid
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger("site_doctor.luxor")

VM_DIR = Path(__file__).resolve().parent / "vm"
VM_FILES = ("probe.mjs", "setup.sh", "chrome-cdp.service", "sd-www.service")
TAG = "site-doctor-browser"
JSON_MARKER = "__SD_JSON__"


class BrowserUnavailable(RuntimeError):
    """The Luxor browser VM is not ready (still warming up or failed)."""


class ProbeTimeout(BrowserUnavailable):
    """The browser ran but the site did not give a result within the time limit."""


def _as_text(data: Any) -> str:
    if data is None:
        return ""
    if isinstance(data, (bytes, bytearray)):
        return bytes(data).decode("utf-8", errors="replace")
    return str(data)


def parse_probe_output(stdout: str) -> dict:
    """Return the JSON object printed by probe.mjs (ignores any other output)."""
    for line in reversed(stdout.splitlines()):
        idx = line.find(JSON_MARKER)
        if idx != -1:
            return json.loads(line[idx + len(JSON_MARKER):])
    raise BrowserUnavailable("probe returned no result")


class LuxorBrowser:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._client = None
        self._sb = None
        self._public_url = ""
        self._ready = False
        self._warming = False
        self._last_error = ""

    @property
    def ready(self) -> bool:
        return self._ready

    @property
    def last_error(self) -> str:
        return self._last_error

    @property
    def public_url(self) -> str:
        return self._public_url

    # ---------- set-up ----------
    def _write_file(self, sb, path: str, content: bytes) -> None:
        cmd = f"mkdir -p {shlex.quote(str(Path(path).parent.as_posix()))} && cat > {shlex.quote(path)}"
        result = sb.exec("bash", "-c", cmd, input=content, timeout=60)
        if result.exit_code != 0:
            raise BrowserUnavailable(f"upload of {path} failed: {_as_text(result.stderr)[:200]}")

    def _find_or_create(self):
        from luxor_ai import Client

        if self._client is None:
            self._client = Client()
        for sb in self._client.list(tags=[TAG]):
            state = (sb.state or "").upper()
            if "RUNNING" in state:
                LOGGER.info("Reusing Luxor browser VM %s", sb.id)
                return sb
            if "PAUSED" in state:
                LOGGER.info("Resuming paused Luxor browser VM %s", sb.id)
                sb.resume()
                return sb
        LOGGER.info("Creating a new Luxor browser VM (one-time, takes ~1-2 minutes)")
        return self._client.create(
            name="site-doctor-browser",
            cpu_cores=2,
            memory_mb=4096,
            disk_size_gb=10,
            sticky=True,
            tags=[TAG],
            timeout=300,
        )

    def ensure_ready(self) -> None:
        """Make sure the VM, Chrome and the screenshot server are up. Safe to call repeatedly."""
        with self._lock:
            if self._ready:
                return
            started = time.perf_counter()
            try:
                sb = self._find_or_create()
                mode = getattr(sb, "network_mode", "") or ""
                if "RESTRICTED" in str(mode).upper():
                    reason = getattr(sb, "network_restriction_reason", "") or "unknown"
                    # A restricted VM cannot open arbitrary websites: don't keep paying for it.
                    try:
                        sb.terminate()
                    except Exception:  # noqa: BLE001
                        pass
                    raise BrowserUnavailable(
                        f"Luxor workspace network is RESTRICTED ({reason}); websites cannot be opened from the VM"
                    )
                for name in VM_FILES:
                    self._write_file(sb, f"/home/tenki/probe/{name}", (VM_DIR / name).read_bytes())
                result = sb.exec("bash", "-lc", "bash /home/tenki/probe/setup.sh", timeout=900)
                out = _as_text(result.stdout)
                if result.exit_code != 0 or "SETUP_OK" not in out:
                    raise BrowserUnavailable(
                        f"setup failed (exit {result.exit_code}): {_as_text(result.stderr)[-400:]}"
                    )
                url = ""
                for port in sb.list_exposed_ports():
                    if port.port == 8080 and port.url:
                        url = port.url
                if not url:
                    url = sb.expose_port(8080).url
                self._sb = sb
                self._public_url = url.rstrip("/")
                self._ready = True
                self._last_error = ""
                LOGGER.info(
                    "Luxor browser ready in %.1fs: %s (%s)",
                    time.perf_counter() - started,
                    out.strip().splitlines()[-1],
                    self._public_url,
                )
            except Exception as exc:  # noqa: BLE001 - report any SDK/network failure
                self._ready = False
                self._last_error = f"{type(exc).__name__}: {exc}"[:300]
                LOGGER.error("Luxor browser set-up failed: %s", self._last_error)
                raise

    def warm_up_in_background(self, retry_minutes: float | None = None) -> threading.Thread | None:
        """Prepare the VM in a background thread; on failure retry every ``retry_minutes``
        (default $LUXOR_RETRY_MINUTES or 30) so the agent switches to Luxor by itself once
        the workspace network is unrestricted. Only one warm-up thread runs at a time."""
        if self._warming:
            return None
        if retry_minutes is None:
            try:
                retry_minutes = float(os.getenv("LUXOR_RETRY_MINUTES", "30"))
            except ValueError:
                retry_minutes = 30.0
        self._warming = True

        def _run() -> None:
            try:
                while not self._ready:
                    try:
                        self.ensure_ready()
                    except Exception:  # already logged
                        if retry_minutes <= 0:
                            return
                        LOGGER.info("Will retry the Luxor browser set-up in %.0f min", retry_minutes)
                        time.sleep(retry_minutes * 60)
            finally:
                self._warming = False

        thread = threading.Thread(target=_run, name="luxor-warmup", daemon=True)
        thread.start()
        return thread

    # ---------- checks ----------
    def probe(self, url: str, budget_ms: int = 9000) -> dict:
        """Run probe.mjs for one URL inside the VM and return its JSON result."""
        if not self._ready or self._sb is None:
            raise BrowserUnavailable(self._last_error or "browser VM is still warming up")
        run_id = uuid.uuid4().hex[:16]
        cmd = f"node /home/tenki/probe/probe.mjs {shlex.quote(url)} {run_id} {int(budget_ms)}"
        started = time.perf_counter()
        try:
            result = self._sb.exec(
                "bash", "-lc", cmd, timeout=budget_ms / 1000 + 5, max_output_bytes=8_000_000
            )
        except Exception as exc:  # session gone, network error, timeout
            name = type(exc).__name__
            if "NotFound" in name or "Terminated" in name or "InvalidState" in name:
                self._ready = False  # next warm-up recreates or resumes the VM
                self.warm_up_in_background()
            raise BrowserUnavailable(f"{name}: {exc}"[:300]) from exc
        data = parse_probe_output(_as_text(result.stdout))
        data["execMs"] = int((time.perf_counter() - started) * 1000)
        data["shots"] = {
            kind: f"{self._public_url}/r/{run_id}/{kind}.jpg"
            for kind in ("desktop", "mobile")
            if data.get(f"{kind}Jpeg")
        }
        return data


BROWSER = LuxorBrowser()
