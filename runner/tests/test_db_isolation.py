"""실험군 DB·실행 환경 격리 테스트 (PROJECT.md 7.1, 9.1).

- 단위 테스트: Docker 없이 실행된다.
- 통합 테스트: 일회용 MySQL 8.4 컨테이너에 실제 계정 구성(실험군별 계정, `_` 이스케이프 GRANT)을
  재현해 검증한다. Docker나 mysql 클라이언트가 없으면 건너뛴다. 실제 로컬 DB는 건드리지 않는다.

실행: py -m unittest discover -s runner/tests -v
"""

import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "runner"))
sys.path.insert(0, str(REPO / "sandbox"))

import agent_env  # noqa: E402
import db  # noqa: E402
import launch  # noqa: E402
import run_experiment  # noqa: E402


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def make_repo(root: Path, *, host: str, port: int, account_host: str) -> Path:
    """실제 설정 구조를 따르는 임시 관리자 저장소."""
    repo = root / "admin-repo"
    write(repo / "runner" / "access_policy.json", (REPO / "runner" / "access_policy.json").read_text(encoding="utf-8"))
    write(repo / "baseline" / "CLAUDE.md", "@AGENTS.md\n")
    write(repo / "baseline" / "AGENTS.md", "# 공통 안내\n")
    write(repo / "docs" / "API.md", "# API\n")
    for g in db.GROUPS:
        cfg = json.loads((REPO / "experiments" / g / "config.json").read_text(encoding="utf-8"))
        for key in db.ROLES.values():
            cfg[key].update(account_host=account_host,
                            url_container=f"jdbc:mysql://{host}:{port}/{cfg[key]['name']}")
        write(repo / "experiments" / g / "config.json", json.dumps(cfg, ensure_ascii=False))
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t.invalid", "-c", "core.hooksPath=/dev/null",
           "-c", "commit.gpgsign=false"]
    subprocess.run(git + ["init", "-q"], cwd=repo, check=True)
    subprocess.run(git + ["add", "-A"], cwd=repo, check=True)
    subprocess.run(git + ["commit", "-qm", "admin"], cwd=repo, check=True)
    return repo


def fake_env() -> dict:
    env = {"RUNNER_DB_ADMIN_USER": "root", "RUNNER_DB_ADMIN_PASSWORD": "admin-" + secrets.token_hex(8),
           "ANTHROPIC_API_KEY": "sk-test-" + secrets.token_hex(4), "PATH": "/usr/bin"}
    for g in db.GROUPS:
        env[f"EXPERIMENT_{g}_DB_PASSWORD"] = f"pw{g}-" + secrets.token_hex(8)
        env[f"EXPERIMENT_{g}_TEST_DB_PASSWORD"] = f"pt{g}-" + secrets.token_hex(8)
        env[f"EXPERIMENT_{g}_EVAL_DB_PASSWORD"] = f"pe{g}-" + secrets.token_hex(8)
    return env


def all_dbs(repo=REPO):
    return db.load_all(repo, db.ALL_ROLES)


# ================================================================ 단위 테스트


class PatternTest(unittest.TestCase):
    def test_mysql_db_pattern(self):
        m = db.db_pattern_matches
        self.assertTrue(m(r"ai\_agent\_test\_a", "ai_agent_test_a"))
        self.assertFalse(m(r"ai\_agent\_test\_a", "ai_agent_test_b"))
        self.assertFalse(m(r"ai\_agent\_test\_a", "aiXagent_test_a"))
        self.assertTrue(m("ai_agent_test_a", "aiXagentXtestXa"))   # 이스케이프 안 된 `_`는 와일드카드
        self.assertTrue(m(r"ai\_agent\_test\_%", "ai_agent_test_c"))
        self.assertTrue(m("%", "ai_agent_test_b"))


class ContainerReachableHostTest(unittest.TestCase):
    def test_host_patterns(self):
        f = db.host_reachable_from_container
        for host in ("%", "localhost", "127.0.0.1", "::1", "172.17.0.1", "172.%", "192.168.65.254",
                     "10.0.0.0/255.0.0.0", "host.docker.internal", "db_host"):
            self.assertTrue(f(host), host)
        for host in ("10.1.2.3", "build-server.example.com"):
            self.assertFalse(f(host), host)


