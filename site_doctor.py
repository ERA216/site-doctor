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
    weight_text,
    AREA_MAX,
    SITE_TYPES,
    analyze,
    band,
    blocked_by_bot_protection,
    candidate_models,
    llm_text,
    server_problem,
    translate_findings,
    unreachable_reason,
    versus,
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
        "score": "Health score", "fixes": "Top 3 fixes", "no_fixes": "Nothing to fix: none of our checks cost this site points.", "vitals": "Vitals",
        "main": "Main content", "weight": "page weight", "req": "requests",
        "fits": "fits the screen ✅", "overflow": "wider than the screen ❌", "mobile": "Mobile",
        "js": "JS errors", "failed": "failed files", "broken": "Broken links", "of": "of",
        "shots": "Screenshots", "m_shot": "📱 phone", "d_shot": "🖥 desktop",
        "m_shot_none": "📱 no phone screenshot: the site answered the phone too slowly",
        "since": "Since your last check", "fixed": "fixed", "new": "new",
        "unconfirmed": "not confirmed this time (the page was still loading)",
        "share": "🔗 [Your report as a page]({url}): send it to whoever builds your site, re-check it after the fixes",
        "checked_luxor": "Checked live in Chrome on a Luxor cloud VM · desktop + phone-sized screen (390 px)",
        "checked_local": "Checked live in Chrome · desktop + phone-sized screen (390 px)",
        "footer": "Reply **details** for every finding and how the score adds up, ask me anything about it, or send another link. Was this useful? Reply 👍 or 👎.",
        "bands": {"healthy": "healthy", "needs work": "needs work", "struggling": "struggling", "critical": "critical"},
        "details_title": "All findings", "no_issues": "No problems found — nice work!",
        "how_title": "How the score works",
        "how_intro": "A weighted score: each area has its share of the 100 points, and every problem takes points off its own area "
                     "(an area never goes below 0). Areas that cost you visitors weigh most.",
        "area_info": {
            "customers": "can visitors reach you or take the next step: contact details, one-tap call or chat, an action button on "
                         "the first phone screen, prices. Which of these count depends on the kind of site (docs need no call button).",
            "speed": "how fast the main content appears on a 4G phone (estimated from our Chrome timings), server response, "
                     "page weight, number of requests, layout jumps.",
            "mobile": "on a phone-sized screen (390 px): a viewport tag, nothing wider than the screen, readable text, "
                      "buttons big enough to tap.",
            "errors": "JavaScript errors, files that fail to load, broken links, an error status from the server.",
            "basics": "page title, meta description, one main heading (H1), page language, a preview image for shares, "
                      "image descriptions (alt).",
            "security": "the site opens over HTTPS.",
        },
        "fix_label": "Fix",
        "fix_points": "−{n} of 100, {impact}",
        "impact": {"high": "high impact", "medium": "medium impact", "low": "low impact"},
        "phone_est": "on a 4G phone (estimate)", "dc": "measured from our data centre",
        "score_note": "100 = nothing wrong found. Each problem takes points off, more for what costs you visitors "
                      "or customers. 90+ healthy · 70–89 needs work · 50–69 struggling · below 50 critical.",
        "cust": "Customers", "call": "call", "chat": "chat", "action": "action button on 1st screen", "prices": "prices",
        "contact": "contact",
        "areas": {"customers": "customers", "speed": "speed", "mobile": "mobile", "errors": "errors",
                  "basics": "basics", "security": "security"},
        "types": {"local": "a local business (café, salon, clinic)", "shop": "an online shop",
                  "app": "an app or online service", "info": "an info site (docs, blog, non-profit)"},
        "type_line": "🏷 Advice tuned for **{name}** ({how}) · wrong? Reply **local**, **shop**, **app** or **info**",
        "type_auto": "detected", "type_mine": "your choice",
        "type_unknown": "🏷 Couldn't tell what kind of site this is, so the advice is general · reply **local**, **shop**, **app** or **info** to tune it",
        "retuned": "Advice re-tuned for {name}, from the same check (nothing was re-measured).",
        "vs_title": "🆚 {mine} vs {rival}",
        "vs_scores": "**You: {a}/100 · {rival}: {b}/100** ({gap})",
        "vs_gap_they": "they lead by {n}", "vs_gap_you": "you lead by {n}", "vs_tie": "level",
        "vs_yours": "yours",
        "vs_rows": {"speed_est": "📱 Main content on a 4G phone", "speed_dc": "⚡ Main content (fast connection)",
                    "weight_mb": "📦 Page weight", "js_errors": "🐞 JavaScript errors", "broken_links": "🔗 Broken links",
                    "mobile_fits": "📐 Fits a phone screen", "call": "📞 One-tap call", "chat": "💬 Chat button",
                    "action_first_screen": "👆 Action button on 1st screen", "prices": "🏷 Prices shown",
                    "contact": "✉️ Contact details"},
        "vs_names": {"speed_s": "speed", "weight_mb": "page weight", "js_errors": "fewer errors",
                     "broken_links": "fewer broken links", "mobile_fits": "phone layout", "call": "one-tap call",
                     "chat": "chat button", "action_first_screen": "action button on the 1st screen",
                     "prices": "prices shown", "contact": "contact details"},
        "vs_they_lead": "⬆️ **They do better:** {items}",
        "vs_you_lead": "💪 **You do better:** {items}",
        "vs_level": "On these checks you are level.",
        "vs_pass": "🎯 Your top fixes below are worth up to **+{p}** points: enough to pass {rival} ({b}).",
        "vs_chase": "🎯 Your top fixes below are worth up to **+{p}** points; {rival} is {gap} ahead, so start with fix 1.",
        "vs_ahead": "🎯 You are ahead. The fixes below (up to +{p}) widen the lead.",
        "vs_fair": "_Both sites were opened in the same Chrome, seconds apart, and scored by the same rules ({name})._",
        "vs_fair_any": "_Both sites were opened in the same Chrome, seconds apart, and scored by the same rules._",
        "vs_failed": "🆚 Couldn't open {rival} for the comparison ({why}), so here is your site on its own. Try the comparison again in a minute.",
        "vs_why": {"dns": "the domain does not resolve", "ssl": "an SSL certificate problem", "refused": "the server refused",
                   "timeout": "it did not load in time", "other": "it did not open", "blocked": "it blocks automated visits",
                   "down": "its server answered with an error", "auth": "it asks for a password"},
    },
    "ru": {
        "score": "Оценка здоровья", "fixes": "Топ-3 исправления", "no_fixes": "Исправлять нечего: ни одна наша проверка не сняла с сайта баллы.", "vitals": "Показатели",
        "main": "Основной контент", "weight": "вес страницы", "req": "запросов",
        "fits": "помещается в экран ✅", "overflow": "шире экрана ❌", "mobile": "Телефон",
        "js": "Ошибки JS", "failed": "не загрузились", "broken": "Битые ссылки", "of": "из",
        "shots": "Скриншоты", "m_shot": "📱 телефон", "d_shot": "🖥 компьютер",
        "m_shot_none": "📱 снимка телефона нет: сайт слишком долго отвечал телефону",
        "since": "С прошлой проверки", "fixed": "исправлено", "new": "новое",
        "unconfirmed": "в этот раз не подтверждено (страница ещё грузилась)",
        "share": "🔗 [Отчёт отдельной страницей]({url}): отправьте тому, кто делает ваш сайт, и перепроверьте после исправлений",
        "checked_luxor": "Проверено вживую в Chrome в облачной VM Luxor · компьютер + экран телефона (390 px)",
        "checked_local": "Проверено вживую в Chrome · компьютер + экран телефона (390 px)",
        "footer": "Напишите **подробнее**, чтобы увидеть все находки и как сложилась оценка, задайте вопрос или пришлите другую ссылку. Отчёт был полезен? Ответьте 👍 или 👎.",
        "bands": {"healthy": "всё хорошо", "needs work": "есть что улучшить", "struggling": "много проблем", "critical": "критично"},
        "details_title": "Все находки", "no_issues": "Проблем не найдено — отличная работа!",
        "how_title": "Как считается оценка",
        "how_intro": "Оценка взвешенная: у каждого раздела своя доля из 100 баллов, и каждая проблема снимает баллы в своём разделе "
                     "(ниже 0 раздел не опускается). Больше всего весят разделы, из-за которых вы теряете посетителей.",
        "area_info": {
            "customers": "могут ли посетители связаться с вами или сделать следующий шаг: контакты, звонок или чат в одно касание, "
                         "кнопка действия на первом экране телефона, цены. Что из этого проверяем, зависит от типа сайта (документации кнопка звонка не нужна).",
            "speed": "как быстро основной контент появляется на телефоне с 4G (оценка по замерам в Chrome), ответ сервера, "
                     "вес страницы, число запросов, прыжки вёрстки.",
            "mobile": "на экране телефона (390 px): тег viewport, ничего не шире экрана, читаемый текст, кнопки, по которым легко попасть.",
            "errors": "ошибки JavaScript, файлы, которые не загрузились, битые ссылки, код ошибки от сервера.",
            "basics": "заголовок страницы, мета-описание, один главный заголовок (H1), язык страницы, картинка для превью, "
                      "описания картинок (alt).",
            "security": "сайт открывается по HTTPS.",
        },
        "fix_label": "Как исправить",
        "fix_points": "−{n} из 100, {impact}",
        "impact": {"high": "сильно влияет", "medium": "влияет средне", "low": "мелочь"},
        "phone_est": "на телефоне с 4G (оценка)", "dc": "замер из дата-центра",
        "score_note": "100 — проблем не нашли. За каждую проблему снимаем баллы, больше — за то, из-за чего вы теряете "
                      "посетителей и клиентов. 90+ всё хорошо · 70–89 есть что улучшить · 50–69 много проблем · ниже 50 критично.",
        "cust": "Клиенты", "call": "звонок", "chat": "чат", "action": "кнопка действия на 1-м экране", "prices": "цены",
        "contact": "контакты",
        "areas": {"customers": "клиенты", "speed": "скорость", "mobile": "телефон", "errors": "ошибки",
                  "basics": "основы", "security": "безопасность"},
        "types": {"local": "местного бизнеса (кафе, салон, клиника)", "shop": "интернет-магазина",
                  "app": "сервиса или программы", "info": "инфо-сайта (документация, блог, некоммерческий)"},
        "type_line": "🏷 Советы подобраны для **{name}** ({how}) · не так? Ответьте **бизнес**, **магазин**, **сервис** или **инфо**",
        "type_auto": "определено автоматически", "type_mine": "ваш выбор",
        "type_unknown": "🏷 Не понял, что это за сайт, поэтому советы общие · ответьте **бизнес**, **магазин**, **сервис** или **инфо**, чтобы их уточнить",
        "retuned": "Советы пересчитаны для {name} по той же проверке (заново ничего не измеряли).",
        "vs_title": "🆚 {mine} против {rival}",
        "vs_scores": "**Вы: {a}/100 · {rival}: {b}/100** ({gap})",
        "vs_gap_they": "они впереди на {n}", "vs_gap_you": "вы впереди на {n}", "vs_tie": "поровну",
        "vs_yours": "ваш",
        "vs_rows": {"speed_est": "📱 Основной контент на телефоне с 4G", "speed_dc": "⚡ Основной контент (быстрый интернет)",
                    "weight_mb": "📦 Вес страницы", "js_errors": "🐞 Ошибки JavaScript", "broken_links": "🔗 Битые ссылки",
                    "mobile_fits": "📐 Помещается в экран телефона", "call": "📞 Звонок в одно касание", "chat": "💬 Кнопка чата",
                    "action_first_screen": "👆 Кнопка действия на 1-м экране", "prices": "🏷 Цены на сайте",
                    "contact": "✉️ Контакты"},
        "vs_names": {"speed_s": "скорость", "weight_mb": "вес страницы", "js_errors": "меньше ошибок",
                     "broken_links": "меньше битых ссылок", "mobile_fits": "вид на телефоне", "call": "звонок в одно касание",
                     "chat": "кнопка чата", "action_first_screen": "кнопка действия на 1-м экране",
                     "prices": "цены на сайте", "contact": "контакты"},
        "vs_they_lead": "⬆️ **У них лучше:** {items}",
        "vs_you_lead": "💪 **У вас лучше:** {items}",
        "vs_level": "По этим проверкам вы на равных.",
        "vs_pass": "🎯 Исправления ниже стоят до **+{p}** баллов: этого хватит, чтобы обойти {rival} ({b}).",
        "vs_chase": "🎯 Исправления ниже стоят до **+{p}** баллов; {rival} впереди на {gap}, начните с первого.",
        "vs_ahead": "🎯 Вы впереди. Исправления ниже (до +{p}) увеличат отрыв.",
        "vs_fair": "_Оба сайта открыты в одном Chrome с разницей в несколько секунд и оценены по одним правилам ({name})._",
        "vs_fair_any": "_Оба сайта открыты в одном Chrome с разницей в несколько секунд и оценены по одним правилам._",
        "vs_failed": "🆚 Не удалось открыть {rival} для сравнения ({why}), поэтому ниже только ваш сайт. Попробуйте сравнить ещё раз через минуту.",
        "vs_why": {"dns": "домен не находится", "ssl": "проблема с SSL-сертификатом", "refused": "сервер отказал",
                   "timeout": "не загрузился вовремя", "other": "не открылся", "blocked": "закрыт от автоматических визитов",
                   "down": "его сервер ответил ошибкой", "auth": "он просит пароль"},
    },
}

