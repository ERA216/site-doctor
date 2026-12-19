"""
Turns raw probe measurements into a health score, ranked findings and a short report.

The score and findings are deterministic (rules over real measurements), so numbers
are never invented. Gemini (or any OpenAI-compatible model from llm_client) only
rewrites the top fixes in plain words, in the user's language, and adds what it
can see in the screenshots. If the model is slow or fails, the rule-based text is used.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass
from typing import Any, Callable, TypeVar
from urllib.parse import urlparse

from llm_client import resolve_llm_config

LOGGER = logging.getLogger("site_doctor.report")
T = TypeVar("T")

# "customers" asks the owner's real question: can a phone visitor reach you or buy right now?
AREA_MAX = {"customers": 25, "speed": 28, "mobile": 20, "errors": 15, "basics": 7, "security": 5}


@dataclass
class Issue:
    area: str
    penalty: int
    title: str
    detail: str
    fix: str


def _host(url: str) -> str:
    return urlparse(url or "").netloc.removeprefix("www.") or url


def _short_url(url: str, n: int = 60) -> str:
    p = urlparse(url or "")
    tail = (p.path or "/").rsplit("/", 1)[-1] or p.path or "/"
    text = f"{p.netloc}/…/{tail}" if p.path.count("/") > 1 else f"{p.netloc}{p.path}"
    return text if len(text) <= n else text[: n - 1] + "…"


def main_content(data: dict) -> tuple[int, str]:
    """When the main content appeared, and how we know it:
    "lcp" measured largest paint; "fcp" only the first paint was seen (a lower bound);
    "blank" nothing was drawn by the time we stopped waiting (the time is a lower bound);
    "load" no paint data at all, the load time stands in."""
    d = data.get("desktop") or {}
    if d.get("lcp"):
        return int(d["lcp"]), "lcp"
    if d.get("fcp"):
        return int(d["fcp"]), "fcp"
    if "fcp" in d and d.get("loadTimeout") and d.get("wallLoadMs"):
        return int(d["wallLoadMs"]), "blank"
    return int(d.get("load") or d.get("wallLoadMs") or 0), "load"


def main_content_ms(data: dict) -> int:
    return main_content(data)[0]


# The probe runs in a data centre on a fast line. Visitors are on phones. We estimate a phone
# on ordinary 4G: 9 Mbit/s down, and the mobile network adds ~100 ms to every round trip (the
# distance to the server is already in our measurement). This is our assumption, stated in the
# report, and a lower bound: a phone's slower processor is not counted.
PHONE_MBPS = 9
MOBILE_EXTRA_RTT_MS = 100


def phone_estimate_ms(data: dict) -> int | None:
    """Estimated time to main content on a 4G phone, from what the data-centre run measured:
    measured time + downloading, at 4G speed, the files that started arriving before the main
    content + the mobile network's extra delay on each round trip (page: DNS, TCP, TLS,
    request; ~2 waves of CSS/JS/image; ~3 per further server, capped as connections overlap).
    None when the probe gave no byte data."""
    d = data.get("desktop") or {}
    lcp = main_content_ms(data)
    critical = d.get("criticalBytes")
    if not lcp or critical is None:
        return None
    origins = max(1, int(d.get("criticalOrigins") or 1))
    download_ms = critical * 8 / (PHONE_MBPS * 1000)  # bits / (bits per ms)
    round_trips = 4 + 2 + 3 * min(origins - 1, 3)
    return int(lcp + download_ms + round_trips * MOBILE_EXTRA_RTT_MS)


# Phone and price examples in the site's own country format, from the domain (or the page
# language): a shop in Germany should not be told to write +7. (country code, price example)
LOCAL = {
    "kz": ("7", "from 5 000 ₸"), "ru": ("7", "from 1 000 ₽"), "by": ("375", "from 50 BYN"),
    "uz": ("998", "from 100 000 so'm"), "kg": ("996", "from 1 000 som"), "ua": ("380", "from 500 ₴"),
    "tr": ("90", "from 500 ₺"), "de": ("49", "from 19 €"), "at": ("43", "from 19 €"), "fr": ("33", "from 19 €"),
    "es": ("34", "from 19 €"), "it": ("39", "from 19 €"), "nl": ("31", "from 19 €"), "pl": ("48", "from 49 zł"),
    "uk": ("44", "from £15"), "us": ("1", "from $19"), "ca": ("1", "from $19"), "au": ("61", "from $19"),
    "in": ("91", "from ₹499"), "ae": ("971", "from 99 AED"), "cn": ("86", "from ¥99"), "jp": ("81", "from ¥1,000"),
    "kr": ("82", "from ₩10,000"), "br": ("55", "from R$ 49"),
}
LANG_COUNTRY = {"kk": "kz"}  # a page language that names one country
REGION_ALIAS = {"gb": "uk"}  # ISO region codes that differ from the domain ending


def _country_hint(data: dict) -> str:
    """The country of a .com site, when the site says it: a region in the page language
    (``en-US``) or in the first part of the address (``/us/eng``, ``/en-gb/``)."""
    lang = ((data.get("seo") or {}).get("lang") or "").lower().replace("_", "-")
    base, _, region = lang.partition("-")
    candidates = [region[:2] if region else "", LANG_COUNTRY.get(base, "")]
    path = urlparse(data.get("finalUrl") or data.get("url") or "").path.lower()
    for part in [p for p in path.split("/") if p][:2]:
        candidates.append(part.split("-")[-1] if len(part) == 5 and part[2] == "-" else part)
    for c in candidates:
        c = REGION_ALIAS.get(c, c)
        if len(c) == 2 and c in LOCAL:
            return c
    return ""


def local_formats(data: dict) -> dict:
    """Examples for tap-to-call / WhatsApp links and a price, in the site's country format."""
    host = urlparse(data.get("finalUrl") or data.get("url") or "").hostname or ""
    country = host.rsplit(".", 1)[-1].lower() if "." in host else ""
    if country not in LOCAL:
        country = _country_hint(data)
    if country in LOCAL:
        code, price = LOCAL[country]
        return {"tel": f"tel:+{code}XXXXXXXXXX", "wa": f"https://wa.me/{code}XXXXXXXXXX", "price": price}
    return {"tel": "tel:+<country code><number>", "wa": "https://wa.me/<country code><number>", "price": ""}


def looks_commercial(biz: dict) -> bool:
    """Does the page sell or offer something (prices, buttons like Order/Book/Sign up, a phone,
    chat, a request form, a search box)? Advice about buyers only makes sense then."""
    return any(biz.get(k) for k in ("price", "tel", "phoneText", "chat", "chatWidget", "leadForms",
                                     "actions", "searchFirstScreen"))


