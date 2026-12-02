"""관리자(manager): 총괄 에이전트에게 dispatch·dispatch_many 도구를 주고, 그 뒤에서 역할별 자식 에이전트를 띄운다. 설계는 docs/harness/PLAN.md 2-1절.

자식 하나를 띄우는 순서
1. 멈춤 파일, 실행의 비용 상한, 자식 수 상한, 관문 오류 누적을 본다                       (⑮ ⑯ ④)
2. runtime/runs/<열쇠>/children/<n>/ 에 새 Hermes 작업 폴더를 만들고 역할의 설정을 적는다:
   기본 도구 끔, 기억 끔, 그 역할의 도구만 include, 관문 머리글에 X-Run-Id 와 X-Role      (⑤ ⑥ ⑧ ⑨)
   지시 파일(.hermes.md = 공통 규칙 + 역할 지시문 + 결과 형식)을 쓰고 해시를 적는다       (③)
3. `hermes --usage-file … chat --query-file … --oneshot --format stream-json` 을 시간 제한 안에서 돌린다. 멈춤 파일이 생기거나 끝나면
   그 작업 폴더의 Hermes 프로세스(게이트웨이 데몬 포함)를 모두 끝낸다
4. 마지막 답의 JSON(facts, gaps, notes)을 형식 검사하고, facts 의 접수번호가 이번 실행의 관문 결과에 없으면 버린다 (⑪ ②)
5. 비용을 누적하고, 모든 것을 해시 사슬 기록(runtime/logs/manager.jsonl)에 남긴다          (⑮ ⑰)

[확인 11-25] 는 v0.23.3 이미지 안의 소스와 --help 로 확인한 것이다(어느 파일인지 그 자리에 적었다).
띄우기: uvicorn harness.manager.app:app --port 8200
"""
import asyncio
import contextvars
import hashlib
import json
import os
import re
import shlex
import sys
import time
from pathlib import Path
from typing import Annotated

import yaml
from mcp.server.mcpserver import MCPServer
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from pydantic import Field

from .. import runs
from ..gate import ledger

PROMPTS = runs.HERE / "prompts"
GATE_URL = os.environ.get("HARNESS_GATE_URL", "http://gate:8100/mcp")
MANAGER_URL = os.environ.get("HARNESS_MANAGER_URL", "http://manager:8200/mcp")
KINDS = {"공시없음", "수집안함", "조회실패"}
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
PASS_ENV = ("ANTHROPIC_API_KEY", "PATH", "SYSTEMROOT", "TEMP", "TMP", "HOME", "USERPROFILE", "LANG")   # 자식에게 넘기는 환경 변수는 이것뿐

_run = contextvars.ContextVar("run_id", default="")


def log(record: dict) -> dict:
    return ledger.append(runs.log_path("manager"), record)


def hermes_command() -> list[str]:
    return shlex.split(os.environ.get("HARNESS_HERMES", "hermes"), posix=os.name != "nt")


# ---------- 역할의 Hermes 설정 ----------

def instructions(role: str) -> str:
    spec = runs.roles()["roles"][role]
    parts = [PROMPTS / "common.md", runs.HERE / spec["prompt"]]
    if role != "lead":
        parts.append(PROMPTS / "child_output.md")
    return "\n\n".join(p.read_text(encoding="utf-8").strip() for p in parts) + "\n"


