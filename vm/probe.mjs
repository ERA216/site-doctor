// Site Doctor probe: runs INSIDE the Luxor Sandbox VM.
// Opens a URL in the VM's real Chrome (desktop + mobile, in parallel), measures speed,
// weight, errors, mobile layout, SEO basics and broken links, saves screenshots for the
// public screenshot server and prints one JSON line prefixed with __SD_JSON__.
//
// Usage: node probe.mjs <url> <runId> [budgetMs]
//
// Environment (optional, for running outside the Luxor VM):
//   SD_WWW     directory for run folders (default /home/tenki/www/r)
//   SD_CHROME  path to a Chrome binary to launch instead of attaching to the
//              always-on Chrome service over CDP on 127.0.0.1:9222;
//              "bundled" launches Playwright's own Chromium (Docker image)
//   SD_SEQUENTIAL=1  run the desktop and phone passes one after another
//              (lower peak memory on small hosts)
import os from "os";
import dns from "node:dns";
import http from "node:http";
import https from "node:https";
import net from "node:net";
import { chromium } from "playwright-core";
import { mkdirSync, readFileSync, readdirSync, rmSync, statSync, writeFileSync } from "node:fs";

const [, , target, runId, budgetArg] = process.argv;
const BUDGET = Math.max(4000, Math.min(20000, Number(budgetArg) || 7000));
const T0 = Date.now();
const elapsed = () => Date.now() - T0;
const remaining = () => BUDGET - elapsed();
const WWW = (process.env.SD_WWW || "/home/tenki/www/r").replace(/\\/g, "/");
const LAUNCH = process.env.SD_CHROME || "";
const SEQUENTIAL = process.env.SD_SEQUENTIAL === "1";
const LAUNCH_ARGS = ["--hide-scrollbars", "--mute-audio", "--disable-dev-shm-usage", "--disable-gpu"];
// In sequential mode the desktop pass may use a bit under half the budget, leaving time for the phone pass.
const DESKTOP_LOAD_CAP = SEQUENTIAL ? Math.round(BUDGET * 0.45) : 6500;
let desktopDone = false;
let finishDesktop = null;  // set by the sequential desktop pass: final byte count, then close

const out = { url: target, runId, ok: false, unreachable: false, desktop: {}, mobile: {}, links: {}, seo: {}, timing: {} };
// When each step ended (ms since start): shows where the time budget went.
const mark = (name) => { out.timing[name] = elapsed(); };
// How long Node took to start and load Playwright before the budget clock began (the caller
// waits for the whole run, so a slow start eats into its margin).
if (Number(process.env.SD_SPAWN_MS)) out.timing.startup = T0 - Number(process.env.SD_SPAWN_MS);
let printed = false;
function emit() {
  if (printed) return;
  printed = true;
  out.elapsedMs = elapsed();
  process.stdout.write("__SD_JSON__" + JSON.stringify(out) + "\n");
}
// Exit only once the result line has left: stdout to a pipe is asynchronous on Linux, and an
// immediate process.exit() cut the line (with both screenshots, ~0.5 MB) short.
function exitAfterFlush() {
  setTimeout(() => process.exit(0), 3000).unref();
  process.stdout.write("", () => process.exit(0));
}
// Hard stop: always answer, even if Chrome hangs.
setTimeout(() => {
  out.error = out.error || "probe budget exceeded";
  // The desktop measurements are already in: report them instead of "unreachable".
  if (desktopDone && !out.unreachable) out.ok = true;
  for (const shot of ["desktop", "mobile"]) {
    try { out[shot + "Jpeg"] = out[shot + "Jpeg"] || readFileSync(`${WWW}/${runId}/${shot}.jpg`).toString("base64"); } catch { /* none */ }
  }
  emit();
  exitAfterFlush();
}, BUDGET + 1000).unref();

if (!/^[a-f0-9]{8,32}$/.test(runId || "") || !/^https?:\/\//i.test(target || "")) {
  out.error = "bad arguments";
  emit();
  exitAfterFlush();
}
const dir = `${WWW}/${runId}`;
mkdirSync(dir, { recursive: true });

function cleanupOldRuns() {
  try {
    const cutoff = Date.now() - 30 * 24 * 3600 * 1000;  // as long as saved reports (reports_store.KEEP_DAYS)
    for (const name of readdirSync(WWW)) {
      if (name === "index.html") continue;
      const p = `${WWW}/${name}`;
      if (statSync(p).mtimeMs < cutoff) rmSync(p, { recursive: true, force: true });
    }
  } catch { /* best effort */ }
}

const short = (s, n = 160) => String(s ?? "").replace(/\s+/g, " ").trim().slice(0, n);
const sleep = (ms) => new Promise((r) => setTimeout(r, Math.max(0, ms)));

// ---------- Private-network guard ----------
// The page we open is public (checked before the probe starts), but it can redirect, embed or
// link to the server's own network (127.0.0.1, 10.x, the host's internal names). Every
// connection Chrome makes goes through a small proxy in this process, and every link check
// uses the same lookup: both connect only to public addresses, to the address they checked
// (so a name cannot switch to a private address between the check and the connection).
function v4Private(ip) {
  const p = ip.split(".").map(Number);
  if (p.length !== 4 || p.some((n) => !Number.isInteger(n) || n < 0 || n > 255)) return true;
  const [a, b, c] = p;
  return a === 0 || a === 10 || a === 127 || a >= 224
    || (a === 100 && b >= 64 && b <= 127) || (a === 169 && b === 254) || (a === 172 && b >= 16 && b <= 31)
    || (a === 192 && b === 168) || (a === 192 && b === 0 && (c === 0 || c === 2))
    || (a === 198 && (b === 18 || b === 19)) || (a === 198 && b === 51 && c === 100) || (a === 203 && b === 0 && c === 113);
}
function privateIp(raw) {
  let ip = String(raw || "").replace(/^\[|\]$/g, "").split("%")[0].toLowerCase();
  if (net.isIPv4(ip)) return v4Private(ip);
  if (!net.isIPv6(ip)) return true;
  ip = new URL(`http://[${ip}]/`).hostname.slice(1, -1);  // canonical form (::1, ::ffff:7f00:1)
  const embedded = ip.match(/^(?:::ffff:|64:ff9b::)(?:(\d+\.\d+\.\d+\.\d+)|([0-9a-f]{1,4}):([0-9a-f]{1,4}))$/);
  if (embedded) {
    if (embedded[1]) return v4Private(embedded[1]);
    const hi = parseInt(embedded[2], 16), lo = parseInt(embedded[3], 16);
    return v4Private(`${hi >> 8}.${hi & 255}.${lo >> 8}.${lo & 255}`);
  }
  return ip.startsWith("::") || /^(f[cd]|fe[89ab]|ff)/.test(ip) || ip.startsWith("2001:db8:");
}
const blockedHosts = new Set();
function blockedError(host) {
  if (blockedHosts.size < 5) blockedHosts.add(short(host, 80));
  out.blockedPrivate = [...blockedHosts];
  return Object.assign(new Error(`private address blocked: ${host}`), { code: "EBLOCKED" });
}
const bareHost = (h) => String(h || "").replace(/^\[|\]$/g, "");
// dns.lookup that refuses a name if any of its addresses is private.
function safeLookup(host, opts, cb) {
  if (typeof opts === "function") { cb = opts; opts = {}; }
  opts = typeof opts === "number" ? { family: opts } : (opts || {});
  dns.lookup(host, { all: true }, (err, addrs) => {
    if (err) return cb(err);
    if (!addrs.length || addrs.some((a) => privateIp(a.address))) return cb(blockedError(host));
    if (opts.all) return cb(null, addrs);
    const a = (opts.family ? addrs.find((x) => x.family === opts.family) : null) || addrs[0];
    cb(null, a.address, a.family);
  });
}
// An IP written in the address skips the lookup: check it directly.
const literalBlocked = (host) => net.isIP(bareHost(host)) !== 0 && privateIp(host);