SITE_TYPES = ("local", "shop", "app", "info")
_LD_TYPES = {
    "local": {"localbusiness", "restaurant", "cafeorcoffeeshop", "bakery", "barorpub", "foodestablishment",
              "fastfoodrestaurant", "store", "hotel", "lodgingbusiness", "dentist", "medicalclinic", "physician",
              "beautysalon", "hairsalon", "dayspa", "healthandbeautybusiness", "autorepair", "automotivebusiness",
              "professionalservice", "homeandconstructionbusiness", "legalservice", "realestateagent",
              "sportsactivitylocation", "exerciseGym".lower(), "childcare", "veterinarycare", "florist"},
    "shop": {"product", "productgroup", "offer", "aggregateoffer", "onlinestore", "onlinebusiness"},
    "app": {"softwareapplication", "webapplication", "mobileapplication", "softwaresourcecode"},
    "info": {"blog", "blogposting", "article", "newsarticle", "techarticle", "ngo", "nonprofit",
             "educationalorganization", "collegeoruniversity", "governmentorganization", "person",
             "profilepage", "researchproject", "book", "course", "event"},
}


INTERACTIVE_SHARE = 0.35


def canvas_share(data: dict) -> float:
    """How much of the first screen the largest canvas covers (0..1), on either screen: a 3D globe,
    map, game or editor. The phone pass often measures before the app has drawn its canvas."""
    return max(float(((data.get(p) or {}).get("biz") or {}).get("canvasFirstScreen") or 0)
               for p in ("desktop", "mobile"))


def site_type(data: dict, biz: dict) -> str:
    """local (café, salon, clinic: calls and visits), shop (sells online: cart and prices),
    app (software or a service: sign up, download) or info (docs, blog, non-profit, research,
    portfolio). "" when the signals are too weak: the general advice then applies.
    Customer advice depends on it: a docs site needs no tap-to-call button."""
    kinds = biz.get("kinds") or {}
    pts = dict.fromkeys(SITE_TYPES, 0)
    ld = {str(t).lower() for t in biz.get("ldTypes") or []}
    for kind, names in _LD_TYPES.items():
        if ld & names:
            pts[kind] += 3
    # One "Cart" link is often a pizzeria's online ordering; a real shop has several (or Shopify).
    if (kinds.get("cart") or 0) >= 2:
        pts["shop"] += 2 + min(kinds["cart"], 3)
    elif kinds.get("cart"):
        pts["shop"] += 1
    products = kinds.get("products") or 0  # links to single products or collections
    if products >= 30:
        pts["shop"] += 4
    elif products >= 8:
        pts["shop"] += 3
    elif products >= 3:
        pts["shop"] += 1
    pts["local"] += min(kinds.get("local") or 0, 3)
    # Dozens of sign-up / docs links outweigh one phone-number-like line (stripe.com).
    pts["app"] += min(kinds.get("app") or 0, 4) + ((kinds.get("app") or 0) >= 10)
    pts["info"] += min(kinds.get("info") or 0, 4) + ((kinds.get("info") or 0) >= 10)
    if biz.get("tel") or biz.get("phoneText"):
        pts["local"] += 2
    if biz.get("chat") and not biz.get("chatWidget"):  # WhatsApp/Telegram links: a business people message
        pts["local"] += 1
    if biz.get("price"):
        pts["shop"] += 1
        pts["local"] += 1
    # A first screen that is one big canvas is an interactive tool (@znl10825's 3D weather globe
    # got "general advice"); a café with an animated background also has prices or a phone.
    if canvas_share(data) >= INTERACTIVE_SHARE:
        sells = biz.get("tel") or biz.get("phoneText") or biz.get("price") or kinds.get("cart")
        pts["app"] += 1 if sells else 3
    # A form that asks for a web address ("paste your site link") is a web tool's input, not a
    # shop's or café's: the page is software (Site Doctor itself got "add a phone and prices").
    if biz.get("toolForms") and not (kinds.get("cart") or biz.get("tel")):
        pts["app"] += 2
    host = urlparse(data.get("finalUrl") or data.get("url") or "").hostname or ""
    if re.search(r"\.(org|edu|gov|ac\.[a-z]{2}|edu\.[a-z]{2}|gov\.[a-z]{2})$", host):
        pts["info"] += 2
    if (biz.get("ogType") or "").lower() in ("article", "blog", "profile", "book"):
        pts["info"] += 2
    best = max(SITE_TYPES, key=lambda k: (pts[k], -SITE_TYPES.index(k)))  # ties: local > shop > app > info
    return best if pts[best] >= 2 else ""


def first_screen_drawn(data: dict, biz: dict) -> bool:
    """Has the first screen drawn real content, so a missing action button there is a fact?
    Yes when the whole page was seen, when it has plenty of text, or when the page finished
    loading and we have the phone screenshot (a photo-only first screen is still a first screen)."""
    if biz.get("complete", True) or (biz.get("textLength") or 0) >= 1000:
        return True
    return bool((data.get("shots") or {}).get("mobile") and (data.get("desktop") or {}).get("load"))


def business_signals(data: dict) -> tuple[dict, bool]:
    """Contact and call-to-action signals, preferring the phone page. Returns ({}, False) when
    neither pass measured them, so missing data never costs points."""
    # A page with (almost) no text has not rendered yet (an app still loading): judging it
    # would accuse the owner of problems we simply did not see.
    rendered = lambda b: (bool(b) and not b.get("botWall")  # noqa: E731
                          and (b.get("textLength") is None or b["textLength"] >= 40))
    m = (data.get("mobile") or {}).get("biz")
    if rendered(m):
        return m, True
    d = (data.get("desktop") or {}).get("biz")
    return (d, False) if rendered(d) else ({}, False)


_SELLING = re.compile(r"\b(buy|order|book|shop|cart|basket|checkout|reserve|quote|hire)|купить|заказ|заброн|запис|корзин|сатып|тапсырыс",
                      re.IGNORECASE)

_ACTION_WORDS = {
    "local": ("“Order”, “Book” or “Call”", "Order / Book / Call us"),
    "shop": ("“Shop”, “Buy” or “Add to cart”", "Shop now / Buy"),
    "app": ("“Sign up”, “Get started” or “Download”", "Get started / Sign up / Download"),
}


