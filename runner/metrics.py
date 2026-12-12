"""Agent 실행 로그에서 측정값을 뽑는다 (PROJECT.md 10.4, 12.1). A/B/C 공통.

토큰 정규화 규칙은 저장소 루트의 프로토타입(runner.py의 normalize)을 옮긴 것이다.
- 입력(논리) = 일반 입력 + 캐시 읽기 + 캐시 생성 (Claude는 셋이 따로 집계됨)
  Codex의 input_tokens는 캐시 입력을 이미 포함하므로 다시 더하지 않는다.
- 추론 토큰은 출력에 포함되므로 별도로 기록만 하고 합산하지 않는다.
- 제공되지 않는 값은 0이 아니라 None(N/A)으로 둔다.
- Claude modelUsage는 하위 Agent 모델까지 모두 합산한다(usage는 주 루프만).

Claude 스트림(--output-format stream-json --verbose)은 줄 단위로 받으면서 도착 시각을 기록해,
도구 호출(파일 수정, 빌드·테스트 실행)의 횟수와 소요 시간을 함께 센다.
"""

from __future__ import annotations

import json
import re

EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
# Agent의 자체 검증 실행으로 세는 명령: Gradle 빌드·테스트·정적 분석
# 명령 위치(줄 시작, ; & | ( 뒤)에서 실행되는 gradle만 검증으로 센다. "cat gradlew.bat" 같은 인자는 제외.
VERIFY_COMMAND = re.compile(r"(^|[;&|(\n])\s*(\./gradlew|gradlew|gradle)(?=\s|$|\))")
# 문서 확인 근거: Read·Grep 도구의 경로, 셸 명령에 나온 docs/*.md (C의 Workflow가 필수 문서 확인에 사용, A/B는 기록만)
DOC_PATH = re.compile(r"(?:^|[\s/'\"=])(docs/[A-Za-z0-9_.-]+\.md)\b")


def _count(data: dict, key: str):
    value = data.get(key) if isinstance(data, dict) else None
    return value if type(value) is int and value >= 0 else None


def _add(*values):
    return sum(values) if all(v is not None for v in values) else None


def empty_usage() -> dict:
    return {"input_tokens_total": None, "uncached_input_tokens": None, "cache_read_tokens": None,
            "cache_write_tokens": None, "output_tokens_total": None, "reasoning_tokens": None,
            "total_tokens": None, "cost_usd": None, "cost_type": None, "models_used": [],
            "usage_status": "missing", "usage_scope": None}


