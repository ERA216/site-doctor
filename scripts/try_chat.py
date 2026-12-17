"""Manual check: run a short conversation through the agent's handler in one process.

Usage: python scripts/try_chat.py "check kaspi.kz" "details" "how do I fix the images?"
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

import agent  # noqa: E402


async def main(messages: list[str]) -> None:
    for text in messages:
        started = time.perf_counter()
        reply = await agent.handle_user_query(text, sender="agent1-local-tester", track_usage=False)
        print(f"\n>>> {text}\n{reply}\n--- {time.perf_counter() - started:.1f} s")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(main(sys.argv[1:]))
