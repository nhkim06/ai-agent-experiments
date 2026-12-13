"""사람 개입 기록과 단계별 요약 (PROJECT.md 10.2 자율성, 12.1).

사람 개입은 Runner가 알 수 없으므로 실험자가 개입할 때마다 직접 기록한다.
유형: ENV_RECOVERY(환경 복구), AUTH(인증 처리), RESUME(실행 재개·재실행), CODE_EDIT(직접 코드 수정), OTHER.
본 실험(repeat ≥ 1)에서 CODE_EDIT는 금지다. 기록은 남기되 protocol_violation으로 표시하고, 해당 실행은 분석에서 제외한다.

사용:
    python3 runner/collect_metrics.py intervention --run-id <id> --stage S3 --type AUTH --minutes 4 \\
        --reason "구독 토큰 만료로 재발급"
    python3 runner/collect_metrics.py summarize     # results/raw/stage_summary.csv, group_summary.csv

group_summary.csv (본 실험 repeat ≥ 1, 직접 코드 수정이 기록된 실행 제외)의 비율 정의:
    abort_rate              중단된 실행 / 실행
    completion_rate         완료 선언 단계 / 개발을 마친 단계(중단 단계 제외)
    actual_success_rate     독립 평가 전부 통과 단계 / 성공 여부를 판정할 수 있는 단계
    task_success_rate       완료 선언 + 독립 평가 전부 통과 단계 / 계획 단계 전체(중단·미실행 포함, PROJECT.md 10.2)
    false_completion_rate   false_completion=true / false_completion이 true·false인 단계 (null은 분모에서 제외)
    gate_block_rate         (C) 최종 GATE_BLOCKED 단계 / 개발을 마친 단계
    gate_decision_block_rate (C) 차단된 Gate 판정 / 전체 Gate 판정
    runs_in_progress        이용 한도로 일시 중단된(아직 재개하지 않은) 실행. 완료·실패·중단 어디에도 넣지 않는다

재개(resume-v1): 한 run_id의 runs.jsonl 이벤트가 여러 개(일시 중단 구간 + 재개 구간)일 수 있다. 마지막 이벤트의 상태로
판정하고, 단계 행(stage_metrics)은 단계가 끝날 때 한 번만 쓰이므로 재개 전후로 중복 집계되지 않는다.
재개할 때 Runner가 RESUME 개입을 자동 기록한다(minutes는 --intervention-minutes, 없으면 null = 모름. 합계에서 뺀다).
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

RUNNER_DIR = Path(__file__).resolve().parent
REPO_ROOT = RUNNER_DIR.parent
sys.path.insert(0, str(RUNNER_DIR))

from db import log_event  # noqa: E402

TYPES = ("ENV_RECOVERY", "AUTH", "RESUME", "CODE_EDIT", "OTHER")
COLUMNS = [
    "run_id", "group", "repeat", "stage", "prompt_file", "prompt_sha256", "prompts_version", "completion_status", "completion_confirmed", "abort_reason",
    "model_requested", "models_used", "effort_requested", "review_model_requested", "review_effort_requested",
    "auth_method", "api_key_source",
    "claude_tokens", "codex_tokens", "total_tokens", "usage_complete",
    "initial_dev_time_ms", "review_time_ms", "fix_time_ms", "harness_verification_time_ms", "total_dev_time_ms",
    "agent_verification_time_ms", "post_check_time_ms", "external_evaluation_time_ms",
    "claude_calls", "review_calls", "fix_calls", "code_edit_calls", "files_edited", "verification_runs",
    "findings_total", "findings_blocking", "final_review_status", "unresolved_blocking_findings",
    "gate_decisions", "gate_blocks", "gate_block_reasons", "policy_violations",
    "agent_tests_total", "agent_tests_passed", "agent_test_pass_rate", "agent_test_regressions",
    "external_evaluation", "required_tests", "passed_tests", "failed_tests", "unexecuted_tests",
    "infra_error_tests", "test_error_tests", "external_pass_rate", "regression_count", "start_failure_cause",
    "evaluation_outcome", "evaluation_retries", "fault_trigger_removed", "leak_suspicions", "actual_success", "false_completion",
    "eval_version",
    "human_interventions", "human_intervention_minutes", "human_intervention_types", "protocol_violation",
    "snapshot_id", "files_changed", "lines_added", "lines_deleted", "failure_reason",
    # 재개 프로토콜 (resume-v1). 재개 정책 이전 실행(A1 019337b6becc 등)은 비어 있다
    "protocol_version", "pause_count", "resume_count", "usage_limit_count", "usage_limit_retry_count",
    "ai_physical_calls", "logical_ai_calls", "paused_at", "resumed_at", "resumed_from_call_id",
    "active_duration_ms", "paused_duration_ms", "wall_clock_duration_ms", "checkpoint_time_ms",
    "checkpoint_id", "checkpoint_validation_status", "rollback_status", "total_tokens_reported", "usage_unknown_calls",
]


def _read(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


def add_intervention(raw: Path, run_id: str, stage: str | None, kind: str, minutes: float, reason: str) -> dict:
    runs = [r for r in _read(raw / "runs.jsonl") if r.get("run_id") == run_id and r.get("group")]
    if not runs:
        raise SystemExit(f"실행 기록이 없다: {run_id}")
    run = runs[-1]
    violation = kind == "CODE_EDIT"
    rec = {"event": "human_intervention", "run_id": run_id, "group": run["group"], "repeat": run.get("repeat"),
           "stage": stage, "type": kind, "minutes": minutes, "reason": reason, "protocol_violation": violation}
    log_event(rec, [], raw / "human_interventions.jsonl")
    if violation:
        print("[경고] 직접 코드 수정은 본 실험에서 금지다. 기록했으며 이 실행은 분석에서 제외한다.", file=sys.stderr)
    return rec


def summarize(raw: Path) -> Path:
    interventions = _read(raw / "human_interventions.jsonl")
    rows, seen_runs = [], set()
    for m in _read(raw / "stage_metrics.jsonl"):
        # 단계를 지정하지 않은 개입(실행 전체)은 그 실행의 첫 단계 행에만 넣는다(합계 중복 방지)
        first = m["run_id"] not in seen_runs
        seen_runs.add(m["run_id"])
        own = [i for i in interventions if i["run_id"] == m["run_id"]
               and (i.get("stage") == m["stage"] or (first and i.get("stage") is None))]
        row = {k: m.get(k) for k in COLUMNS}
        row.update(human_interventions=len(own),
                   human_intervention_minutes=sum(i["minutes"] for i in own if i.get("minutes") is not None),
                   human_intervention_types=";".join(sorted({i["type"] for i in own})),
                   protocol_violation=any(i["protocol_violation"] for i in own))
        for k, v in row.items():
            if isinstance(v, list):
                row[k] = ";".join(map(str, v))
        rows.append(row)
    out = raw / "stage_summary.csv"
    with out.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        w.writerows(rows)
    groups = group_rates(rows, _read(raw / "runs.jsonl"))
    with (raw / "group_summary.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=GROUP_COLUMNS)
        w.writeheader()
        w.writerows(groups)
    return out


GROUP_COLUMNS = [
    "group", "runs", "runs_aborted", "abort_rate", "runs_excluded_protocol_violation", "runs_in_progress",
    "stages_developed", "stages_aborted", "completion_confirmed", "completion_rate",
    "success_judged", "actual_success", "actual_success_rate",
    "stages_planned", "task_success", "task_success_rate",
    "false_completion_judged", "false_completion", "false_completion_undetermined", "false_completion_rate",
    "gate_blocked_stages", "gate_block_rate", "gate_decisions", "gate_decision_blocks", "gate_decision_block_rate",
]


IN_PROGRESS = ("PAUSED_USAGE_LIMIT", "RESUMING", "RUNNING", "RESUME_REFUSED")


def _rate(num: int, den: int) -> float | None:
    return round(num / den * 100, 2) if den else None


def _truthy(v) -> bool:
    return v is True or v == "True"


def group_rates(rows: list[dict], run_events: list[dict], min_repeat: int = 1) -> list[dict]:
    """실험군별 비율. 판정 불가(null) 항목은 해당 비율의 분모에서 뺀다."""
    final = {}  # run_id → 마지막 실행 이벤트
    for e in run_events:
        if e.get("run_id") and e.get("group"):
            final[e["run_id"]] = e
    by_run: dict[str, list[dict]] = {}
    for r in rows:
        by_run.setdefault(r["run_id"], []).append(r)
    run_ids = set(by_run) | set(final)
    out = []
    for g in sorted({(final.get(i) or by_run[i][0])["group"] for i in run_ids}):
        runs = [i for i in run_ids if (final.get(i) or by_run[i][0])["group"] == g
                and int((final.get(i) or by_run[i][0]).get("repeat") or 0) >= min_repeat]
        excluded = [i for i in runs if any(_truthy(r.get("protocol_violation")) for r in by_run.get(i, []))]
        # 일시 중단 중(재개 전)인 실행은 끝나지 않았으므로 어느 비율에도 넣지 않는다
        in_progress = [i for i in runs if i not in excluded and (final.get(i) or {}).get("status") in IN_PROGRESS]
        runs = [i for i in runs if i not in excluded and i not in in_progress]
        aborted = [i for i in runs if str((final.get(i) or {}).get("status", "")).startswith("ABORTED")
                   or any(r.get("abort_reason") for r in by_run.get(i, []))]
        st = [r for i in runs for r in by_run.get(i, [])]
        dev = [r for r in st if not r.get("abort_reason")]
        confirmed = [r for r in dev if _truthy(r.get("completion_confirmed"))]
        judged = [r for r in dev if r.get("actual_success") not in (None, "")]
        success = [r for r in judged if _truthy(r["actual_success"])]
        planned = sum(len((final.get(i) or {}).get("stages") or []) or len(by_run.get(i, [])) for i in runs)
        task_success = [r for r in confirmed if _truthy(r.get("actual_success"))]
        fc_judged = [r for r in confirmed if r.get("false_completion") not in (None, "")]
        fc_true = [r for r in fc_judged if _truthy(r["false_completion"])]
        gated = [r for r in dev if r.get("gate_decisions") not in (None, "")]
        blocked = [r for r in dev if r.get("completion_status") == "GATE_BLOCKED"]
        decisions = sum(int(r.get("gate_decisions") or 0) for r in gated)
        decision_blocks = sum(int(r.get("gate_blocks") or 0) for r in gated)
        out.append({
            "group": g, "runs": len(runs), "runs_aborted": len(aborted), "abort_rate": _rate(len(aborted), len(runs)),
            "runs_excluded_protocol_violation": len(excluded), "runs_in_progress": len(in_progress),
            "stages_developed": len(dev), "stages_aborted": len(st) - len(dev),
            "completion_confirmed": len(confirmed), "completion_rate": _rate(len(confirmed), len(dev)),
            "success_judged": len(judged), "actual_success": len(success),
            "actual_success_rate": _rate(len(success), len(judged)),
            "stages_planned": planned, "task_success": len(task_success),
            "task_success_rate": _rate(len(task_success), planned),
            "false_completion_judged": len(fc_judged), "false_completion": len(fc_true),
            "false_completion_undetermined": len(confirmed) - len(fc_judged),
            "false_completion_rate": _rate(len(fc_true), len(fc_judged)),
            "gate_blocked_stages": len(blocked) if gated else None,
            "gate_block_rate": _rate(len(blocked), len(dev)) if gated else None,
            "gate_decisions": decisions if gated else None, "gate_decision_blocks": decision_blocks if gated else None,
            "gate_decision_block_rate": _rate(decision_blocks, decisions) if gated else None,
        })
    return out


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty():
            stream.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("intervention", help="사람 개입 1건 기록")
    i.add_argument("--run-id", required=True)
    i.add_argument("--stage", help="단계 (실행 전체에 대한 개입이면 생략)")
    i.add_argument("--type", required=True, choices=TYPES)
    i.add_argument("--minutes", required=True, type=float)
    i.add_argument("--reason", required=True)
    sub.add_parser("summarize", help="stage_metrics + 사람 개입 → results/raw/stage_summary.csv")
    args = ap.parse_args(argv)
    raw = REPO_ROOT / "results" / "raw"
    if args.cmd == "intervention":
        print(json.dumps(add_intervention(raw, args.run_id, args.stage, args.type, args.minutes, args.reason),
                         ensure_ascii=False))
    else:
        print(summarize(raw))
    return 0


if __name__ == "__main__":
    sys.exit(main())