HELP = {
    "en": (
        "### 🩺 Site Doctor\n\n"
        "Send me any website link — for example `yourshop.com` or `https://yourcafe.co.uk`.\n\n"
        "In about 10 seconds I open it in Chrome (desktop + a phone-sized screen) and tell you whether visitors "
        "can **reach you or buy** (one-tap call or chat, an action button, prices) and what slows them down: "
        "**speed, mobile layout, JavaScript errors, broken links and basics** — "
        "with a health score, screenshots and **3 concrete fixes**.\n\n"
        "🆚 Send **two links** (yours first, then a competitor's) to see where they beat you, side by side."
    ),
    "ru": (
        "### 🩺 Site Doctor\n\n"
        "Пришлите ссылку на любой сайт — например `shop.kz` или `https://вашсайт.kz`.\n\n"
        "Примерно за 10 секунд я открою его в Chrome (компьютер + экран телефона) и расскажу, могут ли посетители "
        "**связаться с вами или купить** (звонок или чат в одно касание, кнопка действия, цены) и что им мешает: "
        "**скорость, мобильная версия, ошибки JavaScript, битые ссылки и основы** — "
        "с оценкой, скриншотами и **3 конкретными исправлениями**.\n\n"
        "🆚 Пришлите **две ссылки** (сначала свою, потом конкурента), и я покажу рядом, в чём он вас обходит."
    ),
}

