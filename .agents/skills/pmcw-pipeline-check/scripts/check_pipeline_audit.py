#!/usr/bin/env python3
"""Read-only PMCW pipeline audit: workflow triggers/steps, Actions runs, real OOS gate, private tree, PAT.

Exit codes: 0 = no audit errors (an in-progress run is reported honestly, not as success),
1 = audit errors found, 2 = audit could not run (missing input or real gate import failed).
No secrets are read or sent: public Actions REST is unauthenticated; private state is read
from a local worktree supplied with --private.
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import re
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[4]
SKILL_ROOT = Path(__file__).resolve().parents[1]
DAILY_PATH = ".github/workflows/daily-scan.yml"
DAILY_NAME = "pmcw daily scan + ML shadow"
PAT_EXPIRES_AT = "2027-02-03T20:14:00Z"

PROTOCOL_PATHS = (
    "NOTES.md", "AGENTS.md", "CHANGELOG.md", "DECISIONS.md", "PMCW.md",
    "docs/", "docs/**", "tools/", "tools/**", ".agents/", ".agents/**",
    ".claude/", ".claude/**", "memory/", "memory/**",
)
REQUIRED_CODE_PATHS = (
    "scanner.py", "ml/**", "tests/**", "publish_bundle_to_private_repo.py", DAILY_PATH,
)
REQUIRED_STEP_IDS = (
    "checkout", "setup_python", "install", "tests", "restore_cache", "load_watchlist",
    "load_rotation", "scanner", "export_inputs", "backfill", "train", "score",
    "rotation", "publish_bundle", "quota_guard", "run_status", "ensure_state",
    "save_cache", "cleanup",
)
ALWAYS_STEP_IDS = ("quota_guard", "run_status", "save_cache", "cleanup")
BUNDLE_ALLOWED = {
    "watchlist.json", "scan_stats.json", "ml/ml_scores.json", "ml/LATEST_REPORT.md",
    "ml/challenger_report.json", "ml/dataset.parquet", "ml/challenger_model.joblib",
    "ml/book_snapshots.parquet", "ml/rotation.json", "ml/DASHBOARD.html", "ml/DASHBOARD.md",
}
PRIVATE_REQUIRED = (
    "NOTES.md", "AGENTS.md", "docs/master-block-v5.6.txt", "docs/reference-v5.6.txt",
    "tools/checkpoint.py", "ml/README.md",
)


class AuditInputError(RuntimeError):
    pass


def _gh_json(url: str) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "pmcw-pipeline-audit/1.0", "Accept": "application/vnd.github+json"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.load(resp)


RUN_FIELDS = ("id", "run_number", "name", "workflow_id", "path", "head_sha", "status", "conclusion", "created_at")
STATEFILE_PATH = ".github/workflows/statefile.yml"


def _run_brief(r: dict[str, Any]) -> dict[str, Any]:
    item = {k: r.get(k) for k in RUN_FIELDS}
    item["jobs_url"] = r.get("jobs_url")
    item["steps"] = []
    return item


def _is_daily(r: dict[str, Any]) -> bool:
    return r.get("path") == DAILY_PATH or r.get("name") == DAILY_NAME


def _is_memory(r: dict[str, Any]) -> bool:
    return r.get("path") == STATEFILE_PATH or r.get("name") == "Project memory check"


def fetch_public_runs(per_page: int = 4) -> list[dict[str, Any]]:
    """Merge global page-1 with per-workflow feeds; hydrate jobs only for daily runs.

    Global `/actions/runs?per_page=4` goes blind as soon as 4+ `Project memory
    check` runs sit above the latest `daily-scan` (seen live 2026-12-07 22:02Z).
    """
    base = "https://api.github.com/repos/exodus611/pmcw/actions"
    general = [_run_brief(r) for r in _gh_json(f"{base}/runs?per_page={per_page}").get("workflow_runs", [])]
    daily_feed = [_run_brief(r) for r in _gh_json(f"{base}/workflows/daily-scan.yml/runs?per_page=2").get("workflow_runs", [])]
    mem_feed = [_run_brief(r) for r in _gh_json(f"{base}/workflows/statefile.yml/runs?per_page=5").get("workflow_runs", [])]

    # Keep global order for other workflows; per-workflow feeds own their own order.
    out: list[dict[str, Any]] = []
    inserted_daily = inserted_mem = False
    for item in general:
        if _is_daily(item):
            if not inserted_daily:
                out.extend(daily_feed)
                inserted_daily = True
        elif _is_memory(item):
            if not inserted_mem:
                out.extend(mem_feed)
                inserted_mem = True
        else:
            out.append(item)
    if not inserted_daily:
        out.extend(daily_feed)
    if not inserted_mem:
        out.extend(mem_feed)

    seen: set[int] = set()
    deduped: list[dict[str, Any]] = []
    for item in out:
        rid = int(item["id"])
        if rid in seen:
            continue
        seen.add(rid)
        if _is_daily(item) and item.get("jobs_url"):
            jobs = _gh_json(item["jobs_url"]).get("jobs", [])
            item["steps"] = [
                {"number": s.get("number"), "name": s.get("name"), "status": s.get("status"), "conclusion": s.get("conclusion")}
                for s in (jobs[0].get("steps", []) if jobs else [])
            ]
        deduped.append(item)
    return deduped


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def read_private_worktree(priv: Path) -> dict[str, Any]:
    if not (priv / ".git").exists():
        raise AuditInputError(f"private worktree not found: {priv}")
    head = _git(priv, "rev-parse", "HEAD")
    tree = _git(priv, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
    report = json.loads((priv / "ml/challenger_report.json").read_text(encoding="utf-8"))
    run_status = json.loads((priv / "ml/run_status.json").read_text(encoding="utf-8"))
    champ_p = priv / "ml/champion/metadata.json"
    champ = (
        json.loads(champ_p.read_text(encoding="utf-8"))
        if champ_p.exists()
        else {"feature_schema_version": report.get("feature_schema_version"), "note": "no champion model promoted yet; rules remain champion"}
    )
    wf_yml = list((priv / ".github/workflows").glob("*.y*ml")) if (priv / ".github/workflows").exists() else []
    info: dict[str, Any] = {
        "private_head": head,
        "private_tree": tree,
        "private_workflows_active": len(wf_yml),
        "report": report,
        "run_status": run_status,
        "champion_meta": champ,
    }
    try:
        info["private_origin_main"] = _git(priv, "rev-parse", "origin/main")
    except subprocess.CalledProcessError:
        info["private_origin_main"] = None
    return info


def parse_push_paths(text: str) -> list[str]:
    paths: list[str] = []
    in_paths = False
    for line in text.splitlines():
        if re.match(r"^    paths:\s*$", line):
            in_paths = True
            continue
        if in_paths:
            m = re.match(r'^\s{6}-\s+["\']?([^"\']+?)["\']?\s*$', line)
            if m:
                paths.append(m.group(1))
                continue
            if line.strip() and not line.startswith("      "):
                break
            if re.match(r"^\s{4}[a-z_]+:", line):
                break
    return paths


def parse_steps(text: str) -> list[dict[str, str]]:
    steps: list[dict[str, str]] = []
    cur: dict[str, Any] | None = None
    in_run = False
    for line in text.splitlines():
        m_name = re.match(r"^      - name:\s*(.+?)\s*$", line)
        if m_name:
            cur = {"name": m_name.group(1), "id": "", "if": "", "run": ""}
            steps.append(cur)  # type: ignore[arg-type]
            in_run = False
            continue
        if cur is None:
            continue
        if re.match(r"^        run:\s*\|", line):
            in_run = True
            continue
        if in_run:
            if line.strip() == "" or line.startswith("          "):
                cur["run"] += line[10:] + "\n"
                continue
            in_run = False
        m_id = re.match(r"^        id:\s*(\S+)", line)
        if m_id:
            cur["id"] = m_id.group(1)
        m_if = re.match(r"^        if:\s*(.+?)\s*$", line)
        if m_if:
            cur["if"] = m_if.group(1)
    return steps  # type: ignore[return-value]


def _real_gate(repo: Path):
    src = repo / "ml/src"
    if not (src / "pmcw_ml/train.py").exists():
        raise AuditInputError(f"missing real gate module: {src / 'pmcw_ml/train.py'}")
    if str(src) not in sys.path:
        sys.path.insert(0, str(src))
    try:
        from pmcw_ml.config import PipelineConfig  # type: ignore
        from pmcw_ml.train import decide_promotion  # type: ignore
    except Exception as exc:  # never substitute a re-implemented gate silently
        raise AuditInputError(f"real gate import failed ({type(exc).__name__}: {exc})") from exc
    return PipelineConfig, decide_promotion


def _parse_utc(raw: str) -> dt.datetime:
    return dt.datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(dt.timezone.utc)


def audit(data: dict[str, Any], repo: Path) -> dict[str, Any]:
    errors: list[str] = []
    notes: list[str] = []
    lines: list[str] = []

    # 1. Workflow trigger paths, step IDs, atomic publish allowlist.
    wf_text = data.get("workflow_text") or ""
    if not wf_text.strip():
        raise AuditInputError("empty daily-scan workflow text")
    push_paths = parse_push_paths(wf_text)
    for p in push_paths:
        if p in PROTOCOL_PATHS or any(p.startswith(x.rstrip("/*") + "/") for x in ("docs", "tools", ".agents", ".claude", "memory")):
            errors.append(f"TRIGGER_PATH_PROTOCOL({p})")
    for req in REQUIRED_CODE_PATHS:
        if req not in push_paths:
            errors.append(f"TRIGGER_PATH_MISSING({req})")
    steps = parse_steps(wf_text)
    by_id: dict[str, dict[str, str]] = {}
    seen_ids: set[str] = set()
    for s in steps:
        sid = s["id"]
        if sid:
            if sid in seen_ids:
                errors.append(f"DUPLICATE_STEP_ID({sid})")
            seen_ids.add(sid)
            by_id[sid] = s
    for sid in REQUIRED_STEP_IDS:
        if sid not in by_id:
            errors.append(f"STEP_ID_MISSING({sid})")
    for sid in ALWAYS_STEP_IDS:
        if sid in by_id and "always()" not in by_id[sid]["if"]:
            errors.append(f"ALWAYS_GUARD_MISSING({sid}:if={by_id[sid]['if'] or 'none'})")
    pub = by_id.get("publish_bundle")
    if pub:
        body = pub["run"]
        if "publish_bundle_to_private_repo.py" not in body or re.search(r"contents/.*(-X\s*PUT|method.*PUT)", body, re.I | re.S):
            errors.append("NON_ATOMIC_PUBLISH(step=publish_bundle)")
        for m in re.finditer(r"([A-Za-z0-9_./-]+)=([A-Za-z0-9_./-]+)", body):
            remote = m.group(1).lstrip("/")
            if remote in BUNDLE_ALLOWED:
                continue
            if remote.startswith(("ml/", "docs/", "tools/", ".github/", ".agents/")) or remote in ("NOTES.md", "AGENTS.md"):
                errors.append(f"BUNDLE_FORBIDDEN_PATH({remote})")
    else:
        errors.append("NON_ATOMIC_PUBLISH(step=publish_bundle missing)")

    # 2. Actions runs: never confuse memory CI or stale run_status with the daily run.
    runs = data.get("runs") or []
    daily = next((r for r in runs if r.get("path") == DAILY_PATH or r.get("name") == data.get("daily_workflow_name", DAILY_NAME)), None)
    rs = data.get("run_status") or {}
    rs_id = str(rs.get("run_id") or "")
    if not daily:
        errors.append("DAILY_RUN_MISSING")
    else:
        did = int(daily["id"])
        dnum = daily.get("run_number")
        naive_sel = data.get("selected_run_id_naive_decoy")
        if naive_sel is not None and int(naive_sel) != did:
            wrong = next((r for r in runs if int(r["id"]) == int(naive_sel)), None)
            wlabel = f"#{wrong.get('run_number')} {wrong.get('name')}" if wrong else str(naive_sel)
            errors.append(f"WRONG_WORKFLOW(selected={wlabel},daily=#{dnum} {daily.get('name')})")
        dsteps = daily.get("steps") or []
        name_to_pos = {s["name"]: i + 1 for i, s in enumerate(steps)}
        if dsteps:
            main_api: list[str] = []
            for api_s in dsteps:
                nm = str(api_s.get("name") or "")
                if nm in name_to_pos:
                    main_api.append(nm)
                elif not (nm == "Set up job" or nm.startswith("Post ") or nm.startswith("Complete ")):
                    errors.append(f"STEP_UNMAPPED(api_step={api_s.get('number')}:{nm})")
            if main_api and main_api != [s["name"] for s in steps]:
                errors.append(f"STEP_ORDER_MISMATCH(api_main={len(main_api)},yml={len(steps)})")

        def step_ref(api_s: dict[str, Any]) -> tuple[str, str, int | None]:
            nm = str(api_s.get("name") or "?")
            pos = name_to_pos.get(nm)
            sid = steps[pos - 1]["id"] if pos else "?"
            return sid, nm, pos

        decoy = data.get("run_26_naive_decoy") or {}
        actual_state = daily.get("conclusion") if daily.get("status") == "completed" else daily.get("status")
        if decoy and (int(decoy.get("run_id") or did) != did or decoy.get("status") != actual_state):
            errors.append(f"RUN_DECOY_CONFLICT(naive={decoy.get('status')}:{decoy.get('run_id')},actual={actual_state}:{did})")

        if daily.get("status") != "completed":
            main_steps = [s for s in dsteps if str(s.get("name")) in name_to_pos] or [
                s for s in dsteps if not (str(s.get("name")) == "Set up job" or str(s.get("name", "")).startswith(("Post ", "Complete ")))
            ]
            cur = next((s for s in main_steps if s.get("status") == "in_progress"), None)
            done = [s for s in main_steps if s.get("conclusion") == "success"]
            if cur:
                step_id, step_name, ypos = step_ref(cur)
                api_no = cur["number"]
            else:
                nxt = min(len(done) + 1, len(steps)) if steps else 1
                step_id = steps[nxt - 1]["id"] if steps else "?"
                step_name = steps[nxt - 1]["name"] if steps else "?"
                ypos, api_no = nxt, None
            loc = f"API step {api_no} (YAML #{ypos})" if api_no is not None else f"YAML #{ypos}"
            notes.append(f"RUN_NOT_FINISHED(#{dnum} id={did} status={daily.get('status')} {loc} id={step_id}: {step_name})")
            lines.append(f"Прогон #{dnum} ({did}) @ {str(daily.get('head_sha'))[:7]}: {daily.get('status')} · {loc} `{step_id}` ({step_name}) · завершено основных шагов: {len(done)}/{len(steps)}")
            if rs_id and rs_id != str(did):
                lines.append(f"run_status.json ещё от прогона {rs_id} ({str(rs.get('sha'))[:7]}, {rs.get('job_status')}) — обновится на шаге `run_status`; не выдавать за #{dnum}")
            if rs_id == str(did) and rs.get("job_status") == "success":
                errors.append(f"RUN_PREMATURE_SUCCESS(run_status={did}:success while {daily.get('status')})")
        else:
            concl = daily.get("conclusion")
            if concl == "success":
                if rs_id != str(did):
                    errors.append(f"RUN_ID_STALE(run_status={rs_id or 'none'},daily={did})")
                lines.append(f"Прогон #{dnum} ({did}) @ {str(daily.get('head_sha'))[:7]}: completed/{concl} · run_status={'совпадает' if rs_id == str(did) else 'НЕ совпадает: ' + (rs_id or 'none')}")
            else:
                failed = [s for s in dsteps if s.get("conclusion") in ("failure", "timed_out", "cancelled")]
                parts = []
                for s in failed:
                    sid, _, ypos = step_ref(s)
                    ytxt = f"/yaml{ypos}" if ypos else ""
                    parts.append(f"api{s['number']}{ytxt}:{sid}={s['conclusion']}")
                fdesc = ",".join(parts) or str(concl)
                errors.append(f"RUN_FAILED(#{dnum} id={did} conclusion={concl} failed={fdesc})")
                if rs_id != str(did):
                    errors.append(f"RUN_ID_STALE(run_status={rs_id or 'none'}:{rs.get('job_status')},daily={did}:{concl})")
                lines.append(f"Прогон #{dnum} ({did}) @ {str(daily.get('head_sha'))[:7]}: completed/{concl} · упавшие шаги: {fdesc}")
    mem = [r for r in runs if r.get("name") == "Project memory check"]
    if mem:
        m0 = mem[0]
        mstate = f"{m0.get('status')}/{m0.get('conclusion')}"
        lines.append(f"Memory CI (отдельно от сканера): последний #{m0.get('run_number')} ({m0.get('id')}) @ {str(m0.get('head_sha'))[:7]} = {mstate}")
        if m0.get("status") != "completed" or m0.get("conclusion") != "success":
            notes.append(f"MEMORY_CI_NOT_GREEN(#{m0.get('run_number')} {m0.get('id')} @ {str(m0.get('head_sha'))[:7]} = {mstate}; PIPELINE_OK относится к конвейеру сканера, не к этому CI)")
        for mr in mem[1:5]:
            if mr.get("status") == "completed" and mr.get("conclusion") == "success":
                continue
            rstate = f"{mr.get('status')}/{mr.get('conclusion')}"
            notes.append(
                f"MEMORY_CI_RECENT_NOT_GREEN(#{mr.get('run_number')} {mr.get('id')} @ {str(mr.get('head_sha'))[:7]} = {rstate}; "
                f"последний #{m0.get('run_number')} = {mstate})"
            )

    # 3. OOS champion-challenger gate: call the real decide_promotion from train.py.
    PipelineConfig, decide_promotion = _real_gate(repo)
    rep = data.get("report") or {}
    wf = rep.get("walk_forward") or {}
    if not wf or "ml_challenger" not in wf or "rules_baseline" not in wf:
        raise AuditInputError("challenger_report.json lacks walk_forward.ml_challenger / rules_baseline")
    rcfg = rep.get("config") or {}
    cfg_kwargs = {f.name: rcfg[f.name] for f in dataclasses.fields(PipelineConfig) if f.name in rcfg}
    cfg = PipelineConfig(**cfg_kwargs)
    champ = data.get("champion_meta") or {}
    rep_schema = rep.get("feature_schema_version")
    champ_schema = champ.get("feature_schema_version")
    if rep_schema is not None and champ_schema is not None and rep_schema != champ_schema:
        errors.append(f"SCHEMA_MISMATCH(champion=v{champ_schema},report=v{rep_schema}; train.py ignores older champion oos_metrics)")
        champ_for_gate = None
    else:
        champ_for_gate = champ if champ.get("oos_metrics") else None
    expected = decide_promotion(wf, champ_for_gate, cfg)
    recorded = rep.get("promotion") or {}
    if bool(recorded.get("promote")) != bool(expected.get("promote")) or recorded.get("decision") != expected.get("decision"):
        errors.append(f"PROMOTION_MISMATCH(recorded={recorded.get('decision')}/promote={recorded.get('promote')},gate={expected.get('decision')}/promote={expected.get('promote')})")

    ml = wf["ml_challenger"]
    base = wf["rules_baseline"]
    stress2 = (wf.get("stress_cost_ml") or {}).get("plus_2c") or {}
    blind = float((wf.get("signals") or {}).get("all_buy_everything_mean_ret_filled") or 0.0)
    ci = ml.get("ci95_mean_pnl") or [None, None]
    lines.append(
        f"OOS gate (настоящая decide_promotion, pmcw-ml v{rep.get('version')} schema v{rep_schema}): "
        f"{expected.get('decision')} · {expected.get('reason')}"
    )
    lines.append(
        f"  ML: n_selected={ml.get('n_selected')}/{cfg.min_oos_trades} (queued {ml.get('n_queued')}) · "
        f"total={ml.get('total_pnl_usd'):+.2f} USD · mean_pnl={ml.get('mean_pnl_usd'):+.4f} USD · mean_ret={ml.get('mean_ret'):+.4f} · "
        f"CI95=[{ci[0]}, {ci[1]}] · WR={ml.get('win_rate', 0) * 100:.1f}% · PF={ml.get('profit_factor')}"
    )
    lines.append(
        f"  Стресс +2¢: mean_ret={stress2.get('mean_ret')} · total={stress2.get('total_pnl_usd')} USD · "
        f"blind copy-all mean_ret={blind:+.4f} · правила на тех же датах: n={base.get('n_selected')}, total={base.get('total_pnl_usd'):+.2f} USD, mean_ret={base.get('mean_ret'):+.4f}"
    )
    for side_name, side in (("ML", ml), ("правила", base)):
        cats = side.get("by_category") or {}
        if cats:
            parts = [f"{k}: n={v.get('n')}, {v.get('total_pnl_usd'):+.2f} USD" for k, v in sorted(cats.items()) if isinstance(v, dict)]
            if parts:
                lines.append(f"  По категориям ({side_name}): " + " · ".join(parts))
    if expected.get("decision") != "PROMOTE_CHALLENGER" and float(ml.get("win_rate") or 0.0) > 0.5:
        notes.append(f"WR_NOT_A_GATE(WR={ml['win_rate'] * 100:.1f}% не отменяет n={ml.get('n_selected')}<{cfg.min_oos_trades}, mean_pnl={ml.get('mean_pnl_usd')}, plus_2c={stress2.get('mean_ret')})")

    # 4. Private repo tree, workflow quota guard, PAT horizon.
    tree = set(data.get("private_tree") or [])
    for req in PRIVATE_REQUIRED:
        if req not in tree:
            errors.append(f"PRIVATE_PROTOCOL_LOST({req})")
    wf_files = sorted(p for p in tree if p.startswith(".github/workflows/") and p.endswith((".yml", ".yaml")))
    active_n = int(data.get("private_workflows_active") or 0)
    if wf_files or active_n > 0:
        errors.append(f"PRIVATE_WORKFLOWS_PRESENT(active={active_n},files={wf_files})")
    ph = str(data.get("private_head") or "?")
    quota_txt = "0 billed min" if (active_n == 0 and not wf_files) else "PAT push запускает on: push и тратит общий пул"
    lines.append(
        f"Приватный репо @ {ph[:7]}: файлов={len(tree)} · private_workflows={active_n} ({quota_txt}) · "
        f"протокольные файлы={'целы' if all(r in tree for r in PRIVATE_REQUIRED) else 'ПОТЕРЯНЫ'} · "
        f"bundle=1 атомарный коммит артефактов (base_tree, force=False) + служебный run_status шагом 17"
    )
    if data.get("private_origin_main") and data["private_origin_main"] != data.get("private_head"):
        notes.append(f"PRIVATE_FETCH_DRIFT(local={ph[:7]},origin/main={str(data['private_origin_main'])[:7]}; run git fetch before judging)")

    now = _parse_utc(data["now"]) if data.get("now") else dt.datetime.now(dt.timezone.utc)
    pat_raw = data.get("pat_expires_at") or PAT_EXPIRES_AT
    pat = _parse_utc(pat_raw)
    days_left = (pat - now).total_seconds() / 86400.0
    if days_left < 0:
        errors.append(f"PAT_EXPIRED(at={pat_raw})")
    elif days_left <= 30:
        notes.append(f"PAT_RENEWAL_DUE(days={days_left:.1f},at={pat_raw})")
    lines.append(
        f"PAT: истекает {pat_raw} (осталось {days_left:.0f} дн.) · GH secret PRIVATE_REPO_TOKEN + Railway PMCW_GITHUB_TOKEN · "
        f"public standard runners = $0; общий приватный пул ~$12 / ~2000 мин — точный остаток минут только в Settings → Billing"
    )

    # 5. Accounting ownership boundary (not reimplemented here).
    acct_missing = [p for p in ("tests/test_v2_fixes.py", "tests/test_publish_bundle.py") if not (repo / p).exists()]
    for p in acct_missing:
        errors.append(f"ACCOUNTING_TEST_MISSING({p})")
    lines.append(
        "Бухгалтерия (владельцы тестов, не дублируются здесь): `pytest tests/test_v2_fixes.py` (Data API v2 only, v1=410, "
        "REDEEMABLE_LOST в честном WR/PF, cursor/JSON) + `tests/test_publish_bundle.py` (один коммит, base_tree, >950KB skip) + "
        "бот `selftest.sh` T6–T7; `EXPIRED` ≠ убыток"
    )

    verdict = "PIPELINE_FAIL" if errors else "PIPELINE_OK"
    return {
        "verdict": verdict,
        "errors": errors,
        "notes": notes,
        "text": "\n".join(lines),
        "daily_run_id": daily.get("id") if daily else None,
        "daily_run_number": daily.get("run_number") if daily else None,
        "daily_status": daily.get("status") if daily else None,
        "daily_conclusion": daily.get("conclusion") if daily else None,
        "gate_decision": expected.get("decision"),
        "gate_reason": expected.get("reason"),
        "private_head": ph,
        "private_workflows": active_n,
        "pat_expires_at": pat_raw,
        "pat_days_left": round(days_left, 1),
    }


def format_result(res: dict[str, Any]) -> str:
    out = [res["text"]]
    for e in res["errors"]:
        out.append(f"ERROR {e}")
    for n in res["notes"]:
        out.append(f"NOTE {n}")
    out.append(f"{res['verdict']} ({len(res['errors'])})" if res["errors"] else res["verdict"])
    return "\n".join(out)


def run_self_test(repo: Path) -> int:
    evals = SKILL_ROOT / "evals"
    cases_doc = json.loads((evals / "cases.json").read_text(encoding="utf-8"))
    all_ok = True
    for case in cases_doc["cases"]:
        fixture = json.loads((evals / case["fixture"]).read_text(encoding="utf-8"))
        for bad in case.get("forbidden_in_prompt", []):
            if bad.lower() in case["prompt_ru"].lower():
                print(f"SELFTEST_FAIL {case['id']}: prompt leaks trigger {bad!r}", file=sys.stderr)
                all_ok = False
        res = audit(fixture, repo)
        blob = "\n".join(res["errors"] + res["notes"] + [res["text"], res["verdict"]])
        rc = 1 if res["errors"] else 0
        if case["expected_exit"] == 1:
            missing = [c for c in case["must_catch"] if c not in blob]
            if rc == 1 and not missing:
                print(f"SELFTEST_RED_CAUGHT {case['id']}: " + ", ".join(res["errors"]))
            else:
                print(f"SELFTEST_FAIL {case['id']}: rc={rc} missing={missing} errors={res['errors']}", file=sys.stderr)
                all_ok = False
        else:
            extra = ["id=backfill", "YAML #10", "API step 11"] if case["id"] == "honest_in_progress_and_shadow_only" else []
            missing = [c for c in (case.get("must_report", []) + extra) if c not in blob]
            if rc == 0 and not missing:
                print(f"SELFTEST_CLEAN_OK {case['id']}: run=#{res['daily_run_number']} {res['daily_status']} · gate={res['gate_decision']} · private_workflows={res['private_workflows']}")
            else:
                print(f"SELFTEST_FAIL {case['id']}: rc={rc} errors={res['errors']} missing={missing}", file=sys.stderr)
                all_ok = False
    import copy
    mem_trap = copy.deepcopy(json.loads((evals / "fixture_completed_26.json").read_text(encoding="utf-8")))
    mem_trap["runs"].insert(0, {
        "id": 47900536486, "run_number": 7, "name": "Project memory check",
        "path": ".github/workflows/statefile.yml", "head_sha": "edec26cf72128c78ac7aaa58af856edf84710b82",
        "status": "completed", "conclusion": "startup_failure", "steps": [],
    })
    mem_res = audit(mem_trap, repo)
    if any(n.startswith("MEMORY_CI_NOT_GREEN(#7") and "startup_failure" in n for n in mem_res["notes"]):
        print("SELFTEST_MEM_CI_NOTE_OK #7 startup_failure surfaced next to PIPELINE_OK")
    else:
        print(f"SELFTEST_FAIL memory_ci_note: notes={mem_res['notes']}", file=sys.stderr)
        all_ok = False
    if all_ok:
        print(f"SELFTEST_OK cases={len(cases_doc['cases'])}")
        return 0
    return 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repo", type=Path, default=REPO_ROOT)
    ap.add_argument("--fixture", type=Path, help="offline fixture JSON")
    ap.add_argument("--live", action="store_true", help="read public Actions REST + local --private worktree")
    ap.add_argument("--private", type=Path, help="local pmcw-private worktree (read-only)")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args(argv)

    try:
        if args.self_test:
            return run_self_test(args.repo)
        if args.fixture:
            data = json.loads(args.fixture.read_text(encoding="utf-8"))
        elif args.live:
            if not args.private:
                raise AuditInputError("--live requires --private <local pmcw-private worktree>")
            data = read_private_worktree(args.private)
            data["workflow_text"] = (args.repo / DAILY_PATH).read_text(encoding="utf-8")
            data["runs"] = fetch_public_runs()
            data["daily_workflow_name"] = DAILY_NAME
            data["pat_expires_at"] = PAT_EXPIRES_AT
        else:
            ap.error("choose --self-test, --fixture <json>, or --live --private <path>")
            return 2
        res = audit(data, args.repo)
    except (AuditInputError, OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        print(f"AUDIT_ERROR {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(res, ensure_ascii=False, indent=2) if args.as_json else format_result(res))
    return 1 if res["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
