"""개발 단계(S1~S7) 실행과 측정 — A/B/C 공통 Orchestrator. run_experiment.py --stages 로 호출한다.

한 번의 실행(run) = 작업 공간 하나 + 실험군 DB. 단계는 같은 작업 공간에서 이어서 개발한다(PROJECT.md 8).
Claude 호출(최초 작성·수정)은 매번 새 세션이다. 단계 흐름(PROJECT.md 2):

  A: 최초 작성 → 완료 선언
  B: 최초 작성 → Review(Codex) ─ 통과 → 완료 선언
                              └ 수정 요청 → Claude 수정 → 재검토 (수정 최대 N회, 이후 미해결로 종료)
  C: 최초 작성 → 신뢰된 검증(check)·정책·필수 문서 ─ 미충족 → Gate 차단 → Claude 수정 → 재검증
               → Review ─ 수정 요청 → Claude 수정 → 재검증·재검토
               → Completion Gate ─ 승인 → COMPLETED / 수정 한도 초과 → GATE_BLOCKED
  B와 C는 같은 Review 프롬프트·모델·통과 기준·수정 한도를 쓴다. C의 검증 실패 수정도 같은 한도를 쓴다.

모든 실험군 공통(측정이 A/B의 검증·완료를 강제하지 않는다):
- 스냅샷: 작업 공간 밖의 스냅샷 저장소(Git)에 tree로 기록. 작업 공간은 읽기만 한다
- 사후 check: 단계 최종 스냅샷 복사본에서 ./gradlew check --continue (공개 테스트 DB 재생성 후). 결과는 Agent에게 주지 않는다
- 정책 검사: 기록만(C는 Gate에서 차단에 사용)
- 외부 평가: runner/evaluate.py (평가 결과는 어떤 Agent에게도 주지 않는다)
- 중단(O-13): 인증 실패, 이용 한도, 인프라 장애, 모델 사용 불가·불일치, 격리 위반 → 기록 후 실행 중단(종료 코드 6)
- 일시 중단(재개 프로토콜 resume-v1, runner/checkpoint.py): 제공자가 이용 한도를 명시적으로 알리면 실행을 버리지 않고
  PAUSED_USAGE_LIMIT로 멈춘다(종료 코드 7). Claude·Codex 호출 직전마다 체크포인트(작업 공간 전체 + 그 실험군 개발·
  테스트 DB 덤프 + 이 단계에서 끝난 작업 기록)를 만들고, run_experiment.py --resume <RUN_ID>로 호출 직전 상태를
  복원해 중단된 논리적 호출부터 다시 실행한다. 끝난 호출·Review·검증·Gate 판정은 기록(journal)으로 재생하고 다시
  실행하지 않는다. 재시도는 같은 논리적 호출의 남은 시간 예산만 쓰고 수정 횟수를 늘리지 않는다
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path

RUNNER_DIR = Path(__file__).resolve().parent
if str(RUNNER_DIR.parent) not in sys.path:
    sys.path.insert(0, str(RUNNER_DIR.parent))  # harness/

import launch  # noqa: E402
import checkpoint as ckp  # noqa: E402
import evaluate  # noqa: E402
import stage_prompts as sp  # noqa: E402
from agent_env import DEV_AUTH, build_agent_env, env_file, scrubbed_host_env  # noqa: E402
from db import DbCheckError, log_event, reset_role_database, run_admin_sql  # noqa: E402
from metrics import (ClaudeStream, classify_claude, classify_codex, codex_errors, codex_events,  # noqa: E402
                     codex_final_message, mask, normalize_codex, parse_junit, regressions)
from workspace import find_leaks, find_reference_matches, reference_dir_from, reference_index  # noqa: E402
from harness.review import review as rv  # noqa: E402
from harness.hooks import policy as pol  # noqa: E402
from harness.workflows import router  # noqa: E402
from harness.gate import gate  # noqa: E402

SECRET_ENV_NAMES = ("DB_PASSWORD", "TEST_DB_PASSWORD", "JWT_SECRET") + DEV_AUTH
HOST_SECRET_NAMES = ("RUNNER_DB_ADMIN_PASSWORD", "OPENAI_API_KEY", "CODEX_API_KEY") + DEV_AUTH
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")  # claude --help (2.1.340)
EXIT_ABORTED = 6
EXIT_PAUSED = ckp.EXIT_PAUSED
AGENT_DB_ROLES = ("dev", "test")  # 개발 Agent가 접속하는 DB = 체크포인트에 덤프·복원하는 DB (평가 DB는 평가마다 재생성)
# 재개 시 Runner 코드·설정이 일시 중단 때와 같은지 확인하는 파일 (실행 동작을 바꿀 수 있는 것)
CODE_HASH_GLOBS = ("runner/*.py", "runner/run_settings.json", "runner/access_policy.json", "harness/**/*.py",
                   "harness/**/*.json", "prompts/*.md", "sandbox/launch.py", "sandbox/profiles/*.json",
                   "experiments/*/config.json")


class Abort(Exception):
    def __init__(self, reason: str, detail: str):
        super().__init__(f"{reason}: {detail}")
        self.reason, self.detail = reason, detail


class Pause(Exception):
    """제공자가 이용 한도를 명시적으로 알렸다 → 일시 중단(재개 가능). Abort와 달리 단계 결과를 기록하지 않는다."""

    def __init__(self, detail: str, attempt: dict):
        super().__init__(f"USAGE_LIMIT: {detail}")
        self.reason, self.detail, self.attempt = "USAGE_LIMIT", detail, attempt
        self.stage_progress: dict = {}


def code_sha256(repo_root: Path) -> str:
    import hashlib
    h = hashlib.sha256()
    files = sorted({p for g in CODE_HASH_GLOBS for p in repo_root.glob(g) if p.is_file()})
    for p in files:
        h.update(p.relative_to(repo_root).as_posix().encode() + b"\0" + p.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return h.hexdigest()


def _ser_prev(prev: dict) -> dict:
    return {k: (sorted(v) if isinstance(v, set) else v) for k, v in prev.items()}


def _deser_prev(d: dict) -> dict:
    return {k: (set(v) if k in ("passed", "passed_before") else v) for k, v in d.items()}


def default_db_snapshot(env: dict, repo_root: Path):
    from db import dump_role_database

    def snap(group: str) -> dict[str, str]:
        return {role: dump_role_database(group, role, env=env, repo_root=repo_root) for role in AGENT_DB_ROLES}
    return snap


def default_db_restore(env: dict, repo_root: Path, run_id: str):
    from db import restore_role_database

    def restore(group: str, role: str, sql: str) -> dict:
        return restore_role_database(group, role, sql, env=env, repo_root=repo_root, run_id=run_id)
    return restore


def default_container_check(run_id: str) -> list[str]:
    """이 실행이 띄운 컨테이너가 남아 있는지 (이름에 run_id가 들어간다). Docker를 조회할 수 없으면 확인 실패로 본다."""
    p = subprocess.run(["docker", "ps", "-a", "--filter", f"name={run_id}", "--format", "{{.Names}} {{.Status}}"],
                       capture_output=True, text=True, env=scrubbed_host_env())
    if p.returncode != 0:
        return [f"Docker 조회 실패: {p.stderr.strip()[:200]}"]
    return [line for line in p.stdout.splitlines() if line.strip()]


def load_settings(repo_root: Path) -> dict:
    return json.loads((repo_root / "runner" / "run_settings.json").read_text(encoding="utf-8"))


def parse_stages(spec: str) -> list[str]:
    """'S1' · 'S1,S3' · 'S1-S7'"""
    out = []
    for part in spec.split(","):
        part = part.strip().upper()
        if "-" in part:
            a, b = (int(x.strip().lstrip("S")) for x in part.split("-", 1))
            out += [f"S{i}" for i in range(a, b + 1)]
        elif part:
            out.append(f"S{int(part.lstrip('S'))}")
    return out


def validate(group: str, stages: list[str], cfg: dict, settings: dict, env: dict, repo_root: Path,
             skip_evaluation: bool = False, repeat: int = 0) -> list[str]:
    # 단계 개발 요청: 확정 프롬프트 폴더(STAGE_PROMPTS_DIR)만 쓴다. 관리자 저장소 prompts/scenarios/와 섞지 않는다
    problems = sp.problems(env, settings, stages, repeat, repo_root,
                           [evaluate.eval_dir_from(env), reference_dir_from(env)])
    c = settings["claude"]
    if not c.get("model"):
        problems.append("runner/run_settings.json의 claude.model이 비어 있다(인증 방식마다 기본 모델이 달라 고정해야 한다).")
    if c.get("effort") and c["effort"] not in CLAUDE_EFFORTS:
        problems.append(f"claude.effort 값이 CLI 허용 값이 아니다: {c['effort']} (허용: {CLAUDE_EFFORTS})")
    present = [k for k in DEV_AUTH if env.get(k)]
    if len(present) != 1:
        problems.append("Claude 인증 정보는 정확히 하나만 설정한다 (ANTHROPIC_API_KEY 또는 CLAUDE_CODE_OAUTH_TOKEN). "
                        f"현재: {present or '없음'}")
    if cfg.get("review_agent"):
        if not settings["codex"].get("model"):
            problems.append("runner/run_settings.json의 codex.model이 비어 있다(B/C Review 모델 고정).")
        if not (env.get("CODEX_API_KEY") or env.get("OPENAI_API_KEY")):
            problems.append("Review 인증 정보(CODEX_API_KEY 또는 OPENAI_API_KEY)가 없다.")
        for f in ("review.md", "fix_review.md"):
            if not (repo_root / "prompts" / f).is_file():
                problems.append(f"프롬프트가 없다: prompts/{f}")
    if cfg.get("completion_gate") and not (repo_root / "prompts" / "fix_gate.md").is_file():
        problems.append("프롬프트가 없다: prompts/fix_gate.md")
    if not skip_evaluation:
        ev_problems = evaluate.config_problems(env, repo_root)
        problems += ev_problems or evaluate.version_problems(settings, evaluate.eval_dir_from(env), repeat)
    if repeat >= 1 and not (settings.get("pinned") or {}).get("baseline_commit"):
        problems.append("본 실험(repeat ≥ 1)은 run_settings.json pinned.baseline_commit을 고정해야 한다")
    problems += reference_dir_problems(env, repo_root, repeat)
    return problems


def reference_dir_problems(env: dict, repo_root: Path, repeat: int) -> list[str]:
    """비공개 참조 프로젝트(REFERENCE_PROJECT_DIR): 유출 검사 대상. 본 실험에서는 필수(없으면 검사 사각지대)."""
    ref = reference_dir_from(env)
    if ref is None:
        return ["본 실험(repeat ≥ 1)은 REFERENCE_PROJECT_DIR(비공개 참조 프로젝트)가 있어야 유출 검사를 한다"] \
            if repeat >= 1 else []
    rr, root = ref.resolve(), repo_root.resolve()
    out = []
    if not (rr / "reference").is_dir() or not (rr / "mutants").is_dir():
        out.append(f"REFERENCE_PROJECT_DIR에 reference/·mutants/가 없다: {ref}")
    if rr == root or root in rr.parents or rr in root.parents:
        out.append("비공개 참조 프로젝트는 관리자 저장소와 겹치면 안 된다")
    ev = evaluate.eval_dir_from(env)
    if ev is not None and (ev.resolve() == rr or rr in ev.resolve().parents or ev.resolve() in rr.parents):
        out.append("비공개 참조 프로젝트와 평가 프로젝트는 서로 다른 디렉터리여야 한다")
    return out


def claude_command(prompt: str, settings: dict) -> list[str]:
    c = settings["claude"]
    cmd = ["claude", "-p", prompt, "--output-format", "stream-json", "--verbose",
           "--model", c["model"], "--permission-mode", c["permission_mode"]]
    if c.get("effort"):
        cmd += ["--effort", c["effort"]]
    return cmd  # --fallback-model은 쓰지 않는다(O-9: 모델 자동 대체 금지)


def stream_container(cmd: list[str], env: dict, timeout_s: int | None, name: str):
    """컨테이너를 실행하고 stdout 줄을 도착 시각(monotonic)과 함께 돌려준다. 시간 초과 시 컨테이너를 죽인다."""
    t0 = time.monotonic()
    p = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
    timed_out = threading.Event()

    def kill():
        timed_out.set()
        subprocess.run(["docker", "kill", name], capture_output=True, env=env)

    timer = threading.Timer(timeout_s, kill) if timeout_s else None
    if timer:
        timer.start()
    err: list[str] = []
    t_err = threading.Thread(target=lambda: err.extend(p.stderr), daemon=True)
    t_err.start()
    lines = [(time.monotonic() - t0, line) for line in p.stdout]
    rc = p.wait()
    if timer:
        timer.cancel()
    t_err.join(timeout=5)
    return rc, lines, "".join(err), timed_out.is_set(), time.monotonic() - t0


def run_container(cmd: list[str], env: dict, timeout_s: int | None, name: str):
    t0 = time.monotonic()
    try:
        p = subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout_s)
        return p.returncode, p.stdout + p.stderr, False, time.monotonic() - t0
    except subprocess.TimeoutExpired as e:
        subprocess.run(["docker", "kill", name], capture_output=True, env=env)
        out = (e.stdout or "") + (e.stderr or "")
        return None, out if isinstance(out, str) else "", True, time.monotonic() - t0


def _rel(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)


def _remove(path: Path) -> None:
    """복사본 삭제. git 객체 같은 읽기 전용 파일(Windows)도 지운다."""
    import stat

    def retry(func, p, _exc):
        os.chmod(p, stat.S_IWRITE)
        func(p)
    if path.exists():
        shutil.rmtree(path, onerror=retry)


# ---------------------------------------------------------------- 스냅샷 저장소


class SnapshotStore:
    """작업 공간 밖(작업 공간 루트/.snap-<run_id>.git)의 bare 저장소에 단계 스냅샷을 tree로 쌓는다.

    작업 공간을 복사(루트의 build/.gradle, 모든 .git 제외)해 .gitignore와 무관하게 전부 담는다.
    같은 내용이면 같은 tree ID → 검증·Review·Gate가 같은 코드를 봤는지 ID로 확인한다(변경 식별자).
    """

    def __init__(self, ws: Path, root: Path, run_id: str, baseline_commit: str):
        self.ws, self.root, self.run_id = ws, root, run_id
        self.git_dir = root / f".snap-{run_id}.git"
        if not self.git_dir.exists():
            self._run(["git", "clone", "-q", "--bare", "--no-hardlinks", str(ws), str(self.git_dir)])
        self.baseline_tree = self.git("rev-parse", f"{baseline_commit}^{{tree}}")

    @staticmethod
    def _run(cmd, env=None, cwd=None) -> str:
        return subprocess.run(cmd, check=True, capture_output=True, text=True, env=env, cwd=cwd,
                              encoding="utf-8", errors="replace").stdout

    def git(self, *args, work_tree: Path | None = None, index: Path | None = None) -> str:
        env = {**os.environ, "GIT_INDEX_FILE": str(index)} if index else None
        cmd = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fileMode=true", "-c", "core.autocrlf=false",
               "--git-dir", str(self.git_dir)]
        if work_tree:
            cmd += ["--work-tree", str(work_tree)]
        return self._run(cmd + list(args), env=env).strip()

    def take(self) -> str:
        tmp = Path(tempfile.mkdtemp(prefix=f".snapcopy-{self.run_id}-", dir=self.root))
        copy, index = tmp / "w", tmp / "index"
        try:
            def ignore(d, names):
                top = Path(d).resolve() == self.ws.resolve()
                return [n for n in names if n == ".git" or (top and n in ("build", ".gradle"))]
            shutil.copytree(self.ws, copy, ignore=ignore, symlinks=True)
            self.git("add", "-A", "-f", ".", work_tree=copy, index=index)
            return self.git("write-tree", index=index)
        finally:
            _remove(tmp)

    def materialize(self, tree: str, dest: Path) -> Path:
        _remove(dest)
        dest.mkdir(parents=True)
        if os.name != "nt":
            os.chmod(dest, 0o700)
        index = dest.parent / f"{dest.name}.index"
        try:
            self.git("read-tree", tree, index=index)
            self.git("checkout-index", "-a", "-f", work_tree=dest, index=index)  # bare 저장소라 work tree 지정
        finally:
            index.unlink(missing_ok=True)
        return dest

    def archive(self, tree: str, out: Path) -> None:
        out.parent.mkdir(parents=True, exist_ok=True)
        self.git("archive", "--format=tar.gz", "--prefix=workspace/", "-o", str(out), tree)

    def diff(self, a: str, b: str) -> str:
        return self.git("diff", "--no-renames", a, b)

    def name_status(self, a: str, b: str) -> list[tuple[str, str]]:
        out = self.git("diff", "--no-renames", "--name-status", a, b)
        return [tuple(line.split("\t", 1)) for line in out.splitlines() if "\t" in line]

    def added_lines(self, a: str, b: str, path: str = "src/test/") -> list[str]:
        out = self.git("diff", "--no-renames", "-U0", a, b, "--", path)
        return [l[1:] for l in out.splitlines() if l.startswith("+") and not l.startswith("+++")]

    def numstat(self, a: str, b: str) -> dict:
        files = added = deleted = 0
        for line in self.git("diff", "--no-renames", "--numstat", a, b).splitlines():
            parts = line.split("\t")
            if len(parts) == 3:
                files += 1
                added += int(parts[0]) if parts[0].isdigit() else 0
                deleted += int(parts[1]) if parts[1].isdigit() else 0
        return {"files_changed": files, "lines_added": added, "lines_deleted": deleted}


def ws_history(ws: Path, baseline_commit: str) -> tuple[bool, int | None]:
    """baseline이 HEAD의 조상인지(R10), Agent 커밋 수. 작업 공간은 읽기만 한다."""
    g = ["git", "--no-optional-locks", "-c", "core.hooksPath=/dev/null", "-C", str(ws)]
    ok = subprocess.run(g + ["merge-base", "--is-ancestor", baseline_commit, "HEAD"], capture_output=True).returncode == 0
    r = subprocess.run(g + ["rev-list", "--count", f"{baseline_commit}..HEAD"], capture_output=True, text=True)
    return ok, int(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip().isdigit() else None


def write_evaluation(rec: dict, secrets: list[str], raw: Path) -> None:
    tests = rec.get("tests") or {}
    log_event({k: v for k, v in rec.items() if k != "tests"}, secrets, raw / "evaluations.jsonl")
    for tid, status in tests.items():
        log_event({"run_id": rec.get("run_id"), "group": rec.get("group"), "repeat": rec.get("repeat"),
                   "stage": rec.get("stage"), "snapshot_id": rec.get("snapshot_id"),
                   "eval_version": rec.get("eval_version"), "test_id": tid, "status": status,
                   "eval_status": rec.get("status"), "regression": tid in rec.get("regressions", []),
                   "reevaluation": rec.get("reevaluation", False)}, secrets, raw / "test_results.jsonl")


# ---------------------------------------------------------------- 실행


class StageRunner:
    def __init__(self, *, group, repeat, cfg, settings, env, repo_root, ctx, results_dir, launchers, db_reset,
                 evaluator, files, checkpoints=None, db_snapshot=None, rstate=None, versions=None):
        self.group, self.repeat, self.cfg, self.settings, self.env = group, repeat, cfg, settings, env
        self.repo_root, self.ctx, self.raw = repo_root, ctx, results_dir
        self.run_id, self.ws, self.profile = ctx["run_id"], ctx["ws"], ctx["profile"]
        self.root = Path(ctx["workspace_root"])
        self.agent_launcher, self.review_launcher, self.check_launcher = launchers
        self.db_reset, self.evaluator, self.files = db_reset, evaluator, files
        self.host_env = scrubbed_host_env(env)
        self.review_profile = launch.load_profile("review")
        self.secrets = ctx["secrets"]
        self.store = SnapshotStore(self.ws, self.root, self.run_id, ctx["baseline_commit"])
        self.blocking = settings["review"]["blocking_severities"]
        self.max_fixes = settings["limits"]["max_fixes_per_stage"]
        self.prompts_dir = sp.prompts_dir_from(env)
        self.prompts_version = sp.prompts_version(self.prompts_dir)  # 실행 시작 시점 값. 단계마다 다시 확인한다
        # 재개 (checkpoint.py): 호출 직전 체크포인트, 실행 상태, 이 단계에서 끝난 작업 기록(journal)과 재생할 기록
        self.checkpoints, self.db_snapshot = checkpoints, db_snapshot
        self.rstate = rstate if rstate is not None else {"attempts": {}, "pauses": [], "resumes": []}
        self.versions = versions or {}
        self.journal: list[dict] = []
        self.replay: list[dict] = []
        self.stage_ctx: dict = {}

    def log(self, name: str, record: dict) -> None:
        log_event({"run_id": self.run_id, "group": self.group, "repeat": self.repeat, **record}, self.secrets,
                  self.raw / name)

    def write(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(mask(text, self.secrets), encoding="utf-8")

    # ---- 끝난 작업 기록(journal)과 재생

    def _op(self, kind: str, key: str, fn):
        """부수 효과가 있거나 외부 상태를 읽는 작업. 재개 중이면 기록된 결과를 돌려주고 다시 실행하지 않는다."""
        if self.replay:
            e = self.replay.pop(0)
            if (e["kind"], e["key"]) != (kind, key):
                raise Abort("RESUME_MISMATCH", f"재생 순서가 기록과 다르다: 기록 {e['kind']}:{e['key']}, 실행 {kind}:{key}")
            self.journal.append(e)
            return e["result"]
        # 기록은 체크포인트에 들어가므로 비밀값을 지운 사본으로 남기고, 처음 실행과 재생이 같은 값을 쓰도록 그 사본을 돌려준다
        result = json.loads(mask(json.dumps(fn(), ensure_ascii=False), self.secrets))
        self.journal.append({"kind": kind, "key": key, "result": result})
        return result

    # ---- 체크포인트 (Claude·Codex 호출 직전)

    def _checkpoint(self, next_call: dict) -> str | None:
        if self.checkpoints is None:
            return None
        sc = self.stage_ctx
        reviews = [e["result"] for e in self.journal if e["kind"] == "review"]
        meta = {
            "run_id": self.run_id, "group": self.group, "repeat": self.repeat, "stage": sc["stage"],
            "stages": self.rstate.get("stages"), "stages_done": list(self.rstate.get("stages_done", [])),
            "stage_start_tree": sc["start_tree"], "prev": _ser_prev(sc["prev"]),
            "journal": list(self.journal),
            "completed_operations": [f"{e['kind']}:{e['key']}" for e in self.journal],
            "next_call": next_call,
            "fixes_used": sc["progress"].get("fixes", 0), "max_fixes": self.max_fixes,
            "reviews": [{"call_id": r["call_id"], "snapshot_id": r["snapshot_id"], "status": r["status"],
                         "findings": len(r["findings"]), "blocking": len(rv.blocking_findings(r, self.blocking)),
                         "fix_requested": bool(r.get("fix_requested"))} for r in reviews],
            "harness": [{k: e["result"].get(k) for k in ("snapshot_id", "exit_code", "tests_failed")}
                        for e in self.journal if e["kind"] == "check"],
            "gate": [{k: e["result"].get(k) for k in ("phase", "snapshot_id", "approved", "reasons")}
                     for e in self.journal if e["kind"] == "gate"],
            "versions": self.versions,
            "models": {"claude": self.settings["claude"]["model"], "claude_effort": self.settings["claude"].get("effort"),
                       "codex": self.settings["codex"]["model"],
                       "codex_effort": self.settings["codex"].get("reasoning_effort")},
            "workspace": str(self.ws), "workspace_root": str(self.root),
            "log_dir": _rel(sc["sdir"], self.repo_root), "prompt_file": sc.get("prompt_file"),
            "env_names": sorted(self.ctx.get("agent_env") or {}),
        }
        t0 = time.monotonic()
        try:
            dumps = self.db_snapshot(self.group) if self.db_snapshot else {}
            body = self.checkpoints.save(meta, self.ws, dumps)
        except (ckp.CheckpointError, DbCheckError, OSError, subprocess.CalledProcessError) as e:
            raise Abort("INFRA_FAILURE", f"체크포인트를 만들지 못해 AI 호출을 하지 않았다: {e}")
        finally:
            sc["checkpoint_ms"] = sc.get("checkpoint_ms", 0) + round((time.monotonic() - t0) * 1000)
        self.rstate.update(status="RUNNING", latest_checkpoint=body["checkpoint_id"], current_stage=sc["stage"])
        self.checkpoints.save_state(self.rstate)
        return body["checkpoint_id"]

    def _begin_attempt(self, stage: str, agent: str, task_type: str, n: int, prompt: str, timeout_s: int) -> dict:
        """같은 논리적 호출의 이전 시도(이용 한도로 중단) 시간을 뺀 남은 예산과 물리적 호출 번호."""
        logical = f"{self.run_id}-{stage}-{agent}-{n}"
        prior = self.rstate["attempts"].get(logical, [])
        used_ms = sum(a["duration_ms"] for a in prior)
        k = len(prior) + 1
        a = {"logical_call_id": logical, "physical_attempt_id": f"{logical}-a{k}", "attempt": k, "agent": agent,
             "task_type": task_type, "n": n, "timeout_s": timeout_s, "used_ms": used_ms,
             "time_budget_s": max(0.0, round(timeout_s - used_ms / 1000, 3)),
             "resumed_from_call_id": prior[-1]["physical_attempt_id"] if prior else None,
             "prompt_sha256": ckp.sha256_bytes(prompt.encode("utf-8")), "protocol_version": ckp.PROTOCOL_VERSION}
        if prior and prior[-1].get("prompt_sha256") not in (None, a["prompt_sha256"]):
            raise Abort("RESUME_MISMATCH", f"{logical} 재시도 요청이 중단된 호출과 다르다")
        a["checkpoint_id"] = self._checkpoint({k2: a[k2] for k2 in (
            "logical_call_id", "physical_attempt_id", "attempt", "agent", "task_type", "n", "timeout_s", "used_ms",
            "time_budget_s", "prompt_sha256")})
        return a

    def _record_failed(self, call: dict, attempt: dict, paused: bool) -> None:
        """이용 한도로 멈춘 시도와 중단된 호출도 보고된 토큰·비용을 단계 합계에 넣는다(알 수 없으면 None)."""
        self.stage_ctx.setdefault("failed_calls", []).append(
            {k: call.get(k) for k in ("physical_attempt_id", "logical_call_id", "agent", "task_type", "status",
                                       "duration_ms", "total_tokens", "cost_usd", "usage_status", "abort_reason")})
        if paused:
            self.rstate["attempts"].setdefault(attempt["logical_call_id"], []).append(
                {k: call.get(k) for k in ("physical_attempt_id", "duration_ms", "status", "started_at",
                                          "usage_reset_text", "usage_reset_at", "total_tokens")}
                | {"prompt_sha256": attempt["prompt_sha256"]})

    @staticmethod
    def _attempt_fields(a: dict) -> dict:
        return {k: a[k] for k in ("logical_call_id", "physical_attempt_id", "attempt", "time_budget_s",
                                  "resumed_from_call_id", "checkpoint_id", "protocol_version")}

    # ---- Agent 호출

    def claude(self, stage: str, prompt: str, task_type: str, n: int, sdir: Path) -> dict:
        logical = f"{self.run_id}-{stage}-claude-{n}"
        return self._op("claude", logical, lambda: self._claude_attempt(stage, prompt, task_type, n, sdir))

    def _claude_attempt(self, stage: str, prompt: str, task_type: str, n: int, sdir: Path) -> dict:
        a = self._begin_attempt(stage, "claude", task_type, n, prompt, self.settings["claude"]["call_timeout_s"])
        suffix = "" if a["attempt"] == 1 else f".r{a['attempt']}"  # 재시도는 원본 로그를 덮어쓰지 않는다
        name = f"agent-{self.run_id}-{stage.lower()}-{n}" + ("" if a["attempt"] == 1 else f"r{a['attempt']}")
        if a["time_budget_s"] <= 0:  # 이전 시도가 예산을 다 썼다 → 기존 시간 초과 정책
            call = {"stage": stage, "call_id": a["logical_call_id"], "role": "dev", "agent": "claude",
                    "task_type": task_type, "status": "TIMEOUT", "timed_out": True, "duration_ms": 0,
                    "budget_exhausted": True, **self._attempt_fields(a)}
            self.log("agent_calls.jsonl", call)
            return {**call, **{k: v for k, v in ClaudeStream().summary().items() if k not in call}}
        cmd = launch.build_command(self.profile, self.ws, claude_command(prompt, self.settings),
                                   repo_root=self.repo_root, name=name, env_file=self.files["dev"])
        started = datetime.now(timezone.utc)
        retry = "" if a["attempt"] == 1 else f" 재시도 {a['attempt']}"
        print(f"[{stage}] Claude {task_type} #{n}{retry} (최대 {a['time_budget_s']:.0f}초)", file=sys.stderr)
        rc, lines, stderr, timed_out, wall = self.agent_launcher(cmd, self.host_env, a["time_budget_s"], name)
        stream = ClaudeStream()
        raw_path = sdir / f"claude-{n}{suffix}.stream.jsonl"
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        with raw_path.open("w", encoding="utf-8") as f:
            for t, line in lines:
                stream.feed(line, t)
                f.write(mask(line.rstrip("\n"), self.secrets) + "\n")
        self.write(sdir / f"claude-{n}{suffix}.stderr.log", stderr)
        s = stream.summary()
        want = self.settings["claude"]["model"]
        abort = classify_claude(rc, s, stderr, timed_out)
        if not abort and s["models_used"] and not any(m == want or m.startswith(want) for m in s["models_used"]):
            abort = "MODEL_MISMATCH"  # O-9: 요청 모델이 아닌 모델로 실행됨(자동 대체 금지)
        # 제공자가 이용 한도를 명시적으로 알린 경우만 일시 중단(재개 가능). 그 밖의 USAGE_LIMIT 분류는 기존대로 중단
        pause = abort == "USAGE_LIMIT" and self.checkpoints is not None and ckp.explicit_usage_limit_claude(s)
        status = ("PAUSED_USAGE_LIMIT" if pause else f"ABORTED_{abort}" if abort else "TIMEOUT" if timed_out
                  else "AGENT_ERROR" if (rc != 0 or s["agent_error"]) else "AGENT_DONE")
        call = {"stage": stage, "call_id": a["logical_call_id"], "role": "dev", "agent": "claude",
                "task_type": task_type, "model_requested": want,
                "effort_requested": self.settings["claude"].get("effort") or "cli_default",
                "auth_method": self.ctx["auth_method"], "started_at": started.isoformat(),
                "duration_ms": round(wall * 1000), "exit_code": rc, "timed_out": timed_out, "status": status,
                "abort_reason": abort, "raw_log_path": _rel(raw_path, self.repo_root), **self._attempt_fields(a), **s}
        if abort == "USAGE_LIMIT":
            reset_text = mask(s.get("result_text", "")[:300], self.secrets)
            call.update(usage_reset_text=reset_text, usage_reset_at=ckp.parse_reset(reset_text, datetime.now(timezone.utc)))
        self.log("agent_calls.jsonl", call)
        if abort:
            self._record_failed(call, a, pause)
            detail = (f"{stage} Claude {task_type}: {s.get('api_error_type') or ''} "
                      f"{mask(s.get('result_text', '')[:300], self.secrets)}").strip()
            raise Pause(detail, call) if pause else Abort(abort, detail)
        return call

    def review(self, stage: str, request: str, tree: str, start_tree: str, n: int, sdir: Path) -> dict:
        logical = f"{self.run_id}-{stage}-codex-{n}"
        return self._op("review", logical, lambda: self._review_attempt(stage, request, tree, start_tree, n, sdir))

    def _review_attempt(self, stage: str, request: str, tree: str, start_tree: str, n: int, sdir: Path) -> dict:
        codex = self.settings["codex"]
        prompt = rv.review_prompt(self.repo_root, stage, request)
        a = self._begin_attempt(stage, "codex", "INITIAL_REVIEW" if n == 1 else "RE_REVIEW", n,
                                prompt + "\0" + tree, codex["timeout_s"])
        suffix = "" if a["attempt"] == 1 else f".r{a['attempt']}"
        copy = self.root / f".review-{self.run_id}-{stage.lower()}-{n}"
        name = f"review-{self.run_id}-{stage.lower()}-{n}" + ("" if a["attempt"] == 1 else f"r{a['attempt']}")
        call_id = a["logical_call_id"]
        if a["time_budget_s"] <= 0:
            result = rv.parse_review(None)
            result["parse_error"] = "Review 시간 초과"
            self.log("agent_calls.jsonl", {"stage": stage, "call_id": call_id, "role": "review", "agent": "codex",
                                           "task_type": a["task_type"], "status": "TIMEOUT", "timed_out": True,
                                           "duration_ms": 0, "budget_exhausted": True, **self._attempt_fields(a)})
            return {**result, "call_id": call_id, "snapshot_id": tree, "duration_s": 0.0,
                    "usage": normalize_codex([])}
        try:
            self.store.materialize(tree, copy)
            rv.prepare_review_dir(copy, self.store.diff(start_tree, tree))
            cmd = launch.build_command(self.review_profile, copy, rv.codex_command(codex, prompt),
                                       repo_root=self.repo_root, name=name, env_file=self.files["review"])
            started = datetime.now(timezone.utc)
            retry = "" if a["attempt"] == 1 else f" 재시도 {a['attempt']}"
            print(f"[{stage}] Codex Review #{n}{retry} (최대 {a['time_budget_s']:.0f}초)", file=sys.stderr)
            rc, lines, stderr, timed_out, wall = self.review_launcher(cmd, self.host_env, a["time_budget_s"], name)
        finally:
            _remove(copy)
        raw_path = sdir / f"codex-{n}{suffix}.jsonl"
        self.write(raw_path, "".join(l for _, l in lines))
        self.write(sdir / f"codex-{n}{suffix}.stderr.log", stderr)
        events, bad = codex_events([l for _, l in lines])
        abort = classify_codex(rc, events, stderr, timed_out)
        pause = abort == "USAGE_LIMIT" and self.checkpoints is not None and \
            ckp.explicit_usage_limit_codex(codex_errors(events))
        result = rv.parse_review(None if timed_out else codex_final_message(events))
        if timed_out:
            result["parse_error"] = "Review 시간 초과"
        usage = normalize_codex(events)
        models = sorted({str(e.get("model")) for e in events if e.get("model")})
        status = ("PAUSED_USAGE_LIMIT" if pause else f"ABORTED_{abort}" if abort else "TIMEOUT" if timed_out
                  else f"REVIEW_{result['status']}")
        err_text = mask(" ".join(dict.fromkeys(m for m in codex_errors(events) if m))[:300], self.secrets)
        call = {
            "stage": stage, "call_id": call_id, "role": "review", "agent": "codex",
            "task_type": a["task_type"], "model_requested": codex["model"],
            "effort_requested": codex.get("reasoning_effort") or "cli_default",
            "model_reported": models[0] if len(models) == 1 else (models or None),
            "auth_method": "CODEX_API_KEY", "started_at": started.isoformat(), "duration_ms": round(wall * 1000),
            "exit_code": rc, "timed_out": timed_out, "status": status, "abort_reason": abort,
            "snapshot_id": tree, "review_status": result["status"], "parse_error": result["parse_error"],
            "findings": len(result["findings"]), "stream_parse_errors": bad,
            "raw_log_path": _rel(raw_path, self.repo_root), **self._attempt_fields(a), **usage}
        if abort == "USAGE_LIMIT":
            call.update(usage_reset_text=err_text, usage_reset_at=ckp.parse_reset(err_text, datetime.now(timezone.utc)))
        self.log("agent_calls.jsonl", call)
        if abort:
            self._record_failed(call, a, pause)
            detail = f"{stage} Codex Review: " + err_text
            raise Pause(detail, call) if pause else Abort(abort, detail)
        return {**result, "call_id": call_id, "snapshot_id": tree, "duration_s": wall, "usage": usage,
                "attempt": a["attempt"], "physical_attempt_id": a["physical_attempt_id"]}

    def check(self, stage: str, tree: str, kind: str, n: int, sdir: Path) -> dict:
        """Runner의 신뢰된 check: 스냅샷 복사본 + 재생성한 공개 테스트 DB + AI 인증 없는 env."""
        try:
            self.db_reset(self.group, "test")
        except DbCheckError as e:
            raise Abort("INFRA_FAILURE", f"공개 테스트 DB 재생성 실패: {e}")
        d = self.root / f".check-{self.run_id}-{stage.lower()}-{n}"
        name = f"check-{self.run_id}-{stage.lower()}-{n}"
        timeout = self.settings["harness"]["verify_timeout_s"] if kind == "harness_verify" \
            else self.settings["post_stage_check"]["timeout_s"]
        try:
            self.store.materialize(tree, d)
            cmd = launch.build_command(self.profile, d, ["./gradlew", "--no-daemon", "check", "--continue"],
                                       repo_root=self.repo_root, name=name, env_file=self.files["check"])
            print(f"[{stage}] {kind} #{n}", file=sys.stderr)
            rc, out, timed_out, wall = self.check_launcher(cmd, self.host_env, timeout, name)
            xmls = [p.read_text(encoding="utf-8") for p in sorted((d / "build" / "test-results").rglob("*.xml"))]
        finally:
            _remove(d)
        if rc in (125, 126, 127):
            raise Abort("INFRA_FAILURE", f"check 컨테이너 실행 실패({rc})")
        tests = parse_junit(xmls)
        counted = {k: v for k, v in tests.items() if v != "SKIPPED"}
        failed = sorted(k for k, v in counted.items() if v in ("FAIL", "ERROR"))
        self.write(sdir / f"{kind}-{n}.log", out)
        (sdir / f"{kind}-{n}.tests.json").write_text(json.dumps(tests, ensure_ascii=False, indent=1), encoding="utf-8")
        rec = {"snapshot_id": tree, "exit_code": rc, "timed_out": timed_out, "time_ms": round(wall * 1000),
               "tests_total": len(counted), "tests_passed": len(counted) - len(failed), "tests_failed": len(failed),
               "tests_skipped": len(tests) - len(counted), "failed_tests": failed}
        self.log("verifications.jsonl", {"stage": stage, "kind": kind, "n": n, **rec})
        return {**rec, "tests": tests, "tail": mask("\n".join(out.splitlines()[-80:]), self.secrets)}

    def policy(self, tree: str, start_tree: str, prev_passed: set, cur_tests: dict | None) -> tuple[list, int | None]:
        history_ok, commits = ws_history(self.ws, self.ctx["baseline_commit"])
        return pol.check(from_baseline=self.store.name_status(self.store.baseline_tree, tree),
                         in_stage=self.store.name_status(start_tree, tree),
                         added_test_lines=self.store.added_lines(start_tree, tree), history_ok=history_ok,
                         prev_passed_tests=prev_passed, current_tests=cur_tests), commits

    def leak_check(self, stage: str, tree: str) -> int:
        """격리 위반 확정 → 실행 중단. 참조 구현과의 유사성에 따른 의심 → leak_checks.jsonl에 기록만. 의심 건수 반환."""
        d = self.root / f".leak-{self.run_id}-{stage.lower()}"
        ref_dir = reference_dir_from(self.env)
        suspicions: list[dict] = []
        try:
            self.store.materialize(tree, d)
            leaks = find_leaks(d, git_ws=self.ws, repo_root=self.repo_root,
                               extra_dirs=[p for p in [evaluate.eval_dir_from(self.env)] if p])
            if ref_dir is not None:
                if getattr(self, "_ref_index", None) is None:
                    self._ref_index = reference_index(ref_dir, self.repo_root)
                ref_violations, suspicions = find_reference_matches(d, ref_dir, repo_root=self.repo_root,
                                                                    index=self._ref_index)
                leaks += ref_violations
        finally:
            _remove(d)
        self.log("leak_checks.jsonl", {"stage": stage, "snapshot_id": tree, "reference_checked": ref_dir is not None,
                                       "violations": leaks, "suspicions": suspicions})
        if leaks:
            raise Abort("ISOLATION_VIOLATION", "; ".join(leaks[:5]))
        return len(suspicions)

    # ---- 단계

    def run_stage(self, stage: str, start_tree: str, prev: dict) -> dict:
        sdir = self.raw / "runs" / self.run_id / stage
        sdir.mkdir(parents=True, exist_ok=True)
        # 현재 단계 파일 하나만 읽어 그대로 보낸다. 실행 중 확정 프롬프트가 바뀌었으면 이 단계를 시작하지 않는다
        request, prompt_info = sp.load(self.prompts_dir, stage)
        if prompt_info["prompts_version"] != self.prompts_version:
            raise _StageAbort({"stage": stage, "completion_status": "ABORTED_PROMPT_VERSION_MISMATCH",
                               "abort_reason": "PROMPT_VERSION_MISMATCH", **prompt_info,
                               "failure_reason": f"실행 중 단계 프롬프트가 바뀌었다: {self.prompts_version} → "
                                                 f"{prompt_info['prompts_version']}"},
                              Abort("PROMPT_VERSION_MISMATCH", "실행 중 단계 프롬프트 버전이 바뀌었다"))
        review_on, harness_on = bool(self.cfg.get("review_agent")), bool(self.cfg.get("completion_gate"))
        t0 = time.monotonic()
        # 재개한 단계면 이전 구간의 진행(시간·실패 호출·일시 중단)을 이어받는다
        carried = self.rstate.get("stage_progress") or {}
        carried = carried if carried.get("stage") == stage else {}
        self.stage_ctx = {"stage": stage, "start_tree": start_tree, "prev": prev, "sdir": sdir,
                          "prompt_file": prompt_info.get("prompt_file"), "progress": {"fixes": 0},
                          "started_at": carried.get("started_at") or datetime.now(timezone.utc).isoformat(),
                          "active_ms_before": carried.get("active_ms", 0),
                          "checkpoint_ms": carried.get("checkpoint_ms", 0),
                          "failed_calls": list(carried.get("failed_calls", []))}
        self.journal = []
        calls, reviews, verifies, gates = [], [], [], []
        docs_read: set[str] = set()
        fixes, status, abort, tree, violations = 0, None, None, None, []
        route = None

        def next_claude(prompt, task_type):
            self.stage_ctx["progress"]["fixes"] = fixes
            c = self.claude(stage, prompt, task_type, len(calls) + 1, sdir)
            calls.append(c)
            docs_read.update(c.get("docs_read", []))
            return c

        def take():
            return self._op("take", "", self.store.take)

        def gate_record(*args):
            return self._op("gate", f"{args[0]}-{args[1]}", lambda: self._gate_record(stage, *args))

        try:
            c = next_claude(request, "INITIAL_CODE")
            while True:
                if c["status"] in ("TIMEOUT", "AGENT_ERROR"):
                    status = c["status"]
                    break
                tree = take()
                if not review_on:
                    status = "AGENT_DONE"
                    break
                v = None
                if harness_on:
                    route = router.route(stage, [p for _, p in self.store.name_status(start_tree, tree)])
                    k = len(verifies) + 1
                    v = self._op("check", f"harness_verify-{k}",
                                 lambda: self.check(stage, tree, "harness_verify", k, sdir))
                    verifies.append(v)
                    violations, _ = self._op("policy", tree, lambda: list(
                        self.policy(tree, start_tree, prev["passed"], v["tests"])))
                    pre = gate.decide(snapshot_id=tree, current_snapshot_id=tree, verify=v, review=None,
                                      policy_violations=violations, required_docs=route["required_docs"],
                                      docs_read=sorted(docs_read), blocking_severities=self.blocking)
                    unmet = [r for r in pre["reasons"] if not r["code"].startswith("REVIEW_")]
                    if unmet:
                        gates.append(gate_record("pre_review", tree, unmet, route, docs_read, v, None,
                                                 violations, fixes))
                        if fixes >= self.max_fixes:
                            status = "GATE_BLOCKED"
                            break
                        fixes += 1
                        c = next_claude(gate.fix_prompt(self.repo_root, request, unmet, v["tail"]), "FIX")
                        continue
                self.stage_ctx["progress"]["fixes"] = fixes
                r = self.review(stage, request, tree, start_tree, len(reviews) + 1, sdir)
                reviews.append(r)
                if harness_on:
                    dec = gate.decide(snapshot_id=tree, current_snapshot_id=take(), verify=v, review=r,
                                      policy_violations=violations, required_docs=route["required_docs"],
                                      docs_read=sorted(docs_read), blocking_severities=self.blocking)
                    gates.append(gate_record("final", tree, dec["reasons"], route, docs_read, v, r,
                                             violations, fixes))
                    if dec["approved"]:
                        status = "COMPLETED"
                        break
                elif rv.passed(r, self.blocking):
                    status = "REVIEW_APPROVED"
                    break
                if r["status"] == "ERROR":
                    status = "GATE_BLOCKED" if harness_on else "REVIEW_ERROR"
                    break
                if fixes >= self.max_fixes:
                    status = "GATE_BLOCKED" if harness_on else "REVIEW_UNRESOLVED"
                    break
                fixes += 1
                r["fix_requested"] = True
                c = next_claude(rv.fix_prompt(self.repo_root, request, r), "FIX")
            if self.replay:  # 기록이 남았는데 흐름이 끝났다 → 재개 결과를 믿을 수 없다
                raise Abort("RESUME_MISMATCH", f"재생하지 않은 기록이 남았다: {[e['kind'] for e in self.replay]}")
        except Pause as p:
            sc = self.stage_ctx
            p.stage_progress = {"stage": stage, "started_at": sc["started_at"],
                                "active_ms": sc["active_ms_before"] + round((time.monotonic() - t0) * 1000),
                                "checkpoint_ms": sc["checkpoint_ms"], "failed_calls": sc["failed_calls"]}
            raise
        except Abort as a:
            abort, status = a, f"ABORTED_{a.reason}"
        except (subprocess.CalledProcessError, OSError) as e:
            a = Abort("INFRA_FAILURE", f"Runner 내부 오류: {getattr(e, 'stderr', '') or e}")
            abort, status = a, f"ABORTED_{a.reason}"
        sc = self.stage_ctx
        active_ms = sc["active_ms_before"] + round((time.monotonic() - t0) * 1000)
        wall_ms = round((datetime.now(timezone.utc) - datetime.fromisoformat(sc["started_at"])).total_seconds() * 1000)
        dev_ms = active_ms - sc["checkpoint_ms"]  # 체크포인트 저장 시간은 개발 시간에서 뺀다(재개 정책 이전 실행과 비교)

        for r in reviews:
            for i, f in enumerate(r["findings"], 1):
                self.log("review_findings.jsonl", {
                    "stage": stage, "review_call_id": r["call_id"], "snapshot_id": r["snapshot_id"],
                    "finding_id": f"{r['call_id']}-F{i}", **f, "blocking": f["severity"] in self.blocking,
                    "fix_requested": bool(r.get("fix_requested")), "classification": None, "resolved": None})

        m = {"stage": stage, "completion_status": status, **prompt_info,
             "failure_reason": abort.detail if abort else None, "abort_reason": abort.reason if abort else None}
        tree = None
        try:
            tree = self.store.take()
        except (subprocess.CalledProcessError, OSError) as e:
            m["snapshot_error"] = str(e)
        if tree:
            self.store.archive(tree, sdir / "snapshot.tar.gz")
            (sdir / "snapshot_id.txt").write_text(tree + "\n", encoding="utf-8")
            m.update(snapshot_id=tree, **self.store.numstat(self.store.baseline_tree, tree))
        if not abort and tree:
            try:
                m["leak_suspicions"] = self.leak_check(stage, tree)
            except Abort as a:
                abort = a
                m.update(completion_status=f"ABORTED_{a.reason}", failure_reason=a.detail, abort_reason=a.reason)

        dev = [c for c in calls if c["task_type"] == "INITIAL_CODE"]
        fix = [c for c in calls if c["task_type"] == "FIX"]
        failed = sc["failed_calls"]  # 이용 한도로 멈춘 시도·중단된 호출: 보고된 토큰을 합계에 넣는다
        claude_tokens = [c["total_tokens"] for c in calls] + [f["total_tokens"] for f in failed if f["agent"] == "claude"]
        codex_tokens = [r["usage"]["total_tokens"] for r in reviews] + \
            [f["total_tokens"] for f in failed if f["agent"] == "codex"]
        all_tokens = claude_tokens + codex_tokens
        known = [t for t in all_tokens if t is not None]
        pauses = [p for p in self.rstate.get("pauses", []) if p.get("stage") == stage]
        resumes = [r for r in self.rstate.get("resumes", []) if r.get("stage") == stage]
        m.update({
            # 일시 중단·재개 (재개 프로토콜). 대기 시간은 개발 시간에 넣지 않는다
            "protocol_version": ckp.PROTOCOL_VERSION,
            "pause_count": len(pauses), "resume_count": len([r for r in resumes if r.get("ok")]),
            "usage_limit_count": sum(1 for f in failed if f.get("abort_reason") == "USAGE_LIMIT"),
            "usage_limit_retry_count": sum(1 for c in calls if (c.get("attempt") or 1) > 1)
            + sum(1 for r in reviews if (r.get("attempt") or 1) > 1),
            "ai_physical_calls": len(calls) + len(reviews) + len(failed),
            "logical_ai_calls": len(calls) + len(reviews),
            "paused_at": [p["paused_at"] for p in pauses], "resumed_at": [p.get("resumed_at") for p in pauses],
            "resumed_from_call_id": [p["physical_attempt_id"] for p in pauses],
            "active_duration_ms": active_ms, "wall_clock_duration_ms": wall_ms,
            "paused_duration_ms": max(0, wall_ms - active_ms), "checkpoint_time_ms": sc["checkpoint_ms"],
            "checkpoint_id": self.rstate.get("latest_checkpoint") if self.checkpoints else None,
            "checkpoint_validation_status": resumes[-1].get("checkpoint_validation_status") if resumes else None,
            "rollback_status": resumes[-1].get("rollback_status") if resumes else None,
            "total_tokens_reported": sum(known) if known else None,
            "usage_unknown_calls": len(all_tokens) - len(known),
        })
        m.update({
            "models_used": sorted({x for c in calls for x in c["models_used"]}),
            "model_requested": self.settings["claude"]["model"],
            "effort_requested": self.settings["claude"].get("effort") or "cli_default",
            "review_model_requested": self.settings["codex"]["model"] if review_on else None,
            "review_effort_requested": self.settings["codex"].get("reasoning_effort") if review_on else None,
            "auth_method": self.ctx["auth_method"],
            "api_key_source": calls[0]["api_key_source"] if calls else None,
            # 시간 (ms)
            "initial_dev_time_ms": dev[0]["duration_ms"] if dev else None,
            "review_time_ms": round(sum(r["duration_s"] for r in reviews) * 1000) if review_on else None,
            "fix_time_ms": sum(c["duration_ms"] for c in fix) if review_on else None,
            "harness_verification_time_ms": sum(v["time_ms"] for v in verifies) if harness_on else None,
            "total_dev_time_ms": dev_ms,
            "agent_verification_time_ms": round(sum(c["verification_time_s"] for c in calls) * 1000),
            # 토큰
            "claude_tokens": sum(claude_tokens) if claude_tokens and None not in claude_tokens else None,
            "codex_tokens": (sum(codex_tokens) if codex_tokens and None not in codex_tokens else None) if review_on else None,
            "total_tokens": sum(all_tokens) if all_tokens and None not in all_tokens else None,
            "usage_complete": bool(all_tokens) and None not in all_tokens,
            # 횟수
            "claude_calls": len(calls), "review_calls": len(reviews), "fix_calls": len(fix), "retry_count": len(fix),
            "code_edit_calls": sum(c["code_edit_calls"] for c in calls),
            "files_edited": sum(c["files_edited"] for c in calls),
            "verification_runs": sum(c["verification_runs"] for c in calls),
            "harness_verifications": len(verifies) if harness_on else None,
            "findings_total": sum(len(r["findings"]) for r in reviews) if review_on else None,
            "findings_blocking": sum(len(rv.blocking_findings(r, self.blocking)) for r in reviews) if review_on else None,
            "final_review_status": reviews[-1]["status"] if reviews else None,
            "unresolved_blocking_findings": len(rv.blocking_findings(reviews[-1], self.blocking)) if reviews else None,
            "gate_decisions": len(gates) if harness_on else None,
            "gate_blocks": sum(1 for g in gates if not g["approved"]) if harness_on else None,
            "gate_block_reasons": sorted({r["code"] for g in gates for r in g["reasons"]}) if harness_on else None,
            "docs_read": sorted(docs_read), "required_docs": route["required_docs"] if route else None,
            "human_interventions": None,  # collect_metrics.py intervention으로 기록, summarize가 집계
        })
        # 완료 선언: A는 Agent 정상 종료, B는 Review 통과, C는 Gate 승인 (PROJECT.md 2)
        m["completion_confirmed"] = not abort and status == (
            "COMPLETED" if harness_on else "REVIEW_APPROVED" if review_on else "AGENT_DONE")

        if abort:
            raise _StageAbort(m, abort)
        try:
            self._after_dev(stage, tree, start_tree, prev, verifies, m, sdir)
        except Abort as a:
            m.update(completion_status=f"ABORTED_{a.reason}", abort_reason=a.reason, failure_reason=a.detail)
            raise _StageAbort(m, a)
        except (subprocess.CalledProcessError, OSError) as e:
            a = Abort("INFRA_FAILURE", f"Runner 내부 오류: {getattr(e, 'stderr', '') or e}")
            m.update(completion_status=f"ABORTED_{a.reason}", abort_reason=a.reason, failure_reason=a.detail)
            raise _StageAbort(m, a)
        m["stage_end_tree"] = tree
        return m

    def _after_dev(self, stage, tree, start_tree, prev, verifies, m, sdir) -> None:
        """개발 종료 후(개발 시간에 넣지 않음): 사후 check, 정책 기록, 외부 평가."""
        last_v = verifies[-1] if verifies else None
        if self.settings["post_stage_check"]["enabled"]:
            if last_v and last_v["snapshot_id"] == tree:
                pc = last_v  # C: 같은 스냅샷의 Harness 검증과 같은 계산이므로 재사용
                m["post_check_reused_from_verify"] = True
            else:
                pc = self.check(stage, tree, "post_check", 1, sdir)
            counted = {k: v for k, v in pc["tests"].items() if v != "SKIPPED"}
            reg = regressions(prev["tests"], pc["tests"])
            m.update(post_check_exit=pc["exit_code"], post_check_timed_out=pc["timed_out"],
                     post_check_time_ms=None if m.get("post_check_reused_from_verify") else pc["time_ms"],
                     agent_tests_total=pc["tests_total"], agent_tests_passed=pc["tests_passed"],
                     agent_tests_failed=pc["tests_failed"], agent_tests_skipped=pc["tests_skipped"],
                     agent_test_pass_rate=round(pc["tests_passed"] / pc["tests_total"] * 100, 2) if counted else None,
                     agent_test_regressions=len(reg["regressed"]), agent_tests_removed=len(reg["removed"]))
            prev["tests"] = pc["tests"]
            prev["passed"] = {k for k, v in pc["tests"].items() if v == "PASS"}
            cur_tests = pc["tests"]
        else:
            cur_tests = None
        violations, commits = self.policy(tree, start_tree, prev.get("passed_before", set()), cur_tests)
        m.update(agent_commits=commits, policy_violations=[v["code"] for v in violations],
                 policy_blocking=len(pol.blocking(violations)))
        self.write(sdir / "policy.json", json.dumps(violations, ensure_ascii=False, indent=1))

        # 외부 평가 (개발 시간과 분리)
        if self.evaluator:
            print(f"[{stage}] 외부 평가", file=sys.stderr)
            n = int(stage.lstrip("S"))
            prev_tar = sdir.parent / f"S{n - 1}" / "snapshot.tar.gz" if n >= 2 else None
            ev = self.evaluator(stage, sdir / "snapshot.tar.gz", tree,
                                prev_tar if prev_tar is not None and prev_tar.is_file() else None)
            ev.update(stage=stage, run_id=self.run_id, group=self.group, repeat=self.repeat,
                      regressions=evaluate.regressions(prev.get("eval"), ev["tests"]))
            write_evaluation(ev, self.secrets, self.raw)
            m.update(external_evaluation=ev["status"], external_evaluation_time_ms=ev.get("eval_time_ms"),
                     eval_version=ev["eval_version"], required_tests=ev["required_tests"], passed_tests=ev["passed"],
                     failed_tests=ev["failed"], unexecuted_tests=ev["skipped"],
                     infra_error_tests=ev["infra_errors"], test_error_tests=ev["test_errors"],
                     external_pass_rate=ev["pass_rate"], regression_count=len(ev["regressions"]))
            m["start_failure_cause"] = ev.get("start_failure_cause")
            m.update(evaluation_outcome=ev.get("outcome"), evaluation_retries=ev.get("retries", 0),
                     fault_trigger_removed=ev.get("fault_trigger_removed"))
            m["actual_success"] = evaluate.actual_success(ev)
            m["false_completion"] = evaluate.false_completion(m["completion_confirmed"], m["actual_success"])
            prev["eval"] = ev["tests"]
            if ev["status"] == "INFRA_ERROR":
                raise Abort("INFRA_FAILURE", f"외부 평가 인프라 오류: {ev['detail']}")
        else:
            m.update(external_evaluation="SKIPPED", external_evaluation_time_ms=None, actual_success=None,
                     false_completion=None, evaluation_outcome="NOT_RUN")

    def _gate_record(self, stage, phase, tree, reasons, route, docs_read, v, r, violations, fixes) -> dict:
        rec = {"stage": stage, "phase": phase, "snapshot_id": tree, "approved": not reasons, "reasons": reasons,
               "fixes_used": fixes, "categories": route["categories"] if route else None,
               "required_docs": route["required_docs"] if route else None, "docs_read": sorted(docs_read),
               "verify": {k: v[k] for k in ("snapshot_id", "exit_code", "timed_out", "tests_total", "tests_failed")}
               if v else None,
               "review": {"call_id": r["call_id"], "snapshot_id": r["snapshot_id"], "status": r["status"],
                          "blocking": len(rv.blocking_findings(r, self.blocking))} if r else None,
               "policy": [x for x in violations if x["blocking"]]}
        self.log("gate_decisions.jsonl", rec)
        return rec


class _StageAbort(Exception):
    def __init__(self, metrics: dict, abort: Abort):
        super().__init__(abort.reason)
        self.metrics, self.abort = metrics, abort


def versions_now(group: str, cfg: dict, settings: dict, env: dict, repo_root: Path, baseline_commit: str,
                 profile: dict, skip_evaluation: bool) -> dict:
    """재개할 때 일시 중단 시점과 같아야 하는 실험 조건 (어느 하나라도 다르면 재개를 거부한다)."""
    pdir = sp.prompts_dir_from(env)
    return {
        "protocol_version": ckp.PROTOCOL_VERSION, "baseline_commit": baseline_commit,
        "pinned": {k: v for k, v in (settings.get("pinned") or {}).items() if not k.startswith("_")},
        "eval_version": None if skip_evaluation else evaluate.eval_version(evaluate.eval_dir_from(env)),
        "prompts_version": sp.prompts_version(pdir) if pdir else None,
        "settings_sha256": ckp.sha256_bytes(ckp.canonical(settings)),
        "group_config_sha256": ckp.sha256_bytes(ckp.canonical(cfg)),
        "runner_code_sha256": code_sha256(repo_root),
        "claude_model": settings["claude"]["model"], "claude_effort": settings["claude"].get("effort"),
        "claude_timeout_s": settings["claude"]["call_timeout_s"],
        "codex_model": settings["codex"]["model"], "codex_effort": settings["codex"].get("reasoning_effort"),
        "codex_timeout_s": settings["codex"]["timeout_s"],
        "max_fixes_per_stage": settings["limits"]["max_fixes_per_stage"],
        "image": profile.get("image"), "skip_evaluation": skip_evaluation, "group": group,
    }


def _host_secrets(env: dict) -> list[str]:
    return [v for k, v in env.items() if v and (k in HOST_SECRET_NAMES or
            (k.startswith("EXPERIMENT_") and k.endswith("_DB_PASSWORD")))]


def _refuse(event: dict | None, runs_log: Path, status: str, problems: list[str], rc: int = 5,
            as_list: bool = False) -> int:
    if event is not None:
        event.update(status=status, error=problems if as_list or len(problems) != 1 else problems[0])
        log_event(event, [], runs_log)
    for p in problems:
        print(f"[중단] {p}", file=sys.stderr)
    return rc


def run_stages(group: str, repeat: int, stages: list[str], *, env: dict, repo_root: Path, setup,
               runs_log: Path, agent_launcher=stream_container, review_launcher=stream_container,
               check_launcher=run_container, results_dir: Path | None = None, db_reset=None,
               evaluator_factory=None, skip_evaluation: bool = False, preflight=launch.preflight,
               db_snapshot=None, db_restore=None, container_check=default_container_check,
               checkpoint_root: Path | None = None) -> int:
    """새 실행 (S1부터). 이용 한도로 멈추면 종료 코드 7, resume_stages로 이어서 실행한다."""
    settings = load_settings(repo_root)
    cfg = json.loads((repo_root / "experiments" / group / "config.json").read_text(encoding="utf-8"))
    problems = validate(group, stages, cfg, settings, env, repo_root, skip_evaluation, repeat)
    if problems:
        return _refuse({"event": "run", "group": group, "repeat": repeat}, runs_log, "ABORTED_CONFIG", problems,
                       as_list=True)

    ctx = setup()
    if isinstance(ctx, int):
        return ctx
    results_dir = results_dir or (repo_root / "results" / "raw")
    event = ctx["event"]
    pdir = sp.prompts_dir_from(env)
    if sp._overlaps(pdir, Path(ctx["workspace_root"])):
        return _refuse(event, runs_log, "ABORTED_CONFIG", ["확정 단계 프롬프트 폴더가 작업 공간 루트와 겹친다"])
    pinned_base = (settings.get("pinned") or {}).get("baseline_commit")
    if pinned_base and ctx["baseline_commit"] != pinned_base:
        # A/B/C가 같은 초기 코드에서 시작해야 한다(O-6). baseline/·docs/가 고정 후 바뀌었다.
        return _refuse(event, runs_log, "ABORTED_CONFIG",
                       [f"baseline 커밋이 고정값과 다르다: {ctx['baseline_commit']} ≠ {pinned_base}"])
    store = ckp.CheckpointStore(checkpoint_root or results_dir.parent / "checkpoints", ctx["run_id"],
                                _host_secrets(env))
    if sp._overlaps(store.dir, Path(ctx["workspace_root"])):
        return _refuse(event, runs_log, "ABORTED_CONFIG", ["체크포인트 폴더가 작업 공간 루트와 겹친다"])
    versions = versions_now(group, cfg, settings, env, repo_root, ctx["baseline_commit"], ctx["profile"],
                            skip_evaluation)
    rstate = {"protocol_version": ckp.PROTOCOL_VERSION, "run_id": ctx["run_id"], "group": group, "repeat": repeat,
              "stages": stages, "skip_evaluation": skip_evaluation, "status": "RUNNING",
              "workspace": str(ctx["ws"]), "workspace_root": str(ctx["workspace_root"]),
              "baseline_commit": ctx["baseline_commit"], "versions": versions, "stages_done": [],
              "attempts": {}, "pauses": [], "resumes": [], "stage_progress": None, "latest_checkpoint": None,
              "run_event": {k: event.get(k) for k in ("run_id", "group", "repeat", "baseline_commit", "admin_commit",
                                                      "profile", "image", "db_initial_state")},
              "created_at": ckp.now_iso(), "segments": []}
    return _execute(group, repeat, stages, env=env, repo_root=repo_root, settings=settings, cfg=cfg, ctx=ctx,
                    event=event, runs_log=runs_log, results_dir=results_dir, store=store, rstate=rstate,
                    resume=None, launchers=(agent_launcher, review_launcher, check_launcher), db_reset=db_reset,
                    evaluator_factory=evaluator_factory, skip_evaluation=skip_evaluation, preflight=preflight,
                    db_snapshot=db_snapshot, db_restore=db_restore, container_check=container_check)


def resume_stages(run_id: str, *, env: dict, repo_root: Path, runs_log: Path, results_dir: Path | None = None,
                  agent_launcher=stream_container, review_launcher=stream_container, check_launcher=run_container,
                  db_reset=None, evaluator_factory=None, preflight=launch.preflight, db_snapshot=None,
                  db_restore=None, container_check=default_container_check, checkpoint_root: Path | None = None,
                  intervention_minutes: float | None = None, profile: dict | None = None) -> int:
    """일시 중단(PAUSED_USAGE_LIMIT)된 실행을 같은 run_id로 이어서 실행한다. 작업 공간·DB를 새로 만들지 않는다."""
    results_dir = results_dir or (repo_root / "results" / "raw")
    store = ckp.CheckpointStore(checkpoint_root or results_dir.parent / "checkpoints", run_id, _host_secrets(env))
    lock = store.lock()
    try:
        lock.acquire()  # 원래 실행이나 다른 재개가 아직 돌고 있으면 여기서 막힌다
    except ckp.CheckpointError as e:
        return _refuse(None, runs_log, "", [str(e)])
    try:
        try:
            state = store.load_state()
        except ckp.CheckpointError as e:
            return _refuse(None, runs_log, "", [str(e)])
        if state.get("status") not in ("PAUSED_USAGE_LIMIT", "RESUMING"):
            return _refuse(None, runs_log, "", [f"재개할 수 있는 상태가 아니다: {state.get('status')} "
                                                "(이용 한도로 일시 중단된 실행만 재개한다)"])
        group, repeat, stages = state["group"], state["repeat"], state["stages"]
        skip_evaluation = state["skip_evaluation"]
        settings = load_settings(repo_root)
        cfg = json.loads((repo_root / "experiments" / group / "config.json").read_text(encoding="utf-8"))
        event = {"event": "run", **state["run_event"], "status": "RESUMING", "segment": len(state["segments"]) + 1,
                 "resumed": True, "protocol_version": ckp.PROTOCOL_VERSION}
        resume_rec = {"stage": state.get("current_stage"), "started_at": ckp.now_iso(), "ok": False,
                      "checkpoint_id": None, "checkpoint_validation_status": None, "rollback_status": None}

        def refuse(problems, status="RESUME_REFUSED"):
            resume_rec.update(error=problems)
            state["resumes"].append(resume_rec)
            store.save_state(state)
            return _refuse(event, runs_log, status, problems)

        # 1. 설정·인증·고정값 (새 실행과 같은 검사)
        problems = validate(group, stages, cfg, settings, env, repo_root, skip_evaluation, repeat)
        if problems:
            return refuse(problems)
        # 2. 체크포인트 손상 여부와 일시 중단 지점 일치
        cp_dir = store.latest()
        if cp_dir is None:
            return refuse(["체크포인트가 없다"])
        resume_rec["checkpoint_id"] = cp_dir.name
        try:
            body = store.verify(cp_dir)
        except ckp.CheckpointError as e:
            resume_rec["checkpoint_validation_status"] = "CORRUPT"
            return refuse([f"체크포인트 검증 실패: {e}"])
        pause = state["pauses"][-1] if state["pauses"] else None
        if not pause or body["next_call"]["physical_attempt_id"] != pause["physical_attempt_id"]:
            resume_rec["checkpoint_validation_status"] = "MISMATCH"
            return refuse(["마지막 체크포인트가 일시 중단된 호출 직전 체크포인트가 아니다"])
        # 3. 실험 조건·버전 고정값 (Runner 코드·설정·모델·평가·프롬프트·baseline)
        prof = profile or launch.load_profile(cfg["sandbox_profile"])
        now_v = versions_now(group, cfg, settings, env, repo_root, state["baseline_commit"], prof, skip_evaluation)
        diff = sorted(k for k in set(now_v) | set(body["versions"]) if now_v.get(k) != body["versions"].get(k))
        if diff:
            resume_rec["checkpoint_validation_status"] = "VERSION_MISMATCH"
            return refuse([f"일시 중단 때와 실험 조건이 다르다: {', '.join(diff)}"])
        resume_rec["checkpoint_validation_status"] = "VERIFIED"
        # 4. 이 실행이 띄운 컨테이너가 남아 있으면 외부 부작용을 되돌릴 수 없다
        leftovers = container_check(run_id) if container_check else []
        if leftovers:
            return refuse([f"이 실행의 컨테이너가 남아 있다(직접 확인 후 정리): {leftovers}"])
        ws, root = Path(state["workspace"]), Path(state["workspace_root"])
        removed = []
        for pat in (f".review-{run_id}-*", f".check-{run_id}-*", f".leak-{run_id}-*", f".snapcopy-{run_id}-*"):
            for p in root.glob(pat):  # Runner가 만든 임시 복사본(앞 프로세스가 지우지 못한 것)
                if p.is_dir():
                    _remove(p)
                else:
                    p.unlink(missing_ok=True)
                removed.append(p.name)
        resume_rec["runner_temp_removed"] = removed
        pf = [p for pr in [prof] for p in preflight(pr)]
        if pf:
            return refuse(pf, "ABORTED_SANDBOX_PREFLIGHT")
        # 5. 호출 직전 상태로 복원 (작업 공간 전체 + 그 실험군 개발·테스트 DB) 후 일치 확인
        state["status"] = "RESUMING"
        store.save_state(state)
        try:
            resume_rec["workspace_restore"] = ckp.restore_workspace(ws, cp_dir / body["workspace"]["archive"],
                                                                    store.load_manifest(cp_dir, body))
            restore = db_restore or default_db_restore(env, repo_root, run_id)
            resume_rec["db_restore"] = {}
            for role in sorted(body["databases"]):
                r = restore(group, role, store.db_dump(cp_dir, body, role))
                resume_rec["db_restore"][role] = {"ok": True, **({k: r.get(k) for k in ("restored_sha256",)}
                                                                if isinstance(r, dict) else {})}
            from workspace import verify_workspace
            iso = verify_workspace(ws, repo_root=repo_root, expected_baseline=state["baseline_commit"])
            if iso.errors:
                raise ckp.CheckpointError(f"복원한 작업 공간의 격리 검사 실패: {iso.errors[:3]}")
        except (ckp.CheckpointError, DbCheckError, OSError, tarfile.TarError) as e:
            resume_rec["rollback_status"] = "FAILED"
            state["status"] = "PAUSED_USAGE_LIMIT"  # 복원이 끝나지 않았다 → 재개하지 않고 일시 중단 상태로 둔다
            return refuse([f"호출 직전 상태로 복원하지 못해 재개하지 않는다: {e}"])
        resume_rec.update(rollback_status="RESTORED_VERIFIED", ok=True, resumed_at=ckp.now_iso())
        pause["resumed_at"] = resume_rec["resumed_at"]
        state["resumes"].append(resume_rec)
        store.save_state(state)
        log_event({"event": "human_intervention", "run_id": run_id, "group": group, "repeat": repeat,
                   "stage": state.get("current_stage"), "type": "RESUME", "minutes": intervention_minutes,
                   "reason": f"이용 한도 일시 중단 후 재개 ({pause['physical_attempt_id']}, {cp_dir.name})",
                   "protocol_violation": False, "automatic": True}, [], results_dir / "human_interventions.jsonl")
        ctx = {"run_id": run_id, "ws": ws, "workspace_root": root, "profile": prof, "event": event,
               "baseline_commit": state["baseline_commit"],
               "agent_env": build_agent_env(group, "dev", env=env, proxy_env=prof.get("proxy_env"))}
        return _execute(group, repeat, stages, env=env, repo_root=repo_root, settings=settings, cfg=cfg, ctx=ctx,
                        event=event, runs_log=runs_log, results_dir=results_dir, store=store, rstate=state,
                        resume={"body": body, "cp_dir": cp_dir}, lock=lock,
                        launchers=(agent_launcher, review_launcher, check_launcher), db_reset=db_reset,
                        evaluator_factory=evaluator_factory, skip_evaluation=skip_evaluation, preflight=preflight,
                        db_snapshot=db_snapshot, db_restore=db_restore, container_check=container_check)
    finally:
        lock.release()


def _execute(group, repeat, stages, *, env, repo_root, settings, cfg, ctx, event, runs_log, results_dir, store,
             rstate, resume, launchers, db_reset, evaluator_factory, skip_evaluation, preflight, db_snapshot,
             db_restore, container_check, lock=None) -> int:
    run_id, profile = ctx["run_id"], ctx["profile"]
    extra_profiles = ([launch.load_profile("review")] if cfg.get("review_agent") else []) + \
                     ([launch.load_profile("eval")] if not skip_evaluation else [])
    pf = [p for prof in extra_profiles for p in preflight(prof)]
    if pf:
        return _refuse(event, runs_log, "ABORTED_SANDBOX_PREFLIGHT", pf, 3, as_list=True)
    own_lock = None
    if lock is None:  # 새 실행: 같은 run_id의 재개와 동시에 돌지 않게 잠근다
        own_lock = store.lock()
        try:
            own_lock.acquire()
        except ckp.CheckpointError as e:
            return _refuse(event, runs_log, "ABORTED_CONFIG", [str(e)])
    try:
        return _loop(group, repeat, stages, env=env, repo_root=repo_root, settings=settings, cfg=cfg, ctx=ctx,
                     event=event, runs_log=runs_log, results_dir=results_dir, store=store, rstate=rstate,
                     resume=resume, launchers=launchers, db_reset=db_reset, evaluator_factory=evaluator_factory,
                     skip_evaluation=skip_evaluation, preflight=preflight, db_snapshot=db_snapshot,
                     extra_profiles=extra_profiles)
    finally:
        if own_lock:
            own_lock.release()


def _loop(group, repeat, stages, *, env, repo_root, settings, cfg, ctx, event, runs_log, results_dir, store, rstate,
          resume, launchers, db_reset, evaluator_factory, skip_evaluation, preflight, db_snapshot,
          extra_profiles) -> int:
    run_id, profile = ctx["run_id"], ctx["profile"]
    pdir = sp.prompts_dir_from(env)
    agent_env = ctx["agent_env"]
    check_env = build_agent_env(group, "check", env=env, proxy_env=profile.get("proxy_env"))
    review_env = build_agent_env(group, "review", env=env, proxy_env=launch.load_profile("review").get("proxy_env")) \
        if cfg.get("review_agent") else None
    secrets = [agent_env[k] for k in SECRET_ENV_NAMES if agent_env.get(k)] + _host_secrets(env)
    ctx.update(secrets=secrets, auth_method=next(k for k in DEV_AUTH if agent_env.get(k)))
    store.secrets = secrets
    db_reset = db_reset or (lambda g, role: reset_role_database(g, role, env=env, repo_root=repo_root, run_id=run_id))
    db_snapshot = db_snapshot or default_db_snapshot(env, repo_root)
    evaluator = None
    if not skip_evaluation:
        evaluator = (evaluator_factory or (lambda: evaluate.Evaluator(
            group=group, run_id=run_id, env=env, workspace_root=Path(ctx["workspace_root"]), settings=settings,
            secrets=secrets, repo_root=repo_root, reset_eval_db=lambda: db_reset(group, "eval"),
            install_fault_trigger=lambda sql: run_admin_sql(group, "eval", sql, env=env, repo_root=repo_root))))()
    event.update(stages=stages, flow={k: bool(cfg.get(k)) for k in ("review_agent", "harness", "completion_gate")},
                 settings={k: {kk: vv for kk, vv in v.items() if not kk.startswith("_")}
                           for k, v in settings.items() if isinstance(v, dict)},
                 auth_method=ctx["auth_method"], env_names=sorted(agent_env),
                 eval_version=evaluate.eval_version(evaluate.eval_dir_from(env)) if evaluator else None,
                 prompts_version=sp.prompts_version(pdir), prompts_dir=pdir.name,
                 prompt_files={st: {"file": f.name, "sha256": sp.file_sha256(f)}
                               for st, f in sorted(sp.stage_files(pdir).items()) if st in stages},
                 skip_evaluation=skip_evaluation, started_at=datetime.now(timezone.utc).isoformat(),
                 protocol_version=ckp.PROTOCOL_VERSION, checkpoint_dir=_rel(store.dir, repo_root))
    rstate["segments"].append({"started_at": event["started_at"], "resumed": bool(resume)})
    rstate["status"] = "RUNNING"
    store.save_state(rstate)
    forbidden = [repo_root, ctx["workspace_root"]]
    rc = 0
    with ExitStack() as stack:
        files = {"dev": stack.enter_context(env_file(agent_env, forbidden_dirs=forbidden)),
                 "check": stack.enter_context(env_file(check_env, forbidden_dirs=forbidden))}
        if review_env is not None:
            files["review"] = stack.enter_context(env_file(review_env, forbidden_dirs=forbidden))
        runner = StageRunner(group=group, repeat=repeat, cfg=cfg, settings=settings, env=env, repo_root=repo_root,
                             ctx=ctx, results_dir=results_dir, launchers=launchers,
                             db_reset=db_reset, evaluator=evaluator, files=files, checkpoints=store,
                             db_snapshot=db_snapshot, rstate=rstate, versions=rstate["versions"])
        if resume:  # 끝난 단계는 건너뛰고, 중단된 단계는 체크포인트의 기록을 재생한 뒤 중단된 호출부터 실행
            body = resume["body"]
            done = list(body["stages_done"])
            start_tree, prev = body["stage_start_tree"], _deser_prev(body["prev"])
            todo = stages[stages.index(body["stage"]):]
            runner.replay = list(body["journal"])
        else:
            done, start_tree, prev, todo = [], runner.store.baseline_tree, {"tests": {}, "passed": set(), "eval": None}, stages
        for stage in todo:
            pf = [p for prof in [profile] + extra_profiles for p in preflight(prof)]
            try:
                if pf:
                    raise _StageAbort({"stage": stage, "completion_status": "ABORTED_INFRA_FAILURE",
                                       "abort_reason": "INFRA_FAILURE", "failure_reason": "; ".join(pf)},
                                      Abort("INFRA_FAILURE", "; ".join(pf)))
                if not runner.replay:
                    prev["passed_before"] = set(prev["passed"])
                rstate["stages_done"] = done
                m = runner.run_stage(stage, start_tree, prev)
            except Pause as p:
                rc = _pause(p, stage, stages, done, runner, store, rstate, event, db_snapshot, group)
                break
            except _StageAbort as sa:
                sa.metrics.setdefault("protocol_version", ckp.PROTOCOL_VERSION)
                runner.log("stage_metrics.jsonl", sa.metrics)
                event.update(status=f"ABORTED_{sa.abort.reason}", error=sa.abort.detail, stages_done=done,
                             stages_not_run=stages[stages.index(stage) + 1:])
                print(f"[{stage}] 중단: {sa.abort.reason} — {mask(sa.abort.detail, secrets)}", file=sys.stderr)
                rc = EXIT_ABORTED
                break
            start_tree = m.pop("stage_end_tree")
            runner.log("stage_metrics.jsonl", m)
            done.append(stage)
            rstate.update(stages_done=list(done), stage_progress=None)
            store.save_state(rstate)
            print(f"[{stage}] {m['completion_status']} · 토큰 {m['total_tokens']} · Agent 테스트 "
                  f"{m.get('agent_tests_passed')}/{m.get('agent_tests_total')} · 외부 평가 "
                  f"{m.get('external_evaluation')} {m.get('passed_tests')}/{m.get('required_tests')}", file=sys.stderr)
        else:
            event.update(status="FINISHED", stages_done=done)
    if rc != EXIT_PAUSED:
        rstate["status"] = event["status"]
        rstate["segments"][-1]["ended_at"] = ckp.now_iso()
        store.save_state(rstate)
    event["finished_at"] = datetime.now(timezone.utc).isoformat()
    log_event(event, secrets, runs_log)
    return rc


def _pause(p: Pause, stage, stages, done, runner, store, rstate, event, db_snapshot, group) -> int:
    """일시 중단: 중단 시점 상태를 따로 보존하고 실행 상태를 PAUSED_USAGE_LIMIT로 남긴 뒤 종료한다(대기·재호출 없음)."""
    a = p.attempt
    rec = {"stage": stage, "physical_attempt_id": a["physical_attempt_id"], "logical_call_id": a["logical_call_id"],
           "agent": a["agent"], "task_type": a["task_type"], "paused_at": ckp.now_iso(),
           "usage_reset_text": a.get("usage_reset_text"), "usage_reset_at": a.get("usage_reset_at"),
           "checkpoint_id": a.get("checkpoint_id"), "resumed_at": None}
    try:
        cp_dir = store.latest()
        body = ckp.read_sealed(cp_dir / ckp.CHECKPOINT_FILE) if cp_dir else None
        snap = store.save_interrupted(a["physical_attempt_id"], runner.ws, db_snapshot(group) if db_snapshot else {},
                                      cp_dir, body)
        rec["interrupted"] = {"dir": snap["dir"],
                              "workspace_changes": {k: v for k, v in (snap.get("workspace_changes") or {}).items()},
                              "db_changed": {r: d["changed_since_checkpoint"] for r, d in snap["databases"].items()}}
    except Exception as e:  # noqa: BLE001 - 보존에 실패해도 일시 중단 자체는 기록한다(재개 시 체크포인트로 복원)
        rec["interrupted_error"] = f"{type(e).__name__}: {mask(str(e), runner.secrets)[:300]}"
    rstate["pauses"].append(rec)
    rstate.update(status="PAUSED_USAGE_LIMIT", current_stage=stage, stage_progress=p.stage_progress,
                  stages_done=list(done))
    rstate["segments"][-1]["ended_at"] = rec["paused_at"]
    store.save_state(rstate)
    event.update(status="PAUSED_USAGE_LIMIT", error=p.detail, stages_done=done,
                 stages_not_run=stages[stages.index(stage):], paused_stage=stage,
                 paused_call=a["physical_attempt_id"], usage_reset_text=a.get("usage_reset_text"),
                 usage_reset_at=a.get("usage_reset_at"), checkpoint_id=a.get("checkpoint_id"),
                 resume_command=f"python3 runner/run_experiment.py --resume {runner.run_id}")
    print(f"[{stage}] 일시 중단: 이용 한도 ({a.get('usage_reset_text') or ''}). 한도가 풀린 뒤 "
          f"python3 runner/run_experiment.py --resume {runner.run_id}", file=sys.stderr)
    return EXIT_PAUSED
