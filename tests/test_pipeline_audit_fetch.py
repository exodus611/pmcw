"""Red-first regression for pmcw-pipeline-check live run window.

Live failure on 2026-12-07 22:02Z: four `Project memory check` runs (#9, #8, #7,
#6) sat above daily-scan #26 in `/actions/runs?per_page=4`, so the seam reported
`DAILY_RUN_MISSING` even though #26 completed/success, and hid #7 startup_failure
behind newer green memory runs.
"""
from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / ".agents/skills/pmcw-pipeline-check/scripts/check_pipeline_audit.py"


def _load_seam():
    spec = importlib.util.spec_from_file_location("check_pipeline_audit_live", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _run(rid: int, num: int, name: str, path: str, sha: str, concl: str) -> dict:
    return {
        "id": rid,
        "run_number": num,
        "name": name,
        "path": path,
        "head_sha": sha,
        "status": "completed",
        "conclusion": concl,
        "created_at": "2026-12-07T21:58:41Z",
        "jobs_url": f"https://api.github.com/repos/exodus611/pmcw/actions/runs/{rid}/jobs",
    }


def test_daily_scan_and_prior_memory_failure_survive_four_memory_runs(monkeypatch):
    seam = _load_seam()
    fixture = json.loads(
        (REPO / ".agents/skills/pmcw-pipeline-check/evals/fixture_completed_26.json").read_text(encoding="utf-8")
    )
    daily26 = copy.deepcopy(next(r for r in fixture["runs"] if r["run_number"] == 26))
    daily26["jobs_url"] = "https://api.github.com/repos/exodus611/pmcw/actions/runs/47895909545/jobs"
    daily26["created_at"] = "2026-12-07T18:53:19Z"
    mem_path = ".github/workflows/statefile.yml"
    mem9 = _run(47928911973, 9, "Project memory check", mem_path, "bac11ba5ede3afaa38ff242e173b301d6d3007c1", "success")
    mem8 = _run(47901019471, 8, "Project memory check", mem_path, "83f7be9d63b9ff9ae34731e96493e9392190fe0c", "success")
    mem7 = _run(47900536486, 7, "Project memory check", mem_path, "edec26cf72128c78ac7aaa58af856edf84710b82", "startup_failure")
    mem6 = _run(47896421556, 6, "Project memory check", mem_path, "6a2abc6", "success")
    calls: list[str] = []

    def fake_gh_json(url: str) -> dict:
        calls.append(url)
        if "workflows/daily-scan.yml/runs" in url:
            return {"total_count": 26, "workflow_runs": [daily26]}
        if "workflows/statefile.yml/runs" in url:
            return {"total_count": 9, "workflow_runs": [mem9, mem8, mem7, mem6]}
        if "/actions/runs?" in url:
            # Exactly the live blind spot: top-4 global runs are all memory CI.
            return {"total_count": 35, "workflow_runs": [mem9, mem8, mem7, mem6]}
        if url.endswith("/actions/runs/47895909545/jobs"):
            return {"jobs": [{"steps": daily26["steps"]}]}
        if "/jobs" in url:
            return {"jobs": []}
        raise AssertionError(f"unexpected URL: {url}")

    monkeypatch.setattr(seam, "_gh_json", fake_gh_json)
    runs = seam.fetch_public_runs()
    data = copy.deepcopy(fixture)
    data["runs"] = runs
    res = seam.audit(data, REPO)

    assert "DAILY_RUN_MISSING" not in res["errors"], f"blind to daily #26: {res['errors']}"
    assert res["daily_run_id"] == 47895909545
    assert res["verdict"] == "PIPELINE_OK"
    blob = "\n".join(res["notes"] + [res["text"]])
    assert "47900536486" in blob and "startup_failure" in blob, f"#7 startup_failure hidden: {blob}"
    # Budget guard: targeted list calls + jobs only for the selected daily run.
    assert sum(1 for u in calls if u.endswith("/jobs")) <= 2, calls
