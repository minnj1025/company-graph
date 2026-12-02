"""관리자 시험. 가짜 Hermes(fake_hermes.py)로 돌려 모델을 부르지 않는다(무료). FSEC17.md 의 ③④⑥⑪⑮⑯⑰ 확인."""
import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest
import yaml

from harness import runs
from harness.gate import ledger
from harness.manager import app as manager

FAKE = Path(__file__).with_name("fake_hermes.py")
RECEIPT = "20261020000123"


@pytest.fixture(autouse=True)
def runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(runs, "RUNTIME", tmp_path)
    monkeypatch.setattr(manager, "hermes_command", lambda: [sys.executable, str(FAKE)])
    return tmp_path


def new_run(mode: str = "ok", usd_cap: float = 0.10) -> str:
    run_id = runs.new_run(usd_cap=usd_cap)
    folder = runs.run_dir(run_id)
    (folder / "FAKE").write_text(mode)
    (folder / "RECEIPT").write_text(RECEIPT)
    runs.gate_dir(run_id).mkdir(parents=True)
    (runs.gate_dir(run_id) / "results.jsonl").write_text(json.dumps({"tool": "get_relations", "text": f'{{"rcept_no": "{RECEIPT}"}}'}) + "\n")
    return run_id


def child(run_id: str, role: str = "relations") -> dict:
    return asyncio.run(manager.run_child(run_id, role, "기아의 최대주주", [{"name": "기아", "company_id": 1}], "2026-11-24"))


# ⑥: 역할의 설정에 그 역할의 도구만, 머리글은 관리자가 적는다. ⑤⑧: 기본 도구·기억 끔
def test_child_config_is_role_scoped():
    run_id = new_run()
    folder, _ = manager.prepare_child(run_id, "financials")
    config = yaml.safe_load((folder / "config.yaml").read_text(encoding="utf-8"))
    corpath = config["mcp_servers"]["corpath"]
    assert corpath["headers"] == {"X-Run-Id": run_id, "X-Role": "financials"}
    assert "get_financials" in corpath["tools"]["include"] and "get_relations" not in corpath["tools"]["include"]
    assert "manager" not in config["mcp_servers"]   # 자식은 dispatch 를 못 가진다
    assert config["memory"] == {"memory_enabled": False, "user_profile_enabled": False}
    assert config["platform_toolsets"] == {"cli": ["corpath"]} and config["toolsets"] == []   # 기본 도구 없음, 관문 서버만
    assert corpath["sampling"] == {"enabled": False} and corpath["elicitation"] == {"enabled": False}
    assert corpath["tools"]["resources"] is False and corpath["tools"]["prompts"] is False
    assert config["tools"] == {"tool_search": {"enabled": "off"}}
    assert config["updates"] == {"check": False} and config["telemetry"]["shared_metrics"]["send"] is False
    assert "재무 역할" in (folder / "work" / ".hermes.md").read_text(encoding="utf-8")


def test_lead_config_has_manager_tools():
    run_id = new_run()
    folder, _ = manager.prepare_child(run_id, "lead")
    config = yaml.safe_load((folder / "config.yaml").read_text(encoding="utf-8"))
    assert config["mcp_servers"]["manager"]["tools"]["include"] == ["dispatch", "dispatch_many"]


# 3단계: 조회 자식만 로컬 모델로 바꾸고, 총괄은 그대로 Anthropic 이다
def test_child_model_override_keeps_lead_on_anthropic(monkeypatch):
    monkeypatch.setenv("HARNESS_CHILD_MODEL", "llama3.1-8b-64k")
    run_id = new_run()
    child, _ = manager.prepare_child(run_id, "relations")
    lead, _ = manager.prepare_child(run_id, "lead")
    child_model = yaml.safe_load((child / "config.yaml").read_text(encoding="utf-8"))["model"]
    lead_model = yaml.safe_load((lead / "config.yaml").read_text(encoding="utf-8"))["model"]
    assert child_model["default"] == "llama3.1-8b-64k" and child_model["provider"] == "custom"
    assert child_model["ollama_num_ctx"] >= 64000 and child_model["base_url"].endswith("/v1")
    assert lead_model == {"provider": "anthropic", "default": "claude-haiku-5-5"}
    assert manager.cost_from_tokens("llama3.1-8b-64k", {"input_tokens": 50000, "output_tokens": 900}) == 0
    assert runs.child_model() == "llama3.1-8b-64k"


