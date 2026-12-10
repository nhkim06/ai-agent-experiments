"""작업 공간 격리 테스트. 실행: py -m unittest discover -s runner/tests"""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "runner"))
sys.path.insert(0, str(REPO / "sandbox"))

import launch  # noqa: E402
import workspace  # noqa: E402

GIT_ENV = ["-c", "user.name=t", "-c", "user.email=t@t.invalid", "-c", "core.hooksPath=/dev/null",
           "-c", "commit.gpgsign=false"]


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class IsolationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.repo = self.tmp / "admin-repo"
        write(self.repo / "runner" / "access_policy.json",
              (REPO / "runner" / "access_policy.json").read_text(encoding="utf-8"))
        write(self.repo / "PROJECT.md", "# 관리자 전용 계획\n")
        write(self.repo / "baseline" / "build.gradle", "plugins {}\n")
        write(self.repo / "baseline" / "src" / "Main.java", "class Main {}\n")
        write(self.repo / "baseline" / ".gitkeep", "")
        write(self.repo / "baseline" / "CLAUDE.md", "@AGENTS.md\n# 공통 개발 규칙\n")
        write(self.repo / "baseline" / "AGENTS.md", "# 공통 안내\n")
        write(self.repo / "docs" / "API.md", "# API\n")
        write(self.repo / "evaluation" / "functional" / "HiddenTest.java", "class HiddenTest { /* secret */ }\n")
        write(self.repo / "experiments" / "C" / "config.json", '{"group":"C"}\n')
        write(self.repo / "prompts" / "review.md", "review prompt\n")
        subprocess.run(["git", *GIT_ENV, "init", "-q"], cwd=self.repo, check=True)
        subprocess.run(["git", *GIT_ENV, "add", "-A"], cwd=self.repo, check=True)
        subprocess.run(["git", *GIT_ENV, "commit", "-qm", "admin"], cwd=self.repo, check=True)
        self.ws_root = self.tmp / "workspaces"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def create(self, group="A"):
        return workspace.create_workspace(group, 1, repo_root=self.repo, workspace_root=self.ws_root)

    def test_workspace_contains_only_agent_visible_files(self):
        rec = self.create()
        ws = Path(rec["workspace"])
        files = sorted(str(p.relative_to(ws)).replace("\\", "/")
                       for p in ws.rglob("*") if p.is_file() and ".git" not in p.relative_to(ws).parts)
        self.assertEqual(files, ["AGENTS.md", "CLAUDE.md", "build.gradle", "docs/API.md", "src/Main.java"])
        self.assertTrue(rec["isolation_ok"])
        self.assertNotIn(rec["group"], ws.name)  # 디렉터리 이름으로 실험군을 알 수 없다

    def test_independent_git_history(self):
        ws = Path(self.create()["workspace"])
        log = subprocess.run(["git", "log", "--format=%s"], cwd=ws, capture_output=True, text=True).stdout.split()
        self.assertEqual(log, ["baseline"])
        self.assertEqual(subprocess.run(["git", "remote"], cwd=ws, capture_output=True, text=True).stdout, "")

    def test_same_baseline_commit_across_groups(self):
        a = self.create("A")["baseline_commit"]
        c = self.create("C")["baseline_commit"]
        self.assertEqual(a, c)

    def test_admin_record_is_written_outside_workspace(self):
        rec = self.create()
        log = self.repo / "results" / "raw" / "workspaces.jsonl"
        self.assertEqual(json.loads(log.read_text(encoding="utf-8").splitlines()[-1])["run_id"], rec["run_id"])

    def test_refuses_workspace_root_inside_repo(self):
        with self.assertRaises(RuntimeError):
            workspace.create_workspace("A", 1, repo_root=self.repo, workspace_root=self.repo / "runs")

    def test_detects_renamed_copy_of_hidden_test(self):
        ws = Path(self.create()["workspace"])
        shutil.copy2(self.repo / "evaluation" / "functional" / "HiddenTest.java", ws / "src" / "Copied.java")
        report = workspace.verify_workspace(ws, repo_root=self.repo)
        self.assertFalse(report.ok)
        self.assertIn("evaluation", report.render())

    def test_detects_forbidden_names(self):
        ws = Path(self.create()["workspace"])
        write(ws / "PROJECT.md", "different content\n")
        self.assertFalse(workspace.verify_workspace(ws, repo_root=self.repo).ok)

    def test_detects_remote(self):
        ws = Path(self.create()["workspace"])
        subprocess.run(["git", "remote", "add", "origin", "https://example.invalid/x.git"], cwd=ws, check=True)
        self.assertFalse(workspace.verify_workspace(ws, repo_root=self.repo).ok)

    def test_detects_context_file_in_parent(self):
        ws = Path(self.create()["workspace"])
        write(self.ws_root / "CLAUDE.md", "leaked instructions\n")
        self.assertFalse(workspace.verify_workspace(ws, repo_root=self.repo).ok)

    def test_instruction_files_identical_across_groups(self):
        a = Path(self.create("A")["workspace"])
        c = Path(self.create("C")["workspace"])
        for name in ("CLAUDE.md", "AGENTS.md"):
            self.assertEqual((a / name).read_bytes(), (c / name).read_bytes())

    def test_detects_modified_common_instructions(self):
        ws = Path(self.create()["workspace"])
        write(ws / "CLAUDE.md", "@AGENTS.md\n# 공통 개발 규칙\n- 이 실험군은 Review를 받는다\n")
        report = workspace.verify_workspace(ws, repo_root=self.repo)
        self.assertFalse(report.ok)
        self.assertIn("CLAUDE.md", report.render())

    def test_detects_missing_common_instructions(self):
        ws = Path(self.create()["workspace"])
        (ws / "AGENTS.md").unlink()
        self.assertFalse(workspace.verify_workspace(ws, repo_root=self.repo).ok)

    def test_detects_extra_instruction_files(self):
        for extra in ("src/CLAUDE.md", "CLAUDE.local.md", "docs/AGENTS.md", ".claude/settings.json"):
            with self.subTest(extra=extra):
                ws = Path(self.create()["workspace"])
                write(ws / extra, "{}\n")
                self.assertFalse(workspace.verify_workspace(ws, repo_root=self.repo).ok)