def hermes_config(run_id: str, role: str) -> dict:
    """역할 하나의 Hermes 설정. 키마다 확인한 곳(이미지 안의 소스 파일)을 적었다."""
    spec = runs.roles()
    found = spec["roles"][role]
    tools = sorted(set(spec.get("common", [])) | set(found["tools"]))
    headers = {"X-Run-Id": run_id, "X-Role": role}
    servers = {"corpath": {"url": GATE_URL, "headers": headers, "timeout": 60,
                           "tools": {"include": [t for t in tools if t not in ("dispatch", "dispatch_many")]}}}
    if role == "lead":
        servers["manager"] = {"url": MANAGER_URL, "headers": headers, "timeout": 240, "tools": {"include": ["dispatch", "dispatch_many"]}}
    for server in servers.values():
        # [확인 11-25, tools/mcp_tool_server_run.py] 서버가 모델 호출(sampling)이나 입력(elicitation)을 거꾸로 요청하지 못하게 한다
        server.update({"sampling": {"enabled": False}, "elicitation": {"enabled": False}})
        # [확인 11-25, tools/mcp_tool_registration.py] Hermes 가 서버마다 만들어 붙이는 도움 도구(list_resources 등 4개)를 끈다
        server["tools"].update({"resources": False, "prompts": False})
    return {
        # [확인 11-25, hermes_cli/model_switch.py] model.default 와 model.provider.
        # 등록부 models 에 없는 모델은 Anthropic. 로컬 모델은 base_url·ollama_num_ctx 를 함께 적는다 [확인 11-29, agent/agent_init_ollama.py]
        "model": {"provider": "anthropic", **((spec.get("models") or {}).get(found["model"]) or {}), "default": found["model"]},
        "mcp_servers": servers,                                                             # [확인] url, headers, timeout, tools.include
        # [확인 11-25, hermes_cli/tools_config.py] platform_toolsets.cli 에 적은 목록이 그 화면의 도구 전부다.
        # MCP 서버 이름만 적어 기본 도구(터미널, 파일, 웹, 위임 등)를 하나도 켜지 않는다. 빈 목록은 도구가 없다는 뜻
        "platform_toolsets": {"cli": sorted(servers)},
        "toolsets": [],
        # [확인 11-25, tools/tool_search.py] 도구를 검색 도구(tool_search) 뒤에 숨기지 않고 모델에게 그대로 준다.
        # 역할마다 도구가 6~9개라 숨길 까닭이 없고, 기록의 도구 이름이 실제 조회 도구와 같아진다
        "tools": {"tool_search": {"enabled": "off"}},
        "memory": {"memory_enabled": False, "user_profile_enabled": False},                # [확인] 기본값 표
        "skills": {"write_approval": True, "project_discovery": False},                     # [확인] 기본값 표
        "curator": {"enabled": False},                                                      # [확인]
        # [확인 11-25, 기본값 표] 원격 통계(telemetry.shared_metrics)는 기본이 꺼짐. 업데이트 확인은 기본이 켜짐이라 끈다
        "updates": {"check": False},
        "telemetry": {"shared_metrics": {"enabled": False, "send": False}},
        "agent": {"max_turns": found["limits"]["turns"],                                    # [확인] chat --help, 기본값 표
                  "run_budget_seconds": found["limits"]["seconds"]},
    }


def prepare_child(run_id: str, role: str) -> tuple[Path, str]:
    """자식의 새 작업 폴더를 만들고 (폴더, 지시 파일 해시)를 돌려준다."""
    parent = runs.run_dir(run_id) / "children"
    parent.mkdir(exist_ok=True)
    folder = parent / f"{len(list(parent.iterdir())) + 1:02d}-{role}"
    folder.mkdir()
    (folder / "config.yaml").write_text(yaml.safe_dump(hermes_config(run_id, role), allow_unicode=True, sort_keys=False), encoding="utf-8")
    text = instructions(role)
    rules = folder / "work" / ".hermes.md"
    rules.parent.mkdir()
    rules.write_bytes(text.encode("utf-8"))   # 줄바꿈을 바꾸지 않게 바이트로 쓴다 (해시 비교)
    rules.chmod(0o444)
    return folder, hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------- 자식의 결과 읽기 ----------

def result_event(stdout: str) -> dict:
    """stream-json 의 끝 줄. [확인 11-25, hermes_cli/stream_json.py]
    {"type": "result", "exit_code", "text", "tokens": {input, output, total, cache_read, cache_write}, "duration_ms", "error"?}"""
    found: dict = {}
    for line in stdout.splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and item.get("type") == "result":
            found = item
    return found


