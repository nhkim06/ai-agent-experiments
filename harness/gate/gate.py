"""Completion Gate (C, PROJECT.md 6.6). 외부 제어기(Runner)만 판정한다.

승인 조건(하나라도 어기면 차단):
1. 문서 버전: docs/·공통 지침이 baseline과 같다 (정책 검사의 보호 파일 항목)
2. 필수 문서 확인: Workflow가 고른 문서를 이번 단계 Claude 세션에서 읽은 기록이 있다
3. 검증: Runner의 신뢰된 check가 현재 스냅샷에서 성공(종료 코드 0, 테스트 1개 이상, 실패·오류 0)
4. Review: 현재 스냅샷에 대한 결과가 APPROVED이고 차단 수준 지적이 없다(파싱 실패·ERROR는 차단)
5. 정책: 차단 수준 위반이 없다
6. 변경 식별자: 검증·Review·판정 시점의 스냅샷 ID가 모두 같다(이후 변경이 있으면 이전 승인은 무효)

Gate 판정과 근거는 Runner가 results/에 기록한다. Agent 컨테이너에는 결과 디렉터리·Harness 코드가 마운트되지 않으므로
Agent가 판정을 바꾸거나 검증을 건너뛸 수 없다.
"""

from __future__ import annotations

from pathlib import Path


def decide(*, snapshot_id: str, current_snapshot_id: str, verify: dict | None, review: dict | None,
           policy_violations: list[dict], required_docs: list[str], docs_read: list[str],
           blocking_severities: list[str]) -> dict:
    reasons = []
    if snapshot_id != current_snapshot_id:
        reasons.append({"code": "SNAPSHOT_CHANGED", "detail": "판정 중 작업 공간이 바뀌었다"})
    missing_docs = [d for d in required_docs if d not in set(docs_read)]
    if missing_docs:
        reasons.append({"code": "REQUIRED_DOCS_NOT_READ", "detail": ", ".join(missing_docs)})
    for v in policy_violations:
        if v["blocking"]:
            reasons.append({"code": f"POLICY_{v['code']}", "detail": f"{v['rule']} {v.get('path') or ''} {v['detail']}".strip()})
    if verify is None:
        reasons.append({"code": "VERIFY_MISSING", "detail": "현재 스냅샷의 검증 결과가 없다"})
    else:
        if verify.get("snapshot_id") != snapshot_id:
            reasons.append({"code": "VERIFY_STALE", "detail": "검증 결과가 현재 스냅샷의 것이 아니다"})
        if verify.get("timed_out"):
            reasons.append({"code": "VERIFY_TIMEOUT", "detail": "검증 시간 초과"})
        elif verify.get("exit_code") != 0:
            reasons.append({"code": "VERIFY_FAILED", "detail": f"./gradlew check 종료 코드 {verify.get('exit_code')}"})
        if not verify.get("tests_total"):
            reasons.append({"code": "NO_TESTS", "detail": "실행된 테스트가 없다"})
        if verify.get("tests_failed"):
            reasons.append({"code": "TESTS_FAILED", "detail": ", ".join(verify.get("failed_tests", [])[:20])})
    if review is None:
        reasons.append({"code": "REVIEW_MISSING", "detail": "현재 스냅샷의 Review 결과가 없다"})
    else:
        if review.get("snapshot_id") != snapshot_id:
            reasons.append({"code": "REVIEW_STALE", "detail": "Review 결과가 현재 스냅샷의 것이 아니다"})
        if review.get("status") != "APPROVED":
            reasons.append({"code": f"REVIEW_{review.get('status')}",
                            "detail": review.get("parse_error") or review.get("summary", "")})
        blocking = [f for f in review.get("findings", []) if f["severity"] in blocking_severities]
        if blocking:
            reasons.append({"code": "REVIEW_BLOCKING_FINDINGS", "detail": f"차단 수준 지적 {len(blocking)}건"})
    return {"approved": not reasons, "snapshot_id": snapshot_id, "reasons": reasons}


def format_reasons(reasons: list[dict], verify_tail: str = "") -> str:
    lines = [f"- {r['code']}: {r['detail']}" for r in reasons]
    codes = {r["code"] for r in reasons}
    if "REQUIRED_DOCS_NOT_READ" in codes:
        lines.append("\n필수 문서를 읽고 구현이 문서와 맞는지 확인한다.")
    if verify_tail and codes & {"VERIFY_FAILED", "TESTS_FAILED", "NO_TESTS", "VERIFY_TIMEOUT"}:
        lines.append("\n### ./gradlew check 출력 (마지막 부분)\n\n```\n" + verify_tail + "\n```")
    return "\n".join(lines)


def fix_prompt(repo_root: Path, request: str, reasons: list[dict], verify_tail: str = "") -> str:
    from harness.review.review import render
    text = (repo_root / "prompts" / "fix_gate.md").read_text(encoding="utf-8")
    return render(text, request=request.strip(), reasons=format_reasons(reasons, verify_tail))