function startGuardProxy() {
  const server = http.createServer((req, res) => {
    // Plain http:// requests arrive with the full address.
    let u;
    try { u = new URL(req.url); } catch { res.writeHead(400); res.end(); return; }
    if (u.protocol !== "http:" || literalBlocked(u.hostname)) {
      if (u.protocol === "http:") blockedError(u.hostname);
      req.socket.destroy();
      return;
    }
    const headers = { ...req.headers };
    delete headers["proxy-connection"];
    delete headers["proxy-authorization"];
    const up = http.request({
      host: bareHost(u.hostname), port: Number(u.port) || 80, path: u.pathname + u.search,
      method: req.method, headers, lookup: safeLookup, agent: false,
    }, (r) => {
      res.writeHead(r.statusCode || 502, r.rawHeaders);
      r.pipe(res);
    });
    up.on("error", () => { if (res.headersSent) res.destroy(); else req.socket.destroy(); });
    req.on("error", () => up.destroy());
    req.pipe(up);
  });
  // https:// (and WebSockets): a tunnel to host:port.
  server.on("connect", (req, sock, head) => {
    const m = String(req.url).match(/^\[([^\]]+)\]:(\d+)$/) || String(req.url).match(/^([^:]+):(\d+)$/);
    sock.on("error", () => {});
    if (!m) { sock.end("HTTP/1.1 400 Bad Request\r\n\r\n"); return; }
    if (literalBlocked(m[1])) { blockedError(m[1]); sock.destroy(); return; }
    const up = net.connect({ host: m[1], port: Number(m[2]), lookup: safeLookup });
    let open = false;
    up.once("connect", () => {
      open = true;
      sock.write("HTTP/1.1 200 Connection Established\r\n\r\n");
      if (head?.length) up.write(head);
      up.pipe(sock);
      sock.pipe(up);
    });
    up.on("error", () => { if (open) sock.destroy(); else sock.end("HTTP/1.1 502 Bad Gateway\r\n\r\n"); });
    sock.on("close", () => up.destroy());
  });
  server.on("clientError", (e, sock) => sock.destroy());
  return new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => { server.unref(); resolve(server.address().port); });
  });
}

// One request (HEAD or GET) through the guarded lookup; the body is never read.
function requestOnce(url, method, ua, signal) {
  return new Promise((resolve, reject) => {
    const u = new URL(url);
    if (literalBlocked(u.hostname)) { reject(blockedError(u.hostname)); return; }
    const mod = u.protocol === "https:" ? https : http;
    const req = mod.request(u, { method, headers: { "user-agent": ua, accept: "*/*" }, lookup: safeLookup, signal }, (res) => {
      resolve({ status: res.statusCode || 0, location: res.headers.location || "" });
      res.destroy();
    });
    req.on("error", reject);
    req.end();
  });
}

async function checkLink(url, ua) {
  const signal = AbortSignal.timeout(3500);
  try {
    let cur = url, r = null;
    for (let hop = 0; hop < 6; hop++) {
      r = await requestOnce(cur, "HEAD", ua, signal);
      if (r.status >= 400) r = await requestOnce(cur, "GET", ua, signal);  // many servers mishandle HEAD: confirm with a real GET
      if (r.status < 300 || r.status >= 400 || !r.location) break;
      const next = new URL(r.location, cur).href;  // every redirect hop goes through the same check
      if (!/^https?:/i.test(next)) break;
      cur = next;
    }
    return { url, status: r.status };
  } catch (e) {
    const code = /AbortError|TimeoutError/.test(e?.name || "") ? "timeout" : (e?.code || e?.cause?.code || e?.name || "error");
    return { url, status: 0, error: code };
  }
}

const INIT = () => {
  window.__sd = { lcp: 0, lcpEl: "", lcpUrl: "", cls: 0 };
  try {
    new PerformanceObserver((list) => {
      for (const e of list.getEntries()) {
        window.__sd.lcp = e.startTime;
        window.__sd.lcpUrl = e.url || "";
        const el = e.element;
        window.__sd.lcpEl = el ? (el.tagName.toLowerCase() + (el.id ? "#" + el.id : "")) : "";
      }
    }).observe({ type: "largest-contentful-paint", buffered: true });
    new PerformanceObserver((list) => {
      for (const e of list.getEntries()) if (!e.hadRecentInput) window.__sd.cls += e.value;
    }).observe({ type: "layout-shift", buffered: true });
  } catch { /* old engines */ }
};

