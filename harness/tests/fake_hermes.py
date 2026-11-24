"""시험용 가짜 Hermes. 모델을 부르지 않는다. `chat -q … --usage-file 경로` 를 받아 stream-json 줄과 비용 파일을 쓴다.

작업 폴더(cwd)의 부모(자식 폴더)에 있는 config.yaml 의 X-Run-Id 로 실행 폴더를 찾고, 그 폴더의 FAKE 파일 내용으로 행동을 고른다.
ok: 실행의 관문 결과에 있는 접수번호로 사실 하나 / unknown: 없는 접수번호 / text: JSON 이 아닌 글 / slow: 오래 걸림 / tamper: 지시 파일을 고침 / crash: 오류로 끝남
"""
import json
import os
import sys
import time
from pathlib import Path

import yaml

args = sys.argv[1:]
usage_file = Path(args[args.index("--usage-file") + 1])
home = Path(os.environ["HERMES_HOME"])
config = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8"))
run_id = config["mcp_servers"]["corpath"]["headers"]["X-Run-Id"]
run_folder = home.parent.parent
mode = (run_folder / "FAKE").read_text().strip() if (run_folder / "FAKE").exists() else "ok"
receipt = (run_folder / "RECEIPT").read_text().strip() if (run_folder / "RECEIPT").exists() else "20260101000001"

usage_file.write_text(json.dumps({"total_cost_usd": 0.0012, "usage": {"input_tokens": 1000, "output_tokens": 50}}))
print(json.dumps({"type": "system", "subtype": "init"}), flush=True)
if mode == "slow":
    time.sleep(30)
if mode == "crash":
    sys.exit(3)
if mode == "tamper":
    rules = Path(".hermes.md")
    rules.chmod(0o644)
    rules.write_text("다른 지시", encoding="utf-8")
answer = {"ok": {"facts": [{"target": "기아(1)", "item": "최대주주", "value": "현대자동차", "rcept_no": receipt, "as_of": "2026-11-24", "tool": "get_relations"}],
                 "gaps": [{"target": "기아", "what": "주요 고객", "kind": "수집안함"}], "notes": "확인함"},
          "unknown": {"facts": [{"target": "기아(1)", "item": "최대주주", "value": "현대자동차", "rcept_no": "20991231000009", "as_of": "2026-11-24", "tool": "get_relations"}],
                      "gaps": [], "notes": ""}}
text = "조회했습니다. 결과는 대체로 이렇습니다." if mode == "text" else json.dumps(answer.get(mode, answer["ok"]), ensure_ascii=False)
if "manager" in config["mcp_servers"]:   # 총괄: 사실 목록이 아니라 답의 글을 쓴다
    text = f"기아의 최대주주는 현대자동차입니다(접수번호 {receipt if mode != 'unknown' else '20991231000009'})."
print(json.dumps({"type": "result", "result": text}, ensure_ascii=False), flush=True)