def _typed_customer_issues(issues: list, stype: str, biz: dict, any_contact: bool, sure: bool,
                           drawn: bool, screen: str, fmt: dict) -> None:
    """Customer findings for a site whose type we know: only the advice that fits it."""
    tel, wa = fmt["tel"], fmt["wa"]
    one_tap = (biz.get("tel") or 0) + (biz.get("chat") or 0) > 0
    if not any_contact and sure:
        if stype == "local":
            issues.append(Issue("customers", 14, "No way to contact you from this page",
                                "No phone link, chat, email, contact form or contact page link: a visitor who is ready to buy has nowhere to go.",
                                f'Add a tap-to-call link (`<a href="{tel}">`) and a WhatsApp or Telegram link (`{wa}`).'))
        elif stype == "shop":
            issues.append(Issue("customers", 10, "No way to contact you from this page",
                                "No email, chat, contact form or contact page link: a shopper with a question about an order has nowhere to ask.",
                                f'Add a contact page or email link (`<a href="mailto:…">`) in the footer, and a chat button (`{wa}`) if you answer messages.'))
        elif stype == "app":
            issues.append(Issue("customers", 6, "No way to reach you",
                                "No email, contact form or contact/support page link: users with a question or a problem have nowhere to go.",
                                'Add a support email (`<a href="mailto:you@example.com">`) or a Contact / Support link in the footer.'))
        else:
            issues.append(Issue("customers", 3, "No contact details",
                                "There is no email, contact form or contact page link. If visitors may want to reach you (questions, feedback, work), they can't.",
                                'Add an email link (`<a href="mailto:you@example.com">`) or a link to a contact page in the footer.'))
    elif stype == "local" and not one_tap and sure:
        if biz.get("phoneText"):
            issues.append(Issue("customers", 6, "Phone number can't be tapped",
                                "Your number is written as plain text, so phone visitors have to copy it by hand; many won't.",
                                f'Wrap the number in a tap-to-call link (`<a href="{tel}">…</a>`) and add a WhatsApp link (`{wa}`).'))
        else:
            issues.append(Issue("customers", 6, "No one-tap call or chat",
                                "Phone visitors can only reach you through a form, email or another page; most will not bother.",
                                f'Add a tap-to-call link (`<a href="{tel}">`) or a WhatsApp/Telegram button (`{wa}`).'))
    elif stype == "shop" and biz.get("phoneText") and not biz.get("tel") and sure:
        issues.append(Issue("customers", 3, "Phone number can't be tapped",
                            "Your number is written as plain text, so phone visitors have to copy it by hand.",
                            f'Wrap the number in a tap-to-call link (`<a href="{tel}">…</a>`).'))
    if stype in _ACTION_WORDS and drawn and not (biz.get("actionFirstScreen") or biz.get("searchFirstScreen")
                                                 or biz.get("interactive")):
        words, buttons = _ACTION_WORDS[stype]
        seen = [s for s in (biz.get("actionSample") or []) if s]
        where = f" (found lower down: “{seen[0]}”)" if seen and biz.get("actions") else ""
        issues.append(Issue("customers", 7 if stype != "app" else 5, f"No action button on the {screen}",
                            f"Nothing like {words} is visible without scrolling{where}, so visitors don't know what to do next.",
                            f"Put one clear button ({buttons}) in the top part of the page on phones."))
    if stype in ("local", "shop") and not biz.get("price") and not biz.get("priceLinks") and sure:
        example = f" (“{fmt['price']}”)" if fmt["price"] else ""
        issues.append(Issue("customers", 4, "No prices shown",
                            "No prices on this page and no link to a menu, price list or shop: visitors who can't see your prices leave to compare elsewhere.",
                            f"Show a price or a starting price{example} for your main offers, or link to your menu or price list near the top."))


# Which customer checks fit each kind of site ("" = the type is unclear and the page sells: the
# general checks; a page of unclear type that sells nothing is only asked for a way to reach it).
CUSTOMER_CHECKS = {
    "local": ("call", "chat", "action_first_screen", "prices"),
    "shop": ("contact", "action_first_screen", "prices"),
    "app": ("contact", "action_first_screen"),
    "info": ("contact",),
    "": ("contact", "call", "chat", "action_first_screen", "prices"),
}


