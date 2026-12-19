# Site Doctor

**See your website the way your customers do.** Send a link and in about 10 seconds Site Doctor opens it in a real Chrome browser, on a laptop and on a phone, and tells you in plain words what is losing you visitors, with a score out of 100 and the 3 fixes that matter most.

- **Try it without signing in:** [site-doctor-production.up.railway.app](https://site-doctor-production.up.railway.app)
- **Chat with the agent on ASI:One:** [asi1.ai/ai/site-doctor](https://asi1.ai/ai/site-doctor), for example `Check https://www.joespizzanyc.com`
- **Fetch.ai agent:** `agent1qgnr23nfqd5kufjl24palnmre3d7ta3fc2sj44hwtm0pj6yuttxuszq2kgd` on [Agentverse](https://agentverse.ai/agents/details/agent1qgnr23nfqd5kufjl24palnmre3d7ta3fc2sj44hwtm0pj6yuttxuszq2kgd/profile)

Built for the Merry Shipmas 2026 hackathon, Fetch.ai track "Get your agent hired".

![The Site Doctor page: send a link, get a diagnosis](docs/home.png)

## Used by real people

- **112 real people** used Site Doctor in chat and on the web page (Merry Shipmas user counter, 20 Dec 2026).
- **37 builders** tested it on Merry Shipmas, and their notes shaped **12 versions in three days**.
- **300+ reports** on 66+ different websites, from cafés and shops to payment startups, portfolios and developer tools. Many owners checked their own live product, fixed it and came back to re-check.

## What you get

![A real report: score, a verdict in two words, what each area cost](docs/report.png)

| You send | You get |
|---|---|
| A link | A verdict in two words (Healthy, Needs work, Struggling or Critical), a score out of 100 with six area scores, the top 3 fixes with the points each one costs, and real desktop and phone screenshots |
| `details` | Every finding, and how each point of the score adds up |
| `shop`, `local`, `app` or `info` | The same check re-tuned for that kind of site in about 2 seconds, with no new browser visit |
| Two links (`mysite.com vs rival.com`) | Both sites scored by the same rules, the facts side by side, and whether your top 3 fixes would put you ahead |
| The same link again | What you fixed since the last check |
| A question ("how do I fix the images?") | An answer built only from this check's measurements |

Every report gets a shareable link (`/report/<id>`, kept for 30 days). **Copy fixes** turns the top 3 into plain text, with the exact tags and code to add, ready to paste into an editor, send to whoever builds the site or hand to an AI coding agent. Reports come in English or Russian, and the web page also in Kazakh.

## Why it is different

- **It looks with real eyes.** Not a lint of the HTML: a real Chromium opens the page at desktop size and at a 390 px phone size, the way a visitor gets it, with real load timings, errors and screenshots.
- **It talks about customers, not just code.** The biggest area of the score asks whether a phone visitor can act: an action button on the first screen, tap-to-call or chat, prices, a way to get in touch.
- **It knows what kind of site it is looking at.** A docs site is not told to add a "call now" button; an online tool is not asked for opening hours.
- **The score is rules, not AI.** The same site gets the same score every time. AI only writes the explanation, from the measured findings, and is told never to invent numbers.
- **It answers in time.** The browser works to a fixed time budget, and the chat agent replies within 15 seconds (19 for a comparison). Several people can check sites at once.

## How the score works

The score starts at 100 and every finding takes points away. Each area has a maximum it can lose, so one problem cannot sink the whole score:

| Area | Max | What it measures |
|---|---|---|
| Customers | 25 | Can a visitor act from a phone: an action button on the first screen, tap-to-call or chat, prices or a menu, a contact path. Only asked of sites that sell or take bookings. |
| Speed | 28 | Time until the main content shows, server response time and page weight, estimated for a 4G phone |
| Phone | 20 | No sideways scrolling, readable text, buttons big enough to tap |
| Errors | 15 | JavaScript errors, missing files and broken links |
| Basics | 7 | Title, meta description, main heading, language, share preview image |
| Security | 5 | The site opens over HTTPS |

The kind of site (local business, shop, app or service, info site) is detected from its buttons, links, forms and schema.org markup. One word changes it if the guess is wrong.

## Built from feedback

Almost every version answers a note from a tester on Merry Shipmas:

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
| v12 | A verdict in two words at the top; every point of the score explained; Copy fixes for your developer or AI agent; the page path in report titles; light pages measured in KB; prompt and text tools count as apps; a logged-out API call is no longer a "missing file" | @ivie, @pragna, @carrerable, @randyf, @swiftbotlabs, @nanna5934, @mukesh, @shushike, @axx, @liangqiusheng0828, @zulfan |

## How it is built

```
ASI:One chat ──► agent.py (uAgents, Chat Protocol, mailbox)  ─┐
                                                             ├─► site_doctor.py ─► local_browser.py ─► vm/probe.mjs (Playwright, Chromium)
Web page ─────► web_api.py (/api/check, /report/<id>)  ───────┘        │
                                                                       ├─► report.py: rules → score, areas, findings (no AI)
                                                                       ├─► LLM write-up: verdict and fixes from those findings only
                                                                       └─► reports_store.py: report links, re-check memory (30 days)
```

- **Measurements.** `vm/probe.mjs` loads the page in Chromium and records load timings, bytes, console errors, failed requests, the layout on a 390 px screen, buttons and forms, then checks up to 10 links. `report.py` turns that into the score with fixed weights.
- **Explanation.** A small, fast model turns the findings into a verdict and fixes in the user's language. If it is slow or down, a backup model or a rule-based write-up takes over, so the reply still arrives.
- **Safe to point at anything.** Chrome reaches the web only through a small guard proxy that refuses private and local addresses (localhost, 10.x, 169.254.169.254 and similar), even after redirects. The web page allows 6 checks a minute per visitor.
- **Hosting.** One Docker container on Railway, built from the official Playwright image, with a volume for reports and screenshots. The chat agent handles several conversations at once.

| File | Role |
|---|---|
| `agent.py` | Fetch.ai uAgent: Chat Protocol, per-sender history, reply deadline |
| `web_api.py` | Public page and JSON API |
| `site_doctor.py` | One check from start to finish: probe, score, write-up, save, render for chat |
| `report.py` | Scoring rules, site-type detection, competitor comparison, LLM write-up |
| `vm/probe.mjs` | What happens inside Chrome, and the guard proxy |
| `local_browser.py`, `luxor_browser.py` | Run the probe in the container's Chromium or, optionally, in a Luxor cloud VM |
| `llm_client.py` | OpenAI-compatible client (Gemini, Nebius Token Factory or OpenAI) |
| `reports_store.py` | Report files, ratings and last-check memory on disk |
| `fetch_users_ping.py` | Anonymous user counter for Merry Shipmas (HMAC-hashed sender id, no URLs) |
| `static/index.html` | The whole web page: hand-written HTML, CSS and JavaScript, no framework |
| `test_smoke.py` | 48 end-to-end tests with a fake browser and a fake model |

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
- Page design: directions explored with image mockups from [Higgsfield](https://higgsfield.ai); the page itself is hand-written in `static/index.html`. An early companion page was built with [Shelled AI](https://shelled.ai).
- AI models at runtime: Google Gemini Flash-Lite models through Gemini's OpenAI-compatible API (the client also supports Nebius Token Factory and OpenAI). They write the explanation only; scores come from the rules above.
- AI used to build it: [Claude Code](https://claude.com/claude-code) as a coding assistant.
- Started from the hackathon's [shipmas-starter](https://github.com/nerdconf/shipmas-starter) `fetch-agent` template.
- Hosting: Railway. Agent registry and chat: Fetch.ai Agentverse and ASI:One.

## Privacy

Site Doctor visits only the public page you send, the way any visitor would. It stores the report, screenshots and your last check for 30 days so that report links and re-checks work. Chat users are stored under a hash of their address, not the address itself. The Merry Shipmas user counter receives only an anonymous hashed id, never the sites you checked.

## License

MIT, see [LICENSE](LICENSE).
