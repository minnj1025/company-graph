"""관문(gate): 하네스의 에이전트가 공시 DB를 조회하는 유일한 통로. 설계는 docs/harness/PLAN.md 2-1절, 항목 대응은 FSEC17.md.

지금 서비스의 MCP 서버(company_graph.mcp_server)의 도구를 그대로 쓰고, 그 앞에서 다음을 한다.
- 실행 열쇠(X-Run-Id): 실행기가 runtime/runs/<열쇠>/run.json 을 만들어 둔 실행만 받는다          (① 인터페이스 보안)
- 역할(X-Role): roles.yaml 에 없는 도구 호출은 거절한다. 머리글은 관리자가 설정 파일에 적고 모델은 못 바꾼다 (⑥ 도구 권한 제어)
- 멈춤 파일(runtime/STOP, 실행별 runs/<열쇠>/STOP): 있으면 모든 호출을 거절한다                    (⑯ 킬스위치)
- 호출 수 상한(run.gate_calls)                                                                     (⑮ 자원 고갈 방지)
- 모든 요청을 해시 사슬 기록(runtime/logs/gate.jsonl)에 남기고, 결과 원문은 runs/<열쇠>/results.jsonl 에 둔다 (⑰ 로깅·감사)
- desk_check 도구: 답의 값과 접수번호가 이번 실행의 조회 결과에 있는지 코드로 본다                   (② 환각·오정보 대응)

DB 는 환경 변수 COMPANY_GRAPH_DB_URL(로컬 DB, 읽기 전용 사용자)로 붙는다. 서비스 DB 주소는 넘기지 않는다.
띄우기: uvicorn harness.gate.app:app --port 8100
"""
import contextvars
import json
import os
import re
import secrets
from datetime import date
from pathlib import Path

import yaml

from company_graph import mcp_server, verify, wording

from . import ledger

HERE = Path(__file__).resolve().parent.parent
RUNTIME = Path(os.environ.get("HARNESS_RUNTIME", HERE / "runtime"))
ROLES_FILE = Path(os.environ.get("HARNESS_ROLES", HERE / "roles.yaml"))
RECEIPT = re.compile(r"(?<!\d)(\d{14})(?!\d)")

_run = contextvars.ContextVar("run_id", default="")


def roles() -> dict:
    return yaml.safe_load(ROLES_FILE.read_text(encoding="utf-8"))


def allowed_tools(role: str) -> set[str] | None:
    """역할이 부를 수 있는 도구. 없는 역할이면 None."""
    spec = roles()
    found = spec["roles"].get(role)
    return None if found is None else set(spec.get("common", [])) | set(found.get("tools", []))


def run_dir(run_id: str) -> Path:
    return RUNTIME / "runs" / run_id


def new_run(note: str = "") -> str:
    """실행 하나를 등록하고 열쇠를 돌려준다. 실행기와 시험이 쓴다."""
    run_id = secrets.token_hex(12)
    folder = run_dir(run_id)
    folder.mkdir(parents=True)
    (folder / "run.json").write_text(json.dumps({"run_id": run_id, "note": note}, ensure_ascii=False), encoding="utf-8")
    return run_id


def stop(run_id: str | None = None) -> Path:
    """멈춤 파일을 만든다. run_id 가 없으면 모든 실행을 멈춘다."""
    path = (run_dir(run_id) if run_id else RUNTIME) / "STOP"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("stop", encoding="utf-8")
    return path


def log_path() -> Path:
    return RUNTIME / "logs" / "gate.jsonl"


