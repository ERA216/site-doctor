# Site Doctor

**Paste a website link and in about 10 seconds learn what is losing you visitors and customers, with three fixes ranked by impact.**

Site Doctor opens your site in a real Chrome browser twice, once at desktop size and once at phone size. It measures what a visitor actually gets and explains the result in plain words, in English or Russian (the web page also in Kazakh). No sign-up and nothing to install.

- **Chat:** [asi1.ai/ai/site-doctor](https://asi1.ai/ai/site-doctor). Try `Check https://www.joespizzanyc.com`.
- **Web page:** [site-doctor-production.up.railway.app](https://site-doctor-production.up.railway.app), the same checks without signing in.
- **Agent:** `agent1qgnr23nfqd5kufjl24palnmre3d7ta3fc2sj44hwtm0pj6yuttxuszq2kgd` on Fetch.ai Agentverse.

Built for the Merry Shipmas 2026 hackathon (Fetch.ai track "Get your agent hired").

## What it does

| You send | You get |
|---|---|
| A link | A score out of 100, six area scores, the top 3 fixes with the points each costs, and desktop and phone screenshots |
| `details` | Every finding, plus how the score adds up |
| `shop`, `local`, `app` or `info` | The same check re-tuned for that kind of site in about 2 seconds, with no new browser visit |
| Two links (`mysite.com vs rival.com`) | Both sites opened seconds apart and scored by the same rules, the facts side by side, and whether your top 3 fixes would put you ahead |
| The same link again | What you fixed since the last check |
| A question ("how do I fix the images?") | An answer that uses only this check's measurements |

Every report also gets a shareable link (`/report/<id>`, kept for 30 days).

## How the score works

The score starts at 100 and every finding takes points away. Each area has a maximum it can lose, so one problem cannot sink the whole score:

| Area | Max | What it measures |
|---|---|---|
| Customers | 25 | Can a visitor act from a phone: an action button on the first screen, tap-to-call or chat, prices or a menu, a contact path. Only asked of sites that sell or take bookings. |
| Speed | 28 | Time until the main content shows, server response time and page weight, estimated for a 4G phone |
| Mobile | 20 | No sideways scrolling, readable text, buttons big enough to tap |
| Errors | 15 | JavaScript errors, missing files and broken links |
| Basics | 7 | Title, meta description, main heading, language, social preview image |
| Security | 5 | The site opens over HTTPS |

The kind of site is detected from its buttons, links and schema.org markup, so a docs site is not told to add a "call now" button. One word changes it if the guess is wrong.

## How it is built

```
ASI:One chat ──► agent.py (uAgents, Chat Protocol, mailbox)  ─┐
                                                             ├─► site_doctor.py ─► local_browser.py ─► vm/probe.mjs (Playwright, Chromium)
Web page ─────► web_api.py (/api/check, /report/<id>)  ───────┘        │
                                                                       ├─► report.py: rules → score, areas, findings (no AI)
                                                                       ├─► LLM write-up: verdict and fixes from those findings only
                                                                       └─► reports_store.py: report links, re-check memory (30 days)
```

- **Measurements are rules, not AI.** `vm/probe.mjs` loads the page in Chromium and records load timings, bytes, console errors, failed requests, layout on a 390 px screen, buttons and forms, then checks up to 10 links. `report.py` turns that into the score with fixed weights, so the same site gets the same score.
- **AI only writes the explanation.** A small model turns the findings into a verdict and fixes, in the user's language. It is told never to invent numbers. If the model is slow or down, a rule-based write-up is used instead, so the reply still arrives.
- **Under 20 seconds.** The browser works to a fixed time budget with a hard stop. The chat agent replies within 15 s, or within 19 s for a comparison.
- **Safe to point at anything.** Private and local addresses (localhost, 10.x, 169.254.169.254 and similar) are refused. The web page allows 6 checks a minute per visitor and 2 at a time.
- **Hosting:** one Docker container on Railway, built from the official Playwright image, with a volume for reports and screenshots.

| File | Role |
|---|---|
| `agent.py` | Fetch.ai uAgent: Chat Protocol, per-sender history, reply deadline |
| `web_api.py` | Public page and JSON API |
| `site_doctor.py` | One check from start to finish: probe, score, write-up, save, render for chat |
| `report.py` | Scoring rules, site-type detection, competitor comparison, LLM write-up |
| `vm/probe.mjs` | What happens inside Chrome |
| `local_browser.py`, `luxor_browser.py` | Run the probe in the container's Chromium or, optionally, in a Luxor cloud VM |
| `llm_client.py` | OpenAI-compatible client (Gemini, Nebius Token Factory or OpenAI) |
| `reports_store.py` | Report files and last-check memory on disk |
| `fetch_users_ping.py` | Anonymous user counter for Merry Shipmas (HMAC-hashed sender id, no URLs) |
| `test_smoke.py` | 40 end-to-end tests with a fake browser and a fake model |

## Built from feedback

Twelve versions in three days, almost all of them from tester reviews on Merry Shipmas:

| Version | What changed | Prompted by |
|---|---|---|
| v1 | Checks a site in real Chrome on desktop and phone | |
| v2 | Customers check: can a phone visitor reach you or buy | @hazelchan |
| v3 | Public page with a sample report and no sign-in | @duc-34 got stuck at the ASI:One sign-up |
| v4 | Phone and price examples in the site's country format; no buyer advice for sites that sell nothing | @plucky-koala |
| v5 | Each score bar says what its area is worth; rate a report 👍/👎; the same top 3 every run | @duc-34 |
| v6 | Detects the kind of site; one word re-tunes the advice | @tatenonara, @almaz, @sonia, @arabella |
| v7 | Bars coloured by points lost out of 100, with the reason underneath | @dashadventure0 |
| v8 | Every fix shows its points; the site-type switch re-tunes the same check in place | @alexchengfgg, @royxzyz8393 |
| v9 | Compare your site with a competitor's | |
| v10 | Any large filled button on the first screen counts as a call to action | @li-ning |
| v11 | Form-based tools count as apps; one fix per real finding, none made up | @jammyverse |
| v12 | "How the score works" in every detailed report; prompt and text tools count as apps; a logged-out API call is no longer a "missing file" | @ivie, @pragna, @carrerable, @nanna5934 |

## Run it yourself

Needs Python 3.11+, Node 20+ and Chrome.

```bash
cp .env.example .env            # then fill it in, see the comments
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cd vm && npm ci && cd ..

python web_api.py               # web page only, on http://localhost:8080
python agent.py                 # chat agent and web page; needs a unique AGENT_SEED
python -m unittest test_smoke   # tests, no network needed
```

Or with Docker: `docker build -t site-doctor . && docker run -p 8080:8080 -e PORT=8080 --env-file .env site-doctor`.

## Tools, services and licenses

- [uAgents](https://github.com/fetchai/uAgents) (Apache-2.0): the Fetch.ai agent and Chat Protocol
- [Playwright](https://github.com/microsoft/playwright) (Apache-2.0) and Chromium (BSD-3-Clause): the browser
- [python-dotenv](https://github.com/theskumar/python-dotenv) (BSD-3-Clause)
- Optional: [luxor-ai](https://pypi.org/project/luxor-ai/) (MIT) for a cloud browser VM
- Page fonts, served from this site: [Playfair](https://fonts.google.com/specimen/Playfair), [Golos Text](https://fonts.google.com/specimen/Golos+Text) and [Caveat](https://fonts.google.com/specimen/Caveat) (SIL Open Font License 1.1)
- Page design: directions explored with image mockups from [Higgsfield](https://higgsfield.ai); the page itself is hand-written HTML, CSS and JavaScript in `static/index.html`.
- AI models at runtime: Google Gemini Flash-Lite models through Gemini's OpenAI-compatible API (the client also supports Nebius Token Factory and OpenAI). They write the explanation only; scores come from the rules above.
- Started from the hackathon's [shipmas-starter](https://github.com/nerdconf/shipmas-starter) `fetch-agent` template.
- Hosting: Railway. Agent registry and chat: Fetch.ai Agentverse and ASI:One.

## Privacy

Site Doctor visits only the public page you send, the way any visitor would. It stores the report, screenshots and your last check for 30 days so that report links and re-checks work. Chat users are stored under a hash of their address, not the address itself. The Merry Shipmas user counter receives only an anonymous hashed id, never the sites you checked.