const DESKTOP_EVAL = () => {
  const nav = performance.getEntriesByType("navigation")[0] || {};
  const meta = (sel) => document.querySelector(sel)?.getAttribute("content") || "";
  const imgs = [...document.images];
  const page = location.href.split("#")[0];
  const seen = new Set();
  const internal = [], external = [];
  for (const a of document.querySelectorAll("a[href]")) {
    let href;
    try { href = new URL(a.getAttribute("href"), location.href).href.split("#")[0]; } catch { continue; }
    if (!/^https?:/i.test(href) || href === page || seen.has(href)) continue;
    seen.add(href);
    (new URL(href).host === location.host ? internal : external).push(href);
  }
  const h1 = document.querySelectorAll("h1");
  return {
    ttfb: Math.round(nav.responseStart || 0),
    // Time the server spent before the first byte (excludes DNS/TLS/redirects).
    serverMs: Math.round(nav.responseStart && nav.requestStart ? nav.responseStart - nav.requestStart : 0),
    dcl: Math.round(nav.domContentLoadedEventEnd || 0),
    load: Math.round(nav.loadEventEnd || 0),
    lcp: Math.round(window.__sd?.lcp || 0),
    // First paint of any content; 0 = nothing drawn yet when we looked.
    fcp: Math.round(performance.getEntriesByName("first-contentful-paint")[0]?.startTime || 0),
    lcpEl: window.__sd?.lcpEl || "",
    lcpUrl: (window.__sd?.lcpUrl || "").slice(0, 200),
    cls: Math.round((window.__sd?.cls || 0) * 1000) / 1000,
    seo: {
      title: document.title.slice(0, 120),
      description: meta('meta[name="description"]').slice(0, 200),
      viewport: meta('meta[name="viewport"]'),
      lang: document.documentElement.getAttribute("lang") || "",
      h1Count: h1.length,
      h1: (h1[0]?.innerText || "").replace(/\s+/g, " ").trim().slice(0, 100),
      ogTitle: !!meta('meta[property="og:title"]'),
      ogImage: !!meta('meta[property="og:image"]'),
      favicon: !!document.querySelector('link[rel~="icon"]'),
      canonical: !!document.querySelector('link[rel="canonical"]'),
      images: imgs.length,
      imagesNoAlt: imgs.filter((i) => !i.hasAttribute("alt")).length,
      https: location.protocol === "https:",
      textLength: (document.body?.innerText || "").length,
    },
    links: { internal: internal.slice(0, 22), external: external.slice(0, 8), total: seen.size },
  };
};

const MOBILE_EVAL = () => {
  const vw = window.innerWidth;
  const sw = Math.max(document.documentElement.scrollWidth, document.body ? document.body.scrollWidth : 0);
  const visible = (r) => r.width > 0 && r.height > 0 && r.bottom > 0 && r.top < window.innerHeight * 3;
  let sampled = 0, small = 0;
  for (const el of [...document.querySelectorAll("p,li,a,span,td,label,h1,h2,h3,button")].slice(0, 700)) {
    const hasText = [...el.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim().length > 2);
    if (!hasText) continue;
    const r = el.getBoundingClientRect();
    if (!visible(r)) continue;
    sampled++;
    if (parseFloat(getComputedStyle(el).fontSize) < 12) small++;
  }
  let tiny = 0;
  for (const el of document.querySelectorAll('a[href],button,[role="button"],input[type="submit"]')) {
    const r = el.getBoundingClientRect();
    if (visible(r) && Math.min(r.width, r.height) < 24) tiny++;
  }
  const overflowEls = [];
  if (sw > vw + 2) {
    for (const el of document.querySelectorAll("body *")) {
      const r = el.getBoundingClientRect();
      if (r.right > vw + 2 && r.width > 0 && r.width <= sw) {
        const cls = typeof el.className === "string" ? el.className.trim().split(/\s+/)[0] : "";
        overflowEls.push(el.tagName.toLowerCase() + (el.id ? "#" + el.id : "") + (cls ? "." + cls : ""));
        if (overflowEls.length >= 3) break;
      }
    }
  }
  return {
    viewportWidth: vw, scrollWidth: sw, overflow: sw > vw + 2, overflowEls,
    textSampled: sampled, smallText: small, smallTextRatio: sampled ? Math.round((small / sampled) * 100) / 100 : 0,
    tinyTapTargets: tiny,
  };
};

