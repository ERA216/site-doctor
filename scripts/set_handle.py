"""Give the agent a public handle on Agentverse (asi1.ai/ai/<handle>), without printing secrets.

Needs AGENTVERSE_API_KEY (Agentverse -> profile -> API Keys) and AGENT_SEED in site-doctor/.env.
Uses the owner API that uAgents itself uses for registration (PUT /v2/agents/<address>).

  python scripts/set_handle.py                 # tries site-doctor, sitedoctor, site-doctor-kz
  python scripts/set_handle.py my-handle       # try a specific handle first
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from dotenv import dotenv_values
from uagents_core.identity import Identity

ROOT = Path(__file__).resolve().parent.parent
ENV = {k: (v or "").strip() for k, v in dotenv_values(ROOT / ".env").items()}
KEY = ENV.get("AGENTVERSE_API_KEY", "")
SECRETS = sorted({v for v in ENV.values() if v and len(v) >= 6}, key=len, reverse=True)
API = "https://agentverse.ai/v2/agents"
CANDIDATES = ["site-doctor", "sitedoctor", "site-doctor-kz"]


def scrub(text: str) -> str:
    for value in SECRETS:
        text = text.replace(value, "***")
    return text


def call(method: str, url: str, body: dict | None = None) -> tuple[int, str]:
    req = urllib.request.Request(
        url, method=method, data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {KEY}", "Content-Type": "application/json",
                 "User-Agent": "site-doctor-setup"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def public_handle(address: str) -> str:
    req = urllib.request.Request(f"https://agentverse.ai/v1/search/agents/{address}",
                                 headers={"User-Agent": "site-doctor-setup"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read()).get("handle") or ""
    except urllib.error.URLError:
        return ""


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if not KEY:
        sys.exit("AGENTVERSE_API_KEY is empty in site-doctor/.env")
    address = Identity.from_seed(ENV["AGENT_SEED"], 0).address
    print("agent:", address)

    status, text = call("GET", f"{API}/{address}")
    if status != 200:
        sys.exit(scrub(f"cannot read the agent with this key: HTTP {status} {text[:300]}"))
    current = json.loads(text)
    print(f"name: {current.get('name')!r} | current handle: {current.get('handle')!r}")

    wanted = sys.argv[1:] + [c for c in CANDIDATES if c not in sys.argv[1:]]
    for handle in wanted:
        status, text = call("PUT", f"{API}/{address}", {"address": address, "handle": handle})
        print(scrub(f"  try {handle!r}: HTTP {status} {text[:200] if status != 200 else ''}"))
        if status == 200:
            for _ in range(6):
                time.sleep(5)
                if public_handle(address) == handle:
                    break
            print(f"OK handle = {handle} -> https://asi1.ai/ai/{handle}")
            print("public search now shows:", repr(public_handle(address)))
            return
        if status not in (400, 409, 422):
            break
    sys.exit("could not set a handle (see the answers above)")


if __name__ == "__main__":
    main()
