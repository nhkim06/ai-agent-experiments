"""Agent 컨테이너에 전달할 환경 변수를 만든다.

원칙 (PROJECT.md 7.1, 모든 실험군 공통):
- 허용 목록에 있는 변수만, 해당 실험군의 값으로만 전달한다.
- Runner의 관리자 접속 정보와 다른 실험군의 값은 절대 포함하지 않는다.
- 값은 명령줄 인자가 아니라 env 파일로 넘긴다. env 파일은 저장소·작업 공간 밖의 임시 디렉터리에
  만들고 컨테이너에 마운트하지 않으며, 실행이 끝나면 지운다.
"""

from __future__ import annotations

import os
import secrets
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

from db import ALL_ROLES, GroupDb, db_key, load_all

# 개발 Agent 컨테이너에 전달할 수 있는 변수 이름 전체
DEV_ALLOWED = (
    "DB_URL", "DB_USERNAME", "DB_PASSWORD",
    "TEST_DB_URL", "TEST_DB_USERNAME", "TEST_DB_PASSWORD",
    "JWT_SECRET",
    "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN",
)
# Claude Code 인증: API 키 또는 구독 계정의 장기 토큰(`claude setup-token`) 중 있는 것을 넘긴다.
# 호스트의 ~/.claude 자격 증명 파일은 마운트하지 않는다(사용자 전역 설정·기록이 함께 노출되므로).
DEV_AUTH = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")
# Runner의 check 컨테이너(사후 check, C의 Harness 검증): Agent 코드의 테스트를 돌리므로 AI 인증은 넘기지 않는다.
CHECK_ALLOWED = tuple(k for k in DEV_ALLOWED if k not in DEV_AUTH)
# 외부 평가용 앱 컨테이너: 평가 DB만. 개발·테스트 DB와 AI 인증은 넘기지 않는다.
EVAL_ALLOWED = ("DB_URL", "DB_USERNAME", "DB_PASSWORD", "JWT_SECRET")
# Review Agent 컨테이너(읽기 전용)는 DB 접속 정보가 필요 없다.
REVIEW_ALLOWED = ("OPENAI_API_KEY", "CODEX_API_KEY")
# 제한 네트워크(agent-egress) 프로파일이 넣는 고정값. 비밀값이 아니며 실험군 간 차이는 프로파일에서만 온다.
PROXY_ALLOWED = ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "JAVA_TOOL_OPTIONS")

# 어떤 경우에도 컨테이너로 가면 안 되는 호스트 변수 이름
ADMIN_ONLY_PREFIXES = ("RUNNER_DB_", "EXPERIMENT_")


def _is_db_password(name: str) -> bool:
    return name.startswith("EXPERIMENT_") and name.endswith("_DB_PASSWORD")


def forbidden_values(group: str, env: dict, allowed_envs: tuple[str, ...] = ()) -> list[str]:
    """이 컨테이너에 나타나면 안 되는 값: 관리자 비밀번호와, 이 역할에 허용된 것 외의 모든 DB 비밀번호
    (다른 실험군의 모든 DB, 같은 실험군이라도 역할 밖의 DB — 예: 개발 Agent에게 평가 DB)."""
    values = [env.get("RUNNER_DB_ADMIN_PASSWORD", "")]
    values += [v for k, v in env.items() if _is_db_password(k) and k not in allowed_envs]
    allowed_values = {env.get(k) for k in allowed_envs}
    return [v for v in values if v and v not in allowed_values]