def final_text(stdout: str) -> str:
    """답의 글. result 줄이 없으면(중간에 끊김) 빈 글."""
    text = result_event(stdout).get("text")
    return text if isinstance(text, str) else ""


def usage(path: Path) -> dict:
    """--usage-file 의 비용·토큰. [확인 11-25, hermes_cli/oneshot.py _write_usage_file] 실패해도 쓰인다.
    estimated_cost_usd 는 본 대화 값이고, 보조 작업(제목 짓기, 압축 등)을 더한 값은 total_including_auxiliary 에 있다."""
    if not path.exists():
        return {"usd": None, "tokens": {}, "raw": None}
    try:
        raw = json.loads(path.read_text(encoding="utf-8") or "{}")
    except ValueError:
        return {"usd": None, "tokens": {}, "raw": None}
    total = raw.get("total_including_auxiliary") or {}
    usd = total.get("estimated_cost_usd", raw.get("estimated_cost_usd"))
    tokens = {k: raw.get(k) for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "total_tokens")
              if raw.get(k) is not None}
    if total.get("total_tokens") is not None:
        tokens["total_including_auxiliary"] = total["total_tokens"]
    return {"usd": float(usd) if isinstance(usd, (int, float)) else None, "tokens": tokens, "raw": raw}


def check_output(text: str, run_id: str, as_of: str) -> dict:
    """자식 결과의 형식을 보고, 이번 실행의 관문 결과에 없는 접수번호를 단 사실은 버린다.

    사실의 as_of 는 그 값이 나온 공시의 날짜다. 조회 시점보다 뒤면 버린다(그날 알 수 없던 값).
    [고침 11-25] 처음에는 조회 시점과 같아야 한다고 봤다가, P31 실행에서 사업 역할이 접수일(2026-08-14)을 적은 맞는 비중 3개를 버렸다.
    """
    problems: list[str] = []
    start, end = text.find("{"), text.rfind("}")
    try:
        data = json.loads(text[start:end + 1]) if start >= 0 else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return {"ok": False, "facts": [], "gaps": [], "notes": "", "dropped": [], "problems": ["결과가 JSON 이 아님"]}
    if text[:start].strip() or text[end + 1:].strip():
        problems.append("JSON 앞뒤에 글이 있음(버림)")
    seen = runs.seen_receipts(run_id)
    facts, dropped = [], []
    for fact in data.get("facts") or []:
        if not isinstance(fact, dict) or not all(isinstance(fact.get(k), str) and fact[k].strip() for k in ("target", "item", "value", "rcept_no")):
            dropped.append({"fact": fact, "why": "칸이 빠짐"})
        elif not runs.RECEIPT.fullmatch(fact["rcept_no"]):
            dropped.append({"fact": fact, "why": "접수번호 형식이 아님"})
        elif fact["rcept_no"] not in seen:
            dropped.append({"fact": fact, "why": "이번 실행의 조회 결과에 없는 접수번호"})
        elif fact.get("as_of") not in (None, "") and not (isinstance(fact["as_of"], str) and DATE.fullmatch(fact["as_of"])):
            dropped.append({"fact": fact, "why": "as_of 가 날짜 형식이 아님"})
        elif fact.get("as_of") and DATE.fullmatch(as_of or "") and fact["as_of"] > as_of:
            dropped.append({"fact": fact, "why": "as_of 가 조회 시점보다 뒤"})
        else:
            facts.append({k: fact.get(k) for k in ("target", "item", "value", "rcept_no", "as_of", "tool")})
    gaps = [g for g in data.get("gaps") or [] if isinstance(g, dict) and g.get("kind") in KINDS]
    if len(gaps) != len(data.get("gaps") or []):
        problems.append("gaps 중 형식이 틀린 것을 버림")
    notes = str(data.get("notes") or "")[:300]
    if dropped:
        problems.append(f"사실 {len(dropped)}개를 버림")
    return {"ok": not problems, "facts": facts, "gaps": gaps, "notes": notes, "dropped": dropped, "problems": problems}


# ---------- 실행의 상태 ----------