// Can a visitor become a customer from this page? One-tap call/chat, any contact path,
// an action button on the first screen, visible prices. Runs on the phone page (and on
// desktop as a fallback when the phone pass does not finish).
const BIZ_EVAL = (screenH) => {
  // The first screen is the real screen height: some pages stretch innerHeight to their full length.
  const H = Math.min(window.innerHeight, screenH || window.innerHeight);
  const firstScreen = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 8 || r.height < 8 || r.bottom <= 0 || r.top >= H) return false;
    const cs = getComputedStyle(el);
    return cs.visibility !== "hidden" && cs.display !== "none" && parseFloat(cs.opacity || "1") > 0.1;
  };
  const links = [...document.querySelectorAll("a[href]")];
  const href = (a) => (a.getAttribute("href") || "").trim().toLowerCase();
  const tel = links.filter((a) => href(a).startsWith("tel:"));
  const CHAT = /(^|\/\/|\.)(wa\.me|api\.whatsapp\.com|chat\.whatsapp\.com|t\.me|telegram\.me|m\.me)\/|^(whatsapp|tg|viber):/;
  const chatLinks = links.filter((a) => CHAT.test(href(a)));
  const WIDGET = /jivosite|jivo\.|tawk\.to|intercom|crisp\.chat|livechatinc|bitrix24|wazzup|tidio|zendesk|drift\.com|chatra|carrotquest|talk-me|replain|getbutton|whatshelp/;
  const widget = [...document.querySelectorAll("script[src],iframe[src]")].some((s) => WIDGET.test((s.getAttribute("src") || "").toLowerCase()));
  const mailto = links.filter((a) => href(a).startsWith("mailto:"));
  // A page of addresses ("Locations", "Find us", "Адреса") is where a café or shop lists its phones.
  const CONTACT = /contact|kontakt|контакт|связ|байланыс|support|поддержк|feedback|location|find[\s-]?us|visit[\s-]?us|our[\s-]?stores|адрес|мекенжай/;
  const contactLinks = links.filter((a) => CONTACT.test(href(a)) || CONTACT.test((a.textContent || "").toLowerCase()));
  // A "Contact" button that opens a form or a pop-up is a contact path too (not only links).
  const contactButtons = [...document.querySelectorAll('button,[role="button"]')].filter((b) => {
    const t = String(b.innerText || b.getAttribute("aria-label") || "").trim().toLowerCase();
    return t.length > 1 && t.length < 40 && CONTACT.test(t) && !/donat|support us/.test(t);
  });
  const formFields = (f) => [...f.querySelectorAll('input[type="tel"],input[type="email"],input[type="text"],input[type="url"],input:not([type]),textarea')]
    .filter((i) => !/^(q|s|query|search)$/i.test(i.name || ""));
  // A tool's own input ("paste your website link", Site Doctor's and LeakFinder's home pages) asks
  // for a web address, not for the visitor's contacts: it is the next step, not a request form.
  const ADDRESS_FIELD = /url|link|website|web site|domain|https?:|www\.|\.(com|org|net|io|app|dev)\b|адрес сайта|ссылк|сілтеме/i;
  const addressOnly = (f) => formFields(f).every((i) => i.type === "url"
    || ADDRESS_FIELD.test([i.name, i.id, i.placeholder, i.getAttribute("aria-label"), (i.labels && i.labels[0] ? i.labels[0].innerText : "")].join(" ")));
  // A request form asks how to reach the visitor back (email, phone, name). A form without any
  // such field is the tool's own input: @carrerable's prompt box ("Pulir mi prompt") got
  // "add a phone" and "show prices" because its textarea counted as a request form.
  const CONTACT_FIELD = /e-?mail|phone|tel\b|whats|name|имя|почт|телефон|номер|аты|пошта/i;
  const asksContact = (f) => formFields(f).some((i) => i.type === "email" || i.type === "tel"
    || CONTACT_FIELD.test([i.name, i.id, i.placeholder, i.autocomplete, i.getAttribute("aria-label"), (i.labels && i.labels[0] ? i.labels[0].innerText : "")].join(" ")));
  const toolForms = [];
  const leadForms = [...document.querySelectorAll("form")].filter((f) => {
    if (f.getAttribute("role") === "search" || f.querySelector('input[type="search"]')) return false;
    if (!formFields(f).length || !f.querySelector('button,input[type="submit"]')) return false;
    if (addressOnly(f) || !asksContact(f)) { toolForms.push(f); return false; }
    return true;
  });
  // English words need \b ("try" must not match "country"); \b is ASCII-only, so Cyrillic stems go without it.
  const ACTION = new RegExp("\\b(" + [
    "buy", "order", "book", "shop", "add to (cart|bag|basket)", "get started", "start", "sign up", "join", "try",
    "contact", "call", "get (a )?quote", "request", "subscribe", "download", "reserve", "apply", "donate", "enroll", "register", "hire", "sell", "post an ad", "checkout",
  ].join("|") + ")\\b|" + [
    "купить", "заказ", "оформ", "запис", "заброн", "связат", "позвон", "заявк", "получить", "начать",
    "попробова", "подпис", "в корзин", "скача", "регистр", "консультац", "написать", "рассчитать", "подать", "разместить", "продать",
    "сатып", "тапсырыс", "жазыл", "байланыс", "тіркел",
  ].join("|"), "i");
  const clickable = [...document.querySelectorAll('a[href],button,[role="button"],input[type="submit"]')];
  const actionEls = clickable.filter((el) => {
    const t = String(el.innerText || el.value || el.getAttribute("aria-label") || "").trim();
    return t.length > 1 && t.length < 40 && ACTION.test(t);
  });
  // A primary call to action is a big filled button on the first screen, whatever its words
  // ("Play now with RelayPost", "See the menu"): @li-ning's page had one and was told it had none.
  // Cookie/consent, menu and "skip to content" buttons are not calls to action, nor is anything in
  // the site's top bar or navigation (the logo, menus); a header inside the page body (a hero) counts.
  const NOT_CTA = /cookie|accept|agree|consent|reject|decline|dismiss|got it|^ok$|allow|close|menu|language|settings|skip to|принять|соглас|закрыть|отклон|настро|перейти к/i;
  const inTopBar = (el) => {
    if (el.closest('nav,[role="navigation"]')) return true;
    const h = el.closest('header,[role="banner"]');
    return !!h && !h.parentElement?.closest("main,article,section");
  };
  const homeLink = (el) => el.tagName === "A" && /^(\/|#|\.\/|index\.html?)?$/.test(href(el).replace(location.origin.toLowerCase(), ""));
  const clear = (b) => !b || b === "transparent" || /^rgba\([^)]*,\s*0\)$/.test(b);
  const bgBehind = (n) => {
    for (; n; n = n.parentElement) { const b = getComputedStyle(n).backgroundColor; if (!clear(b)) return b; }
    return "rgb(255, 255, 255)";
  };
  const filled = (el) => {
    if (!el) return false;
    const cs = getComputedStyle(el);
    return (!clear(cs.backgroundColor) && cs.backgroundColor !== bgBehind(el.parentElement)) || cs.backgroundImage.includes("gradient");
  };
  const ctaFirst = clickable.filter((el) => {
    const t = String(el.innerText || el.value || el.getAttribute("aria-label") || "").trim();
    if (t.length < 2 || t.length > 40 || NOT_CTA.test(t) || inTopBar(el) || homeLink(el)) return false;
    const r = el.getBoundingClientRect();
    return r.width >= 96 && r.height >= 32 && firstScreen(el) && (filled(el) || filled(el.firstElementChild));
  });
  // A form you can fill in right on the first screen (a sign-up, a request, a tool's address box)
  // is the clearest next step there is, whatever its button says ("Check", "Go", an arrow icon).
  const formFirst = [...leadForms, ...toolForms].filter((f) => formFields(f).some(firstScreen)
    && [...f.querySelectorAll('button,input[type="submit"]')].some(firstScreen))
    .map((f) => f.querySelector('button[type="submit"],input[type="submit"]') || f.querySelector("button"));
  const actionFirst = [...new Set([...actionEls.filter(firstScreen), ...ctaFirst, ...formFirst])];
  // For shops and marketplaces a visible search box is the next step too.
  const searchFirst = [...document.querySelectorAll('input[type="search"],form[role="search"] input,input[name*="search" i],input[name="q"],input[placeholder*="search" i],input[placeholder*="поиск" i],input[placeholder*="найти" i],input[placeholder*="иска" i],input[aria-label*="search" i],input[aria-label*="поиск" i],input[placeholder*="іздеу" i]')]
    .some(firstScreen);
  const oneTapFirst = [...tel, ...chatLinks].some(firstScreen);
  const text = (document.body ? document.body.innerText : "").slice(0, 30000);
  // (?![a-zа-я]) instead of \b: JavaScript's \b does not see Cyrillic letters as word characters.
  const PRICE = /(\d[\d\s.,]{0,9}\d|\d)\s?(₸|тг|тенге|руб|₽|\$|€|£|сом|сум|usd|eur|kzt|rub)(?![a-zа-яё])|(\$|€|£|₸|₽)\s?\d/i;
  // Cafés and shops put prices on a menu, price list or shop page: one tap away is fine.
  const PRICE_PAGE = /\b(menus?|prices?|pricing|price list|rates|tariffs?|shop|store|catalog(ue)?|products|order online)\b|меню|цен[аыуе]|прайс|тариф|каталог|магазин|баға|мәзір/i;
  const PRICE_HREF = /\/(menus?|prices?|pricing|shop|store|catalog|products|collections)(\/|$|\?|#|\.)/i;
  const priceLinks = links.filter((a) => PRICE_PAGE.test((a.textContent || "").trim().slice(0, 40)) || PRICE_HREF.test(href(a)));
  // What kind of site is this? Words on links and buttons (and their addresses) plus schema.org
  // types: the report tunes its customer advice to a local business, a shop, an app or an info site.
  const KIND_WORDS = {
    // Not a bare "checkout": Stripe sells a product called Checkout. Icon buttons say "3 items in cart".
    cart: /add to (cart|bag|basket)|buy now|shopping (cart|bag)|items? in (your )?(cart|bag|basket)|(view|open|your|my) (cart|bag|basket)|^(cart|bag|basket)$|в корзину|корзин|оформить заказ|себетке/,
    local: /\bmenus?\b|book a table|reservations?|reserve a table|opening hours|\bhours\b|directions|visit us|find us|locations?|appointments?|order online|order pickup|delivery|меню|забронир|часы работы|адрес|записаться|доставк/,
    app: /sign ?up|sign ?in|log ?in|get started|start (for )?free|free trial|try (it )?(for )?free|pricing|download|github|request a demo|book a demo|регистрац|войти|скачать|попробовать бесплатно/,
    info: /donat|\bblog\b|\bnews\b|articles?|research|publications?|\bdocs\b|documentation|tutorials?|community|events|\babout us\b|portfolio|projects|блог|новости|статьи|документац/,
  };
  const KIND_HREF = { cart: /\/(cart|basket)(\/|$|\?|#)/, app: /\/(signup|sign-up|register|login|signin|pricing|download)s?(\/|$|\?|#)/, info: /\/(blog|news|docs|donate)(\/|$|\?|#)/ };
  const kinds = { cart: 0, local: 0, app: 0, info: 0, products: 0 };
  // Links to single products or collections: a shop lists dozens (gymshark: 300+ on its home page).
  const PRODUCT_HREF = /\/(products?|collections|catalog|dp|shop)\/[^/?#]{2,}/;
  for (const el of clickable.slice(0, 600)) {
    const t = String(el.innerText || el.value || el.getAttribute("aria-label") || "").trim().toLowerCase();
    const h = el.tagName === "A" ? href(el) : "";
    if (h && PRODUCT_HREF.test(h)) kinds.products += 1;
    for (const k of Object.keys(KIND_WORDS)) {
      if ((t.length > 1 && t.length < 40 && KIND_WORDS[k].test(t)) || (KIND_HREF[k] && KIND_HREF[k].test(h))) kinds[k] += 1;
    }
  }
  if (window.Shopify || document.querySelector('[class*="woocommerce" i],[data-shopify],form[action*="/cart"]')) kinds.cart += 3;
  const ldTypes = [];
  const addLd = (n) => {
    if (!n || typeof n !== "object" || ldTypes.length >= 12) return;
    if (Array.isArray(n)) return n.forEach(addLd);
    const t = n["@type"];
    for (const x of Array.isArray(t) ? t : [t]) if (typeof x === "string" && !ldTypes.includes(x)) ldTypes.push(x);
    if (n["@graph"]) addLd(n["@graph"]);
  };
  for (const s of [...document.querySelectorAll('script[type="application/ld+json"]')].slice(0, 10)) {
    try { addLd(JSON.parse(s.textContent || "")); } catch (e) { /* broken JSON-LD: ignore */ }
  }
  const ogType = (document.querySelector('meta[property="og:type"]') || {}).content || "";
  const pick = (els) => els.slice(0, 2).map((el) => String(el.innerText || el.value || el.getAttribute("aria-label") || "").trim().replace(/\s+/g, " ").slice(0, 30));
  // Anti-bot pages often answer HTTP 200 ("Forbidden … if you are not a bot"): flag them so the
  // site is not scored on a page real visitors never see.
  const BOT = /not a bot|are you a robot|verify you are human|checking your browser|access denied|^\s*forbidden|captcha|вы не робот|проверка браузера/i;
  const botWall = text.trim().length < 1500 && BOT.test(text);
  // A phone number written as plain text (not a tel: link) cannot be tapped on a phone.
  const PHONE = /(\+7|\b8)[\s(-]*\d{3}[\s)-]*\d{3}[\s-]*\d{2}[\s-]*\d{2}\b|\+\d{1,3}[\s(.-]*\d{2,4}[\s).-]*\d{3}[\s.-]*\d{2,4}(?:[\s.-]*\d{2,4})?\b/;
  const phoneText = PHONE.test(text);
  // Contacts usually live in the header/footer: only call a page "unreachable" once it has
  // finished loading or its footer is already there.
  // A real page footer: a footer-like block that reaches the end of the document (card or
  // slider "footers" higher up do not count).
  const docH = document.documentElement.scrollHeight;
  const footer = [...document.querySelectorAll('footer,[role="contentinfo"],[class*="footer" i],[id*="footer" i]')].slice(0, 40).some((el) => {
    const r = el.getBoundingClientRect();
    // ...and is not a whole-page wrapper whose class merely mentions "footer".
    return r.height >= 60 && r.height < docH * 0.6 && r.bottom + window.scrollY >= docH - 250;
  });
  // A short, fully loaded page has been seen whole even without a footer (example.com).
  const complete = footer || (document.readyState === "complete" && document.documentElement.scrollHeight <= H * 1.5 && text.trim().length > 200);
  // An interactive tool (3D globe, map, game, editor) draws its first screen on a canvas: the share
  // of the first screen the largest visible canvas covers (0..1).
  let canvasFirstScreen = 0;
  for (const c of [...document.querySelectorAll("canvas")].slice(0, 20)) {
    if (!firstScreen(c)) continue;
    const r = c.getBoundingClientRect();
    const w = Math.max(0, Math.min(r.right, window.innerWidth) - Math.max(r.left, 0));
    const h = Math.max(0, Math.min(r.bottom, H) - Math.max(r.top, 0));
    canvasFirstScreen = Math.max(canvasFirstScreen, Math.round(100 * w * h / (window.innerWidth * H)) / 100);
  }
  return {
    canvasFirstScreen,
    tel: tel.length, chat: chatLinks.length + (widget ? 1 : 0), chatWidget: widget, mailto: mailto.length,
    contactLinks: contactLinks.length + contactButtons.length, leadForms: leadForms.length,
    kinds, ldTypes, ogType: String(ogType).slice(0, 40),
    actions: actionEls.length, actionFirstScreen: actionFirst.length, actionSample: pick(actionFirst.length ? actionFirst : actionEls),
    oneTapFirstScreen: oneTapFirst, price: PRICE.test(text), screenHeight: H, textLength: text.trim().length, links: links.length, botWall, phoneText, complete, footer, searchFirstScreen: searchFirst, scrollH: document.documentElement.scrollHeight,
    ready: document.readyState === "complete", priceLinks: priceLinks.length, ctaFirstScreen: ctaFirst.length,
    toolForms: toolForms.length, formFirstScreen: formFirst.length,
  };
};

// ---------- Desktop pass: speed, weight, errors, SEO, links ----------
async function desktopPass(browser, ua, sharedCtx = null) {
  const ctx = sharedCtx || await browser.newContext({ viewport: { width: 1366, height: 850 }, userAgent: ua, locale: "en-US", ...CTX_PROXY });
  let page;
  try {
    page = await ctx.newPage();
    await page.addInitScript(INIT);
    const consoleErrors = [];
    const failed = [];
    page.on("console", (m) => { if (m.type() === "error" && consoleErrors.length < 15) consoleErrors.push(short(m.text())); });
    page.on("pageerror", (e) => { if (consoleErrors.length < 15) consoleErrors.push(short(e?.message)); });
    page.on("requestfailed", (r) => {
      const err = r.failure()?.errorText || "failed";
      if (failed.length < 20 && !/ERR_ABORTED/.test(err)) failed.push({ url: short(r.url(), 180), status: 0, error: err, type: r.resourceType() });
    });
    page.on("response", (r) => {
      if (r.status() >= 400 && failed.length < 20) failed.push({ url: short(r.url(), 180), status: r.status(), type: r.request().resourceType() });
    });

    // Exact bytes on the wire for every request, including cross-origin ones.
    const sizes = new Map();
    let bytes = 0, requests = 0;
    // t0 = when the page request went out (CDP's clock, seconds): lets us tell which bytes
    // arrived before the main content appeared, for the mobile-network estimate.
    let t0 = 0;
    const cdp = await ctx.newCDPSession(page);
    await cdp.send("Network.enable");
    // Chrome's own priority tells which files hold up the first screen: the page, CSS, blocking
    // scripts, fonts and the visible main image are VeryHigh/High; async scripts and images
    // below the fold are Medium/Low and do not delay what the visitor first sees.
    const priority = new Map();
    cdp.on("Network.requestWillBeSent", (e) => {
      if (!t0 && e.type === "Document") t0 = e.timestamp;
      priority.set(e.requestId, e.request?.initialPriority || "");
    });
    cdp.on("Network.resourceChangedPriority", (e) => priority.set(e.requestId, e.newPriority || ""));
    cdp.on("Network.responseReceived", (e) => {
      requests++;
      // startMs: when the file began to arrive. A streamed page can finish after it is drawn,
      // so "started before the main content" is what competed for the phone's bandwidth.
      sizes.set(e.requestId, { id: e.requestId, url: e.response.url, type: e.type, mime: e.response.mimeType, size: 0,
        startMs: t0 ? (e.timestamp - t0) * 1000 : 0 });
    });
    cdp.on("Network.loadingFinished", (e) => {
      bytes += e.encodedDataLength || 0;
      const s = sizes.get(e.requestId);
      if (s) s.size = e.encodedDataLength || 0;
    });

    let resp = null;
    const navStart = Date.now();
    try {
      // First wait only for the server to answer (generous): a slow-but-alive site must not be
      // reported as unreachable. Then wait for "load" within the desktop cap.
      resp = await page.goto(target, { waitUntil: "commit", timeout: Math.max(2500, remaining() - 2500) });
      const loadLeft = Math.min(DESKTOP_LOAD_CAP - (Date.now() - navStart), remaining() - 1800);
      try {
        await page.waitForLoadState("load", { timeout: Math.max(500, loadLeft) });
      } catch (e) {
        out.desktop.loadTimeout = true;
        out.desktop.navError = short(e?.message?.split("\n")[0], 200);
      }
    } catch (e) {
      out.desktop.navError = short(e?.message?.split("\n")[0], 200);
    }
    out.desktop.wallLoadMs = Date.now() - navStart;
    mark("desktopLoaded");
    const finalUrl = page.url();
    out.finalUrl = finalUrl;
    out.status = resp ? resp.status() : null;
    if (!resp && (!finalUrl || finalUrl.startsWith("chrome-error://") || finalUrl === "about:blank")) {
      out.unreachable = true;
      out.error = blockedHosts.size ? "blocked: the page leads to a private network address"
        : (out.desktop.navError || "page did not load");
      return null;
    }
    await page.waitForTimeout(200);
    let d;
    try {
      d = await page.evaluate(DESKTOP_EVAL);
    } catch (e) {
      // The page moved on by itself (a script redirect, amazon.com): read the page it landed on.
      if (!/context was destroyed|navigat/i.test(String(e?.message))) throw e;
      await page.waitForLoadState("domcontentloaded", { timeout: Math.max(500, remaining() - 3500) }).catch(() => {});
      out.finalUrl = page.url();
      d = await page.evaluate(DESKTOP_EVAL);
    }
    Object.assign(out.desktop, {
      ttfb: d.ttfb, serverMs: d.serverMs, dcl: d.dcl, load: d.load, lcp: d.lcp, fcp: d.fcp, lcpEl: d.lcpEl, lcpUrl: d.lcpUrl, cls: d.cls,
    });
    out.seo = d.seo;
    try { out.desktop.biz = await page.evaluate(BIZ_EVAL, 850); } catch (e) { out.desktop.bizError = short(e?.message?.split("\n")[0], 160); }
    mark("desktopMeasured");
    out.desktop.bytes = bytes;
    out.desktop.requests = requests;
    // What the browser had to download before the main content appeared, and from how many
    // servers: a phone on mobile data pays for both (bandwidth and connection round trips).
    const cutoff = (d.lcp || d.fcp || d.load || out.desktop.wallLoadMs || 0) + 50;
    const lcpUrl = (d.lcpUrl || "").split("#")[0];
    const blocking = (s) => s.type === "Document" || /^(VeryHigh|High)$/.test(priority.get(s.id) || "")
      || (lcpUrl && s.url.split("#")[0] === lcpUrl);
    const critical = [...sizes.values()].filter((s) => s.startMs > 0 && s.startMs <= cutoff && blocking(s));
    // Everything that started before the main content, for comparison in the raw data.
    out.desktop.startedBeforeBytes = [...sizes.values()].filter((s) => s.startMs > 0 && s.startMs <= cutoff)
      .reduce((n, s) => n + s.size, 0);
    out.desktop.criticalBytes = critical.reduce((n, s) => n + s.size, 0);
    out.desktop.criticalRequests = critical.length;
    out.desktop.criticalOrigins = new Set(critical.map((s) => { try { return new URL(s.url).origin; } catch { return ""; } })).size;
    out.desktop.biggest = [...sizes.values()].sort((a, b) => b.size - a.size).slice(0, 5)
      .map((s) => ({ url: short(s.url, 160), type: s.type, mime: s.mime, kb: Math.round(s.size / 1024) }));
    out.desktop.consoleErrors = consoleErrors;
    out.desktop.failedRequests = failed;
    // Page weight: when "load" has not fired yet, the bytes so far depend on when we stopped
    // waiting (1-5 MB for the same shop), so the score jumped between runs. In the sequential
    // mode the page keeps loading (no scrolling, so lazy images stay out) while the phone pass
    // runs, and finishDesktop() takes the final count. Still loading by then = a lower bound.
    let loaded = !out.desktop.loadTimeout;
    page.once("load", () => { loaded = true; });
    out.desktop.weightComplete = loaded;
    if (sharedCtx) {
      finishDesktop = async () => {
        out.desktop.bytesAtStop = out.desktop.bytes;
        out.desktop.bytes = bytes;
        out.desktop.requests = requests;
        out.desktop.weightComplete = loaded;
        out.desktop.biggest = [...sizes.values()].sort((a, b) => b.size - a.size).slice(0, 5)
          .map((s) => ({ url: short(s.url, 160), type: s.type, mime: s.mime, kb: Math.round(s.size / 1024) }));
        await page.close().catch(() => {});
      };
    }
    desktopDone = true;
    out.links.total = d.links.total;
    const toCheck = [...d.links.internal, ...d.links.external].slice(0, 30);
    // Link checks run while the screenshot is taken and the mobile pass finishes.
    const linkPromise = Promise.all(toCheck.map((u) => checkLink(u, ua)));
    // Straight from Chrome, like the phone shot: page.screenshot() first waits for web fonts and a
    // stable frame, which took 2.6 s on a heavy page (bluebottlecoffee.com) and left the phone pass
    // no time. This takes ~0.1 s on most pages; up to 1.5 s for a busy 3D page, never past the hard stop.
    const dshot = await Promise.race([
      cdp.send("Page.captureScreenshot", { format: "jpeg", quality: 60, optimizeForSpeed: true }),
      sleep(Math.max(400, Math.min(1500, remaining() + 600))).then(() => null),
    ]).catch(() => null);
    if (dshot?.data) writeFileSync(`${dir}/desktop.jpg`, Buffer.from(dshot.data, "base64"));
    mark("desktopShot");
    // Wrapped: an async function that returns a promise waits for it. The caller decides how
    // long to wait for the link checks.
    return { links: linkPromise };
  } finally {
    if (sharedCtx) { if (!finishDesktop) await page?.close().catch(() => {}); }  // else closed by finishDesktop()
    else await ctx.close().catch(() => {});
  }
}

// ---------- Sequential phone pass: same browser context as the desktop pass ----------
// A fresh context pays DNS, TLS and every redirect again (2-4 s on big sites), which does not
// fit the time left after the desktop pass. Reusing the desktop context keeps the open
// connections; the HTTP cache is switched off so the phone still gets the phone version.
// Opens the phone page and starts loading it. Big sites (kaspi.kz: 3 redirects, then 1.5-2.5 s
// until the page arrives) are slow to answer, so the navigation may wait almost to the end of
// the budget.
async function startPhone(ctx, ua) {
  mark("mobileStart");
  const mp = await ctx.newPage();
  const cdp = await ctx.newCDPSession(mp);
  await cdp.send("Emulation.setDeviceMetricsOverride", { width: 390, height: 844, deviceScaleFactor: 2, mobile: true });
  await cdp.send("Emulation.setUserAgentOverride", { userAgent: ua, platform: "Android" });
  await cdp.send("Emulation.setTouchEmulationEnabled", { enabled: true, maxTouchPoints: 5 });
  await cdp.send("Network.enable");
  await cdp.send("Network.setCacheDisabled", { cacheDisabled: true });
  // Every page request of the phone navigation (redirects included), for the server log.
  out.mobile.hops = [];
  mp.on("request", (r) => { if (r.isNavigationRequest() && r.frame() === mp.mainFrame() && out.mobile.hops.length < 8) out.mobile.hops.push(`${elapsed()} ${short(r.url(), 60)}`); });
  mp.on("response", (r) => { if (r.request().isNavigationRequest() && r.frame() === mp.mainFrame() && out.mobile.hops.length < 8) out.mobile.hops.push(`${elapsed()} ${r.status()}`); });
  // Wait for the answer almost to the end of the budget: a partly drawn phone screen beats none.
  const nav = mp.goto(target, { waitUntil: "commit", timeout: Math.max(1500, remaining() - 700) })
    .then(() => { mark("mobileCommitted"); }, (e) => { out.mobile.navError = short(e?.message?.split("\n")[0], 200); });
  return { mp, cdp, nav };
}

async function mobilePassShared(ctx, ua) {
  let mp;
  try {
    const s = await startPhone(ctx, ua);
    mp = s.mp;
    const cdp = s.cdp;
    await s.nav;
    if (!out.mobile.navError) {
      await mp.waitForLoadState("domcontentloaded", { timeout: Math.max(300, remaining() - 1900) }).catch(() => {});
      mark("mobileDcl");
      await mp.waitForTimeout(Math.max(0, Math.min(600, remaining() - 1300)));
    }
    if (mp.url().startsWith("chrome-error://") || mp.url() === "about:blank") return;
    try { out.mobile = { ...out.mobile, ...(await mp.evaluate(MOBILE_EVAL)) }; } catch { /* page gone */ }
    try { out.mobile.biz = await mp.evaluate(BIZ_EVAL, 844); } catch (e) { out.mobile.bizError = short(e?.message?.split("\n")[0], 160); }
    mark("mobileEval");
    try {
      const shot = await Promise.race([
        cdp.send("Page.captureScreenshot", { format: "jpeg", quality: 55, optimizeForSpeed: true }),
        // Never past the hard stop (budget + 2 s), which would drop the whole phone pass.
        sleep(Math.max(600, Math.min(2500, remaining() + 1300))).then(() => null),
      ]);
      if (shot?.data) writeFileSync(`${dir}/mobile.jpg`, Buffer.from(shot.data, "base64"));
    } catch { /* no screenshot */ }
    mark("mobileShot");
    await contactsBelowFold(mp);
  } catch (e) {
    out.mobile.error = short(e?.message?.split("\n")[0], 200);
  } finally {
    await mp?.close().catch(() => {});
  }
}

// Phone numbers and chat links usually sit in a footer that many shops render only once the
// visitor scrolls. After the screenshot, scroll to the bottom (if time allows) and add what
// appears there. First-screen fields keep their values from the top of the page.
async function contactsBelowFold(mp) {
  const top = out.mobile.biz;
  if (!top || remaining() < 1100) return;
  try {
    await mp.evaluate(() => window.scrollTo(0, document.documentElement.scrollHeight));
    await mp.waitForTimeout(Math.max(200, Math.min(700, remaining() - 800)));
    await mp.evaluate(() => window.scrollTo(0, document.documentElement.scrollHeight));
    await mp.waitForTimeout(Math.max(0, Math.min(300, remaining() - 900)));
    const low = await mp.evaluate(BIZ_EVAL, 844);
    for (const k of ["tel", "chat", "mailto", "contactLinks", "leadForms", "actions", "textLength", "links", "priceLinks"]) top[k] = Math.max(top[k] || 0, low[k] || 0);
    for (const k of ["chatWidget", "price", "phoneText", "complete", "footer"]) top[k] = !!(top[k] || low[k]);
    if (low.kinds) for (const k of Object.keys(low.kinds)) top.kinds[k] = Math.max(top.kinds[k] || 0, low.kinds[k] || 0);
    for (const t of low.ldTypes || []) if (!top.ldTypes.includes(t) && top.ldTypes.length < 12) top.ldTypes.push(t);
    // Scrolled to the bottom of a fully loaded page: we have seen all of it, footer or not
    // (a pizzeria whose page is one photo and a hidden menu has no contacts anywhere).
    if (low.ready) top.complete = true;
    top.scrolled = true;
  } catch { /* keep what the top of the page showed */ }
}
// ---------- Mobile pass: layout on a 390 px phone ----------
async function mobilePass(browser, ua) {
  const mctx = await browser.newContext({
    viewport: { width: 390, height: 844 }, deviceScaleFactor: 2, isMobile: true, hasTouch: true, userAgent: ua, locale: "en-US", ...CTX_PROXY,
  });
  try {
    const mp = await mctx.newPage();
    try {
      const navCap = SEQUENTIAL ? remaining() - 1300 : Math.min(5500, remaining() - 1500);
      // Wait for the server to answer, then give the page whatever time is left to render:
      // a partly drawn phone screenshot beats none at all.
      await mp.goto(target, { waitUntil: "commit", timeout: Math.max(1500, navCap) });
      await mp.waitForLoadState("domcontentloaded", { timeout: Math.max(300, remaining() - 1900) }).catch(() => {});
      await mp.waitForTimeout(Math.max(0, Math.min(SEQUENTIAL ? 600 : 1200, remaining() - 1300)));
    } catch (e) {
      out.mobile.navError = short(e?.message?.split("\n")[0], 200);
    }
    if (mp.url().startsWith("chrome-error://") || mp.url() === "about:blank") return;
    try { out.mobile = { ...out.mobile, ...(await mp.evaluate(MOBILE_EVAL)) }; } catch { /* page gone */ }
    try { out.mobile.biz = await mp.evaluate(BIZ_EVAL, 844); } catch (e) { out.mobile.bizError = short(e?.message?.split("\n")[0], 160); }
    await mp.screenshot({ path: `${dir}/mobile.jpg`, type: "jpeg", quality: 55, timeout: 2500 }).catch(() => {});
    await contactsBelowFold(mp);
  } finally {
    await mctx.close().catch(() => {});
  }
}

let browser;
// Chrome reaches the web only through the guard proxy (loopback included: "<-loopback>").
let CTX_PROXY = {};
try {
  const proxy = { server: `http://127.0.0.1:${await startGuardProxy()}`, bypass: "<-loopback>" };
  if (!LAUNCH) CTX_PROXY = { proxy };  // the always-on Chrome (CDP): per context
  browser = LAUNCH
    ? await chromium.launch({
        headless: true,
        args: LAUNCH_ARGS,
        proxy,
        ...(LAUNCH === "bundled" ? {} : { executablePath: LAUNCH }),
      })
    : await chromium.connectOverCDP("http://127.0.0.1:9222", { timeout: 4000 });
  mark("browserReady");
  out.engine = LAUNCH ? "local-chrome" : "luxor-vm-chrome";
  const ver = (browser.version() || "143.0.0.0").split("/").pop();
  const desktopUA = `Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/${ver} Safari/537.36`;
  const mobileUA = `Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/${ver} Mobile Safari/537.36`;
  out.chrome = ver;
  out.cpus = os.cpus().length;

  let linkPromise;
  if (SEQUENTIAL) {
    const shared = await browser.newContext({ viewport: { width: 1366, height: 850 }, userAgent: desktopUA, locale: "en-US", ...CTX_PROXY });
    linkPromise = (await desktopPass(browser, desktopUA, shared))?.links;
    // Link checks first, then the phone pass: on a small server (Railway, shared CPU) running
    // them side by side slowed the phone page down so much that its screenshot was lost.
    if (linkPromise) await Promise.race([linkPromise, sleep(Math.max(0, remaining() - 2800))]);
    if (!out.unreachable) await mobilePassShared(shared, mobileUA);
    if (finishDesktop) await finishDesktop();
    shared.close().catch(() => {});
  } else {
    const [desk] = await Promise.all([desktopPass(browser, desktopUA), mobilePass(browser, mobileUA)]);
    linkPromise = desk?.links;
  }
  if (!out.unreachable) {
    const results = linkPromise
      ? await Promise.race([linkPromise, sleep(Math.max(300, remaining())).then(() => null)])
      : null;
    if (results) {
      out.links.checked = results.length;
      // Broken = the page is gone (404/410), the server errors (5xx), or the host does not exist /
      // refuses connections. TLS quirks and timeouts of the checker itself are not counted.
      out.links.broken = results.filter((r) => r.status === 404 || r.status === 410 || r.status >= 500 ||
        (r.status === 0 && ["ENOTFOUND", "ECONNREFUSED"].includes(r.error)));
      out.links.slow = results.filter((r) => r.error === "timeout").length;
    } else {
      out.links.checked = 0;
      out.links.note = "link check skipped (time budget)";
    }
    out.ok = true;
    for (const shot of ["desktop", "mobile"]) {
      try { out[shot + "Jpeg"] = readFileSync(`${dir}/${shot}.jpg`).toString("base64"); } catch { /* none */ }
    }
  }
} catch (e) {
  out.error = short(e?.message?.split("\n")[0], 300);
} finally {
  emit();
  try { await browser?.close(); } catch { /* CDP disconnect only */ }
  cleanupOldRuns();
  exitAfterFlush();
}
