"""The agent files, the tenant file and the database functions have to agree with each other."""
import pathlib
import re
import sys

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import deploy_agent  # noqa: E402
import tenant_vars  # noqa: E402

# Variables Retell fills in by itself.
SYSTEM_VARS = {"current_time", "current_calendar", "call_id", "user_number", "agent_number", "direction"}
# Arguments n8n adds from the signed request, so the model never supplies them.
SERVER_SIDE = {"p_tenant", "p_call_id", "p_now", "p_build_hash", "p_limit", "p_kind", "p_urgency"}

PROMPT = (ROOT / "agent" / "prompt.md").read_text()
BUILT = deploy_agent.build("https://desk.example.test")
TOOLS = {t["name"]: t for t in BUILT["llm"]["general_tools"]}
SQL = "\n".join(f.read_text() for f in sorted((ROOT / "db" / "migrations").glob("*.sql")))


def sql_args(function: str) -> set:
    sig = re.findall(rf"CREATE (?:OR REPLACE )?FUNCTION ops\.{function}\((.*?)\)\s*RETURNS", SQL, re.S)[-1]
    return set(re.findall(r"\b(p_[a-z_]+)\b", sig))


def test_every_prompt_variable_is_supplied_for_every_company():
    for tenant_id in deploy_agent.tenant_ids():
        built = deploy_agent.build("https://desk.example.test", tenant_id)
        used = set(re.findall(r"\{\{\s*([a-z_]+)\s*\}\}", built["llm"]["general_prompt"] + built["llm"]["begin_message"]))
        supplied = set(built["llm"]["default_dynamic_variables"]) | SYSTEM_VARS
        assert used - supplied == set(), tenant_id


def test_dynamic_variables_are_all_strings():
    for tenant_id in deploy_agent.tenant_ids():
        for k, v in deploy_agent.build("https://desk.example.test", tenant_id)["llm"]["default_dynamic_variables"].items():
            assert isinstance(v, str) and v.strip(), (tenant_id, k)


def test_each_company_has_its_own_script_on_the_same_tools():
    a, b = (deploy_agent.build("https://desk.example.test", t) for t in ("brasswick", "wrenlow"))
    assert a["llm"]["general_prompt"] != b["llm"]["general_prompt"]
    assert "legal advice" in b["llm"]["general_prompt"] and "legal advice" not in a["llm"]["general_prompt"]
    assert [t["name"] for t in a["llm"]["general_tools"]] == [t["name"] for t in b["llm"]["general_tools"]]
    assert {t.get("url") for t in a["llm"]["general_tools"]} == {t.get("url") for t in b["llm"]["general_tools"]}
    assert a["agent"]["agent_name"] != b["agent"]["agent_name"]


def test_tenant_facts_read_naturally():
    v = tenant_vars.dynamic_variables(tenant_vars.load(ROOT / "tenants" / "brasswick.yaml"))
    assert v["hours_summary"] == "Monday to Friday 8 am to 6 pm, Saturday 8 am to 2 pm, closed Sunday, closed December 25th (Christmas Day) and January 1st (New Year's Day)"
    assert v["price_list"].startswith("diagnostic visit $89 (waived if you go ahead with the repair); ")
    assert v["system_timezone"] == "America/New_York"


def test_prompt_and_tools_name_the_same_tools():
    in_prompt = set(re.findall(r"`([a-z_]+)`", PROMPT)) - {"say", "ok", "slot_id"}
    custom = {n for n, t in TOOLS.items() if t["type"] == "custom"}
    assert in_prompt == custom


def test_each_tool_matches_its_database_function():
    mapping = {
        "check_service_area": "check_service_area", "get_open_slots": "get_open_slots",
        "book_visit": "book_visit", "find_booking": "find_booking",
        "reschedule_visit": "reschedule_visit", "cancel_visit": "cancel_visit",
        "page_on_call": "create_callback", "take_message": "create_callback",
        "request_callback": "request_callback",
    }
    assert set(mapping) == {n for n, t in TOOLS.items() if t["type"] == "custom"}
    for tool, function in mapping.items():
        params = {"p_" + p for p in TOOLS[tool]["parameters"]["properties"]}
        if tool == "get_open_slots":
            params.discard("p_job_type")        # logged with the tool call, not used to pick slots
        assert params <= sql_args(function), (tool, params - sql_args(function))
        assert sql_args(function) - params <= SERVER_SIDE, (tool, sql_args(function) - params)


def test_tools_are_shaped_the_way_retell_expects():
    for name, t in TOOLS.items():
        assert re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name)
        if t["type"] != "custom":
            continue
        assert t["url"] == "https://desk.example.test/webhook/retell/tool"
        assert t["parameters"]["type"] == "object"
        assert set(t["parameters"]["required"]) <= set(t["parameters"]["properties"])
        assert 1000 <= t["timeout_ms"] <= 600000 and 0 <= t["max_retry"] <= 5


def test_only_idempotent_tools_are_retried():
    retried = {n for n, t in TOOLS.items() if t.get("max_retry", 0) > 0}
    assert retried == {"book_visit", "reschedule_visit", "cancel_visit", "page_on_call", "take_message",
                       "request_callback"}


def test_post_call_fields_are_valid():
    fields = BUILT["agent"]["post_call_analysis_data"]
    assert len({f["name"] for f in fields}) == len(fields)
    for f in fields:
        assert f["type"] in ("string", "enum", "boolean", "number") and f["description"]
        if f["type"] == "enum":
            assert len(f["choices"]) >= 2


def test_public_line_limits():
    a = BUILT["agent"]
    assert 60000 <= a["max_call_duration_ms"] <= 600000
    assert a["end_call_after_silence_ms"] >= 10000
    tenant = yaml.safe_load((ROOT / "tenants" / "brasswick.yaml").read_text())
    assert a["max_call_duration_ms"] == tenant["limits"]["max_call_seconds"] * 1000


def test_voice_settings_reach_the_agent_and_a_company_can_override_them(monkeypatch):
    real = yaml.safe_load

    def with_voice(text):
        doc = real(text)
        if isinstance(doc, dict) and "voice_id" in doc and "model" in doc:
            doc["voice"] = {"enable_backchannel": True, "responsiveness": 0.9}
        if isinstance(doc, dict) and doc.get("id") == "wrenlow":
            doc["agent"]["voice"] = {"responsiveness": 0.7}
        return doc

    monkeypatch.setattr(deploy_agent.yaml, "safe_load", with_voice)
    monkeypatch.setattr(tenant_vars.yaml, "safe_load", with_voice)
    a, b = (deploy_agent.build("https://desk.example.test", t)["agent"] for t in ("brasswick", "wrenlow"))
    assert a["enable_backchannel"] is True and a["responsiveness"] == 0.9
    assert b["enable_backchannel"] is True and b["responsiveness"] == 0.7


def test_the_agent_gives_a_name_and_owns_up_to_being_an_ai():
    for tenant_id in deploy_agent.tenant_ids():
        llm = deploy_agent.build("https://desk.example.test", tenant_id)["llm"]
        name = llm["default_dynamic_variables"]["front_desk_name"]
        assert name and llm["default_dynamic_variables"]["greeting"].endswith(f"this is {name}.")
        assert "say you're an AI assistant" in llm["general_prompt"]
        assert "made-up" in llm["default_dynamic_variables"]["demo_notice"]


def test_no_secrets_in_the_payload():
    text = str(BUILT)
    assert "RETELL_API_KEY" not in text and "Bearer" not in text
