"""하네스 2단계의 A 쪽: 지금 사이트의 단일 Agent(company_graph.agent.answer)로 같은 문항을 돌린다(docs/harness/PLAN.md 4절).
Claude API를 부른다(유료, claude-haiku-5-5).

    python -m eval.harness.run_a harness/questions/stage2.json --out eval/harness/stage2/A --usd-cap 0.40 [--first] [--only P39]

- ASK_PAGES=0: 페이지 도구를 주지 않는다(하네스에 페이지 저장이 없어 둘 다 글로 답한다). 나머지 설정은 사이트 기본값 그대로
- 조회 결과 원문을 문항 기록의 results 에 남긴다(채점자가 답의 값을 그 결과와 대조한다)
- 누적 비용(이미 쓴 답 포함)이 상한에 닿으면 멈춘다. 이미 있는 답은 건너뛴다. DB가 꺼져 있으면 모델을 부르지 않는다
"""
import argparse
import json
import os
from datetime import date
from pathlib import Path

from company_graph import agent
from eval.v13.run import MODEL, cost, db_ready


def run_one(item: dict) -> dict:
    results = []

    def keep(tool, tool_input, result):
        results.append({"tool": tool, "input": tool_input, "result": result})

    os.environ["ASK_PAGES"] = "0"
    try:
        out = agent.answer(item["question"], model=MODEL, as_of=date.fromisoformat(item["as_of"]), on_result=keep)
    finally:
        os.environ.pop("ASK_PAGES", None)
    out.update({"id": item["id"], "arm": "A", "split_expected": item["split"], "cost_usd": round(cost(out["usage"]), 6),
                "results": results})
    return out


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("questions")
    parser.add_argument("--out", required=True)
    parser.add_argument("--usd-cap", type=float, required=True)
    parser.add_argument("--first", action="store_true", help="첫 문항만 (유료 실행은 한 문항 먼저)")
    parser.add_argument("--only", default="", help="번호를 쉼표로")
    args = parser.parse_args()
    items = json.loads(Path(args.questions).read_text(encoding="utf-8"))
    if args.only:
        wanted = set(args.only.split(","))
        items = [q for q in items if q["id"] in wanted]
        assert items, "없는 문항"
    if args.first:
        items = items[:1]
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    spent = sum(json.loads(p.read_text(encoding="utf-8"))["cost_usd"] for p in out_dir.glob("*.json"))
    print(f"문항 {len(items)}개, 이미 쓴 비용 ${spent:.4f}, 상한 ${args.usd_cap}", flush=True)
    for item in items:
        path = out_dir / f"{item['id']}.json"
        if path.exists():
            continue
        if spent >= args.usd_cap:
            print(f"상한에 닿아 멈춤 (누적 ${spent:.4f})", flush=True)
            return
        if not db_ready(wait=30):
            print(f"DB에 닿지 않아 멈춤 (누적 ${spent:.4f})", flush=True)
            return
        out = run_one(item)
        path.write_text(json.dumps(out, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        spent += out["cost_usd"]
        print(f"A {item['id']} {out['model']} {out['seconds']}초 도구 {len(out['tool_calls'])}회 없는 근거 {len(out['cited_not_in_results'])} "
              f"이 문항 ${out['cost_usd']:.5f} 누적 ${spent:.4f}", flush=True)
    print(f"끝. 누적 ${spent:.4f}", flush=True)


if __name__ == "__main__":
    main()
