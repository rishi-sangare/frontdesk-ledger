"""Build the Retell agent from the files in agent/ and push it with the Retell API.

    python scripts/deploy_agent.py --dry-run     print what would be sent, send nothing
    python scripts/deploy_agent.py               create or update the agent (draft)
    python scripts/deploy_agent.py --publish     also publish the new version

Needs RETELL_API_KEY and WEBHOOK_BASE_URL in the environment (not for --dry-run).
The ids Retell returns are kept in agent/.deployed.json, which is not committed.
"""
import argparse
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import urllib.error
import urllib.request

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import tenant_vars  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
AGENT = ROOT / "agent"
STATE = AGENT / ".deployed.json"
API = "https://api.retellai.com"


def build_hash() -> str:
    """The git commit if the agent files are committed, else a hash of their contents."""
    files = sorted(p for p in AGENT.iterdir() if p.suffix in (".md", ".yaml"))
    digest = hashlib.sha256(b"".join(p.read_bytes() for p in files)).hexdigest()[:12]
    try:
        dirty = subprocess.run(["git", "status", "--porcelain", "agent"], cwd=ROOT, capture_output=True,
                               text=True, check=True).stdout.strip()
        commit = subprocess.run(["git", "rev-parse", "--short=12", "HEAD"], cwd=ROOT, capture_output=True,
                                text=True, check=True).stdout.strip()
        return commit if not dirty else f"dirty-{digest}"
    except (subprocess.CalledProcessError, FileNotFoundError):
        return f"nogit-{digest}"


def build_tools(webhook_base: str) -> list:
    spec = yaml.safe_load((AGENT / "tools.yaml").read_text())
    tools = []
    for t in spec["tools"]:
        tool = dict(spec["defaults"])
        tool.update({k: v for k, v in t.items() if k not in ("parameters", "required")})
        tool["type"] = "custom"
        # One address for every tool. The workflow reads the tool name from the signed body.
        tool["url"] = f"{webhook_base.rstrip('/')}/webhook/retell/tool"
        tool["description"] = " ".join(t["description"].split())
        tool["parameters"] = {"type": "object", "properties": t["parameters"], "required": t.get("required", [])}
        tools.append(tool)
    tools.append({"type": "end_call", "name": "end_call",
                  "description": "End the call after saying goodbye, when the caller has nothing else."})
    return tools


def build(webhook_base: str) -> dict:
    settings = yaml.safe_load((AGENT / "settings.yaml").read_text())
    tenant = tenant_vars.load(ROOT / "tenants" / f"{settings['default_tenant']}.yaml")
    variables = tenant_vars.dynamic_variables(tenant)
    variables["build_hash"] = build_hash()
    llm = {
        "general_prompt": (AGENT / "prompt.md").read_text(),
        "general_tools": build_tools(webhook_base),
        "model_config": settings["model"],
        "start_speaker": settings["start_speaker"],
        "begin_message": settings["begin_message"],
        # Used only when the inbound gate did not answer, so a dead n8n gives a degraded
        # call with correct company facts instead of a broken one.
        "default_dynamic_variables": variables,
    }
    agent = {
        "agent_name": settings["agent_name"],
        "language": settings["language"],
        "voice_id": settings["voice_id"],
        "webhook_url": f"{webhook_base.rstrip('/')}/webhook/retell/events",
        "webhook_events": settings["webhook_events"],
        "max_call_duration_ms": settings["max_call_duration_ms"],
        "end_call_after_silence_ms": settings["end_call_after_silence_ms"],
        "data_storage_setting": settings["data_storage_setting"],
        "post_call_analysis_model": settings["post_call_analysis_model"],
        "post_call_analysis_data": yaml.safe_load((AGENT / "analysis.yaml").read_text())["fields"],
    }
    return {"llm": llm, "agent": agent, "build_hash": variables["build_hash"]}


def call(method: str, path: str, body=None) -> dict:
    req = urllib.request.Request(
        API + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {os.environ['RETELL_API_KEY']}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raise SystemExit(f"Retell said {e.code} for {method} {path}: {e.read().decode()[:600]}")


def remember_in_env(values: dict) -> None:
    """The service that starts browser calls reads the agent id from .env."""
    env = ROOT / ".env"
    if not env.exists():
        return
    lines = env.read_text().splitlines()
    for key, value in values.items():
        for i, line in enumerate(lines):
            if line.startswith(key + "="):
                lines[i] = f"{key}={value}"
                break
        else:
            lines.append(f"{key}={value}")
    env.write_text("\n".join(lines) + "\n")


def deploy(payload: dict, publish: bool) -> dict:
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    if "llm_id" not in state:
        state["llm_id"] = call("POST", "/create-retell-llm", payload["llm"])["llm_id"]
        agent_body = dict(payload["agent"], response_engine={"type": "retell-llm", "llm_id": state["llm_id"]})
        state["agent_id"] = call("POST", "/create-agent", agent_body)["agent_id"]
        print("created agent", state["agent_id"])
    else:
        call("PATCH", f"/update-retell-llm/{state['llm_id']}", payload["llm"])
        call("PATCH", f"/update-agent/{state['agent_id']}", payload["agent"])
        print("updated agent", state["agent_id"])
    state["build_hash"] = payload["build_hash"]
    STATE.write_text(json.dumps(state, indent=2) + "\n")
    remember_in_env({"RETELL_AGENT_ID": state["agent_id"], "BUILD_HASH": state["build_hash"]})
    if publish:
        call("POST", f"/publish-agent-version/{state['agent_id']}")
        print("published", payload["build_hash"])
    return state


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--publish", action="store_true")
    args = ap.parse_args()
    base = os.environ.get("WEBHOOK_BASE_URL") or ("https://example.invalid" if args.dry_run else None)
    if not base:
        raise SystemExit("WEBHOOK_BASE_URL is not set")
    built = build(base)
    if args.dry_run:
        print(json.dumps(built, indent=2))
    else:
        if not os.environ.get("RETELL_API_KEY"):
            raise SystemExit("RETELL_API_KEY is not set")
        deploy(built, args.publish)
