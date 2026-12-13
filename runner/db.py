"""실험군별 MySQL DB 관리: 초기화, 권한 분리 검증, 초기 상태 확인.

PROJECT.md 7.1(실험군 독립성)과 9.1(실행마다 독립 DB)을 위해, 모든 실험군(A/B/C)에
똑같이 적용한다. C의 Harness·Sandbox와는 별개인 공통 실행 조건이다.

실험군마다 DB 세 개를 쓰고, 각각 전용 계정이 자기 DB에만 권한을 가진다(O-4):
    dev   개발 DB        (database)       Agent가 앱을 실행할 때 DB_URL
    test  공개 테스트 DB (test_database)  Agent의 테스트·Runner의 check가 TEST_DB_URL로 사용
    eval  비공개 평가 DB (eval_database)  외부 평가 때만 사용. 개발 Agent 컨테이너에는 전달하지 않는다

접속 정보 (모두 Runner 호스트의 환경 변수, 저장소에 기록하지 않는다):
    RUNNER_DB_ADMIN_USER, RUNNER_DB_ADMIN_PASSWORD   관리자 계정 (DB 재생성, 권한 조회)
    RUNNER_DB_HOST (기본 127.0.0.1), RUNNER_DB_PORT (기본 3306)
    EXPERIMENT_<G>_DB_PASSWORD, EXPERIMENT_<G>_TEST_DB_PASSWORD, EXPERIMENT_<G>_EVAL_DB_PASSWORD
                                                       실험군 계정 비밀번호 (이름은 experiments/<G>/config.json)
    MYSQL_CLIENT                                       mysql 클라이언트 경로 (없으면 자동 탐색)

사용 예:
    python3 runner/db.py check                 # 9개 DB(3 실험군 × 개발·테스트·평가)의 권한 분리·교차 접근 차단 검증
    python3 runner/db.py reset --group A       # A의 개발·테스트 DB 삭제·재생성 후 검증
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import hostfs

REPO_ROOT = Path(__file__).resolve().parent.parent
GROUPS = ("A", "B", "C")
# 역할 → config.json 키. dev의 키는 실험군 이름 그대로("A"), 나머지는 "A-test", "A-eval".
ROLES = {"dev": "database", "test": "test_database", "eval": "eval_database"}
ALL_ROLES = tuple(ROLES)
AGENT_ROLES = ("dev", "test")  # 개발 Agent 컨테이너가 접속 정보를 받는 DB
LOG_PATH = REPO_ROOT / "results" / "raw" / "db_checks.jsonl"

CHARSET = "utf8mb4"
COLLATION = "utf8mb4_0900_ai_ci"
SYSTEM_SCHEMAS = {"information_schema", "performance_schema"}
_IDENT = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_HOST = re.compile(r"^[A-Za-z0-9.%_-]{1,255}$")


class DbCheckError(RuntimeError):
    """DB 초기화·검증 실패. Runner는 이 예외가 나면 실험을 시작하지 않는다."""


# ---------------------------------------------------------------- 설정


@dataclass(frozen=True)
class GroupDb:
    group: str
    name: str
    username: str
    account_host: str
    password_env: str
    url_container: str
    owner: str = ""      # 실험군 (A/B/C)
    role: str = "dev"    # dev / test / eval

    def password(self, env: dict | None = None) -> str:
        env = os.environ if env is None else env
        value = env.get(self.password_env)
        if not value:
            raise DbCheckError(f"{self.group}: 환경 변수 {self.password_env}가 없다")
        return value


def db_key(group: str, role: str = "dev") -> str:
    return group if role == "dev" else f"{group}-{role}"


def load_group_db(group: str, repo_root: Path = REPO_ROOT, role: str = "dev") -> GroupDb:
    if group not in GROUPS:
        raise ValueError(f"알 수 없는 실험군: {group}")
    cfg = json.loads((repo_root / "experiments" / group / "config.json").read_text(encoding="utf-8"))
    d = cfg.get(ROLES[role])
    if not d:
        raise DbCheckError(f"{group}: experiments/{group}/config.json에 {ROLES[role]} 설정이 없다")
    db = GroupDb(group=db_key(group, role), name=d["name"], username=d["username"],
                 account_host=d.get("account_host", "localhost"),
                 password_env=d["password_env"], url_container=d["url_container"], owner=group, role=role)
    for value in (db.name, db.username):
        if not _IDENT.match(value):
            raise DbCheckError(f"{group}: 허용되지 않는 DB·계정 이름: {value!r}")
    if not _HOST.match(db.account_host):
        raise DbCheckError(f"{group}: 허용되지 않는 계정 호스트: {db.account_host!r}")
    return db


def load_all(repo_root: Path = REPO_ROOT, roles: tuple[str, ...] = ("dev",)) -> dict[str, GroupDb]:
    """키: dev는 "A", 나머지는 "A-test"·"A-eval". 모든 DB와 계정이 서로 달라야 한다."""
    dbs = {db_key(g, r): load_group_db(g, repo_root, r) for g in GROUPS for r in roles}
    names = [d.name for d in dbs.values()]
    users = [d.username for d in dbs.values()]
    envs = [d.password_env for d in dbs.values()]
    if len(set(names)) != len(names) or len(set(users)) != len(users) or len(set(envs)) != len(envs):
        raise DbCheckError("DB 이름, 계정 또는 비밀번호 변수가 겹친다(실험군·역할마다 달라야 한다)")
    return dbs


# ---------------------------------------------------------------- MySQL 클라이언트


def find_mysql_client() -> str:
    """MYSQL_CLIENT → (WSL이면) Windows의 mysql.exe → PATH의 mysql → Windows의 mysql.exe 순서.

    WSL2(NAT)에서 Linux mysql로 Windows의 MySQL에 접속하면 출발지가 172.x로 보여 @localhost 계정이
    맞지 않는다. Windows의 mysql.exe(WSL interop)는 Windows 쪽 127.0.0.1로 접속하므로 계정 구성을 그대로 쓴다.
    """
    windows_clients = []
    for pf in hostfs.windows_program_files():
        windows_clients += sorted((str(p) for p in pf.glob("MySQL/MySQL Server */bin/mysql.exe")), reverse=True)
    candidates = [os.environ.get("MYSQL_CLIENT")]
    if hostfs.is_wsl():
        candidates += windows_clients + [shutil.which("mysql")]
    else:
        candidates += [shutil.which("mysql")] + windows_clients
    for c in candidates:
        if c and Path(c).exists():
            return c
    raise DbCheckError("mysql 클라이언트를 찾지 못했다 (MYSQL_CLIENT로 지정)")


@dataclass
class Result:
    rc: int
    out: str
    err: str

    @property
    def ok(self) -> bool:
        return self.rc == 0

    @property
    def error_code(self) -> int | None:
        m = re.search(r"ERROR (\d+)", self.err)
        return int(m.group(1)) if m else None

    def rows(self) -> list[list[str]]:
        return [line.split("\t") for line in self.out.splitlines() if line]


def _quote_option(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


class MysqlClient:
    """비밀번호는 임시 옵션 파일로만 넘긴다(명령줄·환경 변수에 남기지 않는다)."""

    def __init__(self, user: str, password: str, host: str, port: int, binary: str | None = None):
        self.user, self._password, self.host, self.port = user, password, host, port
        self.binary = binary or find_mysql_client()

    def _exec(self, binary: str, args: list[str], timeout: int, stdin: str | None = None) -> Result:
        """비밀번호를 임시 옵션 파일(0600)로만 넘겨 mysql·mysqldump를 실행한다."""
        tmpdir = tempfile.mkdtemp(prefix="runner-mysql-")
        opt = Path(tmpdir) / "client.cnf"
        try:
            opt.write_text(
                "[client]\n"
                f"user={_quote_option(self.user)}\n"
                f"password={_quote_option(self._password)}\n"
                f"host={self.host}\nport={self.port}\n", encoding="utf-8")
            os.chmod(opt, 0o600)
            cmd = [binary, f"--defaults-extra-file={hostfs.for_native_program(opt, binary)}", *args]
            env = {k: v for k, v in os.environ.items() if k != "MYSQL_PWD"}
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env, input=stdin,
                               encoding="utf-8", errors="replace")
            err = "\n".join(line for line in p.stderr.splitlines()
                            if "Using a password on the command line" not in line)
            return Result(p.returncode, p.stdout, err.strip())
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def run(self, sql: str, database: str | None = None, timeout: int = 30, delimiter: str | None = None) -> Result:
        args = ["--batch", "--raw", "--skip-column-names", "--connect-timeout=5"]
        if delimiter:
            args.append(f"--delimiter={delimiter}")  # 트리거처럼 본문에 ;가 있는 문장
        args += ["-e", sql]
        if database:
            args.append(database)
        return self._exec(self.binary, args, timeout)

    def run_script(self, sql: str, database: str, timeout: int = 300) -> Result:
        """긴 SQL(덤프 복원)을 표준 입력으로 실행한다(명령줄 길이 제한 회피)."""
        return self._exec(self.binary, ["--batch", "--connect-timeout=5", database], timeout, stdin=sql)

    def dump(self, database: str, timeout: int = 300) -> Result:
        """스키마·데이터·루틴·트리거·이벤트 덤프. 같은 상태면 같은 출력이 나오도록 날짜·주석을 빼고 기본 키 순으로 쓴다."""
        name = "mysqldump.exe" if self.binary.lower().endswith(".exe") else "mysqldump"
        binary = str(Path(self.binary).with_name(name)) if Path(self.binary).with_name(name).exists() \
            else (shutil.which("mysqldump") or name)
        return self._exec(binary, ["--single-transaction", "--routines", "--triggers", "--events",
                                   "--skip-dump-date", "--skip-comments", "--order-by-primary", "--hex-blob",
                                   "--no-tablespaces", "--set-gtid-purged=OFF", "--default-character-set=utf8mb4",
                                   database], timeout)


def admin_from_env(env: dict | None = None, binary: str | None = None) -> MysqlClient:
    env = os.environ if env is None else env
    user, password = env.get("RUNNER_DB_ADMIN_USER"), env.get("RUNNER_DB_ADMIN_PASSWORD")
    if not user or not password:
        raise DbCheckError("관리자 접속 정보(RUNNER_DB_ADMIN_USER, RUNNER_DB_ADMIN_PASSWORD)가 없다")
    return MysqlClient(user, password, env.get("RUNNER_DB_HOST", "127.0.0.1"),
                       int(env.get("RUNNER_DB_PORT", "3306")), binary)


def group_client(db: GroupDb, admin: MysqlClient, env: dict | None = None) -> MysqlClient:
    return MysqlClient(db.username, db.password(env), admin.host, admin.port, admin.binary)


# ---------------------------------------------------------------- 권한 분리 검증


def db_pattern_matches(pattern: str, name: str) -> bool:
    """MySQL DB 수준 권한의 이름 패턴(`_`, `%` 와일드카드, `\\_` 이스케이프)이 name에 해당하는지."""
    regex, i = "", 0
    while i < len(pattern):
        c = pattern[i]
        if c == "\\" and i + 1 < len(pattern):
            regex += re.escape(pattern[i + 1])
            i += 2
            continue
        regex += "." if c == "_" else ".*" if c == "%" else re.escape(c)
        i += 1
    return re.fullmatch(regex, name, flags=re.IGNORECASE) is not None


_GRANT = re.compile(r"^GRANT (.+?) ON (.+?) TO ", re.IGNORECASE)


def verify_grants(admin: MysqlClient, dbs: dict[str, GroupDb]) -> dict:
    """각 실험군 계정이 자기 DB에만 권한이 있고, 다른 계정이 실험군 DB에 접근할 수 없는지 검사한다."""
    errors: list[str] = []
    warnings: list[str] = []
    detail: dict = {"accounts": {}, "other_accounts_on_group_dbs": []}
    group_names = {d.name: g for g, d in dbs.items()}

    for g, db in dbs.items():
        r = admin.run(f"SHOW GRANTS FOR '{db.username}'@'{db.account_host}'")
        if not r.ok:
            errors.append(f"{g}: 계정 {db.username}@{db.account_host} 권한 조회 실패 ({r.err})")
            continue
        grants = [row[0] for row in r.rows()]
        detail["accounts"][g] = grants
        for line in grants:
            m = _GRANT.match(line)
            if not m:
                errors.append(f"{g}: 해석할 수 없는 권한: {line}")
                continue
            privs, target = m.group(1).strip(), m.group(2).strip()
            if target == "*.*":
                if privs.upper() != "USAGE":
                    errors.append(f"{g}: 전역 권한이 있다: {line}")
                continue
            db_part = target.split(".", 1)[0].strip("`")
            matched = [n for n in group_names if db_pattern_matches(db_part, n)]
            if matched != [db.name] or not db_pattern_matches(db_part, db.name):
                errors.append(f"{g}: 자기 DB 외의 권한 또는 와일드카드 권한: {line}")
            elif "\\" not in db_part and "_" in db.name:
                warnings.append(f"{g}: DB 이름의 `_`가 이스케이프되지 않아 와일드카드로 동작한다: {line}")

    # mysql.db: 실험군 DB에 권한을 가진 다른 계정 (예: 이전 공유 계정 experiment_user)
    r = admin.run("SELECT User, Host, Db FROM mysql.db")
    if not r.ok:
        errors.append(f"mysql.db 조회 실패 ({r.err})")
    else:
        owners = {(d.username, d.account_host) for d in dbs.values()}
        for user, host, pattern in r.rows():
            for name, g in group_names.items():
                if db_pattern_matches(pattern, name) and (user, host) != (dbs[g].username, dbs[g].account_host):
                    if (user, host) in owners:
                        continue  # 다른 실험군 계정 → 위 SHOW GRANTS 검사에서 이미 오류로 잡힘
                    detail["other_accounts_on_group_dbs"].append(f"{user}@{host} → {pattern}")
                    errors.append(f"실험군 계정이 아닌 {user}@{host}가 {name}에 접근할 수 있다 ({pattern})")

    reachable, reach_errors = find_container_reachable_accounts(admin, dbs)
    errors += reach_errors
    detail["container_reachable_accounts"] = reachable
    warnings += [a["warning"] for a in reachable]
    return {"ok": not errors, "errors": errors, "warnings": warnings, **detail}


# Docker Desktop은 컨테이너의 host.docker.internal 접속을 호스트 MySQL에 localhost로 중계한다.
# Linux Docker에서는 브리지 게이트웨이(172.x) 주소로 보인다.
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
_DOCKER_PREFIXES = ("172.", "192.168.65.")
_NON_TCP_PLUGINS = {"auth_socket"}


def host_reachable_from_container(host: str) -> bool:
    """MySQL 계정의 호스트 부분이 컨테이너에서 온 접속과 일치할 수 있는지 (보수적으로 판단)."""
    h = host.lower()
    if h in _LOOPBACK_HOSTS or h == "host.docker.internal":
        return True
    if "%" in h or "_" in h or "/" in h:  # 와일드카드, 넷마스크, CIDR
        return True
    return h.startswith(_DOCKER_PREFIXES)


def find_container_reachable_accounts(admin: MysqlClient, dbs: dict[str, GroupDb]) -> tuple[list[dict], list[str]]:
    """실험군 계정 외에 Agent 컨테이너에서 로그인할 수 있는 계정을 찾는다.

    그런 계정의 접속 정보를 Agent가 알거나 추측하면 실험군끼리 같은 DB를 공유하는 통로가 된다.
    실험군 DB 접근 여부와 무관하게 경고한다(차단하지는 않는다).
    """
    r = admin.run("SELECT User, Host, account_locked, IF(authentication_string = '', 'Y', 'N'), plugin "
                  "FROM mysql.user ORDER BY User, Host")
    if not r.ok:
        return [], [f"mysql.user 조회 실패 ({r.err})"]
    group_accounts = {(d.username, d.account_host) for d in dbs.values()}
    found = []
    for user, host, locked, empty_pw, plugin in r.rows():
        if (user, host) in group_accounts or locked == "Y" or plugin in _NON_TCP_PLUGINS:
            continue
        if not host_reachable_from_container(host):
            continue
        g = admin.run(f"SHOW GRANTS FOR '{user}'@'{host}'")
        grants = [row[0] for row in g.rows()] if g.ok else []
        scopes = []
        for line in grants:
            m = _GRANT.match(line)
            if m and not (m.group(2).strip() == "*.*" and m.group(1).strip().upper() == "USAGE"):
                scopes.append(m.group(2).strip())
            elif not m:
                scopes.append(line)  # 역할(role) 부여 등
        notes = []
        if user == admin.user:
            notes.append("Runner 관리자 계정")
        if empty_pw == "Y":
            notes.append("비밀번호 없음")
        if not g.ok:
            notes.append("권한 조회 실패")
        scope_text = ", ".join(scopes) if scopes else "권한 없음(USAGE)"
        note_text = f" [{', '.join(notes)}]" if notes else ""
        found.append({
            "account": f"{user}@{host}", "privileges": scopes, "empty_password": empty_pw == "Y",
            "admin": user == admin.user,
            "warning": f"실험군 계정이 아닌 {user}@{host}가 Agent 컨테이너에서 로그인할 수 있다 "
                       f"(권한: {scope_text}){note_text}. 실험 중에는 ACCOUNT LOCK을 권장한다.",
        })
    return found, []


def verify_access(db: GroupDb, client: MysqlClient, dbs: dict[str, GroupDb]) -> dict:
    """실험군 계정으로 실제 접속해 자기 DB는 쓰고, 다른 실험군 DB는 접근이 거부되는지 확인한다."""
    errors, checks = [], {}
    probe = "__runner_isolation_probe"
    r = client.run(f"CREATE TABLE `{probe}` (id INT); INSERT INTO `{probe}` VALUES (1); "
                   f"SELECT COUNT(*) FROM `{probe}`; DROP TABLE `{probe}`;", database=db.name)
    checks["own_db_rw"] = r.ok and r.out.strip() == "1"
    if not checks["own_db_rw"]:
        errors.append(f"{db.group}: 자기 DB 읽기·쓰기 실패 ({r.err})")

    r = client.run("SHOW DATABASES")
    visible = {row[0] for row in r.rows()} if r.ok else set()
    checks["visible_databases"] = sorted(visible)
    if not r.ok or visible - SYSTEM_SCHEMAS != {db.name}:
        errors.append(f"{db.group}: 보이는 DB가 자기 DB만이 아니다: {sorted(visible)}")

    for other in dbs.values():
        if other.group == db.group:
            continue
        r = client.run(f"SELECT 1 FROM information_schema.SCHEMATA LIMIT 1", database=other.name)
        denied = not r.ok and r.error_code in (1044, 1045)
        checks[f"cross_{other.group}_denied"] = denied
        if not denied:
            errors.append(f"{db.group} 계정으로 {other.group} DB({other.name})에 접근이 차단되지 않았다 "
                          f"(rc={r.rc}, {r.err or 'OK'})")
    return {"ok": not errors, "errors": errors, "checks": checks}


# ---------------------------------------------------------------- 초기화와 초기 상태


def database_state(admin: MysqlClient, db: GroupDb) -> dict:
    """DB의 초기 상태를 요약한다. 모든 실험이 같은 값에서 시작해야 한다(DB 이름 제외)."""
    q = (f"SELECT DEFAULT_CHARACTER_SET_NAME, DEFAULT_COLLATION_NAME FROM information_schema.SCHEMATA "
         f"WHERE SCHEMA_NAME='{db.name}';"
         f"SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA='{db.name}';"
         f"SELECT COUNT(*) FROM information_schema.ROUTINES WHERE ROUTINE_SCHEMA='{db.name}';"
         f"SELECT COUNT(*) FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA='{db.name}';"
         f"SELECT COUNT(*) FROM information_schema.EVENTS WHERE EVENT_SCHEMA='{db.name}';")
    r = admin.run(q)
    if not r.ok:
        raise DbCheckError(f"{db.group}: 상태 조회 실패 ({r.err})")
    rows = r.rows()
    if not rows or len(rows[0]) != 2:
        raise DbCheckError(f"{db.group}: DB {db.name}가 없다")
    state = {"charset": rows[0][0], "collation": rows[0][1], "tables": int(rows[1][0]),
             "routines": int(rows[2][0]), "triggers": int(rows[3][0]), "events": int(rows[4][0])}
    state["fingerprint"] = hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()[:16]
    return state


EXPECTED_INITIAL = {"charset": CHARSET, "collation": COLLATION, "tables": 0, "routines": 0, "triggers": 0, "events": 0}


def reset_database(admin: MysqlClient, db: GroupDb) -> dict:
    """해당 실험군 DB만 삭제·재생성한다. 실패하면 DbCheckError."""
    r = admin.run(f"DROP DATABASE IF EXISTS `{db.name}`; "
                  f"CREATE DATABASE `{db.name}` CHARACTER SET {CHARSET} COLLATE {COLLATION};")
    if not r.ok:
        raise DbCheckError(f"{db.group}: DB 재생성 실패 ({r.err})")
    state = database_state(admin, db)
    if {k: state[k] for k in EXPECTED_INITIAL} != EXPECTED_INITIAL:
        raise DbCheckError(f"{db.group}: 재생성 후 초기 상태가 기대와 다르다: {state}")
    return state


# ---------------------------------------------------------------- 실행 전 준비


def _mask(text: str, secrets: list[str]) -> str:
    for s in secrets:
        if s:
            text = text.replace(s, "***")
    return text


def log_event(event: dict, secrets: list[str], log_path: Path = LOG_PATH) -> None:
    event = {"timestamp": datetime.now(timezone.utc).isoformat(), **event}
    line = _mask(json.dumps(event, ensure_ascii=False), secrets)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def _secrets(env: dict) -> list[str]:
    return [env.get("RUNNER_DB_ADMIN_PASSWORD", "")] + [v for k, v in env.items()
                                                        if k.startswith("EXPERIMENT_") and k.endswith("_DB_PASSWORD")]


def _reset_and_verify(admin: MysqlClient, db: GroupDb, dbs: dict[str, GroupDb], env: dict) -> dict:
    """한 DB를 재생성하고, 그 계정으로 접속해 자기 DB만 쓸 수 있는지 확인한 뒤 초기 상태를 돌려준다."""
    reset = reset_database(admin, db)
    access = verify_access(db, group_client(db, admin, env), dbs)
    if not access["ok"]:
        raise DbCheckError("교차 접근 차단 검증 실패: " + "; ".join(access["errors"]))
    final = database_state(admin, db)  # 접속 검증용 임시 테이블이 남지 않았는지
    if final["fingerprint"] != reset["fingerprint"]:
        raise DbCheckError(f"{db.group}: 검증 후 초기 상태가 바뀌었다: {final}")
    return {"reset": reset, "access": access, "initial_state": final}


def prepare_group_database(group: str, run_id: str | None = None, *, env: dict | None = None,
                           repo_root: Path = REPO_ROOT, admin: MysqlClient | None = None,
                           log_path: Path = LOG_PATH) -> dict:
    """실행 직전 준비: 권한 분리 검증(9개 DB) → 개발·테스트 DB 재생성 → 실제 접속으로 교차 접근 차단 확인
    → 초기 상태 확인. 평가 DB는 평가할 때마다 따로 재생성한다(reset_role_database).

    어느 단계든 실패하면 기록을 남기고 DbCheckError를 던진다(Runner는 실험을 중단한다).
    """
    env = os.environ if env is None else env
    report: dict = {"event": "db_prepare", "run_id": run_id, "group": group, "ok": False}
    try:
        dbs = load_all(repo_root, ALL_ROLES)
        report["database"] = dbs[group].name
        report["test_database"] = dbs[db_key(group, "test")].name
        admin = admin or admin_from_env(env)

        report["grants"] = verify_grants(admin, dbs)
        if not report["grants"]["ok"]:
            raise DbCheckError("권한 분리 검증 실패: " + "; ".join(report["grants"]["errors"]))

        dev = _reset_and_verify(admin, dbs[group], dbs, env)
        report.update(reset=dev["reset"], access=dev["access"], initial_state=dev["initial_state"])
        test = _reset_and_verify(admin, dbs[db_key(group, "test")], dbs, env)
        report.update(test_access=test["access"], test_initial_state=test["initial_state"])
        report["ok"] = True
        return report
    except DbCheckError as e:
        report["error"] = str(e)
        raise
    finally:
        log_event(report, _secrets(env), log_path)


def reset_role_database(group: str, role: str, *, env: dict | None = None, repo_root: Path = REPO_ROOT,
                        admin: MysqlClient | None = None, run_id: str | None = None,
                        log_path: Path = LOG_PATH) -> dict:
    """실행 중 재생성: 공개 테스트 DB(Runner check 직전), 평가 DB(외부 평가 직전). 실패하면 DbCheckError."""
    env = os.environ if env is None else env
    report: dict = {"event": f"db_reset_{role}", "run_id": run_id, "group": group, "ok": False}
    try:
        dbs = load_all(repo_root, ALL_ROLES)
        db = dbs[db_key(group, role)]
        report["database"] = db.name
        out = _reset_and_verify(admin or admin_from_env(env), db, dbs, env)
        report.update(initial_state=out["initial_state"], ok=True)
        return report
    except DbCheckError as e:
        report["error"] = str(e)
        raise
    finally:
        log_event(report, _secrets(env), log_path)


def run_admin_sql(group: str, role: str, sql: str, *, env: dict | None = None, repo_root: Path = REPO_ROOT,
                  admin: MysqlClient | None = None, delimiter: str = "//") -> None:
    """관리자 계정으로 해당 실험군·역할 DB 하나에서만 SQL을 실행한다(외부 평가의 오류 주입 트리거 설치).
    평가자 계정은 binlog가 켜진 MySQL에서 트리거를 만들 수 없어(SUPER 또는 log_bin_trust_function_creators 필요)
    전역 설정을 완화하지 않고 관리자 계정을 쓴다. 실패하면 DbCheckError."""
    env = os.environ if env is None else env
    db = load_all(repo_root, ALL_ROLES)[db_key(group, role)]
    r = (admin or admin_from_env(env)).run(sql, database=db.name, delimiter=delimiter)
    if not r.ok:
        raise DbCheckError(f"{db.group}: 관리자 SQL 실행 실패 ({r.err})")


# ---------------------------------------------------------------- 체크포인트용 덤프·복원 (재개, runner/checkpoint.py)


def dump_role_database(group: str, role: str, *, env: dict | None = None, repo_root: Path = REPO_ROOT,
                       admin: MysqlClient | None = None) -> str:
    """해당 실험군·역할 DB 하나의 덤프(관리자 계정). 실패하면 DbCheckError."""
    env = os.environ if env is None else env
    db = load_all(repo_root, ALL_ROLES)[db_key(group, role)]
    r = (admin or admin_from_env(env)).dump(db.name)
    if not r.ok:
        raise DbCheckError(f"{db.group}: {role} DB 덤프 실패 ({r.err[-300:]})")
    return r.out


def restore_role_database(group: str, role: str, sql: str, *, env: dict | None = None, repo_root: Path = REPO_ROOT,
                          admin: MysqlClient | None = None, run_id: str | None = None,
                          log_path: Path = LOG_PATH) -> dict:
    """해당 실험군·역할 DB만 삭제·재생성하고 덤프를 적재한 뒤, 다시 덤프해 같은지 확인한다(다른 실험군 DB는 건드리지 않는다)."""
    env = os.environ if env is None else env
    report: dict = {"event": f"db_restore_{role}", "run_id": run_id, "group": group, "ok": False}
    try:
        admin = admin or admin_from_env(env)
        db = load_all(repo_root, ALL_ROLES)[db_key(group, role)]
        report["database"] = db.name
        reset_database(admin, db)
        if sql.strip():
            r = admin.run_script(sql, db.name)
            if not r.ok:
                raise DbCheckError(f"{db.group}: {role} DB 적재 실패 ({r.err[-300:]})")
        after = dump_role_database(group, role, env=env, repo_root=repo_root, admin=admin)
        want, got = hashlib.sha256(sql.encode()).hexdigest(), hashlib.sha256(after.encode()).hexdigest()
        report.update(expected_sha256=want, restored_sha256=got)
        if want != got:
            raise DbCheckError(f"{db.group}: {role} DB 복원 결과가 체크포인트와 다르다")
        report["ok"] = True
        return report
    except DbCheckError as e:
        report["error"] = str(e)
        raise
    finally:
        log_event(report, _secrets(env), log_path)


def check_all(*, env: dict | None = None, repo_root: Path = REPO_ROOT, admin: MysqlClient | None = None,
              log_path: Path = LOG_PATH) -> dict:
    """DB를 바꾸지 않고 세 실험군 × 세 역할(개발·테스트·평가)의 권한 분리와 교차 접근 차단을 검증한다."""
    env = os.environ if env is None else env
    report: dict = {"event": "db_isolation_check", "ok": False}
    try:
        dbs = load_all(repo_root, ALL_ROLES)
        admin = admin or admin_from_env(env)
        report["grants"] = verify_grants(admin, dbs)
        report["access"] = {}
        for g, db in dbs.items():
            try:
                report["access"][g] = verify_access(db, group_client(db, admin, env), dbs)
            except DbCheckError as e:
                report["access"][g] = {"ok": False, "errors": [str(e)]}
        report["ok"] = report["grants"]["ok"] and all(a["ok"] for a in report["access"].values())
        return report
    except DbCheckError as e:
        report["error"] = str(e)
        return report
    finally:
        log_event(report, _secrets(env), log_path)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty():
            stream.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="세 실험군의 권한 분리·교차 접근 차단 검증 (DB 변경 없음)")
    r = sub.add_parser("reset", help="실험군 개발·테스트 DB 삭제·재생성 후 검증")
    r.add_argument("--group", required=True, choices=GROUPS)
    args = ap.parse_args(argv)
    if args.cmd == "check":
        report = check_all()
    else:
        try:
            report = prepare_group_database(args.group)
        except DbCheckError as e:
            print(f"실패: {e}")
            return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    for w in report.get("grants", {}).get("warnings", []):
        print(f"[경고] {w}", file=sys.stderr)
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
