"""화면이 부르는 서버. 조회 계층(query.py)만 거쳐 DB를 읽는다. 읽기 전용이다.

실행: uvicorn company_graph.api:app --port 8000
"""
import hashlib
import hmac
import json
import os
import queue
import threading
import time
import zlib
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select

from . import agent_tools, ksic, memo_followups, memo_prices, pages, query
from .display_names import group_key, group_label
from .db import AskLog, Base, BusinessSection, Company, Document, HotDay, NewsMemo, Product, ProductCode, Relation, SiteText, get_engine, session
from .product_families import FAMILY_FIELD
from .stages import sector, stage

app = FastAPI(title="기업 관계 그래프")
# MCP: 다른 사람의 Claude 가 이 DB의 조회 도구를 쓰는 입구 (company_graph/mcp_server.py)
from starlette.routing import Route  # noqa: E402
from . import mcp_server  # noqa: E402
app.router.routes.append(Route("/api/mcp", endpoint=mcp_server.App(), methods=["GET", "POST", "DELETE"]))

# 읽기만 하는 응답은 CDN 이 들고 있다가 바로 내준다. 첫 화면의 그래프(/api/overview)는 만드는 데 1~4초가 걸린다.
# 공시 자료는 DB를 다시 옮기고 배포할 때만 바뀌고(배포하면 CDN 의 것은 버려진다), 이슈 종목만 날마다 바뀌어 짧게 둔다.
# 사람마다 다른 응답(/api/ask…)과 실패한 응답에는 붙이지 않는다
_CACHED = {"/api/hot": "public, s-maxage=600, stale-while-revalidate=86400",
           "/api/memos": "public, s-maxage=600, stale-while-revalidate=86400",
           "/api/memo-scoreboard": "public, s-maxage=3600, stale-while-revalidate=86400",   # 공시는 매일 아침 들어온다   # 매일 아침 새 메모가 쌓인다
           "/api/memo-prices": "public, s-maxage=3600, stale-while-revalidate=86400",   # 시세가 날마다 하루씩 늘어난다
           "/api/memo-followups": "public, s-maxage=3600, stale-while-revalidate=86400",   # 공시는 매일 아침 들어온다
           "/api/news-search": "public, s-maxage=600, stale-while-revalidate=600",
           "/api/news-link": "public, s-maxage=3600, stale-while-revalidate=3600"}   # 기사의 제목·날짜는 잘 바뀌지 않는다   # 같은 검색어는 10분 동안 CDN 이 답한다
_CACHE_DEFAULT = "public, s-maxage=86400, stale-while-revalidate=604800"


