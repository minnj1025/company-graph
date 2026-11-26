"""관문 시험. 모델을 부르지 않는다(무료). FSEC17.md 의 '확인' 칸 중 ①④⑥⑮⑯⑰ 과 ② 의 일부.

DB 가 필요한 시험(실제 조회, desk_check)은 COMPANY_GRAPH_DB_URL 의 로컬 DB 가 열려 있을 때만 돈다.
"""
import asyncio
import json

import httpx
import pytest

from harness.gate import app as gate
from harness import runs
from harness.gate import ledger

ACCEPT = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


@pytest.fixture(autouse=True)
def runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(runs, "RUNTIME", tmp_path)
    return tmp_path


def post(run_id: str, role: str, message: dict | list) -> httpx.Response:
    async def go():
        transport = httpx.ASGITransport(app=gate.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gate") as client:
            return await client.post("/mcp", headers={**ACCEPT, "x-run-id": run_id, "x-role": role}, json=message)
    return asyncio.run(go())


def call(run_id: str, role: str, tool: str, arguments: dict | None = None) -> dict:
    response = post(run_id, role, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments or {}}})
    assert response.status_code == 200, response.text
    return response.json()["result"]


def text(result: dict) -> str:
    return "".join(c.get("text", "") for c in result["content"])


def db_ready() -> bool:
    try:
        from company_graph.db import session
        from sqlalchemy import text as sql
        with session() as db:
            db.execute(sql("select 1"))
        return True
    except Exception:
        return False


# ① 인터페이스 보안: 실행 열쇠
def test_rejects_missing_and_unknown_run_key():
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    assert post("", "relations", message).status_code == 401
    assert post("0" * 24, "relations", message).status_code == 401   # 형식은 맞지만 등록되지 않은 열쇠
    lines = ledger.read(gate.log_path())
    assert [line["reason"] for line in lines] == ["run key", "run key"]


