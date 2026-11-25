"""하네스 2단계 문항을 뽑는다(docs/harness/PLAN.md 4절). 규칙을 먼저 적고 시드로 뽑아, 실행 전에 커밋한다.

- '나눔' 10: 14~16판 페이지 요청(P01~P45) 가운데
  1단계에서 쓴 4개(P31, P33, P36, P41)를 빼고,
  질문이나 요청 항목에 주가·수익률·시세가 있는 것을 빼고(데스크에 주가 도구가 없다. '최대주주가'의 '주가'는 아니다),
  총괄 지시(prompts/lead.md)의 나누는 기준에 맞는 것: 요청 항목이 맡기는 역할(ROLE_WORDS)이 둘 이상이거나,
  요청 항목에 '두 회사'·'비교'가 있는 것(회사 2곳 이상).
  [고침 11-25, 커밋 전] 처음 규칙은 '요청 항목 2개 이상'이었다. 한 역할 안의 두 항목(배당과 실적 등)이 섞여
  나누는 기준과 맞지 않았고, '주가' 낱말 검사가 '최대주주가'에 걸렸다. 실행 전에 규칙을 고쳐 다시 뽑았다.
- '안 나눔' 4: 2판 정답지 문항(건너뛴 것, 투자 판단 질문 T16, 1단계에서 쓴 T01-10·T07-08 제외)에서
  유형 4개를 뽑고 유형마다 1문항.
- 조회 시점은 그 문항이 원래 쓰던 날짜다(14~16판은 각 판의 as_of, 2판은 문항의 as_of).

실행: python -m harness.questions.draw_stage2  → harness/questions/stage2.json
"""
import json
import random
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SEED = 20261125
USED = {"P31", "P33", "P36", "P41", "T01-10", "T07-08"}
PRICE = re.compile(r"수익률|(?<!주)주가|시세")
# 요청 항목의 낱말 → 그 항목을 맡을 역할 (harness/roles.yaml). '최근 공시'는 공통 도구라 어느 역할에도 넣지 않는다
ROLE_WORDS = {
    "relations": ("지분", "주주", "계열", "대량보유", "임원", "공급계약", "계약 기간", "계약 해지", "타법인", "출자", "연결", "공급망"),
    "business": ("매출 구성", "매출 비중", "제품", "사업 내용"),
    "financials": ("실적", "영업이익", "재무", "배당", "자기주식", "자사주", "증자", "사채"),
}


def roles(asks: list[str]) -> list[str]:
    return sorted({role for ask in asks for role, words in ROLE_WORDS.items() if any(w in ask for w in words)})


def split_pool() -> list[dict]:
    pool = []
    for edition in ("v14", "v15", "v16"):
        data = json.loads((ROOT / "eval" / edition / "questions.json").read_text(encoding="utf-8"))
        for q in data["page"]:
            asks = q.get("asks") or []
            text = q["question"] + " ".join(asks)
            if q["id"] in USED or PRICE.search(text):
                continue
            two_companies = any("두 회사" in a or "비교" in a for a in asks)
            if len(roles(asks)) >= 2 or two_companies:
                pool.append({"id": q["id"], "question": q["question"], "as_of": data["as_of"], "split": True, "asks": asks,
                             "roles": roles(asks), "two_companies": two_companies,
                             "source": f"eval/{edition}/questions.json (페이지 요청). 하네스에는 페이지 저장이 없어 답을 글로 받는다"})
    return sorted(pool, key=lambda q: q["id"])


def single_pool() -> dict[str, list[dict]]:
    by_type: dict[str, list[dict]] = {}
    for path in sorted((ROOT / "eval" / "v2" / "gold").glob("*.json")):
        item = json.loads(path.read_text(encoding="utf-8"))
        if item.get("skip") or item["type"] == "T16" or item["id"] in USED:
            continue
        by_type.setdefault(item["type"], []).append({"id": item["id"], "question": item["question"], "as_of": item["as_of"],
                                                     "split": False, "source": "eval/v2/gold (정답지 있음)"})
    return by_type


def draw() -> tuple[list[dict], dict]:
    rng = random.Random(SEED)
    split = split_pool()
    chosen = rng.sample(split, 10)
    by_type = single_pool()
    types = rng.sample(sorted(by_type), 4)
    chosen += [rng.choice(sorted(by_type[t], key=lambda q: q["id"])) for t in types]
    sizes = {"split_candidates": [q["id"] for q in split], "single_candidates": sum(len(v) for v in by_type.values()),
             "single_types": sorted(by_type), "drawn_types": types}
    return chosen, sizes


if __name__ == "__main__":
    items, sizes = draw()
    (ROOT / "harness" / "questions" / "stage2.json").write_text(json.dumps(items, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(json.dumps(sizes, ensure_ascii=False))
    for q in items:
        print(q["id"], q["as_of"], "나눔" if q["split"] else "안 나눔", q["question"][:60])
