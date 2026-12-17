"""Manual check: warm up the Luxor browser VM and probe a few URLs.

Usage: python scripts/try_probe.py https://example.com [more urls...]
"""

from __future__ import annotations

import json
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(Path(__file__).resolve().parent.parent / ".env")
logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(name)s: %(message)s")

from luxor_browser import BROWSER  # noqa: E402

t = time.perf_counter()
BROWSER.ensure_ready()
print(f"ready in {time.perf_counter() - t:.1f}s, screenshots at {BROWSER.public_url}")

for url in sys.argv[1:]:
    t = time.perf_counter()
    data = BROWSER.probe(url)
    for key in ("desktopJpeg", "mobileJpeg"):
        if key in data:
            data[key] = f"<{len(data[key]) * 3 // 4 // 1024} KB jpeg>"
    print(f"\n=== {url}  ({time.perf_counter() - t:.1f}s total, exec {data.get('execMs')} ms)")
    print(json.dumps(data, indent=1, ensure_ascii=False)[:3500])