def analyze(data: dict, site_kind: str | None = None) -> dict:
    """Score a successful probe result. Returns score, per-area scores, issues and vitals.
    ``site_kind`` (local / shop / app / info) is the owner's own answer to "what kind of site is
    it?"; without it the type is detected from the page."""
    d = data.get("desktop") or {}
    m = data.get("mobile") or {}
    seo = data.get("seo") or {}
    links = data.get("links") or {}
    issues: list[Issue] = []

    # ---- Customers: can a phone visitor contact you or act right now? ----
    biz, biz_on_phone = business_signals(data)
    if biz:
        biz = {**biz, "interactive": canvas_share(data) >= INTERACTIVE_SHARE}
    stype = site_kind if site_kind in SITE_TYPES else (site_type(data, biz) if biz else "")
    commercial = False
    if biz:
        one_tap = (biz.get("tel") or 0) + (biz.get("chat") or 0) > 0
        any_contact = one_tap or any(biz.get(k) for k in ("mailto", "leadForms", "contactLinks", "phoneText"))
        # Contacts sit in the header/footer: on a page that had not finished loading we may not have seen them.
        sure = biz.get("complete", True)
        screen = "first phone screen" if biz_on_phone else "first screen"
        fmt = local_formats(data)
        tel, wa = fmt["tel"], fmt["wa"]
        # Type unknown: only real selling signals (prices, a phone, chat, a request form) make the
        # page a business; a lone "Contact" or "Get started" button does not.
        commercial = looks_commercial(biz) if stype else (
            any(biz.get(k) for k in ("price", "tel", "phoneText", "chat", "chatWidget", "leadForms"))
            or any(_SELLING.search(s or "") for s in biz.get("actionSample") or []))
        drawn = first_screen_drawn(data, biz)
        if stype:
            _typed_customer_issues(issues, stype, biz, any_contact, sure, drawn, screen, fmt)
        elif not any_contact and sure and not commercial:
            # A page that sells nothing (a project, a blog, a placeholder): no buyer advice.
            issues.append(Issue("customers", 3, "No contact details",
                                "There is no email, contact form or contact page link. If visitors may want to reach you (questions, feedback, work), they can't.",
                                'Add an email link (`<a href="mailto:you@example.com">`) or a link to a contact page in the footer.'))
        elif not any_contact and sure:
            issues.append(Issue("customers", 14, "No way to contact you from this page",
                                "No phone link, chat, email, contact form or contact page link: a visitor who is ready to buy has nowhere to go.",
                                f'Add a tap-to-call link (`<a href="{tel}">`) and a WhatsApp or Telegram link (`{wa}`).'))
        elif not one_tap and biz.get("phoneText") and sure:
            issues.append(Issue("customers", 6, "Phone number can't be tapped",
                                "Your number is written as plain text, so phone visitors have to copy it by hand; many won't.",
                                f'Wrap the number in a tap-to-call link (`<a href="{tel}">…</a>`) and add a WhatsApp link (`{wa}`).'))
        elif not one_tap and any_contact and sure and commercial:
            issues.append(Issue("customers", 6, "No one-tap call or chat",
                                "Phone visitors can only reach you through a form, email or another page; most will not bother.",
                                f'Add a tap-to-call link (`<a href="{tel}">`) or a WhatsApp/Telegram button (`{wa}`).'))
        # The first screen counts once it has drawn real content; a half-loaded app is not judged.
        if not stype and commercial and not (biz.get("actionFirstScreen") or biz.get("searchFirstScreen")) and drawn:
            seen = [s for s in (biz.get("actionSample") or []) if s]
            where = f" (found lower down: “{seen[0]}”)" if seen and biz.get("actions") else ""
            issues.append(Issue("customers", 7, f"No action button on the {screen}",
                                f"Nothing like “Order”, “Book” or “Call” is visible without scrolling{where}, so visitors don't know what to do next.",
                                "Put one clear button (Order / Book / Call us) in the top part of the page on phones."))
        # Prices one tap away (a Menu, Prices or Shop link) are fine: a café's home page needn't list them.
        if not stype and commercial and not biz.get("price") and not biz.get("priceLinks") and sure:
            example = f" (“{fmt['price']}”)" if fmt["price"] else ""
            issues.append(Issue("customers", 4, "No prices shown",
                                "No prices on this page and no link to a menu, price list or shop: visitors who can't see your prices leave to compare elsewhere.",
                                f"Show a price or a starting price{example} for your main offers, or link to your menu or price list near the top."))

    # ---- Speed ----
    lcp, kind = main_content(data)
    phone = phone_estimate_ms(data)
    biggest = [b for b in (d.get("biggest") or []) if b.get("kb", 0) >= 150]
    heavy_hint = ""
    if biggest:
        b = biggest[0]
        heavy_hint = f" The heaviest file is {_short_url(b['url'])} ({b['kb']} KB)."
    # Judge what visitors get: the 4G phone estimate when we have it, else the measured time.
    judged = phone or lcp
    if judged >= 2550:  # shown rounded to 0.1 s, so 2.5 s never reads as "too slow"
        # Graded, so a site near 2.5 s (where run-to-run noise lives) does not jump by 8 points.
        penalty = 4 if judged <= 3000 else 8 if judged <= 4000 else 15 if judged <= 6000 else 22
        el = d.get("lcpEl") or ""
        if d.get("lcpUrl") or el.startswith("img"):
            fix = "Compress and resize the main image (WebP/AVIF, ≤200 KB) and add fetchpriority=\"high\" to it."
        else:
            fix = "Cut render-blocking scripts and styles above the fold; defer non-critical JavaScript."
        # Say exactly what we saw: the main content, only a first paint, or a still-blank screen.
        what = {"lcp": "Main content appears", "fcp": "First content appears", "load": "Page finishes loading"}.get(kind)
        seen = {"lcp": "the main content appeared", "fcp": "the first content appeared",
                "load": "the page finished loading", "blank": "the screen was still blank"}[kind]
        if kind == "blank":
            fix = "Make the server send the page faster and cut render-blocking scripts and styles, so something shows within 2 s."
        if canvas_share(data) >= INTERACTIVE_SHARE:
            # Its biggest script is the tool itself: "defer it" is no advice for a 3D globe (@znl10825).
            core = next((_short_url(b["url"]) for b in biggest if b.get("type") == "Script"), "")
            core = f"`{core}`" if core else "the interactive part"
            fix = (f"Keep {core}: it is your app. Show a light first screen at once (title, a static preview image, "
                   "“Loading…”), load it with `async` so that screen paints first, and serve it compressed with long caching.")
        if phone:
            kb = (d.get("criticalBytes") or 0) // 1024
            title = (f"Screen stays blank for over {phone / 1000:.1f} s on a phone" if kind == "blank"
                     else f"{what} after ~{phone / 1000:.1f} s on a phone")
            when = "we stopped waiting after" if kind == "blank" else "it took"
            issues.append(Issue("speed", penalty, title,
                                f"From our data centre on a fast line {when} {lcp / 1000:.1f} s ({seen}). A phone on 4G "
                                f"({PHONE_MBPS} Mbit/s, +{MOBILE_EXTRA_RTT_MS} ms per round trip) must also download {kb} KB "
                                f"from {d.get('criticalOrigins') or 1} server{'s' if (d.get('criticalOrigins') or 1) != 1 else ''} first, so expect about {phone / 1000:.1f} s"
                                f"{' or more' if kind in ('blank', 'fcp') else ''}, longer on older phones (good is under 2.5 s)."
                                f"{heavy_hint}", fix))
        elif kind == "blank":
            issues.append(Issue("speed", penalty, f"Screen stays blank for over {lcp / 1000:.1f} s",
                                f"After {lcp / 1000:.1f} s the page had still not drawn anything (good is content within 2.5 s).{heavy_hint}", fix))
        else:
            issues.append(Issue("speed", penalty, f"{what} after {lcp / 1000:.1f} s",
                                f"Visitors wait {lcp / 1000:.1f} s before "
                                f"{ {'lcp': 'they see the main content', 'fcp': 'they see anything at all'}.get(kind, 'the page finishes loading') }"
                                f" (good is under 2.5 s).{heavy_hint}", fix))
    # Server think time (request sent -> first byte); falls back to full TTFB when unknown.
    server_ms = int(d.get("serverMs") or 0)
    ttfb = int(d.get("ttfb") or 0)
    slow_server = server_ms > 1000 if server_ms else ttfb > 1800
    if slow_server:
        wait = server_ms or ttfb
        issues.append(Issue("speed", 5, f"Slow server response ({wait / 1000:.1f} s)",
                            f"The server takes {wait / 1000:.1f} s to start answering.",
                            "Enable page caching or a CDN (e.g. Cloudflare) and check slow database queries."))
    mb = (d.get("bytes") or 0) / 1_048_576
    # Still loading when we stopped: the weight is a lower bound, said as such ("at least").
    partial = d.get("weightComplete") is False
    if mb > 2.5:
        penalty = 4 if mb <= 5 else 8
        names = ", ".join(f"{_short_url(b['url'], 40)} ({b['kb']} KB)" for b in biggest[:2])
        size = f"at least {mb:.1f} MB" if partial else f"{mb:.1f} MB"
        issues.append(Issue("speed", penalty, f"Heavy page: {size}",
                            f"Opening this page downloads {size}"
                            f"{' (it was still loading when we stopped)' if partial else ''}. On 4G that takes "
                            f"{'at least ' if partial else 'about '}{mb * 8.39 / PHONE_MBPS:.0f} s to finish loading "
                            "(the main content can show earlier) and it eats visitors' mobile data."
                            + (f" Biggest: {names}." if names else ""),
                            "Compress images, lazy-load anything below the fold and drop unused scripts."))
    if (d.get("requests") or 0) > 120:
        issues.append(Issue("speed", 3, f"{'At least ' if partial else ''}{d['requests']} network requests",
                            "Every request adds delay, especially on mobile networks.",
                            "Bundle scripts, remove unused trackers and plugins."))
    cls = float(d.get("cls") or 0)
    if cls > 0.1:
        issues.append(Issue("speed", 3, "Layout jumps while loading",
                            f"Content shifts as the page loads (CLS {cls:.2f}, good is under 0.1), so people mis-tap.",
                            "Set width and height on images and reserve space for banners and embeds."))

    # ---- Mobile ----
    if not seo.get("viewport"):
        issues.append(Issue("mobile", 15, "Not set up for phones (no viewport tag)",
                            "Phones show a zoomed-out desktop page with tiny text.",
                            'Add `<meta name="viewport" content="width=device-width, initial-scale=1">` to the head section of the page.'))
    if m.get("overflow"):
        els = ", ".join(m.get("overflowEls") or [])
        issues.append(Issue("mobile", 8, "Page is wider than a phone screen",
                            f"On a 390 px phone the page is {m.get('scrollWidth')} px wide, so it scrolls sideways." + (f" Culprits: {els}." if els else ""),
                            "Give wide elements max-width: 100% and check fixed widths in CSS."))
    if (m.get("smallTextRatio") or 0) > 0.25 and (m.get("textSampled") or 0) >= 8:
        issues.append(Issue("mobile", 4, "Text too small on phones",
                            f"{int(m['smallTextRatio'] * 100)}% of text is under 12 px on a phone.",
                            "Use at least 16 px for body text on mobile."))
    if (m.get("tinyTapTargets") or 0) > 5:
        issues.append(Issue("mobile", 3, f"{m['tinyTapTargets']} buttons/links too small to tap",
                            "Tap targets under 24 px are easy to miss with a finger.",
                            "Make buttons and links at least 44×44 px with spacing between them."))

    # ---- Errors ----
    status = data.get("status")
    if status and status >= 400:
        issues.append(Issue("errors", 20, f"Page returns HTTP {status}",
                            f"The server answers with error {status} instead of the page.",
                            "Fix the server or the URL; search engines drop pages that return errors."))
    # "Failed to load resource" console lines duplicate the failed-files list below.
    js = [
        re.sub(r"data:[^\s'\"]{16,}", "data:…", e)
        for e in (d.get("consoleErrors") or [])
        if not e.startswith("Failed to load resource")
    ]
    if js:
        issues.append(Issue("errors", min(8, 2 * len(js)), f"{len(js)} JavaScript error{'s' if len(js) != 1 else ''}",
                            f"First error: “{js[0][:120]}”. Broken scripts can silently break forms, carts and menus.",
                            "Open the browser console on the page and fix the listed errors."))
    page_urls = {(data.get("finalUrl") or "").rstrip("/"), (data.get("url") or "").rstrip("/")}
    # The page itself is reported through its HTTP status, not as a failed file.
    # An API call answered 401/403 is "sign in first" for a logged-out visitor, not a missing file
    # (@nanna5934: dallopay.com/.../account got "remove references to missing images").
    failed = [f for f in (d.get("failedRequests") or []) if f.get("url", "").rstrip("/") not in page_urls
              and not (f.get("type") in ("xhr", "fetch") and f.get("status") in (401, 403))]
    if failed:
        f0 = failed[0]
        what = f"HTTP {f0['status']}" if f0.get("status") else f0.get("error", "failed")
        issues.append(Issue("errors", min(8, 2 * len(failed)), f"{len(failed)} file{'s' if len(failed) != 1 else ''} failed to load",
                            f"For example {_short_url(f0['url'])} ({what}).",
                            "Remove or fix references to missing images, scripts and fonts."))
    broken = links.get("broken") or []
    if broken:
        b0 = broken[0]
        what = f"HTTP {b0['status']}" if b0.get("status") else b0.get("error", "unreachable")
        issues.append(Issue("errors", min(10, 3 * len(broken)), f"{len(broken)} broken link{'s' if len(broken) != 1 else ''}",
                            f"Out of {links.get('checked', 0)} links checked, {len(broken)} lead nowhere, e.g. {_short_url(b0['url'])} ({what}).",
                            "Update or remove the dead links."))

    # ---- Basics ----
    if not seo.get("title"):
        issues.append(Issue("basics", 4, "Missing page title", "The browser tab and Google show no title.",
                            "Add a `<title>` with your business name and what you offer."))
    if not seo.get("description"):
        issues.append(Issue("basics", 3, "No meta description", "Google invents the snippet under your link.",
                            'Add `<meta name="description" content="…">` with 1–2 sentences about the page.'))
    if not seo.get("h1Count"):
        issues.append(Issue("basics", 2, "No main heading (H1)", "Search engines and screen readers can't tell what the page is about.",
                            "Wrap the main headline in a single `<h1>`."))
    if not seo.get("ogImage"):
        issues.append(Issue("basics", 1, "No preview image for social shares",
                            "Links shared in Telegram/WhatsApp/Facebook show no picture.",
                            'Add `<meta property="og:image" content="https://…/preview.jpg">`.'))
    if not seo.get("lang"):
        issues.append(Issue("basics", 1, "Page language not set", "Translators and screen readers may guess wrong.",
                            'Add `lang="…"` (for example `lang="ru"`) to the html tag at the very top of the page.'))
    if (seo.get("imagesNoAlt") or 0) > 3:
        issues.append(Issue("basics", 1, f"{seo['imagesNoAlt']} images without alt text",
                            "Search engines and blind visitors can't read these images.",
                            "Add short alt descriptions to meaningful images."))

    # ---- Security ----
    if seo and not seo.get("https"):
        issues.append(Issue("security", 8, "No HTTPS",
                            "Browsers mark the site “Not secure”, which scares visitors away from forms and checkout.",
                            "Turn on a free SSL certificate (Let's Encrypt or your host's panel) and redirect http→https."))

    areas = {}
    for area, top in AREA_MAX.items():
        lost = sum(i.penalty for i in issues if i.area == area)
        areas[area] = max(0, top - lost)
    score = sum(areas.values())
    issues.sort(key=lambda i: i.penalty, reverse=True)

    vitals = {
        "main_content_s": round(lcp / 1000, 1) if lcp else None,
        "main_content_phone_s": round(phone / 1000, 1) if phone else None,
        # "blank" and "fcp" times are lower bounds: the report shows them as "≥".
        "main_content_kind": kind if lcp else None,
        "weight_mb": round(mb, 1),
        # A light page is shown in KB: "0 MB" read as a broken measurement (@shushike).
        "weight_kb": round((d.get("bytes") or 0) / 1024),
        "requests": d.get("requests") or 0,
        "weight_complete": not partial,  # False: weight and requests are lower bounds ("≥")
        "mobile_fits": not m.get("overflow") if m and not m.get("skipped") else None,
        "js_errors": len(js),
        "failed_files": len(failed),
        "broken_links": len(broken),
        "links_checked": links.get("checked") or 0,
        "https": bool(seo.get("https")),
        # True = found, False = checked and missing, None = not found but the page was not seen whole.
        "customers": {
            "site_type": stype, "site_type_auto": site_kind not in SITE_TYPES, "checks": list(CUSTOMER_CHECKS[stype] if stype or commercial else ("contact",)),
            "contact": bool(any_contact) or (None if not biz.get("complete", True) else False),
            "call": bool(biz.get("tel")) or (None if not biz.get("complete", True) else False),
            "chat": bool(biz.get("chat")) or (None if not biz.get("complete", True) else False),
            "action_first_screen": bool(biz.get("actionFirstScreen") or biz.get("searchFirstScreen")) or (
                False if first_screen_drawn(data, biz) else None),
            "prices": bool(biz.get("price") or biz.get("priceLinks")) or (None if not biz.get("complete", True) else False),
        } if biz else None,
    }
    return {"score": score, "areas": areas, "issues": [asdict(i) for i in issues], "vitals": vitals}