@app.middleware("http")
async def cache_reads(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if request.method == "GET" and response.status_code == 200 and path.startswith("/api/") and not path.startswith(("/api/ask", "/api/health", "/api/texts")):
        response.headers["Cache-Control"] = next((v for k, v in _CACHED.items() if path.startswith(k)), _CACHE_DEFAULT)
    return response
_engine = get_engine()
GRAPH_TYPES = ("equity", "supply_contract", "affiliate", "stake_acquisition", "stake_disposal", "product")
DEFAULT_TYPES = ("equity", "supply_contract", "affiliate")


def get_db():
    with session(_engine) as db:
        yield db


LISTED = ("Y", "K", "N")
MARKETS = {"Y": "유가증권", "K": "코스닥", "N": "코넥스"}


def categories(db) -> dict:
    """첫 화면을 나눠 볼 분류와 분류마다의 상장사 수."""
    listed = db.scalars(select(Company).where(Company.corp_cls.in_(LISTED))).all()
    count = lambda key: sorted(Counter(filter(None, map(key, listed))).items(), key=lambda x: (-x[1], x[0]))
    return {"market": [{"name": MARKETS[k], "count": n} for k, n in count(lambda c: c.corp_cls)],
            "sector": [{"name": k, "count": n} for k, n in count(lambda c: sector(c.induty_code))],
            "group": [{"name": k, "count": n} for k, n in count(lambda c: group_label(c.ftc_group))]}


def scope_members(db, scope: str) -> tuple[list[int], str]:
    """scope → (기업 번호, 관계를 고르는 방식). within 은 이 기업들끼리만, both 는 이 기업들과 그 상대까지."""
    kind, _, name = scope.partition(":")
    if kind == "focus":
        return list(db.scalars(select(Company.company_id).where(Company.in_scope))), "both"
    listed = db.scalars(select(Company).where(Company.corp_cls.in_(LISTED))).all()
    if kind == "market":
        return [c.company_id for c in listed if MARKETS[c.corp_cls] == name], "within"
    if kind == "sector":
        return [c.company_id for c in listed if sector(c.induty_code) == name], "both"
    if kind == "group":   # 집단은 비상장 계열사까지
        return list(db.scalars(select(Company.company_id).where(Company.ftc_group == group_key(name)))), "both"
    return [c.company_id for c in listed], "within"


def company_json(c: Company) -> dict:
    # name 은 대표 이름(종목명 등), legal_name 은 등기 이름
    return {"id": c.company_id, "name": c.label, "legal_name": c.name, "stock_code": c.stock_code,
            "listed": c.corp_cls in ("Y", "K"), "group": group_label(c.ftc_group), "stage": stage(c.induty_code), "sector": sector(c.induty_code),
            "market": MARKETS.get(c.corp_cls), "in_scope": c.in_scope, "corp_code": c.corp_code}


def edge_json(db, e: dict) -> dict:
    name = lambda i: db.get(Company, i).label if i else None
    return {"type": e["type"], "label": query.LABELS[e["type"]],
            "subject_id": e["subject_id"], "subject": name(e["subject_id"]) or e["subject_name_raw"],
            "object_id": e["object_id"], "object": name(e["object_id"]) or e["object_name_raw"],
            "value": float(e["value"]) if e["value"] is not None else None, "unit": e["unit"],
            "as_of_date": e["as_of_date"], "disclosed_date": e["disclosed_date"],
            "title": e["attrs"].get("title") or e["attrs"].get("purpose"), "joint_parties": e["attrs"].get("joint_parties"),
            "pct_after": e["attrs"].get("pct_after"),
            "trust_tier": e["trust_tier"], "disclosed_by": e["disclosed_by"], "stale": e["stale"],
            "evidence": [{"rcept_no": r, "url": query.DART_VIEWER + r} for r in e["evidence"]]}


def build_graph(db, edges: list[dict], focus: set[int] = frozenset()) -> dict:
    """선 목록을 화면용 점·선으로 바꾼다. 같은 두 기업 사이의 같은 종류 관계는 선 하나로 묶는다."""
    bundles = defaultdict(list)
    for e in edges:
        if e["object_id"] and e["subject_id"] and e["object_id"] != e["subject_id"]:
            bundles[(e["subject_id"], e["object_id"], e["type"])].append(e)
    links = []
    for (source, target, rel_type), group in bundles.items():
        link = {"source": source, "target": target, "type": rel_type, "count": len(group)}
        if rel_type == "equity":
            link["value"] = float(group[0]["value"])
            link["label"] = f"지분 {link['value']:.2f}%"
        elif rel_type == "supply_contract":
            # 상대가 둘인 계약은 줄마다 전체 금액이 들어 있지만, 여기서는 한 쌍만 보므로 겹쳐 세지 않는다
            link["value"] = float(sum(e["value"] or 0 for e in group))
            link["label"] = f"공급계약 {len(group)}건 · {link['value'] / 1e8:,.0f}억 원"
        elif rel_type == "affiliate":
            link["label"] = "계열"
        else:   # 취득·처분 결정
            link["value"] = float(sum(e["value"] or 0 for e in group))
            link["label"] = f"{query.LABELS[rel_type]} {len(group)}건 · {link['value'] / 1e8:,.0f}억 원"
        links.append(link)
    ids = {i for link in links for i in (link["source"], link["target"])} | set(focus)
    degree = defaultdict(int)
    for link in links:
        degree[link["source"]] += 1
        degree[link["target"]] += 1
    nodes = [{**company_json(c), "degree": degree[c.company_id], "focus": c.company_id in focus}
             for c in db.scalars(select(Company).where(Company.company_id.in_(ids)))] if ids else []
    return {"nodes": nodes, "links": links}


# ---------- 제품: 기업이 무엇을 파는가 ----------

_product_cache: dict = {}
SHARED_BY = 2       # 첫 화면에서는 이만큼의 기업이 함께 파는 제품만 점으로 둔다
SHARERS = 12        # 한 기업을 중심으로 볼 때, 제품 하나에 붙이는 다른 기업 수 (매출 비중이 큰 순)


def product_id(name: str) -> int:
    """제품 점의 번호. 기업 번호, 질문 결과의 낱말 점(-1, -2, …)과 겹치지 않는 음수이고, 이름이 같으면 늘 같다."""
    return -(zlib.crc32(name.encode()) + 1000)


def family_id(name: str) -> int:
    """제품군 점의 번호. 같은 이름의 제품 점과 겹치지 않게 앞에 표시를 붙여 만든다."""
    return product_id("제품군:" + name)


def product_index(db, as_of: date) -> dict[int, dict[str, dict]]:
    """기업 → {제품 이름: {share 매출 비중, raw 표에 적힌 이름들, family 제품군, split 나눈 값인가}}. 기업마다 그 시점까지 나온 가장 나중 보고서의 표만 쓴다.

    표의 한 줄에 제품이 여럿 적혀 있으면 보고서에는 줄 전체의 비중만 있다. 그 비중을 제품 수로 고르게 나눠 제품마다의 몫으로 삼는다.
    실제 몫은 알 수 없으므로 어림값이고(split), 화면에는 그렇게 표시한다. 나누지 않으면 한 줄의 여덟 제품이 모두 33%로 그려진다.
    """
    hit = _product_cache.get(as_of)
    if hit and time.time() - hit[0] < META_TTL:
        return hit[1]
    latest = (select(Product.company_id, func.max(Product.rcept_no).label("rcept_no"))
              .where(Product.disclosed_date <= as_of).group_by(Product.company_id).subquery())
    index: dict[int, dict[str, dict]] = defaultdict(dict)
    codes = {(c.family, c.name): c.ksic for c in db.scalars(select(ProductCode))}
    for row in db.scalars(select(Product).join(latest, Product.rcept_no == latest.c.rcept_no)):
        if row.share_pct is not None and row.share_pct <= 0:
            continue
        families = row.std_families or [None] * len(row.std_names or [])
        count = len(row.std_names or ())
        for name, family in zip(row.std_names or (), families):
            item = index[row.company_id].setdefault(name, {"share": 0.0, "raw": [], "family": family, "split": False,
                                                           "ksic": codes.get((family, name))})
            # 비중이 없는 줄(보고서가 밝히지 않음)은 0으로 둔다. 0 이하인 줄은 위에서 걸렀으므로, 0은 "비중을 모름"만 뜻한다
            item["share"] = min(100.0, item["share"] + float(row.share_pct or 0) / count)
            item["split"] = item["split"] or count > 1
            if row.name not in item["raw"]:
                item["raw"].append(row.name)
    _product_cache[as_of] = (time.time(), index)
    return index


def _point(number: int, name: str, kind: str, members: int, sector_name: str, focus: bool = False) -> dict:
    """기업이 아닌 점(제품, 제품군, 사업 낱말). 화면이 기업과 같은 모양으로 다루도록 빈 칸을 채워 둔다."""
    return {"id": number, "name": name, "kind": kind, "stock_code": None, "listed": False, "group": None, "stage": "",
            "sector": sector_name, "market": None, "in_scope": False, "degree": members, "focus": focus}


def add_products(db, graph: dict, as_of: date, company_ids, center: int | None = None) -> dict:
    """그래프에 제품군 점, 제품 점과 선을 더한다.

    기업 → 제품(매출 비중) → 제품군. 두 곳 이상이 함께 파는 제품만 점으로 두고, 혼자 파는 제품은 그 기업을 제품군에 바로 잇는다.
    그래서 같은 제품군의 회사는 제품 이름이 달라도 제품군 점에서 만난다.
    """
    index = product_index(db, as_of)
    if center is not None:
        # 중심 기업의 제품과 제품군, 그리고 같은 제품군의 다른 기업을 그 제품군 비중이 큰 순으로 붙인다
        mine = index.get(center, {})
        families = {item["family"] for item in mine.values() if item["family"] and item["family"] != "기타"}
        weight = lambda i: sum(item["share"] for item in index[i].values() if item["family"] in families)
        peers = sorted((i for i, items in index.items() if i != center and any(item["family"] in families for item in items.values())),
                       key=lambda i: -weight(i))
        chosen, per_family = {center}, Counter()
        for company_id in peers:
            own = {item["family"] for item in index[company_id].values()} & families
            if any(per_family[family] < SHARERS for family in own):
                chosen.add(company_id)
                per_family.update(own)
        members = {i: {n: item for n, item in index[i].items() if item["family"] in families or i == center} for i in chosen}
        shared_by = 1    # 중심 기업의 제품은 혼자 파는 것도 보여 준다
    else:
        members = {i: index[i] for i in set(company_ids) & index.keys()}
        shared_by = SHARED_BY
    makers: dict[str, set] = defaultdict(set)
    for company_id, items in members.items():
        for name in items:
            makers[name].add(company_id)
    shown = {name for name, ids in makers.items() if len(ids) >= shared_by and (center is None or center in ids or len(ids) >= SHARED_BY)}
    known = {node["id"]: node for node in graph["nodes"]}
    missing = set(members) - known.keys()
    if missing:
        for c in db.scalars(select(Company).where(Company.company_id.in_(missing))):
            known[c.company_id] = {**company_json(c), "degree": 0, "focus": False}
    links, family_members, product_family = graph["links"], defaultdict(set), {}
    for company_id, items in members.items():
        direct: dict[str, dict] = {}   # 혼자 파는 제품은 제품군에 바로: 제품군 → {share, 이름들}
        about = lambda item: (NO_SHARE if item["share"] <= 0 else
                              f"매출의 약 {item['share']:.1f}% (여러 제품이 적힌 줄의 비중을 제품 수로 나눈 어림값)" if item["split"]
                              else f"매출의 {item['share']:.1f}%")
        for name, item in items.items():
            family = item["family"] if item["family"] and item["family"] != "기타" else None
            if family:
                family_members[family].add(company_id)
            raw = ", ".join(item["raw"][:3])
            if name in shown:
                product_family[name] = family
                links.append({"source": company_id, "target": product_id(name), "type": "product", "count": 1,
                              "value": round(item["share"], 2), "label": f"{about(item)} · 보고서에 적힌 이름: {raw}"})
                known[company_id]["degree"] += 1
            elif family:
                slot = direct.setdefault(family, {"share": 0.0, "names": [], "split": False})
                slot["share"] = min(100.0, slot["share"] + item["share"])
                slot["split"] = slot["split"] or item["split"]
                slot["names"].append(name)
        for family, slot in direct.items():
            links.append({"source": company_id, "target": family_id(family), "type": "product", "count": len(slot["names"]),
                          "value": round(slot["share"], 2), "label": f"{about(slot)} · {', '.join(slot['names'][:4])}"})
            known[company_id]["degree"] += 1
    for name in sorted(shown):
        family = product_family.get(name)
        known[product_id(name)] = _point(product_id(name), name, "product", len(makers[name]), family or "제품")
        if family:
            links.append({"source": product_id(name), "target": family_id(family), "type": "family", "count": 1, "value": None,
                          "label": f"제품군 {family}"})
    for family, ids in sorted(family_members.items()):
        if len(ids) >= shared_by or center is not None:
            known[family_id(family)] = _point(family_id(family), family, "family", len(ids), FAMILY_FIELD.get(family, "제품군"))
    # 제품군 점이 없는 선(한 곳뿐인 제품군)은 뺀다
    graph["links"] = [link for link in links if link["target"] in known and link["source"] in known]
    graph["nodes"] = list(known.values())
    return graph


LEVELS = ("section", "division", "family", "product")


def class_id(code: str) -> int:
    """공식 분류(대분류, 중분류) 점의 번호."""
    return product_id("분류:" + code)


def _group_of(item: dict, level: str) -> tuple[int, str, str, str] | None:
    """제품 하나가 그 범주 크기에서 속하는 묶음: (점 번호, 이름, 점 종류, 설명). 묶을 데가 없으면 None."""
    if level == "family":
        family = item["family"]
        return (family_id(family), family, "family", FAMILY_FIELD.get(family, "제품군")) if family and family != "기타" else None
    code = item.get("ksic")
    key = code and (ksic.section(code) if level == "section" else code[:2])
    if not key:
        return None
    official = f"한국표준산업분류 {'대분류' if level == 'section' else '중분류'} {key} · {ksic.name(key)}"
    return class_id(key), ksic.short(key), "class", official


def add_groups(db, graph: dict, as_of: date, company_ids, level: str, center: int | None = None) -> dict:
    """그래프에 범주 점과 `기업 → 범주` 선을 더한다. 범주는 공식 분류의 대분류·중분류이거나 제품군이다.

    선의 값은 그 범주에 드는 제품들의 매출 비중을 더한 것이다. 제품 이름까지 보려면 add_products 를 쓴다.
    """
    index = product_index(db, as_of)
    grouped: dict[int, dict[int, dict]] = {}
    points: dict[int, tuple] = {}
    for company_id in (index.keys() if center is not None else set(company_ids) & index.keys()):
        for name, item in index[company_id].items():
            group = _group_of(item, level)
            if group is None:
                continue
            points[group[0]] = group
            slot = grouped.setdefault(company_id, {}).setdefault(group[0], {"share": 0.0, "names": [], "split": False})
            slot["share"] = min(100.0, slot["share"] + item["share"])
            slot["names"].append(name)
            slot["split"] = slot["split"] or item["split"]
    if center is not None:
        # 중심 기업의 범주와, 범주마다 그 비중이 큰 다른 기업 몇 곳
        mine = set(grouped.get(center, {}))
        chosen = {center}
        for number in mine:
            peers = sorted((i for i, slots in grouped.items() if i != center and number in slots), key=lambda i: -grouped[i][number]["share"])
            chosen.update(peers[:SHARERS])
        grouped = {i: {n: slot for n, slot in grouped[i].items() if n in mine} for i in chosen if i in grouped}
    members = Counter(number for slots in grouped.values() for number in slots)
    shown = {number for number, count in members.items() if count >= (1 if center is not None else SHARED_BY)}
    known = {node["id"]: node for node in graph["nodes"]}
    missing = {i for i, slots in grouped.items() if set(slots) & shown} - known.keys()
    if missing:
        for c in db.scalars(select(Company).where(Company.company_id.in_(missing))):
            known[c.company_id] = {**company_json(c), "degree": 0, "focus": False}
    for company_id, slots in grouped.items():
        for number, slot in slots.items():
            if number not in shown:
                continue
            about = NO_SHARE if slot["share"] <= 0 else (
                f"매출의 {'약 ' if slot['split'] else ''}{slot['share']:.1f}%" + (" (나눈 어림값 포함)" if slot["split"] else ""))
            graph["links"].append({"source": company_id, "target": number, "type": "product", "count": len(slot["names"]),
                                   "value": round(slot["share"], 2), "label": f"{about} · {', '.join(slot['names'][:4])}"})
            known[company_id]["degree"] += 1
    for number in sorted(shown):
        _, name, kind, about = points[number]
        known[number] = _point(number, name, kind, members[number], about)
    graph["nodes"] = list(known.values())
    return graph


def add_product_layer(db, graph: dict, as_of: date, company_ids, level: str, center: int | None = None) -> dict:
    if level == "product":
        return add_products(db, graph, as_of, company_ids, center=center)
    return add_groups(db, graph, as_of, company_ids, level if level in LEVELS else "family", center=center)


@app.get("/api/taxonomy")
def taxonomy(db=Depends(get_db)):
    """제품을 묶는 분류 전체: 대분류 > 중분류(공식 분류) > 제품군 > 제품. 데이터 페이지가 목록으로 보여 준다."""
    hit = _product_cache.get("taxonomy")
    if hit and time.time() - hit[0] < META_TTL:
        return hit[1]
    index = product_index(db, date.today())
    tree: dict = {}
    unsure = {(c.family, c.name) for c in db.scalars(select(ProductCode).where(ProductCode.unsure))}
    for company_id, items in index.items():
        for name, item in items.items():
            code, family = item.get("ksic"), item["family"] or "기타"
            if not code:
                continue
            division = tree.setdefault(ksic.section(code), {}).setdefault(code[:2], {})
            entry = division.setdefault(family, {}).setdefault(name, {"companies": set(), "ksic": code, "unsure": (family, name) in unsure})
            entry["companies"].add(company_id)
    out = []
    for section in sorted(tree):
        divisions = []
        for code in sorted(tree[section]):
            families = []
            for family, products in tree[section][code].items():
                companies = set().union(*(p["companies"] for p in products.values()))
                families.append({"name": family, "field": FAMILY_FIELD.get(family), "companies": len(companies),
                                 "products": sorted(({"name": n, "companies": len(p["companies"]), "ksic": p["ksic"], "ksic_name": ksic.name(p["ksic"]),
                                                      "unsure": p["unsure"]} for n, p in products.items()), key=lambda x: (-x["companies"], x["name"]))})
            divisions.append({"code": code, "name": ksic.name(code), "short": ksic.short(code),
                              "families": sorted(families, key=lambda f: (-f["companies"], f["name"]))})
        out.append({"code": section, "name": ksic.name(section), "divisions": divisions})
    value = {"sections": out, "source": "한국표준산업분류 제11차 개정 (통계청 고시, 2024-07-01 시행)"}
    _product_cache["taxonomy"] = (time.time(), value)
    return value


def _directory(db) -> list[dict]:
    """찾을 수 있는 제품, 제품군, 공식 분류의 목록과 그것을 파는 기업 수. 입력 칸의 추천에 쓴다."""
    hit = _product_cache.get("directory")
    if hit and time.time() - hit[0] < META_TTL:
        return hit[1]
    index = product_index(db, date.today())
    counts: dict[tuple, set] = defaultdict(set)
    for company_id, items in index.items():
        for name, item in items.items():
            counts[("product", name, name)].add(company_id)
            if item["family"] and item["family"] != "기타":
                counts[("family", item["family"], item["family"])].add(company_id)
            if item.get("ksic"):
                counts[("class", item["ksic"][:2], ksic.short(item["ksic"][:2]))].add(company_id)
    value = [{"kind": kind, "key": key, "name": name, "companies": len(ids)} for (kind, key, name), ids in counts.items()]
    _product_cache["directory"] = (time.time(), value)
    return value


@app.get("/api/suggest")
def suggest(q: str = Query(min_length=1, max_length=30), db=Depends(get_db)):
    """적는 글에 맞는 제품, 제품군, 공식 분류. Agent를 부르지 않고 바로 그래프로 갈 수 있게 한다."""
    squeeze = lambda text: "".join(text.split()).lower()
    key = squeeze(q)
    rank = {"family": 0, "class": 1, "product": 2}
    found = [d for d in _directory(db) if key in squeeze(d["name"])]
    found.sort(key=lambda d: (squeeze(d["name"]) != key, rank[d["kind"]], -d["companies"], d["name"]))
    return found[:8]


@app.get("/api/pick")
def pick(kind: str, key: str, as_of: date, db=Depends(get_db)):
    """제품 하나, 제품군 하나, 또는 공식 분류(중분류) 하나를 파는 기업 전부를 그 점에 이어 그린다."""
    index = product_index(db, as_of)
    if kind == "product":
        number, match = product_id(key), (lambda name, item: name == key)
    elif kind == "family":
        number, match = family_id(key), (lambda name, item: item["family"] == key)
    elif kind == "class" and ksic.valid(key) and key.isalpha():   # 대분류는 글자(C)라서 코드의 앞자리로는 못 찾는다
        number, match = class_id(key), (lambda name, item: bool(item.get("ksic")) and ksic.section(item["ksic"]) == key)
    elif kind == "class" and ksic.valid(key):
        number, match = class_id(key), (lambda name, item: (item.get("ksic") or "").startswith(key))
    else:
        raise HTTPException(404, "그런 제품이나 분류가 없습니다")
    members, family_of = {}, Counter()
    for company_id, items in index.items():
        hits = [(name, item) for name, item in items.items() if match(name, item)]
        if hits:
            members[company_id] = {"share": min(100.0, sum(item["share"] for _, item in hits)), "names": [name for name, _ in hits],
                                   "split": any(item["split"] for _, item in hits)}
            family_of.update(item["family"] for _, item in hits if item["family"])
    if not members:
        raise HTTPException(404, "그 시점에 이것을 파는 기업이 없습니다")
    nodes = [{**company_json(c), "degree": 1, "focus": False} for c in db.scalars(select(Company).where(Company.company_id.in_(members)))]
    if kind == "product":
        family = family_of.most_common(1)[0][0] if family_of else None
        point = _point(number, key, "product", len(members), family or "제품", focus=True)
    elif kind == "family":
        point = _point(number, key, "family", len(members), FAMILY_FIELD.get(key, "제품군"), focus=True)
    else:
        point = _point(number, ksic.short(key), "class", len(members), f"한국표준산업분류 {key} · {ksic.name(key)}", focus=True)
    links = [{"source": company_id, "target": number, "type": "product", "count": len(m["names"]), "value": round(m["share"], 2),
              "label": (NO_SHARE if m["share"] <= 0 else f"매출의 {'약 ' if m['split'] else ''}{m['share']:.1f}%") + f" · {', '.join(m['names'][:4])}"}
             for company_id, m in members.items()]
    if kind == "product" and point["sector"] != "제품":
        # 그 제품이 속한 제품군을 한 단계 위에 둔다. 같은 제품군의 다른 제품은 제품군을 눌러 넘어가서 본다
        family = point["sector"]
        peers = {i for i, items in index.items() if any(item["family"] == family for item in items.values())}
        nodes.append(_point(family_id(family), family, "family", len(peers), FAMILY_FIELD.get(family, "제품군")))
        links.append({"source": number, "target": family_id(family), "type": "family", "count": 1, "value": None, "label": f"제품군 {family}"})
    return {"nodes": nodes + [point], "links": links}


def products_json(db, company_id: int, as_of: date) -> dict | None:
    """그 시점까지 나온 보고서의 제품 표. 주요 제품 절은 있는데 표를 읽지 못한 회사는 read 가 False 다(지어내지 않는다)."""
    latest = db.scalar(select(func.max(Product.rcept_no)).where(Product.company_id == company_id, Product.disclosed_date <= as_of))
    if latest is None:
        has_section = db.scalar(select(func.count()).select_from(BusinessSection).where(
            BusinessSection.company_id == company_id, BusinessSection.disclosed_date <= as_of,
            BusinessSection.title.like("%주요 제품%")))
        return {"read": False} if has_section else None
    doc = db.get(Document, latest)
    rows = db.scalars(select(Product).where(Product.rcept_no == latest).order_by(Product.row_no)).all()
    codes = {(c.family, c.name): c.ksic for c in db.scalars(select(ProductCode))}
    code_of = lambda r: [codes.get((family, name)) for name, family in zip(r.std_names or [], r.std_families or [])]
    return {"read": True, "rcept_no": latest, "url": query.DART_VIEWER + latest, "report": doc.report_nm.strip() if doc else None,
            "read_by": "model" if any(r.read_by == "model" for r in rows) else "rule",
            "rows": [{"segment": r.segment, "name": r.name, "share": None if r.share_pct is None else float(r.share_pct), "std_names": r.std_names or [],
                      "families": r.std_families or [], "unsure": bool(r.unsure),
                      "ksic": [code and {"code": code, "name": ksic.name(code)} for code in code_of(r)]} for r in rows]}


def parse_types(types: str | None) -> list[str]:
    chosen = [t for t in (types or "").split(",") if t in GRAPH_TYPES]
    return chosen or list(DEFAULT_TYPES)


_meta_cache: dict = {}
META_TTL = 600   # 초. 수집은 하루에 한 번이라 건수를 요청마다 다시 셀 필요가 없다


@app.get("/api/health")
def health(db=Depends(get_db)):
    """배포 환경의 예약 작업이 하루 한 번 부른다. 무료 DB는 일주일 동안 접속이 없으면 멈추기 때문이다."""
    return {"ok": db.scalar(select(func.count()).select_from(Company)) > 0}


@app.get("/api/meta")
def meta(db=Depends(get_db)):
    if _meta_cache and time.time() - _meta_cache["at"] < META_TTL:
        return _meta_cache["value"]
    _meta_cache.update(at=time.time(), value=_meta(db))
    return _meta_cache["value"]


def _meta(db) -> dict:
    first, last = db.execute(select(func.min(Relation.disclosed_date), func.max(Relation.disclosed_date))).one()
    counts = {k: v for k, v in db.execute(select(Relation.rel_type, func.count())
                                         .where(Relation.retired_at.is_(None)).group_by(Relation.rel_type)).all()}
    return {"first_date": first, "last_date": last, "today": date.today(),
            "companies": db.scalar(select(func.count()).select_from(Company)),
            "in_scope": db.scalar(select(func.count()).select_from(Company).where(Company.in_scope)),
            "documents": db.scalar(select(func.count()).select_from(Document)),
            "relations": {query.LABELS[k]: v for k, v in counts.items()}, "coverage": query.coverage(db),
            "business": business_counts(db),
            "categories": categories(db)}


def business_counts(db) -> dict:
    """사업 내용과 제품을 얼마나 담았는지. 제품 표는 읽지 못한 회사가 있어 그 수를 같이 보여 준다."""
    companies = select(func.count(func.distinct(BusinessSection.company_id)))
    return {"sections": db.scalar(select(func.count()).select_from(BusinessSection)),
            "reports": db.scalar(select(func.count(func.distinct(BusinessSection.rcept_no)))),
            "companies": db.scalar(companies),
            "companies_with_product_section": db.scalar(companies.where(BusinessSection.title.like("%주요 제품%"))),
            "companies_with_products": db.scalar(select(func.count(func.distinct(Product.company_id)))),
            "product_rows": db.scalar(select(func.count()).select_from(Product))}


@app.get("/api/companies")
def companies(q: str = Query(min_length=1), db=Depends(get_db)):
    return [company_json(c) for c in query.find_companies(db, q, limit=12)]


@app.get("/api/overview")
def overview(as_of: date, types: str | None = None, scope: str = "listed", level: str = "family", db=Depends(get_db)):
    """첫 화면의 그래프. 계열은 선이 너무 많아 그리지 않고 점의 색(집단)으로 보여 준다.

    scope: listed(상장사끼리), market:유가증권, sector:자동차, group:삼성 처럼 분류를 고르거나, focus(수집을 시작한 자동차 가치사슬).
    """
    chosen = [t for t in parse_types(types) if t != "affiliate"]
    if not chosen:
        return build_graph(db, [])
    ids, direction = scope_members(db, scope)
    if not ids:
        return build_graph(db, [])
    relation_types = [t for t in chosen if t != "product"]
    graph = build_graph(db, query.relations(db, as_of, company_ids=ids, rel_types=relation_types, direction=direction)
                        if relation_types else [])
    return add_product_layer(db, graph, as_of, ids, level) if "product" in chosen else graph


@app.get("/api/graph")
def graph(center: int, as_of: date, types: str | None = None, hops: int = Query(1, ge=1, le=2), level: str = "product",
          db=Depends(get_db)):
    """한 기업을 중심으로 hops 단계까지."""
    if db.get(Company, center) is None:
        raise HTTPException(404, "기업을 찾지 못했습니다")
    chosen = parse_types(types)
    seen, frontier, edges = {center}, {center}, []
    for _ in range(hops):
        relation_types = [t for t in chosen if t not in ("affiliate", "product")]
        found = query.relations(db, as_of, company_ids=frontier, rel_types=relation_types) if relation_types else []
        edges += found
        frontier = {i for e in found for i in (e["subject_id"], e["object_id"]) if i} - seen
        seen |= frontier
    if "affiliate" in chosen:
        # 계열은 중심 기업의 집단만 그린다. 단계를 넓히면 집단마다 별 모양이 겹쳐 읽을 수 없다
        edges += query.group_members(db, center, as_of)
    graph = build_graph(db, edges, focus={center})
    return add_product_layer(db, graph, as_of, [center], level, center=center) if "product" in chosen else graph


def business_json(db, company_id: int, as_of: date) -> dict | None:
    """그 시점까지 나온 가장 나중 정기보고서의 사업 개요와 주요 제품. 보고서에 적힌 글 그대로다."""
    latest = db.scalar(select(func.max(BusinessSection.rcept_no)).where(BusinessSection.company_id == company_id,
                                                                        BusinessSection.disclosed_date <= as_of))
    if latest is None:
        return None
    rows = {r.section_no: r for r in db.scalars(select(BusinessSection).where(
        BusinessSection.rcept_no == latest, BusinessSection.section_no.in_((0, 1, 2))))}
    doc = db.get(Document, latest)
    overview, products = rows.get(1) or rows.get(0), rows.get(2)
    return {"rcept_no": latest, "url": query.DART_VIEWER + latest, "report": doc.report_nm.strip() if doc else None,
            "disclosed_date": doc.rcept_dt if doc else None,
            "overview": overview.text[:1500] if overview else None,
            "products": products.text[:2500] if products else None,
            "cut": bool((overview and len(overview.text) > 1500) or (products and len(products.text) > 2500))}


@app.get("/api/view")
def view(kind: str, company_id: int, as_of: date, other_company_id: int | None = None, since: date | None = None, db=Depends(get_db)):
    """시각화 카드 하나 (Agent의 show_view 와 같은 것). 보고서나 링크에서 Agent 없이 바로 그릴 때 쓴다."""
    result = agent_tools.call(db, "show_view", {"kind": kind, "company_id": company_id, "as_of": as_of.isoformat(),
                                                **({"other_company_id": other_company_id} if other_company_id else {}),
                                                **({"since": since.isoformat()} if since else {})})
    if "error" in result:
        raise HTTPException(400, result["error"])
    return result["_view"]


@app.get("/api/company/{company_id}")
def company(company_id: int, as_of: date, db=Depends(get_db)):
    found = db.get(Company, company_id)
    if found is None:
        raise HTTPException(404, "기업을 찾지 못했습니다")
    edges = query.relations(db, as_of, company_ids=[company_id],
                            rel_types=["equity", "supply_contract", *query.EVENT_TYPES])
    members = query.group_members(db, company_id, as_of)
    order = lambda e: (e["type"], e["subject_id"] != company_id, -(e["value"] or 0))
    return {"company": company_json(found), "as_of": as_of, "business": business_json(db, company_id, as_of),
            "products": products_json(db, company_id, as_of),
            "relations": [edge_json(db, e) for e in sorted(edges, key=order)],
            "group": {"count": len(members),
                      "source": edge_json(db, members[0])["evidence"] if members else [],
                      "members": sorted({m["object_name_raw"] for m in members})[:200]}}


# ---------- 한눈에 보는 칸: 최근 공시, 월별 공시 건수 ----------

_insight_cache: dict = {}
FEED_TYPES = ("supply_contract", "supply_termination", "stake_acquisition", "stake_disposal")


# ---------- 화면의 글 고치기: 운영자가 화면에서 고친 글을 모든 방문자에게 보여 준다 ----------

class TextEdit(BaseModel):
    original: str = Field(min_length=1, max_length=4000)
    text: str | None = Field(default=None, max_length=4000)   # 없거나 원래 글과 같으면 고친 것을 지운다


@app.get("/api/texts")
def texts(request: Request, db=Depends(get_db)):
    """고쳐 쓴 글 전부: {원래 글: 고친 글}. owner 는 지금 요청이 고칠 수 있는 사람인지."""
    try:
        rows = db.scalars(select(SiteText)).all()
    except Exception:   # 표가 아직 없다
        rows = []
    return {"texts": {row.original: row.text for row in rows}, "owner": _is_owner(request)}


@app.put("/api/texts")
def edit_text(body: TextEdit, request: Request, db=Depends(get_db)):
    if not _is_owner(request):
        raise HTTPException(403, "운영자만 글을 고칠 수 있습니다")
    key = hashlib.sha1(body.original.encode()).hexdigest()
    row = db.get(SiteText, key)
    if body.text is None or body.text == body.original:
        if row is not None:
            db.delete(row)
    elif row is None:
        db.add(SiteText(key=key, original=body.original, text=body.text, updated_at=datetime.now()))
    else:
        row.text, row.updated_at = body.text, datetime.now()
    db.commit()
    return {"ok": True}


@app.get("/api/hot")
def hot(day: date | None = None, db=Depends(get_db)):
    """그날 함께 오른 종목군 (hot.py 가 계산해 둔 것). day 가 없으면 가장 최근 날. days 는 날짜를 고르는 띠에 쓴다."""
    rows = list(db.scalars(select(HotDay).order_by(HotDay.trade_date.desc()).limit(260)))
    if not rows:
        raise HTTPException(404, "아직 계산한 날이 없습니다")
    row = next((r for r in rows if r.trade_date == day), rows[0])
    return {**row.payload, "days": [{"day": r.trade_date.isoformat(), "market": r.payload["market"],
                                     "up": sum(1 for g in r.payload["groups"] if g["grade"] == "뚜렷함"),
                                     "down": sum(1 for g in r.payload.get("down", {}).get("groups", []) if g["grade"] == "뚜렷함")} for r in rows]}


@app.get("/api/hot/graph")
def hot_graph(day: date, group: int = Query(ge=0), side: str = "up", db=Depends(get_db)):
    """종목군 하나를 그래프로: 그 기업들, 그 사이의 관계 선, 묶어 준 제품 점. side 는 up(오른 쪽) 또는 down(내린 쪽)."""
    row = db.get(HotDay, day)
    groups = [] if row is None else row.payload["groups"] if side == "up" else row.payload.get("down", {}).get("groups", [])
    if group >= len(groups):
        raise HTTPException(404, "그런 종목군이 없습니다")
    found = groups[group]
    ids = {member["id"] for member in found["members"]}
    edges = [e for e in query.relations(db, day, company_ids=ids, rel_types=["equity", "affiliate", "supply_contract"])
             if e["subject_id"] in ids and e["object_id"] in ids]
    graph = build_graph(db, edges, focus=ids)
    index = product_index(db, day)
    for name in found["why"]:
        holders = {i: index[i][name] for i in ids if name in index.get(i, {})}
        if not holders:   # 관계 이름(계열, 지분)이거나 그날의 제품 표에 없다
            continue
        family = next((item["family"] for item in holders.values() if item["family"]), None)
        graph["nodes"].append(_point(product_id(name), name, "product", found["of"], family or "제품", focus=True))
        graph["links"] += [{"source": i, "target": product_id(name), "type": "product", "count": 1, "value": round(item["share"], 2),
                            "label": NO_SHARE if item["share"] <= 0 else f"매출의 {'약 ' if item['split'] else ''}{item['share']:.1f}%"}
                           for i, item in holders.items()]
    return graph


class Holding(BaseModel):
    id: int
    qty: float | None = Field(default=None, ge=0, le=1e12)   # 보유 수량. 관심 종목은 비운다


class PortfolioAsk(BaseModel):
    items: list[Holding] = Field(max_length=80)
    days: int = Field(default=30, ge=1, le=90)


@app.post("/api/portfolio")
def portfolio_view(body: PortfolioAsk, db=Depends(get_db)):
    """내 종목 탭(portfolio.py). 목록은 방문자 브라우저에만 있고 서버는 받은 목록을 정리해 돌려줄 뿐 저장하지 않는다."""
    from . import portfolio
    return portfolio.summary(db, [(item.id, item.qty) for item in body.items], body.days, date.today())


@app.get("/api/insights")
def insights(as_of: date, db=Depends(get_db)):
    """그 날짜까지의 최근 공시와, 최근에 바뀐 것(정정·해지·철회)."""
    hit = _insight_cache.get(as_of)
    if hit and time.time() - hit[0] < META_TTL:
        return hit[1]
    recent = []
    rows = db.scalars(select(Relation).where(Relation.rel_type.in_(FEED_TYPES), Relation.retired_at.is_(None),
                                             Relation.disclosed_date <= as_of, Relation.subject_company_id.is_not(None))
                      .order_by(Relation.disclosed_date.desc(), Relation.rcept_no.desc()).limit(60)).all()
    seen = set()
    for r in rows:
        if r.rcept_no in seen:
            continue
        seen.add(r.rcept_no)
        subject, obj = db.get(Company, r.subject_company_id), db.get(Company, r.object_company_id) if r.object_company_id else None
        recent.append({"rcept_no": r.rcept_no, "url": query.DART_VIEWER + r.rcept_no, "date": r.disclosed_date,
                       "type": r.rel_type, "label": query.LABELS[r.rel_type],
                       "subject_id": subject.company_id, "subject": subject.label,
                       "object_id": obj and obj.company_id, "object": obj.label if obj else r.object_name_raw,
                       "value": float(r.value_num) if r.value_num is not None else None,
                       "title": (r.attrs or {}).get("title") or (r.attrs or {}).get("purpose")})
        if len(recent) == 14:
            break
    # 최근에 바뀐 것: 정정, 해지, 철회. 한 번 공시된 사실이 그 뒤에 달라진 경우다
    changed = []
    documents = db.scalars(select(Document).where(
        Document.doc_type.in_(("supply_contract", "event")), Document.rcept_dt <= as_of,
        or_(Document.is_correction, Document.report_nm.like("%해지%"), Document.report_nm.like("%철회%")))
        .order_by(Document.rcept_no.desc()).limit(40)).all()
    for doc in documents:
        row = db.scalars(select(Relation).where(Relation.rcept_no == doc.rcept_no, Relation.retired_at.is_(None)).limit(1)).first()
        if row is None:
            continue
        attrs = row.attrs or {}
        kind = "철회" if "철회" in doc.report_nm else "해지" if "해지" in doc.report_nm else "정정"
        filer = db.get(Company, doc.company_id)
        changed.append({"rcept_no": doc.rcept_no, "url": query.DART_VIEWER + doc.rcept_no, "date": doc.rcept_dt, "kind": kind,
                        "company_id": filer.company_id, "company": filer.label,
                        "what": attrs.get("title") or attrs.get("purpose") or row.object_name_raw,
                        "reason": attrs.get("correction_reason") or attrs.get("reason")})
        if len(changed) == 14:
            break
    value = {"recent": recent, "changed": changed}
    _insight_cache[as_of] = (time.time(), value)
    return value


# ---------- Agent에게 묻기 (유료 API를 부른다) ----------

ASK_MODEL = os.environ.get("ASK_MODEL", "claude-haiku-5-5")
ASK_DAILY_LIMIT = int(os.environ.get("ASK_DAILY_LIMIT", "200"))        # 하루 전체 질문 수
ASK_VISITOR_LIMIT = int(os.environ.get("ASK_VISITOR_LIMIT", "10"))     # 방문자 한 명의 하루 질문 수
ASK_TYPES = {label: key for key, label in query.LABELS.items()}
_ask_ready = False


class Said(BaseModel):
    question: str = Field(max_length=300)
    answer: str = Field(max_length=6000)


class Ask(BaseModel):
    question: str = Field(min_length=2, max_length=300)
    # 같은 대화의 앞선 질문과 답 (글만). "그중 가장 큰 곳은?" 같은 이어지는 질문을 알아듣는 데 쓴다
    history: list[Said] = Field(default_factory=list, max_length=4)


def _history(body: Ask) -> list[tuple[str, str]]:
    return [(said.question, said.answer) for said in body.history if said.question.strip() and said.answer.strip()]


def _visitor(request: Request) -> str:
    # Vercel 이 바깥 서버로 넘길 때 방문자 IP 는 x-vercel-forwarded-for 에 있다. 그 사이의 Tailscale Funnel 이 x-forwarded-for 를 Vercel 의 IP 로 바꿔 쓴다
    address = (request.headers.get("x-vercel-forwarded-for") or request.headers.get("x-forwarded-for")
               or (request.client.host if request.client else "")).split(",")[0].strip()
    return hashlib.sha256((address + os.environ.get("ASK_SALT", "company-graph")).encode()).hexdigest()[:16]


OWNER = "owner"   # 운영자가 물은 것은 이 이름으로 적어 두고, 방문자들의 하루 한도에서 뺀다


def _is_owner(request: Request) -> bool:
    """운영자인가. 운영자에게는 횟수 한도를 적용하지 않는다. 배포된 서버에서는 ASK_OWNER_KEY 와 같은 값을 X-Owner-Key 로 보내야 한다."""
    # 내 컴퓨터에서 띄운 서버에 내 컴퓨터로 들어온 요청은 운영자다 (배포된 서버에는 이런 요청이 없다)
    local = (not os.environ.get("VERCEL") and "x-forwarded-for" not in request.headers
             and request.client is not None and request.client.host in ("127.0.0.1", "::1"))
    key = os.environ.get("ASK_OWNER_KEY", "")
    return local or (len(key) >= 16 and hmac.compare_digest(request.headers.get("x-owner-key", "").encode(), key.encode()))


def _asked_today(db, visitor: str | None = None) -> int:
    since = datetime.now() - timedelta(hours=24)
    conditions = [AskLog.asked_at >= since, AskLog.visitor == visitor if visitor else AskLog.visitor != OWNER]
    return db.scalar(select(func.count()).select_from(AskLog).where(*conditions)) or 0


@app.get("/api/ask/status")
def ask_status(request: Request, db=Depends(get_db)):
    """질문을 받을 수 있는 상태인지와 남은 횟수."""
    _prepare_ask()
    enabled = bool(os.environ.get("ANTHROPIC_API_KEY")) or os.name == "nt"
    if _is_owner(request):
        return {"enabled": enabled, "model": ASK_MODEL, "left_today": None, "left_for_you": None, "owner": True}
    return {"enabled": enabled, "model": ASK_MODEL,
            "left_today": max(0, ASK_DAILY_LIMIT - _asked_today(db)),
            "left_for_you": max(0, ASK_VISITOR_LIMIT - _asked_today(db, _visitor(request)))}


def _prepare_ask():
    global _ask_ready
    if not _ask_ready:
        Base.metadata.create_all(_engine, tables=[AskLog.__table__])
        _ask_ready = True


NO_SHARE = "매출 비중은 보고서에 없음"
GRAPH_COMPANIES = 500  # 질문 결과 그래프에 그리는 기업 수의 상한
AROUND_COMPANIES = 24   # 한 기업만 물었을 때 함께 그리는 상대의 수
CONTEXT_COMPANIES = 160  # Agent가 강조한 기업 둘레에 덧그리는 기업 수의 상한


_listed_names: dict[int, str] = {}


def listed_names(db) -> dict[int, set[str]]:
    """상장사 번호 → 비교하기 좋게 다듬은 이름. 답의 글에 어느 회사가 나왔는지 찾는 데 쓴다."""
    if not _listed_names:
        from .names import normalize
        _listed_names.update({c.company_id: {normalize(c.name), normalize(c.label)}
                              for c in db.scalars(select(Company).where(Company.corp_cls.in_(LISTED)))})
    return _listed_names


class _Found:
    """Agent가 도구로 조회한 기업과 관계를 모아, 화면이 그릴 그래프로 만든다.

    답의 글은 다 적지 못해 일부만 적으므로 그래프가 전체를 보여 준다. 제품 표에서 찾은 회사는 모두 그리고,
    답에 이름이 나온 회사는 반드시 그래프에 있고 크게 보이게 한다.
    """

    def __init__(self, as_of: date | None = None):
        self.as_of = as_of or date.today()                # 둘레를 덧그릴 때 이날까지의 공시만 본다 (뉴스 메모는 뉴스 전날)
        self.companies: set[int] = set()
        self.focus: set[int] = set()
        self.links: dict[tuple, dict] = {}
        self.products: dict[str, dict[int, float]] = {}   # 제품이나 제품군 → {기업: 매출 비중(%)}
        self.families: set[str] = set()                   # products 의 이름 가운데 제품군인 것
        self.topics: dict[str, dict[int, int]] = {}       # 사업 낱말 → {기업: 보고서에 나온 횟수}
        self.ranked: list[int] = []                       # 찾은 순서대로의 기업. 상한에 걸리면 앞에서부터 그린다
        self.calls = 0                                    # 도구를 부른 횟수. 0이면 조회 없이 답한 것(거절 등)이라 그릴 것이 없다
        self.shown: dict | None = None                    # Agent가 show_on_graph 로 정한 것: {"highlight": [...], "also": [...]}. 있으면 어림 대신 이것을 따른다
        self.receipts: set[str] = set()                   # get_filings 로 읽은 공시. 그 공시의 상대 기업을 선으로 잇는다
        self.views: list[dict] = []                       # Agent가 화면 도구의 views 로 띄운 시각화 카드 (값은 서버가 채운 것)

    def relation(self, item: dict):
        subject, obj = item["subject"].get("company_id"), item["object"].get("company_id")
        self.companies.update(i for i in (subject, obj) if i)
        if subject and obj and subject != obj:
            link = self.links.setdefault((subject, obj, ASK_TYPES.get(item["type"], "supply_contract")),
                                         {"count": 0, "value": None, "unit": item.get("unit"), "seen": set()})
            receipt = tuple(item.get("rcept_no") or ())
            if receipt in link["seen"]:
                return   # 같은 공시가 여러 도구 결과에 나왔다
            if not link["seen"]:
                link["count"], link["value"] = 0, None   # 건수만 알던 선을 실제 공시로 다시 센다
            link["seen"].add(receipt)
            link["count"] += 1
            if item.get("value") is not None:
                link["value"] = item["value"] if item.get("unit") == "%" else (link["value"] or 0) + item["value"]

    def take(self, name: str, arguments: dict, result: dict):
        self.calls += 1
        if "error" in result:
            return
        self.views += result.get("_views", [])   # 화면 도구의 views 로 띄운 시각화 카드
        if name == "find_company" and len(result["candidates"]) == 1:
            self.focus.add(result["candidates"][0]["company_id"])
        elif name == "get_relations":
            self.focus.add(result["company"]["company_id"])
            for item in result["relations"]:
                self.relation(item)
        elif name == "find_paths":
            self.focus.update((result["from"]["company_id"], result["to"]["company_id"]))
            for path in result["paths"]:
                for item in path:
                    self.relation(item)
        elif name == "read_skill":   # skills.TOOL
            self.calls -= 1   # 규칙을 읽은 것이지 조회가 아니다
        elif name == "show_on_graph":   # agent_tools.SCREEN_TOOL
            self.calls -= 1   # 조회가 아니다
            also = [int(i) for i in arguments.get("also") or []][:40]
            self.shown = {"highlight": [c["company_id"] for c in result["highlight"]], "also": also}
            self.companies.update(self.shown["highlight"] + also)
        elif name == "get_price_moves":
            groups = result.get("groups", []) + [g for day in result.get("days", []) for g in day["groups"]]
            for group in groups[:8]:   # 종목군의 종목을 그리고, 그 사이의 관계는 _around 가 잇는다
                ids = [m["company_id"] for m in group["members"]]
                self.companies.update(ids)
                self.ranked += [i for i in ids if i not in self.ranked]
            if "company" in result:
                self.focus.add(result["company"]["company_id"])
        elif name == "find_disclosers":
            target = arguments.get("counterparty_id")
            for company in result["companies"][:80]:
                self.companies.add(company["company_id"])
                if target:
                    self.focus.add(target)
                    self.links.setdefault((company["company_id"], target, arguments["rel_type"]),
                                          {"count": company["new"] + company["corrections"], "value": None, "unit": None, "seen": set()})
        elif name == "find_by_product":
            # Agent에게는 비중이 큰 50곳만 갔지만 그래프는 찾은 회사를 모두 그린다. 표준 이름에 걸린 것이 없으면 찾은 낱말을 점으로 쓴다
            for company_id, share, labels in result["_graph"]:
                self.ranked.append(company_id)
                for label, kind in labels:
                    if kind == "family":
                        self.families.add(label)
                    shares = self.products.setdefault(label, {})
                    shares[company_id] = max(shares.get(company_id, 0.0), share)
        elif name == "search_business":
            for company_id, matched in result["_graph"]:
                self.ranked.append(company_id)
                for word, count in matched:
                    self.topics.setdefault(word, {})[company_id] = count
        elif name in ("get_business", "get_products", "get_filings"):
            company_id = result["company"]["company_id"]
            self.focus.add(company_id)
            if name == "get_filings":
                self.receipts.update(f["rcept_no"] for f in result.get("filings", []) if f.get("contents"))
            # 제품 표를 읽었으면 그 회사의 제품을 점으로 그린다 (한 줄에 여럿이면 줄의 비중을 나눈다. 비중이 큰 8개까지)
            rows = sorted(result.get("products") or [], key=lambda row: -(row["share_pct"] or 0)) if name == "get_products" else []
            shown = 0
            for row in rows:
                for product in row["products"] if shown < 8 else []:
                    shares = self.products.setdefault(product["name"], {})
                    shares[company_id] = max(shares.get(company_id, 0.0), round((row["share_pct"] or 0) / len(row["products"]), 2))
                    shown += 1
        elif name in ("get_major_holders", "get_insider_trades", "get_financials", "get_capital_events", "get_dividends"):
            self.focus.add(result["company"]["company_id"])
            for row in result.get("holders", []):   # 5% 보고자가 원장의 기업이면 함께 그린다
                if row.get("reporter_company") and row.get("status") == "5% 이상":
                    self.companies.add(row["reporter_company"]["company_id"])
        elif name == "list_companies":
            self.companies.update(c["company_id"] for c in result["companies"][:80])

    def _link(self, edge: dict):
        """원장에서 읽은 관계 한 줄(query.relations 의 모양)을 선으로 더한다."""
        subject, obj = edge["subject_id"], edge["object_id"]
        if not subject or not obj or subject == obj:
            return
        self.companies.update((subject, obj))
        link = self.links.setdefault((subject, obj, edge["type"]), {"count": 0, "value": None, "unit": edge["unit"], "seen": set()})
        receipt = (edge["rcept_no"],)
        if receipt in link["seen"] or any(edge["rcept_no"] in seen for seen in link["seen"]):
            return
        link["seen"].add(receipt)
        link["count"] += 1
        if edge["value"] is not None:
            link["value"] = float(edge["value"]) if edge["type"] == "equity" else (link["value"] or 0) + float(edge["value"])

    def _contracts(self, db):
        """get_filings 로 읽은 공시의 상대 기업을 잇는다. 도구 결과에는 상대의 이름만 있어서 원장에서 다시 찾는다."""
        if not self.receipts:
            return
        receipts = list(self.receipts)[:200]
        for edge in query.relations(db, self.as_of, company_ids=list(self.focus), rel_types=["supply_contract", *query.EVENT_TYPES]):
            if edge["rcept_no"] in receipts and edge["type"] not in ("equity", "affiliate"):
                self._link(edge)

    def _around(self, db):
        """기업 한두 곳만 묻고 관계는 조회하지 않은 질문("○○ 근황 어때")이면 점 하나만 남는다.
        그럴 때는 그 기업의 지분과 공급계약 가운데 큰 것을 함께 그려, 그 기업이 어디에 놓여 있는지 보이게 한다."""
        # 제품 점에라도 이어져 있으면 혼자가 아니다 (제품 비중을 비교하는 질문에 계약 상대를 수십 곳 덧그리지 않는다)
        linked = {i for source, target, _ in self.links for i in (source, target)}
        linked |= {i for members in (*self.products.values(), *self.topics.values()) for i in members}
        alone = [i for i in self.focus if i not in linked]
        if not alone or len(self.focus) > 3:
            return
        for company_id in alone:
            edges = query.relations(db, self.as_of, company_ids=[company_id], rel_types=["equity", "supply_contract"])
            edges = [e for e in edges if e["subject_id"] and e["object_id"]]
            other = lambda e: e["object_id"] if e["subject_id"] == company_id else e["subject_id"]
            seen = set()
            for edge in sorted(edges, key=lambda e: -(float(e["value"]) if e["value"] is not None else 0)):
                if len(seen) >= AROUND_COMPANIES and other(edge) not in seen:
                    continue
                seen.add(other(edge))
                self._link(edge)

    def _context(self, db, centers: list[int], per: int) -> set[int]:
        """강조한 기업이 어디에 놓여 있는지: 큰 주주와 출자 대상, 상장 계열사, 공급계약 상대를 선과 함께 더한다.
        Agent가 강조한 기업만 그리면 재무·공시 질문의 그래프가 점 하나로 끝나서(평가 답 41개 중 36개가 다섯 점 이하) 둘레를 옅게 덧그린다."""
        added: set[int] = set()
        listed = listed_names(db).keys()
        for center in centers:
            edges = [e for e in query.relations(db, self.as_of, company_ids=[center], rel_types=["equity", "affiliate", "supply_contract"])
                     if e["subject_id"] and e["object_id"] and e["subject_id"] != e["object_id"]]
            other = lambda e: e["object_id"] if e["subject_id"] == center else e["subject_id"]
            # 지분은 큰 것, 계열은 상장사, 공급계약은 금액이 큰 것부터. 셋을 고루 섞는다
            groups = [sorted([e for e in edges if e["type"] == "equity"], key=lambda e: -float(e["value"] or 0)),
                      [e for e in edges if e["type"] == "affiliate" and other(e) in listed],
                      sorted([e for e in edges if e["type"] == "supply_contract"], key=lambda e: -float(e["value"] or 0))]
            seen: set[int] = set()
            for round_ in range(max(map(len, groups), default=0)):
                for group in groups:
                    if round_ < len(group) and (len(seen) < per or other(group[round_]) in seen):
                        seen.add(other(group[round_]))
                        self._link(group[round_])
            added |= seen
        return added

    def graph(self, db, answer: str = "") -> dict:
        from .names import normalize

        if self.calls == 0:   # 조회 없이 답했다(매수·매도 판단을 거절한 경우 등). 그릴 것이 없다
            return {"nodes": [], "links": []}
        self._contracts(db)
        self._around(db)
        products = {name: dict(members) for name, members in self.products.items()}
        topics = {word: dict(members) for word, members in self.topics.items()}

        # 답에 이름이 나온 회사는 크게 보인다. 조회 결과에 있던 회사만 본다 ("뉴트리션"이라는 낱말에서 뉴트리를 찾지 않게).
        # 긴 이름부터 찾고 찾은 자리는 지운다 ("SK하이닉스"에서 이닉스를, "현대모비스"에서 모비스를 또 찾지 않게)
        candidates = self.companies | self.focus | set(self.ranked)
        names = [(name, company_id) for company_id, known in listed_names(db).items() for name in known]
        unlisted = candidates - listed_names(db).keys()
        if unlisted:
            names += [(name, c.company_id) for c in db.scalars(select(Company).where(Company.company_id.in_(unlisted)))
                      for name in {normalize(c.name), normalize(c.label)}]
        text, mentioned = normalize(answer), set()
        for name, company_id in sorted(set(names), key=lambda pair: -len(pair[0])):
            if len(name) >= 2 and name in text:
                text = text.replace(name, "\0" * len(name))
                if company_id in candidates:
                    mentioned.add(company_id)
        if self.shown:   # Agent가 정했다: 강조는 그 기업들만. 둘레(조회에서 본 관계, 큰 주주·출자·계열·계약 상대)는 옅게 덧그린다
            focus = set(self.shown["highlight"])
            ids = focus | set(self.shown["also"])
            for source, target, _ in list(self.links):   # 조회하면서 본 관계 가운데 강조한 기업에 닿는 것
                if len(ids) >= CONTEXT_COMPANIES:
                    break
                if source in focus or target in focus:
                    ids.update((source, target))
            centers = self.shown["highlight"][:6]
            room = max(0, CONTEXT_COMPANIES - len(ids))
            if centers and room:
                ids |= set(list(self._context(db, centers, min(AROUND_COMPANIES, room // len(centers))))[:room])
        else:
            focus = self.focus | mentioned
            ids = set(focus)
            for company_id in [*self.ranked, *sorted(self.companies)]:
                if len(ids) >= GRAPH_COMPANIES:
                    break
                ids.add(company_id)

        links, degree = [], Counter()
        for (source, target, rel_type), link in self.links.items():
            if source not in ids or target not in ids:
                continue
            label = query.LABELS[rel_type]
            if rel_type == "equity" and link["value"] is not None:
                label = f"지분 {link['value']:.2f}%"
            elif link["value"]:
                label = f"{label} {link['count']}건 · {link['value'] / 1e8:,.0f}억 원"
            elif link["count"] > 1:
                label = f"{label} {link['count']}건"
            links.append({"source": source, "target": target, "type": rel_type, "count": link["count"],
                          "value": link["value"] if rel_type == "equity" else None, "label": label})
            degree[source] += 1
            degree[target] += 1

        # 3. 답에 나왔는데 어디에도 이어지지 않은 회사는 자기 제품에 잇는다 (매출 비중이 큰 둘)
        linked = set(degree) | {i for members in (*products.values(), *topics.values()) for i in members}
        own = product_index(db, self.as_of)
        for company_id in mentioned - linked:
            for name, item in sorted(own.get(company_id, {}).items(), key=lambda x: -x[1]["share"])[:2]:
                products.setdefault(name, {})[company_id] = round(item["share"], 2)

        # 4. 제품 점과 낱말 점. 이름이 같으면 제품 점 하나로 합친다
        extra = []
        for name, members in products.items():
            members = {i: share for i, share in members.items() if i in ids}
            mentions = {i: n for i, n in topics.pop(name, {}).items() if i in ids and i not in members}
            if not members and not mentions:
                continue
            # 제품군으로 찾은 것은 제품군 점, 낱말로 찾은 것은 제품 점
            is_family = name in self.families
            number = family_id(name) if is_family else product_id(name)
            extra.append(_point(number, name, "family" if is_family else "product", len(members) + len(mentions),
                                FAMILY_FIELD.get(name, "제품군") if is_family else "제품", focus=True))
            for company_id, share in members.items():
                links.append({"source": company_id, "target": number, "type": "product", "count": 1, "value": share,
                              "label": NO_SHARE if share <= 0 else f"매출의 {share:.1f}%"})
                degree[company_id] += 1
            for company_id, count in mentions.items():
                links.append({"source": company_id, "target": number, "type": "business", "count": count, "value": None,
                              "label": f"보고서의 사업 내용에 '{name}' {count}번"})
                degree[company_id] += 1
        for number, (word, members) in enumerate(topics.items(), 1):
            members = {i: n for i, n in members.items() if i in ids}
            if not members:
                continue
            # 낱말 점의 번호는 음수로 준다. 기업 번호와 겹치지 않게
            extra.append(_point(-number, word, "topic", len(members), "사업 낱말", focus=True))
            for company_id, count in members.items():
                links.append({"source": company_id, "target": -number, "type": "business", "count": count, "value": None,
                              "label": f"보고서의 사업 내용에 '{word}' {count}번"})
                degree[company_id] += 1
        nodes = [{**company_json(c), "degree": degree[c.company_id], "focus": c.company_id in focus,
                  "mentioned": c.company_id in mentioned}
                 for c in db.scalars(select(Company).where(Company.company_id.in_(ids)))] if ids else []
        return {"nodes": nodes + extra, "links": links}


def _admit(body: Ask, request: Request, db) -> tuple[str, str, int]:
    """질문을 받을 수 있는지 보고, 받으면 먼저 센다. (다듬은 질문, 방문자, 기록 번호)"""
    _prepare_ask()
    visitor = OWNER if _is_owner(request) else _visitor(request)
    if visitor != OWNER and _asked_today(db, visitor) >= ASK_VISITOR_LIMIT:
        raise HTTPException(429, f"한 사람이 하루에 물을 수 있는 횟수({ASK_VISITOR_LIMIT}번)를 다 썼습니다. 내일 다시 물어 주세요.")
    if visitor != OWNER and _asked_today(db) >= ASK_DAILY_LIMIT:
        raise HTTPException(429, "오늘 받을 수 있는 질문을 다 받았습니다. 미리 돌려 둔 예시는 '평가' 탭에서 볼 수 있습니다.")
    question = " ".join(body.question.split())
    entry = AskLog(asked_at=datetime.now(), visitor=visitor, question=question[:300], ok=False)
    db.add(entry)
    db.commit()   # 답이 오기 전에 먼저 센다. 동시에 여러 번 눌러도 상한을 넘지 않게
    return question, visitor, entry.ask_id


def _answered(db, question: str, visitor: str, ask_id: int, result: dict, found: _Found) -> dict:
    """Agent의 답을 화면에 줄 모양으로 만든다. 출처와 그래프는 답의 글과 따로, 원장에서 다시 찾아 붙인다."""
    entry = db.get(AskLog, ask_id)
    entry.ok, entry.tokens, entry.seconds = True, sum(result["usage"].values()), result["seconds"]
    db.commit()
    # 출처: 답에 적힌 접수번호 가운데 조회 결과에 실제로 있었던 공시
    cited = [no for no in result["cited"] if no not in result["cited_not_in_results"]]
    documents = {d.rcept_no: d for d in db.scalars(select(Document).where(Document.rcept_no.in_(cited))).all()} if cited else {}
    sources = [{"rcept_no": no, "url": query.DART_VIEWER + no,
                "company": documents[no].company_id and db.get(Company, documents[no].company_id).label,
                "report": documents[no].report_nm.strip(), "filed": documents[no].rcept_dt.isoformat()}
               if no in documents else {"rcept_no": no, "url": query.DART_VIEWER + no, "company": None, "report": None, "filed": None}
               for no in cited]
    graph = found.graph(db, result["answer"])
    mentioned = [{"id": n["id"], "name": n["name"]} for n in graph["nodes"] if not n.get("kind") and n.get("mentioned")]
    highlight = (found.shown or {}).get("highlight") or sorted(found.focus)
    page = pages.draft(question, result, found.views, mentioned, highlight, found.calls)
    made = None
    if result.get("page_spec"):   # Agent가 save_page 로 짠 페이지. 서버 안에서 만든 설계도라 서명 없이 저장한다
        spec = result["page_spec"]
        body = {"question": spec["question"], "as_of": spec["as_of"], "blocks": spec["blocks"], "companies": mentioned, "highlight": highlight, "source": "agent"}
        try:
            pages.ensure_table(_engine)
            made = pages.store(db, body, visitor, owner=visitor == OWNER, title=spec["title"])
        except pages.PageError as error:
            made = {"error": str(error)}
        page = None   # 페이지를 따로 만들었으니 답을 다시 남기는 단추는 두지 않는다
    return {"question": question, "answer": result["answer"], "followups": result.get("followups", []),
            "as_of": result["as_of"], "model": result["model"],
            "seconds": result["seconds"], "tokens": entry.tokens,
            "tools": [{"name": c["tool"], "input": c["input"], "total": c["total"], "error": c["error"]} for c in result["tool_calls"]],
            "unverified_citations": result["cited_not_in_results"],
            "sources": sources,
            "graph": graph,
            "views": found.views,
            **({"page": page} if page else {}),
            **({"made_page": made} if made else {}),
            "left_for_you": None if visitor == OWNER else max(0, ASK_VISITOR_LIMIT - _asked_today(db, visitor))}


UNAVAILABLE = "지금은 Agent가 답할 수 없습니다. 잠시 뒤에 다시 시도해 주세요."


@app.post("/api/ask")
def ask(body: Ask, request: Request, db=Depends(get_db)):
    """질문 하나를 Agent에게 넘기고, 답과 함께 조회된 기업·관계를 그래프로 돌려준다."""
    from . import agent   # anthropic 패키지는 여기서만 필요하다

    question, visitor, ask_id = _admit(body, request, db)
    found = _Found()
    try:
        result = agent.answer(question, model=ASK_MODEL, as_of=date.today(), max_turns=8, on_result=found.take, history=_history(body))
    except Exception as error:   # 키가 없거나 API가 실패한 경우. 방문자에게는 사정만 알린다
        raise HTTPException(503, UNAVAILABLE) from error
    return _answered(db, question, visitor, ask_id, result, found)


@app.post("/api/ask/stream")
def ask_stream(body: Ask, request: Request, db=Depends(get_db)):
    """ask 와 같되, 답을 만들어지는 대로 흘려보낸다 (Server-Sent Events).

    사건: tool(지금 부르는 도구와 입력), text(답의 글 조각), turn(도구 결과를 받고 새로 쓰기 시작),
    done(ask 가 돌려주는 것과 같은 값), error(사유). 횟수 초과 같은 거절은 흘려보내기 전에 보통의 오류 응답으로 준다.
    """
    from . import agent

    question, visitor, ask_id = _admit(body, request, db)
    events: queue.Queue = queue.Queue()

    history = _history(body)
    def work():
        found = _Found()
        try:
            def took(name, arguments, result):
                found.take(name, arguments, result)
                for view in result.get("_views", []):
                    events.put(("view", view))   # 답의 글보다 먼저 카드를 그릴 수 있게 바로 보낸다
            result = agent.answer(question, model=ASK_MODEL, as_of=date.today(), max_turns=8, on_result=took,
                                  history=history, on_event=lambda kind, value: events.put((kind, value)))
            with session(_engine) as own:   # 요청의 DB 연결은 응답을 흘려보내는 동안 닫힐 수 있어서 따로 연다
                events.put(("done", _answered(own, question, visitor, ask_id, result, found)))
        except Exception:
            events.put(("error", UNAVAILABLE))

    threading.Thread(target=work, daemon=True).start()

    def stream():
        while True:
            try:
                kind, value = events.get(timeout=10)
            except queue.Empty:
                yield ": 기다리는 중\n\n"   # 사이에 있는 장비가 연결을 끊지 않게
                continue
            yield f"event: {kind}\ndata: {json.dumps(value, ensure_ascii=False, default=str)}\n\n"
            if kind in ("done", "error"):
                return

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})


class ReportAsk(BaseModel):
    company_id: int


@app.post("/api/report/stream")
def report_stream(body: ReportAsk, request: Request, db=Depends(get_db)):
    """기업 분석 보고서(report.py)를 항목이 끝나는 대로 흘려보낸다. 질문 한 번으로 센다.
    사건: section(항목 하나: 제목, 글, 카드, 근거), done(보고서 전체), error(사유)."""
    from . import report

    # 평가 10판 처음 보는 회사에서 기준 미달이라 공개하지 않는다. 화면 단추를 숨겨도 주소를 직접 부르면 비용이 나가므로 서버에서도 막는다
    if os.environ.get("REPORT_ENABLED") != "1":
        raise HTTPException(404, "기업 분석 보고서는 아직 공개하지 않았습니다")
    company = db.get(Company, body.company_id)
    if company is None or not company.stock_code:
        raise HTTPException(404, "상장사만 보고서를 만들 수 있습니다")
    _, visitor, ask_id = _admit(Ask(question=f"[보고서] {company.label}"), request, db)
    events: queue.Queue = queue.Queue()

    def work():
        try:
            result = report.build(body.company_id, date.today(), on_section=lambda section: events.put(("section", section)))
            with session(_engine) as own:
                entry = own.get(AskLog, ask_id)
                entry.ok, entry.tokens, entry.seconds = True, sum(result["usage"].values()), result["seconds"]
                own.commit()
            result["markdown"] = report.markdown(result)
            events.put(("done", result))
        except Exception:
            events.put(("error", UNAVAILABLE))

    threading.Thread(target=work, daemon=True).start()

    def stream():
        while True:
            try:
                kind, value = events.get(timeout=10)
            except queue.Empty:
                yield ": 기다리는 중\n\n"
                continue
            yield f"event: {kind}\ndata: {json.dumps(value, ensure_ascii=False, default=str)}\n\n"
            if kind in ("done", "error"):
                return

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})


# ---------- 뉴스 메모 Agent (유료 API를 부른다. 질문 한 번으로 센다) ----------

_searches: dict[str, list[float]] = defaultdict(list)
SEARCH_LIMIT, SEARCH_WINDOW = 30, 600   # 방문자 한 명이 10분에 30번까지 (Google 에 너무 자주 묻지 않게)


@app.get("/api/news-search")
def news_search(request: Request, q: str = Query(min_length=2, max_length=60)):
    """회사나 주제로 최근 7일 기사 제목을 찾는다 (Google 뉴스 RSS, 무료. Claude를 부르지 않아 질문 횟수에서 빼지 않는다).
    제목, 언론사, 날짜, 원문 링크만 돌려준다. 주가·시황 기사는 뺀다."""
    from . import news_search as search

    _count_search(request)
    items = search.search(q)
    if items is None:
        raise HTTPException(503, "뉴스 검색이 잠시 안 됩니다. 제목을 직접 넣어 주세요")
    return {"q": " ".join(q.split()), "days": search.DAYS, "items": items}


def _count_search(request: Request):
    who, now = _visitor(request), time.time()
    recent = [t for t in _searches[who] if now - t < SEARCH_WINDOW]
    if len(recent) >= SEARCH_LIMIT:
        raise HTTPException(429, "너무 자주 찾았습니다. 몇 분 뒤에 다시 해 주세요")
    _searches[who] = recent + [now]


@app.get("/api/news-link")
def news_link(request: Request, url: str = Query(min_length=10, max_length=1000)):
    """붙여 넣은 기사 주소에서 제목, 언론사, 기사 날짜만 읽는다 (무료, 질문 횟수에서 빼지 않는다. 본문은 남기지 않는다).
    서버 안쪽 주소를 열게 하는 공격을 막는 검사는 news_link.py 에 있다. 날짜를 못 찾으면 day 는 null 이다."""
    from . import news_link as link

    _count_search(request)   # 뉴스 찾기와 같은 한도를 함께 쓴다
    try:
        return link.look(url)
    except link.LinkError as e:
        raise HTTPException(422, str(e))


class MemoAsk(BaseModel):
    title: str = Field(min_length=5, max_length=200)
    text: str | None = Field(default=None, max_length=4000)   # 기사 앞부분 (선택). 모델에게 자료로만 넘긴다
    day: date | None = None                                    # 뉴스가 나온 날. 비우면 오늘. 조회는 그 전날까지의 공시로 한다
    source: str | None = Field(default=None, max_length=60)   # 검색이나 링크로 고른 기사면 언론사
    via: Literal["search", "link"] | None = None              # 뉴스 찾기에서 골랐는지, 링크를 넣었는지


def _memo_answered(db, out: dict, found: _Found, ask_id: int, visitor: str) -> dict:
    entry = db.get(AskLog, ask_id)
    entry.ok, entry.tokens, entry.seconds = True, sum(out["usage"].values()), out["seconds"]
    db.commit()
    return {**memo_json(db, out, found), "left_for_you": None if visitor == OWNER else max(0, ASK_VISITOR_LIMIT - _asked_today(db, visitor))}


def memo_graph(db, memo: dict | None, as_of: date) -> dict:
    """메모의 주인공과 관련 종목을 강조하고, 그 둘레의 지분·계열·공급계약을 옅게 덧그린 그래프 (as_of 까지의 공시로)."""
    if not memo:
        return {"nodes": [], "links": []}
    found = _Found(as_of)
    ids = [s["company_id"] for s in memo["subjects"]] + [r["company_id"] for r in memo["related"]]
    found.shown, found.calls = {"highlight": ids, "also": []}, 1
    found.companies.update(ids)
    return found.graph(db)


def memo_json(db, out: dict, found: _Found) -> dict:
    """메모를 화면에 줄 모양으로: 근거 공시의 보고서 이름과 낸 회사, 빠진 종목의 이름, 메모의 회사를 강조한 그래프."""
    graph = {"nodes": [], "links": []}
    if out["memo"]:
        ids = [s["company_id"] for s in out["memo"]["subjects"]] + [r["company_id"] for r in out["memo"]["related"]]
        found.shown = {"highlight": ids, "also": []}
        found.companies.update(ids)
        graph = found.graph(db)
    from .news_agent import view   # anthropic 패키지는 여기서만 필요하다
    return {**view(db, out), "graph": graph, "left_for_you": None}


@app.post("/api/memo/stream")
def memo_stream(body: MemoAsk, request: Request, db=Depends(get_db)):
    """뉴스 한 건을 news_agent 에 넘겨, 조회하는 과정과 메모를 흘려보낸다 (Server-Sent Events).

    사건: say(Agent가 조회 사이에 쓴 말), tool(부르는 도구와 입력), result(그 결과의 건수와 찾은 기업),
    check(메모를 검사해 고치게 한 까닭), memo(검사를 마친 메모를 받음), done(전체), error(사유)."""
    from . import news_agent
    from .news_search import kst_today

    today = kst_today()   # 화면은 한국 날짜를 보낸다. 서버(UTC)의 날짜로 막으면 한국 아침 9시 전의 오늘 뉴스가 막힌다
    day = body.day or today
    if not date(2025, 1, 2) <= day <= today:
        raise HTTPException(422, "뉴스 날짜는 2025-01-02부터 오늘까지로 적어 주세요")
    title = " ".join(body.title.split())
    _, visitor, ask_id = _admit(Ask(question=f"[뉴스 분석] {title}"[:300]), request, db)
    source = " ".join((body.source or "").split()) or None
    news = {"title": title, "date": day.isoformat(), "text": (body.text or "").strip() or None,
            "source": source, "kind": {"search": "검색해 고른 기사", "link": "링크로 넣은 기사"}.get(body.via, "붙여 넣은 기사")}
    events: queue.Queue = queue.Queue()

    def work():
        found = _Found(day - timedelta(days=1))
        try:
            out = news_agent.run(news, model=ASK_MODEL, on_event=lambda kind, value: events.put((kind, value)), on_result=found.take,
                                 check_numbers=True, plan=True)
            with session(_engine) as own:
                events.put(("done", _memo_answered(own, out, found, ask_id, visitor)))
        except Exception:
            events.put(("error", UNAVAILABLE))

    threading.Thread(target=work, daemon=True).start()

    def stream():
        while True:
            try:
                kind, value = events.get(timeout=10)
            except queue.Empty:
                yield ": 기다리는 중\n\n"
                continue
            yield f"event: {kind}\ndata: {json.dumps(value, ensure_ascii=False, default=str)}\n\n"
            if kind in ("done", "error"):
                return

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})


