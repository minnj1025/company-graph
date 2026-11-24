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
    (folder / "results.jsonl").write_text(json.dumps({"tool": "get_relations", "text": f'{{"rcept_no": "{RECEIPT}"}}'}) + "\n")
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
    assert "terminal" in config["toolsets"]["disabled"]
    assert "재무 역할" in (folder / "work" / ".hermes.md").read_text(encoding="utf-8")


def test_lead_config_has_manager_tools():
    run_id = new_run()
    folder, _ = manager.prepare_child(run_id, "lead")
    config = yaml.safe_load((folder / "config.yaml").read_text(encoding="utf-8"))
    assert config["mcp_servers"]["manager"]["tools"]["include"] == ["dispatch", "dispatch_many"]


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


def test_fact_with_unknown_receipt_is_dropped():
    result = child(new_run("unknown"))
    assert result["status"] == "failed" and result["facts"] == []
    end = ledger.read(runs.log_path("manager"))[-1]
    assert end["dropped"][0]["why"] == "이번 실행의 조회 결과에 없는 접수번호"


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