def normalize_claude(result: dict) -> dict:
    """Claude의 최종 result 이벤트(= --output-format json 출력)를 정규화한다."""
    out = empty_usage()
    if not isinstance(result, dict) or result.get("type") != "result":
        return out
    model_usage = result.get("modelUsage") or result.get("model_usage")
    if isinstance(model_usage, dict) and model_usage:
        out["models_used"] = sorted(model_usage)
        vals = [_add(*(_count(v, k) for v in model_usage.values()))
                for k in ("inputTokens", "cacheReadInputTokens", "cacheCreationInputTokens", "outputTokens")]
        thinking = [_count(v, "thinkingTokens") for v in model_usage.values()]
        out["reasoning_tokens"] = _add(*thinking) if any(t is not None for t in thinking) else None
        out["usage_scope"] = "claude_modelUsage_all_models"
    else:
        usage = result.get("usage") or {}
        vals = [_count(usage, k) for k in
                ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")]
        out["reasoning_tokens"] = _count(usage.get("output_tokens_details") or {}, "thinking_tokens")
        out["usage_scope"] = "claude_usage_main_loop_only"
    fresh, cached, created, output = vals
    out.update(input_tokens_total=_add(fresh, cached, created), uncached_input_tokens=_add(fresh, created),
               cache_read_tokens=cached, cache_write_tokens=created, output_tokens_total=output)
    out["total_tokens"] = _add(out["input_tokens_total"], out["output_tokens_total"])
    cost = result.get("total_cost_usd")
    if isinstance(cost, (int, float)):
        # CLI가 계산한 API 단가 기준 금액. 구독 인증이면 실제 청구액이 아니다(인증 방식과 함께 해석).
        out["cost_usd"], out["cost_type"] = cost, "cli_reported_estimate"
    if out["total_tokens"] is not None:
        out["usage_status"] = "partial_or_failed" if result.get("is_error") else "reported"
    return out


def normalize_codex(events: list[dict]) -> dict:
    """codex exec --json 이벤트 목록을 정규화한다. turn.completed가 정확히 하나일 때만 확정한다."""
    out = empty_usage()
    out["usage_scope"] = "codex_single_completed_turn"
    turns = [e for e in events if e.get("type") == "turn.completed"]
    failed = any(e.get("type") in ("turn.failed", "error") for e in events)
    if len(turns) != 1:
        out["usage_status"] = "missing" if not turns else "ambiguous_multiple_turns"
        return out
    usage = turns[0].get("usage") or {}
    total_in, cached = _count(usage, "input_tokens"), _count(usage, "cached_input_tokens")
    out.update(input_tokens_total=total_in, cache_read_tokens=cached,
               cache_write_tokens=_count(usage, "cache_write_input_tokens"),
               output_tokens_total=_count(usage, "output_tokens"),
               reasoning_tokens=_count(usage, "reasoning_output_tokens"))
    if total_in is not None and cached is not None and cached <= total_in:
        out["uncached_input_tokens"] = total_in - cached
    out["total_tokens"] = _add(total_in, out["output_tokens_total"])
    if out["total_tokens"] is not None:
        out["usage_status"] = "partial_or_failed" if failed else "reported"
    return out


class ClaudeStream:
    """stream-json 이벤트를 받아 모델·인증 출처·도구 사용·검증 실행 시간을 센다."""

    def __init__(self):
        self.init: dict = {}
        self.result: dict | None = None
        self.parse_errors = 0
        self.edit_calls = 0
        self.files_edited: set[str] = set()
        self.bash_calls = 0
        self.verify_runs = 0
        self.verify_time_s = 0.0
        self.docs_read: set[str] = set()
        self._pending: dict[str, tuple[str, float]] = {}

    def feed(self, line: str, t: float) -> None:
        line = line.strip()
        if not line:
            return
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            self.parse_errors += 1
            return
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            self.init = event
        elif kind == "result":
            self.result = event
        elif kind in ("assistant", "user"):
            for block in (event.get("message") or {}).get("content") or []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use":
                    self._tool_use(block, t)
                elif block.get("type") == "tool_result":
                    kind_t = self._pending.pop(block.get("tool_use_id"), None)
                    if kind_t and kind_t[0] == "verify":
                        self.verify_time_s += max(0.0, t - kind_t[1])

    def _tool_use(self, block: dict, t: float) -> None:
        name, args = block.get("name"), block.get("input") or {}
        if name in ("Read", "Grep", "Bash"):
            text = " " + " ".join(str(args.get(k, "")) for k in ("file_path", "path", "command"))
            self.docs_read |= set(DOC_PATH.findall(text.replace("/workspace/", "/")))
        if name in EDIT_TOOLS:
            self.edit_calls += 1
            path = args.get("file_path") or args.get("notebook_path")
            if path:
                self.files_edited.add(str(path))
        elif name == "Bash":
            self.bash_calls += 1
            if VERIFY_COMMAND.search(str(args.get("command", ""))):
                self.verify_runs += 1
                self._pending[block.get("id")] = ("verify", t)

    def summary(self) -> dict:
        usage = normalize_claude(self.result) if self.result else empty_usage()
        return {
            "model_reported": self.init.get("model"),
            "api_key_source": self.init.get("apiKeySource"),
            "permission_mode": self.init.get("permissionMode"),
            "cli_version": self.init.get("claude_code_version"),
            "session_id": (self.result or {}).get("session_id") or self.init.get("session_id"),
            "agent_error": (self.result or {}).get("is_error"),
            "result_subtype": (self.result or {}).get("subtype"),
            "api_error_status": (self.result or {}).get("api_error_status"),
            "api_error_type": (self.result or {}).get("api_error_type"),
            "result_text": str((self.result or {}).get("result") or "")[:2000],
            "docs_read": sorted(self.docs_read),
            "num_turns": (self.result or {}).get("num_turns"),
            "code_edit_calls": self.edit_calls,
            "files_edited": len(self.files_edited),
            "bash_calls": self.bash_calls,
            "verification_runs": self.verify_runs,
            # 결과를 받지 못한 검증 호출(시간 초과·중단)은 시간에 넣지 않는다
            "verification_time_s": round(self.verify_time_s, 3),
            "verification_unfinished": len([v for v in self._pending.values() if v[0] == "verify"]),
            "stream_parse_errors": self.parse_errors,
            **usage,
        }


# ---------------------------------------------------------------- 중단 사유 분류 (O-13)
# 인증 실패·이용 한도·인프라 장애·모델 사용 불가는 개발 실패와 구분하고 실험을 중단한다.
ABORT_REASONS = ("AUTH_FAILURE", "USAGE_LIMIT", "INFRA_FAILURE", "MODEL_UNAVAILABLE")
_AUTH = re.compile(r"(?i)invalid api key|invalid_api_key|authentication_error|oauth (access )?token|"
                   r"not logged in|/login|unauthori[sz]ed|missing bearer|permission_error|\b40[13]\b")
_LIMIT = re.compile(r"(?i)usage limit|rate.?limit|quota|insufficient_quota|too many requests|\b429\b")
_MODEL = re.compile(r"(?i)(model\S*\s.*(not found|does not exist|not supported|unsupported|not available|"
                    r"no access))|(unsupported|invalid)\S*\s+(value\s+)?.*reasoning")
DOCKER_RUN_FAILED = (125, 126, 127)


def classify_claude(rc: int | None, summary: dict, stderr: str, timed_out: bool) -> str | None:
    """Claude 호출의 중단 사유. None이면 개발 결과(성공·실패·시간 초과)로 처리한다."""
    if timed_out:
        return None
    status, etype = summary.get("api_error_status"), str(summary.get("api_error_type") or "")
    failed = bool(status) or bool(summary.get("agent_error")) or rc not in (0, None)
    text = f"{etype} {summary.get('result_text', '')} {stderr}" if failed else etype
    if status in (401, 403) or _AUTH.search(text):
        return "AUTH_FAILURE"
    if status == 429 or _LIMIT.search(text):
        return "USAGE_LIMIT"
    if failed and _MODEL.search(text):
        return "MODEL_UNAVAILABLE"
    if (isinstance(status, int) and status >= 500) or etype in ("api_error", "overloaded_error"):
        return "INFRA_FAILURE"
    if rc in DOCKER_RUN_FAILED or (rc not in (0, None) and summary.get("result_subtype") is None):
        return "INFRA_FAILURE"  # 컨테이너가 뜨지 않았거나 CLI가 결과 이벤트 없이 끝남
    return None


def codex_events(lines: list[str]) -> tuple[list[dict], int]:
    events, bad = [], 0
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            e = json.loads(line)
            if isinstance(e, dict):
                events.append(e)
        except json.JSONDecodeError:
            bad += 1
    return events, bad


def codex_errors(events: list[dict]) -> list[str]:
    out = []
    for e in events:
        if e.get("type") == "error":
            out.append(str(e.get("message", "")))
        elif e.get("type") == "turn.failed":
            out.append(str((e.get("error") or {}).get("message", "")))
    return out


def codex_final_message(events: list[dict]) -> str | None:
    """마지막 agent_message 텍스트 (--output-schema를 주면 JSON 문자열)."""
    texts = [((e.get("item") or {}).get("text")) for e in events
             if e.get("type") == "item.completed" and (e.get("item") or {}).get("type") == "agent_message"]
    texts = [t for t in texts if isinstance(t, str)]
    return texts[-1] if texts else None


def classify_codex(rc: int | None, events: list[dict], stderr: str, timed_out: bool) -> str | None:
    """Codex 호출의 중단 사유. 턴이 정상 완료되면 None(결과 판정은 Review 파서가 한다)."""
    if timed_out:
        return None
    if any(e.get("type") == "turn.completed" for e in events) and rc == 0:
        return None
    text = " ".join(codex_errors(events)) + " " + stderr
    if _AUTH.search(text):
        return "AUTH_FAILURE"
    if _LIMIT.search(text):
        return "USAGE_LIMIT"
    if _MODEL.search(text):
        return "MODEL_UNAVAILABLE"
    return "INFRA_FAILURE"


def mask(text: str, secrets: list[str]) -> str:
    """로그에 남기기 전에 비밀값을 지운다. 짧은 값(8자 미만)은 오탐이 많아 다루지 않는다."""
    for s in sorted({s for s in secrets if s and len(s) >= 8}, key=len, reverse=True):
        text = text.replace(s, "***")
    return text


def parse_junit(xml_texts: list[str]) -> dict:
    """JUnit XML 결과 → 테스트별 상태(PASS/FAIL/ERROR/SKIPPED)."""
    import xml.etree.ElementTree as ET
    cases = {}
    for text in xml_texts:
        root = ET.fromstring(text)
        for tc in root.iter("testcase"):
            key = f"{tc.get('classname')}#{tc.get('name')}"
            if tc.find("failure") is not None:
                status = "FAIL"
            elif tc.find("error") is not None:
                status = "ERROR"
            elif tc.find("skipped") is not None:
                status = "SKIPPED"
            else:
                status = "PASS"
            cases[key] = status
    return cases


def regressions(previous: dict, current: dict) -> dict:
    """이전 단계에서 통과한 테스트 중 이번에 실패·오류인 것, 그리고 사라진 것."""
    failed = sorted(k for k, v in previous.items() if v == "PASS" and current.get(k) in ("FAIL", "ERROR"))
    removed = sorted(k for k, v in previous.items() if v == "PASS" and k not in current)
    return {"regressed": failed, "removed": removed}