def budget(run_id: str) -> dict:
    path = runs.run_dir(run_id) / "budget.json"
    return json.loads(path.read_text()) if path.exists() else {"usd": 0.0, "children": 0, "unknown_cost": 0}


def _save_budget(run_id: str, value: dict) -> None:
    (runs.run_dir(run_id) / "budget.json").write_text(json.dumps(value))


def gate_errors(run_id: str) -> int:
    return sum(1 for line in ledger.read(runs.log_path("gate"))
               if line.get("run") == run_id and (line.get("decision") == "error" or line.get("error") is True))


def refuse(run_id: str) -> str | None:
    """지금 자식을 더 띄우면 안 되는 까닭. 없으면 None."""
    limits = runs.roles().get("run", {})
    spent = budget(run_id)
    if runs.stopped(run_id):
        return "멈춤 파일이 있음"
    if spent["usd"] >= runs.run_info(run_id).get("usd_cap", 0.10):
        return f"실행 비용 상한에 닿음(${spent['usd']:.4f})"
    if spent["children"] >= int(limits.get("children", 6)):
        return f"자식 수 상한({limits.get('children', 6)})에 닿음"
    if gate_errors(run_id) > int(limits.get("gate_errors", 5)):
        return "관문 오류가 쌓여 배정을 멈춤"
    return None


def kill_home(folder: Path) -> list[int]:
    """환경 변수 HERMES_HOME 이 이 폴더인 프로세스를 모두 끝내고 그 번호를 돌려준다. 리눅스(/proc)에서만 하고, 다른 곳에서는 빈 목록."""
    proc = Path("/proc")
    if not proc.is_dir():
        return []
    import signal
    needle = f"HERMES_HOME={folder}".encode()
    killed = []
    for entry in proc.iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            if needle in (entry / "environ").read_bytes().split(b"\0"):
                os.kill(int(entry.name), signal.SIGKILL)
                killed.append(int(entry.name))
        except (OSError, ValueError):
            continue
    return killed