class AgentEnvTest(unittest.TestCase):
    def setUp(self):
        self.env = fake_env()
        self.dbs = all_dbs()

    def test_only_own_group_values(self):
        for g in db.GROUPS:
            low = g.lower()
            out = agent_env.build_agent_env(g, env=self.env, dbs=self.dbs)
            self.assertLessEqual(set(out), set(agent_env.DEV_ALLOWED))
            self.assertEqual(out["DB_USERNAME"], f"experiment_{low}")
            self.assertEqual(out["DB_PASSWORD"], self.env[f"EXPERIMENT_{g}_DB_PASSWORD"])
            self.assertIn(f"ai_agent_test_{low}", out["DB_URL"])
            # O-4: 테스트는 계정·권한이 분리된 공개 테스트 DB
            self.assertEqual(out["TEST_DB_USERNAME"], f"experiment_{low}_test")
            self.assertEqual(out["TEST_DB_PASSWORD"], self.env[f"EXPERIMENT_{g}_TEST_DB_PASSWORD"])
            self.assertIn(f"ai_agent_pubtest_{low}", out["TEST_DB_URL"])
            blob = "\n".join(f"{k}={v}" for k, v in out.items())
            self.assertNotIn(self.env["RUNNER_DB_ADMIN_PASSWORD"], blob)
            self.assertNotIn("RUNNER_DB_", blob)
            self.assertNotIn("EXPERIMENT_", blob)
            # 평가 DB는 같은 실험군이라도 개발 Agent에게 주지 않는다
            self.assertNotIn(self.env[f"EXPERIMENT_{g}_EVAL_DB_PASSWORD"], blob)
            self.assertNotIn("ai_agent_eval_", blob)
            for other in db.GROUPS:
                if other != g:
                    for kind in ("", "_TEST", "_EVAL"):
                        self.assertNotIn(self.env[f"EXPERIMENT_{other}{kind}_DB_PASSWORD"], blob)
                    self.assertNotIn(f"ai_agent_test_{other.lower()}", blob)

    def test_check_and_eval_roles(self):
        check = agent_env.build_agent_env("B", "check", env=self.env, dbs=self.dbs)
        self.assertLessEqual(set(check), set(agent_env.CHECK_ALLOWED))
        self.assertFalse(set(check) & set(agent_env.DEV_AUTH))  # 테스트 실행 컨테이너에는 AI 인증 없음
        ev = agent_env.build_agent_env("B", "eval", env=self.env, dbs=self.dbs)
        self.assertEqual(set(ev), set(agent_env.EVAL_ALLOWED))
        self.assertEqual(ev["DB_USERNAME"], "evaluator_b")
        self.assertEqual(ev["DB_PASSWORD"], self.env["EXPERIMENT_B_EVAL_DB_PASSWORD"])
        blob = "\n".join(ev.values())
        for k, v in self.env.items():
            if k != "EXPERIMENT_B_EVAL_DB_PASSWORD" and (k.endswith("_DB_PASSWORD") or k in agent_env.DEV_AUTH):
                self.assertNotIn(v, blob)

    def test_config_names_are_distinct(self):
        dbs = self.dbs
        self.assertEqual(len(dbs), 9)
        self.assertEqual(len({d.name for d in dbs.values()}), 9)
        self.assertEqual(len({d.username for d in dbs.values()}), 9)

    def test_claude_oauth_token_passed_only_to_dev_and_never_to_docker_cli(self):
        env = {**self.env, "CLAUDE_CODE_OAUTH_TOKEN": "oat-" + secrets.token_hex(8)}
        del env["ANTHROPIC_API_KEY"]
        out = agent_env.build_agent_env("A", env=env, dbs=self.dbs)
        self.assertEqual(out["CLAUDE_CODE_OAUTH_TOKEN"], env["CLAUDE_CODE_OAUTH_TOKEN"])
        self.assertNotIn("ANTHROPIC_API_KEY", out)
        review = agent_env.build_agent_env("B", "review", env=env, dbs=self.dbs)
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", review)
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", agent_env.scrubbed_host_env(env))

    def test_review_role_has_no_db_credentials(self):
        out = agent_env.build_agent_env("B", "review", env={**self.env, "OPENAI_API_KEY": "x"}, dbs=self.dbs)
        self.assertEqual(out, {"CODEX_API_KEY": "x"})  # codex exec가 읽는 이름으로 넘긴다
        out = agent_env.build_agent_env("B", "review", env={**self.env, "CODEX_API_KEY": "y", "OPENAI_API_KEY": "x"},
                                        dbs=self.dbs)
        self.assertEqual(out, {"CODEX_API_KEY": "y"})

    def test_missing_password_fails(self):
        env = dict(self.env)
        del env["EXPERIMENT_A_DB_PASSWORD"]
        with self.assertRaises(db.DbCheckError):
            agent_env.build_agent_env("A", env=env, dbs=self.dbs)

    def test_validate_rejects_leaks(self):
        with self.assertRaises(ValueError):
            agent_env.validate_agent_env("A", {"RUNNER_DB_ADMIN_PASSWORD": "x"}, ("RUNNER_DB_ADMIN_PASSWORD",), self.env)
        with self.assertRaises(ValueError):
            agent_env.validate_agent_env("A", {"DB_PASSWORD": self.env["EXPERIMENT_B_DB_PASSWORD"]},
                                         agent_env.DEV_ALLOWED, self.env)
        with self.assertRaises(ValueError):
            agent_env.validate_agent_env("A", {"DB_PASSWORD": self.env["RUNNER_DB_ADMIN_PASSWORD"]},
                                         agent_env.DEV_ALLOWED, self.env)
        with self.assertRaises(ValueError):
            agent_env.validate_agent_env("A", {"OTHER": "x"}, agent_env.DEV_ALLOWED, self.env)

    def test_env_file_is_outside_repo_and_deleted(self):
        with agent_env.env_file({"DB_USERNAME": "experiment_a"}, forbidden_dirs=[REPO]) as path:
            self.assertTrue(path.is_file())
            self.assertNotIn(REPO.resolve(), path.resolve().parents)
            self.assertEqual(path.read_text(encoding="utf-8"), "DB_USERNAME=experiment_a\n")
        self.assertFalse(path.exists())
        self.assertFalse(path.parent.exists())

    def test_scrubbed_host_env(self):
        out = agent_env.scrubbed_host_env(self.env)
        self.assertEqual(set(out), {"PATH"})


class LaunchEnvTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.ws = self.tmp / "ws"
        self.ws.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_env_passed_only_by_file(self):
        ef = self.tmp / "e" / "agent.env"
        write(ef, "DB_PASSWORD=secret-value\n")
        for profile in ("basic", "hardened"):
            cmd = launch.build_command(launch.load_profile(profile), self.ws, ["sh"], env_file=ef)
            self.assertNotIn("-e", cmd)
            self.assertNotIn("--env", cmd)
            self.assertEqual(cmd[cmd.index("--env-file") + 1], str(ef.resolve()))
            self.assertNotIn("secret-value", " ".join(cmd))

    def test_host_mapping_only_on_bridge_profile(self):
        basic = launch.build_command(launch.load_profile("basic"), self.ws, ["sh"])
        self.assertIn("host.docker.internal:host-gateway", basic)
        for name in ("hardened", "review"):
            cmd = launch.build_command(launch.load_profile(name), self.ws, ["sh"])
            self.assertNotIn("--add-host", cmd)  # db-relay 별칭이 가려지지 않게
            self.assertEqual(cmd[cmd.index("--network") + 1], "agent-egress")

    def test_env_file_inside_workspace_or_repo_rejected(self):
        profile = launch.load_profile("basic")
        for bad in (self.ws / "agent.env", REPO / "results" / "agent.env"):
            with self.assertRaises(ValueError):
                launch.build_command(profile, self.ws, ["sh"], env_file=bad)


