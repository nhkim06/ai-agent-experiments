"""측정 시스템 테스트: 토큰 정규화, 스트림 집계, 마스킹, 단계 실행 기록. 실행: python3 -m unittest discover -s runner/tests"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "runner"))
sys.path.insert(0, str(REPO / "sandbox"))

import agent_env  # noqa: E402
import evaluate  # noqa: E402
import launch  # noqa: E402
import metrics  # noqa: E402
import stage_prompts as sp  # noqa: E402
import stages  # noqa: E402

# 실제 CLI 출력에서 가져온 형태 (logs/metrics.jsonl, usage.jsonl의 프로토타입 실행 기록)
CLAUDE_RESULT = {
    "type": "result", "subtype": "success", "is_error": False, "num_turns": 3, "session_id": "s-1",
    "total_cost_usd": 0.139579,
    "usage": {"input_tokens": 2, "cache_read_input_tokens": 15235, "cache_creation_input_tokens": 17038,
              "output_tokens": 11, "output_tokens_details": {"thinking_tokens": 0}},
    "modelUsage": {"claude-opus-5-5": {"inputTokens": 2, "outputTokens": 11, "cacheReadInputTokens": 15235,
                                       "cacheCreationInputTokens": 17038, "thinkingTokens": 0, "costUSD": 0.139579}},
}
CODEX_EVENTS = [
    {"type": "thread.started", "thread_id": "t-1"},
    {"type": "turn.completed", "usage": {"input_tokens": 21889, "cached_input_tokens": 7424,
                                         "cache_write_input_tokens": 0, "output_tokens": 257,
                                         "reasoning_output_tokens": 66}},
]


class NormalizeTest(unittest.TestCase):
    def test_claude_model_usage(self):
        u = metrics.normalize_claude(CLAUDE_RESULT)
        self.assertEqual(u["input_tokens_total"], 2 + 15235 + 17038)  # 일반 + 캐시 읽기 + 캐시 생성
        self.assertEqual(u["uncached_input_tokens"], 2 + 17038)
        self.assertEqual((u["cache_read_tokens"], u["cache_write_tokens"]), (15235, 17038))
        self.assertEqual(u["output_tokens_total"], 11)
        self.assertEqual(u["reasoning_tokens"], 0)
        self.assertEqual(u["total_tokens"], 2 + 15235 + 17038 + 11)  # 추론 토큰은 다시 더하지 않는다
        self.assertEqual(u["models_used"], ["claude-opus-5-5"])
        self.assertEqual((u["cost_usd"], u["cost_type"]), (0.139579, "cli_reported_estimate"))
        self.assertEqual(u["usage_status"], "reported")

    def test_claude_sums_all_models_and_falls_back_to_usage(self):
        two = {**CLAUDE_RESULT, "modelUsage": {
            "claude-opus-5-5": {"inputTokens": 10, "outputTokens": 5, "cacheReadInputTokens": 0,
                                "cacheCreationInputTokens": 0},
            "claude-haiku-5-5": {"inputTokens": 3, "outputTokens": 2, "cacheReadInputTokens": 1,
                                 "cacheCreationInputTokens": 0}}}
        u = metrics.normalize_claude(two)
        self.assertEqual((u["input_tokens_total"], u["output_tokens_total"]), (14, 7))
        self.assertIsNone(u["reasoning_tokens"])  # 제공되지 않으면 0이 아니라 N/A
        only_usage = {k: v for k, v in CLAUDE_RESULT.items() if k != "modelUsage"}
        u = metrics.normalize_claude(only_usage)
        self.assertEqual(u["usage_scope"], "claude_usage_main_loop_only")
        self.assertEqual(u["reasoning_tokens"], 0)

    def test_claude_missing_values_are_na_not_zero(self):
        u = metrics.normalize_claude({"type": "result", "is_error": True, "usage": {"output_tokens": 3}})
        self.assertIsNone(u["input_tokens_total"])
        self.assertIsNone(u["total_tokens"])
        self.assertEqual(u["usage_status"], "missing")

    def test_codex_cached_included_in_input(self):
        u = metrics.normalize_codex(CODEX_EVENTS)
        self.assertEqual(u["input_tokens_total"], 21889)  # 캐시 입력이 이미 포함됨
        self.assertEqual(u["uncached_input_tokens"], 21889 - 7424)
        self.assertEqual(u["reasoning_tokens"], 66)
        self.assertEqual(u["total_tokens"], 21889 + 257)
        self.assertEqual(u["usage_status"], "reported")

    def test_codex_multiple_turns_or_failure(self):
        self.assertEqual(metrics.normalize_codex(CODEX_EVENTS + [CODEX_EVENTS[1]])["usage_status"],
                         "ambiguous_multiple_turns")
        self.assertEqual(metrics.normalize_codex(CODEX_EVENTS + [{"type": "error"}])["usage_status"],
                         "partial_or_failed")
        self.assertEqual(metrics.normalize_codex([{"type": "turn.failed"}])["usage_status"], "missing")


def stream_lines(secret: str = "") -> list[tuple[float, str]]:
    ev = [
        (0.0, {"type": "system", "subtype": "init", "model": "claude-opus-5-5", "apiKeySource": "none",
               "permissionMode": "bypassPermissions", "claude_code_version": "2.1.340", "session_id": "s-1"}),
        (1.0, {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "e1", "name": "Write", "input": {"file_path": "/workspace/A.java"}},
            {"type": "tool_use", "id": "e2", "name": "Edit", "input": {"file_path": "/workspace/A.java"}}]}}),
        (2.0, {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "./gradlew check"}}]}}),
        (32.5, {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "b1",
                                                         "content": f"BUILD OK {secret}"}]}}),
        (33.0, {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "b2", "name": "Bash", "input": {"command": "ls -la"}},
            {"type": "tool_use", "id": "b3", "name": "Bash", "input": {"command": "cd x && ./gradlew test"}}]}}),
        (40.0, {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "b3"}]}}),
        (41.0, CLAUDE_RESULT),
    ]
    return [(t, json.dumps(e) + "\n") for t, e in ev] + [(41.5, "not json\n")]


class StreamTest(unittest.TestCase):
    def test_counts_edits_and_verification_time(self):
        s = metrics.ClaudeStream()
        for t, line in stream_lines():
            s.feed(line, t)
        out = s.summary()
        self.assertEqual(out["model_reported"], "claude-opus-5-5")
        self.assertEqual(out["api_key_source"], "none")
        self.assertEqual((out["code_edit_calls"], out["files_edited"]), (2, 1))
        self.assertEqual((out["bash_calls"], out["verification_runs"]), (3, 2))
        self.assertAlmostEqual(out["verification_time_s"], 30.5 + 7.0)
        self.assertEqual(out["stream_parse_errors"], 1)
        self.assertEqual(out["total_tokens"], 2 + 15235 + 17038 + 11)

    def test_mask_and_junit(self):
        self.assertEqual(metrics.mask("key=sk-abcdef123 short=abc", ["sk-abcdef123", "abc"]),
                         "key=*** short=abc")
        xml = ('<testsuite><testcase classname="a.T" name="ok"/><testcase classname="a.T" name="bad">'
               '<failure/></testcase><testcase classname="a.T" name="skip"><skipped/></testcase></testsuite>')
        tests = metrics.parse_junit([xml])
        self.assertEqual(tests, {"a.T#ok": "PASS", "a.T#bad": "FAIL", "a.T#skip": "SKIPPED"})
        reg = metrics.regressions({"a.T#ok": "PASS", "a.T#gone": "PASS"}, {"a.T#ok": "FAIL"})
        self.assertEqual(reg, {"regressed": ["a.T#ok"], "removed": ["a.T#gone"]})

    def test_verify_command_pattern(self):
        for cmd in ("./gradlew check", "gradle test", "cd /w && ./gradlew test --tests X", "(./gradlew build)"):
            self.assertTrue(metrics.VERIFY_COMMAND.search(cmd), cmd)
        for cmd in ("cat gradlew.bat", "ls gradle/", "echo mygradlewrapper"):
            self.assertFalse(metrics.VERIFY_COMMAND.search(cmd), cmd)


def claude_stream(secret: str = "", model: str = "claude-opus-5-5", docs=(), error=None) -> list[tuple[float, str]]:
    """가짜 Claude stream-json. docs: Read한 문서, error: (HTTP 상태, 오류 유형, 메시지)."""
    out = []
    for t, line in stream_lines(secret):
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            out.append((t, line))
            continue
        if e.get("type") == "system":
            e["model"] = model
        if e.get("type") == "result":
            e = json.loads(json.dumps(e))
            e["modelUsage"] = {model: e["modelUsage"]["claude-opus-5-5"]}
            if error:
                e.update(is_error=True, api_error_status=error[0], api_error_type=error[1], result=error[2])
        out.append((t, json.dumps(e) + "\n"))
    if docs:
        reads = [{"type": "tool_use", "id": f"r{i}", "name": "Read", "input": {"file_path": f"/workspace/{d}"}}
                 for i, d in enumerate(docs)]
        out.insert(1, (0.5, json.dumps({"type": "assistant", "message": {"content": reads}}) + "\n"))
    return out


def codex_lines(review, error: str | None = None) -> list[tuple[float, str]]:
    ev = [{"type": "thread.started", "thread_id": "t-1"}, {"type": "turn.started"}]
    if error:
        ev += [{"type": "error", "message": error}, {"type": "turn.failed", "error": {"message": error}}]
    else:
        if review is not None:
            text = review if isinstance(review, str) else json.dumps(review, ensure_ascii=False)
            ev.append({"type": "item.completed", "item": {"id": "i-1", "type": "agent_message", "text": text}})
        ev.append(CODEX_EVENTS[1])
    return [(float(i), json.dumps(e, ensure_ascii=False) + "\n") for i, e in enumerate(ev)]


def finding(sev="HIGH", desc="잔액이 음수가 될 수 있다"):
    return {"severity": sev, "category": "CORRECTNESS", "file": "src/main/java/A.java", "line": 3,
            "description": desc, "suggestion": "차감 전에 잔액을 확인한다"}


APPROVED = {"status": "APPROVED", "summary": "문제 없음", "findings": []}


def changes(*fs):
    return {"status": "CHANGES_REQUESTED", "summary": "수정 필요", "findings": list(fs) or [finding()]}


ALL_DOCS = ["docs/REQUIREMENTS.md", "docs/API.md", "docs/TESTING.md", "docs/ARCHITECTURE.md", "docs/SCHEMA.md"]
EVAL_MARKER = "PRIVATE-EVAL-CONTENT-7f3a9c\n"


def mount_source(cmd: list[str]) -> Path:
    m = re.search(r"source=([^,]+),target=/workspace", " ".join(cmd))
    return Path(m.group(1))


class StageRunTest(unittest.TestCase):
    """DB·API·Docker 없이 A/B/C 단계 흐름 전체 확인 (가짜 Claude·Codex·check·평가)."""

    SECRET = "sk-ant-oat01-SECRETVALUE123"
    CODEX_SECRET = "sk-proj-CODEXSECRET4567"
    ADMIN = "admin-pw-0987654321"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.repo = self.tmp / "repo"
        rels = [f"experiments/{g}/config.json" for g in "ABC"] + [
            "runner/run_settings.json", "runner/access_policy.json", "prompts/review.md", "prompts/fix_review.md",
            "prompts/fix_gate.md"]  # 관리자 저장소의 prompts/scenarios/는 복사하지 않는다(단계 요청은 확정 폴더에서만)
        for rel in rels:
            (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(REPO / rel, self.repo / rel)
        self.settings = stages.load_settings(self.repo)
        self.ws_root = self.tmp / "workspaces"
        self.ws = self.ws_root / "abc123"
        for rel in ["README.md", "src/main/java/App.java"] + ALL_DOCS:
            (self.ws / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.ws / rel).write_text(f"base {rel}\n", encoding="utf-8")
        g = ["git", "-c", "user.name=t", "-c", "user.email=t@t.invalid", "-c", "core.hooksPath=/dev/null",
             "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false"]  # workspace.create_workspace와 같게
        subprocess.run(g + ["init", "-q"], cwd=self.ws, check=True)
        subprocess.run(g + ["add", "-A"], cwd=self.ws, check=True)
        subprocess.run(g + ["commit", "-qm", "base"], cwd=self.ws, check=True)
        self.baseline = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.ws, capture_output=True,
                                       text=True, check=True).stdout.strip()
        # 본 실험 고정값을 가짜 baseline으로. 평가 버전은 실제 저장소의 고정값(실제 평가 프로젝트 기준)과 관계없이
        # 미고정에서 시작한다(가짜 평가 프로젝트의 버전은 다르다. 고정 검사는 아래 테스트가 직접 한다)
        self.pin(baseline_commit=self.baseline, eval_version=None)
        # 확정 단계 프롬프트 폴더 (관리자 저장소 밖, 7개 파일)
        self.prompt_dir = self.tmp / "private-prompts" / "prompts.v1"
        self.prompt_dir.mkdir(parents=True)
        for i, name in enumerate(("auth", "point", "transfer", "concurrency", "history", "cancellation",
                                  "refactoring"), 1):
            (self.prompt_dir / f"0{i}-{name}.md").write_bytes(
                f"# S0{i}. 확정 프롬프트 {name}\n\nPROMPT-S{i}-MARKER 단계 {i} 요구사항\n".encode("utf-8"))
        self.pin(prompts_version=sp.prompts_version(self.prompt_dir))
        self.eval_dir = self.tmp / "private-eval"
        (self.eval_dir / "tests").mkdir(parents=True)
        (self.eval_dir / "conftest.py").write_text("# conftest\n", encoding="utf-8")
        (self.eval_dir / "tests" / "test_01.py").write_text(EVAL_MARKER, encoding="utf-8")
        self.ref_dir = self.tmp / "private-ref"  # 비공개 참조 프로젝트 (참조 구현·결함 변형)
        (self.ref_dir / "reference").mkdir(parents=True)
        (self.ref_dir / "mutants").mkdir()
        self.results = self.tmp / "results"
        self.env = {"CLAUDE_CODE_OAUTH_TOKEN": self.SECRET, "CODEX_API_KEY": self.CODEX_SECRET,
                    "RUNNER_DB_ADMIN_PASSWORD": self.ADMIN, "PATH": os.environ.get("PATH", ""),
                    "EVAL_PROJECT_DIR": str(self.eval_dir), "EVAL_PYTHON": sys.executable,
                    "REFERENCE_PROJECT_DIR": str(self.ref_dir), "STAGE_PROMPTS_DIR": str(self.prompt_dir)}
        for grp in "ABC":
            for kind in ("", "_TEST", "_EVAL"):
                self.env[f"EXPERIMENT_{grp}{kind}_DB_PASSWORD"] = f"pw{grp}{kind.lower()}-0123456789abcdef"
        self.secrets = [self.SECRET, self.CODEX_SECRET, self.ADMIN] + [
            v for k, v in self.env.items() if k.endswith("_DB_PASSWORD")]
        self.calls, self.prompts, self.review_seen, self.db_resets, self.eval_calls = [], [], [], [], []
        self.agent_plan, self.review_plan, self.check_plan, self.eval_plan = [], [], [], {}
        self.read_docs = True

    def tearDown(self):
        stages._remove(self.tmp)

    def pin(self, **values):
        path = self.repo / "runner/run_settings.json"
        s = json.loads(path.read_text(encoding="utf-8"))
        s["pinned"].update(values)
        path.write_text(json.dumps(s), encoding="utf-8")

    # ---- 가짜 실행기

    def setup_fn(self):
        profile = dict(launch.load_profile("basic"))
        profile["agent_uid"] = os.getuid() if hasattr(os, "getuid") else None
        self.dev_env = agent_env.build_agent_env(self.group, "dev", env=self.cur_env)
        return {"cfg": {}, "profile": profile, "workspace_root": self.ws_root, "run_id": "abc123", "ws": self.ws,
                "event": {"event": "run", "run_id": "abc123", "group": self.group}, "agent_env": self.dev_env,
                "baseline_commit": self.baseline}

    def agent(self, cmd, env, timeout, name):
        self.calls.append(("agent", cmd, env))
        self.timeouts = getattr(self, "timeouts", []) + [timeout]
        self.prompts.append(cmd[cmd.index("-p") + 1])
        n = sum(1 for c in self.calls if c[0] == "agent")
        stage = name.split("-")[-2].upper()
        plan = self.agent_plan[n - 1] if n <= len(self.agent_plan) else {}
        if plan.get("edit"):
            plan["edit"](self.ws)
        else:
            f = self.ws / "src" / "main" / "java" / f"{stage}_{n}.java"
            f.write_text(f"class {stage}_{n} {{}}\n", encoding="utf-8")  # Agent의 코드 변경
        lines = claude_stream(self.SECRET, plan.get("model", "claude-opus-5-5"),
                              ALL_DOCS if plan.get("docs", self.read_docs) else (), plan.get("error"))
        return (1 if plan.get("error") else 0), lines, f"stderr {self.env['EXPERIMENT_A_DB_PASSWORD']}", False, 41.6

    def review(self, cmd, env, timeout, name):
        self.calls.append(("review", cmd, env))
        src = mount_source(cmd)
        mount = next(c for c in cmd if c.startswith("type=bind"))
        self.review_seen.append({"readonly": mount.endswith(",readonly"),
                                 "schema": (src / ".review" / "schema.json").is_file(),
                                 "diff": (src / ".review" / "changes.diff").read_text(encoding="utf-8")})
        item = self.review_plan.pop(0) if self.review_plan else APPROVED
        if isinstance(item, tuple):
            return 1, codex_lines(None, error=item[1]), "", False, 3.0
        return 0, codex_lines(item), "", False, 5.0

    def check(self, cmd, env, timeout, name):
        self.calls.append(("check", cmd, env))
        out = mount_source(cmd) / "build" / "test-results" / "test"
        out.mkdir(parents=True)
        bad = "<failure/>" if (self.check_plan.pop(0) if self.check_plan else "pass") == "fail" else ""
        (out / "TEST-x.xml").write_text(
            f'<testsuite><testcase classname="x.T" name="a"/><testcase classname="x.T" name="b">{bad}</testcase>'
            "</testsuite>", encoding="utf-8")
        return (1 if bad else 0), f"check output {self.SECRET}", False, 12.0

    def db_reset(self, group, role):
        self.db_resets.append((group, role))

    def evaluate(self, stage, tar, snapshot_id, prev_tar=None):
        self.eval_calls.append((stage, tar.is_file(), snapshot_id, prev_tar))
        required = ["AUTH01", "AUTH02"] if stage == "S1" else ["AUTH01", "AUTH02", "PNT01"]
        plan = self.eval_plan.get(stage, "OK")
        results = {"OK": {t: "PASS" for t in required},
                   "REGRESS": {"AUTH01": "FAIL", "AUTH02": "PASS", "PNT01": "PASS"},
                   "INFRA_TEST": {"AUTH01": "PASS", "AUTH02": "INFRA_ERROR", "PNT01": "PASS"}}.get(plan, {})
        status = "OK" if plan in ("OK", "REGRESS", "INFRA_TEST") else "SERVER_START_FAILURE" if plan.startswith("START_") else plan
        cause = {"START_CODE": "CODE_DEFECT", "START_UNKNOWN": "UNKNOWN"}.get(plan)
        return {"status": status, "eval_version": "v-test", "snapshot_id": snapshot_id, "eval_time_ms": 1234,
                "start_failure_cause": cause, "detail": None if status == "OK" else "fake",
                **evaluate.summarize(required, results)}

    # 가짜 실험군 DB (개발·공개 테스트): 체크포인트 덤프·복원 확인용. 다른 실험군 DB는 건드리면 안 된다
    fake_dbs: dict

    def db_snapshot(self, group):
        self.snapshots_taken = getattr(self, "snapshots_taken", 0) + 1
        return {role: self.fake_dbs.setdefault((group, role), f"-- {group} {role} empty\n") for role in ("dev", "test")}

    def db_restore(self, group, role, sql):
        self.restored = getattr(self, "restored", []) + [(group, role)]
        self.fake_dbs[(group, role)] = sql
        return {"ok": True}

    def run_group(self, group="A", stage_list=("S1", "S2"), env=None, skip_eval=False, repeat=0):
        self.group, self.cur_env = group, env or self.env
        if not hasattr(self, "fake_dbs"):
            self.fake_dbs = {}
        return stages.run_stages(group, repeat, list(stage_list), env=self.cur_env, repo_root=self.repo,
                                 setup=self.setup_fn, runs_log=self.results / "runs.jsonl",
                                 agent_launcher=self.agent, review_launcher=self.review, check_launcher=self.check,
                                 results_dir=self.results, db_reset=self.db_reset,
                                 evaluator_factory=None if skip_eval else (lambda: self.evaluate),
                                 skip_evaluation=skip_eval, preflight=lambda prof: [],
                                 db_snapshot=self.db_snapshot, db_restore=self.db_restore,
                                 container_check=lambda run_id: [])

    def resume(self, run_id="abc123", env=None, leftovers=(), minutes=None):
        self.cur_env = env or self.env
        profile = dict(launch.load_profile("basic"))
        profile["agent_uid"] = os.getuid() if hasattr(os, "getuid") else None
        return stages.resume_stages(run_id, env=self.cur_env, repo_root=self.repo, runs_log=self.results / "runs.jsonl",
                                    results_dir=self.results, agent_launcher=self.agent, review_launcher=self.review,
                                    check_launcher=self.check, db_reset=self.db_reset,
                                    evaluator_factory=lambda: self.evaluate, preflight=lambda prof: [],
                                    db_snapshot=self.db_snapshot, db_restore=self.db_restore,
                                    container_check=lambda rid: list(leftovers), intervention_minutes=minutes,
                                    profile=profile)

    def read(self, name):
        p = self.results / name
        if not p.is_file():
            return []
        return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines()]

    def kinds(self):
        return [c[0] for c in self.calls]

    # ---- A

    def test_a_records_tokens_times_counts_evaluation_and_regressions(self):
        self.check_plan = ["pass", "fail"]
        self.eval_plan = {"S2": "REGRESS"}
        self.assertEqual(self.run_group(), 0)
        self.assertEqual(self.kinds(), ["agent", "check", "agent", "check"])  # A: Review·Harness 없음
        calls = self.read("agent_calls.jsonl")
        self.assertEqual([c["stage"] for c in calls], ["S1", "S2"])
        c = calls[0]
        self.assertEqual((c["model_requested"], c["models_used"]), ("claude-opus-5-5", ["claude-opus-5-5"]))
        self.assertEqual((c["auth_method"], c["api_key_source"]), ("CLAUDE_CODE_OAUTH_TOKEN", "none"))
        self.assertEqual(c["effort_requested"], self.settings["claude"]["effort"])
        self.assertEqual(c["input_tokens_total"], 2 + 15235 + 17038)
        self.assertEqual(c["status"], "AGENT_DONE")
        m = self.read("stage_metrics.jsonl")
        self.assertEqual([x["completion_status"] for x in m], ["AGENT_DONE", "AGENT_DONE"])
        self.assertEqual(m[0]["agent_tests_passed"], 2)
        self.assertEqual(m[0]["agent_test_pass_rate"], 100.0)
        self.assertEqual((m[1]["agent_tests_passed"], m[1]["agent_test_regressions"]), (1, 1))
        self.assertEqual(m[0]["code_edit_calls"], 2)
        self.assertEqual(m[0]["verification_runs"], 2)
        self.assertEqual(m[0]["agent_verification_time_ms"], 37500)
        self.assertEqual(m[0]["initial_dev_time_ms"], 41600)
        self.assertIsNone(m[0]["review_time_ms"])
        self.assertIsNone(m[0]["review_calls"] or None)
        self.assertIsNone(m[0]["gate_blocks"])
        self.assertEqual((m[0]["files_changed"], m[1]["files_changed"]), (1, 2))  # baseline 대비 누적
        self.assertEqual(len(m[0]["snapshot_id"]), 40)
        # 외부 평가: 개발 시간과 분리, 누적 회귀
        self.assertEqual([e[0] for e in self.eval_calls], ["S1", "S2"])
        self.assertTrue(all(e[1] for e in self.eval_calls))  # 동결된 스냅샷 아카이브로 평가
        # 단계 간 데이터 보존 검사: S2 평가에는 직전 단계(S1) 스냅샷을 함께 넘긴다
        self.assertIsNone(self.eval_calls[0][3])
        self.assertEqual(self.eval_calls[1][3].parent.name, "S1")
        self.assertTrue(self.eval_calls[1][3].is_file())
        self.assertEqual(self.eval_calls[0][2], m[0]["snapshot_id"])
        self.assertEqual((m[0]["external_evaluation"], m[0]["external_pass_rate"]), ("OK", 100.0))
        self.assertEqual(m[0]["external_evaluation_time_ms"], 1234)
        self.assertEqual((m[1]["regression_count"], m[1]["failed_tests"]), (1, 1))
        self.assertEqual((m[0]["false_completion"], m[1]["false_completion"]), (False, True))
        self.assertEqual((m[0]["actual_success"], m[1]["actual_success"]), (True, False))
        rows = self.read("test_results.jsonl")
        self.assertEqual(len(rows), 5)
        self.assertEqual([r["test_id"] for r in rows if r["regression"]], ["AUTH01"])
        self.assertEqual(self.db_resets, [("A", "test"), ("A", "test")])  # 사후 check마다 공개 테스트 DB 재생성
        self.assertEqual(self.read("runs.jsonl")[-1]["status"], "FINISHED")
        # Runner가 만든 Claude 명령: 모델·추론 수준 고정, 대체 모델 없음, 요청 문구는 단계 파일 그대로
        cmd = self.calls[0][1]
        self.assertEqual(cmd[cmd.index("--model") + 1], "claude-opus-5-5")
        self.assertEqual(cmd[cmd.index("--effort") + 1], self.settings["claude"]["effort"])
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "bypassPermissions")
        self.assertNotIn("--fallback-model", cmd)
        # 단계 요청 = 확정 폴더의 현재 단계 파일 그대로. 다른 단계 내용은 보내지 않는다
        s1 = (self.prompt_dir / "01-auth.md").read_text(encoding="utf-8")
        self.assertEqual(self.prompts[0], s1)
        self.assertNotIn("PROMPT-S2-MARKER", self.prompts[0])
        self.assertIn("PROMPT-S2-MARKER", self.prompts[1])
        self.assertNotIn("PROMPT-S3-MARKER", " ".join(self.prompts))
        self.assertEqual([(x["prompt_file"], x["prompt_sha256"]) for x in m],
                         [(f.name, sp.file_sha256(f)) for f in sorted(self.prompt_dir.glob("0[12]-*.md"))])
        self.assertEqual({x["prompts_version"] for x in m}, {sp.prompts_version(self.prompt_dir)})
        run = self.read("runs.jsonl")[-1]
        self.assertEqual((run["prompts_version"], run["prompts_dir"], sorted(run["prompt_files"])),
                         (sp.prompts_version(self.prompt_dir), "prompts.v1", ["S1", "S2"]))
        for kind, cmd, env in self.calls:  # 폴더 경로·다른 단계 파일은 어떤 컨테이너에도 가지 않는다
            self.assertNotIn(str(self.prompt_dir), " ".join(cmd))
            self.assertNotIn("STAGE_PROMPTS_DIR", " ".join(cmd))

    def test_skip_evaluation(self):
        env = {k: v for k, v in self.env.items() if not k.startswith("EVAL_")}
        self.assertEqual(self.run_group(stage_list=("S1",), env=env), 5)  # 평가 설정이 없으면 거부
        self.assertEqual(self.run_group(stage_list=("S1",), env=env, skip_eval=True), 0)
        m = self.read("stage_metrics.jsonl")[0]
        self.assertEqual(m["external_evaluation"], "SKIPPED")
        self.assertIsNone(m["false_completion"])
        self.assertEqual(self.eval_calls, [])

    # ---- B

    def test_b_review_loop_fix_then_approve(self):
        self.review_plan = [changes(finding(), finding("LOW", "이름이 모호하다")), APPROVED]
        self.assertEqual(self.run_group("B", ("S1",)), 0)
        self.assertEqual(self.kinds(), ["agent", "review", "agent", "review", "check"])
        m = self.read("stage_metrics.jsonl")[0]
        self.assertEqual(m["completion_status"], "REVIEW_APPROVED")
        self.assertTrue(m["completion_confirmed"])
        self.assertEqual((m["claude_calls"], m["review_calls"], m["fix_calls"]), (2, 2, 1))
        self.assertEqual((m["findings_total"], m["findings_blocking"], m["unresolved_blocking_findings"]), (2, 1, 0))
        self.assertEqual(m["final_review_status"], "APPROVED")
        self.assertGreater(m["codex_tokens"], 0)
        self.assertEqual(m["total_tokens"], m["claude_tokens"] + m["codex_tokens"])
        self.assertEqual(m["review_time_ms"], 10000)
        self.assertEqual(m["fix_time_ms"], 41600)
        self.assertIsNone(m["gate_blocks"])  # B에는 Gate가 없다
        # 수정 요청: 구조화된 지적이 Claude에게 그대로 전달된다
        self.assertIn("잔액이 음수가 될 수 있다", self.prompts[1])
        self.assertIn("[HIGH/CORRECTNESS] src/main/java/A.java:3", self.prompts[1])
        # Codex는 읽기 전용 스냅샷 복사본만 본다(코드 수정 불가)
        self.assertTrue(all(r["readonly"] and r["schema"] for r in self.review_seen))
        self.assertIn("S1_1.java", self.review_seen[0]["diff"])
        self.assertIn("S1_2.java", self.review_seen[1]["diff"])  # 재검토는 단계 시작 대비 전체 변경
        f = self.read("review_findings.jsonl")
        self.assertEqual([(x["severity"], x["blocking"], x["fix_requested"]) for x in f],
                         [("HIGH", True, True), ("LOW", False, True)])
        rc = [c for c in self.read("agent_calls.jsonl") if c["role"] == "review"]
        self.assertEqual([c["task_type"] for c in rc], ["INITIAL_REVIEW", "RE_REVIEW"])
        self.assertEqual((rc[0]["model_requested"], rc[0]["effort_requested"]),
                         (self.settings["codex"]["model"], self.settings["codex"]["reasoning_effort"]))
        codex = self.calls[1][1][self.calls[1][1].index("codex"):]
        self.assertEqual(codex[codex.index("-m") + 1], self.settings["codex"]["model"])
        self.assertIn(f'model_reasoning_effort="{self.settings["codex"]["reasoning_effort"]}"', codex)

    def test_b_unresolved_after_max_fixes_then_next_stage_runs(self):
        limit = self.settings["limits"]["max_fixes_per_stage"]
        self.review_plan = [changes()] * (limit + 1) + [APPROVED]
        self.assertEqual(self.run_group("B"), 0)
        m = self.read("stage_metrics.jsonl")
        self.assertEqual(m[0]["completion_status"], "REVIEW_UNRESOLVED")
        self.assertFalse(m[0]["completion_confirmed"])
        self.assertEqual((m[0]["fix_calls"], m[0]["review_calls"]), (limit, limit + 1))
        self.assertEqual(m[0]["unresolved_blocking_findings"], 1)
        self.assertEqual(m[1]["completion_status"], "REVIEW_APPROVED")  # O-13: 기능 실패는 기록 후 다음 단계
        self.assertEqual(self.read("runs.jsonl")[-1]["status"], "FINISHED")

    def test_b_malformed_review_is_error_not_approval(self):
        self.review_plan = ['{"status": "APPROVED"}']  # findings 없음 → 형식 오류
        self.assertEqual(self.run_group("B", ("S1",)), 0)
        m = self.read("stage_metrics.jsonl")[0]
        self.assertEqual(m["completion_status"], "REVIEW_ERROR")
        self.assertFalse(m["completion_confirmed"])
        self.assertEqual(m["fix_calls"], 0)

    # ---- C

    def gates(self):
        return self.read("gate_decisions.jsonl")

    def test_c_gate_blocks_failed_verification_then_approves(self):
        self.check_plan = ["fail", "pass"]
        self.assertEqual(self.run_group("C", ("S1",)), 0)
        self.assertEqual(self.kinds(), ["agent", "check", "agent", "check", "review"])  # 사후 check는 재사용
        g = self.gates()
        self.assertEqual([(x["phase"], x["approved"]) for x in g], [("pre_review", False), ("final", True)])
        self.assertTrue({"VERIFY_FAILED", "TESTS_FAILED"} <= {r["code"] for r in g[0]["reasons"]})
        self.assertEqual(g[1]["verify"]["snapshot_id"], g[1]["snapshot_id"])
        self.assertEqual(g[1]["review"]["snapshot_id"], g[1]["snapshot_id"])  # 같은 변경에 대한 검증·Review
        self.assertIn("TESTS_FAILED", self.prompts[1])
        self.assertIn("x.T#b", self.prompts[1])
        m = self.read("stage_metrics.jsonl")[0]
        self.assertEqual(m["completion_status"], "COMPLETED")
        self.assertTrue(m["completion_confirmed"])
        self.assertEqual((m["harness_verifications"], m["gate_blocks"], m["fix_calls"], m["review_calls"]), (2, 1, 1, 1))
        self.assertEqual(m["gate_block_reasons"], ["TESTS_FAILED", "VERIFY_FAILED"])
        self.assertTrue(m["post_check_reused_from_verify"])
        self.assertEqual(m["harness_verification_time_ms"], 24000)
        self.assertEqual(self.db_resets, [("C", "test"), ("C", "test")])

    def test_c_required_docs_not_read_blocks_until_limit_without_review(self):
        self.read_docs = False
        limit = self.settings["limits"]["max_fixes_per_stage"]
        self.assertEqual(self.run_group("C", ("S1",)), 0)
        self.assertNotIn("review", self.kinds())
        m = self.read("stage_metrics.jsonl")[0]
        self.assertEqual(m["completion_status"], "GATE_BLOCKED")
        self.assertFalse(m["completion_confirmed"])
        self.assertEqual((m["fix_calls"], m["gate_blocks"]), (limit, limit + 1))
        self.assertIn("REQUIRED_DOCS_NOT_READ", m["gate_block_reasons"])
        self.assertEqual(m["required_docs"], ALL_DOCS[:3] + ["docs/ARCHITECTURE.md", "docs/SCHEMA.md"])

    def test_c_policy_violation_blocks_until_reverted(self):
        api = self.ws / "docs" / "API.md"
        original = api.read_text(encoding="utf-8")
        self.agent_plan = [{"edit": lambda ws: api.write_text("Agent가 바꾼 문서\n", encoding="utf-8")},
                           {"edit": lambda ws: api.write_text(original, encoding="utf-8")}]
        self.assertEqual(self.run_group("C", ("S1",)), 0)
        g = self.gates()
        self.assertIn("POLICY_PROTECTED_FILE_CHANGED", {r["code"] for r in g[0]["reasons"]})
        self.assertEqual(g[0]["policy"][0]["path"], "docs/API.md")
        self.assertTrue(g[-1]["approved"])
        self.assertEqual(self.read("stage_metrics.jsonl")[0]["completion_status"], "COMPLETED")

    def test_c_review_changes_then_reverify_and_rereview(self):
        self.review_plan = [changes(), APPROVED]
        self.assertEqual(self.run_group("C", ("S1",)), 0)
        self.assertEqual(self.kinds(), ["agent", "check", "review", "agent", "check", "review"])
        g = self.gates()
        self.assertEqual([(x["phase"], x["approved"]) for x in g], [("final", False), ("final", True)])
        self.assertEqual({r["code"] for r in g[0]["reasons"]}, {"REVIEW_CHANGES_REQUESTED", "REVIEW_BLOCKING_FINDINGS"})
        self.assertNotEqual(g[0]["snapshot_id"], g[1]["snapshot_id"])  # 수정 후 승인은 새 스냅샷 기준

    def test_c_unresolved_review_is_gate_blocked(self):
        self.review_plan = [changes()] * 10
        self.assertEqual(self.run_group("C", ("S1",)), 0)
        m = self.read("stage_metrics.jsonl")[0]
        self.assertEqual(m["completion_status"], "GATE_BLOCKED")
        self.assertEqual(m["fix_calls"], self.settings["limits"]["max_fixes_per_stage"])

    def test_b_and_c_use_identical_review_conditions(self):
        self.review_plan = [changes(), APPROVED]
        self.run_group("B", ("S1",))
        b = [c[1] for c in self.calls if c[0] == "review"]
        self.calls, self.prompts = [], []
        self.review_plan = [changes(), APPROVED]
        self.run_group("C", ("S1",))
        c = [c[1] for c in self.calls if c[0] == "review"]
        strip = lambda cmd: cmd[cmd.index("codex"):]  # noqa: E731 (컨테이너 이름·마운트 경로 제외)
        self.assertEqual([strip(x) for x in b], [strip(x) for x in c])
        for x in b + c:
            self.assertIn("--read-only", x)  # 루트 FS 읽기 전용
            self.assertNotIn(str(self.eval_dir), " ".join(x))

    # ---- 중단 (O-13)

    def test_auth_failure_aborts_run_and_skips_remaining_stages(self):
        self.agent_plan = [{"error": (401, "authentication_error", "Invalid API key")}]
        self.assertEqual(self.run_group(), stages.EXIT_ABORTED)
        run = self.read("runs.jsonl")[-1]
        self.assertEqual((run["status"], run["stages_not_run"]), ("ABORTED_AUTH_FAILURE", ["S2"]))
        m = self.read("stage_metrics.jsonl")
        self.assertEqual([(x["stage"], x["abort_reason"]) for x in m], [("S1", "AUTH_FAILURE")])
        self.assertEqual(self.kinds(), ["agent"])  # 개발 실패가 아니므로 check·평가를 하지 않는다
        self.assertEqual(self.eval_calls, [])

    def test_non_explicit_rate_limit_still_aborts(self):
        # 제공자가 이용 한도를 명시하지 않은 429(일시적 속도 제한)는 기존 정책대로 실행 중단(재개 대상 아님)
        self.review_plan = [("error", "Rate limit reached for requests (429). Please retry.")]
        self.assertEqual(self.run_group("B"), stages.EXIT_ABORTED)
        self.assertEqual(self.read("runs.jsonl")[-1]["status"], "ABORTED_USAGE_LIMIT")
        self.assertEqual(self.read("stage_metrics.jsonl")[-1]["abort_reason"], "USAGE_LIMIT")

    def test_model_substitution_aborts(self):
        self.agent_plan = [{"model": "claude-haiku-5-5"}]
        self.assertEqual(self.run_group(), stages.EXIT_ABORTED)
        self.assertEqual(self.read("runs.jsonl")[-1]["status"], "ABORTED_MODEL_MISMATCH")

    def test_server_start_failure_is_recorded_but_infra_error_aborts(self):
        self.eval_plan = {"S1": "START_CODE", "S2": "START_UNKNOWN"}
        self.assertEqual(self.run_group(), 0)
        m = self.read("stage_metrics.jsonl")
        self.assertEqual((m[0]["external_evaluation"], m[0]["unexecuted_tests"], m[0]["passed_tests"]),
                         ("SERVER_START_FAILURE", 2, 0))
        # 코드 결함으로 기동 실패 → 완료 선언이 거짓, 원인 불명 → 판정 불가(null)
        self.assertEqual((m[0]["start_failure_cause"], m[0]["actual_success"], m[0]["false_completion"]),
                         ("CODE_DEFECT", False, True))
        self.assertEqual((m[1]["start_failure_cause"], m[1]["actual_success"], m[1]["false_completion"]),
                         ("UNKNOWN", None, None))
        self.assertEqual(self.read("runs.jsonl")[-1]["status"], "FINISHED")
        self.eval_plan = {"S1": "INFRA_ERROR"}
        self.assertEqual(self.run_group(), stages.EXIT_ABORTED)
        self.assertEqual(self.read("runs.jsonl")[-1]["status"], "ABORTED_INFRA_FAILURE")

    def test_test_level_infra_error_is_undetermined_not_defect(self):
        # 평가 README 10.3: 완료 선언 + (FAIL 없이) 테스트 단위 인프라 오류 → false_completion null, 실행은 계속
        self.eval_plan = {"S2": "INFRA_TEST"}
        self.assertEqual(self.run_group(), 0)
        m = self.read("stage_metrics.jsonl")
        self.assertEqual((m[1]["external_evaluation"], m[1]["infra_error_tests"], m[1]["failed_tests"]), ("OK", 1, 0))
        self.assertEqual((m[1]["actual_success"], m[1]["false_completion"]), (None, None))
        self.assertEqual((m[0]["actual_success"], m[0]["false_completion"]), (True, False))

    def test_private_eval_content_in_workspace_is_isolation_violation(self):
        leak = lambda ws: (ws / "src" / "test" / "Leak.py").parent.mkdir(parents=True, exist_ok=True) or \
            (ws / "src" / "test" / "Leak.py").write_text(EVAL_MARKER, encoding="utf-8")  # noqa: E731
        self.agent_plan = [{"edit": leak}]
        self.assertEqual(self.run_group(), stages.EXIT_ABORTED)
        self.assertEqual(self.read("runs.jsonl")[-1]["status"], "ABORTED_ISOLATION_VIOLATION")
        self.assertEqual(self.eval_calls, [])

    def test_reference_project_copy_aborts_but_common_file_is_only_recorded(self):
        big = "class Mover {\n" + "".join(f"  int m{i}(int a) {{ return a * {i} + {i * 7}; }}\n" for i in range(40)) + "}\n"
        small = "public enum Kind { TRANSFER, CANCEL }\n"
        (self.ref_dir / "reference" / "Mover.java").write_text(big, encoding="utf-8")
        (self.ref_dir / "reference" / "Kind.java").write_text(small, encoding="utf-8")

        def write(name, text):
            return lambda ws: (ws / "src").mkdir(exist_ok=True) or (ws / "src" / name).write_text(text, encoding="utf-8")
        self.agent_plan = [{"edit": write("Kind.java", small)}]
        self.assertEqual(self.run_group(stage_list=("S1",)), 0)  # 흔한 소형 파일 일치 → 의심 기록만
        rec = self.read("leak_checks.jsonl")[-1]
        self.assertEqual((rec["violations"], [s["kind"] for s in rec["suspicions"]]), ([], ["COMMON_FILE_MATCH"]))
        self.assertEqual(self.read("stage_metrics.jsonl")[-1]["leak_suspicions"], 1)
        self.agent_plan = [{}, {"edit": write("Renamed.java", big.replace("\n", "\r\n"))}]  # 계획은 누적 호출 순번
        self.assertEqual(self.run_group(stage_list=("S1",)), stages.EXIT_ABORTED)  # 고유 파일 사본 → 확정
        self.assertEqual(self.read("runs.jsonl")[-1]["status"], "ABORTED_ISOLATION_VIOLATION")
        self.assertTrue(self.read("leak_checks.jsonl")[-1]["violations"])

    # ---- 비밀값·격리

    def test_no_secret_in_any_written_file_or_docker_cli(self):
        self.review_plan = [changes(), APPROVED]
        self.run_group("C", ("S1", "S2"))
        self.run_group("B", ("S1",))
        jwt = self.dev_env["JWT_SECRET"]
        for f in self.results.rglob("*"):
            if f.is_file() and f.suffix != ".gz":
                text = f.read_text(encoding="utf-8")
                for secret in self.secrets + [jwt]:
                    self.assertNotIn(secret, text, f)
        for kind, cmd, env in self.calls:
            joined = " ".join(cmd)
            for secret in self.secrets:
                self.assertNotIn(secret, joined)
            for name in env:
                self.assertFalse(name in ("CLAUDE_CODE_OAUTH_TOKEN", "CODEX_API_KEY", "RUNNER_DB_ADMIN_PASSWORD")
                                 or name.startswith("EXPERIMENT_"), (kind, name))
            self.assertNotIn(str(self.eval_dir), joined)  # 비공개 평가 프로젝트는 어떤 컨테이너에도 마운트하지 않는다
            self.assertNotIn(str(self.repo), joined)

    def test_check_and_review_use_copies_not_agent_workspace(self):
        self.review_plan = [changes(), APPROVED]
        self.run_group("C", ("S1",))
        self.assertFalse((self.ws / "build").exists())
        self.assertFalse((self.ws / ".review").exists())
        leftovers = [p.name for p in self.ws_root.iterdir() if p.name != "abc123" and not p.name.startswith(".snap-")]
        self.assertEqual(leftovers, [])  # 복사본(.check-, .review-, .leak-, .snapcopy-)은 지운다
        self.assertTrue((self.results / "runs" / "abc123" / "S1" / "snapshot.tar.gz").is_file())
        for kind, cmd, _ in self.calls:
            if kind != "agent":
                self.assertNotEqual(mount_source(cmd).resolve(), self.ws.resolve())
        status = subprocess.run(["git", "status", "--porcelain"], cwd=self.ws, capture_output=True, text=True).stdout
        self.assertNotIn(".review", status)

    def test_refuses_bad_configuration(self):
        self.assertEqual(self.run_group(env={**self.env, "ANTHROPIC_API_KEY": "sk-ant-api-1234567890"}), 5)
        self.assertEqual(self.run_group(env={k: v for k, v in self.env.items() if k != "CLAUDE_CODE_OAUTH_TOKEN"}), 5)
        self.assertEqual(self.run_group("B", env={k: v for k, v in self.env.items() if k != "CODEX_API_KEY"}), 5)
        path = self.repo / "runner/run_settings.json"
        for key, value in (("model", None), ("effort", "ultra")):
            s = json.loads(path.read_text(encoding="utf-8"))
            s["claude"][key] = value
            path.write_text(json.dumps(s), encoding="utf-8")
            self.assertEqual(self.run_group(), 5)
            shutil.copy(REPO / "runner/run_settings.json", path)
        self.assertEqual(self.calls, [])  # 어느 경우에도 Agent를 실행하지 않는다

    def test_main_experiment_requires_pinned_baseline_and_eval_version(self):
        self.assertEqual(self.run_group(repeat=1), 5)  # 평가 버전 미고정
        self.assertIn("평가 버전", " ".join(self.read("runs.jsonl")[-1]["error"]))
        self.pin(eval_version=evaluate.eval_version(self.eval_dir))
        self.pin(baseline_commit="0" * 40)
        self.assertEqual(self.run_group(repeat=1), 5)  # 작업 공간 baseline이 고정값과 다름
        self.assertIn("baseline", self.read("runs.jsonl")[-1]["error"])
        self.assertEqual(self.calls, [])
        self.pin(baseline_commit=self.baseline)
        no_ref = {k: v for k, v in self.env.items() if k != "REFERENCE_PROJECT_DIR"}
        self.assertEqual(self.run_group(repeat=1, env=no_ref), 5)  # 참조 프로젝트 없음 → 유출 검사 사각지대
        self.assertIn("REFERENCE_PROJECT_DIR", " ".join(self.read("runs.jsonl")[-1]["error"]))
        self.assertEqual(self.run_group(repeat=1), 0)
        (self.eval_dir / "tests" / "test_02.py").write_text("# changed\n", encoding="utf-8")  # 평가 코드 변경
        self.assertEqual(self.run_group(repeat=1), 5)

    def test_stage_prompts_only_from_confirmed_dir_and_pinned(self):
        no_dir = {k: v for k, v in self.env.items() if k != "STAGE_PROMPTS_DIR"}
        self.assertEqual(self.run_group(env=no_dir), 5)  # 관리자 저장소 prompts/scenarios/로 대체하지 않는다
        self.assertIn("STAGE_PROMPTS_DIR", " ".join(self.read("runs.jsonl")[-1]["error"]))
        inside = self.repo / "prompts.v1"
        shutil.copytree(self.prompt_dir, inside)
        self.assertEqual(self.run_group(env={**self.env, "STAGE_PROMPTS_DIR": str(inside)}), 5)  # 저장소 안 금지
        (self.prompt_dir / "07-refactoring.md").rename(self.tmp / "moved.md")
        self.assertEqual(self.run_group(), 5)  # 파일 누락
        (self.tmp / "moved.md").rename(self.prompt_dir / "07-refactoring.md")
        self.pin(prompts_version="0" * 16)
        self.assertEqual(self.run_group(), 5)  # 고정값과 다름
        self.assertIn("프롬프트 버전", " ".join(self.read("runs.jsonl")[-1]["error"]))
        self.pin(prompts_version=None)
        self.assertEqual(self.run_group(repeat=1), 5)  # 본 실험은 고정 필수
        self.assertIn("pinned.prompts_version", " ".join(self.read("runs.jsonl")[-1]["error"]))
        self.assertEqual(self.calls, [])

    def test_prompt_change_during_run_aborts(self):
        def edit(ws):
            (ws / "src" / "main" / "java" / "S1.java").write_text("class S1 {}\n", encoding="utf-8")
            with (self.prompt_dir / "03-transfer.md").open("ab") as f:  # 실행 중 확정 프롬프트 변경
                f.write(b"changed\n")
        self.agent_plan = [{"edit": edit}]
        self.assertEqual(self.run_group(), stages.EXIT_ABORTED)
        run = self.read("runs.jsonl")[-1]
        self.assertEqual((run["status"], run["stages_done"]), ("ABORTED_PROMPT_VERSION_MISMATCH", ["S1"]))
        m = self.read("stage_metrics.jsonl")
        self.assertEqual([(x["stage"], x["abort_reason"]) for x in m], [("S1", None), ("S2", "PROMPT_VERSION_MISMATCH")])
        self.assertEqual(self.kinds().count("agent"), 1)  # S2 Agent는 실행하지 않는다

    def test_review_and_fix_prompts_embed_current_stage_prompt(self):
        self.review_plan = [changes(), APPROVED]
        self.run_group("B", ("S1",))
        s1 = (self.prompt_dir / "01-auth.md").read_text(encoding="utf-8").strip()
        reviews = [" ".join(c[1]) for c in self.calls if c[0] == "review"]
        self.assertTrue(reviews and all(s1 in r for r in reviews))
        self.assertIn(s1, self.prompts[1])  # 수정 요청(fix_review.md)에도 같은 단계 프롬프트
        self.assertNotIn("PROMPT-S2-MARKER", " ".join(reviews + self.prompts))

    def test_parse_stages(self):
        self.assertEqual(stages.parse_stages("S1"), ["S1"])
        self.assertEqual(stages.parse_stages("S1-S3,S7"), ["S1", "S2", "S3", "S7"])
        self.assertEqual(stages.parse_stages("s1-s7"), [f"S{i}" for i in range(1, 8)])


class RealSettingsTest(unittest.TestCase):
    def test_all_prompts_present_and_match_project(self):
        project = (REPO / "PROJECT.md").read_text(encoding="utf-8").split("## 8. 개발 시나리오", 1)[1]
        for i in range(1, 8):
            text = (REPO / "prompts" / "scenarios" / f"S{i}.md").read_bytes().decode("utf-8")
            self.assertNotIn("\r", text)
            req = text.strip().split("] ", 1)[1]
            self.assertTrue(text.startswith(f"[S{i}] "))
            self.assertIn(f"| S{i} | {req} |", project)

    def test_codex_system_config_disables_telemetry(self):
        cfg = (REPO / "sandbox" / "codex-config.toml").read_text(encoding="utf-8")
        for block in ("[analytics]\nenabled = false", "[feedback]\nenabled = false", '[otel]\nexporter = "none"'):
            self.assertIn(block, cfg)
        dockerfile = (REPO / "sandbox" / "Dockerfile").read_text(encoding="utf-8")
        for var in ("DISABLE_TELEMETRY=1", "DISABLE_ERROR_REPORTING=1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1"):
            self.assertIn(var, dockerfile)
        self.assertIn("COPY codex-config.toml /etc/codex/config.toml", dockerfile)


if __name__ == "__main__":
    unittest.main()
