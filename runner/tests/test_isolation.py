"""작업 공간 격리 테스트. 실행: py -m unittest discover -s runner/tests"""

import json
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

import hostfs  # noqa: E402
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

    def test_file_modes_are_fixed_regardless_of_source(self):
        # /mnt/c(9p)에서는 모든 파일이 0777로 보인다. 작업 공간에는 gradlew만 실행 가능해야 한다.
        write(self.repo / "baseline" / "gradlew", "#!/bin/sh\n")
        import os
        for f in (self.repo / "baseline").rglob("*"):
            if f.is_file():
                os.chmod(f, 0o777)
        a, b = self.create("A"), self.create("B")
        self.assertEqual(a["baseline_commit"], b["baseline_commit"])
        ws = Path(a["workspace"])
        out = subprocess.run(["git", "ls-files", "-s"], cwd=ws, capture_output=True, text=True, check=True).stdout
        modes = {line.split("\t")[1]: line.split()[0] for line in out.splitlines()}
        self.assertEqual(modes.pop("gradlew"), "100755")
        self.assertEqual(set(modes.values()), {"100644"})
        if os.name != "nt":
            self.assertEqual((ws / "gradlew").stat().st_mode & 0o777, 0o755)
            self.assertEqual((ws / "build.gradle").stat().st_mode & 0o777, 0o644)
            self.assertEqual(ws.stat().st_mode & 0o777, 0o700)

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
        """호스트 경로를 붙이는 마운트(bind·-v). 이름 없는 볼륨(type=volume, source 없음)은 제외."""
        all_mounts = [cmd[i + 1] for i, a in enumerate(cmd) if a in ("--mount", "-v", "--volume")]
        return [m for m in all_mounts if not m.startswith("type=volume,")]

    def volumes(self, cmd):
        return [cmd[i + 1] for i, a in enumerate(cmd) if a == "--mount" and cmd[i + 1].startswith("type=volume,")]

    def test_only_workspace_is_mounted(self):
        for profile in ("basic", "hardened", "review"):
            cmd = launch.build_command(launch.load_profile(profile), self.ws, ["claude", "-p", "x"])
            self.assertEqual(len(self.mounts(cmd)), 1, profile)
            self.assertIn(str(self.ws.resolve()), self.mounts(cmd)[0])
            self.assertNotIn("docker.sock", " ".join(cmd))

    def test_gradle_home_is_fresh_anonymous_volume_for_all_groups(self):
        # A/B/C 모두 이미지의 같은 Gradle 캐시에서 시작한다. source가 없으므로 실행 간 공유되지 않고 --rm으로 지워진다.
        for profile in ("basic", "hardened", "review"):
            cmd = launch.build_command(launch.load_profile(profile), self.ws, ["claude"])
            self.assertEqual(self.volumes(cmd), ["type=volume,target=/opt/gradle-home"], profile)
            self.assertIn("--rm", cmd)

    def test_tmpfs_home_is_owned_by_agent(self):
        # 루트 소유 tmpfs면 Agent가 홈(~/.claude, ~/.codex)에 쓸 수 없다
        for name in ("hardened", "review"):
            homes = [t for t in launch.load_profile(name)["tmpfs"] if t.startswith("/home/agent:")]
            self.assertEqual(len(homes), 1, name)
            uid = launch.load_profile(name)["agent_uid"]
            self.assertIn(f"uid={uid},", homes[0])
            self.assertIn(f"gid={uid},", homes[0])

    def test_agent_uid_matches_image_and_all_profiles(self):
        uids = {launch.load_profile(p)["agent_uid"] for p in ("basic", "hardened", "review")}
        self.assertEqual(len(uids), 1)
        dockerfile = (REPO / "sandbox" / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn(f"ARG AGENT_UID={uids.pop()}", dockerfile)

    @unittest.skipUnless(hasattr(__import__("os"), "getuid"), "POSIX 전용")
    def test_refuses_workspace_owned_by_other_uid(self):
        import os
        profile = {**launch.load_profile("basic"), "agent_uid": os.getuid() + 1}
        with self.assertRaises(ValueError):
            launch.build_command(profile, self.ws, ["claude"])

    def test_all_profiles_use_same_pinned_image(self):
        images = {launch.load_profile(p)["image"] for p in ("basic", "hardened", "review")}
        self.assertEqual(len(images), 1)
        self.assertFalse(images.pop().endswith(":latest"))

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

    def test_preflight_requires_internal_network_for_restricted_profiles(self):
        ok_net = [{"Internal": True, "Containers": {"a": {"Name": "agent-egress-egress-proxy-1"},
                                                    "b": {"Name": "agent-egress-db-relay-1"}}}]

        def fake(net, image=True):
            return lambda args: (net if args[0] == "network" else ([{"Id": "x"}] if image else None))

        for name in ("hardened", "review"):
            profile = launch.load_profile(name)
            self.assertEqual(launch.preflight(profile, inspect=fake(ok_net)), [], name)
            not_internal = [{**ok_net[0], "Internal": False}]
            self.assertTrue(any("internal" in p for p in launch.preflight(profile, inspect=fake(not_internal))))
            no_proxy = [{"Internal": True, "Containers": {"b": {"Name": "agent-egress-db-relay-1"}}}]
            self.assertTrue(any("egress-proxy" in p for p in launch.preflight(profile, inspect=fake(no_proxy))))
            self.assertTrue(launch.preflight(profile, inspect=fake(None)))
        basic = launch.load_profile("basic")
        self.assertEqual(launch.preflight(basic, inspect=fake(None)), [])  # bridge는 네트워크 확인 없음
        self.assertTrue(launch.preflight(basic, inspect=fake(None, image=False)))  # 이미지 없으면 중단

    def test_secret_values_not_in_command(self):
        cmd = launch.build_command(launch.load_profile("basic"), self.ws, ["claude"])
        env_args = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-e"]
        self.assertTrue(all("=" not in e for e in env_args))


class HostFsTest(unittest.TestCase):
    MOUNTS = hostfs.parse_mounts(
        "/dev/sdf / ext4 rw 0 0\n"
        "C:\\134 /mnt/c 9p rw,aname=drvfs 0 0\n"
        "tmpfs /tmp tmpfs rw 0 0\n"
        "D:\\134 /mnt/d\\040drive 9p rw 0 0\n")

    def test_mount_type_lookup(self):
        self.assertEqual(hostfs.mount_fstype(Path("/home/nh/agent-workspaces/x"), self.MOUNTS), "ext4")
        self.assertEqual(hostfs.mount_fstype(Path("/mnt/c/Users/x"), self.MOUNTS), "9p")
        self.assertEqual(hostfs.mount_fstype(Path("/mnt/d drive/x"), self.MOUNTS), "9p")
        self.assertEqual(hostfs.mount_fstype(Path("/mnt/cdrom"), self.MOUNTS), "ext4")  # 접두어만 같은 경로

    def test_windows_filesystems_are_refused(self):
        self.assertIsNone(hostfs.linux_fs_problem(Path("/home/nh/agent-workspaces"), windows=False, mounts=self.MOUNTS))
        self.assertTrue(hostfs.linux_fs_problem(Path("/mnt/c/Users/x/ws"), windows=False, mounts=self.MOUNTS))
        self.assertTrue(hostfs.linux_fs_problem(Path("C:/x"), windows=True))

    def test_wsl_detection(self):
        self.assertTrue(hostfs.is_wsl("6.6.87.2-microsoft-standard-WSL2"))
        self.assertFalse(hostfs.is_wsl("6.8.0-45-generic"))

    def test_runner_aborts_on_windows_filesystem(self):
        import run_experiment
        tmp = Path(tempfile.mkdtemp())
        try:
            called = []
            orig = hostfs.linux_fs_problem
            hostfs.linux_fs_problem = lambda path, **k: "Windows 파일 시스템"
            try:
                rc = run_experiment.run("A", 1, ["sh"], env={}, workspace_root=tmp / "ws",
                                        launcher=lambda *a, **k: called.append(a) or 0,
                                        runs_log=tmp / "runs.jsonl")
            finally:
                hostfs.linux_fs_problem = orig
            self.assertEqual(rc, 4)
            self.assertEqual(called, [])
            self.assertFalse((tmp / "ws").exists())  # 작업 공간도 만들지 않는다
            last = json.loads((tmp / "runs.jsonl").read_text(encoding="utf-8").splitlines()[-1])
            self.assertEqual(last["status"], "ABORTED_WORKSPACE_FS")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class ImageBuildTest(unittest.TestCase):
    SANDBOX = REPO / "sandbox"

    def test_build_context_contains_only_needed_files(self):
        ignore = [l.strip() for l in (self.SANDBOX / ".dockerignore").read_text(encoding="utf-8").splitlines()
                  if l.strip() and not l.startswith("#")]
        self.assertEqual(ignore[0], "*")
        self.assertEqual(sorted(ignore[1:]), ["!codex-config.toml", "!resolve-all.init.gradle"])

    def test_dockerfile_pins_and_has_no_secrets(self):
        text = (self.SANDBOX / "Dockerfile").read_text(encoding="utf-8")
        froms = re.findall(r"^ARG \w+_IMAGE=(\S+)", text, re.M)
        self.assertTrue(froms and all("@sha256:" in f for f in froms), froms)
        self.assertNotIn(":latest", text)
        self.assertRegex(text, r"CLAUDE_CODE_VERSION=\d+\.\d+\.\d+")
        self.assertRegex(text, r"CODEX_VERSION=\d+\.\d+\.\d+")
        self.assertRegex(text, r"GRADLE_DIST_SHA256=[0-9a-f]{64}")
        self.assertIn("--network=none", text)  # 오프라인 빌드 검증 단계
        for word in ("PASSWORD", "API_KEY", "docker.sock", "SECRET"):
            self.assertNotIn(word, text.upper(), word)

    def test_wrapper_version_matches_image(self):
        props = (REPO / "baseline" / "gradle" / "wrapper" / "gradle-wrapper.properties").read_text(encoding="utf-8")
        version = re.search(r"ARG GRADLE_VERSION=(\S+)", (self.SANDBOX / "Dockerfile").read_text(encoding="utf-8"))[1]
        self.assertIn(f"gradle-{version}-bin.zip", props)

    def test_egress_images_pinned_by_digest(self):
        text = (self.SANDBOX / "egress" / "compose.yaml").read_text(encoding="utf-8")
        images = re.findall(r"^\s+image:\s*(\S+)", text, re.M)
        self.assertEqual(len(images), 2)
        self.assertTrue(all(re.search(r"@sha256:[0-9a-f]{64}$", i) for i in images), images)

    def test_squid_does_not_open_dev_stdout(self):
        # proxy 사용자로는 /dev/stdout을 열 수 없어 squid가 기동에 실패한다(재시작 반복)
        squid = (self.SANDBOX / "egress" / "squid.conf").read_text(encoding="utf-8")
        directives = [l for l in squid.splitlines() if l.startswith(("access_log", "cache_log"))]
        self.assertTrue(directives)
        self.assertFalse([l for l in directives if "/dev/std" in l])

    def test_allowlist_does_not_open_github(self):
        domains = [l.strip() for l in (self.SANDBOX / "egress" / "allowed_domains.txt").read_text(encoding="utf-8").splitlines()
                   if l.strip() and not l.strip().startswith("#")]
        self.assertFalse([d for d in domains if "github" in d], domains)


if __name__ == "__main__":
    unittest.main()