# ---------- 매일 아침 Agent가 스스로 고른 뉴스의 메모 (daily_memos.py 가 쌓는다. 읽기만 하므로 무료) ----------

_memos_ready = False


def _prepare_memos():
    global _memos_ready
    if not _memos_ready:   # 매일 작업이 처음 돌기 전에도 목록이 비어 있을 뿐 오류가 나지 않게
        Base.metadata.create_all(_engine, tables=[NewsMemo.__table__])
        _memos_ready = True


@app.get("/api/memos")
def daily_memos(db=Depends(get_db)):
    """최근 7일 동안 Agent가 고른 뉴스와 메모의 목록 (최근 날부터)."""
    _prepare_memos()
    latest = db.scalar(select(func.max(NewsMemo.news_date)))
    if latest is None:
        return []
    rows = db.scalars(select(NewsMemo).where(NewsMemo.news_date >= latest - timedelta(days=6))
                      .order_by(NewsMemo.news_date.desc(), NewsMemo.memo_id)).all()
    return _memo_items(db, rows)


def _memo_items(db, rows: list) -> list[dict]:
    """매일 분석 목록의 한 줄들 (제목, 주인공, 고른 까닭, 이어진 종목 수, 뉴스 뒤 한 줄)."""
    if not rows:
        return []
    names = {c.company_id: c.label for c in db.scalars(select(Company).where(Company.company_id.in_({r.company_id for r in rows if r.company_id})))}
    return [{"id": r.memo_id, "day": r.news_date.isoformat(), "title": r.title, "source": r.source, "company": names.get(r.company_id),
             "picked": r.picked, "related": len((r.result.get("memo") or {}).get("related", [])), "glance": glance}
            for r, glance in zip(rows, _memo_glances(db, rows))]


