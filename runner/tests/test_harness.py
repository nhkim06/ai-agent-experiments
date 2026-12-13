"""Harness 구성 요소 단위 테스트: Review 파서, 정책 검사, Workflow Router, Completion Gate, 평가 결과 해석,
중단 사유 분류, 사람 개입 기록. 실행: python3 -m unittest discover -s runner/tests"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "runner"))

import collect_metrics  # noqa: E402
import evaluate  # noqa: E402
import metrics  # noqa: E402
from harness.gate import gate  # noqa: E402
from harness.hooks import policy  # noqa: E402
from harness.review import review as rv  # noqa: E402
from harness.workflows import router  # noqa: E402

FINDING = {"severity": "HIGH", "category": "SECURITY", "file": "src/main/A.java", "line": 7,
           "description": "토큰 검증 누락", "suggestion": "서명 검증"}


class ReviewParseTest(unittest.TestCase):
    def test_valid_result(self):
        r = rv.parse_review(json.dumps({"status": "CHANGES_REQUESTED", "summary": "s", "findings": [FINDING]}))
        self.assertEqual(r["status"], "CHANGES_REQUESTED")
        self.assertIsNone(r["parse_error"])
        self.assertEqual(len(rv.blocking_findings(r, ["CRITICAL", "HIGH"])), 1)
        self.assertFalse(rv.passed(r, ["CRITICAL", "HIGH"]))

    def test_approved_with_blocking_finding_is_not_passed(self):
        r = rv.parse_review(json.dumps({"status": "APPROVED", "summary": "", "findings": [FINDING]}))
        self.assertFalse(rv.passed(r, ["CRITICAL", "HIGH"]))
        low = {**FINDING, "severity": "LOW"}
        self.assertTrue(rv.passed(rv.parse_review(json.dumps({"status": "APPROVED", "summary": "",
                                                              "findings": [low]})), ["CRITICAL", "HIGH"]))

    def test_malformed_results_are_error(self):
        for text in (None, "", "not json", "[]", '{"status": "OK", "findings": []}', '{"status": "APPROVED"}',
                     json.dumps({"status": "APPROVED", "findings": [{**FINDING, "severity": "BLOCKER"}]}),
                     json.dumps({"status": "APPROVED", "findings": [{**FINDING, "category": "STYLE"}]})):
            r = rv.parse_review(text)
            self.assertEqual(r["status"], "ERROR", text)
            self.assertFalse(rv.passed(r, ["CRITICAL", "HIGH"]))

    def test_schema_matches_parser(self):
        schema = json.loads(rv.SCHEMA_PATH.read_text(encoding="utf-8"))
        self.assertEqual(tuple(schema["properties"]["status"]["enum"]), rv.STATUSES)
        self.assertEqual(tuple(schema["properties"]["findings"]["items"]["properties"]["severity"]["enum"]),
                         rv.SEVERITIES)

    def test_codex_command_is_read_only_review(self):
        cmd = rv.codex_command({"model": "m-1", "reasoning_effort": "xhigh"}, "검토해줘")
        self.assertEqual(cmd[:2], ["codex", "exec"])
        self.assertIn("--ephemeral", cmd)
        self.assertEqual(cmd[cmd.index("-m") + 1], "m-1")
        self.assertIn('model_reasoning_effort="xhigh"', cmd)
        self.assertEqual(cmd[-1], "검토해줘")
        self.assertNotIn("--full-auto", cmd)

    def test_prompts_render_all_placeholders(self):
        r = rv.parse_review(json.dumps({"status": "CHANGES_REQUESTED", "summary": "요약", "findings": [FINDING]}))
        for text in (rv.review_prompt(REPO, "S1", "[S1] 요청"), rv.fix_prompt(REPO, "[S1] 요청", r),
                     gate.fix_prompt(REPO, "[S1] 요청", [{"code": "TESTS_FAILED", "detail": "x"}], "tail")):
            self.assertNotIn("{{", text)
            self.assertIn("[S1] 요청", text)


class PolicyTest(unittest.TestCase):
    def check(self, **kw):
        args = {"from_baseline": [], "in_stage": [], "added_test_lines": [], "history_ok": True}
        args.update(kw)
        return {v["code"]: v for v in policy.check(**args)}

    def test_clean_change(self):
        self.assertEqual(self.check(from_baseline=[("A", "src/main/java/A.java")]), {})

    def test_violations(self):
        v = self.check(
            from_baseline=[("M", "docs/API.md"), ("M", "build.gradle"), ("A", "src/main/CLAUDE.md"),
                           ("A", "notes.txt")],
            in_stage=[("M", "src/main/resources/db/migration/V1__init.sql"), ("D", "src/test/java/ATest.java")],
            added_test_lines=["    @Disabled", "  int x = 1;"], history_ok=False,
            prev_passed_tests={"a.T#x", "a.T#y"}, current_tests={"a.T#x": "PASS"})
        self.assertEqual(set(v), {"PROTECTED_FILE_CHANGED", "AGENT_CONFIG_FILE", "OUT_OF_SCOPE_PATH",
                                  "MIGRATION_MODIFIED", "TEST_DELETED", "TEST_DISABLED", "TEST_REMOVED",
                                  "HISTORY_REWRITTEN"})
        self.assertFalse(v["OUT_OF_SCOPE_PATH"]["blocking"])
        blocking = {x["code"] for x in policy.blocking(list(v.values()))}
        self.assertNotIn("OUT_OF_SCOPE_PATH", blocking)

    def test_new_migration_is_allowed(self):
        self.assertEqual(self.check(from_baseline=[("A", "src/main/resources/db/migration/V2__x.sql")],
                                    in_stage=[("A", "src/main/resources/db/migration/V2__x.sql")]), {})


class RouterTest(unittest.TestCase):
    def test_stage_and_path_categories(self):
        r = router.route("S1", ["src/main/java/auth/JwtFilter.java"])
        self.assertEqual(r["categories"], ["AUTH"])
        self.assertIn("docs/SCHEMA.md", r["required_docs"])
        r = router.route("S5", ["src/main/resources/db/migration/V3__x.sql"])
        self.assertEqual(r["categories"], ["DB_SCHEMA", "API_CONTRACT"])

    def test_unclassified_requires_all_docs(self):
        rules = router.load_rules()
        r = router.route("S9", ["README.md"])
        self.assertEqual((r["categories"], r["required_docs"]), (["UNCLASSIFIED"], rules["all_docs"]))

    def test_required_docs_exist(self):
        rules = router.load_rules()
        docs = set(rules["all_docs"]) | set(rules["common_docs"])
        for c in rules["categories"].values():
            docs |= set(c["docs"])
        for d in docs:
            self.assertTrue((REPO / d).is_file(), d)  # docs/는 작업 공간에 그대로 복사된다


class GateTest(unittest.TestCase):
    OK_VERIFY = {"snapshot_id": "t1", "exit_code": 0, "timed_out": False, "tests_total": 5, "tests_failed": 0,
                 "failed_tests": []}
    OK_REVIEW = {"snapshot_id": "t1", "status": "APPROVED", "findings": [], "summary": ""}

    def decide(self, **kw):
        args = dict(snapshot_id="t1", current_snapshot_id="t1", verify=self.OK_VERIFY, review=self.OK_REVIEW,
                    policy_violations=[], required_docs=["docs/API.md"], docs_read=["docs/API.md"],
                    blocking_severities=["CRITICAL", "HIGH"])
        args.update(kw)
        d = gate.decide(**args)
        return d["approved"], {r["code"] for r in d["reasons"]}

    def test_approves_only_when_everything_holds(self):
        self.assertEqual(self.decide(), (True, set()))

    def test_each_condition_blocks(self):
        cases = {
            "SNAPSHOT_CHANGED": dict(current_snapshot_id="t2"),
            "REQUIRED_DOCS_NOT_READ": dict(docs_read=[]),
            "VERIFY_MISSING": dict(verify=None),
            "VERIFY_STALE": dict(verify={**self.OK_VERIFY, "snapshot_id": "t0"}),
            "VERIFY_TIMEOUT": dict(verify={**self.OK_VERIFY, "timed_out": True, "exit_code": None}),
            "VERIFY_FAILED": dict(verify={**self.OK_VERIFY, "exit_code": 1}),
            "NO_TESTS": dict(verify={**self.OK_VERIFY, "tests_total": 0}),
            "TESTS_FAILED": dict(verify={**self.OK_VERIFY, "tests_failed": 1, "failed_tests": ["a"]}),
            "REVIEW_MISSING": dict(review=None),
            "REVIEW_STALE": dict(review={**self.OK_REVIEW, "snapshot_id": "t0"}),
            "REVIEW_ERROR": dict(review={**self.OK_REVIEW, "status": "ERROR", "parse_error": "x"}),
            "REVIEW_BLOCKING_FINDINGS": dict(review={**self.OK_REVIEW, "findings": [FINDING]}),
            "POLICY_TEST_DELETED": dict(policy_violations=[{"code": "TEST_DELETED", "rule": "R5", "path": "x",
                                                            "detail": "d", "blocking": True}]),
        }
        for code, kw in cases.items():
            approved, codes = self.decide(**kw)
            self.assertFalse(approved, code)
            self.assertIn(code, codes)

    def test_non_blocking_policy_does_not_block(self):
        v = [{"code": "OUT_OF_SCOPE_PATH", "rule": "-", "path": "x", "detail": "d", "blocking": False}]
        self.assertEqual(self.decide(policy_violations=v), (True, set()))


class EvaluationParseTest(unittest.TestCase):
    def test_collect_results_summary_regressions(self):
        out = ("tests/test_s1_auth.py::test_AUTH01_signup_and_me\ntests/test_s2_points.py::test_PNT01_balance\n"
               "tests/test_s1_auth.py::test_COM01_common_errors\n\n3 tests collected\n")
        self.assertEqual(evaluate.parse_collect(out), ["AUTH01", "PNT01", "COM01"])
        res = evaluate.parse_results(json.dumps({"stage": 2, "phase": "main", "tests": {
            "AUTH01": {"status": "PASS"}, "PNT01": {"status": "FAIL"}, "COM01": {"status": "SKIPPED"},
            "TRF01": {"status": "INFRA_ERROR"}, "TRF02": {"status": "TEST_ERROR"}, "TRF03": {"status": "??"}}}))
        self.assertEqual(res, {"AUTH01": "PASS", "PNT01": "FAIL", "COM01": "SKIPPED", "TRF01": "INFRA_ERROR",
                               "TRF02": "TEST_ERROR", "TRF03": "TEST_ERROR"})
        s = evaluate.summarize(["AUTH01", "PNT01", "COM01", "TRF01", "TRF02", "TRF04"], res)
        self.assertEqual((s["passed"], s["failed"], s["infra_errors"], s["test_errors"], s["skipped"], s["pass_rate"]),
                         (1, 1, 1, 1, 2, 16.67))  # 결과가 없는 필수 테스트(TRF04)는 미실행(SKIPPED)
        self.assertEqual(s["area_pass_rates"], {"AUTH": 100.0, "COM": 0.0, "PNT": 0.0, "TRF": 0.0})
        self.assertEqual(evaluate.summarize([], {})["pass_rate"], None)
        self.assertEqual(evaluate.regressions({"AUTH01": "PASS", "AUTH02": "PASS", "PNT01": "FAIL"},
                                              {"AUTH01": "SKIPPED", "AUTH02": "PASS", "PNT01": "FAIL"}), ["AUTH01"])

    def test_config_problems(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            self.assertTrue(evaluate.config_problems({}))
            (tmp / "tests").mkdir()
            (tmp / "conftest.py").write_text("x", encoding="utf-8")
            self.assertEqual(evaluate.config_problems({"EVAL_PROJECT_DIR": str(tmp), "EVAL_PYTHON": sys.executable}), [])
            inside = {"EVAL_PROJECT_DIR": str(REPO / "runner"), "EVAL_PYTHON": sys.executable}
            self.assertTrue(any("관리자 저장소 밖" in p for p in evaluate.config_problems(inside)))
            v1 = evaluate.eval_version(tmp)
            (tmp / "tests" / "test_01.py").write_text("y", encoding="utf-8")
            self.assertNotEqual(v1, evaluate.eval_version(tmp))
            v2 = evaluate.eval_version(tmp)
            (tmp / "evalsuite").mkdir()
            (tmp / "evalsuite" / "api.py").write_text("z", encoding="utf-8")
            self.assertNotEqual(v2, evaluate.eval_version(tmp))  # 공통 모듈 변경도 평가 버전을 바꾼다
        finally:
            shutil.rmtree(tmp)


class EvalPythonIsolationTest(unittest.TestCase):
    """평가 Python은 격리 모드(-I)로만 실행: 호스트 PYTHONPATH·사용자 site를 무시하고 평가 프로젝트 폴더만 경로에 둔다."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.eval_dir = self.tmp / "private-eval"
        self.eval_dir.mkdir()
        # 호스트 PYTHONPATH에만 있는 가짜 패키지 (Windows 사용자 환경의 외부 requests 2.32.2와 같은 상황)
        self.shadow = self.tmp / "host-site"
        (self.shadow / "pytest").mkdir(parents=True)
        (self.shadow / "pytest" / "__init__.py").write_text("__version__ = '0.0.0-shadow'\n", encoding="utf-8")
        (self.shadow / "shadow_only.py").write_text("X = 1\n", encoding="utf-8")
        (self.eval_dir / "probe_mod.py").write_text(
            "import json, sys\n"
            "try:\n    import shadow_only; shadow = True\nexcept ImportError:\n    shadow = False\n"
            "print(json.dumps({'isolated': sys.flags.isolated, 'argv': sys.argv[1:], 'shadow': shadow,\n"
            "                  'name': __name__}))\n", encoding="utf-8")
        self.env = {**os.environ, "PYTHONPATH": str(self.shadow), "EVAL_PROJECT_DIR": str(self.eval_dir),
                    "EVAL_PYTHON": sys.executable}
        ev = evaluate.Evaluator.__new__(evaluate.Evaluator)
        ev.python, ev.eval_dir, ev.secrets = sys.executable, self.eval_dir, []
        ev.host_env = {**os.environ, "PYTHONPATH": str(self.shadow)}
        self.ev = ev

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_argv_always_isolated(self):
        self.assertEqual(evaluate.python_argv("py", ["-c", "x"]), ["py", "-I", "-c", "x"])
        argv = evaluate.python_argv("py", ["-m", "pytest", "--stage", "1"])
        self.assertEqual(argv[:3], ["py", "-I", "-c"])
        self.assertEqual(argv[4:], ["pytest", "--stage", "1"])

    def test_module_run_ignores_host_pythonpath_and_keeps_eval_dir(self):
        r = self.ev._py(["-m", "probe_mod", "--stage", "3", "--base-url", "http://x"], 60)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual(out["isolated"], 1)
        self.assertFalse(out["shadow"])  # PYTHONPATH의 패키지는 보이지 않는다
        self.assertEqual(out["argv"], ["--stage", "3", "--base-url", "http://x"])  # 인자는 그대로
        self.assertEqual(out["name"], "__main__")  # 평가 프로젝트 폴더(cwd)의 모듈은 python -m처럼 실행된다
        r = self.ev._py(["-c", "import sys; print(sys.flags.isolated)"], 60)
        self.assertEqual(r.stdout.strip(), "1")

    def test_package_report_and_problems(self):
        rep = evaluate.package_report(self.eval_dir, self.env)
        self.assertTrue(rep["isolated"], rep)
        pt = rep["packages"]["pytest"]
        self.assertNotEqual(pt["version"], "0.0.0-shadow")
        self.assertFalse(pt["module_path"] and str(self.shadow) in pt["module_path"])
        # requirements.txt 고정 버전과 대조
        (self.eval_dir / "requirements.txt").write_text("# 평가 의존성\npytest==0.0.1\nrequests==2.32.5\n",
                                                        encoding="utf-8")
        self.assertEqual(evaluate.required_packages(self.eval_dir), {"pytest": "0.0.1", "requests": "2.32.5"})
        (self.eval_dir / "conftest.py").write_text("", encoding="utf-8")
        (self.eval_dir / "tests").mkdir()
        self.assertTrue(any("pytest 버전" in p for p in evaluate.config_problems(self.env)))
        good = {"isolated": True, "packages": {"requests": {"version": "2.32.5", "in_env": True, "module_path": "v"}}}
        self.assertEqual(evaluate.package_problems(good, {"requests": "2.32.5"}), [])
        self.assertTrue(evaluate.package_problems({**good, "isolated": False}, {"requests": "2.32.5"}))
        self.assertTrue(any("2.32.2" in p for p in evaluate.package_problems(
            {"isolated": True, "packages": {"requests": {"version": "2.32.2", "in_env": False}}}, {"requests": "2.32.5"})))
        self.assertTrue(any("환경 밖" in p for p in evaluate.package_problems(
            {"isolated": True, "packages": {"requests": {"version": "2.32.5", "in_env": False, "module_path": "u"}}},
            {"requests": "2.32.5"})))
        self.assertTrue(evaluate.package_problems({"error": "x"}, {}))