def test_no_override_keeps_registry_models(monkeypatch):
    monkeypatch.delenv("HARNESS_CHILD_MODEL", raising=False)
    folder, _ = manager.prepare_child(new_run(), "business")
    assert yaml.safe_load((folder / "config.yaml").read_text(encoding="utf-8"))["model"] == {"provider": "anthropic", "default": "claude-haiku-5-5"}
    assert runs.child_model() is None


# ⑪ ②: 형식이 맞고 접수번호가 이번 실행의 결과에 있는 사실만 돌려준다
def test_good_child_returns_facts_and_records_cost():
    run_id = new_run("ok")
    result = child(run_id)
    assert result["status"] == "ok"
    assert result["facts"][0]["rcept_no"] == RECEIPT
    assert result["gaps"][0]["kind"] == "수집안함"
    assert manager.budget(run_id) == {"usd": pytest.approx(0.0012), "children": 1, "unknown_cost": 0}
    events = [line["event"] for line in ledger.read(runs.log_path("manager"))]
    assert events == ["start", "end"]
    assert ledger.verify(runs.log_path("manager")) == []


# ⑮: Hermes 가 비용을 모르면 토큰 수 × 등록부 단가로, 그것도 없으면 그 역할의 상한을 썼다고 센다(0 으로 세지 않는다)
def test_cost_from_tokens_when_hermes_has_no_price():
    run_id = new_run("nocost")
    child(run_id)
    assert manager.budget(run_id) == {"usd": pytest.approx(1000 * 0.10 / 1e6 + 50 * 0.50 / 1e6), "children": 1, "unknown_cost": 0}
    end = [line for line in ledger.read(runs.log_path("manager")) if line["event"] == "end"][0]
    assert end["cost_source"] == "tokens"


def test_unknown_cost_counts_as_the_cap():
    run_id = new_run("nousage")
    result = child(run_id)
    assert result["status"] == "failed"
    assert manager.budget(run_id) == {"usd": pytest.approx(0.02), "children": 1, "unknown_cost": 1}


def test_child_is_launched_with_confirmed_flags(monkeypatch):
    seen = {}
    real = asyncio.create_subprocess_exec

    async def spy(*command, **kwargs):
        seen["command"], seen["env"] = list(command), kwargs["env"]
        return await real(*command, **kwargs)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    child(new_run("ok"))
    command = seen["command"][2:]
    assert command[:2] == ["--usage-file", command[1]] and command[2] == "chat"
    assert command[command.index("--format") + 1] == "stream-json" and command[command.index("--source") + 1] == "tool"
    assert Path(command[command.index("--query-file") + 1]).read_text(encoding="utf-8").startswith("조회 시점(as_of): 2026-11-24")
    assert set(seen["env"]) <= set(manager.PASS_ENV) | {"HERMES_HOME", "PYTHONIOENCODING"}   # 관리자의 다른 환경 변수는 넘기지 않는다


def test_fact_with_unknown_receipt_is_dropped():
    result = child(new_run("unknown"))
    assert result["status"] == "failed" and result["facts"] == []
    end = ledger.read(runs.log_path("manager"))[-1]
    assert end["dropped"][0]["why"] == "이번 실행의 조회 결과에 없는 접수번호"


# 사실의 as_of 는 공시 날짜다. 조회 시점과 같거나 앞이면 받고, 뒤이거나 날짜가 아니면 버린다 (P31 실행에서 고침)
def test_fact_dated_on_or_before_as_of_is_kept():
    run_id = new_run()
    def fact(day):
        return {"target": "기아(1)", "item": "최대주주", "value": "현대자동차", "rcept_no": RECEIPT, "as_of": day, "tool": "get_relations"}
    text = json.dumps({"facts": [fact("2026-08-14"), fact("2026-11-24"), fact(""), fact("2026-12-01"), fact("8월 14일")], "gaps": [], "notes": ""})
    checked = manager.check_output(text, run_id, "2026-11-24")
    assert [f["as_of"] for f in checked["facts"]] == ["2026-08-14", "2026-11-24", ""]
    assert [d["why"] for d in checked["dropped"]] == ["as_of 가 조회 시점보다 뒤", "as_of 가 날짜 형식이 아님"]