def _memo_glances(db, rows: list) -> list[dict]:
    """목록에서 열지 않고 보는 한 줄: 주인공의 뉴스 뒤 누적 %, 보통 종목 대비, 뉴스 뒤 주인공의 공시 수와 금액이 뉴스와 같은 것."""
    subjects = [[s["company_id"] for s in (r.result.get("memo") or {}).get("subjects", [])] for r in rows]
    moves = memo_prices.last_changes(db, [(r.news_date, ids) for r, ids in zip(rows, subjects)])
    afters = [date.fromisoformat(r.result["as_of"]) for r in rows]
    filed = memo_followups.filings_after(db, sorted({cid for ids in subjects for cid in ids}), min(afters),
                                         max(afters) + timedelta(days=memo_followups.WINDOW)) if rows else []
    out = []
    for r, ids, move, after in zip(rows, subjects, moves, afters):
        until = (after + timedelta(days=memo_followups.WINDOW)).isoformat()
        mine = [dict(f) for f in filed if f["company_id"] in ids and after.isoformat() < f["filed"] <= until]
        first = ids[0] if ids else None
        change = move["companies"].get(first)
        out.append({"days": move["days"], "change": change,
                    "vs_median": None if change is None or move["median"] is None else round(change - move["median"], 2),
                    **memo_followups.summarize(mine, r.title)})
    return out