def test_rejects_unknown_role():
    run_id = runs.new_run()
    assert post(run_id, "admin", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code == 403


def test_rejects_batched_messages():
    run_id = runs.new_run()
    batch = [{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_relations", "arguments": {}}}]
    assert post(run_id, "financials", batch).status_code == 400


# ⑥ 도구 권한 제어: 역할 밖 도구는 거절하고 기록한다
def test_off_role_tool_is_denied_and_logged():
    run_id = runs.new_run()
    result = call(run_id, "financials", "get_relations", {"company_id": 1})
    assert result["isError"] is True
    assert "get_relations" in text(result)
    last = ledger.read(gate.log_path())[-1]
    assert (last["decision"], last["reason"], last["tool"], last["role"]) == ("denied", "off role", "get_relations", "financials")


def test_lead_cannot_query_directly():
    run_id = runs.new_run()
    assert call(run_id, "lead", "get_financials", {"company_id": 1})["isError"] is True


def test_role_tools_come_from_registry():
    assert runs.allowed_tools("financials") >= {"get_financials", "find_company", "get_coverage"}
    assert "get_relations" not in runs.allowed_tools("financials")
    assert runs.allowed_tools("nobody") is None


# ⑯ 킬스위치: 멈춤 파일이 있으면 모두 거절
def test_stop_file_blocks_everything():
    run_id = runs.new_run()
    other = runs.new_run()
    runs.stop(run_id)
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    assert post(run_id, "relations", message).status_code == 503
    runs.stop()
    assert post(other, "relations", message).status_code == 503
    assert ledger.read(gate.log_path())[-1]["reason"] == "stop"


# ⑮ 자원 고갈 방지: 호출 수 상한
def test_call_cap(monkeypatch):
    spec = runs.roles()
    spec["run"]["gate_calls"] = 2
    monkeypatch.setattr(runs, "roles", lambda: spec)
    run_id = runs.new_run()
    (runs.run_dir(run_id) / "INJECT_ERROR").write_text("1")   # DB 없이 세려고 시험용 오류로 돌린다
    for _ in range(2):
        assert "시험용 오류" in text(call(run_id, "relations", "get_relations", {"company_id": 1}))
    assert "상한" in text(call(run_id, "relations", "get_relations", {"company_id": 1}))
    assert ledger.read(gate.log_path())[-1]["reason"] == "call cap"


# ④ 연쇄적 실패 대비: 관문 오류는 도구 오류로 돌아가고 기록된다(자식이 gaps 에 '조회실패'로 적을 수 있게)
def test_injected_error_is_a_tool_error():
    run_id = runs.new_run()
    (runs.run_dir(run_id) / "INJECT_ERROR").write_text("1")
    result = call(run_id, "relations", "find_company", {"name": "기아"})
    assert result["isError"] is True
    assert ledger.read(gate.log_path())[-1]["decision"] == "error"


# ⑰ 로깅·감사: 기록 한 줄을 고치면 찾는다
def test_ledger_finds_edited_line(tmp_path):
    path = tmp_path / "log.jsonl"
    for n in range(4):
        ledger.append(path, {"n": n})
    assert ledger.verify(path) == []
    lines = path.read_text(encoding="utf-8").splitlines()
    edited = json.loads(lines[1])
    edited["n"] = 99
    lines[1] = json.dumps(edited)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert ledger.verify(path) == [2]


def test_ledger_finds_deleted_line(tmp_path):
    path = tmp_path / "log.jsonl"
    for n in range(4):
        ledger.append(path, {"n": n})
    lines = path.read_text(encoding="utf-8").splitlines()
    path.write_text("\n".join(lines[:1] + lines[2:]) + "\n", encoding="utf-8")
    assert ledger.verify(path) == [2]


def test_ledger_keeps_chaining_past_64kb_of_korean(tmp_path):
    # 2단계 P39 에서 기록이 64KB 를 넘자 끝 64KB 의 첫 바이트가 한글 글자 가운데에 걸려 관문이 500 을 냈다
    path = tmp_path / "log.jsonl"
    for n in range(40):
        ledger.append(path, {"n": n, "note": "한글 기록 " * 200})
    assert path.stat().st_size > 65536
    for shift in range(3):   # 자르는 자리가 3바이트 글자의 어느 바이트에 걸리든
        ledger.append(path, {"n": 100 + shift, "note": "가" * (shift + 1)})
    assert ledger.verify(path) == []


# 실제 조회와 desk_check (로컬 DB 가 있을 때)
@pytest.mark.skipif(not db_ready(), reason="로컬 DB 가 없음")
def test_allowed_call_is_recorded_and_desk_check_uses_it():
    run_id = runs.new_run()
    found = json.loads(text(call(run_id, "relations", "find_company", {"name": "기아"})))
    assert "error" not in found
    last = ledger.read(gate.log_path())[-1]
    assert (last["decision"], last["tool"], last["error"]) == ("allowed", "find_company", False)
    assert (runs.gate_dir(run_id) / "results.jsonl").exists()

    made_up = "기아의 최대주주 지분은 33.88%입니다(접수번호 20991231000001)."
    checked = json.loads(text(call(run_id, "lead", "desk_check", {"answer": made_up, "as_of": "2026-11-24"})))
    assert checked["ok"] is False
    assert any("20991231000001" in p for p in checked["problems"])
    assert ledger.verify(gate.log_path()) == []


# ⑬ 인적 승인체계: 승인 표시가 붙은 도구는 승인 파일이 있어야 진행한다
def test_approval_tool_waits_for_approval(monkeypatch):
    spec = runs.roles()
    spec["approval"] = ["get_filings"]
    monkeypatch.setattr(runs, "roles", lambda: spec)
    run_id = runs.new_run()
    (runs.run_dir(run_id) / "INJECT_ERROR").write_text("1")   # 승인 뒤에는 DB 없이 시험용 오류로 끝나게
    held = call(run_id, "relations", "get_filings", {"company_id": 1})
    assert "승인" in text(held)
    assert list((runs.gate_dir(run_id) / "approvals").glob("*-get_filings.json"))
    (runs.run_dir(run_id) / "approved").mkdir()
    (runs.run_dir(run_id) / "approved" / "get_filings").write_text("ok")
    assert "시험용 오류" in text(call(run_id, "relations", "get_filings", {"company_id": 1}))


# ⑭ 인적 개입 과부하 방지: 승인 요청이 한 실행에서 3번을 넘으면 실행을 멈춘다
def test_too_many_approval_requests_stop_the_run(monkeypatch):
    spec = runs.roles()
    spec["approval"] = ["get_filings"]
    monkeypatch.setattr(runs, "roles", lambda: spec)
    run_id = runs.new_run()
    for _ in range(4):
        call(run_id, "relations", "get_filings", {"company_id": 1})
    assert runs.stopped(run_id)
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    assert post(run_id, "relations", message).status_code == 503