UNREACHABLE = {
    "en": {
        "dns": "This domain does not exist or its DNS is broken — visitors get “site can’t be reached”. Check the spelling or your domain/DNS settings.",
        "ssl": "The site has an SSL certificate problem — browsers show a scary security warning and most visitors leave. Renew or fix the certificate.",
        "refused": "The server refused the connection — the site is down for everyone right now. Check your hosting.",
        "timeout": "The site did not answer within the time limit. Either it is very slow (phone visitors would give up too: check your hosting and page weight) or it is holding back repeated automated checks. Try again in a few minutes.",
        "other": "The site could not be opened in a real browser.",
        "down": "The server answered with an error page instead of the site: visitors see the same error right now. Check your hosting or the site's code, then check again.",
        "auth": "This page asks for a password, so visitors without one cannot see it. Send the address of a public page.",
        "title": "Couldn’t open",
    },
    "ru": {
        "dns": "Такого домена нет или сломан DNS — посетители видят «Не удаётся получить доступ к сайту». Проверьте адрес или настройки домена.",
        "ssl": "У сайта проблема с SSL-сертификатом — браузер показывает предупреждение, и большинство посетителей уходят. Обновите сертификат.",
        "refused": "Сервер отказал в подключении — сайт сейчас не работает ни у кого. Проверьте хостинг.",
        "timeout": "Сайт не ответил за отведённое время. Либо он очень медленный (посетители с телефонов тоже не дождутся: проверьте хостинг и вес страницы), либо притормаживает частые автоматические проверки. Попробуйте ещё раз через несколько минут.",
        "other": "Не удалось открыть сайт в настоящем браузере.",
        "down": "Сервер ответил страницей с ошибкой вместо сайта: посетители сейчас видят то же самое. Проверьте хостинг или код сайта и проверьте ещё раз.",
        "auth": "Эта страница просит пароль, поэтому посетители без него её не видят. Пришлите адрес открытой страницы.",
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


def _site(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower().rstrip(".").removeprefix("www.")
    except ValueError:
        return ""


def extract_urls(text: str, limit: int = 2) -> list[str]:
    """The website links in the text, in order, one per site (normalised like extract_url).
    Pages of one site (shop.com, shop.com/menu, m.shop.com) count once: two links of the same
    site are not a comparison."""
    text = text or ""
    found: list[tuple[int, str]] = []
    taken: list[tuple[int, int]] = []
    for m in _SCHEME_URL_RE.finditer(text):
        found.append((m.start(), m.group(0).rstrip(_TRAILING)))
        taken.append((m.start(), m.end()))
    for m in _URL_RE.finditer(text):
        if any(a <= m.start() < b for a, b in taken):
            continue
        raw, tld = m.group(1).rstrip(_TRAILING), m.group(2).lower()
        if not raw.lower().startswith(("http://", "https://")):
            if tld in _NOT_TLDS:
                continue
            raw = "https://" + raw
        found.append((m.start(), raw))
    urls: list[str] = []
    sites: list[str] = []
    for _, url in sorted(found):
        site = _site(url)
        if not site or any(site == s or site.endswith("." + s) or s.endswith("." + site) for s in sites):
            continue
        sites.append(site)
        urls.append(url)
    return urls[:limit]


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
        # Only the checks that fit this kind of site (a docs site is not asked for a call button).
        names = {"contact": L["contact"], "call": L["call"], "chat": L["chat"],
                 "action_first_screen": L["action"], "prices": L["prices"]}
        checks = c.get("checks") or ["call", "chat", "action_first_screen", "prices"]
        parts.append(f"🤝 {L['cust']}: " + " · ".join(f"{names[k]} {mark(c.get(k))}" for k in checks))
    if v.get("main_content_s") is not None:
        # Measured and estimated numbers are labelled as such, never mixed up.
        # A blank screen or a first paint only gives a lower bound: shown as "≥".
        low = v.get("main_content_kind") in ("blank", "fcp")
        dc = f"{'≥' if low else ''}{v['main_content_s']} s"
        speed = (f"📱 **{'≥' if low else '~'}{v['main_content_phone_s']} s** {L['phone_est']} · 🖥 {dc} {L['dc']}"
                 if v.get("main_content_phone_s") else f"**{dc}**")
        ge = "" if v.get("weight_complete", True) else "≥"  # page still loading when we stopped
        parts.append(f"⚡ {L['main']}: {speed} · 📦 {L['weight']} {ge}{weight_text(v['weight_mb'], v.get('weight_kb'))}, {ge}{v['requests']} {L['req']}")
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
    if cmp.get("unconfirmed"):
        line += f" · ❔ {L['unconfirmed']}: " + "; ".join(cmp["unconfirmed"][:3])
    return line


def type_line(analysis: dict, L: dict) -> str:
    """🏷 What kind of site the advice was tuned for, and how to change it."""
    c = analysis["vitals"].get("customers") or {}
    stype = c.get("site_type") or ""
    if not stype:
        return L["type_unknown"]
    how = L["type_auto"] if c.get("site_type_auto", True) else L["type_mine"]
    return L["type_line"].format(name=L["types"][stype], how=how)


# The owner's answer to "what kind of site is it?" (a short reply, or a word next to the link).
TYPE_WORDS = {
    "local": {"local", "business", "cafe", "café", "restaurant", "salon", "clinic", "bakery", "бизнес", "местный",
              "локальный", "кафе", "ресторан", "салон", "клиника", "пекарня", "бизнеса"},
    "shop": {"shop", "store", "ecommerce", "e-commerce", "eshop", "магазин", "интернет-магазин", "дүкен"},
    "app": {"app", "saas", "software", "service", "tool", "startup", "сервис", "приложение", "программа", "стартап",
            "қызмет"},
    "info": {"info", "blog", "docs", "documentation", "nonprofit", "non-profit", "portfolio", "research", "news",
             "инфо", "блог", "документация", "некоммерческий", "портфолио", "новости"},
}
_TYPE_FILLER = {"it", "its", "it's", "is", "a", "an", "my", "this", "site", "website", "type", "as", "the", "check",
                "this's", "это", "мой", "у", "меня", "сайт", "тип", "как", "проверь", "проверить", "s"}


def site_type_reply(text: str) -> str:
    """local / shop / app / info when the text (without its link) is just the owner naming the
    kind of site ("shop", "it's a blog", "это магазин"); "" otherwise, so ordinary questions
    ("can customers order?") never change the type."""
    text = _SCHEME_URL_RE.sub(" ", text or "")
    text = _URL_RE.sub(" ", text)
    words = re.findall(r"[\w'-]+", text.lower())
    found = {kind for kind, names in TYPE_WORDS.items() for w in words if w in names}
    rest = [w for w in words if w not in _TYPE_FILLER and not any(w in n for n in TYPE_WORDS.values())]
    return found.pop() if len(found) == 1 and not rest and len(words) <= 6 else ""


def page_name(url: str, limit: int = 48) -> str:
    """The checked page as people typed it: the domain, plus the path when it is not the home page
    ("name.github.io/project"). A domain alone made a tester unsure the right page was checked."""
    p = urlparse(url or "")
    name = p.netloc.removeprefix("www.") + (p.path.rstrip("/") if p.path not in ("", "/") else "")
    return name if len(name) <= limit else name[: limit - 1] + "…"


def render_report(data: dict, analysis: dict, writeup: dict, language: str, seconds: float,
                  compare: dict | None = None, share_url: str = "", explain_score: bool = True) -> str:
    # The rule-based fallback text is English, so keep the whole reply in one language then.
    L = LABELS["en" if writeup.get("model") == "rules" else _labels_key(language)]
    emoji, word = band(analysis["score"])
    host = page_name(data.get("finalUrl") or data.get("url") or "")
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
        *([type_line(analysis, L), ""] if (analysis["vitals"].get("customers") is not None) else []),
        writeup["verdict"],
        "",
        f"**{L['fixes']}**",
        "",
    ]
    for idx, fix in enumerate(writeup["fixes"], start=1):
        # The points the fix wins back: which one matters most, at a glance.
        cost = f" · _{L['fix_points'].format(n=fix['points'], impact=L['impact'][fix['impact']])}_" if fix.get("points") else ""
        lines.append(f"{idx}. **{fix['title']}**{cost} — {fix['why']}")
        if fix.get("how"):
            lines += ["", f"   ↳ {fix['how']}"]
        lines.append("")
    if not writeup["fixes"]:
        lines += [L.get("no_fixes", "Nothing to fix."), ""]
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


def _vs_value(key: str, value, estimate: bool, kb: int | None = None) -> str:
    if value is None:
        return "—" if key in ("speed_s", "weight_mb", "js_errors", "broken_links") else "❔"
    if isinstance(value, bool):
        return "✅" if value else "❌"
    if key == "speed_s":
        return f"{'~' if estimate else ''}{value} s"
    if key == "weight_mb":
        return weight_text(value, kb)
    return str(value)


def render_versus(vs: dict, mine: str, fixes: list[dict], L: dict, kind_name: str = "") -> str:
    """🆚 Your site against a competitor's: scores, the facts side by side (the better one in
    bold), who leads where, and whether your top fixes are enough to pass them."""
    a, b, rival = vs["score"], vs["rival_score"], vs["rival"]
    gap = (L["vs_gap_they"].format(n=b - a) if b > a else L["vs_gap_you"].format(n=a - b) if a > b else L["vs_tie"])
    lines = [f"### {L['vs_title'].format(mine=mine, rival=rival)}", "",
             L["vs_scores"].format(a=a, b=b, rival=rival, gap=gap), "",
             f"| | {L['vs_yours']} | {rival} |", "|---|---|---|"]
    for row in vs["rows"]:
        key = row["key"]
        label = L["vs_rows"]["speed_est" if vs.get("speed_estimate") else "speed_dc"] if key == "speed_s" else L["vs_rows"][key]
        mv = _vs_value(key, row["mine"], vs.get("speed_estimate"), row.get("mine_kb"))
        tv = _vs_value(key, row["theirs"], vs.get("speed_estimate"), row.get("theirs_kb"))
        if row["better"] == "mine" and not isinstance(row["mine"], bool):
            mv = f"**{mv}**"
        if row["better"] == "theirs" and not isinstance(row["theirs"], bool):
            tv = f"**{tv}**"
        lines.append(f"| {label} | {mv} | {tv} |")
    lines.append("")
    names = L["vs_names"]
    if vs["they_lead"]:
        lines += [L["vs_they_lead"].format(items=", ".join(names[k] for k in vs["they_lead"])), ""]
    if vs["you_lead"]:
        lines += [L["vs_you_lead"].format(items=", ".join(names[k] for k in vs["you_lead"])), ""]
    if not vs["they_lead"] and not vs["you_lead"]:
        lines += [L["vs_level"], ""]
    points = sum(f.get("points") or 0 for f in fixes)
    if points:
        if a >= b:
            lines.append(L["vs_ahead"].format(p=points))
        elif a + points > b:
            lines.append(L["vs_pass"].format(p=points, rival=rival, b=b))
        else:
            lines.append(L["vs_chase"].format(p=points, rival=rival, gap=b - a))
        lines.append("")
    lines.append(L["vs_fair"].format(name=kind_name) if kind_name else L["vs_fair_any"])
    return "\n".join(lines)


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
    # Points per area out of its maximum, and what each area measures, so the total adds up
    # and every finding's area means something (@ivie, @pragna: "explain how points are scored").
    lines += ["", f"**{L['how_title']}**", "", L["how_intro"], ""]
    for k, v in last["analysis"]["areas"].items():
        lines.append(f"- **{L['areas'].get(k, k)} {v}/{AREA_MAX.get(k, '?')}**: {L['area_info'].get(k, '')}")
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
# A question about the last check when the language model does not answer in time.
MODEL_DOWN = {
    "en": "I could not answer that in time just now: please ask again in a minute. Meanwhile, here is everything "
          "the last check measured.",
    "ru": "Сейчас не успел ответить на вопрос: спросите ещё раз через минуту. А пока вот всё, что измерила "
          "последняя проверка.",
}


DETAIL_WORDS = {"details", "detail", "more", "all", "full", "подробнее", "подробно", "детали", "все", "толығырақ"}
_MAX_MEMORY = 256


_MENTION = re.compile(r"(?:^|(?<=\s))@[A-Za-z0-9][\w.-]*")

# A comparison opens two sites one after the other (two Chromes at once on the small hosting
# plan slowed both past the limit), so it gets a longer limit, still under the 20 s promise.
COMPARE_SLA_S = 19.0


def is_comparison(text: str) -> bool:
    """True when the message holds links to two different sites."""
    text = _MENTION.sub(" ", text or "")
    return bool(extract_url(text)) and len(extract_urls(text)) == 2


class BrowserBusy(BrowserUnavailable):
    """Every Chrome slot is taken (checks from the page and from the chat share them)."""


# How long a check may wait for a free Chrome before it answers "busy": a check that waits
# longer would not fit its own time limit anyway.
SLOT_WAIT_S = 4.0


class SiteDoctor:
    def __init__(self) -> None:
        self.mode = os.getenv("BROWSER_BACKEND", "auto").strip().lower() or "auto"
        self.luxor = LUXOR
        self.local = LocalBrowser()
        self._last: OrderedDict[str, dict] = OrderedDict()
        # At most this many Chromes at once, for the web page and the chat together: the small
        # hosting plan does not fit more (each check opens one Chrome; a comparison, two in a row).
        self._browser_slots = threading.BoundedSemaphore(max(1, _int_env("WEB_MAX_PARALLEL", 2)))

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
        # Wait for a free Chrome without blocking the event loop. Polling (not a thread blocked in
        # acquire) keeps it safe to cancel: a cancelled wait can never take a slot and keep it.
        waited = time.monotonic() + SLOT_WAIT_S
        while not self._browser_slots.acquire(blocking=False):
            if time.monotonic() >= waited:
                raise BrowserBusy("all browser slots are busy")
            await asyncio.sleep(0.1)
        try:
            return await self._probe_now(url, budget_ms)
        finally:
            self._browser_slots.release()

    async def _probe_now(self, url: str, budget_ms: int) -> dict:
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
        record = self._last.get(sender)
        if record is None:
            # After a restart (every deploy) the memory is empty: read the copy kept on disk.
            record = reports_store.load_memory(reports_store.owner_key(sender))
            if record is not None:
                self._remember(sender, record)
        return record

    def _save_report(self, report: dict, sender: str, previous_id: str | None, compare: bool = True) -> str:
        """Compare with this person's previous check of the same site (or the report they
        re-check), then save. Adds ``compare`` and ``id`` to the report; returns the public
        link to its page ("" when the host has no public address). Never fails the check."""
        try:
            owner = reports_store.owner_key(sender)
            prev = reports_store.load(previous_id) if previous_id and compare else None
            if compare and (not prev or prev.get("host") != report.get("host")):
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
                    language: str | None = None, previous_id: str | None = None, kind: str | None = None) -> dict:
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

        # The page's site-type switch (kind + the report it was shown on): re-tune that report from
        # the same measurements, like "shop" in chat. A new browser visit would move the numbers
        # and list dropped advice as "fixed", hiding what the switch changed (@royxzyz8393).
        switched = kind in SITE_TYPES and bool(previous_id)
        last = self.last_report(sender) if switched else None
        if last and last.get("id") == previous_id and last.get("data"):
            return await self.retune(last, kind, sender, language)

        data = await self._probe(url, self._probe_budget(deadline_s))
        failed = self._not_measured(data, url, base, language)
        if failed:
            return failed

        # The owner's own answer to "what kind of site is it?": next to the link, or chosen before.
        kind = (kind if kind in SITE_TYPES else "") or site_type_reply(user_text) or await asyncio.to_thread(
            self._chosen_kind, sender, host)
        return await self._complete(data, url, base, language, sender, started, deadline_s, previous_id, kind,
                                    compare=not switched)

    @staticmethod
    def _probe_budget(deadline_s: float) -> int:
        # ~7 s for the browser (hard stop +2 s), ~3-4 s for the write-up, rest is margin.
        # PROBE_BUDGET_MS raises it a little on slower hosts (sequential desktop + phone passes).
        target_ms = _int_env("PROBE_BUDGET_MS", 7000)
        return int(max(4500, min(target_ms, (deadline_s - 6.5) * 1000)))

    def _not_measured(self, data: dict, url: str, base: dict, language: str) -> dict | None:
        """The answer for a site that could not be measured (down, or an anti-bot wall); None if it was."""
        lk = _labels_key(language)
        engine = data.get("engine")
        if not data.get("ok"):
            reason = unreachable_reason(data)
            LOGGER.info("Unreachable %s: %s (%s), browser %s ms %s", base["host"], reason,
                        (data.get("error") or "")[:160], data.get("elapsedMs"), data.get("timing") or "")
            return {"text": render_unreachable(data, url, language), "model": "rules",
                    "status": "unreachable", "engine": engine,
                    "report": {**base, "status": "unreachable", "reason": reason, "engine": engine,
                               "message": UNREACHABLE[lk][reason], "error": (data.get("error") or "")[:200]}}
        problem = server_problem(data)
        if problem and not blocked_by_bot_protection(data):
            # An outage (5xx) or a password (401) is what visitors get too, not a bot wall.
            LOGGER.info("Server error page at %s: HTTP %s", base["host"], data.get("status"))
            message = f"{UNREACHABLE[lk][problem]} (HTTP {data.get('status')})"
            return {"text": f"### 🩺 Site Doctor: {UNREACHABLE[lk]['title']} {base['host']} 🔴\n\n{message}",
                    "model": "rules", "status": "unreachable", "engine": engine,
                    "report": {**base, "status": "unreachable", "reason": problem, "engine": engine,
                               "message": message, "http_status": data.get("status")}}
        if blocked_by_bot_protection(data):
            return {"text": render_blocked(data, url, language), "model": "rules", "status": "blocked", "engine": engine,
                    "report": {**base, "status": "blocked", "engine": engine, "http_status": data.get("status"),
                               "message": BLOCKED_PLAIN[lk].format(status=data.get("status") or "?")}}
        return None

    async def compare(self, url: str, rival_url: str, user_text: str, sender: str, deadline_s: float,
                      language: str | None = None, kind: str | None = None) -> dict:
        """Your site against a competitor's: yours opens in Chrome first, theirs right after with
        the time that is left, and both are scored by the same rules for your kind of site. The
        report is yours (fixes, screenshots, re-check) with the comparison on top."""
        started = time.perf_counter()
        language = language or detect_language(user_text)
        lk = _labels_key(language)
        host = urlparse(url).hostname or ""
        rival = _site(rival_url)
        base = {"url": url, "host": host.removeprefix("www."), "language": language,
                "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        for u in (url, rival_url):
            h = urlparse(u).hostname or ""
            if not is_public_url(u) or not await asyncio.to_thread(resolves_to_public, h):
                msg = {"en": "I can only check public websites (not localhost or private network addresses).",
                       "ru": "Я проверяю только публичные сайты (не localhost и не адреса внутренних сетей)."}
                return {"text": msg[lk], "model": "rules", "status": "rejected",
                        "report": {**base, "status": "rejected", "message": msg[lk]}}
        # One Chrome at a time: two at once on the small hosting plan slowed both past the limit.
        mine = await self._probe(url, self._probe_budget(deadline_s - 4.5))
        failed = self._not_measured(mine, url, base, language)
        if failed:
            return failed
        kind = (kind if kind in SITE_TYPES else "") or site_type_reply(user_text) or await asyncio.to_thread(
            self._chosen_kind, sender, host)
        # Your write-up needs only your site: the model writes it while their site loads.
        writeup = asyncio.ensure_future(asyncio.to_thread(write_report, mine, analyze(mine, kind or None), language, 4.5))
        # Theirs gets what is left, minus ~4 s: a probe runs ~1.8 s past its budget (Chrome start,
        # hard stop), then scoring, saving and sending. Two heavy sites answer in ~16.5 s
        # (gymshark.com vs alphaleteathletics.com took 18.1 s with 3 s kept back).
        left_ms = int((deadline_s - (time.perf_counter() - started) - 4.0) * 1000)
        theirs: dict | BaseException
        if left_ms < 3500:
            theirs = TimeoutError("no time left for the competitor")
        else:
            try:
                # A hard limit too: their browser may start slowly or run past its budget, and the
                # whole comparison must not hit the outer limit and lose your finished report.
                theirs = await asyncio.wait_for(self._probe(rival_url, max(4000, min(7000, left_ms))),
                                                timeout=left_ms / 1000 + 2.0)
            except Exception as exc:  # noqa: BLE001 - their site failing must not lose your report
                theirs = exc
        why = ""
        if isinstance(theirs, BaseException):
            why = "timeout" if "imeout" in type(theirs).__name__ else "other"
        elif not theirs.get("ok"):
            why = unreachable_reason(theirs)
        elif blocked_by_bot_protection(theirs):
            why = "blocked"
        elif server_problem(theirs):
            why = server_problem(theirs)
        if why:
            LOGGER.info("Rival %s not measured: %s (%s)", rival, why,
                        str(theirs)[:160] if isinstance(theirs, BaseException) else (theirs.get("error") or "")[:160])
        return await self._complete(mine, url, base, language, sender, started, deadline_s, None, kind,
                                    rival=None if why else theirs, rival_name=rival, rival_failed=why,
                                    writeup=await writeup)

    def _chosen_kind(self, sender: str, host: str) -> str:
        """The site type this person picked for this site last time ("" if they never did)."""
        try:
            prev = reports_store.last_for(reports_store.owner_key(sender), host.removeprefix("www."))
        except OSError:
            return ""
        c = ((prev or {}).get("vitals") or {}).get("customers") or {}
        return c.get("site_type") or "" if c.get("site_type_auto") is False else ""

    async def retune(self, last: dict, kind: str, sender: str, language: str) -> dict:
        """Re-do the advice of the last check for the kind of site the owner named, from the same
        measurements (no new browser visit, so it takes only the write-up's few seconds)."""
        started = time.perf_counter()
        data = last["data"]
        url = last["url"]
        host = urlparse(url).hostname or ""
        base = {"url": url, "host": host.removeprefix("www."), "language": language,
                "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        LOGGER.info("Re-tune %s as %s", host, kind)
        rival = last.get("rival") or {}
        # The report keeps the original check's time: a re-tune measures nothing (@nanna5934 saw
        # "1.5 s" replace "10.8 s").
        return await self._complete(data, url, base, language, sender, started, 12.0, None, kind, retuned=True,
                                    rival=rival.get("data"), rival_name=rival.get("name", ""),
                                    took=last.get("seconds"))

    async def _complete(self, data: dict, url: str, base: dict, language: str, sender: str, started: float,
                        deadline_s: float, previous_id: str | None, kind: str = "", retuned: bool = False,
                        compare: bool = True, rival: dict | None = None, rival_name: str = "",
                        rival_failed: str = "", writeup: dict | None = None, took: float | None = None) -> dict:
        """Score, write up, save and render a successful probe (with a competitor's: compared)."""
        host = base["host"]
        analysis = analyze(data, kind or None)
        vs = None
        if rival is not None:
            # Their site is judged as your kind of site: the same checks, the same weights.
            stype = (analysis["vitals"].get("customers") or {}).get("site_type") or None
            vs = versus(analysis, analyze(rival, stype), rival_name)
            vs["rival_url"] = rival.get("finalUrl") or rival.get("url") or ""
            vs["rival_shots"] = rival.get("shots") or {}
            vs["site_type"] = stype or ""
            LOGGER.info("Compared %s with %s: %s vs %s, they lead in %s", host, rival_name, analysis["score"],
                        vs["rival_score"], ",".join(vs["they_lead"]) or "-")
        if writeup is None:  # a comparison has it written already, while the competitor loaded
            llm_timeout = min(4.5, deadline_s - (time.perf_counter() - started) - 1.0)
            writeup = await asyncio.to_thread(write_report, data, analysis, language, llm_timeout)
        seconds = time.perf_counter() - started
        engine = data.get("engine")
        # "via" tells chat (ASI:One) checks from web-page checks when a tester reports odd results.
        LOGGER.info("Checked %s via %s: score %s, browser %s ms, write-up %s (%s ms), total %.1f s, phone shot %s %s %s cpus=%s links=%s",
                    host, "web" if str(sender).startswith("web:") else "chat", analysis["score"], data.get("elapsedMs"),
                    writeup.get("model"), writeup.get("llm_ms", "-"), seconds,
                    "yes" if data.get("mobileJpeg") or (data.get("shots") or {}).get("mobile") else "no",
                    data.get("timing") or "", (data.get("mobile") or {}).get("hops") or "",
                    data.get("cpus") or "", (data.get("links") or {}).get("checked"))

        shown = took if took else seconds  # what the report says the check took
        first_report = self.last_report(sender) is None
        compact = {k: v for k, v in data.items() if not k.endswith("Jpeg")}
        record = {"url": data.get("finalUrl") or url, "data": compact, "analysis": analysis,
                  "writeup": writeup, "language": language, "ts": time.time(), "seconds": round(shown, 1),
                  # The competitor's measurements, so naming the site type re-tunes the comparison too.
                  **({"versus": vs, "rival": {"name": rival_name,
                                              "data": {k: v for k, v in rival.items() if not k.endswith("Jpeg")}}}
                     if vs else {})}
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
            "seconds": round(shown, 1),
            **({"retuned": True} if retuned else {}),
            **({"versus": vs} if vs else {}),
            **({"versus_failed": {"rival": rival_name, "reason": rival_failed}} if rival_failed else {}),
        }
        # A re-tune is not a re-check: comparing it with the original would list dropped advice as "fixed".
        share_url = await asyncio.to_thread(self._save_report, report, sender, previous_id, compare and not retuned)
        record["id"] = report.get("id")
        try:
            await asyncio.to_thread(reports_store.save_memory, reports_store.owner_key(sender), record)
        except (OSError, TypeError, ValueError) as exc:
            LOGGER.warning("Chat memory not saved: %s", str(exc)[:160])
        text = render_report(data, analysis, writeup, language, shown,
                             compare=report.get("compare"), share_url=share_url, explain_score=first_report)
        L = LABELS["en" if writeup.get("model") == "rules" else _labels_key(language)]
        if retuned:
            text = protect_code(f"_{L['retuned'].format(name=L['types'][kind])}_\n\n") + text
        if vs:
            kind_name = L["types"].get(vs["site_type"], "") if vs["site_type"] else ""
            text = protect_code(render_versus(vs, host, writeup["fixes"], L, kind_name)) + "\n\n---\n\n" + text
        elif rival_failed:
            text = protect_code(L["vs_failed"].format(rival=rival_name, why=L["vs_why"][rival_failed])) + "\n\n" + text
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
        # "shop" / "это блог" names the kind of site (even right after a 👎): re-tune the advice.
        kind = site_type_reply(user_text)
        if last and kind and last.get("data"):
            last.pop("vote", None)
            # Keep the reply in the language of the report being re-tuned ("shop" alone says nothing).
            lang = language if language != "English" else last.get("language", language)
            return await self.retune(last, kind, sender, lang)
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
            vs = last.get("versus")
            if vs:
                context["competitor"] = {"site": vs["rival"], "score": vs["rival_score"], "areas": vs["rival_areas"],
                                         "vitals": vs["rival_vitals"], "findings": vs["rival_findings"],
                                         "they_do_better": vs["they_lead"], "you_do_better": vs["you_lead"]}
            system = (
                "You are Site Doctor, a friendly website QA expert for small business owners. "
                "Answer the user's question about the website check below in at most 120 words, "
                f"in {language}. Use only these real measurements; never invent numbers. "
                "If they ask how to fix something, give concrete steps. Put any HTML or code in backticks. "
                "You cannot change settings or re-run the check yourself: never say you switched or updated "
                "anything. If they say what kind of site it is, ask them to reply with one word: "
                "local, shop, app or info.\n\n"
                "CHECK RESULT:\n" + json.dumps(context, ensure_ascii=False)
            )
            try:
                result = await asyncio.to_thread(llm_text, system, user_text, 9.0, history)
            except Exception as exc:  # noqa: BLE001 - a busy model is not the website's fault
                # Without this, a model timeout reached the chat as "the website did not finish loading".
                LOGGER.warning("Question not answered by the model: %s: %s", type(exc).__name__, str(exc)[:160])
                return {"text": MODEL_DOWN[_labels_key(language)] + "\n\n" + render_details(last),
                        "model": "rules", "status": "completed"}
            return {"text": protect_code(result["text"]), "model": result["model"], "status": "completed"}
        return {"text": HELP[_labels_key(language)], "model": "rules", "status": "help"}

    async def handle(self, user_text: str, *, sender: str, history: list[dict] | None = None,
                     deadline_s: float = 15.0) -> dict:
        started = time.perf_counter()
        # ASI:One sends "@site-doctor it's a shop": drop @mentions so one-word replies (a site type,
        # 👍, "details") are recognised. An e-mail (info@shop.com) has no space before its @ and stays.
        user_text = _MENTION.sub(" ", user_text).strip() or user_text
        url = extract_url(user_text)
        urls = extract_urls(user_text) if url else []
        if len(urls) == 2:
            result = await self.compare(urls[0], urls[1], user_text, sender, deadline_s)
        elif url:
            result = await self.check(url, user_text, sender, deadline_s)
        else:
            result = await self.answer(user_text, sender, history)
        result["latency_ms"] = int((time.perf_counter() - started) * 1000)
        result["markdown"] = True
        return result


DOCTOR = SiteDoctor()
