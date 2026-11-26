"""해시 사슬 기록. 줄마다 앞 줄의 해시(prev)와 자기 해시(hash)를 담아, 중간의 한 줄을 고치거나 지우면 verify 가 그 줄을 찾는다.

금융보안원 AI 에이전트 보안 평가기준 ⑰(로깅 및 감사체계)에 맞추려는 것이다. 고치는 것 자체를 막지는 못하고, 고친 것을 드러낸다.
"""
import hashlib
import json
import threading
from datetime import datetime
from pathlib import Path

GENESIS = "0" * 64
_lock = threading.Lock()


def _digest(prev: str, body: dict) -> str:
    text = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256((prev + text).encode("utf-8")).hexdigest()


def _last_hash(path: Path) -> str:
    if not path.exists() or path.stat().st_size == 0:
        return GENESIS
    with path.open("rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - 65536))
        # 바이트로 나눈 뒤 마지막 줄만 푼다. 64KB 앞에서 자른 자리가 한글 글자 가운데일 수 있어, 통째로 풀면 UnicodeDecodeError 가 난다 [고침 11-26]
        tail = [line for line in f.read().split(b"\n") if line.strip()]
    return json.loads(tail[-1].decode("utf-8"))["hash"] if tail else GENESIS


def append(path: Path, record: dict) -> dict:
    """기록 한 줄을 더하고 그 줄을 돌려준다. 시각(at)이 없으면 넣는다."""
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {"at": datetime.now().isoformat(timespec="milliseconds"), **record}
    with _lock:
        prev = _last_hash(path)
        line = {**body, "prev": prev, "hash": _digest(prev, body)}
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
    return line


def read(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def verify(path: Path) -> list[int]:
    """사슬이 끊긴 줄 번호(1부터). 비어 있으면 처음부터 끝까지 맞다."""
    bad: list[int] = []
    prev = GENESIS
    if not path.exists():
        return bad
    for n, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not raw.strip():
            continue
        try:
            line = json.loads(raw)
            body = {k: v for k, v in line.items() if k not in ("prev", "hash")}
            ok = line.get("prev") == prev and line.get("hash") == _digest(prev, body)
            prev = line.get("hash", "")
        except (ValueError, AttributeError):
            ok = False
        if not ok:
            bad.append(n)
    return bad