@app.get("/api/memo-prices")
def memo_price_moves(day: date, ids: str = Query(max_length=400), db=Depends(get_db)):
    """뉴스 메모의 회사들이 뉴스 뒤에 어떻게 움직였는지 (뉴스 전 거래일 종가 대비 누적 %, 시장은 시가총액 가중). 가격은 내보내지 않는다."""
    try:
        company_ids = [int(x) for x in ids.split(",") if x.strip()][:20]
    except ValueError:
        raise HTTPException(400, "ids 는 쉼표로 이은 숫자입니다")
    return memo_prices.memo_prices(db, day, company_ids)


@app.get("/api/memo-followups")
def memo_followup_filings(after: date, ids: str = Query(max_length=400), title: str = Query("", max_length=300), db=Depends(get_db)):
    """분석의 조회 시점 뒤에 주인공이 낸 공시(공급계약·해지, 지분 취득·처분, 증자·사채·자기주식 결정)와, 뉴스 제목의 금액과 같은지."""
    try:
        company_ids = [int(x) for x in ids.split(",") if x.strip()][:10]
    except ValueError:
        raise HTTPException(400, "ids 는 쉼표로 이은 숫자입니다")
    return memo_followups.memo_followups(db, after, company_ids, title)


@app.get("/api/memo-scoreboard")
def memo_scoreboard(db=Depends(get_db)):
    """매일 분석 전체에서 뉴스가 전한 금액이 주인공의 공시로 뒤따라 확인된 수 (뉴스 종류별)."""
    _prepare_memos()
    return memo_followups.scoreboard(db)


