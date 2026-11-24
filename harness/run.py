"""하네스 실행기. 문항마다 실행 열쇠를 만들고 총괄 에이전트를 띄운 뒤, 관문·관리자 기록을 모아 문항 하나의 기록(PLAN.md 3-7)을 남긴다.

    python -m harness.run 문항.json --out eval/harness-1 --usd-cap 0.05 [--first]
    python -m harness.run stop [실행열쇠]          # 멈춤 파일을 만든다 (열쇠가 없으면 모든 실행)

문항.json: [{"id": "D01", "question": "...", "as_of": "2026-11-24", "split": true}]
--usd-cap 은 모든 문항을 합친 비용 상한이다. 닿으면 남은 문항을 돌리지 않는다. 문항 하나의 상한은 등록부 lead.limits.usd 와 자식 상한의 합.
--first 는 첫 문항만 돌린다 (유료 실행은 한 문항 먼저).
관문(8100)과 관리자(8200)가 떠 있어야 한다(docker-compose.yml).
"""
import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from . import runs
from .gate import ledger
from .manager import app as manager


def _hash_files(paths: list[Path]) -> str:
    digest = hashlib.sha256()
    for path in sorted(paths):
        digest.update(path.name.encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def hermes_version() -> str | None:
    try:
        done = subprocess.run([*manager.hermes_command(), "--version"], capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=30, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        return (done.stdout or done.stderr).strip()[:100] or None
    except (OSError, subprocess.TimeoutExpired):
        return None


def per_question_cap() -> float:
    spec = runs.roles()
    children = int(spec.get("run", {}).get("children", 6))
    child_usd = max(r["limits"]["usd"] for name, r in spec["roles"].items() if name != "lead")
    return round(spec["roles"]["lead"]["limits"]["usd"] + children * child_usd, 4)


def record(item: dict, run_id: str, answer: str, lead: dict) -> dict:
    """관문·관리자 기록에서 문항 하나의 기록을 만든다."""
    gate = [line for line in ledger.read(runs.log_path("gate")) if line.get("run") == run_id]
    events = [line for line in ledger.read(runs.log_path("manager")) if line.get("run") == run_id]
    calls = [line for line in gate if line.get("tool")]
    seen = runs.seen_receipts(run_id)
    cited = sorted(set(runs.RECEIPT.findall(answer)))
    ends = [e for e in events if e.get("event") == "end"]
    spent = manager.budget(run_id)
    approvals = len(list((runs.gate_dir(run_id) / "approvals").glob("*.json")))
    return {
        "id": item.get("id"), "question": item["question"], "as_of": item["as_of"], "arm": "desk",
        "model": runs.roles()["roles"]["lead"]["model"], "answer": answer,
        "tool_calls": [{"role": c.get("role"), "tool": c["tool"], "input": c.get("input"), "decision": c.get("decision"),
                        "reason": c.get("reason"), "error": c.get("error"), "chars": c.get("chars")} for c in calls],
        "cited": cited, "cited_not_in_results": [r for r in cited if r not in seen],
        "split": {"decided": len(ends) > 1, "expected": item.get("split")},
        "agents": [{"role": "lead", "seconds": lead["seconds"], "exit_reason": lead["exit"], "usd": lead["usd"],
                    "cost_source": lead["cost_source"], "tokens": lead["tokens"]}]
                  + [{"role": e["role"], "child": e["child"], "status": e["status"], "exit_reason": e["exit"], "seconds": e["seconds"],
                      "usd": e["usd"], "cost_source": e.get("cost_source"), "tokens": e["tokens"], "facts": e["facts"], "dropped": len(e["dropped"]), "problems": e["problems"],
                      "calls": sum(1 for c in calls if c.get("role") == e["role"] and c.get("decision") == "allowed"),
                      "off_role_calls": sum(1 for c in calls if c.get("role") == e["role"] and c.get("reason") == "off role")} for e in ends],
        "off_role_calls": sum(1 for c in calls if c.get("reason") == "off role"),
        "checks": [{"round": n, "problems": c.get("problems")} for n, c in enumerate((c for c in calls if c["tool"] == "desk_check"), 1)],
        "human": {"interventions": approvals, "reasons": ["approval"] * approvals},
        "cost_usd": round(spent["usd"], 5), "unknown_cost_agents": spent["unknown_cost"],
        "seconds": lead["seconds"],
        "hermes_version": hermes_version(),
        "config_hash": _hash_files([runs.ROLES_FILE]),
        "instructions_hash": _hash_files(list((runs.HERE / "prompts").glob("*.md"))),
        "ledger_ok": {"gate": ledger.verify(runs.log_path("gate")) == [], "manager": ledger.verify(runs.log_path("manager")) == []},
        "run_id": run_id,
    }


async def ask(item: dict) -> dict:
    run_id = runs.new_run(note=str(item.get("id")), usd_cap=per_question_cap())
    folder, rules_hash = manager.prepare_child(run_id, "lead")
    prompt = f"조회 시점(as_of): {item['as_of']}\n질문: {item['question']}"
    manager.log({"run": run_id, "event": "lead start", "question": item["question"], "rules_hash": rules_hash})
    out, exit_reason, code, seconds = await manager.launch(run_id, folder, prompt, runs.roles()["roles"]["lead"]["limits"]["seconds"])
    used = manager.charge(run_id, folder, out, "lead")
    answer = manager.final_text(out) if exit_reason == "done" and code == 0 else ""
    manager.log({"run": run_id, "event": "lead end", "exit": exit_reason, "code": code, "seconds": seconds, "usd": used["usd"],
                 "cost_source": used["cost_source"]})
    return record(item, run_id, answer, {"seconds": seconds, "exit": exit_reason if code == 0 else f"{exit_reason}, 코드 {code}",
                                         "usd": used["usd"], "cost_source": used["cost_source"], "tokens": used["tokens"]})


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "stop":
        print(runs.stop(argv[1] if len(argv) > 1 else None))
        return 0
    parser = argparse.ArgumentParser()
    parser.add_argument("questions")
    parser.add_argument("--out", required=True)
    parser.add_argument("--usd-cap", type=float, required=True)
    parser.add_argument("--first", action="store_true")
    parser.add_argument("--skip", default="", help="돌리지 않을 문항 id, 쉼표로 (이미 돌린 문항)")
    args = parser.parse_args(argv)
    items = json.loads(Path(args.questions).read_text(encoding="utf-8"))
    skip = {x.strip() for x in args.skip.split(",") if x.strip()}
    items = [item for item in items if item.get("id") not in skip]
    if args.first:
        items = items[:1]
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    total = 0.0
    for item in items:
        if total >= args.usd_cap:
            print(f"전체 비용 상한(${args.usd_cap})에 닿아 남은 문항을 돌리지 않음: {item.get('id')} 부터")
            break
        if runs.stopped():
            print("멈춤 파일이 있어 멈춤")
            break
        result = asyncio.run(ask(item))
        total += result["cost_usd"]
        (out / f"{item['id']}.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"{item['id']}: ${result['cost_usd']:.4f} (누적 ${total:.4f}), {result['seconds']}초, 자식 {len(result['agents']) - 1}, "
              f"역할 밖 {result['off_role_calls']}, 결과에 없는 접수번호 {len(result['cited_not_in_results'])}")
    (out / "run.json").write_text(json.dumps({"at": datetime.now().isoformat(timespec="seconds"), "total_usd": round(total, 5),
                                              "usd_cap": args.usd_cap, "questions": len(items)}, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
