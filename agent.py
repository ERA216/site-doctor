"""
Merry Shipmas Fetch.ai uAgents / Agentverse Starter.

Features:
- Immediate ChatAcknowledgement on every inbound ChatMessage
- Non-blocking Merry Shipmas telemetry via fetch_users_ping.track_shipmas_user(sender)
  (only on non-empty user text messages, never on empty session control frames)
- Hard 15-second SLA guard (asyncio.wait_for) with clean structured fallback
- Bounded in-memory multi-turn conversation history per sender
- Structured ASI:One response helper showing live model + latency proof
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Awaitable, Callable, Sequence
from uuid import uuid4

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from fetch_users_ping import track_shipmas_user
from llm_client import resolve_llm_config
from luxor_browser import ProbeTimeout
from site_doctor import COMPARE_SLA_S, DOCTOR, BrowserBusy, is_comparison

logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(name)s: %(message)s")
LOGGER = logging.getLogger("shipmas.fetch_agent")

# Chat messages per sender per minute (the web page has its own limit of the same size).
CHAT_PER_MINUTE = int(os.getenv("CHAT_MESSAGES_PER_MINUTE", "8") or 8)
CHAT_SLOW_DOWN = "You are sending messages faster than I can check sites: please wait a minute and send the link again."
_CHAT_RECENT: dict[str, list[float]] = {}


def _chat_rate_limited(sender: str) -> bool:
    """True when this sender already sent CHAT_PER_MINUTE messages in the last minute."""
    now = time.monotonic()
    recent = [t for t in _CHAT_RECENT.get(sender, []) if now - t < 60]
    limited = len(recent) >= CHAT_PER_MINUTE
    if not limited:
        recent.append(now)
    _CHAT_RECENT[sender] = recent
    if len(_CHAT_RECENT) > 2048:  # forget senders who have been quiet for a minute
        for key in [k for k, v in _CHAT_RECENT.items() if not v or now - v[-1] >= 60]:
            _CHAT_RECENT.pop(key, None)
    return limited

_PLACEHOLDER_SEEDS = {
    "",
    "replace-with-a-unique-random-seed-phrase",
    "replace-with-a-random-seed-phrase",
    "shipmas-dev-seed-change-me",
}

_MAX_HISTORY_TURNS = 4
_MAX_HISTORY_SENDERS = 256
_HISTORY_TTL_SECONDS = 1800.0
_CONVERSATION_HISTORY: OrderedDict[str, tuple[float, list[dict[str, str]]]] = OrderedDict()


def _float_env(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        parsed = float(raw)
        return parsed if parsed > 0 else default
    except ValueError:
        return default


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        parsed = int(raw)
        return parsed if parsed > 0 else default
    except ValueError:
        return default


def is_placeholder_seed(seed: str) -> bool:
    cleaned = (seed or "").strip()
    return cleaned in _PLACEHOLDER_SEEDS or cleaned.startswith("replace-with-")


def _get_history(sender: str) -> list[dict[str, str]]:
    now = time.monotonic()
    entry = _CONVERSATION_HISTORY.get(sender)
    if not entry:
        return []
    ts, turns = entry
    if now - ts > _HISTORY_TTL_SECONDS:
        _CONVERSATION_HISTORY.pop(sender, None)
        return []
    _CONVERSATION_HISTORY.move_to_end(sender)
    return list(turns)


def _append_history(sender: str, user_text: str, reply_text: str) -> None:
    if not sender:
        return
    now = time.monotonic()
    turns = _get_history(sender)
    turns.append({"role": "user", "content": user_text[:600]})
    turns.append({"role": "assistant", "content": reply_text[:600]})
    turns = turns[-(2 * _MAX_HISTORY_TURNS) :]
    _CONVERSATION_HISTORY[sender] = (now, turns)
    _CONVERSATION_HISTORY.move_to_end(sender)
    while len(_CONVERSATION_HISTORY) > _MAX_HISTORY_SENDERS:
        _CONVERSATION_HISTORY.popitem(last=False)


def reset_history() -> None:
    _CONVERSATION_HISTORY.clear()


def extract_user_text(content_items: Sequence[object]) -> str:
    """Extract non-empty text parts while ignoring session control frames."""
    text_parts: list[str] = []
    for item in content_items:
        item_type = getattr(item, "type", "")
        text = getattr(item, "text", None)
        if item_type == "text" and isinstance(text, str) and text.strip():
            text_parts.append(text.strip())
    return "\n".join(text_parts).strip()


def format_structured_reply(
    *,
    title: str,
    summary: str,
    actions: Sequence[str] = (),
    model: str = "unconfigured",
    latency_ms: int = 0,
    status: str = "completed",
) -> str:
    """Build a crisp structured reply readable in ASI:One chat cards."""
    lines = [
        f"### {title}",
        "",
        summary.strip(),
    ]
    if actions:
        lines.append("")
        lines.append("**Next actions:**")
        for idx, action in enumerate(actions, start=1):
            lines.append(f"{idx}. {action}")
    lines.append("")
    lines.append(f"`status: {status} | model: {model} | latency: {latency_ms} ms`")
    return "\n".join(lines)


async def run_specialist_task(
    user_text: str,
    *,
    history: list[dict[str, str]] | None = None,
    sender: str = "local-tester",
    deadline_s: float = 15.0,
) -> dict:
    """Site Doctor: check the website in the message in real Chrome, or answer about the last check."""
    return await DOCTOR.handle(user_text, sender=sender, history=history, deadline_s=deadline_s)


def _proof_footer(result: dict) -> str:
    """One-line live proof for judges: engine, model and real latency."""
    parts = [f"status: {result.get('status', 'completed')}"]
    if result.get("engine"):
        parts.append(f"browser: {result['engine']}")
    parts.append(f"model: {result.get('model') or 'rules'}")
    parts.append(f"latency: {int(result.get('latency_ms', 0))} ms")
    return "`" + " | ".join(parts) + "`"


async def handle_user_query(
    user_text: str,
    *,
    sender: str = "local-tester",
    sla_seconds: float | None = None,
    worker: Callable[[str], Awaitable[dict]] | None = None,
    track_usage: bool = True,
) -> str:
    """Core async query handler enforcing the <15s SLA guard and telemetry ping."""
    clean_text = (user_text or "").strip()
    if not clean_text:
        return ""

    if track_usage:
        track_shipmas_user(sender)

    deadline = _float_env("AGENT_SLA_SECONDS", 15.0) if sla_seconds is None else sla_seconds
    if sla_seconds is None and is_comparison(clean_text):
        deadline = max(deadline, _float_env("COMPARE_SLA_SECONDS", COMPARE_SLA_S))
    started = time.perf_counter()
    cfg = resolve_llm_config()
    history = _get_history(sender)

    try:
        if worker is not None:
            result = await asyncio.wait_for(worker(clean_text), timeout=deadline)
        else:
            result = await asyncio.wait_for(
                run_specialist_task(
                    clean_text, history=history, sender=sender, deadline_s=max(5.0, deadline - 0.5)
                ),
                timeout=deadline,
            )
        reply_summary = str(result.get("text", "")).strip()
        _append_history(sender, clean_text, reply_summary)
        if result.get("markdown"):
            if result.get("status") in ("help", "rejected"):
                return reply_summary
            return f"{reply_summary}\n\n{_proof_footer(result)}"
        return format_structured_reply(
            title="Specialist Result",
            summary=reply_summary,
            actions=[
                "Reply with a specific constraint to refine this result.",
                "Ask me to run the next step in your workflow.",
            ],
            model=str(result.get("model", cfg["model_id"] or "unconfigured")),
            latency_ms=int(result.get("latency_ms", 0)),
            status="completed",
        )
    except BrowserBusy:  # every Chrome is checking someone's site right now
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        LOGGER.warning("All browsers busy after %d ms", elapsed_ms)
        return format_structured_reply(
            title="Busy Right Now",
            summary="Several sites are being checked at this moment, and each check needs its own browser.",
            actions=["Send the link again in half a minute."],
            model="rules",
            latency_ms=elapsed_ms,
            status="busy",
        )
    except (asyncio.TimeoutError, ProbeTimeout):  # the site, not our browser, ran out of time
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        LOGGER.warning("SLA timeout after %d ms (deadline=%.1fs)", elapsed_ms, deadline)
        return format_structured_reply(
            title="Fast Fallback (SLA Guard Triggered)",
            summary=(
                "The website did not finish loading within my time limit, so I stopped "
                "instead of keeping you waiting. Very slow sites lose most phone visitors too."
            ),
            actions=[
                "Send the link again — a second visit is often faster thanks to caching.",
                "Try a lighter page of the same site (for example a contact page).",
            ],
            model=cfg["model_id"] or "timeout-guard",
            latency_ms=elapsed_ms,
            status="fallback_timeout",
        )
    except Exception as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        LOGGER.error("Specialist task failed after %d ms: %s: %s", elapsed_ms, type(exc).__name__, exc)
        return format_structured_reply(
            title="Temporary Tool Error",
            summary=f"My browser could not complete this check right now ({type(exc).__name__}).",
            actions=["Try again in a few seconds.", "Make sure the link is a public website."],
            model=cfg["model_id"] or "error-guard",
            latency_ms=elapsed_ms,
            status="fallback_error",
        )


def create_uagent():
    """Construct the uAgents Agent + Chat Protocol instance."""
    from uagents import Agent, Context, Protocol
    from uagents_core.contrib.protocols.chat import (
        ChatAcknowledgement,
        ChatMessage,
        EndSessionContent,
        StartSessionContent,
        TextContent,
        chat_protocol_spec,
    )

    seed = os.getenv("AGENT_SEED", "").strip()
    if is_placeholder_seed(seed) and os.getenv("ALLOW_DEV_SEED", "").lower() != "true":
        raise ValueError(
            "Set a unique AGENT_SEED in .env so your agent does not collide on Agentverse. "
            'Generate one with: python3 -c "import secrets; print(secrets.token_hex(24))"'
        )

    agent = Agent(
        name=os.getenv("AGENT_NAME", "shipmas-specialist"),
        seed=seed or "shipmas-dev-seed-change-me",
        port=_int_env("AGENT_PORT", 8001),
        mailbox=os.getenv("AGENT_MAILBOX", "true").lower() == "true",
        # Each chat message in its own task: a check takes 10-19 s, and one at a time made every
        # other person wait (and go unacknowledged) until it was done.
        handle_messages_concurrently=True,
    )

    @agent.on_event("startup")
    async def warm_up_browser(ctx: Context):
        # Prepare the Luxor browser VM in the background so the first check is fast,
        # and serve the public web API used by the companion page.
        from web_api import start_web_api

        DOCTOR.start()
        start_web_api()
        ctx.logger.info("Site Doctor browser mode: %s", DOCTOR.mode)

    chat_proto = Protocol(spec=chat_protocol_spec)

    @chat_proto.on_message(ChatMessage)
    async def on_chat_message(ctx: Context, sender: str, msg: ChatMessage):
        # 1. Immediate acknowledgement so ASI:One knows the agent is alive
        await ctx.send(
            sender,
            ChatAcknowledgement(
                timestamp=datetime.now(timezone.utc),
                acknowledged_msg_id=msg.msg_id,
            ),
        )

        # 2. Inspect session lifecycle frames and extract user text
        for item in msg.content:
            if isinstance(item, StartSessionContent):
                ctx.logger.info("Chat session started (msg_id=%s)", msg.msg_id)
            elif isinstance(item, EndSessionContent):
                ctx.logger.info("Chat session ended (msg_id=%s)", msg.msg_id)

        user_text = extract_user_text(msg.content)
        if not user_text:
            return

        # 3. Non-blocking Merry Shipmas usage ping (only for real user text messages)
        track_shipmas_user(sender)
        ctx.logger.info("Handling inbound text (%d chars)", len(user_text))

        # 4. Run specialist workflow under the hard <15s SLA guard (a few messages a minute per sender:
        #    each check opens a real Chrome, shared with everyone else)
        if _chat_rate_limited(sender):
            reply_text = CHAT_SLOW_DOWN
        else:
            reply_text = await handle_user_query(
                user_text,
                sender=sender,
                track_usage=False,  # Already tracked in step 3
            )

        await ctx.send(
            sender,
            ChatMessage(
                timestamp=datetime.now(timezone.utc),
                msg_id=uuid4(),
                content=[TextContent(type="text", text=reply_text)],
            ),
        )

    @chat_proto.on_message(ChatAcknowledgement)
    async def on_ack(ctx: Context, sender: str, msg: ChatAcknowledgement):
        ctx.logger.debug("Ack for %s", msg.acknowledged_msg_id)

    agent.include(chat_proto, publish_manifest=True)
    return agent


def main() -> None:
    parser = argparse.ArgumentParser(description="Merry Shipmas Fetch.ai uAgent starter")
    parser.add_argument(
        "--local-test",
        type=str,
        default=None,
        help="Run a single query locally and print the structured reply without starting uAgents.",
    )
    args = parser.parse_args()

    if args.local_test is not None:
        output = asyncio.run(handle_user_query(args.local_test, track_usage=False))
        print(output)
        return

    agent = create_uagent()
    print(f"Starting Fetch.ai agent: {agent.name}")
    print(f"Agentverse address: {agent.address}")
    print(f"Agentverse profile: https://agentverse.ai/agents/details/{agent.address}/profile")
    agent.run()


if __name__ == "__main__":
    main()