@app.get("/api/memos/{memo_id}")
def daily_memo(memo_id: int, db=Depends(get_db)):
    """메모 하나: 화면이 다시 보여 줄 사건과 결과. 그래프는 메모의 회사로 그때(조회 시점)의 공시에서 만든다."""
    _prepare_memos()
    row = db.get(NewsMemo, memo_id)
    if row is None:
        raise HTTPException(404, "그런 분석이 없습니다")
    result = dict(row.result)
    result["graph"] = memo_graph(db, result.get("memo"), date.fromisoformat(result["as_of"]))
    result["left_for_you"] = None
    # 같은 회사가 주인공인 다른 날의 분석 (기간 제한 없이 최근 것부터 10건)
    others = db.scalars(select(NewsMemo).where(NewsMemo.company_id == row.company_id, NewsMemo.memo_id != row.memo_id)
                        .order_by(NewsMemo.news_date.desc(), NewsMemo.memo_id.desc()).limit(10)).all() if row.company_id else []
    return {"news": {"title": row.title, "day": row.news_date.isoformat()}, "events": row.events, "result": result,
            "picked": row.picked, "link": row.link, "source": row.source, "others": _memo_items(db, others)}


class SavePage(BaseModel):
    draft: dict
    sig: str = Field(max_length=128)