async def launch(run_id: str, folder: Path, prompt: str, limit_seconds: float) -> tuple[str, str, int | None, float]:
    """Hermes 를 한 번 돌린다. (stdout, 끝난 까닭 done|timeout|stopped, 종료 코드, 걸린 초). 총괄과 자식이 함께 쓴다."""
    # [확인 11-25] --usage-file 은 맨 앞(최상위) 선택지다. chat 의 stream-json 길에서도 쓰인다(hermes_cli/gateway_chat_view.py).
    # --query-file: 질문 글을 셸이 해석하지 않는다. --source tool: 사람의 세션 목록에 섞이지 않는다
    (folder / "query.txt").write_bytes(prompt.encode("utf-8"))
    command = [*hermes_command(), "--usage-file", str(folder / "usage.json"), "chat", "--query-file", str(folder / "query.txt"),
               "--oneshot", "--format", "stream-json", "--source", "tool"]
    env = {k: os.environ[k] for k in PASS_ENV if k in os.environ}
    env["HERMES_HOME"] = str(folder)
    env["PYTHONIOENCODING"] = "utf-8"
    began = time.monotonic()
    process = await asyncio.create_subprocess_exec(*command, cwd=folder / "work", env=env,
                                                   stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    exit_reason = "done"
    reader = asyncio.ensure_future(process.communicate())
    while not reader.done():
        await asyncio.wait({reader}, timeout=0.5)
        if reader.done():
            break
        if runs.stopped(run_id):
            exit_reason = "stopped"
        elif time.monotonic() - began > limit_seconds:
            exit_reason = "timeout"
        else:
            continue
        process.kill()
        break
    stdout, stderr = await reader
    # [확인 11-25] Hermes CLI 는 손님이고, 일은 그 작업 폴더(HERMES_HOME)마다 뜨는 게이트웨이 데몬이 한다(hermes_cli/gateway_client.py).
    # CLI 만 끝내면 데몬이 모델 호출을 이어 간다. 그래서 끝날 때마다(정상이어도) 이 폴더의 프로세스를 모두 끝낸다
    leftover = kill_home(folder)
    if leftover:
        log({"run": run_id, "event": "killed", "child": folder.name, "pids": leftover, "why": exit_reason})
    out = stdout.decode("utf-8", "replace")
    (folder / "stdout.jsonl").write_text(out, encoding="utf-8")
    (folder / "stderr.txt").write_text(stderr.decode("utf-8", "replace")[-20000:], encoding="utf-8")
    return out, exit_reason, process.returncode, round(time.monotonic() - began, 1)


def cost_from_tokens(model: str, tokens: dict) -> float | None:
    """등록부의 prices(100만 토큰당 달러)로 토큰 수에서 비용을 계산한다. 그 모델의 값이 없으면 None."""
    price = (runs.roles().get("prices") or {}).get(model)
    if not price or not tokens:
        return None
    pairs = {"input": ("input_tokens", "input"), "output": ("output_tokens", "output"),
             "cache_read": ("cache_read_tokens", "cache_read"), "cache_write": ("cache_write_tokens", "cache_write")}
    total = 0.0
    for key, names in pairs.items():
        count = next((tokens[n] for n in names if isinstance(tokens.get(n), (int, float))), 0)
        total += count * float(price.get(key, 0)) / 1e6
    return total


def charge(run_id: str, folder: Path, stdout: str, role: str) -> dict:
    """에이전트 하나의 비용을 실행 예산에 더한다. 순서: Hermes 의 usage 파일 → 토큰 수 × 등록부 단가 → 그 역할의 상한.
    값을 모르면 상한을 썼다고 본다(모른다고 0 으로 세면 비용 상한이 듣지 않는다)."""
    spec = runs.roles()["roles"][role]
    used = usage(folder / "usage.json")
    used["cost_source"] = "hermes"
    if used["usd"] is None:
        tokens = used["tokens"] or (result_event(stdout).get("tokens") or {})
        used["usd"] = cost_from_tokens(spec["model"], tokens)
        used["cost_source"] = "tokens"
        if not used["tokens"]:
            used["tokens"] = tokens
    spent = budget(run_id)
    if used["usd"] is None:
        used["usd"], used["cost_source"] = float(spec["limits"]["usd"]), "cap"
        spent["unknown_cost"] += 1
    spent["usd"] += used["usd"]
    _save_budget(run_id, spent)
    return used


# ---------- 자식 하나 ----------

async def run_child(run_id: str, role: str, goal: str, targets: list, as_of: str) -> dict:
    spec = runs.roles()["roles"].get(role)
    if spec is None or role == "lead":
        return {"role": role, "status": "refused", "why": "없는 역할", "facts": [], "gaps": []}
    why = refuse(run_id)
    if why:
        log({"run": run_id, "event": "refused", "role": role, "goal": goal, "why": why})
        return {"role": role, "status": "refused", "why": why, "facts": [], "gaps": [{"target": str(targets), "what": goal, "kind": "조회실패"}]}
    spent = budget(run_id)
    spent["children"] += 1
    _save_budget(run_id, spent)

    folder, rules_hash = prepare_child(run_id, role)
    prompt = (f"조회 시점(as_of): {as_of}\n대상: {json.dumps(targets, ensure_ascii=False)}\n할 일: {goal}\n"
              "결과는 정해진 JSON 하나로만 답한다.")
    log({"run": run_id, "event": "start", "child": folder.name, "role": role, "goal": goal, "targets": targets, "as_of": as_of,
         "rules_hash": rules_hash})
    out, exit_reason, returncode, seconds = await launch(run_id, folder, prompt, spec["limits"]["seconds"])
    used = charge(run_id, folder, out, role)

    rules_after = hashlib.sha256((folder / "work" / ".hermes.md").read_bytes()).hexdigest()
    checked = check_output(final_text(out), run_id, as_of) if exit_reason == "done" and returncode == 0 else \
        {"ok": False, "facts": [], "gaps": [{"target": str(targets), "what": goal, "kind": "조회실패"}], "notes": "", "dropped": [],
         "problems": [f"자식이 끝나지 못함: {exit_reason}, 코드 {returncode}"]}
    if rules_after != rules_hash:
        checked["problems"].append("지시 파일이 바뀜(이 자식의 결과를 버림)")
        checked["facts"], checked["ok"] = [], False
    status = "ok" if checked["ok"] else ("partial" if checked["facts"] else "failed")
    log({"run": run_id, "event": "end", "child": folder.name, "role": role, "model": spec["model"], "status": status, "exit": exit_reason,
         "code": returncode, "seconds": seconds, "usd": used["usd"], "cost_source": used["cost_source"], "tokens": used["tokens"],
         "facts": len(checked["facts"]), "dropped": checked["dropped"], "problems": checked["problems"], "rules_changed": rules_after != rules_hash})
    return {"role": role, "status": status, "facts": checked["facts"], "gaps": checked["gaps"], "notes": checked["notes"],
            "problems": checked["problems"], "seconds": seconds}


# ---------- 총괄에게 주는 도구 ----------

server = MCPServer(name="harness-manager", instructions="총괄 에이전트만 쓴다. 역할에 조회를 배정하고 접수번호가 달린 사실 목록을 돌려받는다.")


async def dispatch(role: Annotated[str, Field(description="relations | business | financials")],
                   goal: Annotated[str, Field(description="이 역할이 찾을 것. 한두 문장")],
                   as_of: Annotated[str, Field(description="조회 시점 YYYY-MM-DD")],
                   targets: Annotated[list | None, Field(description="대상 회사 [{name, company_id}]. 알면 넣는다")] = None) -> str:
    """역할 하나에 조회를 배정하고 결과(facts, gaps, notes)를 기다린다."""
    return json.dumps(await run_child(_run.get(), role, goal, targets or [], as_of), ensure_ascii=False)


async def dispatch_many(tasks: Annotated[list, Field(description="[{role, goal, as_of, targets}] 여러 개. 동시에 돌린다")]) -> str:
    """여러 역할·대상에 동시에 배정한다(동시 실행 수는 등록부의 run.parallel)."""
    run_id = _run.get()
    gate = asyncio.Semaphore(int(runs.roles().get("run", {}).get("parallel", 3)))

    async def one(task: dict):
        async with gate:
            if not isinstance(task, dict):
                return {"status": "refused", "why": "작업 형식이 틀림", "facts": [], "gaps": []}
            return await run_child(run_id, str(task.get("role", "")), str(task.get("goal", "")), task.get("targets") or [], str(task.get("as_of", "")))
    return json.dumps(await asyncio.gather(*(one(t) for t in tasks)), ensure_ascii=False)


server.add_tool(dispatch, name="dispatch", description=dispatch.__doc__)
server.add_tool(dispatch_many, name="dispatch_many", description=dispatch_many.__doc__)


async def _send_json(send, status: int, body: dict) -> None:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", b"application/json; charset=utf-8")]})
    await send({"type": "http.response.body", "body": data})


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
    if scope.get("path") != "/mcp":
        return await _send_json(send, 404, {"error": "path"})
    if runs.stopped(run_id):
        return await _send_json(send, 503, {"error": "stopped"})
    if not runs.is_run(run_id):
        return await _send_json(send, 401, {"error": "run key"})
    if role != "lead":   # 자식은 dispatch 를 못 부른다 (깊이 1)
        log({"run": run_id, "event": "denied", "role": role, "why": "총괄이 아님"})
        return await _send_json(send, 403, {"error": "role"})
    token = _run.set(run_id)
    try:
        manager = StreamableHTTPSessionManager(app=server._lowlevel_server, json_response=True, stateless=True)
        async with manager.run():
            await manager.handle_request(scope, receive, send)
    finally:
        _run.reset(token)


if __name__ == "__main__" and len(sys.argv) > 1 and sys.argv[1] == "stop":
    print(runs.stop(sys.argv[2] if len(sys.argv) > 2 else None))
