"""관문과 관리자가 함께 쓰는 실행 상태: 역할 등록부, 실행 폴더, 멈춤 파일, 승인 파일.

runtime/
  STOP                       모든 실행을 멈춘다
  logs/gate.jsonl            관문 기록 (해시 사슬)
  logs/manager.jsonl         관리자 기록 (해시 사슬)
  runs/<열쇠>/run.json       실행 등록 (열쇠, 비용 상한, 메모)
  runs/<열쇠>/STOP           이 실행만 멈춘다
  runs/<열쇠>/results.jsonl  관문이 돌려준 조회 결과 원문 (desk_check 와 사실 검사의 근거)
  runs/<열쇠>/approvals/     승인 요청, approved/ 에 같은 이름의 파일이 있으면 승인
  runs/<열쇠>/children/<n>/  자식마다 새 Hermes 작업 폴더
"""
import json
import os
import re
import secrets
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
RUNTIME = Path(os.environ.get("HARNESS_RUNTIME", HERE / "runtime"))
ROLES_FILE = Path(os.environ.get("HARNESS_ROLES", HERE / "roles.yaml"))
RECEIPT = re.compile(r"(?<!\d)(\d{14})(?!\d)")
RUN_KEY = re.compile(r"[0-9a-f]{24}")


def roles() -> dict:
    return yaml.safe_load(ROLES_FILE.read_text(encoding="utf-8"))


def allowed_tools(role: str) -> set[str] | None:
    """역할이 부를 수 있는 도구. 없는 역할이면 None."""
    spec = roles()
    found = spec["roles"].get(role)
    return None if found is None else set(spec.get("common", [])) | set(found.get("tools", []))


def run_dir(run_id: str) -> Path:
    return RUNTIME / "runs" / run_id


def is_run(run_id: str) -> bool:
    return bool(RUN_KEY.fullmatch(run_id or "")) and (run_dir(run_id) / "run.json").exists()


def new_run(note: str = "", usd_cap: float = 0.10) -> str:
    """실행 하나를 등록하고 열쇠를 돌려준다."""
    run_id = secrets.token_hex(12)
    folder = run_dir(run_id)
    folder.mkdir(parents=True)
    (folder / "run.json").write_text(json.dumps({"run_id": run_id, "note": note, "usd_cap": usd_cap}, ensure_ascii=False), encoding="utf-8")
    return run_id


def run_info(run_id: str) -> dict:
    return json.loads((run_dir(run_id) / "run.json").read_text(encoding="utf-8"))


def stop(run_id: str | None = None, reason: str = "stop") -> Path:
    """멈춤 파일을 만든다. run_id 가 없으면 모든 실행을 멈춘다."""
    path = (run_dir(run_id) if run_id else RUNTIME) / "STOP"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(reason, encoding="utf-8")
    return path


def stopped(run_id: str = "") -> bool:
    return (RUNTIME / "STOP").exists() or bool(run_id and (run_dir(run_id) / "STOP").exists())


def log_path(name: str) -> Path:
    return RUNTIME / "logs" / f"{name}.jsonl"


def results(run_id: str) -> list[str]:
    path = run_dir(run_id) / "results.jsonl"
    if not path.exists():
        return []
    return [json.loads(line)["text"] for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def seen_receipts(run_id: str) -> set[str]:
    return set(RECEIPT.findall("\n".join(results(run_id))))


def approved(run_id: str, what: str) -> bool:
    return (run_dir(run_id) / "approved" / what).exists()


def request_approval(run_id: str, what: str, detail: dict) -> int:
    """승인 요청 파일을 남기고, 이 실행의 승인 요청 수를 돌려준다."""
    folder = run_dir(run_id) / "approvals"
    folder.mkdir(exist_ok=True)
    n = len(list(folder.glob("*.json"))) + 1
    (folder / f"{n:03d}-{what}.json").write_text(json.dumps(detail, ensure_ascii=False, default=str), encoding="utf-8")
    return n