def _page_error(error: "pages.PageError") -> HTTPException:
    return HTTPException(error.status, str(error))


@app.post("/api/pages")
def save_page(body: SavePage, request: Request, db=Depends(get_db)):
    """답 하나를 페이지로 남긴다. 답을 낼 때 서버가 붙인 설계도와 서명(page)을 그대로 돌려받는다. Claude는 부르지 않는다."""
    pages.ensure_table(_engine)
    owner = _is_owner(request)
    try:
        return pages.create(db, body.draft, body.sig, OWNER if owner else _visitor(request), owner=owner)
    except pages.PageError as error:
        raise _page_error(error) from error
    except (KeyError, TypeError, ValueError) as error:
        raise HTTPException(400, "페이지 설계도의 모양이 맞지 않습니다") from error


@app.get("/api/pages/{slug}")
def read_page(slug: str, basis: str = "made", db=Depends(get_db)):
    """페이지 하나. 카드는 이때 DB에서 채운다. basis=today 면 카드만 오늘 기준이다."""
    from fastapi.responses import JSONResponse

    pages.ensure_table(_engine)
    try:
        page = pages.read(db, slug, basis)
    except pages.PageError as error:
        raise _page_error(error) from error
    # 방문자가 만든 글이라 검색엔진이 모으지 않게 한다
    return JSONResponse(json.loads(json.dumps(page, ensure_ascii=False, default=str)), headers={"X-Robots-Tag": "noindex"})


@app.delete("/api/pages/{slug}")
def delete_page(slug: str, request: Request, db=Depends(get_db)):
    """만든 사람(지우기 열쇠 X-Edit-Key)이나 운영자만 지운다."""
    pages.ensure_table(_engine)
    try:
        pages.delete(db, slug, request.headers.get("x-edit-key"), owner=_is_owner(request))
    except pages.PageError as error:
        raise _page_error(error) from error
    return {"deleted": slug}
