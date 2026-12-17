"""
Site Doctor: the specialist behind the ASI:One agent.

Flow for one message:
  1. find a website link in the text (``shop.kz``, ``https://…``) and make sure it is a
     public address (no localhost / private networks);
  2. open it in real Chrome — on the Luxor Sandbox VM when it is available, otherwise in
     the local Chrome fallback — desktop + mobile, with timings, errors and link checks;
  3. score it with deterministic rules (report.analyze) and ask the LLM for a short,
     plain-language write-up of the top 3 fixes, using the screenshots;
  4. reply in markdown, in the user's language.

Messages without a link: "details" lists every finding of the last check, other
questions are answered by the LLM using the last report as context, and anything else
gets a short how-to.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import re
import socket
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from urllib.parse import urlparse

import reports_store
from local_browser import REAPERS, LocalBrowser
from luxor_browser import BROWSER as LUXOR, BrowserUnavailable
from report import (
    AREA_MAX,
    analyze,
    band,
    blocked_by_bot_protection,
    candidate_models,
    llm_text,
    translate_findings,
    unreachable_reason,
    write_report,
)

LOGGER = logging.getLogger("site_doctor")

def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw.isdigit() else default


# ---------------------------------------------------------------- language & labels

_KAZAKH = set("әғқңөұүһіӘҒҚҢӨҰҮҺІ")


def detect_language(text: str) -> str:
    """Return the reply language name for the LLM and the label set key."""
    if any(ch in _KAZAKH for ch in text):
        return "Kazakh"
    if re.search(r"[Ѐ-ӿ]", text):
        return "Russian"
    return "English"


def _labels_key(language: str) -> str:
    return "ru" if language in ("Russian", "Kazakh") else "en"


LABELS = {
    "en": {
        "score": "Health score", "fixes": "Top 3 fixes", "vitals": "Vitals",
        "main": "Main content", "weight": "page weight", "req": "requests",
        "fits": "fits the screen ✅", "overflow": "wider than the screen ❌", "mobile": "Mobile",
        "js": "JS errors", "failed": "failed files", "broken": "Broken links", "of": "of",
        "shots": "Screenshots", "m_shot": "📱 phone", "d_shot": "🖥 desktop",
        "m_shot_none": "📱 no phone screenshot: the site answered the phone too slowly",
        "since": "Since your last check", "fixed": "fixed", "new": "new",
        "share": "🔗 [Your report as a page]({url}): send it to whoever builds your site, re-check it after the fixes",
        "checked_luxor": "Checked live in Chrome on a Luxor cloud VM · desktop + phone-sized screen (390 px)",
        "checked_local": "Checked live in Chrome · desktop + phone-sized screen (390 px)",
        "footer": "Reply **details** for every finding, ask me anything about it, or send another link. Was this useful? Reply 👍 or 👎.",
        "bands": {"healthy": "healthy", "needs work": "needs work", "struggling": "struggling", "critical": "critical"},
        "details_title": "All findings", "no_issues": "No problems found — nice work!",
        "fix_label": "Fix",
        "phone_est": "on a 4G phone (estimate)", "dc": "measured from our data centre",
        "score_note": "100 = nothing wrong found. Each problem takes points off, more for what costs you visitors "
                      "or customers. 90+ healthy · 70–89 needs work · 50–69 struggling · below 50 critical.",
        "cust": "Customers", "call": "call", "chat": "chat", "action": "action button on 1st screen", "prices": "prices",
        "areas": {"customers": "customers", "speed": "speed", "mobile": "mobile", "errors": "errors",
                  "basics": "basics", "security": "security"},
    },
    "ru": {
        "score": "Оценка здоровья", "fixes": "Топ-3 исправления", "vitals": "Показатели",
        "main": "Основной контент", "weight": "вес страницы", "req": "запросов",
        "fits": "помещается в экран ✅", "overflow": "шире экрана ❌", "mobile": "Телефон",
        "js": "Ошибки JS", "failed": "не загрузились", "broken": "Битые ссылки", "of": "из",
        "shots": "Скриншоты", "m_shot": "📱 телефон", "d_shot": "🖥 компьютер",
        "m_shot_none": "📱 снимка телефона нет: сайт слишком долго отвечал телефону",
        "since": "С прошлой проверки", "fixed": "исправлено", "new": "новое",
        "share": "🔗 [Отчёт отдельной страницей]({url}): отправьте тому, кто делает ваш сайт, и перепроверьте после исправлений",
        "checked_luxor": "Проверено вживую в Chrome в облачной VM Luxor · компьютер + экран телефона (390 px)",
        "checked_local": "Проверено вживую в Chrome · компьютер + экран телефона (390 px)",
        "footer": "Напишите **подробнее**, чтобы увидеть все находки, задайте вопрос или пришлите другую ссылку. Отчёт был полезен? Ответьте 👍 или 👎.",
        "bands": {"healthy": "всё хорошо", "needs work": "есть что улучшить", "struggling": "много проблем", "critical": "критично"},
        "details_title": "Все находки", "no_issues": "Проблем не найдено — отличная работа!",
        "fix_label": "Как исправить",
        "phone_est": "на телефоне с 4G (оценка)", "dc": "замер из дата-центра",
        "score_note": "100 — проблем не нашли. За каждую проблему снимаем баллы, больше — за то, из-за чего вы теряете "
                      "посетителей и клиентов. 90+ всё хорошо · 70–89 есть что улучшить · 50–69 много проблем · ниже 50 критично.",
        "cust": "Клиенты", "call": "звонок", "chat": "чат", "action": "кнопка действия на 1-м экране", "prices": "цены",
        "areas": {"customers": "клиенты", "speed": "скорость", "mobile": "телефон", "errors": "ошибки",
                  "basics": "основы", "security": "безопасность"},
    },
}

HELP = {
    "en": (
        "### 🩺 Site Doctor\n\n"
        "Send me any website link — for example `yourshop.com` or `https://yourcafe.co.uk`.\n\n"
        "In about 15 seconds I open it in Chrome (desktop + a phone-sized screen) and tell you whether visitors "
        "can **reach you or buy** (one-tap call or chat, an action button, prices) and what slows them down: "
        "**speed, mobile layout, JavaScript errors, broken links and basics** — "
        "with a health score, screenshots and **3 concrete fixes**."
    ),
    "ru": (
        "### 🩺 Site Doctor\n\n"
        "Пришлите ссылку на любой сайт — например `shop.kz` или `https://вашсайт.kz`.\n\n"
        "Примерно за 15 секунд я открою его в Chrome (компьютер + экран телефона) и расскажу, могут ли посетители "
        "**связаться с вами или купить** (звонок или чат в одно касание, кнопка действия, цены) и что им мешает: "
        "**скорость, мобильная версия, ошибки JavaScript, битые ссылки и основы** — "
        "с оценкой, скриншотами и **3 конкретными исправлениями**."
    ),
}

UNREACHABLE = {
    "en": {
        "dns": "This domain does not exist or its DNS is broken — visitors get “site can’t be reached”. Check the spelling or your domain/DNS settings.",
        "ssl": "The site has an SSL certificate problem — browsers show a scary security warning and most visitors leave. Renew or fix the certificate.",
        "refused": "The server refused the connection — the site is down for everyone right now. Check your hosting.",
        "timeout": "The site did not answer within the time limit. Either it is very slow (phone visitors would give up too: check your hosting and page weight) or it is holding back repeated automated checks. Try again in a few minutes.",
        "other": "The site could not be opened in a real browser.",
        "title": "Couldn’t open",
    },
    "ru": {
        "dns": "Такого домена нет или сломан DNS — посетители видят «Не удаётся получить доступ к сайту». Проверьте адрес или настройки домена.",
        "ssl": "У сайта проблема с SSL-сертификатом — браузер показывает предупреждение, и большинство посетителей уходят. Обновите сертификат.",
        "refused": "Сервер отказал в подключении — сайт сейчас не работает ни у кого. Проверьте хостинг.",
        "timeout": "Сайт не ответил за отведённое время. Либо он очень медленный (посетители с телефонов тоже не дождутся: проверьте хостинг и вес страницы), либо притормаживает частые автоматические проверки. Попробуйте ещё раз через несколько минут.",
        "other": "Не удалось открыть сайт в настоящем браузере.",
        "title": "Не удалось открыть",
    },
}

# ---------------------------------------------------------------- links

_NOT_TLDS = {"js", "ts", "py", "html", "htm", "php", "css", "json", "txt", "md", "png", "jpg", "jpeg",
             "gif", "svg", "pdf", "exe", "zip", "csv", "xml", "yml", "yaml", "doc", "docx", "xls", "xlsx"}
_URL_RE = re.compile(
    r"(?<![@\w.])((?:https?://)?(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+([a-z]{2,24})(?::\d{2,5})?(?:[/?#][^\s<>\"'`]*)?)",
    re.IGNORECASE,
)
_ALLOWED_PORTS = {None, 80, 443, 8080, 8443}


_SCHEME_URL_RE = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)
_TRAILING = ".,;:!?)]}»”'\""


def extract_url(text: str) -> str:
    """First website link in the text, normalised to https://… ; empty if none.
    Links with an explicit scheme are always taken (even http://localhost) so the safety
    check can refuse them with a clear message instead of ignoring them."""
    explicit = _SCHEME_URL_RE.search(text or "")
    if explicit:
        return explicit.group(0).rstrip(_TRAILING)
    for match in _URL_RE.finditer(text or ""):
        raw, tld = match.group(1), match.group(2).lower()
        raw = raw.rstrip(_TRAILING)
        if not raw.lower().startswith(("http://", "https://")):
            if tld in _NOT_TLDS:
                continue
            raw = "https://" + raw
        return raw
    return ""


def is_public_url(url: str) -> bool:
    """Reject localhost, private networks and odd ports (protects the browser host)."""
    try:
        p = urlparse(url)
        port = p.port
    except ValueError:
        return False
    host = (p.hostname or "").lower().rstrip(".")
    if p.scheme not in ("http", "https") or not host or port not in _ALLOWED_PORTS:
        return False
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".lan", ".home", ".corp", ".intranet")):
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        pass
    return "." in host


def resolves_to_public(host: str) -> bool:
    """False if the name points at a private/loopback address (DNS-rebinding guard).
    True when DNS fails: the browser then reports the domain as unreachable."""
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return True
    for info in infos:
        try:
            if not ipaddress.ip_address(info[4][0]).is_global:
                return False
        except ValueError:
            return False
    return True


# ---------------------------------------------------------------- rendering
_CODE_SPAN = re.compile(r"(```.*?```|`[^`\n]*`)", re.S)
_HTML_TAG = re.compile(r"</?[a-zA-Z][a-zA-Z0-9-]*(?:\s[^<>\n]{0,200})?/?>")


_DOC_TAG = re.compile(r"<(/?(?:html|head|body)\b[^<>\n]*|!doctype[^<>\n]*)>", re.IGNORECASE)


def protect_code(text: str) -> str:
    """Make HTML in a reply survive the ASI:One chat.

    1. Bare tags go into backticks: the chat treats them as markup and deletes them, so
       "Add <meta name=...> with 1-2 sentences" reached users as "Addwith 1-2 sentences".
    2. Document tags (html, head, body, doctype) lose their angle brackets, even in code:
       one `<html>` anywhere and the chat renders the whole message as HTML: every line
       break is gone (one giant heading) and tags are cut out even from code spans."""
    text = _DOC_TAG.sub(lambda m: m.group(1), text or "")
    parts = _CODE_SPAN.split(text)
    for i in range(0, len(parts), 2):  # even parts are outside code spans
        parts[i] = _HTML_TAG.sub(lambda m: f"`{m.group(0)}`", parts[i])
    return "".join(parts)

def _fmt_vitals(analysis: dict, L: dict) -> list[str]:
    v = analysis["vitals"]
    parts = []
    c = v.get("customers")
    if c:
        mark = lambda ok: "✅" if ok else ("❔" if ok is None else "❌")  # noqa: E731
        parts.append(f"🤝 {L['cust']}: {L['call']} {mark(c['call'])} · {L['chat']} {mark(c['chat'])} · "
                     f"{L['action']} {mark(c['action_first_screen'])} · {L['prices']} {mark(c['prices'])}")
    if v.get("main_content_s") is not None:
        # Measured and estimated numbers are labelled as such, never mixed up.
        # A blank screen or a first paint only gives a lower bound: shown as "≥".
        low = v.get("main_content_kind") in ("blank", "fcp")
        dc = f"{'≥' if low else ''}{v['main_content_s']} s"
        speed = (f"📱 **{'≥' if low else '~'}{v['main_content_phone_s']} s** {L['phone_est']} · 🖥 {dc} {L['dc']}"
                 if v.get("main_content_phone_s") else f"**{dc}**")
        ge = "" if v.get("weight_complete", True) else "≥"  # page still loading when we stopped
        parts.append(f"⚡ {L['main']}: {speed} · 📦 {L['weight']} {ge}{v['weight_mb']} MB, {ge}{v['requests']} {L['req']}")
    mobile = L["fits"] if v.get("mobile_fits") else L["overflow"] if v.get("mobile_fits") is False else "—"
    parts.append(f"📱 {L['mobile']}: {mobile} · 🐞 {L['js']}: {v['js_errors']} · ❌ {L['failed']}: {v['failed_files']}")
    if v.get("links_checked"):
        parts.append(f"🔗 {L['broken']}: {v['broken_links']} {L['of']} {v['links_checked']}")
    return parts


def _compare_line(cmp: dict, score: int, L: dict) -> str:
    """📈 Since your last check (17.12): 69 → 78 (+9) · fixed: … · new: …"""
    when = ""
    try:
        when = f" ({datetime.fromisoformat(cmp['previous_checked_at']).strftime('%d.%m')})"
    except (KeyError, TypeError, ValueError):
        pass
    delta = cmp.get("delta") or 0
    line = f"📈 {L['since']}{when}: **{cmp.get('previous_score')} → {score}** ({delta:+d})"
    if cmp.get("fixed"):
        line += f" · ✅ {L['fixed']}: " + "; ".join(cmp["fixed"][:3])
    if cmp.get("new"):
        line += f" · ⚠️ {L['new']}: " + "; ".join(cmp["new"][:3])
    return line


def render_report(data: dict, analysis: dict, writeup: dict, language: str, seconds: float,
                  compare: dict | None = None, share_url: str = "", explain_score: bool = True) -> str:
    # The rule-based fallback text is English, so keep the whole reply in one language then.
    L = LABELS["en" if writeup.get("model") == "rules" else _labels_key(language)]
    emoji, word = band(analysis["score"])
    host = urlparse(data.get("finalUrl") or data.get("url") or "").netloc.removeprefix("www.")
    checked = L["checked_luxor"] if data.get("engine") == "luxor-vm-chrome" else L["checked_local"]
    # Chat markdown (ASI:One) joins lines separated by a single newline into one paragraph,
    # so every line that must stand on its own gets a blank line or a list marker.
    lines = [
        f"### 🩺 Site Doctor: {host}",
        "",
        f"**{L['score']}: {analysis['score']}/100** {emoji} {L['bands'][word]}",
        "",
        *([_compare_line(compare, analysis["score"], L), ""] if compare else []),
        # What the score means, once per person: repeated in every reply it only pushed the fixes down.
        *([f"_{L['score_note']}_", ""] if explain_score else []),
        f"_{checked} · {seconds:.1f} s_",
        "",
        writeup["verdict"],
        "",
        f"**{L['fixes']}**",
        "",
    ]
    for idx, fix in enumerate(writeup["fixes"], start=1):
        lines.append(f"{idx}. **{fix['title']}** — {fix['why']}")
        if fix.get("how"):
            lines += ["", f"   ↳ {fix['how']}"]
        lines.append("")
    lines += [f"**{L['vitals']}**", ""] + [f"- {part}" for part in _fmt_vitals(analysis, L)]
    if writeup.get("visual"):
        lines += ["", f"👁 {writeup['visual']}"]
    # Only absolute links can be opened from a chat (relative ones are for the web API).
    shots = {k: v for k, v in (data.get("shots") or {}).items() if str(v).startswith("http")}
    if shots:
        links = []
        if shots.get("mobile"):
            links.append(f"[{L['m_shot']}]({shots['mobile']})")
        if shots.get("desktop"):
            links.append(f"[{L['d_shot']}]({shots['desktop']})")
        lines += ["", f"📸 {L['shots']}: " + " · ".join(links)]
        if not shots.get("mobile"):
            lines += ["", f"_{L['m_shot_none']}_"]
    if share_url:
        lines += ["", L["share"].format(url=share_url)]
    lines += ["", f"_{L['footer']}_"]
    return protect_code("\n".join(lines))


def render_details(last: dict, texts: list[dict] | None = None, labels: str = "en") -> str:
    """All findings. The findings are written in English; `texts` (same order) carries their
    translated title/detail/fix, with `labels` the matching label set. The markdown is always
    built here, never by a model, so the layout cannot get lost in translation."""
    L = LABELS[labels if texts else "en"]
    host = urlparse(last["url"]).netloc.removeprefix("www.")
    issues = last["analysis"]["issues"]
    texts = texts if texts and len(texts) == len(issues) else issues
    lines = [f"### 🩺 {L['details_title']}: {host} ({last['analysis']['score']}/100)", ""]
    if not issues:
        lines.append(L["no_issues"])
    for idx, (issue, text) in enumerate(zip(issues, texts), start=1):
        area = L["areas"].get(issue["area"], issue["area"])
        # Blank lines keep finding, detail and fix apart in chat markdown (see render_report).
        lines += [f"{idx}. **{text['title']}** _({area}, −{issue['penalty']})_", "",
                  f"   {text['detail']}", "",
                  f"   ↳ {L['fix_label']}: {text['fix']}", ""]
    # Points per area out of its maximum, so the total score adds up for the reader.
    areas = " · ".join(f"{L['areas'].get(k, k)} {v}/{AREA_MAX.get(k, '?')}" for k, v in last["analysis"]["areas"].items())
    lines += ["", f"`{areas}`"]
    return protect_code("\n".join(lines))


BLOCKED = {
    "en": ("### 🩺 Site Doctor: {host} 🛡\n\n"
           "This site answered my browser with an **anti-bot check** (HTTP {status}) instead of the page, "
           "so I can't measure it fairly. Real visitors usually see the normal site.\n\n"
           "_If this is your site, allow-list automated checks or send me another page._"),
    "ru": ("### 🩺 Site Doctor: {host} 🛡\n\n"
           "Сайт показал моему браузеру **защиту от ботов** (HTTP {status}) вместо страницы, "
           "поэтому честно измерить его не получится. Обычные посетители, как правило, видят нормальный сайт.\n\n"
           "_Если это ваш сайт — разрешите автоматические проверки или пришлите другую страницу._"),
}


BLOCKED_PLAIN = {
    "en": "This site answered a real browser with an anti-bot check (HTTP {status}) instead of the page, "
          "so it can't be measured fairly. Real visitors usually see the normal site.",
    "ru": "Сайт показал браузеру защиту от ботов (HTTP {status}) вместо страницы, поэтому честно измерить "
          "его не получится. Обычные посетители, как правило, видят нормальный сайт.",
}


def render_blocked(data: dict, url: str, language: str) -> str:
    host = urlparse(data.get("finalUrl") or url).netloc.removeprefix("www.")
    return BLOCKED[_labels_key(language)].format(host=host, status=data.get("status") or "?")


def render_unreachable(data: dict, url: str, language: str) -> str:
    U = UNREACHABLE[_labels_key(language)]
    host = urlparse(url).netloc
    reason = unreachable_reason(data)
    return f"### 🩺 Site Doctor: {U['title']} {host} 🔴\n\n{U[reason]}\n\n`{(data.get('error') or '')[:160]}`"


# ---------------------------------------------------------------- the specialist

# A rating of the last report: a bare thumbs up/down (any skin tone) or +/-.
_VOTE_RE = re.compile(r"^\s*(👍|👎|\+1?|-1?)[\U0001F3FB-\U0001F3FF\uFE0F]*\s*$")
FEEDBACK_REPLY = {
    "en": {"up": "Thanks! 🙏 What would make the report more useful? Write it in a line: I read every note.",
           "down": "Thanks for being honest. 🙏 What was wrong or missing? Write it in a line and I will fix it.",
           "note": "Noted, thank you! ✍️ Send another link any time.",
           "none": "I have no saved report to rate yet: send me a website link first."},
    "ru": {"up": "Спасибо! 🙏 Что сделало бы отчёт полезнее? Напишите в одну строку: я читаю каждый отзыв.",
           "down": "Спасибо за честность. 🙏 Что было не так или чего не хватило? Напишите в одну строку, и я исправлю.",
           "note": "Записал, спасибо! ✍️ Присылайте новую ссылку в любое время.",
           "none": "Пока нечего оценивать: сначала пришлите ссылку на сайт."},
}
NOTE_WINDOW_S = 600


DETAIL_WORDS = {"details", "detail", "more", "all", "full", "подробнее", "подробно", "детали", "все", "толығырақ"}
_MAX_MEMORY = 256


class SiteDoctor:
    def __init__(self) -> None:
        self.mode = os.getenv("BROWSER_BACKEND", "auto").strip().lower() or "auto"
        self.luxor = LUXOR
        self.local = LocalBrowser()
        self._last: OrderedDict[str, dict] = OrderedDict()

    def start(self) -> None:
        """Warm up the browser in the background, so the first real visitor after a restart does
        not pay for a cold disk (loading Playwright and Chrome took the first check past its
        deadline). The warm-up visits example.com; nothing is reported or counted."""
        if self.mode in ("auto", "luxor") and os.getenv("LUXOR_API_KEY", "").strip():
            self.luxor.warm_up_in_background()
        if self.mode != "luxor" and self.local.available and os.getenv("SD_WARMUP", "1") != "0":
            threading.Thread(target=self._warm_local, name="browser-warmup", daemon=True).start()

    def _warm_local(self) -> None:
        started = time.perf_counter()

        async def warm() -> None:
            await self.local.probe("https://example.com", 6000)
            # This loop closes after the warm-up: let the probe close its Chrome first.
            loop = asyncio.get_running_loop()
            await asyncio.gather(*[t for t in list(REAPERS) if t.get_loop() is loop], return_exceptions=True)

        try:
            asyncio.run(warm())
            LOGGER.info("Browser warm-up done in %.1f s", time.perf_counter() - started)
        except Exception as exc:  # noqa: BLE001 - a failed warm-up only means a slower first check
            LOGGER.warning("Browser warm-up failed: %s", str(exc)[:160])

    def engine_status(self) -> str:
        if self.mode != "local" and self.luxor.ready:
            return "luxor-vm-chrome"
        if self.mode != "luxor" and self.local.available:
            return "local-chrome"
        return "unavailable"

    async def _probe(self, url: str, budget_ms: int) -> dict:
        if self.mode != "local" and self.luxor.ready:
            try:
                data = await asyncio.to_thread(self.luxor.probe, url, budget_ms)
                data["engine"] = "luxor-vm-chrome"
                return data
            except BrowserUnavailable as exc:
                LOGGER.warning("Luxor probe failed: %s", exc)
                if self.mode == "luxor":
                    raise
        if self.mode != "luxor" and self.local.available:
            data = await self.local.probe(url, budget_ms)
            data["engine"] = "local-chrome"
            return data
        raise BrowserUnavailable(self.luxor.last_error or "no browser available yet")

    def _remember(self, sender: str, record: dict) -> None:
        self._last[sender] = record
        self._last.move_to_end(sender)
        while len(self._last) > _MAX_MEMORY:
            self._last.popitem(last=False)

    def last_report(self, sender: str) -> dict | None:
        return self._last.get(sender)

    def _save_report(self, report: dict, sender: str, previous_id: str | None) -> str:
        """Compare with this person's previous check of the same site (or the report they
        re-check), then save. Adds ``compare`` and ``id`` to the report; returns the public
        link to its page ("" when the host has no public address). Never fails the check."""
        try:
            owner = reports_store.owner_key(sender)
            prev = reports_store.load(previous_id) if previous_id else None
            if not prev or prev.get("host") != report.get("host"):
                prev = reports_store.last_for(owner, report.get("host", ""))
            cmp = reports_store.compare(prev, report) if prev else None
            if cmp:
                report["compare"] = cmp
                LOGGER.info("Re-check of %s: %s -> %s (%d fixed, %d new)", report.get("host"),
                            cmp["previous_score"], report.get("score"), len(cmp["fixed"]), len(cmp["new"]))
            report["id"] = reports_store.save(report, owner)
        except OSError as exc:
            LOGGER.warning("Report not saved: %s", exc)
            return ""
        base = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
        return f"{base}/report/{report['id']}" if base else ""

    async def check(self, url: str, user_text: str, sender: str, deadline_s: float,
                    language: str | None = None, previous_id: str | None = None) -> dict:
        """Check one website. Returns chat markdown in ``text`` and the same result as
        structured data in ``report`` (used by the web API / companion page)."""
        started = time.perf_counter()
        language = language or detect_language(user_text)
        lk = _labels_key(language)
        host = urlparse(url).hostname or ""
        base = {"url": url, "host": host.removeprefix("www."), "language": language,
                "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        if not is_public_url(url) or not await asyncio.to_thread(resolves_to_public, host):
            msg = {"en": "I can only check public websites (not localhost or private network addresses).",
                   "ru": "Я проверяю только публичные сайты (не localhost и не адреса внутренних сетей)."}
            return {"text": msg[lk], "model": "rules", "status": "rejected",
                    "report": {**base, "status": "rejected", "message": msg[lk]}}

        # ~7 s for the browser (hard stop +2 s), ~3-4 s for the write-up, rest is margin.
        # PROBE_BUDGET_MS raises it a little on slower hosts (sequential desktop + phone passes).
        target_ms = _int_env("PROBE_BUDGET_MS", 7000)
        probe_budget = int(max(4500, min(target_ms, (deadline_s - 6.5) * 1000)))
        data = await self._probe(url, probe_budget)
        engine = data.get("engine")
        if not data.get("ok"):
            reason = unreachable_reason(data)
            LOGGER.info("Unreachable %s: %s (%s), browser %s ms", host, reason,
                        (data.get("error") or "")[:160], data.get("elapsedMs"))
            return {"text": render_unreachable(data, url, language), "model": "rules",
                    "status": "unreachable", "engine": engine,
                    "report": {**base, "status": "unreachable", "reason": reason, "engine": engine,
                               "message": UNREACHABLE[lk][reason], "error": (data.get("error") or "")[:200]}}
        if blocked_by_bot_protection(data):
            text = render_blocked(data, url, language)
            return {"text": text, "model": "rules", "status": "blocked", "engine": engine,
                    "report": {**base, "status": "blocked", "engine": engine, "http_status": data.get("status"),
                               "message": BLOCKED_PLAIN[lk].format(status=data.get("status") or "?")}}

        analysis = analyze(data)
        llm_timeout = min(4.5, deadline_s - (time.perf_counter() - started) - 1.0)
        writeup = await asyncio.to_thread(write_report, data, analysis, language, llm_timeout)
        seconds = time.perf_counter() - started
        LOGGER.info("Checked %s: score %s, browser %s ms, write-up %s (%s ms), total %.1f s, phone shot %s %s %s cpus=%s links=%s",
                    host, analysis["score"], data.get("elapsedMs"),
                    writeup.get("model"), writeup.get("llm_ms", "-"), seconds,
                    "yes" if data.get("mobileJpeg") or (data.get("shots") or {}).get("mobile") else "no",
                    data.get("timing") or "", (data.get("mobile") or {}).get("hops") or "",
                    data.get("cpus") or "", (data.get("links") or {}).get("checked"))

        first_report = self.last_report(sender) is None
        compact = {k: v for k, v in data.items() if not k.endswith("Jpeg")}
        record = {"url": data.get("finalUrl") or url, "data": compact, "analysis": analysis,
                  "writeup": writeup, "language": language, "ts": time.time()}
        self._remember(sender, record)
        emoji, word = band(analysis["score"])
        report = {
            **base,
            "status": "completed",
            "final_url": data.get("finalUrl") or url,
            "http_status": data.get("status"),
            "score": analysis["score"],
            "band": word,
            "band_emoji": emoji,
            "areas": {k: {"score": v, "max": AREA_MAX[k]} for k, v in analysis["areas"].items()},
            "vitals": analysis["vitals"],
            "verdict": writeup["verdict"],
            "fixes": writeup["fixes"],
            "visual": writeup.get("visual", ""),
            "issues": analysis["issues"],
            "shots": data.get("shots") or {},
            "engine": engine,
            "model": writeup.get("model", "rules"),
            "seconds": round(seconds, 1),
        }
        share_url = await asyncio.to_thread(self._save_report, report, sender, previous_id)
        record["id"] = report.get("id")
        text = render_report(data, analysis, writeup, language, seconds,
                             compare=report.get("compare"), share_url=share_url, explain_score=first_report)
        return {"text": text, "model": writeup.get("model", "rules"), "status": "completed",
                "engine": engine, "score": analysis["score"], "report": report}

    def _feedback(self, user_text: str, sender: str, last: dict | None, language: str) -> dict | None:
        """A 👍/👎 for the last report, or the note that follows it. None: not feedback."""
        vote = _VOTE_RE.match(user_text or "")
        # A bare 👍 has no language: answer in the language of the report it rates.
        lk = _labels_key(last["language"] if vote and last else language)
        if vote:
            if not last or not last.get("id"):
                return {"text": FEEDBACK_REPLY[lk]["none"], "model": "rules", "status": "help"}
            kind = "up" if vote.group(1) in ("👍", "+", "+1") else "down"
            try:
                reports_store.add_feedback(last["id"], kind, who=reports_store.owner_key(sender))
            except OSError as exc:
                LOGGER.warning("Feedback not saved: %s", exc)
            LOGGER.info("Feedback %s for %s (%s)", kind, urlparse(last["url"]).hostname, last["id"])
            last["vote"], last["vote_ts"] = kind, time.time()
            return {"text": FEEDBACK_REPLY[lk][kind], "model": "rules", "status": "completed"}
        # The line right after a vote is the note, unless it is a question for the doctor.
        if (last and last.get("vote") and time.time() - last.get("vote_ts", 0) < NOTE_WINDOW_S
                and "?" not in user_text and not (set(re.findall(r"[\w]+", user_text.lower())) & DETAIL_WORDS)):
            kind = last.pop("vote")
            try:
                reports_store.add_feedback(last["id"], kind, user_text, who=reports_store.owner_key(sender))
            except OSError as exc:
                LOGGER.warning("Feedback note not saved: %s", exc)
            LOGGER.info("Feedback note (%s) for %s: %s", kind, urlparse(last["url"]).hostname, user_text[:200])
            return {"text": FEEDBACK_REPLY[lk]["note"], "model": "rules", "status": "completed"}
        if last:
            last.pop("vote", None)
        return None

    async def answer(self, user_text: str, sender: str, history: list[dict] | None) -> dict:
        language = detect_language(user_text)
        last = self.last_report(sender)
        rated = self._feedback(user_text, sender, last, language)
        if rated:
            return rated
        words = set(re.findall(r"[\w]+", user_text.lower()))
        if last and words & DETAIL_WORDS and len(words) <= 4:
            details = render_details(last)
            issues = last["analysis"]["issues"]
            if language != "English" and issues and candidate_models():
                try:
                    started = time.perf_counter()
                    tr = await asyncio.to_thread(translate_findings, issues, language, 8.0)
                    return {"text": render_details(last, tr["items"], _labels_key(language)), "status": "completed",
                            "model": tr["model"], "latency_ms": int((time.perf_counter() - started) * 1000)}
                except Exception as exc:  # noqa: BLE001 - English details are fine as a fallback
                    LOGGER.warning("Details translation failed: %s", str(exc)[:160])
            return {"text": details, "model": "rules", "status": "completed"}
        if last and candidate_models():
            context = {
                "site": last["url"], "score": last["analysis"]["score"], "areas": last["analysis"]["areas"],
                "vitals": last["analysis"]["vitals"], "findings": last["analysis"]["issues"][:10],
                "biggest_files": (last["data"].get("desktop") or {}).get("biggest", []),
                "console_errors": (last["data"].get("desktop") or {}).get("consoleErrors", [])[:5],
            }
            system = (
                "You are Site Doctor, a friendly website QA expert for small business owners. "
                "Answer the user's question about the website check below in at most 120 words, "
                f"in {language}. Use only these real measurements; never invent numbers. "
                "If they ask how to fix something, give concrete steps. Put any HTML or code in backticks.\n\n"
                "CHECK RESULT:\n" + json.dumps(context, ensure_ascii=False)
            )
            result = await asyncio.to_thread(llm_text, system, user_text, 9.0, history)
            return {"text": protect_code(result["text"]), "model": result["model"], "status": "completed"}
        return {"text": HELP[_labels_key(language)], "model": "rules", "status": "help"}

    async def handle(self, user_text: str, *, sender: str, history: list[dict] | None = None,
                     deadline_s: float = 15.0) -> dict:
        started = time.perf_counter()
        url = extract_url(user_text)
        if url:
            result = await self.check(url, user_text, sender, deadline_s)
        else:
            result = await self.answer(user_text, sender, history)
        result["latency_ms"] = int((time.perf_counter() - started) * 1000)
        result["markdown"] = True
        return result


DOCTOR = SiteDoctor()