_CHALLENGE_TITLE = re.compile(
    r"just a moment|attention required|checking your browser|access denied|ddos-guard|captcha|"
    r"are you a robot|verify you are human|security check|почти готово|проверка браузера|доступ запрещ|"
    r"подтвердите, что вы не робот",
    re.IGNORECASE,
)
# Statuses a bot wall answers with. 401 (a password) and 503 (an outage) are real answers that
# visitors get too: a wall that uses them is caught by its title or text above, not by the status.
_CHALLENGE_STATUS = {403, 429, 498}


def blocked_by_bot_protection(data: dict) -> bool:
    """True when the site answered our browser with an anti-bot challenge instead of the page."""
    seo = data.get("seo") or {}
    title = seo.get("title") or ""
    if _CHALLENGE_TITLE.search(title):
        return True
    # A wall that answers HTTP 200: the page text itself says "not a bot" / "forbidden".
    walls = [(data.get(k) or {}).get("biz") or {} for k in ("desktop", "mobile")]
    if any(w.get("botWall") for w in walls) and not any(
            w.get("textLength", 0) >= 1500 and not w.get("botWall") for w in walls):
        return True
    status = data.get("status") or 0
    # AWS WAF (amazon.com) answers a browser it doubts with HTTP 202 and an untitled script page.
    if status == 202 and not title.strip() and (seo.get("textLength") or 0) < 3000:
        return True
    return status in _CHALLENGE_STATUS and (seo.get("textLength") or 0) < 3000