def _results(run_id: str) -> list[str]:
    path = run_dir(run_id) / "results.jsonl"
    if not path.exists():
        return []
    return [json.loads(line)["text"] for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _calls(run_id: str) -> int:
    path = run_dir(run_id) / "calls"
    return int(path.read_text()) if path.exists() else 0


def _count_call(run_id: str) -> int:
    n = _calls(run_id) + 1
    (run_dir(run_id) / "calls").write_text(str(n))
    return n


# ---------- desk_check: 관문 안의 검사 도구 ----------

def desk_check(answer: str, as_of: str, question: str = "") -> str:
    """답을 내기 전에 부른다. 답에 적은 숫자·날짜·접수번호가 이번 실행의 조회 결과에 있는지, 금지 표현이 없는지 코드로 본다.
    problems 가 비어 있으면 통과다. 걸린 값은 지우거나 '미보유'로 바꾼 뒤 다시 부른다."""
    run_id = _run.get()
    results = _results(run_id)
    seen = set(RECEIPT.findall("\n".join(results)))
    try:
        when = date.fromisoformat(as_of)
    except ValueError:
        when = None
    unknown = sorted({r for r in RECEIPT.findall(answer) if r not in seen})
    values = [v for v in verify.unsupported(answer, results, when, question) if v not in unknown]
    words = wording.flagged(answer, question)
    problems = ([f"조회 결과에 없는 접수번호: {r}" for r in unknown] + [f"조회 결과에서 확인되지 않는 값: {v}" for v in values]
                + [f"쓰지 않는 표현: {w}" for w in words] + ([] if when else [f"as_of 형식이 아님: {as_of}"]))
    return json.dumps({"ok": not problems, "problems": problems, "results_seen": len(results), "receipts_seen": len(seen)},
                      ensure_ascii=False)


mcp_server.server.add_tool(desk_check, name="desk_check", description=desk_check.__doc__)


# ---------- ASGI: 요청을 보고, 넘기거나 거절하고, 기록한다 ----------

async def _send_json(send, status: int, body: dict) -> None:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json; charset=utf-8"), (b"content-length", str(len(data)).encode())]})
    await send({"type": "http.response.body", "body": data})


def _tool_error(message_id, text: str) -> dict:
    """도구 호출을 거절할 때의 답. 프로토콜 오류가 아니라 도구 오류로 돌려 모델이 읽게 한다."""
    return {"jsonrpc": "2.0", "id": message_id, "result": {"content": [{"type": "text", "text": text}], "isError": True}}


async def app(scope, receive, send):
    if scope["type"] == "lifespan":
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return
    if scope["type"] != "http":
        return
    headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
    run_id, role = headers.get("x-run-id", ""), headers.get("x-role", "")
    base = {"run": run_id[:24], "role": role, "method": scope.get("method"), "path": scope.get("path")}

    if scope.get("path") != "/mcp":
        return await _send_json(send, 404, {"error": "path"})
    if (RUNTIME / "STOP").exists() or (run_id and (run_dir(run_id) / "STOP").exists()):
        ledger.append(log_path(), {**base, "decision": "denied", "reason": "stop"})
        return await _send_json(send, 503, {"error": "stopped"})
    if not re.fullmatch(r"[0-9a-f]{24}", run_id) or not (run_dir(run_id) / "run.json").exists():
        ledger.append(log_path(), {**base, "decision": "denied", "reason": "run key"})
        return await _send_json(send, 401, {"error": "run key"})
    tools = allowed_tools(role)
    if tools is None:
        ledger.append(log_path(), {**base, "decision": "denied", "reason": "role"})
        return await _send_json(send, 403, {"error": "role"})

    body = b""
    while True:
        message = await receive()
        body += message.get("body", b"")
        if not message.get("more_body"):
            break
    try:
        payload = json.loads(body) if body else None
    except ValueError:
        payload = None
    if isinstance(payload, list):   # 여러 메시지를 묶은 요청은 받지 않는다 (묶음 속 도구 호출이 검사를 비켜 가지 않게)
        ledger.append(log_path(), {**base, "decision": "denied", "reason": "batch"})
        return await _send_json(send, 400, {"error": "batch"})
    call = payload if isinstance(payload, dict) and payload.get("method") == "tools/call" else None

    if call:
        name = (call.get("params") or {}).get("name", "")
        arguments = (call.get("params") or {}).get("arguments") or {}
        record = {**base, "tool": name, "input": arguments}
        if name not in tools:
            ledger.append(log_path(), {**record, "decision": "denied", "reason": "off role"})
            return await _send_json(send, 200, _tool_error(call.get("id"), f"역할 '{role}' 은(는) {name} 을(를) 부를 수 없습니다. 쓸 수 있는 도구: {', '.join(sorted(tools))}"))
        cap = int(roles().get("run", {}).get("gate_calls", 60))
        if _calls(run_id) >= cap:
            ledger.append(log_path(), {**record, "decision": "denied", "reason": "call cap"})
            return await _send_json(send, 200, _tool_error(call.get("id"), f"이 실행의 조회 수 상한({cap}번)에 닿았습니다. 지금까지의 결과로 답하세요."))
        if (run_dir(run_id) / "INJECT_ERROR").exists():   # 시험용: 관문 오류를 일부러 낸다 (④ 연쇄적 실패 대비 시험)
            _count_call(run_id)
            ledger.append(log_path(), {**record, "decision": "error", "reason": "injected"})
            return await _send_json(send, 200, _tool_error(call.get("id"), "조회에 실패했습니다(시험용 오류)."))
        _count_call(run_id)

    sent = False

    async def replay():
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    start, chunks = None, []

    async def capture(message):
        nonlocal start
        if message["type"] == "http.response.start":
            start = message
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    token = _run.set(run_id)
    try:
        await mcp_server.handle(scope, replay, capture)
    finally:
        _run.reset(token)
    out = b"".join(chunks)

    if call:
        text, failed = "", True
        try:
            result = json.loads(out).get("result") or {}
            text = "".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")
            failed = bool(result.get("isError")) or '"error"' in text[:200]
        except (ValueError, AttributeError):
            pass
        if text and not failed and name != "desk_check":
            path = run_dir(run_id) / "results.jsonl"
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"tool": name, "text": text}, ensure_ascii=False) + "\n")
        ledger.append(log_path(), {**record, "decision": "allowed", "error": failed, "chars": len(text),
                                   "receipts": sorted(set(RECEIPT.findall(text)))[:200] if name != "desk_check" else []})
    else:
        ledger.append(log_path(), {**base, "decision": "passed", "rpc": payload.get("method") if isinstance(payload, dict) else None})

    await send(start or {"type": "http.response.start", "status": 500, "headers": []})
    await send({"type": "http.response.body", "body": out})
