"""Deploy Site Doctor to Railway without ever printing secret values.

Works with a Railway *workspace* token (RAILWAY_API_TOKEN in site-doctor/.env):
project, service, public domain and variables are created through Railway's GraphQL
API; the official CLI is used only to upload the code (`railway up`).

  python scripts/railway_deploy.py deploy   # create what is missing, set variables, upload
  python scripts/railway_deploy.py vars     # only (re)send variables from .env
  python scripts/railway_deploy.py wait     # poll https://<domain>/api/health
  python scripts/railway_deploy.py status   # latest deployment status
  python scripts/railway_deploy.py logs     # runtime logs of the latest deployment (buildlogs: build)

Secrets are sent in the API request body only, and every output line is scrubbed.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
API = "https://backboard.railway.com/graphql/v2"
CLI = ["@railway/cli@5.90.0"]
PROJECT = "site-doctor"
SERVICE = "site-doctor"
PORT = "8080"
SECRET_KEYS = ("AGENT_SEED", "GEMINI_API_KEY", "MS_PROJECT_ID", "MS_INGEST_KEY")
STATE = ROOT / ".railway_state.json"  # ids + public domain (no secrets)

ENV = {k: (v or "").strip() for k, v in dotenv_values(ROOT / ".env").items()}
TOKEN = ENV.get("RAILWAY_API_TOKEN", "")
SECRETS = sorted({v for v in ENV.values() if v and len(v) >= 6}, key=len, reverse=True)


def scrub(text: str) -> str:
    for value in SECRETS:
        text = text.replace(value, "***")
    return text


def gql(query: str, variables: dict | None = None) -> dict:
    req = urllib.request.Request(
        API,
        data=json.dumps({"query": query, "variables": variables or {}}).encode(),
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json",
                 "User-Agent": "site-doctor-deploy"},
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        sys.exit(scrub(f"Railway API HTTP {exc.code}: {exc.read().decode()[:400]}"))
    if data.get("errors"):
        sys.exit(scrub(f"Railway API error: {[e.get('message') for e in data['errors']]}"))
    return data["data"]


def load_state() -> dict:
    return json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}


def save_state(state: dict) -> None:
    STATE.write_text(json.dumps(state, indent=1), encoding="utf-8")


def ensure_resources() -> dict:
    state = load_state()
    if not state.get("project_id"):
        projects = gql("query { projects { edges { node { id name environments { edges { node { id name } } } } } } }")
        node = next((e["node"] for e in projects["projects"]["edges"] if e["node"]["name"] == PROJECT), None)
        if node is None:
            print("Creating project …")
            node = gql("mutation($n: String!) { projectCreate(input: { name: $n }) "
                       "{ id name environments { edges { node { id name } } } } }", {"n": PROJECT})["projectCreate"]
        state["project_id"] = node["id"]
        envs = node["environments"]["edges"]
        state["environment_id"] = next((e["node"]["id"] for e in envs if e["node"]["name"] == "production"), envs[0]["node"]["id"])
        save_state(state)
    if not state.get("service_id"):
        services = gql("query($p: String!) { project(id: $p) { services { edges { node { id name } } } } }",
                       {"p": state["project_id"]})["project"]["services"]["edges"]
        node = next((e["node"] for e in services if e["node"]["name"] == SERVICE), None)
        if node is None:
            print("Creating service …")
            node = gql("mutation($p: String!, $n: String!) { serviceCreate(input: { projectId: $p, name: $n }) { id name } }",
                       {"p": state["project_id"], "n": SERVICE})["serviceCreate"]
        state["service_id"] = node["id"]
        save_state(state)
    if not state.get("domain"):
        print("Creating public domain …")
        created = gql("mutation($s: String!, $e: String!, $port: Int) { serviceDomainCreate(input: "
                      "{ serviceId: $s, environmentId: $e, targetPort: $port }) { domain } }",
                      {"s": state["service_id"], "e": state["environment_id"], "port": int(PORT)})
        state["domain"] = created["serviceDomainCreate"]["domain"]
        save_state(state)
    print(f"Project {state['project_id']} · service {state['service_id']} · https://{state['domain']}")
    return state


def send_variables(state: dict) -> None:
    variables = {k: ENV[k] for k in SECRET_KEYS if ENV.get(k)}
    variables.update({
        "AGENT_NAME": ENV.get("AGENT_NAME") or "site-doctor",
        "PUBLIC_BASE_URL": f"https://{state['domain']}",
        "PORT": PORT,
        # Logs only the HTTP status of each user-counter ping (no identifiers), so the counter can be checked.
        "MS_TELEMETRY_DEBUG": ENV.get("MS_TELEMETRY_DEBUG") or "1",
    })
    gql("mutation($i: VariableCollectionUpsertInput!) { variableCollectionUpsert(input: $i) }",
        {"i": {"projectId": state["project_id"], "environmentId": state["environment_id"],
               "serviceId": state["service_id"], "variables": variables, "skipDeploys": True}})
    shown = {k: ("***" if k in SECRET_KEYS else v) for k, v in variables.items()}
    print("Variables set:", json.dumps(shown, ensure_ascii=False))
    skipped = [k for k in SECRET_KEYS if not ENV.get(k)]
    if skipped:
        print("Empty in .env (not sent):", ", ".join(skipped))


def upload(state: dict) -> None:
    npx = shutil.which("npx") or shutil.which("npx.cmd")
    if not npx:
        sys.exit("npx not found (install Node.js)")
    env = {**os.environ, "RAILWAY_API_TOKEN": TOKEN}
    env.pop("RAILWAY_TOKEN", None)
    args = ["up", "--project", state["project_id"], "--environment", state["environment_id"],
            "--service", state["service_id"], "--detach", "--yes"]
    print("Uploading code (.env and local files are excluded by .railwayignore) …")
    proc = subprocess.run([npx, "-y", *CLI, *args], cwd=ROOT, env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=900)
    out = "\n".join(l for l in (proc.stdout + proc.stderr).splitlines() if "npm warn" not in l)
    print(scrub(out))
    if proc.returncode != 0:
        sys.exit(f"railway up failed (exit {proc.returncode})")


def deploy() -> None:
    if not TOKEN:
        sys.exit("RAILWAY_API_TOKEN is empty in site-doctor/.env")
    missing = [k for k in ("AGENT_SEED", "GEMINI_API_KEY") if not ENV.get(k)]
    if missing:
        sys.exit(f"missing in .env: {', '.join(missing)}")
    state = ensure_resources()
    send_variables(state)
    upload(state)
    print(f"\nBuild started. Next: python scripts/railway_deploy.py wait   (https://{state['domain']}/api/health)")


def status() -> None:
    state = load_state()
    data = gql("query($p: String!, $s: String!, $e: String!) { deployments(first: 3, input: "
               "{ projectId: $p, serviceId: $s, environmentId: $e }) { edges { node { id status createdAt } } } }",
               {"p": state["project_id"], "s": state["service_id"], "e": state["environment_id"]})
    for edge in data["deployments"]["edges"]:
        n = edge["node"]
        print(n["createdAt"], n["status"], n["id"])


def logs(kind: str = "deploy", limit: int = 60) -> None:
    state = load_state()
    data = gql("query($p: String!, $s: String!, $e: String!) { deployments(first: 1, input: "
               "{ projectId: $p, serviceId: $s, environmentId: $e }) { edges { node { id status } } } }",
               {"p": state["project_id"], "s": state["service_id"], "e": state["environment_id"]})
    node = data["deployments"]["edges"][0]["node"]
    field = "buildLogs" if kind == "build" else "deploymentLogs"
    lines = gql(f"query($d: String!, $n: Int) {{ {field}(deploymentId: $d, limit: $n) {{ timestamp message }} }}",
                {"d": node["id"], "n": limit})[field]
    print(f"deployment {node['id']} {node['status']} ({field})")
    for line in lines:
        print(scrub(f"{line['timestamp'][11:19]} {line['message']}"))


def wait(minutes: float = 20) -> None:
    domain = load_state().get("domain")
    if not domain:
        sys.exit("no domain yet: run deploy first")
    url = f"https://{domain}/api/health"
    deadline = time.time() + minutes * 60
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=10) as resp:
                print(f"UP {url}: {resp.read().decode()}")
                return
        except Exception as exc:  # noqa: BLE001
            print(f"  not yet ({type(exc).__name__}) …", flush=True)
        time.sleep(20)
    sys.exit(f"{url} did not answer within {minutes} min")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    command = sys.argv[1] if len(sys.argv) > 1 else "deploy"
    actions = {"deploy": deploy, "vars": lambda: send_variables(ensure_resources()), "wait": wait, "status": status,
               "logs": logs, "buildlogs": lambda: logs("build")}
    actions[command]()
