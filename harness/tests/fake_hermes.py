"""시험용 가짜 Hermes. 모델을 부르지 않는다. 진짜 v0.23.3 과 같은 모양으로 받고 쓴다(11-25 이미지 소스로 확인):
`--usage-file 경로 chat --query-file 파일 --oneshot --format stream-json --source tool` →
stream-json 줄(init … result{text, tokens, exit_code}) 과 usage 파일(estimated_cost_usd, 토큰 수, total_including_auxiliary).

작업 폴더(cwd)의 부모(자식 폴더)에 있는 config.yaml 의 X-Run-Id 로 실행 폴더를 찾고, 그 폴더의 FAKE 파일 내용으로 행동을 고른다.
ok: 실행의 관문 결과에 있는 접수번호로 사실 하나 / unknown: 없는 접수번호 / text: JSON 이 아닌 글 / slow: 오래 걸림 / tamper: 지시 파일을 고침 / crash: 오류로 끝남
nocost: usage 파일에 비용이 없음(토큰으로 계산) / nousage: usage 파일도 result 줄도 없음(상한으로 셈)
"""
import json
import os
import sys
import time
from pathlib import Path

import yaml

args = sys.argv[1:]
if args == ["--version"]:
    print("Hermes Agent v0.23.3 (가짜)")
    sys.exit(0)
assert args.index("--usage-file") < args.index("chat"), "--usage-file 은 chat 앞(최상위)에 온다"
usage_file = Path(args[args.index("--usage-file") + 1])
query = Path(args[args.index("--query-file") + 1]).read_text(encoding="utf-8")
home = Path(os.environ["HERMES_HOME"])
config = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8"))
run_id = config["mcp_servers"]["corpath"]["headers"]["X-Run-Id"]
run_folder = home.parent.parent
mode = (run_folder / "FAKE").read_text().strip() if (run_folder / "FAKE").exists() else "ok"
receipt = (run_folder / "RECEIPT").read_text().strip() if (run_folder / "RECEIPT").exists() else "20260101000001"

report = {"estimated_cost_usd": 0.0011, "cost_status": "estimated", "input_tokens": 1000, "output_tokens": 50, "cache_read_tokens": 0,
          "cache_write_tokens": 0, "total_tokens": 1050, "model": "claude-haiku-5-5", "provider": "anthropic", "completed": True,
          "failed": False, "total_including_auxiliary": {"estimated_cost_usd": 0.0012, "total_tokens": 1100, "api_calls": 2}}
if mode == "nocost":
    report.update(estimated_cost_usd=None, cost_status="unknown", total_including_auxiliary={"estimated_cost_usd": None})
if mode != "nousage":
    usage_file.write_text(json.dumps(report))
print(json.dumps({"type": "system", "subtype": "init", "model": "", "session_id": ""}), flush=True)
if mode == "nousage":
    sys.exit(1)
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
print(json.dumps({"type": "result", "session_id": "s1", "exit_code": 0, "text": text,
                  "tokens": {"input": 1000, "output": 50, "total": 1050, "cache_read": 0, "cache_write": 0}, "duration_ms": 10},
                 ensure_ascii=False), flush=True)
