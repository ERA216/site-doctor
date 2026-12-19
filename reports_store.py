"""
Saved reports: every completed check gets a short id and a page of its own (/report/<id>),
so an owner can send it to whoever builds the site, and come back later to re-check.

A re-check of the same site is compared with the previous report: the score change, the
findings that are gone (fixed) and the ones that are new.

Files live in $SD_DATA_DIR/reports (a persistent disk on the host), one JSON per report,
plus a small index: who (a hash of the chat sender or web visitor) last checked which site.
Ratings of reports (👍/👎 and an optional note) go to feedback.jsonl, one line each.
No raw addresses, IPs or names are stored.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{12}$")
_NUMBER = re.compile(r"[~≥≤]?\d[\d\s.,]*")
KEEP_DAYS = 30
_lock = threading.Lock()


def data_dir() -> Path:
    return Path(os.getenv("SD_DATA_DIR", "").strip() or ROOT)


def reports_dir() -> Path:
    return data_dir() / "reports"


def owner_key(who: str) -> str:
    """A stable, non-reversible key for a chat sender or a web visitor."""
    return hashlib.sha256(f"site-doctor:{who}".encode()).hexdigest()[:20]


def valid_id(report_id: str) -> bool:
    return bool(_ID_RE.match(report_id or ""))


def save(report: dict, owner: str = "") -> str:
    """Store a completed report; returns its id."""
    folder = reports_dir()
    folder.mkdir(parents=True, exist_ok=True)
    report_id = secrets.token_urlsafe(9)  # 12 characters
    body = {**report, "id": report_id}
    tmp = folder / f".{report_id}.tmp"
    tmp.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
    tmp.replace(folder / f"{report_id}.json")
    if owner and report.get("host"):
        with _lock:
            index = _read_index()
            index[f"{owner}|{report['host']}"] = report_id
            _write_index(index)
    return report_id


def load(report_id: str) -> dict | None:
    if not valid_id(report_id):
        return None
    try:
        return json.loads((reports_dir() / f"{report_id}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def last_for(owner: str, host: str) -> dict | None:
    """The previous report this owner got for this site, if any."""
    if not owner or not host:
        return None
    with _lock:
        report_id = _read_index().get(f"{owner}|{host}")
    return load(report_id) if report_id else None


# Findings whose title changes with the measurement: "1 JavaScript error" / "3 JavaScript errors",
# "Heavy page: at least 2.6 MB" / "Heavy page: 3.1 MB", "Main content appears after 3 s" /
# "Screen stays blank for over 8 s". Matched by what they are about, not by their wording
# (a worse number used to show up as "fixed" plus "new").
_FAMILIES = (
    ("speed", re.compile(r"slow server"), "server"),
    ("speed", re.compile(r"heavy page"), "weight"),
    ("speed", re.compile(r"network request"), "requests"),
    ("speed", re.compile(r"layout jump"), "layout"),
    ("speed", re.compile(r"appears|stays blank|finishes loading"), "first-screen"),
    ("errors", re.compile(r"javascript error"), "js"),
    ("errors", re.compile(r"failed to load"), "files"),
    ("errors", re.compile(r"broken link"), "links"),
    ("errors", re.compile(r"returns http"), "http"),
    ("mobile", re.compile(r"too small to tap"), "tap"),
    ("basics", re.compile(r"without alt text"), "alt"),
    ("customers", re.compile(r"no action button"), "action"),
)


def _issue_key(issue: dict) -> str:
    """The same finding across checks: numbers in the title change (5 → 3 errors), the finding does not."""
    area = issue.get("area")
    title = (issue.get("title") or "").strip().lower()
    for fam_area, pattern, name in _FAMILIES:
        if area == fam_area and pattern.search(title):
            return f"{area}:{name}"
    return f"{area}:{_NUMBER.sub('#', title)}"


def compare(previous: dict, current: dict) -> dict | None:
    """Before → after for two reports of the same site; None if they cannot be compared."""
    if not previous or previous.get("status") != "completed" or previous.get("host") != current.get("host"):
        return None
    before = {_issue_key(i): i for i in previous.get("issues") or []}
    after = {_issue_key(i): i for i in current.get("issues") or []}
    gone = [k for k in before if k not in after]
    # A customer finding that is gone only because this time the page had not finished loading
    # (its signals read "not confirmed") was not fixed: "78 -> 95, 3 fixed" would be untrue.
    cust = ((current.get("vitals") or {}).get("customers") or {})
    unsure = any(cust.get(c) is None for c in cust.get("checks") or [])
    unconfirmed = [k for k in gone if unsure and before[k].get("area") == "customers"]
    return {
        "previous_id": previous.get("id"),
        "previous_score": previous.get("score"),
        "previous_checked_at": previous.get("checked_at"),
        "delta": (current.get("score") or 0) - (previous.get("score") or 0),
        "fixed": [before[k]["title"] for k in gone if k not in unconfirmed],
        "unconfirmed": [before[k]["title"] for k in unconfirmed],
        "new": [after[k]["title"] for k in after if k not in before],
        "still": len([k for k in after if k in before]),
    }


VOTES = ("up", "down")


def add_feedback(report_id: str, vote: str, note: str = "", who: str = "") -> dict | None:
    """Record a rating of a saved report. Returns the stored line, or None for an unknown
    report or vote. A later rating by the same person replaces the earlier one in the stats."""
    report = load(report_id)
    if not report or vote not in VOTES:
        return None
    line = {"at": int(time.time()), "id": report_id, "host": report.get("host", ""),
            "score": report.get("score"), "vote": vote, "note": " ".join(str(note or "").split())[:500],
            "who": who}
    with _lock:
        data_dir().mkdir(parents=True, exist_ok=True)
        with open(data_dir() / "feedback.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
    return line


def feedback_stats() -> dict:
    """Counts only (no notes): the latest rating per person and report."""
    latest: dict[str, dict] = {}
    try:
        with open(data_dir() / "feedback.jsonl", encoding="utf-8") as f:
            for raw in f:
                try:
                    line = json.loads(raw)
                except ValueError:
                    continue
                latest[f"{line.get('who')}|{line.get('id')}"] = line
    except OSError:
        pass
    votes = [x.get("vote") for x in latest.values()]
    return {"up": votes.count("up"), "down": votes.count("down"),
            "notes": sum(1 for x in latest.values() if x.get("note")),
            "reports": len({x.get("id") for x in latest.values()})}


def _memory_file(owner: str) -> Path | None:
    return data_dir() / "chats" / f"{owner}.json" if re.fullmatch(r"[0-9a-f]{20}", owner or "") else None


def save_memory(owner: str, record: dict) -> None:
    """Keep a person's last check (measurements, findings, write-up) on disk, so that a reply
    such as "shop", "details" or a question still finds it after the agent restarts."""
    file = _memory_file(owner)
    if not file:
        return
    file.parent.mkdir(parents=True, exist_ok=True)
    tmp = file.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    tmp.replace(file)


def load_memory(owner: str) -> dict | None:
    file = _memory_file(owner)
    try:
        record = json.loads(file.read_text(encoding="utf-8")) if file else None
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or time.time() - float(record.get("ts") or 0) > KEEP_DAYS * 86400:
        return None
    return record


def cleanup(now: float | None = None) -> int:
    """Delete reports and chat memories older than KEEP_DAYS; returns how many were removed."""
    cutoff = (now or time.time()) - KEEP_DAYS * 86400
    removed = 0
    for file in [*reports_dir().glob("*.json"), *(data_dir() / "chats").glob("*.json")]:
        try:
            if file.name != "index.json" and file.stat().st_mtime < cutoff:
                file.unlink()
                removed += 1
        except OSError:
            pass
    return removed


def _read_index() -> dict:
    try:
        return json.loads((reports_dir() / "index.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_index(index: dict) -> None:
    folder = reports_dir()
    tmp = folder / ".index.tmp"
    tmp.write_text(json.dumps(index), encoding="utf-8")
    tmp.replace(folder / "index.json")