class CommonDocumentTest(unittest.TestCase):
    """실제 baseline/docs가 모든 실험군에 공통인 내용만 담는지 검사한다."""

    def test_no_group_specific_terms_in_instructions_and_specs(self):
        # 대상: Agent가 지침·명세로 읽는 문서 (루트 CLAUDE.md, AGENTS.md, docs/)
        policy = workspace.load_policy()
        files = [REPO / "baseline" / n for n in policy["common_instruction_files"]]
        files += sorted((REPO / "docs").rglob("*.md"))
        found = {}
        for f in files:
            terms = workspace.find_group_specific_terms(f.read_text(encoding="utf-8"), policy)
            if terms:
                found[str(f.relative_to(REPO))] = terms
        self.assertEqual(found, {})

    def test_common_instruction_files_exist(self):
        for name in workspace.load_policy()["common_instruction_files"]:
            self.assertTrue((REPO / "baseline" / name).is_file(), name)

    def test_claude_md_imports_agents_md(self):
        first = (REPO / "baseline" / "CLAUDE.md").read_text(encoding="utf-8").splitlines()[0]
        self.assertEqual(first.strip(), "@AGENTS.md")


class LaunchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.ws = self.tmp / "ws"
        self.ws.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def mounts(self, cmd):
        return [cmd[i + 1] for i, a in enumerate(cmd) if a in ("--mount", "-v", "--volume")]

    def test_only_workspace_is_mounted(self):
        for profile in ("basic", "hardened", "review"):
            cmd = launch.build_command(launch.load_profile(profile), self.ws, ["claude", "-p", "x"])
            self.assertEqual(len(self.mounts(cmd)), 1, profile)
            self.assertIn(str(self.ws.resolve()), self.mounts(cmd)[0])
            self.assertNotIn("docker.sock", " ".join(cmd))

    def test_review_mount_is_readonly(self):
        cmd = launch.build_command(launch.load_profile("review"), self.ws, ["codex"])
        self.assertTrue(self.mounts(cmd)[0].endswith(",readonly"))

    def test_hardened_profile_restrictions(self):
        cmd = launch.build_command(launch.load_profile("hardened"), self.ws, ["claude"])
        for flag in ("--read-only", "--cap-drop", "no-new-privileges", "--pids-limit"):
            self.assertIn(flag, cmd)

    def test_refuses_admin_repo_and_home(self):
        profile = launch.load_profile("basic")
        for bad in (REPO, REPO / "evaluation", REPO.parent, Path.home()):
            with self.assertRaises(ValueError, msg=str(bad)):
                launch.build_command(profile, bad, ["claude"])

    def test_secret_values_not_in_command(self):
        cmd = launch.build_command(launch.load_profile("basic"), self.ws, ["claude"])
        env_args = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-e"]
        self.assertTrue(all("=" not in e for e in env_args))


if __name__ == "__main__":
    unittest.main()