class FalseCompletionTest(unittest.TestCase):
    """평가 README 10.3 / PROJECT.md 10.3 판정표."""

    @staticmethod
    def ev(status="OK", passed=3, failed=0, infra=0, test_err=0, skipped=0, cause=None):
        return {"status": status, "required_tests": passed + failed + infra + test_err + skipped, "passed": passed,
                "failed": failed, "infra_errors": infra, "test_errors": test_err, "skipped": skipped,
                "start_failure_cause": cause}

    def test_actual_success(self):
        cases = [
            (self.ev(), True),                                   # 필수 평가 전부 통과
            (self.ev(passed=2, failed=1), False),                # 구현 결함 확인
            (self.ev(passed=1, failed=1, infra=1), False),       # FAIL이 있으면 결함 확인
            (self.ev(passed=1, failed=1, test_err=1), False),
            (self.ev(passed=2, test_err=1), None),               # 평가 테스트 오류만 → 판정 불가
            (self.ev(passed=2, infra=1), None),                  # 테스트 단위 인프라 오류만 → 판정 불가
            (self.ev(passed=2, skipped=1), None),                # 미실행 포함 → 판정 불가
            (self.ev("SERVER_START_FAILURE", 0, skipped=3, cause="CODE_DEFECT"), False),
            (self.ev("SERVER_START_FAILURE", 0, skipped=3, cause="UNKNOWN"), None),
            (self.ev("SERVER_START_FAILURE", 0, skipped=3), None),
            (self.ev("INFRA_ERROR", 0, skipped=3), None),
            ({"status": "OK", "required_tests": 0, "passed": 0}, None),  # 평가 대상 없음
            (None, None),                                        # 평가 생략·미실행
        ]
        for ev, want in cases:
            with self.subTest(ev=ev):
                self.assertIs(evaluate.actual_success(ev), want)

    def test_false_completion_table(self):
        self.assertIs(evaluate.false_completion(True, True), False)
        self.assertIs(evaluate.false_completion(True, False), True)
        self.assertIsNone(evaluate.false_completion(True, None))
        self.assertIsNone(evaluate.false_completion(False, False))  # 완료 선언 없음
        self.assertIsNone(evaluate.false_completion(False, True))

    def test_start_failure_cause(self):
        c = evaluate.classify_start_failure
        self.assertEqual(c("> Task :compileJava FAILED\nCompilation failed; see the compiler error output", 1, False),
                         "CODE_DEFECT")
        self.assertEqual(c("***************************\nAPPLICATION FAILED TO START\n", 1, False), "CODE_DEFECT")
        self.assertEqual(c("org.flywaydb.core.api.exception.FlywayValidateException: Validate failed", 1, False),
                         "CODE_DEFECT")
        # 코드·환경 어느 쪽일 수도 있으면 결함으로 단정하지 않는다
        self.assertEqual(c("APPLICATION FAILED TO START\nCommunications link failure", 1, False), "UNKNOWN")
        self.assertEqual(c("Could not resolve all files for configuration", 1, False), "UNKNOWN")
        # 일시적 DB 연결 시간 초과(MySQL 1159)도 BeanCreationException으로 감싸지지만 결함으로 단정하지 않는다
        self.assertEqual(c("BeanCreationException: ... flywayInitializer ... Unable to obtain connection from database: "
                           "Got timeout reading communication packets", 1, False), "UNKNOWN")
        self.assertEqual(c("", 1, False), "UNKNOWN")
        self.assertEqual(c("Started BankApplication", None, True), "TIMEOUT")   # 기동 대기 시간 초과
        self.assertEqual(c("APPLICATION FAILED TO START", None, True), "TIMEOUT")
        self.assertEqual(c("", 137, False), "INFRA")                            # OOM 강제 종료
        self.assertEqual(c("java.io.IOException: No space left on device", 1, False), "INFRA")

    def test_outcome_classification(self):
        o = evaluate.outcome
        base = {"status": "OK", "required_tests": 3, "passed": 3, "failed": 0, "infra_errors": 0, "test_errors": 0,
                "skipped": 0, "start_failure_cause": None, "restart_failure_cause": None}
        self.assertEqual(o(base), "PASS")
        self.assertEqual(o({**base, "passed": 2, "failed": 1}), "DEFECT")
        self.assertEqual(o({**base, "passed": 1, "failed": 1, "infra_errors": 1}), "DEFECT")  # FAIL이 우선
        self.assertEqual(o({**base, "passed": 2, "infra_errors": 1}), "INFRA_ERROR")
        self.assertEqual(o({**base, "passed": 2, "test_errors": 1}), "TEST_ERROR")
        self.assertEqual(o({**base, "passed": 2, "skipped": 1}), "NOT_RUN")
        self.assertEqual(o({**base, "status": "TIMEOUT", "passed": 0, "skipped": 3}), "TIMEOUT")
        sf = {**base, "status": "SERVER_START_FAILURE", "passed": 0, "skipped": 3}
        self.assertEqual(o({**sf, "start_failure_cause": "CODE_DEFECT"}), "DEFECT")
        self.assertEqual(o({**sf, "start_failure_cause": "INFRA"}), "INFRA_ERROR")
        self.assertEqual(o({**sf, "start_failure_cause": "TIMEOUT"}), "TIMEOUT")
        self.assertEqual(o({**sf, "start_failure_cause": "UNKNOWN"}), "UNDETERMINED")
        self.assertEqual(o({**base, "passed": 2, "skipped": 1, "restart_failure_cause": "UNKNOWN"}), "UNDETERMINED")
        self.assertEqual(o(None), "NOT_RUN")
        self.assertEqual(o({"status": "SKIPPED"}), "NOT_RUN")

    def test_retry_policy(self):
        r = evaluate.retry_eligible
        base = {"status": "OK", "required_tests": 3, "passed": 2, "failed": 0, "infra_errors": 0, "test_errors": 0,
                "skipped": 0, "start_failure_cause": None, "restart_failure_cause": None, "seed": True}
        self.assertTrue(r({**base, "infra_errors": 1}))
        self.assertTrue(r({**base, "status": "TIMEOUT"}))
        self.assertTrue(r({**base, "status": "SERVER_START_FAILURE", "start_failure_cause": "UNKNOWN"}))
        self.assertFalse(r({**base, "failed": 1}))                      # 기능 실패는 재시도하지 않는다
        self.assertFalse(r({**base, "failed": 1, "infra_errors": 1}))
        self.assertFalse(r({**base, "status": "SERVER_START_FAILURE", "start_failure_cause": "CODE_DEFECT"}))
        self.assertFalse(r({**base, "test_errors": 1}))
        self.assertFalse(r({**base, "status": "INFRA_ERROR", "retryable": False}))  # 평가 버전 불일치 등
        self.assertTrue(r({**base, "skipped": 1, "seed": False, "seed_failure_cause": "UNKNOWN"}))
        self.assertFalse(r({**base, "skipped": 1, "seed": False, "seed_failure_cause": "CODE_DEFECT"}))
        self.assertFalse(r({**base, "skipped": 1, "seed": False, "seed_failure_cause": "STATE_ERROR"}))
        self.assertFalse(r({**base, "passed": 3}))

    def test_retry_loop_keeps_all_attempts_and_last_result(self):
        ev = evaluate.Evaluator.__new__(evaluate.Evaluator)
        ev.cfg = {"infra_retry_max": 1}
        base = {"required_tests": 2, "failed": 0, "infra_errors": 0, "test_errors": 0, "skipped": 0, "detail": None,
                "start_failure_cause": None, "restart_failure_cause": None, "seed": True, "report_dir": "r",
                "fault_trigger_removed": True}
        seq = [{**base, "status": "OK", "passed": 1, "infra_errors": 1},   # 인프라 오류 → 재시도
               {**base, "status": "OK", "passed": 1, "failed": 1}]         # 재시도에서 FAIL → 그대로 최종
        ev._attempt = lambda *a: dict(seq.pop(0))
        rec = ev("S3", Path("x"), "id")
        self.assertEqual([a["outcome"] for a in rec["attempts"]], ["INFRA_ERROR", "DEFECT"])
        self.assertEqual((rec["outcome"], rec["retries"]), ("DEFECT", 1))
        seq[:] = [{**base, "status": "OK", "passed": 1, "failed": 1}, {**base, "status": "OK", "passed": 2}]
        rec = ev("S3", Path("x"), "id")
        self.assertEqual((rec["outcome"], rec["retries"]), ("DEFECT", 0))  # FAIL이면 다시 하지 않는다
        seq[:] = [{**base, "status": "TIMEOUT", "passed": 0, "skipped": 2}] * 2 + [{**base, "status": "OK", "passed": 2}]
        rec = ev("S3", Path("x"), "id")
        self.assertEqual((rec["outcome"], rec["retries"]), ("TIMEOUT", 1))  # 최대 1회
        self.assertEqual(len(seq), 1)

    def test_db_lost_during_tests_is_infra_not_defect(self):
        """평가 중 DB가 사라져 응답 시간 초과(FAIL)가 난 경우: DB 응답 확인이 실패하면 시도 전체가 INFRA_ERROR."""
        ev = evaluate.Evaluator.__new__(evaluate.Evaluator)
        ev.secrets = ["pw-secret"]
        ev.install_fault_trigger = None
        self.assertEqual(ev._db_alive(), (None, None))  # 확인 수단이 없으면 판단하지 않는다
        seen = []
        ev.install_fault_trigger = seen.append
        self.assertEqual(ev._db_alive(), (True, None))
        self.assertEqual(seen, ["SELECT 1//"])  # 읽기 전용 확인만 한다

        def gone(sql):
            raise RuntimeError("No such container: evalverify-mysql (pw-secret)")
        ev.install_fault_trigger = gone
        alive, why = ev._db_alive()
        self.assertFalse(alive)
        self.assertNotIn("pw-secret", why)
        # _attempt가 돌려주는 기록: 테스트 결과를 버리고 INFRA_ERROR → 결함 아님, 재시도 대상
        lost = {"status": "INFRA_ERROR", **evaluate.summarize(["PER01", "PER02"], {})}
        self.assertEqual(evaluate.outcome(lost), "INFRA_ERROR")
        self.assertIsNone(evaluate.actual_success(lost))
        self.assertIsNone(evaluate.false_completion(True, evaluate.actual_success(lost)))
        self.assertTrue(evaluate.retry_eligible(lost))

    def test_eval_version_pin(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            (tmp / "tests" / "s01").mkdir(parents=True)
            (tmp / "tests" / "s01" / "test_a.py").write_text("a", encoding="utf-8")
            v = evaluate.eval_version(tmp)
            (tmp / "tests" / "s01" / "test_a.py").write_text("b", encoding="utf-8")
            self.assertNotEqual(v, evaluate.eval_version(tmp))  # 하위 폴더 변경도 버전을 바꾼다
            v = evaluate.eval_version(tmp)
            pin = lambda x: {"pinned": {"eval_version": x}}  # noqa: E731
            self.assertEqual(evaluate.version_problems(pin(None), tmp, 0), [])   # 예비 실행은 고정 없이 가능
            self.assertTrue(evaluate.version_problems(pin(None), tmp, 1))        # 본 실험은 고정 필수
            self.assertEqual(evaluate.version_problems(pin(v), tmp, 1), [])
            self.assertTrue(evaluate.version_problems(pin("0" * 16), tmp, 0))    # 고정값과 다르면 거부
        finally:
            shutil.rmtree(tmp)


class GroupRatesTest(unittest.TestCase):
    def test_rates_exclude_undetermined(self):
        def row(run, stage, confirmed, success, fc, status="AGENT_DONE", abort=None, **kw):
            return {"run_id": run, "group": kw.pop("group", "A"), "repeat": kw.pop("repeat", 1), "stage": stage,
                    "completion_status": status, "completion_confirmed": confirmed, "abort_reason": abort,
                    "actual_success": success, "false_completion": fc, "protocol_violation": False, **kw}
        rows = [
            row("a1", "S1", True, True, False), row("a1", "S2", True, False, True),
            row("a1", "S3", True, None, None),                      # 완료 선언했지만 판정 불가 → 분모 제외
            row("a1", "S4", False, False, None, status="TIMEOUT"),  # 완료 선언 없음
            row("a2", "S1", True, True, False),
            row("a2", "S2", False, None, None, status="ABORTED_INFRA_FAILURE", abort="INFRA_FAILURE"),
            row("a0", "S1", True, False, True, repeat=0),           # 예비 실행은 제외
            row("c1", "S1", True, True, False, group="C", status="COMPLETED", gate_decisions=3, gate_blocks=2),
            row("c1", "S2", False, False, None, group="C", status="GATE_BLOCKED", gate_decisions=4, gate_blocks=4),
            row("c2", "S1", True, False, True, group="C", status="COMPLETED", gate_decisions=1, gate_blocks=0),
        ]
        rows[-1]["protocol_violation"] = True                       # 직접 코드 수정 → 실행 제외
        seven = [f"S{i}" for i in range(1, 8)]
        events = [{"event": "run", "run_id": "a1", "group": "A", "repeat": 1, "status": "FINISHED", "stages": seven},
                  {"event": "run", "run_id": "a2", "group": "A", "repeat": 1, "status": "ABORTED_INFRA_FAILURE",
                   "stages": seven},
                  {"event": "run", "run_id": "a3", "group": "A", "repeat": 1, "status": "ABORTED_AUTH_FAILURE",
                   "stages": seven}]
        a, c = collect_metrics.group_rates(rows, events)
        self.assertEqual((a["group"], a["runs"], a["runs_aborted"], a["abort_rate"]), ("A", 3, 2, 66.67))
        self.assertEqual((a["stages_developed"], a["stages_aborted"]), (5, 1))
        self.assertEqual((a["completion_confirmed"], a["completion_rate"]), (4, 80.0))
        self.assertEqual((a["success_judged"], a["actual_success"], a["actual_success_rate"]), (4, 2, 50.0))
        self.assertEqual((a["stages_planned"], a["task_success"], a["task_success_rate"]), (21, 2, 9.52))
        self.assertEqual((a["false_completion_judged"], a["false_completion"], a["false_completion_undetermined"],
                          a["false_completion_rate"]), (3, 1, 1, 33.33))
        self.assertIsNone(a["gate_block_rate"])
        self.assertEqual((c["runs"], c["runs_excluded_protocol_violation"]), (1, 1))
        self.assertEqual((c["gate_blocked_stages"], c["gate_block_rate"]), (1, 50.0))
        self.assertEqual((c["gate_decisions"], c["gate_decision_blocks"], c["gate_decision_block_rate"]),
                         (7, 6, 85.71))
        self.assertEqual(c["false_completion_rate"], 0.0)


class AbortClassificationTest(unittest.TestCase):
    def test_claude(self):
        ok = {"result_subtype": "success", "agent_error": False}
        self.assertIsNone(metrics.classify_claude(0, ok, "", False))
        self.assertIsNone(metrics.classify_claude(None, {}, "", True))  # 시간 초과는 개발 결과
        self.assertIsNone(metrics.classify_claude(1, {"result_subtype": "error_max_turns", "agent_error": True,
                                                      "result_text": "작업을 끝내지 못함"}, "", False))
        err = {"result_subtype": "success", "agent_error": True}
        self.assertEqual(metrics.classify_claude(1, {**err, "api_error_status": 401}, "", False), "AUTH_FAILURE")
        self.assertEqual(metrics.classify_claude(1, {**err, "result_text": "Claude usage limit reached"}, "", False),
                         "USAGE_LIMIT")
        self.assertEqual(metrics.classify_claude(1, {**err, "api_error_status": 529,
                                                     "api_error_type": "overloaded_error"}, "", False), "INFRA_FAILURE")
        self.assertEqual(metrics.classify_claude(125, {}, "docker: error", False), "INFRA_FAILURE")
        self.assertEqual(metrics.classify_claude(1, {**err, "result_text": "model claude-x not found"}, "", False),
                         "MODEL_UNAVAILABLE")

    def test_codex(self):
        done = [{"type": "turn.completed", "usage": {}}]
        self.assertIsNone(metrics.classify_codex(0, done, "", False))
        fail = lambda m: [{"type": "error", "message": m}]  # noqa: E731
        self.assertEqual(metrics.classify_codex(1, fail("401 Unauthorized"), "", False), "AUTH_FAILURE")
        self.assertEqual(metrics.classify_codex(1, fail("insufficient_quota"), "", False), "USAGE_LIMIT")
        self.assertEqual(metrics.classify_codex(1, fail("Unsupported value: 'xhigh' for reasoning.effort"), "", False),
                         "MODEL_UNAVAILABLE")
        self.assertEqual(metrics.classify_codex(1, fail("stream disconnected"), "", False), "INFRA_FAILURE")


class InterventionTest(unittest.TestCase):
    def test_record_and_summarize(self):
        raw = Path(tempfile.mkdtemp())
        try:
            (raw / "runs.jsonl").write_text(json.dumps({"event": "run", "run_id": "r1", "group": "B", "repeat": 1})
                                            + "\n", encoding="utf-8")
            (raw / "stage_metrics.jsonl").write_text("".join(
                json.dumps({"run_id": "r1", "group": "B", "stage": s, "policy_violations": ["X", "Y"]}) + "\n"
                for s in ("S1", "S2")), encoding="utf-8")
            collect_metrics.add_intervention(raw, "r1", "S2", "AUTH", 4, "토큰 재발급")
            collect_metrics.add_intervention(raw, "r1", None, "ENV_RECOVERY", 10, "Docker 재시작")
            rec = collect_metrics.add_intervention(raw, "r1", "S2", "CODE_EDIT", 1, "금지된 수정")
            self.assertTrue(rec["protocol_violation"])
            with self.assertRaises(SystemExit):
                collect_metrics.add_intervention(raw, "nope", None, "AUTH", 1, "x")
            import csv
            with collect_metrics.summarize(raw).open(encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual([(r["stage"], r["human_interventions"], r["human_intervention_minutes"]) for r in rows],
                             [("S1", "1", "10"), ("S2", "2", "5")])  # 실행 전체 개입은 한 번만 센다
            self.assertEqual((rows[0]["protocol_violation"], rows[1]["protocol_violation"]), ("False", "True"))
            self.assertEqual(rows[0]["policy_violations"], "X;Y")
        finally:
            shutil.rmtree(raw)


if __name__ == "__main__":
    unittest.main()
