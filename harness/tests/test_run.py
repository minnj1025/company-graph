"""실행기 시험. 가짜 Hermes 로 총괄을 돌린다(무료)."""
import json
import sys
from pathlib import Path

import pytest

from harness import run, runs
from harness.manager import app as manager

FAKE = Path(__file__).with_name("fake_hermes.py")
RECEIPT = "20261020000123"


@pytest.fixture(autouse=True)
def runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(runs, "RUNTIME", tmp_path / "runtime")
    monkeypatch.setattr(manager, "hermes_command", lambda: [sys.executable, str(FAKE)])
    real_new_run = runs.new_run

    def new_run(note="", usd_cap=0.10):   # 가짜 Hermes 가 쓸 접수번호와 관문 결과를 미리 둔다
        run_id = real_new_run(note, usd_cap)
        folder = runs.run_dir(run_id)
        (folder / "RECEIPT").write_text(RECEIPT)
        runs.gate_dir(run_id).mkdir(parents=True)
        (runs.gate_dir(run_id) / "results.jsonl").write_text(json.dumps({"tool": "get_relations", "text": f'{{"rcept_no": "{RECEIPT}"}}'}) + "\n")
        return run_id
    monkeypatch.setattr(runs, "new_run", new_run)
    return tmp_path


def questions(tmp_path: Path, n: int) -> Path:
    path = tmp_path / "q.json"
    path.write_text(json.dumps([{"id": f"D0{i}", "question": "기아의 최대주주는?", "as_of": "2026-11-24", "split": False}
                                for i in range(1, n + 1)], ensure_ascii=False), encoding="utf-8")
    return path


def test_writes_record_per_question(tmp_path):
    out = tmp_path / "out"
    assert run.main([str(questions(tmp_path, 2)), "--out", str(out), "--usd-cap", "1"]) == 0
    result = json.loads((out / "D01.json").read_text(encoding="utf-8"))
    assert result["cited"] == [RECEIPT] and result["cited_not_in_results"] == []
    assert result["agents"][0]["role"] == "lead" and result["cost_usd"] == pytest.approx(0.0012)
    assert result["ledger_ok"] == {"gate": True, "manager": True}
    assert (out / "D02.json").exists()
    assert json.loads((out / "run.json").read_text())["total_usd"] == pytest.approx(0.0024)


def test_first_runs_one_question(tmp_path):
    out = tmp_path / "out"
    run.main([str(questions(tmp_path, 3)), "--out", str(out), "--usd-cap", "1", "--first"])
    assert sorted(p.name for p in out.glob("D*.json")) == ["D01.json"]


def test_skip_leaves_out_questions_already_run(tmp_path):
    out = tmp_path / "out"
    run.main([str(questions(tmp_path, 3)), "--out", str(out), "--usd-cap", "1", "--skip", "D01, D03"])
    assert sorted(p.name for p in out.glob("D*.json")) == ["D02.json"]


def test_total_cap_stops_remaining_questions(tmp_path):
    out = tmp_path / "out"
    run.main([str(questions(tmp_path, 3)), "--out", str(out), "--usd-cap", "0.001"])
    assert sorted(p.name for p in out.glob("D*.json")) == ["D01.json"]   # 첫 문항이 $0.0012 를 써서 상한을 넘김


def test_stop_file_stops_before_next_question(tmp_path):
    runs.stop()
    out = tmp_path / "out"
    run.main([str(questions(tmp_path, 2)), "--out", str(out), "--usd-cap", "1"])
    assert list(out.glob("D*.json")) == []