def server_problem(data: dict) -> str:
    """The page opened, but the server answered with an error page instead of the site:
    "down" (HTTP 5xx) or "auth" (HTTP 401, a password). "" when the page is the real site."""
    status = data.get("status") or 0
    if status >= 500:
        return "down"
    if status == 401:
        return "auth"
    return ""


def unreachable_reason(data: dict) -> str:
    err = (data.get("error") or "") + " " + ((data.get("desktop") or {}).get("navError") or "")
    if "ERR_NAME_NOT_RESOLVED" in err:
        return "dns"
    if "ERR_CERT" in err or "SSL" in err:
        return "ssl"
    if "ERR_CONNECTION_REFUSED" in err or "ERR_CONNECTION_RESET" in err or "ERR_CONNECTION_CLOSED" in err:
        return "refused"
    if "Timeout" in err or "ERR_TIMED_OUT" in err:
        return "timeout"
    return "other"


def band(score: int) -> tuple[str, str]:
    if score >= 90:
        return "🟢", "healthy"
    if score >= 70:
        return "🟡", "needs work"
    if score >= 50:
        return "🟠", "struggling"
    return "🔴", "critical"


def top_findings(issues: list[dict]) -> list[dict]:
    """The 3 findings the report leads with, chosen by rules so the same site gets the same
    top 3 every time: the biggest penalties, but a real customer problem (a lost call or order)
    always makes the list, ahead of technical noise."""
    top = issues[:3]
    if len(issues) > 3 and not any(i["area"] == "customers" for i in top):
        lost = next((i for i in issues[3:] if i["area"] == "customers" and i["penalty"] >= 6), None)
        if lost:
            top = top[:2] + [lost]
    return top


def fallback_writeup(analysis: dict) -> dict:
    issues = analysis["issues"]
    _, word = band(analysis["score"])
    if not issues:
        verdict = "No serious problems found — fast, mobile-friendly and error-free."
    else:
        verdict = f"Verdict: {word}. The biggest problem: {issues[0]['title'][0].lower()}{issues[0]['title'][1:]}."
    fixes = [{"title": i["title"], "why": i["detail"], "how": i["fix"]} for i in top_findings(issues)]
    return {"verdict": verdict, "fixes": fixes, "visual": "", "model": "rules"}


SYSTEM_PROMPT = """You are Site Doctor, a friendly website QA expert who explains problems to small business owners in plain words.
You get REAL measurements of a website (taken in real Chrome) plus desktop and mobile screenshots.
Return ONLY a JSON object:
{"verdict": "<one plain sentence, max 25 words>",
 "fixes": [{"title": "<max 8 words>", "why": "<max 22 words: the business impact>", "how": "<max 25 words: concrete action>"}],
 "visual": "<max 25 words about what the screenshots show (layout/design/mobile problems), or empty string>"}
Rules:
- The verdict must match "score_band" (healthy 90+, needs work 70-89, struggling 50-69, critical below 50): below 90
  never call the site great, excellent or healthy; you may praise one thing that is measurably good (never speed
  when a speed finding is in "top_findings"), then name the biggest problem.
- Exactly 3 fixes. Write one fix for each item of "top_findings", in the SAME ORDER: never reorder, merge or
  replace them (the order is the owner's priority list and must not change between checks). Each title names
  the same problem as its finding, written in "reply_language" (translate it, never copy English). If "top_findings" has
  fewer than 3 items, write fewer fixes (none for none): never add fixes of your own, they were false ("add a favicon"
  to a page that has one). Problems you see only in the screenshots go in "visual".
- Findings in the "customers" area (no way to contact, no one-tap call or chat, no action button, no prices) cost the
  owner sales directly: say so plainly. "No contact details" is a mild one: the page sells nothing, so never talk
  about buyers or sales for it.
- "site_type" says what kind of site it is: local (café, salon, clinic), shop (sells online), app (software or an
  online service), info (docs, blog, non-profit, research, portfolio) or unknown. Never suggest tap-to-call, WhatsApp,
  prices or ordering for app or info sites unless a finding asks for it; talk about users or readers there, not buyers.
- "interactive_tool" true means the first screen is the tool itself (a 3D globe, map, game or editor) and its biggest
  script is its core: never suggest removing, replacing or deferring that library. Suggest showing a light first
  screen while it loads, compressing and caching it, and lighter textures or data.
- Copy phone numbers, links and prices from the findings exactly: never change the country code or the currency.
- "main_content_phone_s" is an ESTIMATE for a 4G phone; "main_content_s" was measured from a data centre on a fast
  line. Never call the estimate measured: say "about … on a phone" / "примерно … на телефоне".
  Main content within 2.5 s is GOOD (Google's threshold): then never call the site or its loading slow or long.
  A heavy page is still worth fixing, but say it wastes visitors' mobile data and slows the full load.
- Put every HTML tag, attribute, CSS rule or code snippet in backticks, e.g. `<meta name="description">`:
  chat apps delete bare HTML tags, which would mangle the fix. Never write the html, head or body tags with angle
  brackets (say "the html tag"): the chat then breaks the whole message.
- Never invent numbers. Only use numbers that appear in the measurements.
- Never suggest adding what "vitals.customers" says was found (true): a contact path, a call or chat link, an
  action button, prices.
- Call a banner a cookie or consent banner only if its text says cookies, consent or privacy; otherwise just
  "a banner" (a hackathon statistics banner was called a cookie banner).
- With no findings at all, the verdict says plainly that the site passed every check and names what is good
  (fast, fits a phone, no errors, a clear next step), with no "but".
- Write in the language given in "reply_language". Keep technical terms simple."""


def _compact_facts(data: dict, analysis: dict) -> dict:
    d = data.get("desktop") or {}
    top = top_findings(analysis["issues"])
    return {
        "site": data.get("finalUrl") or data.get("url"),
        "score": analysis["score"],
        "score_band": band(analysis["score"])[1],
        "site_type": ((analysis.get("vitals") or {}).get("customers") or {}).get("site_type") or "unknown",
        "interactive_tool": canvas_share(data) >= INTERACTIVE_SHARE,
        "area_scores": analysis["areas"],
        "vitals": analysis["vitals"],
        "top_findings": [
            {"area": i["area"], "title": i["title"], "detail": i["detail"], "suggested_fix": i["fix"]} for i in top
        ],
        "other_findings": [i["title"] for i in analysis["issues"] if i not in top][:5],
        "page_title": (data.get("seo") or {}).get("title", ""),
        "biggest_files": d.get("biggest") or [],
    }