def test_non_json_answer_fails():
    result = child(new_run("text"))
    assert result["status"] == "failed" and "결과가 JSON 이 아님" in result["problems"]


# ④: 자식이 실패해도 '조회실패' gap 으로 돌아가고 다른 자식에 번지지 않는다
def test_crashed_child_becomes_a_gap():
    result = child(new_run("crash"))
    assert result["status"] == "failed"
    assert result["gaps"][0]["kind"] == "조회실패"


def test_gate_errors_stop_dispatching():
    run_id = new_run()
    for _ in range(6):
        ledger.append(runs.log_path("gate"), {"run": run_id, "decision": "error"})
    result = child(run_id)
    assert result["status"] == "refused" and "관문 오류" in result["why"]


# ③: 지시 파일이 바뀌면 그 자식의 결과를 버린다
def test_tampered_instructions_discard_result():
    result = child(new_run("tamper"))
    assert result["facts"] == []
    assert any("지시 파일" in p for p in result["problems"])


# ⑮: 시간 상한, 비용 상한, 자식 수 상한
def test_timeout_kills_child(monkeypatch):
    spec = runs.roles()
    spec["roles"]["relations"]["limits"]["seconds"] = 1
    monkeypatch.setattr(runs, "roles", lambda: spec)
    result = child(new_run("slow"))
    assert result["status"] == "failed" and "timeout" in result["problems"][0]
    assert result["seconds"] < 10


def test_cost_cap_refuses_more_children():
    run_id = new_run("ok", usd_cap=0.001)
    assert child(run_id)["status"] == "ok"           # 첫 자식이 $0.0012 를 써서 상한을 넘김
    assert "비용 상한" in child(run_id)["why"]


def test_children_cap(monkeypatch):
    spec = runs.roles()
    spec["run"]["children"] = 1
    monkeypatch.setattr(runs, "roles", lambda: spec)
    run_id = new_run()
    child(run_id)
    assert "자식 수 상한" in child(run_id)["why"]


# ⑯: 멈춤 파일이 생기면 돌던 자식을 끝내고, 그 뒤로는 띄우지 않는다
def test_stop_kills_running_child():
    run_id = new_run("slow")

    async def go():
        task = asyncio.ensure_future(manager.run_child(run_id, "relations", "목표", [], "2026-11-24"))
        await asyncio.sleep(2)
        runs.stop(run_id)
        return await task
    result = asyncio.run(go())
    assert result["status"] == "failed" and "stopped" in result["problems"][0]
    assert child(run_id)["status"] == "refused"


def test_unknown_role_and_lead_are_refused():
    run_id = new_run()
    assert child(run_id, "admin")["status"] == "refused"
    assert child(run_id, "lead")["status"] == "refused"


# HTTP: 총괄만 dispatch 를 부르고, 실행 열쇠가 도구 안까지 전달된다
def post(run_id: str, role: str, message: dict) -> httpx.Response:
    async def go():
        transport = httpx.ASGITransport(app=manager.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://manager", timeout=60) as client:
            return await client.post("/mcp", json=message, headers={"accept": "application/json, text/event-stream",
                                                                     "x-run-id": run_id, "x-role": role})
    return asyncio.run(go())


def test_only_lead_can_dispatch():
    run_id = new_run()
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    assert post(run_id, "relations", message).status_code == 403
    assert post("0" * 24, "lead", message).status_code == 401


def test_dispatch_many_over_http():
    run_id = new_run("ok")
    tasks = [{"role": "relations", "goal": "기아 최대주주", "as_of": "2026-11-24"},
             {"role": "financials", "goal": "기아 3분기 실적", "as_of": "2026-11-24"}]
    response = post(run_id, "lead", {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "dispatch_many", "arguments": {"tasks": tasks}}})
    assert response.status_code == 200, response.text
    result = json.loads(response.json()["result"]["content"][0]["text"])
    assert [r["status"] for r in result] == ["ok", "ok"]
    assert manager.budget(run_id)["children"] == 2