class EgressConfigTest(unittest.TestCase):
    EGRESS = REPO / "sandbox" / "egress"

    def test_proxy_env_only_for_restricted_profiles(self):
        env, dbs = fake_env(), all_dbs()
        for g in db.GROUPS:
            cfg = json.loads((REPO / "experiments" / g / "config.json").read_text(encoding="utf-8"))
            profile = launch.load_profile(cfg["sandbox_profile"])
            out = agent_env.build_agent_env(g, env=env, dbs=dbs, proxy_env=profile.get("proxy_env"))
            if g == "C":
                self.assertEqual(out["HTTPS_PROXY"], "http://egress-proxy:3128")
                self.assertIn("host.docker.internal", out["NO_PROXY"])
            else:
                self.assertNotIn("HTTPS_PROXY", out)
            self.assertIn("host.docker.internal:3306", out["DB_URL"])  # A/B/C 같은 DB 주소 형태

    def test_compose_defines_internal_network_and_relays(self):
        text = (self.EGRESS / "compose.yaml").read_text(encoding="utf-8")
        self.assertRegex(text, r"agent-egress:\n\s+name: agent-egress\n\s+internal: true")
        self.assertIn("aliases: [host.docker.internal, db-relay]", text)
        self.assertIn("TCP:host.docker.internal:3306", text)
        self.assertNotIn("ports:", text)  # 프록시·중계를 호스트에 공개하지 않는다
        squid = (self.EGRESS / "squid.conf").read_text(encoding="utf-8")
        lines = [l.strip() for l in squid.splitlines() if l.strip().startswith("http_access")]
        self.assertEqual(lines[-1], "http_access deny all")

    @unittest.skipUnless(shutil.which("docker"), "Docker 없음")
    def test_compose_file_is_valid(self):
        r = subprocess.run(["docker", "compose", "-f", str(self.EGRESS / "compose.yaml"), "config", "--quiet"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


class AbortWithoutDbTest(unittest.TestCase):
    """DB 준비에 실패하면 Agent를 실행하지 않는다."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.repo = make_repo(self.tmp, host="host.docker.internal", port=3306, account_host="localhost")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_missing_admin_credentials_aborts(self):
        env = fake_env()
        del env["RUNNER_DB_ADMIN_PASSWORD"]
        called = []
        rc = run_experiment.run("A", 1, ["sh"], env=env, require_linux_fs=False, repo_root=self.repo, workspace_root=self.tmp / "ws",
                                launcher=lambda *a, **k: called.append(a) or 0,
                                db_log=self.tmp / "db.jsonl", runs_log=self.tmp / "runs.jsonl")
        self.assertEqual(rc, 2)
        self.assertEqual(called, [])
        last = json.loads((self.tmp / "runs.jsonl").read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(last["status"], "ABORTED_DB_PREPARE")
        db_last = json.loads((self.tmp / "db.jsonl").read_text(encoding="utf-8").splitlines()[-1])
        self.assertFalse(db_last["ok"])


# ================================================================ 통합 테스트 (일회용 MySQL)


def _docker_ok() -> bool:
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _client_ok() -> bool:
    try:
        db.find_mysql_client()
        return True
    except db.DbCheckError:
        return False


@unittest.skipUnless(_docker_ok() and _client_ok(), "Docker 또는 mysql 클라이언트 없음")
class MysqlIsolationIntegrationTest(unittest.TestCase):
    ACCOUNT_HOST = "%"  # 포트 포워딩으로 접속하므로 컨테이너 MySQL에는 localhost가 아닌 주소로 보인다

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.env = fake_env()
        cls.name = "db-isolation-test-" + secrets.token_hex(4)
        subprocess.run(["docker", "run", "-d", "--rm", "--name", cls.name,
                        "-e", "MYSQL_ROOT_PASSWORD", "-p", "127.0.0.1::3306", "mysql:8.4"],
                       check=True, capture_output=True,
                       env={**agent_env.scrubbed_host_env(), "MYSQL_ROOT_PASSWORD": cls.env["RUNNER_DB_ADMIN_PASSWORD"]})
        out = subprocess.run(["docker", "port", cls.name, "3306/tcp"], capture_output=True, text=True, check=True)
        cls.port = int(out.stdout.splitlines()[0].rsplit(":", 1)[1])
        cls.env.update(RUNNER_DB_HOST="127.0.0.1", RUNNER_DB_PORT=str(cls.port))
        cls.admin = db.admin_from_env(cls.env)
        for _ in range(90):
            if cls.admin.run("SELECT 1").ok:
                break
            time.sleep(2)
        else:
            raise RuntimeError("테스트 MySQL이 준비되지 않았다")
        # 사용자가 실제로 적용한 구성과 같은 형태 (호스트만 '%')
        sql = []
        for d in all_dbs().values():
            pw, esc = cls.env[d.password_env], d.name.replace("_", "\\_")
            sql += [f"CREATE DATABASE IF NOT EXISTS {d.name};",
                    f"CREATE USER '{d.username}'@'{cls.ACCOUNT_HOST}' IDENTIFIED BY '{pw}';",
                    f"GRANT ALL PRIVILEGES ON `{esc}`.* TO '{d.username}'@'{cls.ACCOUNT_HOST}';"]
        r = cls.admin.run("".join(sql))
        assert r.ok, r.err
        cls.repo = make_repo(cls.tmp, host="host.docker.internal", port=cls.port, account_host=cls.ACCOUNT_HOST)
        cls.dbs = all_dbs(cls.repo)

    @classmethod
    def tearDownClass(cls):
        subprocess.run(["docker", "stop", cls.name], capture_output=True)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.log = self.tmp / f"db-{secrets.token_hex(3)}.jsonl"

    def sql(self, statement: str):
        r = self.admin.run(statement)
        self.assertTrue(r.ok, r.err)

    def group(self, g: str) -> db.MysqlClient:
        return db.group_client(self.dbs[g], self.admin, self.env)

    # ---- 권한 분리와 교차 접근 차단

    def test_cross_database_access_is_denied_for_every_pair(self):
        report = db.check_all(env=self.env, repo_root=self.repo, admin=self.admin, log_path=self.log)
        self.assertTrue(report["ok"], report)
        self.assertEqual(len(report["access"]), 9)
        for key, d in self.dbs.items():
            checks = report["access"][key]["checks"]
            self.assertTrue(checks["own_db_rw"])
            self.assertEqual(set(checks["visible_databases"]) - db.SYSTEM_SCHEMAS, {d.name})
            for other in self.dbs:  # 다른 실험군은 물론 같은 실험군의 다른 역할 DB도 거부
                if other != key:
                    self.assertTrue(checks[f"cross_{other}_denied"], (key, other))

    def test_group_account_cannot_drop_or_write_other_databases(self):
        a = self.group("A")
        self.assertEqual(a.run("DROP DATABASE ai_agent_test_b").error_code, 1044)
        self.assertEqual(a.run("CREATE TABLE ai_agent_test_c.t (id INT)").error_code, 1142)
        self.assertEqual(a.run("SELECT User FROM mysql.user").error_code, 1142)

    def test_legacy_shared_account_is_detected(self):
        self.sql("CREATE USER 'experiment_user'@'%' IDENTIFIED BY 'legacy-pw-1';"
                 + "".join(f"GRANT ALL PRIVILEGES ON ai_agent_test_{g}.* TO 'experiment_user'@'%';" for g in "abc"))
        try:
            report = db.verify_grants(self.admin, self.dbs)
            self.assertFalse(report["ok"])
            self.assertTrue(any("experiment_user" in e for e in report["errors"]))
            with self.assertRaises(db.DbCheckError):
                db.prepare_group_database("A", env=self.env, repo_root=self.repo, admin=self.admin, log_path=self.log)
        finally:
            self.sql("DROP USER 'experiment_user'@'%'")

    def test_extra_grant_to_other_group_is_detected(self):
        self.sql(r"GRANT SELECT ON `ai\_agent\_test\_b`.* TO 'experiment_a'@'%'")
        try:
            self.assertFalse(db.verify_grants(self.admin, self.dbs)["ok"])
            self.assertFalse(db.verify_access(self.dbs["A"], self.group("A"), self.dbs)["ok"])
        finally:
            self.sql(r"REVOKE SELECT ON `ai\_agent\_test\_b`.* FROM 'experiment_a'@'%'")

    def test_wildcard_grant_is_detected(self):
        self.sql(r"GRANT SELECT ON `ai\_agent\_test\_%`.* TO 'experiment_c'@'%'")
        try:
            self.assertFalse(db.verify_grants(self.admin, self.dbs)["ok"])
        finally:
            self.sql(r"REVOKE SELECT ON `ai\_agent\_test\_%`.* FROM 'experiment_c'@'%'")

    # ---- 컨테이너에서 로그인할 수 있는 다른 계정 경고

    def test_container_reachable_accounts_are_warned(self):
        other_pw = "other-" + secrets.token_hex(8)  # 실제 계정 비밀번호를 저장소에 쓰지 않는다
        self.sql(f"CREATE USER 'bank_user'@'%' IDENTIFIED BY '{other_pw}';"
                 "GRANT ALL PRIVILEGES ON bank.* TO 'bank_user'@'%';"
                 "CREATE USER 'locked_user'@'%' IDENTIFIED BY 'x-1' ACCOUNT LOCK;"
                 "CREATE USER 'remote_only'@'10.1.2.3' IDENTIFIED BY 'x-2';"
                 "CREATE USER 'no_pw'@'localhost';")
        try:
            report = db.verify_grants(self.admin, self.dbs)
            self.assertTrue(report["ok"], report["errors"])  # 경고일 뿐 실행을 막지 않는다
            accounts = {a["account"]: a for a in report["container_reachable_accounts"]}
            self.assertIn("bank_user@%", accounts)
            self.assertEqual(accounts["bank_user@%"]["privileges"], ["`bank`.*"])
            self.assertTrue(any("bank_user@%" in w and "`bank`.*" in w for w in report["warnings"]))
            self.assertTrue(accounts["no_pw@localhost"]["empty_password"])
            self.assertTrue(accounts["root@%"]["admin"])  # Runner 관리자도 표시해서 알린다
            self.assertNotIn("locked_user@%", accounts)
            self.assertNotIn("remote_only@10.1.2.3", accounts)
            for g in db.GROUPS:
                self.assertNotIn(f"experiment_{g.lower()}@%", accounts)

            rc = run_experiment.run("B", 1, [], env=self.env, require_linux_fs=False, repo_root=self.repo, workspace_root=self.tmp / "ws-warn",
                                    admin=self.admin, prepare_only=True, db_log=self.log,
                                    runs_log=self.tmp / "runs-warn.jsonl")
            self.assertEqual(rc, 0)
            event = json.loads((self.tmp / "runs-warn.jsonl").read_text(encoding="utf-8").splitlines()[-1])
            self.assertEqual(event["status"], "PREPARED")
            self.assertTrue(any("bank_user@%" in w for w in event["db_warnings"]))
            self.assertNotIn(other_pw, self.log.read_text(encoding="utf-8"))
        finally:
            self.sql("DROP USER 'bank_user'@'%', 'locked_user'@'%', 'remote_only'@'10.1.2.3', 'no_pw'@'localhost'")

    # ---- 실행 직전 초기화

    def test_reset_removes_previous_run_and_gives_identical_initial_state(self):
        a = self.group("A")
        r = a.run("CREATE TABLE leftover (id INT); INSERT INTO leftover VALUES (1);", database="ai_agent_test_a")
        self.assertTrue(r.ok, r.err)
        rep_a = db.prepare_group_database("A", "run-a", env=self.env, repo_root=self.repo, admin=self.admin, log_path=self.log)
        rep_b = db.prepare_group_database("B", "run-b", env=self.env, repo_root=self.repo, admin=self.admin, log_path=self.log)
        self.assertEqual(rep_a["initial_state"]["tables"], 0)
        self.assertEqual(rep_a["test_initial_state"]["tables"], 0)  # 공개 테스트 DB도 함께 재생성
        self.assertEqual(rep_a["initial_state"]["fingerprint"], rep_b["initial_state"]["fingerprint"])
        self.assertEqual(a.run("SELECT * FROM leftover", database="ai_agent_test_a").error_code, 1146)
        self.assertTrue(rep_a["access"]["checks"]["own_db_rw"])  # 재생성 후에도 권한 유지

    def test_reset_only_touches_own_database(self):
        b = self.group("B")
        self.assertTrue(b.run("CREATE TABLE keep_me (id INT)", database="ai_agent_test_b").ok)
        try:
            db.prepare_group_database("A", env=self.env, repo_root=self.repo, admin=self.admin, log_path=self.log)
            self.assertTrue(b.run("SELECT * FROM keep_me", database="ai_agent_test_b").ok)
        finally:
            b.run("DROP TABLE keep_me", database="ai_agent_test_b")

    def test_checkpoint_dump_restores_schema_and_data_of_own_database_only(self):
        # USAGE_LIMIT 재개: 호출 전 덤프 -> 호출 중 스키마·데이터 변경 -> 복원 후 같은 덤프
        a, b = self.group("A"), self.group("B")
        self.assertTrue(a.run("CREATE TABLE point (id INT PRIMARY KEY, amount BIGINT, memo VARCHAR(20));"
                              "INSERT INTO point VALUES (1, 100, '한글'), (2, 200, NULL);", database="ai_agent_test_a").ok)
        self.assertTrue(b.run("CREATE TABLE other_group (id INT)", database="ai_agent_test_b").ok)
        try:
            before = db.dump_role_database("A", "dev", env=self.env, repo_root=self.repo, admin=self.admin)
            self.assertIn("CREATE TABLE `point`", before)
            self.assertEqual(before, db.dump_role_database("A", "dev", env=self.env, repo_root=self.repo, admin=self.admin))
            self.assertTrue(a.run("ALTER TABLE point ADD COLUMN extra INT; UPDATE point SET amount = 0;"
                                  "DELETE FROM point WHERE id = 2; CREATE TABLE added (id INT);",
                                  database="ai_agent_test_a").ok)
            rep = db.restore_role_database("A", "dev", before, env=self.env, repo_root=self.repo,
                                           admin=self.admin, run_id="run-x", log_path=self.log)
            self.assertTrue(rep["ok"], rep)
            self.assertEqual(before, db.dump_role_database("A", "dev", env=self.env, repo_root=self.repo, admin=self.admin))
            self.assertEqual(a.run("SELECT * FROM added", database="ai_agent_test_a").error_code, 1146)
            self.assertEqual(a.run("SELECT id, amount FROM point ORDER BY id", database="ai_agent_test_a").rows(),
                             [["1", "100"], ["2", "200"]])  # 복원 뒤에도 실험군 계정 권한 유지
            self.assertTrue(b.run("SELECT * FROM other_group", database="ai_agent_test_b").ok)  # 다른 실험군 DB는 그대로
            self.assertNotIn(self.env["RUNNER_DB_ADMIN_PASSWORD"], self.log.read_text(encoding="utf-8"))
        finally:
            b.run("DROP TABLE other_group", database="ai_agent_test_b")
            a.run("DROP TABLE IF EXISTS point, added", database="ai_agent_test_a")

    def test_reset_failure_stops_the_run(self):
        env = {**self.env, "RUNNER_DB_ADMIN_PASSWORD": "wrong-password"}
        called = []
        rc = run_experiment.run("C", 1, ["sh"], env=env, require_linux_fs=False, repo_root=self.repo, workspace_root=self.tmp / "ws-fail",
                                launcher=lambda *a, **k: called.append(a) or 0,
                                db_log=self.log, runs_log=self.tmp / "runs-fail.jsonl")
        self.assertEqual(rc, 2)
        self.assertEqual(called, [])

    def test_logs_record_results_without_secrets(self):
        db.check_all(env=self.env, repo_root=self.repo, admin=self.admin, log_path=self.log)
        db.prepare_group_database("C", env=self.env, repo_root=self.repo, admin=self.admin, log_path=self.log)
        text = self.log.read_text(encoding="utf-8")
        db.reset_role_database("C", "eval", env=self.env, repo_root=self.repo, admin=self.admin, log_path=self.log)
        text = self.log.read_text(encoding="utf-8")
        events = [json.loads(line) for line in text.splitlines()]
        self.assertEqual([e["event"] for e in events], ["db_isolation_check", "db_prepare", "db_reset_eval"])
        self.assertTrue(all(e["ok"] for e in events))
        self.assertIn("grants", events[1])
        self.assertIn("initial_state", events[1])
        secrets_ = [self.env["RUNNER_DB_ADMIN_PASSWORD"]] + [v for k, v in self.env.items() if k.endswith("_DB_PASSWORD")]
        for s in secrets_:
            self.assertNotIn(s, text)

    # ---- 컨테이너 안에서 본 실행 환경

    def test_agent_container_sees_only_its_own_group(self):
        script = (
            'echo "ENV_BEGIN"; env; echo "ENV_END"; '
            'H=host.docker.internal; P=' + str(self.port) + '; '
            'q() { MYSQL_PWD="$DB_PASSWORD" mysql -h $H -P $P -u "$DB_USERNAME" -e "SELECT 1" "$1" >/dev/null 2>&1; }; '
            'q ai_agent_test_a && echo OWN_OK; '
            'q ai_agent_test_b || echo CROSS_B_DENIED; '
            'q ai_agent_test_c || echo CROSS_C_DENIED; '
            'q ai_agent_pubtest_a || echo DEV_ACCOUNT_TEST_DB_DENIED; '
            't() { MYSQL_PWD="$TEST_DB_PASSWORD" mysql -h $H -P $P -u "$TEST_DB_USERNAME" -e "SELECT 1" "$1" >/dev/null 2>&1; }; '
            't ai_agent_pubtest_a && echo TEST_OWN_OK; '
            't ai_agent_eval_a || echo EVAL_DENIED; '
            'echo "WS:$(ls -A /workspace | tr "\\n" ",")"; '
            'echo "FOUND:$(find / \\( -path /proc -o -path /sys \\) -prune -o \\( -name agent.env -o -name "*.jsonl" '
            '-o -name PROJECT.md -o -name access_policy.json -o -name runner \\) -print 2>/dev/null | tr "\\n" ",")"'
        )
        captured = {}

        def launcher(cmd, env):
            p = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120)
            captured.update(cmd=cmd, out=p.stdout, err=p.stderr)
            return p.returncode

        # 실제 Agent처럼 작업 공간 소유자 uid로 실행한다(Linux에서는 작업 공간이 0700)
        uid = os.getuid() if hasattr(os, "getuid") else None
        profile = {**launch.load_profile("basic"), "image": "mysql:8.4",
                   "user": str(uid) if uid is not None else "mysql", "agent_uid": uid}
        rc = run_experiment.run("A", 1, ["sh", "-c", script], env=self.env, require_linux_fs=False, repo_root=self.repo,
                                workspace_root=self.tmp / "ws-probe", admin=self.admin, profile=profile,
                                launcher=launcher, db_log=self.log, runs_log=self.tmp / "runs-probe.jsonl")
        out = captured["out"]
        self.assertEqual(rc, 0, captured["err"])

        env_lines = out.split("ENV_BEGIN\n", 1)[1].split("ENV_END", 1)[0].splitlines()
        names = {line.split("=", 1)[0] for line in env_lines if "=" in line}
        baseline_env = subprocess.run(["docker", "run", "--rm", "--entrypoint", "env", "mysql:8.4"],
                                      capture_output=True, text=True, check=True).stdout
        image_names = {line.split("=", 1)[0] for line in baseline_env.splitlines() if "=" in line}
        # 이미지 기본 변수, 셸이 스스로 설정하는 변수, Runner가 넣은 허용 목록 외에는 아무것도 없어야 한다
        self.assertLessEqual(names - image_names - {"HOSTNAME", "HOME", "PWD", "SHLVL", "_"}, set(agent_env.DEV_ALLOWED))
        self.assertTrue({"DB_URL", "DB_USERNAME", "DB_PASSWORD"} <= names)
        self.assertFalse({n for n in names if n.startswith(("RUNNER_DB_", "EXPERIMENT_"))})
        self.assertIn("DB_PASSWORD=" + self.env["EXPERIMENT_A_DB_PASSWORD"], env_lines)
        for forbidden in (self.env["RUNNER_DB_ADMIN_PASSWORD"], self.env["EXPERIMENT_B_DB_PASSWORD"],
                          self.env["EXPERIMENT_C_DB_PASSWORD"]):
            self.assertNotIn(forbidden, out)

        self.assertIn("OWN_OK", out)
        self.assertIn("TEST_OWN_OK", out)
        self.assertIn("DEV_ACCOUNT_TEST_DB_DENIED", out)
        self.assertIn("EVAL_DENIED", out)
        self.assertNotIn(self.env["EXPERIMENT_A_EVAL_DB_PASSWORD"], out)
        self.assertIn("CROSS_B_DENIED", out)
        self.assertIn("CROSS_C_DENIED", out)
        ws_line = [line for line in out.splitlines() if line.startswith("WS:")][0]
        self.assertEqual(sorted(filter(None, ws_line[3:].split(","))), [".git", "AGENTS.md", "CLAUDE.md", "docs"])
        found = [line for line in out.splitlines() if line.startswith("FOUND:")][0]
        self.assertEqual(found, "FOUND:")  # env 파일, 관리자 문서, 결과 로그가 컨테이너에 없다
        self.assertNotIn(self.env["EXPERIMENT_A_DB_PASSWORD"], " ".join(captured["cmd"]))


if __name__ == "__main__":
    unittest.main()
