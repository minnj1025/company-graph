"""3단계 무료 확인: 같은 일을 맡은 2단계 Haiku 자식과 로컬 모델 자식을 나란히 센다. 실행: 저장소 뿌리에서 .venv python."""
import json, re, sys
from pathlib import Path

RT = Path("harness/runtime")
goals = json.loads((RT / "out/stage2_goals.json").read_text(encoding="utf-8"))
ledger = [json.loads(l) for l in (RT / "manager/manager.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
gate = [json.loads(l) for l in (RT / "gate/gate.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
local = [json.loads(l) for l in (RT / "out/stage3/child_only-progress.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
stage2_runs = {json.loads(p.read_text(encoding="utf-8"))["id"]: json.loads(p.read_text(encoding="utf-8"))["run_id"]
               for p in Path("eval/harness/stage2/B").glob("*.json") if not p.name.startswith("run-")}
NUM = re.compile(r"\d[\d,]*(?:\.\d+)?")

def nums(facts):
    return {n.replace(",", "") for f in facts for n in NUM.findall(str(f.get("value", ""))) if len(n.replace(",", "")) >= 2}

def calls(run, role):
    return [g for g in gate if g.get("run") == run and g.get("role") == role and g.get("tool")]

def facts_of(run, child):
    p = RT / "runs" / run / "children" / child / "stdout.jsonl"
    text = ""
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("type") == "result":
            text = e.get("text") or ""
    try:
        return json.loads(text[text.index("{"): text.rindex("}") + 1]).get("facts", [])
    except Exception:
        return []

seen = {}
rows = []
for n, g in enumerate(goals):
    run = stage2_runs[g["id"]]
    k = seen.get(run, 0); seen[run] = k + 1
    starts = [e for e in ledger if e.get("run") == run and e.get("event") == "start"]
    child = starts[k]["child"]
    end = next(e for e in ledger if e.get("run") == run and e.get("event") == "end" and e.get("child") == child)
    q = next((r for r in local if r["key"] == f"{g['id']}#{n}"), None)
    if q is None:
        continue
    qend = next(e for e in ledger if e.get("run") == q["run_id"] and e.get("event") == "end")
    hn, qn = nums(facts_of(run, child)), nums(q["facts"])
    qc = calls(q["run_id"], g["role"])
    rows.append({"key": q["key"], "role": g["role"],
                 "haiku": {"status": end["status"], "facts": end["facts"], "dropped": len(end["dropped"]), "sec": end["seconds"],
                           "calls": sum(1 for c in calls(run, g["role"]) if c.get("decision") == "allowed")},
                 "local": {"status": qend["status"], "facts": qend["facts"], "dropped": len(qend["dropped"]), "sec": qend["seconds"],
                           "calls": sum(1 for c in qc if c.get("decision") == "allowed"), "tool_errors": sum(1 for c in qc if c.get("error")),
                           "off_role": sum(1 for c in qc if c.get("reason") == "off role"), "problems": qend["problems"][:2]},
                 "numbers": {"haiku": len(hn), "local": len(qn), "local_in_haiku": len(qn & hn)}})
for r in rows:
    h, l, m = r["haiku"], r["local"], r["numbers"]
    print(f"{r['key']:9} {r['role']:10} H {h['status']:7} 사실{h['facts']:3} 버림{h['dropped']:2} {h['sec']:6}s 조회{h['calls']:2} | "
          f"Q {l['status']:7} 사실{l['facts']:3} 버림{l['dropped']:2} {l['sec']:6}s 조회{l['calls']:2} 오류{l['tool_errors']} 역할밖{l['off_role']} | "
          f"숫자 Q{m['local']}/H{m['haiku']} 겹침{m['local_in_haiku']}  {'; '.join(l['problems'])[:80]}")
def total(side, key): return sum(r[side][key] for r in rows)
print("합계", len(rows), "건 | H ok", sum(r["haiku"]["status"] == "ok" for r in rows), "사실", total("haiku", "facts"), "초", round(total("haiku", "sec")),
      "| Q ok", sum(r["local"]["status"] == "ok" for r in rows), "partial", sum(r["local"]["status"] == "partial" for r in rows),
      "failed", sum(r["local"]["status"] == "failed" for r in rows), "사실", total("local", "facts"), "버림", total("local", "dropped"), "초", round(total("local", "sec")),
      "| Q 숫자", sum(r["numbers"]["local"] for r in rows), "그중 H 와 겹침", sum(r["numbers"]["local_in_haiku"] for r in rows))
json.dump(rows, open(RT / "out/stage3/compare_children.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
