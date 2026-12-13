"""USAGE_LIMIT 일시 중단과 체크포인트 기반 재개 테스트 (가짜 Claude·Codex·check·평가·DB, 실제 AI 호출 없음).

실행: python3 -m unittest discover -s runner/tests -p test_resume.py
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "runner"))
sys.path.insert(0, str(REPO / "sandbox"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import checkpoint as ckp  # noqa: E402
import collect_metrics  # noqa: E402
import stages  # noqa: E402
import test_measurement as tm  # noqa: E402  (모듈로만 가져온다: 그 테스트를 여기서 다시 돌리지 않는다)

LIMIT = (429, "rate_limit_error", "You've hit your 5-hour limit · resets 11:30am (UTC)")
FAKE_WALL_S = 41.6  # 가짜 Claude 호출 시간


def partial_changes(test):
    """중단된 호출이 남긴 부분 변경: 추적 파일 수정·삭제, 미추적 파일, .git 변경, DB 스키마·데이터 변경."""
    def edit(ws: Path):
        (ws / "README.md").write_text("half-written by interrupted call\n", encoding="utf-8")
        (ws / "docs" / "API.md").unlink()
        (ws / "src" / "main" / "java" / "Partial.java").write_text("class Partial {\n", encoding="utf-8")
        (ws / "build").mkdir(exist_ok=True)
        (ws / "build" / "out.bin").write_bytes(b"\x00partial")
        (ws / ".git" / "PARTIAL_MARK").write_text("x", encoding="utf-8")
        test.fake_dbs[(test.group, "dev")] = "-- dev: CREATE TABLE partial (id INT); INSERT 1\n"
        test.fake_dbs[(test.group, "test")] = "-- test: rows from an interrupted gradle check\n"
    return edit


def expect_clean_start(test, before: dict):
    """재시도 직전 작업 공간·DB가 체크포인트(중단된 호출 직전)와 같은지 확인하고, 이번 호출의 변경을 만든다."""
    def edit(ws: Path):
        test.seen_on_retry = {"manifest": ckp.manifest(ws), "dbs": dict(test.fake_dbs)}
        (ws / "src" / "main" / "java" / "Retry.java").write_text("class Retry {}\n", encoding="utf-8")
    return edit


class ResumeTest(tm.StageRunTest):
    def setUp(self):
        super().setUp()
        self.fake_dbs = {("C", "dev"): "-- other group, must not change\n"}

    # ---- 도우미

    def cp_root(self) -> Path:
        return self.tmp / "checkpoints"

    def state(self, run_id="abc123") -> dict:
        return ckp.read_sealed(self.cp_root() / run_id / "state.json")

    def calls_of(self, kind):
        return [c for c in self.calls if c[0] == kind]

    def assert_no_duplicate_logs(self):
        calls = self.read("agent_calls.jsonl")
        ids = [c.get("physical_attempt_id") for c in calls]
        self.assertEqual(len(ids), len(set(ids)), ids)  # 재생한 호출은 다시 기록하지 않는다
        for name, key in (("review_findings.jsonl", "finding_id"), ("stage_metrics.jsonl", "stage")):
            rows = [r[key] for r in self.read(name)]
            self.assertEqual(len(rows), len(set(rows)), name)
        g = [(r["stage"], r["phase"], r["snapshot_id"], r["fixes_used"]) for r in self.read("gate_decisions.jsonl")]
        self.assertEqual(len(g), len(set(g)))
        v = [(r["stage"], r["kind"], r["n"]) for r in self.read("verifications.jsonl")]
        self.assertEqual(len(v), len(set(v)))

    # ---- 최초 구현 도중

    def test_pause_in_initial_code_restores_partial_changes_and_resumes(self):
        self.group = "A"
        self.agent_plan = [{"error": LIMIT, "edit": partial_changes(self)}, {"edit": expect_clean_start(self, {})}]
        rc = self.run_group("A", ("S1", "S2"))
        self.assertEqual(rc, stages.EXIT_PAUSED)
        # 일시 중단: 단계 결과(stage_metrics)를 쓰지 않고, 실행 상태·원인·초기화 시각을 남긴다
        self.assertEqual(self.read("stage_metrics.jsonl"), [])
        run = self.read("runs.jsonl")[-1]
        self.assertEqual(run["status"], "PAUSED_USAGE_LIMIT")
        self.assertEqual((run["paused_stage"], run["stages_not_run"]), ("S1", ["S1", "S2"]))
        self.assertIn("resets 11:30am (UTC)", run["usage_reset_text"])
        self.assertTrue(run["usage_reset_at"].endswith("11:30:00+00:00"))
        self.assertIn("--resume abc123", run["resume_command"])
        paused = self.read("agent_calls.jsonl")[-1]
        self.assertEqual((paused["status"], paused["physical_attempt_id"]), ("PAUSED_USAGE_LIMIT", "abc123-S1-claude-1-a1"))
        st = self.state()
        self.assertEqual(st["status"], "PAUSED_USAGE_LIMIT")
        ch = st["pauses"][0]["interrupted"]
        self.assertIn("README.md", ch["workspace_changes"]["modified"])
        self.assertIn("docs/API.md", ch["workspace_changes"]["deleted"])
        self.assertIn("src/main/java/Partial.java", ch["workspace_changes"]["added"])
        self.assertIn(".git/PARTIAL_MARK", ch["workspace_changes"]["added"])
        self.assertEqual(ch["db_changed"], {"dev": True, "test": True})
        # 실행이 끝나지 않았으므로 어느 비율에도 넣지 않는다
        rates = collect_metrics.group_rates([], self.read("runs.jsonl"), min_repeat=0)
        self.assertEqual((rates[0]["runs"], rates[0]["runs_in_progress"], rates[0]["runs_aborted"]), (0, 1, 0))

        rc = self.resume(minutes=3)
        self.assertEqual(rc, 0)
        # 재시도는 체크포인트(호출 직전) 상태에서 시작: 부분 변경·미추적 파일·삭제·.git·DB가 모두 되돌려졌다
        seen = self.seen_on_retry["manifest"]
        self.assertEqual((self.ws / "README.md").read_text(encoding="utf-8"), "base README.md\n")
        self.assertIn("docs/API.md", seen)
        self.assertNotIn("src/main/java/Partial.java", seen)
        self.assertNotIn("build/out.bin", seen)
        self.assertNotIn(".git/PARTIAL_MARK", seen)
        self.assertEqual(self.seen_on_retry["dbs"][("A", "dev")], "-- A dev empty\n")
        self.assertEqual(self.seen_on_retry["dbs"][("A", "test")], "-- A test empty\n")
        self.assertEqual(self.fake_dbs[("C", "dev")], "-- other group, must not change\n")  # 다른 실험군 DB
        self.assertTrue(all(g == "A" for g, _ in self.restored))
        # 남은 시간 예산만 허용(1800 - 이전 시도), 같은 논리 호출의 두 번째 물리 호출
        self.assertEqual(self.timeouts[:2], [1800, round(1800 - FAKE_WALL_S, 3)])
        calls = [c for c in self.read("agent_calls.jsonl") if c["stage"] == "S1"]
        self.assertEqual([c["physical_attempt_id"] for c in calls], ["abc123-S1-claude-1-a1", "abc123-S1-claude-1-a2"])
        self.assertEqual({c["call_id"] for c in calls}, {"abc123-S1-claude-1"})
        self.assertEqual(calls[1]["resumed_from_call_id"], "abc123-S1-claude-1-a1")
        self.assertTrue((self.results / "runs" / "abc123" / "S1" / "claude-1.stream.jsonl").is_file())  # 원본 보존
        self.assertTrue((self.results / "runs" / "abc123" / "S1" / "claude-1.r2.stream.jsonl").is_file())
        m = self.read("stage_metrics.jsonl")
        self.assertEqual([x["stage"] for x in m], ["S1", "S2"])
        s1 = m[0]
        self.assertEqual((s1["completion_status"], s1["pause_count"], s1["resume_count"]), ("AGENT_DONE", 1, 1))
        self.assertEqual((s1["usage_limit_count"], s1["usage_limit_retry_count"]), (1, 1))
        self.assertEqual((s1["ai_physical_calls"], s1["logical_ai_calls"], s1["claude_calls"]), (2, 1, 1))
        self.assertEqual(s1["claude_tokens"], 2 * 32286)  # 실패한 호출에서 보고된 토큰도 누적
        self.assertEqual((s1["checkpoint_validation_status"], s1["rollback_status"]), ("VERIFIED", "RESTORED_VERIFIED"))
        self.assertEqual(s1["protocol_version"], ckp.PROTOCOL_VERSION)
        self.assertEqual(s1["resumed_from_call_id"], ["abc123-S1-claude-1-a1"])
        self.assertEqual(s1["wall_clock_duration_ms"], s1["active_duration_ms"] + s1["paused_duration_ms"])
        self.assertEqual(s1["total_dev_time_ms"], s1["active_duration_ms"] - s1["checkpoint_time_ms"])
        self.assertEqual(m[1]["pause_count"], 0)
        runs = [r for r in self.read("runs.jsonl") if r.get("run_id") == "abc123"]
        self.assertEqual([r["status"] for r in runs], ["PAUSED_USAGE_LIMIT", "FINISHED"])
        self.assertEqual((runs[1]["segment"], runs[1]["resumed"]), (2, True))
        self.assertEqual(self.state()["status"], "FINISHED")
        iv = self.read("human_interventions.jsonl")
        self.assertEqual((iv[0]["type"], iv[0]["minutes"], iv[0]["stage"]), ("RESUME", 3, "S1"))
        rates = collect_metrics.group_rates([{**x, "repeat": 1} for x in m],
                                            [{**r, "repeat": 1} for r in self.read("runs.jsonl")])
        self.assertEqual((rates[0]["runs"], rates[0]["runs_aborted"], rates[0]["runs_in_progress"]), (1, 0, 0))
        self.assert_no_duplicate_logs()

    # ---- Claude FIX 도중: 수정 횟수 유지

    def test_pause_in_fix_retries_same_fix_without_adding_one(self):
        self.review_plan = [tm.changes()] * 4
        self.agent_plan = [{}, {}, {}, {"error": LIMIT}]  # 최초 작성, FIX 1·2, FIX 3에서 이용 한도
        self.assertEqual(self.run_group("B", ("S1",)), stages.EXIT_PAUSED)
        self.assertEqual(len(self.calls_of("review")), 3)
        paused_prompt = self.prompts[-1]
        cp = ckp.read_sealed(sorted((self.cp_root() / "abc123").glob("cp-*"))[-1] / "checkpoint.json")
        self.assertEqual((cp["fixes_used"], cp["next_call"]["task_type"], cp["next_call"]["n"]), (3, "FIX", 4))
        self.assertEqual([r["status"] for r in cp["reviews"]], ["CHANGES_REQUESTED"] * 3)
        self.assertEqual(self.resume(), 0)
        # 끝난 작성·Review를 다시 하지 않는다: 재시도 1번 + 남은 Review 1번만 실행
        self.assertEqual(len(self.calls_of("agent")), 5)
        self.assertEqual(len(self.calls_of("review")), 4)
        self.assertEqual(self.prompts[-1], paused_prompt)  # 같은 FIX 요청으로 재시도
        m = self.read("stage_metrics.jsonl")[0]
        self.assertEqual((m["completion_status"], m["fix_calls"], m["retry_count"]), ("REVIEW_UNRESOLVED", 3, 3))
        self.assertEqual((m["review_calls"], m["claude_calls"], m["ai_physical_calls"]), (4, 4, 9))
        self.assertEqual(m["findings_total"], 4)
        self.assert_no_duplicate_logs()

    # ---- Codex Review 도중 (사용량을 알 수 없는 시도는 0으로 보지 않는다)

    def test_pause_in_codex_review(self):
        self.review_plan = [("error", "You've hit your usage limit. Your limit resets 6:30am (UTC)."), tm.APPROVED]
        self.assertEqual(self.run_group("B", ("S1",)), stages.EXIT_PAUSED)
        self.assertEqual(self.read("runs.jsonl")[-1]["paused_call"], "abc123-S1-codex-1-a1")
        self.assertEqual(self.resume(), 0)
        self.assertEqual(len(self.calls_of("agent")), 1)  # 최초 작성은 다시 하지 않는다
        self.assertEqual(len(self.calls_of("review")), 2)
        m = self.read("stage_metrics.jsonl")[0]
        self.assertEqual((m["completion_status"], m["usage_limit_count"], m["usage_limit_retry_count"]),
                         ("REVIEW_APPROVED", 1, 1))
        self.assertIsNone(m["codex_tokens"])  # 중단된 Review의 사용량이 보고되지 않았다 → 합계도 모름
        self.assertFalse(m["usage_complete"])
        self.assertEqual(m["usage_unknown_calls"], 1)
        self.assertEqual(m["total_tokens_reported"], 32286 + 21889 + 257)
        self.assert_no_duplicate_logs()

    # ---- C: Harness 검증 전후

    def test_c_pause_after_harness_verify_does_not_rerun_verification_or_gate(self):
        self.check_plan = ["fail", "pass"]
        self.agent_plan = [{}, {"error": LIMIT}]  # Gate 미충족 수정(FIX)에서 이용 한도
        self.assertEqual(self.run_group("C", ("S1",)), stages.EXIT_PAUSED)
        self.assertEqual(len(self.calls_of("check")), 1)
        resets_before = len(self.db_resets)
        self.assertEqual(self.resume(), 0)
        self.assertEqual(len(self.calls_of("check")), 2)  # 검증 #1은 재생, 수정 후 검증 #2만 실행
        self.assertEqual(len(self.db_resets) - resets_before, 1)
        m = self.read("stage_metrics.jsonl")[0]
        self.assertEqual((m["completion_status"], m["harness_verifications"], m["fix_calls"]), ("COMPLETED", 2, 1))
        self.assertEqual(m["gate_decisions"], 2)
        self.assertEqual([g["phase"] for g in self.read("gate_decisions.jsonl")], ["pre_review", "final"])
        self.assert_no_duplicate_logs()

    def test_c_pause_in_review_after_harness_passed(self):
        self.review_plan = [("error", "insufficient_quota: You exceeded your current quota"), tm.APPROVED]
        self.assertEqual(self.run_group("C", ("S1",)), stages.EXIT_PAUSED)
        self.assertEqual(self.resume(), 0)
        self.assertEqual(len(self.calls_of("check")), 1)  # 통과한 Harness 검증을 다시 하지 않는다
        m = self.read("stage_metrics.jsonl")[0]
        self.assertEqual((m["completion_status"], m["pause_count"]), ("COMPLETED", 1))
        self.assert_no_duplicate_logs()

    # ---- 연속 이용 한도: 남은 예산이 계속 줄어든다

    def test_consecutive_usage_limits(self):
        self.agent_plan = [{"error": LIMIT}, {"error": LIMIT}, {}]
        self.assertEqual(self.run_group("A", ("S1",)), stages.EXIT_PAUSED)
        self.assertEqual(self.resume(), stages.EXIT_PAUSED)
        self.assertEqual(self.resume(), 0)
        self.assertEqual(self.timeouts, [1800, round(1800 - FAKE_WALL_S, 3), round(1800 - 2 * FAKE_WALL_S, 3)])
        m = self.read("stage_metrics.jsonl")[0]
        self.assertEqual((m["pause_count"], m["resume_count"], m["usage_limit_count"]), (2, 2, 2))
        self.assertEqual((m["usage_limit_retry_count"], m["ai_physical_calls"]), (1, 3))
        self.assertEqual(m["claude_tokens"], 3 * 32286)
        self.assertEqual([r["status"] for r in self.read("runs.jsonl") if r.get("run_id") == "abc123"],
                         ["PAUSED_USAGE_LIMIT", "PAUSED_USAGE_LIMIT", "FINISHED"])
        self.assert_no_duplicate_logs()

    def test_exhausted_budget_follows_timeout_policy(self):
        self.agent_plan = [{"error": LIMIT}]
        self.assertEqual(self.run_group("A", ("S1",)), stages.EXIT_PAUSED)
        st_path = self.cp_root() / "abc123" / "state.json"
        st = self.state()
        st["attempts"]["abc123-S1-claude-1"][0]["duration_ms"] = 1800 * 1000  # 이전 시도가 예산을 다 씀
        ckp.write_sealed(st_path, st, [])
        self.assertEqual(self.resume(), 0)
        self.assertEqual(len(self.calls_of("agent")), 1)  # AI를 다시 부르지 않는다
        m = self.read("stage_metrics.jsonl")[0]
        self.assertEqual(m["completion_status"], "TIMEOUT")

    # ---- 재개 거부

    def test_corrupt_checkpoint_blocks_resume(self):
        self.agent_plan = [{"error": LIMIT}]
        self.assertEqual(self.run_group("A", ("S1",)), stages.EXIT_PAUSED)
        tar = sorted((self.cp_root() / "abc123").glob("cp-*"))[-1] / "workspace.tar"
        tar.write_bytes(tar.read_bytes()[:-512] + b"\x01" * 512)
        self.assertEqual(self.resume(), 5)
        self.assertEqual(len(self.calls_of("agent")), 1)
        self.assertEqual(self.read("runs.jsonl")[-1]["status"], "RESUME_REFUSED")
        st = self.state()
        self.assertEqual((st["status"], st["resumes"][-1]["checkpoint_validation_status"]), ("PAUSED_USAGE_LIMIT", "CORRUPT"))
        # 실행 상태 파일 자체가 손상되어도 거부
        p = self.cp_root() / "abc123" / "state.json"
        p.write_text(p.read_text(encoding="utf-8").replace("PAUSED_USAGE_LIMIT", "FINISHED", 1), encoding="utf-8")
        self.assertEqual(self.resume(), 5)

    def test_version_or_setting_change_blocks_resume(self):
        self.agent_plan = [{"error": LIMIT}]
        self.assertEqual(self.run_group("A", ("S1",)), stages.EXIT_PAUSED)
        s = json.loads((self.repo / "runner/run_settings.json").read_text(encoding="utf-8"))
        s["claude"]["call_timeout_s"] = 3600
        (self.repo / "runner/run_settings.json").write_text(json.dumps(s), encoding="utf-8")
        self.assertEqual(self.resume(), 5)
        self.assertIn("claude_timeout_s", json.dumps(self.read("runs.jsonl")[-1]["error"], ensure_ascii=False))
        s["claude"]["call_timeout_s"] = 1800
        (self.repo / "runner/run_settings.json").write_text(json.dumps(s), encoding="utf-8")
        (self.prompt_dir / "01-auth.md").write_text("changed\n", encoding="utf-8")  # 확정 프롬프트 변경
        self.assertEqual(self.resume(), 5)
        self.assertEqual(len(self.calls_of("agent")), 1)

    def test_same_run_id_cannot_run_concurrently(self):
        self.agent_plan = [{"error": LIMIT}]
        self.assertEqual(self.run_group("A", ("S1",)), stages.EXIT_PAUSED)
        holder = ckp.RunLock(self.cp_root() / "abc123" / ".lock")
        holder.acquire()
        try:
            self.assertEqual(self.resume(), 5)
            self.assertEqual(len(self.calls_of("agent")), 1)
        finally:
            holder.release()
        self.assertEqual(self.resume(), 0)

    def test_leftover_container_blocks_resume(self):
        self.agent_plan = [{"error": LIMIT}]
        self.assertEqual(self.run_group("A", ("S1",)), stages.EXIT_PAUSED)
        self.assertEqual(self.resume(leftovers=["agent-abc123-s1-1 Up 3 minutes"]), 5)
        self.assertIn("컨테이너", json.dumps(self.read("runs.jsonl")[-1]["error"], ensure_ascii=False))

    def test_only_paused_runs_can_be_resumed(self):
        self.assertEqual(self.run_group("A", ("S1",)), 0)
        self.assertEqual(self.resume(), 5)  # 끝난 실행
        self.assertEqual(self.resume(run_id="nope"), 5)  # 기록 없는 실행

    # ---- 유출 방지와 기존 흐름

    def test_checkpoints_stay_admin_side_and_hold_no_secrets(self):
        self.review_plan = [tm.changes(), tm.APPROVED]
        self.agent_plan = [{}, {"error": LIMIT}]
        self.assertEqual(self.run_group("B", ("S1",)), stages.EXIT_PAUSED)
        self.assertEqual(self.resume(), 0)
        root = self.cp_root()
        self.assertFalse(str(root.resolve()).startswith(str(self.ws_root.resolve())))
        for _, cmd, env in self.calls:  # 어떤 컨테이너에도 체크포인트·평가 경로가 가지 않는다
            joined = " ".join(cmd)
            self.assertNotIn(str(root), joined)
            self.assertNotIn("checkpoint", joined.lower())
            self.assertNotIn(str(self.eval_dir), joined)
        for f in root.rglob("*"):
            if f.is_file() and f.suffix in (".json", ".sql"):
                text = f.read_text(encoding="utf-8")
                for s in self.secrets:
                    self.assertNotIn(s, text, f)
        cp = ckp.read_sealed(sorted((root / "abc123").glob("cp-*"))[-1] / "checkpoint.json")
        self.assertIn("CLAUDE_CODE_OAUTH_TOKEN", cp["env_names"])  # 이름만 남긴다
        # 이전 체크포인트의 큰 보관본은 정리하고 메타데이터는 남긴다
        cps = sorted((root / "abc123").glob("cp-*"))
        self.assertTrue(all((c / "checkpoint.json").is_file() for c in cps))
        self.assertEqual([c.name for c in cps if (c / "workspace.tar").is_file()], [cps[-1].name])

    def test_normal_run_checkpoints_every_ai_call_without_changing_results(self):
        self.review_plan = [tm.changes(), tm.APPROVED]
        self.assertEqual(self.run_group("B", ("S1",)), 0)
        cps = sorted((self.cp_root() / "abc123").glob("cp-*"))
        self.assertEqual([c.name.split("-", 2)[2] for c in cps], ["S1-claude-1", "S1-codex-1", "S1-claude-2", "S1-codex-2"])
        m = self.read("stage_metrics.jsonl")[0]
        self.assertEqual((m["completion_status"], m["pause_count"], m["usage_limit_count"]), ("REVIEW_APPROVED", 0, 0))
        self.assertIsNone(m["checkpoint_validation_status"])
        self.assertEqual(self.state()["status"], "FINISHED")
        self.assertEqual(self.snapshots_taken, 4)


# 가짜 실행 환경만 물려받는다. 기존 단계 흐름 테스트는 test_measurement에서 한 번만 돈다
for _name in [n for n in dir(tm.StageRunTest) if n.startswith("test_") and n not in ResumeTest.__dict__]:
    setattr(ResumeTest, _name, None)


class CheckpointUnitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_explicit_limit_and_reset_time(self):
        self.assertTrue(ckp.explicit_usage_limit_claude({"api_error_status": 429, "result_text": LIMIT[2]}))
        self.assertFalse(ckp.explicit_usage_limit_claude({"api_error_status": 429, "result_text": "Too many requests"}))
        self.assertFalse(ckp.explicit_usage_limit_claude({"api_error_status": 500, "result_text": "overloaded"}))
        self.assertTrue(ckp.explicit_usage_limit_codex(["You've hit your usage limit."]))
        self.assertFalse(ckp.explicit_usage_limit_codex(["stream disconnected: 429 Too Many Requests"]))
        now = datetime(2026, 12, 13, 7, 49, tzinfo=timezone.utc)
        self.assertEqual(ckp.parse_reset(LIMIT[2], now), "2026-12-13T11:30:00+00:00")
        self.assertEqual(ckp.parse_reset("resets 6:30am (UTC)", now), "2026-12-14T06:30:00+00:00")  # 다음 날
        self.assertIsNone(ckp.parse_reset("resets 6:30am (Asia/Seoul)", now))  # 해석하지 않고 원문만 남긴다
        self.assertIsNone(ckp.parse_reset("try later", now))

    def test_sealed_json_detects_tampering_and_refuses_secrets(self):
        p = self.tmp / "s.json"
        ckp.write_sealed(p, {"a": 1}, ["supersecretvalue"])
        self.assertEqual(ckp.read_sealed(p), {"a": 1})
        p.write_text(p.read_text(encoding="utf-8").replace('"a": 1', '"a": 2'), encoding="utf-8")
        with self.assertRaises(ckp.CheckpointError):
            ckp.read_sealed(p)
        with self.assertRaises(ckp.CheckpointError):
            ckp.write_sealed(p, {"token": "xx supersecretvalue"}, ["supersecretvalue"])

    def test_workspace_restore_covers_untracked_deleted_and_symlinks(self):
        ws = self.tmp / "ws"
        (ws / "src").mkdir(parents=True)
        (ws / "src" / "A.java").write_text("a\n", encoding="utf-8")
        (ws / "keep.txt").write_text("k\n", encoding="utf-8")
        if os.name != "nt":
            os.symlink("src/A.java", ws / "link")
            os.chmod(ws / "keep.txt", 0o755)
        man = ckp.manifest(ws)
        ckp.archive_workspace(ws, self.tmp / "w.tar")
        (ws / "keep.txt").unlink()
        (ws / "src" / "A.java").write_text("changed\n", encoding="utf-8")
        (ws / "untracked").mkdir()
        (ws / "untracked" / "x").write_text("x", encoding="utf-8")
        d = ckp.diff_manifest(man, ckp.manifest(ws))
        self.assertEqual((d["deleted"], d["modified"]), (["keep.txt"], ["src/A.java"]))
        self.assertIn("untracked/x", d["added"])
        ckp.restore_workspace(ws, self.tmp / "w.tar", man)
        self.assertEqual(ckp.manifest(ws), man)
        with self.assertRaises(ckp.CheckpointError):
            ckp.restore_workspace(ws, self.tmp / "w.tar", {**man, "missing.txt": {"t": "f"}})

    def test_lock_blocks_second_holder(self):
        a, b = ckp.RunLock(self.tmp / ".lock"), ckp.RunLock(self.tmp / ".lock")
        a.acquire()
        try:
            with self.assertRaises(ckp.CheckpointError):
                b.acquire()
        finally:
            a.release()
        b.acquire()
        b.release()


if __name__ == "__main__":
    unittest.main()
