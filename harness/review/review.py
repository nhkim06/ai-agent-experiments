"""Review Runner (B/C 공통, PROJECT.md 6.5).

Codex가 단계 스냅샷을 읽기 전용으로 검토하고 구조화된 결과(schema.json)를 돌려준다.
B와 C는 같은 프롬프트(prompts/review.md), 같은 모델·추론 수준, 같은 통과 기준, 같은 수정 한도를 쓴다.

- Codex는 코드를 수정할 수 없다: 스냅샷 복사본을 읽기 전용으로 마운트하고(review 프로파일), 루트 FS도 읽기 전용이다.
- Codex 자체 샌드박스(bubblewrap)는 컨테이너 안에서 user namespace를 만들 수 없어 동작하지 않는다
  (2026-12-11 확인: "No permissions to create a new namespace"). 그 상태로는 파일을 읽는 셸 명령도 실패하므로,
  Codex 샌드박스는 끄고(--dangerously-bypass-approvals-and-sandbox) 컨테이너 격리를 경계로 쓴다.
- 결과가 형식에 맞지 않거나 파싱되지 않으면 ERROR로 처리한다(성공으로 보지 않는다, PROJECT.md 6.2).
"""

from __future__ import annotations

import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCHEMA_PATH = HERE / "schema.json"
STATUSES = ("APPROVED", "CHANGES_REQUESTED", "ERROR")
SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW")
_SCHEMA = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
CATEGORIES = tuple(_SCHEMA["properties"]["findings"]["items"]["properties"]["category"]["enum"])
REVIEW_DIR = ".review"  # 스냅샷 복사본 안에서 Runner가 만드는 검토 자료(스키마, 변경 diff). 작업 공간에는 없다


def render(template: str, **values: str) -> str:
    for k, v in values.items():
        template = template.replace("{{" + k + "}}", v)
    return template


def review_prompt(repo_root: Path, stage: str, request: str) -> str:
    text = (repo_root / "prompts" / "review.md").read_text(encoding="utf-8")
    return render(text, stage=stage, request=request.strip())


def codex_command(codex: dict, prompt: str, mount: str = "/workspace") -> list[str]:
    cmd = ["codex", "exec", "--json", "--strict-config", "--skip-git-repo-check", "--ephemeral",
           "--dangerously-bypass-approvals-and-sandbox",
           "--output-schema", f"{mount}/{REVIEW_DIR}/schema.json", "-C", mount]
    if codex.get("model"):
        cmd += ["-m", codex["model"]]
    if codex.get("reasoning_effort"):
        cmd += ["-c", f'model_reasoning_effort="{codex["reasoning_effort"]}"']
    return cmd + [prompt]


def prepare_review_dir(copy_dir: Path, diff_text: str) -> None:
    d = copy_dir / REVIEW_DIR
    d.mkdir(exist_ok=True)
    (d / "schema.json").write_text(SCHEMA_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    (d / "changes.diff").write_text(diff_text, encoding="utf-8")


def _error(reason: str) -> dict:
    return {"status": "ERROR", "summary": "", "findings": [], "parse_error": reason}


def parse_review(text: str | None) -> dict:
    """Codex의 마지막 메시지(JSON)를 검증한다. 형식이 하나라도 틀리면 ERROR."""
    if not text:
        return _error("Review 결과 메시지가 없다")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        return _error(f"JSON 파싱 실패: {e}")
    if not isinstance(data, dict) or data.get("status") not in STATUSES:
        return _error("status가 없거나 허용 값이 아니다")
    findings = data.get("findings")
    if not isinstance(findings, list):
        return _error("findings가 목록이 아니다")
    clean = []
    for i, f in enumerate(findings):
        if not isinstance(f, dict) or f.get("severity") not in SEVERITIES or f.get("category") not in CATEGORIES \
                or not isinstance(f.get("description"), str) or not isinstance(f.get("file"), str):
            return _error(f"findings[{i}] 형식 오류")
        line = f.get("line")
        clean.append({"severity": f["severity"], "category": f["category"], "file": f["file"],
                      "line": line if type(line) is int else None, "description": f["description"],
                      "suggestion": str(f.get("suggestion", ""))})
    return {"status": data["status"], "summary": str(data.get("summary", "")), "findings": clean,
            "parse_error": None}


def blocking_findings(review: dict, blocking: list[str]) -> list[dict]:
    return [f for f in review.get("findings", []) if f["severity"] in blocking]


def passed(review: dict, blocking: list[str]) -> bool:
    """통과 = APPROVED이고 차단 수준(기본 CRITICAL·HIGH) 지적이 없음. B·C 같은 기준."""
    return review.get("status") == "APPROVED" and not blocking_findings(review, blocking)


def format_findings(findings: list[dict]) -> str:
    if not findings:
        return "(지적 없음)"
    lines = []
    for i, f in enumerate(findings, 1):
        where = f["file"] + (f":{f['line']}" if f["line"] else "")
        lines.append(f"{i}. [{f['severity']}/{f['category']}] {where}\n   - 문제: {f['description']}\n"
                     f"   - 제안: {f['suggestion']}")
    return "\n".join(lines)


def fix_prompt(repo_root: Path, request: str, review: dict) -> str:
    text = (repo_root / "prompts" / "fix_review.md").read_text(encoding="utf-8")
    return render(text, request=request.strip(), status=review["status"], summary=review.get("summary", ""),
                  findings=format_findings(review.get("findings", [])))
