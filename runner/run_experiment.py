"""실험 1회 실행: 작업 공간 생성 → 실험군 DB 준비 → Agent 컨테이너 실행.

모든 실험군(A/B/C)에 같은 절차를 적용한다. 실험군 사이의 차이(Review, Harness, 강화 Sandbox)는
그 위에 더해지는 것이며, 이 절차의 격리 조건은 바뀌지 않는다.

1. 작업 공간 생성 (runner/workspace.py): baseline/docs만 저장소 밖에 복사
2. DB 준비 (runner/db.py): 권한 분리 검증 → 해당 실험군 DB 삭제·재생성 → 교차 접근 차단 확인
   → 초기 상태 확인. 하나라도 실패하면 Agent를 실행하지 않고 중단한다.
3. 환경 변수 (runner/agent_env.py): 해당 실험군의 DB 접속 정보만 담은 임시 env 파일
4. 컨테이너 실행 (sandbox/launch.py): 작업 공간 하나만 마운트, 관리자 저장소·결과·다른 env 파일 접근 불가

5. (--stages) 단계 실행 (runner/stages.py): A 작성 / B 작성+Review 수정 루프 / C 작성+검증·Review·Gate,
   측정(토큰·시간·횟수), 스냅샷, 사후 check, 외부 평가(runner/evaluate.py)

사용 예 (WSL2 Ubuntu에서):
    python3 runner/run_experiment.py --group A --repeat 1 --stages S1-S7       # 본 실험 1회 (README O-15 순서)
    python3 runner/run_experiment.py --group A --repeat 1 --prepare-only       # 작업 공간·DB만 준비
    python3 runner/run_experiment.py --group A --repeat 1 -- <명령>             # 임의 명령(측정 없음)
    python3 runner/run_experiment.py --resume <RUN_ID> [--intervention-minutes 3]  # 이용 한도 일시 중단 후 재개

종료 코드: 0 정상, 2 DB 준비 실패, 3 Sandbox 점검 실패, 4 작업 공간 파일 시스템, 5 설정·인증 문제(재개 거부 포함),
          6 실행 중 중단(인증 실패, 명시적이지 않은 이용 한도, 인프라 장애, 모델 사용 불가·불일치, 격리 위반),
          7 일시 중단(제공자가 이용 한도를 명시적으로 알림. --resume으로 이어서 실행)
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

RUNNER_DIR = Path(__file__).resolve().parent
REPO_ROOT = RUNNER_DIR.parent
sys.path.insert(0, str(REPO_ROOT / "sandbox"))

import launch  # noqa: E402
from agent_env import DEV_AUTH, build_agent_env, env_file, scrubbed_host_env  # noqa: E402
from db import GROUPS, DbCheckError, log_event, prepare_group_database  # noqa: E402
from workspace import create_workspace, default_workspace_root  # noqa: E402
import hostfs  # noqa: E402

RUNS_LOG = REPO_ROOT / "results" / "raw" / "runs.jsonl"


def launch_container(cmd: list[str], env: dict) -> int:
    # stdin을 닫는다: docker run -i에 터미널 stdin이 이어지면 claude -p·codex exec가 입력을 기다리며 멈춘다
    return subprocess.call(cmd, env=env, stdin=subprocess.DEVNULL)


def _setup(group, repeat, *, env, repo_root, workspace_root, admin, profile, prepare_only, db_log,
           runs_log, preflight, require_linux_fs, db_prepare=prepare_group_database):
    """작업 공간·DB·실행 전 점검 (모든 모드 공통). 성공하면 dict, 중단하면 종료 코드(int)."""
    cfg = json.loads((repo_root / "experiments" / group / "config.json").read_text(encoding="utf-8"))
    profile = profile or launch.load_profile(cfg["sandbox_profile"])
    workspace_root = workspace_root or default_workspace_root(repo_root)
    # O-8: A/B/C 모두 WSL2 Linux 파일 시스템의 작업 공간을 쓴다(Windows 경로 마운트는 시간 측정을 흔든다)
    fs_problem = hostfs.linux_fs_problem(workspace_root) if require_linux_fs else None
    if fs_problem:
        log_event({"event": "run", "group": group, "repeat": repeat,
                   "status": "ABORTED_WORKSPACE_FS", "error": fs_problem}, [], runs_log)
        print(f"[중단] {fs_problem}", file=sys.stderr)
        return 4

    record = create_workspace(group, repeat, repo_root=repo_root, workspace_root=workspace_root)
    run_id, ws = record["run_id"], Path(record["workspace"])
    event = {"event": "run", "run_id": run_id, "group": group, "repeat": repeat, "status": "PENDING",
             "baseline_commit": record["baseline_commit"], "admin_commit": record["admin_commit"],
             "profile": cfg["sandbox_profile"], "image": profile["image"]}

    try:
        kwargs = {"env": env, "repo_root": repo_root, "admin": admin}
        if db_log:
            kwargs["log_path"] = db_log
        db_report = db_prepare(group, run_id, **kwargs)
        event["db_initial_state"] = db_report["initial_state"]["fingerprint"]
        event["db_warnings"] = db_report["grants"].get("warnings", [])
        for w in event["db_warnings"]:
            print(f"[경고] {w}", file=sys.stderr)
    except DbCheckError as e:
        event.update(status="ABORTED_DB_PREPARE", error=str(e))
        log_event(event, [], runs_log)
        print(f"[중단] DB 준비 실패로 실험을 시작하지 않는다: {e}", file=sys.stderr)
        return 2

    if prepare_only:
        event["status"] = "PREPARED"
        log_event(event, [], runs_log)
        return 0

    problems = preflight(profile)
    if problems:
        event.update(status="ABORTED_SANDBOX_PREFLIGHT", error=problems)
        log_event(event, [], runs_log)
        for p in problems:
            print(f"[중단] {p}", file=sys.stderr)
        return 3

    agent_env = build_agent_env(group, "dev", env=env, proxy_env=profile.get("proxy_env"))
    if not any(k in agent_env for k in DEV_AUTH):
        print("[경고] Agent 인증 정보(ANTHROPIC_API_KEY 또는 CLAUDE_CODE_OAUTH_TOKEN)가 없다.", file=sys.stderr)
    return {"cfg": cfg, "profile": profile, "workspace_root": workspace_root, "run_id": run_id, "ws": ws,
            "event": event, "agent_env": agent_env, "baseline_commit": record["baseline_commit"]}


def run(group: str, repeat: int, agent_cmd: list[str], *, env: dict | None = None,
        repo_root: Path = REPO_ROOT, workspace_root: Path | None = None, admin=None,
        profile: dict | None = None, launcher=None, prepare_only: bool = False,
        db_log: Path | None = None, runs_log: Path = RUNS_LOG, preflight=launch.preflight,
        require_linux_fs: bool = True) -> int:
    """임의 명령 모드: 준비 후 주어진 명령을 컨테이너에서 한 번 실행한다(측정 없음)."""
    env = os.environ if env is None else env
    launcher = launcher or launch_container
    ctx = _setup(group, repeat, env=env, repo_root=repo_root, workspace_root=workspace_root, admin=admin,
                 profile=profile, prepare_only=prepare_only, db_log=db_log, runs_log=runs_log,
                 preflight=preflight, require_linux_fs=require_linux_fs)
    if isinstance(ctx, int):
        return ctx
    event, agent_env = ctx["event"], ctx["agent_env"]
    with env_file(agent_env, forbidden_dirs=[repo_root, ctx["workspace_root"]]) as ef:
        cmd = launch.build_command(ctx["profile"], ctx["ws"], agent_cmd, repo_root=repo_root,
                                   name=f"agent-{ctx['run_id']}", env_file=ef)
        started = datetime.now(timezone.utc)
        rc = launcher(cmd, env=scrubbed_host_env(env))
    event.update(status="FINISHED", exit_code=rc, env_names=sorted(agent_env),
                 started_at=started.isoformat(), finished_at=datetime.now(timezone.utc).isoformat())
    log_event(event, [], runs_log)
    return rc


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty():
            stream.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--group", choices=GROUPS)
    ap.add_argument("--repeat", type=int)
    ap.add_argument("--resume", metavar="RUN_ID",
                    help="이용 한도로 일시 중단(종료 코드 7)된 실행을 같은 run_id로 이어서 실행 (실험군·반복·단계는 기록에서 읽는다)")
    ap.add_argument("--intervention-minutes", type=float,
                    help="--resume: 재개에 든 관리자 시간(분). 사람 개입 기록(RESUME)에 남긴다")
    ap.add_argument("--prepare-only", action="store_true", help="작업 공간과 DB만 준비하고 Agent는 실행하지 않음")
    ap.add_argument("--stages", help="단계 실행과 측정: S1 · S1,S2 · S1-S7")
    ap.add_argument("--skip-evaluation", action="store_true",
                    help="외부 평가 없이 실행(기록에 남는다). 나중에 runner/evaluate.py --run-id로 평가")
    ap.add_argument("agent_cmd", nargs=argparse.REMAINDER)
    args = ap.parse_args(argv)
    agent_cmd = args.agent_cmd[1:] if args.agent_cmd[:1] == ["--"] else args.agent_cmd
    if args.resume:
        if args.stages or args.prepare_only or agent_cmd or args.skip_evaluation or args.group or args.repeat is not None:
            ap.error("--resume은 다른 실행 옵션과 함께 쓰지 않는다 (실험군·반복·단계·평가 설정은 일시 중단 기록을 따른다)")
        import stages
        return stages.resume_stages(args.resume, env=os.environ, repo_root=REPO_ROOT, runs_log=RUNS_LOG,
                                    intervention_minutes=args.intervention_minutes)
    if not args.group or args.repeat is None:
        ap.error("--group과 --repeat가 필요하다 (재개는 --resume <RUN_ID>)")
    if args.stages:
        if agent_cmd or args.prepare_only:
            ap.error("--stages는 명령·--prepare-only와 함께 쓰지 않는다 (Runner가 Claude 명령을 만든다)")
        import stages
        env = os.environ
        return stages.run_stages(
            args.group, args.repeat, stages.parse_stages(args.stages), env=env, repo_root=REPO_ROOT,
            runs_log=RUNS_LOG, skip_evaluation=args.skip_evaluation,
            setup=lambda: _setup(args.group, args.repeat, env=env, repo_root=REPO_ROOT, workspace_root=None,
                                 admin=None, profile=None, prepare_only=False, db_log=None, runs_log=RUNS_LOG,
                                 preflight=launch.preflight, require_linux_fs=True))
    if not agent_cmd and not args.prepare_only:
        ap.error("Agent 명령이 필요하다 (-- 뒤에 지정), --stages 또는 --prepare-only")
    return run(args.group, args.repeat, agent_cmd, prepare_only=args.prepare_only)


if __name__ == "__main__":
    sys.exit(main())