# ---------------------------------------------------------------- model calls

def candidate_models() -> list[str]:
    """Configured model first, then fallbacks (free Gemini models are often busy: HTTP 503)."""
    cfg = resolve_llm_config()
    if not cfg["api_key"] or not cfg["model_id"]:
        return []
    models = [cfg["model_id"]]
    if cfg["provider"] == "gemini":
        raw = os.getenv("GEMINI_FALLBACK_MODELS", "gemini-3.5-flash-lite,gemini-3.1-flash-lite")
        models += [m.strip() for m in raw.split(",") if m.strip()]
    return list(dict.fromkeys(models))


def _post_chat(body: dict, timeout: float) -> dict:
    cfg = resolve_llm_config()
    req = urllib.request.Request(
        f"{cfg['base_url']}/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {cfg['api_key']}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=max(0.5, timeout)) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"LLM HTTP {exc.code}: {exc.read()[:160]!r}") from exc


def hedged(call: Callable[[str, float], T], timeout: float, parallel: int = 2) -> T:
    """Run ``call(model, seconds_left)`` on the first ``parallel`` models at once and return
    the first success. A model that fails fast (busy/rate-limited) hands over to the next one."""
    queue = candidate_models()
    if not queue:
        raise RuntimeError("no LLM configured")
    deadline = time.monotonic() + timeout
    pool = ThreadPoolExecutor(max_workers=len(queue), thread_name_prefix="llm")
    pending: dict[Future, str] = {}
    last_exc: Exception | None = None

    def submit() -> None:
        model = queue.pop(0)
        pending[pool.submit(call, model, deadline - time.monotonic())] = model

    try:
        while queue and len(pending) < parallel:
            submit()
        while pending:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            done, _ = wait(pending, timeout=left, return_when=FIRST_COMPLETED)
            for fut in done:
                model = pending.pop(fut)
                try:
                    return fut.result()
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
                    LOGGER.info("Model %s failed: %s", model, str(exc)[:120])
                    if queue and deadline - time.monotonic() > 1.0:
                        submit()
        raise last_exc or TimeoutError(f"no model answered within {timeout:.1f}s")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def llm_writeup(data: dict, analysis: dict, reply_language: str, timeout: float, model: str,
                rejected: list | None = None) -> dict:
    """Ask one model for the friendly write-up. Raises on any failure."""
    content: list[dict[str, Any]] = [{
        "type": "text",
        "text": json.dumps({"reply_language": reply_language, "measurements": _compact_facts(data, analysis)}, ensure_ascii=False),
    }]
    for kind in ("mobile", "desktop"):
        b64 = data.get(f"{kind}Jpeg")
        if b64:
            content.append({"type": "text", "text": f"{kind} screenshot:"})
            content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
    body = {
        "model": model,
        "messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": content}],
        "response_format": {"type": "json_object"},
        "temperature": 0.3,
        "max_tokens": 700,
    }
    started = time.perf_counter()
    raw = _post_chat(body, timeout)
    text = ((raw.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    text = text.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    parsed = json.loads(text)
    fixes = [f for f in (parsed.get("fixes") or []) if isinstance(f, dict) and f.get("title")][:3]
    if not parsed.get("verdict") or (not fixes and analysis["issues"]):
        raise RuntimeError("LLM returned an incomplete write-up")
    result = {
        "verdict": str(parsed["verdict"]).strip(),
        "fixes": [{k: str(f.get(k, "")).strip() for k in ("title", "why", "how")} for f in fixes],
        "visual": str(parsed.get("visual") or "").strip(),
        "model": model,
        "llm_ms": int((time.perf_counter() - started) * 1000),
    }
    if verdict_contradicts(result["verdict"], analysis):
        if rejected is not None:
            rejected.append(result)  # kept, minus the false praise, in case no other model answers
        raise RuntimeError("LLM verdict contradicts the findings")  # another model's answer is used
    return result


_PRAISE_SPEED = re.compile(r"\b(fast|quick|quickly|speedy|rapid)|быстр|жылдам", re.IGNORECASE)
_PRAISE_SITE = re.compile(r"\b(great|excellent|healthy|perfect)\b|отличн|прекрасн|здоров|тамаша", re.IGNORECASE)


def verdict_contradicts(verdict: str, analysis: dict) -> bool:
    """A verdict that praises what the measurements fault ("loads quickly" on a slow site,
    "great" at 63/100) would undo the report: such a write-up is not used."""
    top = top_findings(analysis["issues"])
    if any(i["area"] == "speed" for i in top) and _PRAISE_SPEED.search(verdict.split(",")[0]):
        return True
    return analysis["score"] < 90 and bool(_PRAISE_SITE.search(verdict))


_BUT = re.compile(r",?\s+(?:but|however|yet|но|однако|бірақ|алайда)\s+", re.IGNORECASE)


def drop_false_praise(verdict: str) -> str:
    """'Your site loads quickly, but X' -> 'X'; '' when there is no such split."""
    parts = _BUT.split(verdict, maxsplit=1)
    if len(parts) < 2 or len(parts[1]) < 20:
        return ""
    rest = parts[1].strip()
    return rest[0].upper() + rest[1:]


IMPACT_LEVELS = ((8, "high"), (4, "medium"), (0, "low"))


def impact(points: int) -> str:
    return next(level for floor, level in IMPACT_LEVELS if points >= floor)


def attach_points(writeup: dict, analysis: dict) -> dict:
    """Give each fix the points its finding costs (fix N is written for top finding N), so the
    owner sees which one matters most (@alexchengfgg, @royxzyz8393). Extra fixes the model adds
    for a site with fewer than 3 findings cost no points and get none."""
    top = top_findings(analysis["issues"])
    # One fix per finding: ideas the model adds on its own were false on healthy sites (a 100/100 page
    # was told to add the favicon, language and description it had).
    writeup["fixes"] = (writeup.get("fixes") or [])[:len(top)]
    for fix, finding in zip(writeup["fixes"], top):
        fix["points"] = finding["penalty"]
        fix["area"] = finding["area"]
        fix["impact"] = impact(finding["penalty"])
    return writeup


# A site with no findings: models wrote "fast, but there are no major issues" whatever the prompt said.
PASSED = {
    "Russian": "Сайт прошёл все наши проверки: быстрый, удобен на телефоне и без ошибок.",
    "Kazakh": "Сайт біздің барлық тексеруден өтті: жылдам, телефонға ыңғайлы және қатесіз.",
}
PASSED_EN = "Passed every check: fast, fits a phone and has no errors."


def write_report(data: dict, analysis: dict, reply_language: str, timeout: float) -> dict:
    writeup = attach_points(_write_report(data, analysis, reply_language, timeout), analysis)
    if not analysis["issues"]:
        writeup["verdict"] = PASSED.get(reply_language, PASSED_EN)
    return writeup


# ---------------------------------------------------------------- your site against a competitor's

# Facts compared side by side, in the order they are shown. Smaller numbers win for the measures;
# "found" wins for the customer checks. Close numbers count as level: both sites are measured once,
# seconds apart, and a few tenths of a second or MB are within the noise of one visit.
VERSUS_MEASURES = (
    # key, relative margin, absolute margin
    ("speed_s", 0.15, 0.3),
    ("weight_mb", 0.2, 0.3),
    ("js_errors", 0.0, 0.0),
    ("broken_links", 0.0, 0.0),
)
VERSUS_CHECKS = ("call", "chat", "action_first_screen", "prices", "contact")


def weight_text(mb: float | None, kb: int | None = None) -> str:
    """Page weight for people: "1.4 MB", or "12 KB" for a light page (never "0 MB")."""
    if mb is None:
        return "—"
    if mb < 0.1:
        return f"{max(1, kb)} KB" if kb is not None else "< 0.1 MB"  # reports saved before weight_kb
    return f"{mb} MB"


def _lower_wins(mine: float | None, theirs: float | None, rel: float, floor: float) -> str:
    if mine is None or theirs is None or abs(mine - theirs) <= max(floor, rel * max(mine, theirs)):
        return "same"
    return "mine" if mine < theirs else "theirs"


def _found_wins(mine: bool | None, theirs: bool | None) -> str:
    if mine is None or theirs is None or mine == theirs:
        return "same"  # None: not seen whole, so not counted against either site
    return "mine" if mine else "theirs"


def versus(mine: dict, theirs: dict, rival: str) -> dict:
    """Your site against a competitor's, both measured in the same way seconds apart and
    scored by the same rules (the same kind of site). Plain facts, no model: what they do better,
    what you do better. `mine` and `theirs` are analyze() results."""
    vm, vt = mine["vitals"], theirs["vitals"]
    # Phone estimates when both have one, else the measured desktop time: never one of each.
    phone = vm.get("main_content_phone_s") is not None and vt.get("main_content_phone_s") is not None
    speed_key = "main_content_phone_s" if phone else "main_content_s"
    values = {
        "speed_s": (vm.get(speed_key), vt.get(speed_key)),
        "weight_mb": (vm.get("weight_mb"), vt.get("weight_mb")),
        "js_errors": (vm.get("js_errors"), vt.get("js_errors")),
        "broken_links": (vm.get("broken_links"), vt.get("broken_links"))
        if vm.get("links_checked") and vt.get("links_checked") else (None, None),
    }
    rows = []
    for key, rel, floor in VERSUS_MEASURES:
        a, b = values[key]
        rows.append({"key": key, "mine": a, "theirs": b, "better": _lower_wins(a, b, rel, floor)})
        if key == "weight_mb":  # shown in KB for a light page
            rows[-1].update(mine_kb=vm.get("weight_kb"), theirs_kb=vt.get("weight_kb"))
    rows.append({"key": "mobile_fits", "mine": vm.get("mobile_fits"), "theirs": vt.get("mobile_fits"),
                 "better": _found_wins(vm.get("mobile_fits"), vt.get("mobile_fits"))})
    cm, ct = vm.get("customers") or {}, vt.get("customers") or {}
    # Only the customer checks that fit your kind of site (a docs site is not asked for prices).
    for key in VERSUS_CHECKS:
        if cm and ct and key in (cm.get("checks") or ()):
            rows.append({"key": key, "mine": cm.get(key), "theirs": ct.get(key),
                         "better": _found_wins(cm.get(key), ct.get(key))})
    return {
        "rival": rival,
        "score": mine["score"],
        "rival_score": theirs["score"],
        "areas": mine["areas"],
        "rival_areas": theirs["areas"],
        "speed_estimate": phone,
        "rows": rows,
        "they_lead": [r["key"] for r in rows if r["better"] == "theirs"],
        "you_lead": [r["key"] for r in rows if r["better"] == "mine"],
        # For questions in chat ("why are they faster?"): their real numbers, never invented ones.
        "rival_vitals": vt,
        "rival_findings": [{"area": i["area"], "title": i["title"], "penalty": i["penalty"]}
                           for i in theirs["issues"][:8]],
    }


def _write_report(data: dict, analysis: dict, reply_language: str, timeout: float) -> dict:
    rejected: list[dict] = []
    if timeout >= 1.0:
        try:
            return hedged(
                lambda model, left: llm_writeup(data, analysis, reply_language, left, model, rejected),
                timeout, parallel=3,
            )
        except Exception as exc:  # noqa: BLE001 - any model failure falls back to rules
            for w in rejected:
                verdict = drop_false_praise(w["verdict"])
                if verdict and not verdict_contradicts(verdict, analysis):
                    return {**w, "verdict": verdict}
            LOGGER.warning("LLM write-up failed, using rules: %s: %s", type(exc).__name__, str(exc)[:200])
    return fallback_writeup(analysis)


_CYRILLIC = re.compile(r"[а-яёәғқңөұүһі]", re.IGNORECASE)

TRANSLATE_PROMPT = (
    "You translate findings of a website check for a small business owner. You get a JSON object "
    '{"language": ..., "items": [{"title", "detail", "fix"}, ...]}. Return ONLY a JSON object '
    '{"items": [...]} with the same number of items in the same order, every text translated into the '
    "given language: natural and grammatical, nouns agreeing with the numbers before them. Keep numbers, "
    "units, file names, URLs and anything inside backticks unchanged."
)


def translate_findings(issues: list[dict], language: str, timeout: float) -> dict:
    """Findings (title/detail/fix) translated by a model, checked item by item. The caller builds
    the markdown itself: asked to translate a whole markdown block, models dropped line breaks,
    ran out of tokens or returned the English text unchanged."""
    items = [{k: str(i.get(k) or "") for k in ("title", "detail", "fix")} for i in issues]

    def call(model: str, left: float) -> dict:
        body = {
            "model": model,
            "messages": [{"role": "system", "content": TRANSLATE_PROMPT},
                         {"role": "user", "content": json.dumps({"language": language, "items": items}, ensure_ascii=False)}],
            "response_format": {"type": "json_object"},
            "temperature": 0.2,
            "max_tokens": 2500,
        }
        raw = _post_chat(body, left)
        text = ((raw.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        text = text.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        out = json.loads(text).get("items") or []
        if len(out) != len(items) or not all(isinstance(o, dict) and str(o.get("title") or "").strip() for o in out):
            raise RuntimeError("translation does not match the findings")
        result = [{k: str(o.get(k) or "").strip() or src[k] for k in ("title", "detail", "fix")}
                  for o, src in zip(out, items)]
        if language in ("Russian", "Kazakh") and not all(_CYRILLIC.search(r["title"]) for r in result):
            raise RuntimeError("translation came back untranslated")
        return {"items": result, "model": model}

    return hedged(call, timeout)


def llm_text(system: str, user_text: str, timeout: float, history: list[dict] | None = None) -> dict:
    """Plain chat answer with the same model fallbacks. Raises if no model answers in time."""

    def call(model: str, left: float) -> dict:
        messages = [{"role": "system", "content": system}, *(history or []), {"role": "user", "content": user_text}]
        raw = _post_chat({"model": model, "messages": messages, "temperature": 0.3, "max_tokens": 900}, left)
        text = (((raw.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
        if not text:
            raise RuntimeError("empty answer")
        return {"text": text, "model": model}

    return hedged(call, timeout)

