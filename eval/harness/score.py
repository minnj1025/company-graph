"""하네스 2단계 채점 도구(docs/harness/PLAN.md 5절 '2단계 계획'). 모델을 부르지 않는다.

    python -m eval.harness.score blind     # 문항마다 A·B 답을 섞어 X·Y 묶음(stage2/blind.md)과 짝 파일(stage2/key.json)을 만든다
    python -m eval.harness.score count     # 코드로 세는 지표(stage2/counts.json)
    python -m eval.harness.score table     # 채점(stage2/grades.json)과 짝 파일을 합쳐 표와 채택 기준 판정을 낸다

근거 없는 값: 답의 줄(표는 행) 가운데 금액·비율·주식 수·날짜가 있는데 같은 줄에 14자리 접수번호가 없는 줄의 수.
"""
import json
import random
import re
import sys
from pathlib import Path

HERE = Path(__file__).parent / "stage2"
QUESTIONS = Path(__file__).resolve().parents[2] / "harness" / "questions" / "stage2.json"
SEED = 20261125
VALUE = re.compile(r"\d[\d,.]*\s?(?:조|억|만)?\s?원|\d[\d,.]*\s?%|\d[\d,]*\s?주(?![가-힣])|\d{4}-\d{2}-\d{2}|\d{4}년\s?\d{1,2}월")
RECEIPT = re.compile(r"(?<!\d)\d{14}(?!\d)")


def unsupported_lines(answer: str) -> int:
    return sum(1 for line in (answer or "").splitlines() if VALUE.search(line) and not RECEIPT.search(line))


GATE_RUNS = Path(__file__).resolve().parents[2] / "harness" / "runtime" / "gate" / "runs"


def load(arm: str) -> dict[str, dict]:
    """문항 기록. B 의 조회 결과 원문은 관문 폴더(gate/runs/<실행 열쇠>/results.jsonl)에 있어 거기서 붙인다."""
    out = {}
    for path in sorted((HERE / arm).glob("*.json")):
        record = json.loads(path.read_text(encoding="utf-8"))
        if "id" not in record:
            continue
        if "results" not in record and record.get("run_id"):
            found = GATE_RUNS / record["run_id"] / "results.jsonl"
            record["results"] = found.read_text(encoding="utf-8").splitlines() if found.exists() else []
        out[record["id"]] = record
    return out


def blind() -> None:
    rng = random.Random(SEED)
    items = json.loads(QUESTIONS.read_text(encoding="utf-8"))
    a, b = load("A"), load("B")
    key, parts = {}, ["# 하네스 2단계 채점 묶음\n\n문항마다 두 답(X, Y)과 각 답의 조회 결과가 있다. 어느 쪽이 쓴 답인지는 적지 않았다.\n"]
    for item in items:
        if item["id"] not in a or item["id"] not in b:
            continue
        pair = [("A", a[item["id"]]), ("B", b[item["id"]])]
        rng.shuffle(pair)
        key[item["id"]] = {"X": pair[0][0], "Y": pair[1][0]}
        parts.append(f"\n## {item['id']} (조회 시점 {item['as_of']}, {'나눔' if item['split'] else '안 나눔'})\n\n질문: {item['question']}\n")
        if item.get("asks"):
            parts.append(f"요청 항목: {', '.join(item['asks'])}\n")
        for label, (_, record) in zip("XY", pair):
            parts.append(f"\n### 답 {label}\n\n{record.get('answer') or '(답 없음)'}\n\n<details><summary>답 {label} 의 조회 결과</summary>\n\n```\n"
                         f"{json.dumps(record.get('results', []), ensure_ascii=False, default=str)[:60000]}\n```\n</details>\n")
    (HERE / "blind.md").write_text("".join(parts), encoding="utf-8")
    (HERE / "key.json").write_text(json.dumps(key, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"묶음 {len(key)}문항")


def count() -> None:
    out = {}
    for arm in ("A", "B"):
        for qid, record in load(arm).items():
            out.setdefault(qid, {})[arm] = {"unsupported_lines": unsupported_lines(record.get("answer", "")),
                                            "cited_not_in_results": len(record.get("cited_not_in_results", [])),
                                            "cost_usd": record.get("cost_usd"), "seconds": record.get("seconds")}
    (HERE / "counts.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False))


VERDICT = {"정답": "ok", "correct": "ok", "부분": "part", "partial": "part", "틀림": "wrong", "wrong": "wrong"}


def table() -> None:
    items = {q["id"]: q for q in json.loads(QUESTIONS.read_text(encoding="utf-8"))}
    key = json.loads((HERE / "key.json").read_text(encoding="utf-8"))
    grades = json.loads((HERE / "grades.json").read_text(encoding="utf-8"))   # {"P39": {"X": {"verdict": "정답", ...}, "Y": {...}}}
    counts = json.loads((HERE / "counts.json").read_text(encoding="utf-8"))
    tally = {arm: {"split": {"ok": 0, "part": 0, "wrong": 0}, "single": {"ok": 0, "part": 0, "wrong": 0}, "unsupported": 0, "cost": []}
             for arm in ("A", "B")}
    for qid, labels in key.items():
        group = "split" if items[qid]["split"] else "single"
        for label, arm in labels.items():
            kind = VERDICT.get(grades[qid][label]["verdict"])
            if kind:
                tally[arm][group][kind] += 1
            tally[arm]["unsupported"] += counts[qid][arm]["unsupported_lines"]
            tally[arm]["cost"].append(counts[qid][arm]["cost_usd"] or 0)
    a, b = tally["A"], tally["B"]
    mean = {arm: sum(t["cost"]) / max(len(t["cost"]), 1) for arm, t in tally.items()}
    rules = {
        "1 나눔 정답+부분 B≥A": b["split"]["ok"] + b["split"]["part"] >= a["split"]["ok"] + a["split"]["part"],
        "2 나눔 틀림 B≤A": b["split"]["wrong"] <= a["split"]["wrong"],
        "3 근거 없는 값 B≤A": b["unsupported"] <= a["unsupported"],
        "4 평균 비용 B≤A×4": mean["B"] <= mean["A"] * 4,
        "5 안 나눔 정답+부분 B≥A, 틀림 B≤A": (b["single"]["ok"] + b["single"]["part"] >= a["single"]["ok"] + a["single"]["part"]
                                          and b["single"]["wrong"] <= a["single"]["wrong"]),
    }
    result = {"tally": tally, "mean_cost": mean, "rules": rules, "adopted": all(rules.values())}
    (HERE / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    {"blind": blind, "count": count, "table": table}[sys.argv[1]]()
