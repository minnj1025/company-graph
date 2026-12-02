"""3단계 무료 확인: 2단계에서 총괄이 맡긴 일을 조회 자식에게만 다시 준다(총괄 없음, API 비용 없음)."""
import asyncio, json, sys
from harness import runs
from harness.manager import app as manager

async def main(ids):
    goals = json.load(open("/app/harness/runtime/out/stage2_goals.json", encoding="utf-8"))
    out = []
    for n, g in enumerate(goals):
        key = f"{g['id']}#{n}"
        if ids and g["id"] not in ids and key not in ids:
            continue
        run_id = runs.new_run(note=f"stage3-child {key}", usd_cap=0.01)
        r = await manager.run_child(run_id, g["role"], g["goal"], g["targets"], g["as_of"])
        r.update({"key": key, "run_id": run_id, "model": runs.roles()["roles"][g["role"]]["model"]})
        out.append(r)
        with open("/app/harness/runtime/out/stage3/child_only-progress.jsonl", "a", encoding="utf-8") as f:   # 한 건마다 남긴다
            f.write(json.dumps(r, ensure_ascii=False) + chr(10))
        print(json.dumps({k: r.get(k) for k in ("key", "role", "status", "seconds", "problems")}, ensure_ascii=False)[:600], "facts", len(r["facts"]), flush=True)
    with open(f"/app/harness/runtime/out/stage3/child_only-{'-'.join(ids) or 'all'}.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)

asyncio.run(main(sys.argv[1:]))
