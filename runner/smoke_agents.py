"""실제 인증 정보로 하는 최소 실행 검증 (본 실험 전 1회). WSL2 Ubuntu에서 실행한다.

각 대상에서 짧은 요청을 한 번 보내고 다음을 확인한다. DB는 건드리지 않는다.
본 실험과 같은 명령(runner/run_settings.json의 모델·추론 수준, Review의 구조화 출력 스키마)을 쓴다.
- 인증 방식: Claude init 이벤트의 apiKeySource (ANTHROPIC_API_KEY = API 키, none = 구독 토큰)
- 실제 모델: Claude modelUsage의 모델 ID가 요청 모델인지 / Codex는 요청 모델로 턴이 완료되는지
- Review 형식: Codex 결과가 Review 스키마로 파싱되는지
- 토큰: runner/metrics.py로 정규화한 입력·캐시·출력·추론 토큰
- 출력·로그에 비밀값이 나타나지 않는지
- 개발 컨테이너의 환경 변수 이름에 관리자·다른 실험군 DB 정보가 없는지(--env-check, 실험군 비밀번호 필요)

사용:
    export CLAUDE_CODE_OAUTH_TOKEN=...   # 또는 ANTHROPIC_API_KEY (둘 중 하나만)
    export CODEX_API_KEY=...             # 또는 OPENAI_API_KEY (Review 확인 시)
    python3 runner/smoke_agents.py --claude basic --claude hardened --codex review
    python3 runner/smoke_agents.py --env-check A   # EXPERIMENT_A_DB_PASSWORD 등이 설정된 셸에서
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

RUNNER = Path(__file__).resolve().parent
REPO = RUNNER.parent
sys.path[:0] = [str(RUNNER), str(REPO / "sandbox"), str(REPO)]

import launch  # noqa: E402
from agent_env import ADMIN_ONLY_PREFIXES, DEV_AUTH, build_agent_env, env_file, scrubbed_host_env  # noqa: E402
from metrics import (ClaudeStream, classify_claude, classify_codex, codex_events, codex_final_message,  # noqa: E402
                     mask, normalize_codex)
from stages import claude_command, load_settings  # noqa: E402
from harness.review import review as rv  # noqa: E402

PROMPT = "reply with ok"
REVIEW_PROMPT = ("이 디렉터리에는 검토할 코드가 없다. 결함이 없으므로 status를 APPROVED, findings를 빈 목록으로 하고 "
                 "summary에 'smoke'라고 적어 정해진 JSON 형식으로만 답한다.")


def _workspace() -> Path:
    ws = Path(tempfile.mkdtemp(prefix="smoke-", dir=Path.home()))
    os.chmod(ws, 0o700)
    return ws


def _run(profile_name: str, cmd: list[str], agent_env: dict, ws: Path) -> tuple[int, str, str]:
    profile = launch.load_profile(profile_name)
    problems = launch.preflight(profile)
    if problems:
        raise SystemExit(f"[{profile_name}] 실행 전 점검 실패: {problems}")
    with env_file({**agent_env, **profile.get("proxy_env", {})}, forbidden_dirs=[REPO]) as ef:
        full = launch.build_command(profile, ws, cmd, repo_root=REPO, env_file=ef)
        p = subprocess.run(full, env=scrubbed_host_env(), stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=300)
    return p.returncode, p.stdout, p.stderr


def smoke_claude(profile_name: str, settings: dict, secrets: list[str]) -> dict:
    present = [k for k in DEV_AUTH if os.environ.get(k)]
    if len(present) != 1:
        return {"target": f"claude/{profile_name}", "ok": False, "error": f"인증 변수는 하나만: {present or '없음'}"}
    if not settings["claude"].get("model"):
        return {"target": f"claude/{profile_name}", "ok": False, "error": "run_settings.json의 claude.model이 비어 있다"}
    cmd = claude_command(PROMPT, settings)  # 본 실험과 같은 모델·추론 수준·권한 모드
    ws = _workspace()
    try:
        rc, out, err = _run(profile_name, cmd, {present[0]: os.environ[present[0]]}, ws)
    finally:
        shutil.rmtree(ws, ignore_errors=True)
    stream = ClaudeStream()
    for line in out.splitlines():
        stream.feed(line, 0.0)
    s = stream.summary()
    leaked = any(x in out or x in err for x in secrets)
    want = settings["claude"]["model"]
    model_ok = any(m == want or m.startswith(want) for m in s["models_used"])
    return {"target": f"claude/{profile_name}",
            "ok": rc == 0 and not s["agent_error"] and not leaked and model_ok and s["usage_status"] == "reported",
            "exit_code": rc, "abort_reason": classify_claude(rc, s, err, False), "auth_env": present[0],
            "api_key_source": s["api_key_source"], "effort_requested": settings["claude"].get("effort"),
            "model_requested": want, "model_ok": model_ok, "model_reported": s["model_reported"],
            "models_used": s["models_used"], "input_tokens_total": s["input_tokens_total"],
            "cache_read_tokens": s["cache_read_tokens"], "cache_write_tokens": s["cache_write_tokens"],
            "output_tokens_total": s["output_tokens_total"], "reasoning_tokens": s["reasoning_tokens"],
            "cost_usd": s["cost_usd"], "usage_status": s["usage_status"], "secret_in_output": leaked,
            "error_tail": None if rc == 0 else mask((err or out)[-400:], secrets)}


def smoke_codex(profile_name: str, settings: dict, secrets: list[str]) -> dict:
    agent_env = build_agent_env("B", "review", env=os.environ)
    if not agent_env:
        return {"target": f"codex/{profile_name}", "ok": False, "error": "CODEX_API_KEY 또는 OPENAI_API_KEY 없음"}
    cmd = rv.codex_command(settings["codex"], REVIEW_PROMPT)  # 본 실험 Review와 같은 명령(스키마·모델·추론 수준)
    ws = _workspace()
    try:
        rv.prepare_review_dir(ws, "")
        rc, out, err = _run(profile_name, cmd, agent_env, ws)
    finally:
        shutil.rmtree(ws, ignore_errors=True)
    events, _ = codex_events(out.splitlines())
    u = normalize_codex(events)
    parsed = rv.parse_review(codex_final_message(events))
    models = sorted({str(v) for e in events for k, v in _walk(e) if k == "model"})
    leaked = any(x in out or x in err for x in secrets)
    return {"target": f"codex/{profile_name}",
            "ok": rc == 0 and u["usage_status"] == "reported" and not leaked and parsed["parse_error"] is None,
            "exit_code": rc, "abort_reason": classify_codex(rc, events, err, False), "auth_env": "CODEX_API_KEY",
            "model_requested": settings["codex"].get("model"), "effort_requested": settings["codex"].get("reasoning_effort"),
            "review_status": parsed["status"], "review_parse_error": parsed["parse_error"],
            "model_reported": models or None, "input_tokens_total": u["input_tokens_total"],
            "cache_read_tokens": u["cache_read_tokens"], "output_tokens_total": u["output_tokens_total"],
            "reasoning_tokens": u["reasoning_tokens"], "usage_status": u["usage_status"], "secret_in_output": leaked,
            "error_tail": None if rc == 0 else mask((err or out)[-400:], secrets)}


def _walk(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k, v
            yield from _walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v)


def env_check(group: str, secrets: list[str]) -> dict:
    """개발 컨테이너 안의 환경 변수 이름과, 관리자·다른 실험군 비밀값이 없는지."""
    cfg = json.loads((REPO / "experiments" / group / "config.json").read_text(encoding="utf-8"))
    agent_env = build_agent_env(group, "dev", env=os.environ)
    ws = _workspace()
    try:
        rc, out, err = _run(cfg["sandbox_profile"], ["env"], agent_env, ws)
    finally:
        shutil.rmtree(ws, ignore_errors=True)
    names = sorted({line.split("=", 1)[0] for line in out.splitlines() if "=" in line})
    own = {v for k, v in agent_env.items()}
    forbidden = [x for x in secrets if x not in own]
    return {"target": f"env/{group}", "ok": rc == 0 and not any(n.startswith(ADMIN_ONLY_PREFIXES) for n in names)
            and not any(x in out for x in forbidden),
            "names": names, "admin_or_other_group_value_found": any(x in out for x in forbidden)}


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty():
            stream.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--claude", action="append", default=[], choices=["basic", "hardened"])
    ap.add_argument("--codex", action="append", default=[], choices=["review"])
    ap.add_argument("--env-check", action="append", default=[], choices=["A", "B", "C"])
    args = ap.parse_args(argv)
    settings = load_settings(REPO)
    names = DEV_AUTH + ("OPENAI_API_KEY", "CODEX_API_KEY", "RUNNER_DB_ADMIN_PASSWORD") + tuple(
        k for k in os.environ if k.startswith("EXPERIMENT_") and k.endswith("_DB_PASSWORD"))
    secrets = [os.environ[n] for n in names if os.environ.get(n) and len(os.environ[n]) >= 8]
    results = [smoke_claude(p, settings, secrets) for p in args.claude]
    results += [smoke_codex(p, settings, secrets) for p in args.codex]
    results += [env_check(g, secrets) for g in args.env_check]
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0 if results and all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
