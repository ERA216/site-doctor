# Site Doctor: Fetch.ai uAgent (ASI:One chat) + public web API + real Chromium.
# Base: official Playwright image (Ubuntu 24.04, Node, Chromium + system deps),
# pinned to the same version as vm/package.json so the bundled browser matches.
FROM mcr.microsoft.com/playwright:v1.66.0-noble

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-venv fonts-noto-color-emoji \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN python3 -m venv /opt/venv && /opt/venv/bin/pip install -r requirements.txt

COPY vm/package.json vm/package-lock.json vm/
RUN cd vm && npm ci --omit=dev --no-audit --no-fund

COPY . .

# Local Chromium inside the container; desktop and phone passes run one after
# another to keep peak memory low on small instances. The web API listens on $PORT.
ENV PATH="/opt/venv/bin:${PATH}" \
    BROWSER_BACKEND=local \
    CHROME_PATH=bundled \
    SD_SEQUENTIAL=1 \
    PROBE_BUDGET_MS=8500 \
    AGENT_MAILBOX=true \
    SD_DATA_DIR=/data
# /data: saved reports and their screenshots. On Railway a volume is mounted there, so report
# links keep working after a redeploy; without one it is simply part of the container.

CMD ["python", "-u", "agent.py"]