def build_agent_env(group: str, role: str = "dev", *, env: dict | None = None,
                    dbs: dict[str, GroupDb] | None = None,
                    proxy_env: dict[str, str] | None = None) -> dict[str, str]:
    """role: dev(개발 Agent) · check(Runner의 테스트 실행) · eval(외부 평가용 앱) · review(Codex)."""
    env = os.environ if env is None else env
    dbs = dbs or load_all(roles=ALL_ROLES)
    allowed_envs: tuple[str, ...] = ()
    if role in ("dev", "check"):
        db, test = dbs[group], dbs[db_key(group, "test")]
        out = {
            "DB_URL": db.url_container, "DB_USERNAME": db.username, "DB_PASSWORD": db.password(env),
            # 테스트는 계정·권한이 분리된 공개 테스트 DB를 쓴다(O-4). 컨테이너에는 Docker가 없어 Testcontainers 불가
            "TEST_DB_URL": test.url_container, "TEST_DB_USERNAME": test.username,
            "TEST_DB_PASSWORD": test.password(env),
            # 실행마다 새로 만드는 값이라 호스트 비밀과 무관하다
            "JWT_SECRET": secrets.token_urlsafe(48),
        }
        allowed_envs = (db.password_env, test.password_env)
        if role == "dev":
            out.update({k: env[k] for k in DEV_AUTH if env.get(k)})
            allowed = DEV_ALLOWED
        else:
            allowed = CHECK_ALLOWED
    elif role == "eval":
        db = dbs[db_key(group, "eval")]
        out = {"DB_URL": db.url_container, "DB_USERNAME": db.username, "DB_PASSWORD": db.password(env),
               "JWT_SECRET": secrets.token_urlsafe(48)}
        allowed_envs = (db.password_env,)
        allowed = EVAL_ALLOWED
    elif role == "review":
        # Codex CLI(0.174)의 `codex exec`는 OPENAI_API_KEY가 아니라 CODEX_API_KEY를 인증 헤더로 쓴다(2026-12-11 확인).
        # 호스트에 어느 이름으로 있든 컨테이너에는 CODEX_API_KEY 하나로 넘긴다.
        key = env.get("CODEX_API_KEY") or env.get("OPENAI_API_KEY")
        out = {"CODEX_API_KEY": key} if key else {}
        allowed = REVIEW_ALLOWED
    else:
        raise ValueError(f"알 수 없는 역할: {role}")
    if proxy_env:
        out.update(proxy_env)
        allowed = allowed + PROXY_ALLOWED
    validate_agent_env(group, out, allowed, env, allowed_envs)
    return out


def validate_agent_env(group: str, agent_env: dict[str, str], allowed: tuple[str, ...], env: dict,
                       allowed_envs: tuple[str, ...] = ()) -> None:
    extra = set(agent_env) - set(allowed)
    if extra:
        raise ValueError(f"허용되지 않은 변수: {sorted(extra)}")
    for name in agent_env:
        if name.startswith(ADMIN_ONLY_PREFIXES):
            raise ValueError(f"관리자 전용 변수 이름: {name}")
    bad = forbidden_values(group, env, allowed_envs)
    for name, value in agent_env.items():
        if any(b and b in value for b in bad):
            raise ValueError(f"{name}에 관리자 또는 다른 실험군의 비밀값이 들어 있다")
        if "\n" in value or "\r" in value:
            raise ValueError(f"{name}에 줄바꿈이 있어 env 파일로 전달할 수 없다")


@contextmanager
def env_file(agent_env: dict[str, str], *, forbidden_dirs: list[Path] = ()):
    """임시 env 파일을 만들고 블록이 끝나면 지운다. 저장소·작업 공간 안에는 만들지 않는다."""
    tmpdir = Path(tempfile.mkdtemp(prefix="agent-env-"))
    try:
        for d in forbidden_dirs:
            d = Path(d).resolve()
            if tmpdir.resolve() == d or d in tmpdir.resolve().parents:
                raise RuntimeError(f"env 파일 위치가 금지된 디렉터리 안이다: {tmpdir}")
        path = tmpdir / "agent.env"
        path.write_text("".join(f"{k}={v}\n" for k, v in agent_env.items()), encoding="utf-8")
        os.chmod(path, 0o600)
        yield path
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def scrubbed_host_env(env: dict | None = None) -> dict[str, str]:
    """docker CLI 같은 하위 프로세스에 넘길 호스트 환경. 비밀값과 관리자 변수를 뺀다."""
    env = os.environ if env is None else env
    drop_exact = set(DEV_ALLOWED) | set(REVIEW_ALLOWED) | {"MYSQL_PWD"}
    return {k: v for k, v in env.items()
            if k not in drop_exact and not k.startswith(ADMIN_ONLY_PREFIXES)}
