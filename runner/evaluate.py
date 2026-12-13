"""독립 외부 평가 연동 (PROJECT.md 10.1, 평가 README 10장, A/B/C 동일).

비공개 평가 프로젝트(별도 디렉터리, 기본 ai-agent-private-evaluation)의 HTTP 블랙박스 테스트를
단계 스냅샷에 대해 실행한다. 평가 코드·참조 구현·평가 결과는 개발 Agent·Review Agent에게 주지 않는다.

한 단계(S_N) 평가:
1. 평가 대상 수집: pytest --collect-only --stage N (main 국면)과 --phase post (재시작 후 국면). 둘의 합이 필수 평가
2. 실험군의 평가 DB만 재생성·검증 (개발·테스트 DB와 계정이 다르다, O-4)
3. (N ≥ 2, 직전 단계 스냅샷이 있으면) 직전 스냅샷 앱을 같은 평가 DB로 빌드·실행 → evalsuite.state로 seed 자료 생성 → 중지
   (단계 간 마이그레이션 데이터 보존 검사 MIG용. 실패하면 seed.json에 실패를 기록하고 MIG는 SKIPPED)
4. 현재 스냅샷 앱을 eval 프로파일 컨테이너에서 빌드·실행 (평가 DB 접속 정보와 평가마다 새 JWT_SECRET 하나만 전달,
   127.0.0.1의 임의 포트로만 공개). 3·4·6의 앱은 같은 JWT_SECRET을 쓴다
5. (N ≥ 3) 오류 주입 트리거(평가 프로젝트 evalsuite/fault_trigger.sql)를 관리자 계정으로 평가 DB에 설치
6. pytest main 국면 → evalsuite.state로 prep 자료 생성 → 앱 정상 종료(docker stop) → 같은 jar를 java -jar로 재시작
   → pytest --phase post (재시작 후 보존 검사 PER)
7. 결과 분류: 테스트별 PASS / FAIL / INFRA_ERROR / TEST_ERROR / SKIPPED (평가 프로젝트 conftest.py가 분류해 JSON으로 씀),
   평가 단위 OK / SERVER_START_FAILURE / INFRA_ERROR. 서버가 뜨지 않으면 모든 대상 테스트를 SKIPPED로 기록한다.

상세 결과(결과 JSON, pytest 출력, 앱 로그, seed/prep 자료)는 평가 프로젝트의 reports/<run_id>/에 저장한다.
관리자 저장소에는 요약과 테스트 ID별 상태만 남긴다(results/raw/evaluations.jsonl, test_results.jsonl).

환경 변수:
    EVAL_PROJECT_DIR   평가 프로젝트 경로 (WSL: /mnt/c/Users/<사용자>/Desktop/coding/ai-agent-private-evaluation)
    EVAL_PYTHON        pytest가 설치된 Python. 없으면 평가 프로젝트의 .venv/bin/python, .venv/Scripts/python.exe 순
                       (MySQL이 Windows에 있으면 Windows venv의 python.exe여야 평가자 계정 @localhost로 접속된다)
                       평가 Python은 모두 격리 모드(-I)로 실행한다: 호스트의 PYTHONPATH·PYTHONHOME 등 PYTHON* 변수와
                       사용자 site-packages를 무시하고 평가 venv의 패키지만 쓴다. Windows 사용자 환경의 PYTHONPATH는
                       WSL에서 실행해도 Windows 프로세스에 전달되므로 환경 변수 정리만으로는 막을 수 없다.
                       -I는 현재 폴더를 모듈 경로에 넣지 않으므로, 평가 프로젝트 폴더(cwd)만 명시적으로 넣고 모듈을
                       실행한다(python_argv). 패키지 버전·경로는 config_problems가 requirements.txt와 대조한다
    EXPERIMENT_<G>_EVAL_DB_PASSWORD   실험군별 평가 DB 계정 비밀번호 (앱과 평가자 DB 검사가 같은 계정을 쓴다)
    RUNNER_DB_HOST / RUNNER_DB_PORT   평가자가 호스트에서 평가 DB에 접속할 주소 (기본 127.0.0.1:3306, 관리자와 같음)

재평가 (평가 테스트를 고친 뒤 같은 평가 버전으로 다시 평가):
    python3 runner/evaluate.py --run-id <run_id> [--stages S1-S7]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets as pysecrets
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

RUNNER_DIR = Path(__file__).resolve().parent
REPO_ROOT = RUNNER_DIR.parent
sys.path.insert(0, str(REPO_ROOT / "sandbox"))

import launch  # noqa: E402
import hostfs  # noqa: E402
from agent_env import build_agent_env, env_file, scrubbed_host_env  # noqa: E402
from metrics import mask  # noqa: E402

EVAL_FILES = ("pytest.ini", "conftest.py", "requirements.txt")
EVAL_DIRS = ("tests", "evalsuite")  # 평가 버전 해시에 포함하는 디렉터리 (테스트와 공통 모듈)
FAULT_SQL = Path("evalsuite") / "fault_trigger.sql"
FAULT_CLEANUP_SQL = Path("evalsuite") / "fault_cleanup.sql"  # 평가 종료 후 트리거 제거
FAULT_MIN_STAGE = 3  # transfers 테이블이 생기는 단계
MAINTAINABILITY_STAGE = 7  # 리팩토링 단계: 직전 단계 대비 유지보수성 지표(기능 통과율과 합산하지 않는다)
TEST_ID = re.compile(r"test_([A-Z]{2,4}\d{2})_")
APP_PORT = "8080/tcp"
JAR = "\"$(ls build/libs/*.jar | grep -v -- '-plain' | head -n 1)\""
START_APP = f"./gradlew --no-daemon -q bootJar -x test && exec java -jar {JAR}"
RESTART_APP = f"exec java -jar {JAR}"  # 재시작: 다시 빌드하지 않고 같은 jar
STOP_TIMEOUT_S = 30
STATE_TIMEOUT_S = 300
TEST_STATUSES = ("PASS", "FAIL", "INFRA_ERROR", "TEST_ERROR", "SKIPPED")
# 단계 평가 결과 분류 (평가 README §10.1, 재시도 정책은 docs/EVALUATION_POLICY.md)
OUTCOMES = ("PASS", "DEFECT", "INFRA_ERROR", "TEST_ERROR", "UNDETERMINED", "NOT_RUN", "TIMEOUT")


def eval_dir_from(env: dict) -> Path | None:
    d = env.get("EVAL_PROJECT_DIR")
    return Path(d) if d else None


def eval_python(eval_dir: Path, env: dict) -> str | None:
    if env.get("EVAL_PYTHON"):
        return env["EVAL_PYTHON"]
    for c in (eval_dir / ".venv" / "bin" / "python", eval_dir / ".venv" / "Scripts" / "python.exe"):
        if c.exists():
            return str(c)
    return None


# 평가 Python 격리 실행 (-I = -E -s -P). -m 대신 이 코드로 모듈을 실행해, 예전 `python -m`처럼 평가 프로젝트
# 폴더(cwd)만 sys.path 맨 앞에 둔다. 사용: python -I -c RUN_MODULE <모듈> <인자...>
PYTHON_ISOLATION = "-I"
RUN_MODULE = ("import os, runpy, sys; sys.path.insert(0, os.getcwd()); sys.argv = sys.argv[1:]; "
              "runpy.run_module(sys.argv[0], run_name='__main__', alter_sys=True)")
# 평가에 쓰는 패키지 (배포 이름, import 이름)
EVAL_PACKAGES = (("pytest", "pytest"), ("requests", "requests"), ("PyMySQL", "pymysql"))
PACKAGE_CODE = r"""
import importlib.metadata as md, importlib.util as iu, json, os, sys
def inside(path):
    p, root = os.path.normcase(os.path.abspath(path)), os.path.normcase(os.path.abspath(sys.prefix))
    return p.startswith(root + os.sep)
out = {"isolated": bool(sys.flags.isolated), "ignore_environment": bool(sys.flags.ignore_environment),
       "no_user_site": bool(sys.flags.no_user_site), "prefix": sys.prefix, "base_prefix": sys.base_prefix,
       "executable": sys.executable, "version": sys.version.split()[0], "packages": {}}
for dist, mod in json.loads(sys.argv[1]):
    info = {"version": None, "module_path": None, "dist_path": None}
    try:
        d = md.distribution(dist)
        info["version"], info["dist_path"] = d.version, str(d.locate_file(""))
    except md.PackageNotFoundError:
        pass
    spec = iu.find_spec(mod)
    info["module_path"] = spec.origin if spec else None
    info["in_env"] = bool(info["module_path"] and info["dist_path"] and inside(info["module_path"])
                          and inside(info["dist_path"]))
    out["packages"][dist] = info
print(json.dumps(out))
"""


def python_argv(python: str, args: list[str]) -> list[str]:
    """평가 Python 명령. 항상 격리 모드(-I). `-m 모듈`은 cwd를 경로에 넣는 RUN_MODULE로 바꾼다."""
    if args[:1] == ["-m"]:
        return [python, PYTHON_ISOLATION, "-c", RUN_MODULE, *args[1:]]
    return [python, PYTHON_ISOLATION, *args]


def required_packages(eval_dir: Path) -> dict[str, str]:
    """평가 프로젝트 requirements.txt의 고정 버전 (이름 소문자 → 버전). 파일이 없으면 빈 dict."""
    f = eval_dir / "requirements.txt"
    if not f.is_file():
        return {}
    out = {}
    for line in f.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^\s*([A-Za-z0-9_.-]+)\s*==\s*([^\s;#]+)", line)
        if m:
            out[m.group(1).lower()] = m.group(2)
    return out


def package_report(eval_dir: Path, env: dict, python: str | None = None) -> dict:
    """평가 Python(격리 모드)에서 실제로 import되는 pytest·requests·PyMySQL의 버전과 경로."""
    python = python or eval_python(eval_dir, env)
    try:
        r = subprocess.run(python_argv(python, ["-c", PACKAGE_CODE, json.dumps(EVAL_PACKAGES)]), cwd=eval_dir,
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
                           env={**scrubbed_host_env(env), "PYTHONIOENCODING": "utf-8"})
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"error": type(e).__name__}
    try:
        return json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"error": f"종료 코드 {r.returncode}: {r.stderr[-300:]}"}


def package_problems(report: dict, required: dict[str, str]) -> list[str]:
    if report.get("error"):
        return [f"외부 평가: 평가 Python 패키지 확인 실패 ({report['error']})"]
    problems = []
    if not report.get("isolated"):
        problems.append("외부 평가: 평가 Python이 격리 모드(-I)로 실행되지 않았다")
    pk = {k.lower(): v for k, v in (report.get("packages") or {}).items()}
    for name, want in required.items():
        info = pk.get(name)
        if info is None:
            continue  # 평가 실행에 쓰지 않는 패키지는 버전만 고정 대상 (여기서는 확인하지 않음)
        if info.get("version") != want:
            problems.append(f"외부 평가: {name} 버전이 requirements.txt와 다르다 (현재 {info.get('version')}, 필요 {want})")
        elif not info.get("in_env"):
            problems.append(f"외부 평가: {name}을 평가 Python 환경 밖에서 읽는다 ({info.get('module_path')})")
    return problems


def config_problems(env: dict, repo_root: Path = REPO_ROOT) -> list[str]:
    d = eval_dir_from(env)
    if not d:
        return ["외부 평가: EVAL_PROJECT_DIR가 없다 (평가 없이 돌리려면 --skip-evaluation, 나중에 evaluate.py로 재평가)"]
    problems = []
    if not (d / "conftest.py").is_file() or not (d / "tests").is_dir():
        problems.append(f"외부 평가: {d}에 conftest.py·tests/가 없다")
    rd = d.resolve()
    if rd == repo_root.resolve() or repo_root.resolve() in rd.parents:
        problems.append("외부 평가 프로젝트는 관리자 저장소 밖에 있어야 한다")
    py = eval_python(d, env)
    if not py or not Path(py).exists():
        problems.append("외부 평가: pytest가 설치된 Python이 없다 (EVAL_PYTHON 또는 평가 프로젝트 .venv)")
    elif not problems:
        problems += package_problems(package_report(d, env, py), required_packages(d))
    return problems


def version_problems(settings: dict, eval_dir: Path | None, repeat: int | None) -> list[str]:
    """본 실험(repeat ≥ 1)은 run_settings.json pinned.eval_version과 같은 평가 버전으로만 평가한다."""
    pinned = (settings.get("pinned") or {}).get("eval_version")
    if eval_dir is None or not (eval_dir / "tests").is_dir():
        return []  # config_problems가 따로 알린다
    actual = eval_version(eval_dir)
    if pinned and pinned != actual:
        return [f"외부 평가 버전이 고정값과 다르다: 현재 {actual}, 고정 {pinned} (평가 코드를 바꿨다면 버전을 다시 고정)"]
    if not pinned and (repeat or 0) >= 1:
        return [f"본 실험(repeat ≥ 1)은 평가 버전을 고정해야 한다: run_settings.json pinned.eval_version에 {actual} "
                "(python3 runner/evaluate.py --print-version)"]
    return []


def eval_version(eval_dir: Path) -> str:
    """평가 버전 = 평가 코드 파일(루트 설정 파일 + tests/·evalsuite/ 아래 전체) 내용의 해시.
    평가 프로젝트가 Git 저장소가 아니어도, 커밋하지 않은 수정이 있어도 실제로 실행되는 내용을 구별한다."""
    h = hashlib.sha256()
    files = [eval_dir / f for f in EVAL_FILES if (eval_dir / f).is_file()]
    for d in EVAL_DIRS:
        if (eval_dir / d).is_dir():
            files += sorted(f for f in (eval_dir / d).rglob("*")
                            if f.is_file() and "__pycache__" not in f.parts and f.suffix != ".pyc")
    for f in files:
        h.update(f.relative_to(eval_dir).as_posix().encode() + b"\0" + f.read_bytes() + b"\0")
    return h.hexdigest()[:16]


def test_id(name: str) -> str:
    m = TEST_ID.search(name)
    return m.group(1) if m else name


def parse_collect(output: str) -> list[str]:
    return [test_id(line.strip().rsplit("::", 1)[1]) for line in output.splitlines() if "::" in line]


def parse_results(text: str) -> dict[str, str]:
    """평가 프로젝트 conftest.py가 쓴 결과 JSON → 테스트 ID별 상태. 알 수 없는 상태는 TEST_ERROR."""
    tests = json.loads(text).get("tests") or {}
    return {tid: (rec.get("status") if rec.get("status") in TEST_STATUSES else "TEST_ERROR")
            for tid, rec in tests.items()}


def summarize(required: list[str], results: dict[str, str]) -> dict:
    """결과가 없는 필수 테스트는 SKIPPED(미실행)다. 통과율 분모는 필수 테스트 전체."""
    tests = {t: results.get(t, "SKIPPED") for t in required}
    counts = {s: sum(1 for v in tests.values() if v == s) for s in TEST_STATUSES}
    areas: dict[str, list[int]] = {}  # 평가 영역 = 테스트 ID 접두어(AUTH, PNT, TRF, CON, IDP, HIS, CNL, MIG, PER, ...)
    for t, s in tests.items():
        a = areas.setdefault(re.sub(r"\d+$", "", t), [0, 0])
        a[0] += 1
        a[1] += s == "PASS"
    return {"required_tests": len(required), "passed": counts["PASS"], "failed": counts["FAIL"],
            "infra_errors": counts["INFRA_ERROR"], "test_errors": counts["TEST_ERROR"], "skipped": counts["SKIPPED"],
            "pass_rate": round(counts["PASS"] / len(required) * 100, 2) if required else None,
            "area_pass_rates": {a: round(p / r * 100, 2) for a, (r, p) in sorted(areas.items())}, "tests": tests}


# 앱 기동 실패 원인 분류 (평가 README 10.1: 앱 자체의 빌드·시작 실패와 평가 인프라 문제를 구분한다).
# 원인을 확정할 수 없으면 UNKNOWN이고, UNKNOWN은 구현 결함으로 세지 않는다.
_INFRA_SIGNS = (
    "No space left on device", "Cannot connect to the Docker daemon", "OCI runtime", "Could not create the Java Virtual Machine",
)
_UNCLEAR_SIGNS = (  # 코드와 환경 어느 쪽 원인일 수도 있다
    "Communications link failure", "Connection refused", "Access denied for user", "Unknown database",
    "Could not resolve", "No cached version", "Could not download", "OutOfMemoryError",
    "Unable to obtain connection from database", "Got timeout reading communication packets",
)
_CODE_SIGNS = (
    "Compilation failed", "compileJava FAILED", "APPLICATION FAILED TO START", "BeanCreationException",
    "UnsatisfiedDependencyException", "FlywayException", "FlywayValidateException", "Schema-validation",
    "SchemaManagementException", "Migration checksum mismatch",
)


def classify_start_failure(log_text: str, returncode: int | None, timed_out: bool) -> str:
    """앱 기동 실패 → CODE_DEFECT(앱 빌드·설정·시작 오류) / INFRA(평가 환경) / TIMEOUT(기동 대기 초과) / UNKNOWN."""
    if returncode == 137 or any(s in log_text for s in _INFRA_SIGNS):
        return "INFRA"  # OOM 강제 종료(137)·디스크·Docker·JVM 기동 실패
    if any(s in log_text for s in _UNCLEAR_SIGNS):
        return "UNKNOWN"
    if timed_out:
        return "TIMEOUT"  # 기동 대기 시간 초과: 코드(무한 대기)와 환경(자원 부족) 모두 가능 → 결함으로 단정하지 않는다
    if any(s in log_text for s in _CODE_SIGNS):
        return "CODE_DEFECT"
    return "UNKNOWN"  # 흔적 없는 종료 등


def actual_success(ev: dict | None) -> bool | None:
    """독립 평가 기준 실제 작업 성공 여부. True: 필수 평가 전부 PASS, False: 구현 결함 확인, None: 판정 불가.

    - FAIL이 하나라도 있으면 False(구현 결함 확인).
    - 앱 기동 실패는 원인이 CODE_DEFECT일 때만 False, 그 외는 None.
    - FAIL 없이 INFRA_ERROR·TEST_ERROR·SKIPPED가 있으면 None(평가 인프라 오류·평가 테스트 오류·미실행 → 결함으로 단정하지 않음).
    - 평가 단위 인프라 오류·평가 생략·평가 기록 없음은 None.
    """
    if not ev:
        return None
    status = ev.get("status")
    if status == "SERVER_START_FAILURE":
        return False if ev.get("start_failure_cause") == "CODE_DEFECT" else None
    if status != "OK" or not ev.get("required_tests"):
        return None
    if ev.get("failed"):
        return False
    if ev.get("infra_errors") or ev.get("test_errors") or ev.get("skipped"):
        return None
    return ev.get("passed") == ev["required_tests"]


def outcome(ev: dict | None) -> str:
    """단계 평가 하나의 분류 (OUTCOMES). 여러 원인이 겹치면 앞의 것이 우선한다.

    DEFECT        구현 결함 확인: FAIL 테스트가 있거나 앱 기동 실패 원인이 CODE_DEFECT
    INFRA_ERROR   평가 인프라 오류: 평가 단위 INFRA_ERROR, INFRA_ERROR 테스트, 기동 실패 원인 INFRA
    TIMEOUT       시간 초과: 앱 기동 대기·평가 테스트 실행 상한 초과 (요청 하나의 응답 지연은 NFR-02 FAIL)
    TEST_ERROR    평가 테스트 자체의 오류
    UNDETERMINED  판정 불가: 원인을 알 수 없는 기동·재시작 실패
    NOT_RUN       미실행: 전제 자료 없음 등으로 실행하지 못한 테스트가 있음, 또는 평가 생략
    PASS          필수 평가 전부 통과
    """
    if not ev or ev.get("status") in (None, "SKIPPED"):
        return "NOT_RUN"
    status, cause = ev["status"], ev.get("start_failure_cause")
    restart = ev.get("restart_failure_cause")
    if ev.get("failed") or (status == "SERVER_START_FAILURE" and cause == "CODE_DEFECT"):
        return "DEFECT"
    if status == "INFRA_ERROR" or ev.get("infra_errors") or cause == "INFRA" or restart == "INFRA":
        return "INFRA_ERROR"
    if status == "TIMEOUT" or "TIMEOUT" in (cause, restart):
        return "TIMEOUT"
    if ev.get("test_errors"):
        return "TEST_ERROR"
    if status == "SERVER_START_FAILURE" or restart == "UNKNOWN":
        return "UNDETERMINED"
    if ev.get("skipped"):
        return "NOT_RUN"
    return "PASS" if status == "OK" and ev.get("passed") == ev.get("required_tests") else "UNDETERMINED"


def retry_eligible(ev: dict) -> bool:
    """재시도 정책 (본 실험 전 고정): 결함 증거(FAIL·CODE_DEFECT)가 없고 원인이 인프라·시간 초과·불명일 때만.
    TEST_ERROR(평가 코드 문제)와 설정 오류(평가 버전 불일치 등, retryable=False)는 재시도하지 않는다.
    seed 실패는 직전 단계 앱이 인프라·시간 초과·불명 원인으로 기동하지 못했을 때만 재시도한다."""
    if ev.get("retryable") is False:
        return False
    o = outcome(ev)
    if o in ("INFRA_ERROR", "TIMEOUT", "UNDETERMINED"):
        return True
    if o == "NOT_RUN":
        return ev.get("seed") is False and ev.get("seed_failure_cause") in ("INFRA", "TIMEOUT", "UNKNOWN",
                                                                             "CONTAINER_ERROR")
    return False


def false_completion(completion_confirmed: bool, success: bool | None) -> bool | None:
    """평가 README 10.3 / PROJECT.md 10.3: 완료 선언이 없거나 판정 불가면 None."""
    if not completion_confirmed or success is None:
        return None
    return not success


def regressions(prev: dict[str, str] | None, cur: dict[str, str]) -> list[str]:
    """이전 단계 평가에서 PASS였는데 이번에 PASS가 아닌 테스트(실행 불가 포함, PROJECT.md 10.5)."""
    return sorted(t for t, s in (prev or {}).items() if s == "PASS" and t in cur and cur[t] != "PASS")


def _extract(tar_path: Path, dest: Path) -> Path:
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    os.chmod(dest, 0o700) if os.name != "nt" else None
    with tarfile.open(tar_path) as tar:
        kwargs = {"filter": "tar"} if hasattr(tarfile, "tar_filter") else {}
        tar.extractall(dest, **kwargs)
    return dest / "workspace"


def _docker_port(name: str, env: dict) -> str | None:
    r = subprocess.run(["docker", "port", name, APP_PORT], capture_output=True, text=True, env=env)
    lines = [l for l in r.stdout.splitlines() if l.startswith("127.0.0.1:")]
    return lines[0] if r.returncode == 0 and lines else None


def _responds(url: str) -> bool:
    try:
        urllib.request.urlopen(url, timeout=3)
        return True
    except urllib.error.HTTPError:
        return True  # 401·404 등 HTTP 응답이 오면 서버는 떠 있다
    except (urllib.error.URLError, ConnectionError, TimeoutError, OSError):
        return False


@dataclass(frozen=True)
class EvalDb:
    """평가 DB: 앱 컨테이너가 쓰는 URL과, 평가자가 호스트에서 DB 검사에 쓰는 주소. 계정은 같다(실험군 평가 계정)."""
    name: str
    username: str
    password: str
    url_container: str
    host: str
    port: int


def eval_db_from_config(group: str, env: dict) -> EvalDb:
    from db import ALL_ROLES, db_key, load_all
    d = load_all(roles=ALL_ROLES)[db_key(group, "eval")]
    return EvalDb(d.name, d.username, d.password(env), d.url_container,
                  env.get("RUNNER_DB_HOST", "127.0.0.1"), int(env.get("RUNNER_DB_PORT", "3306")))


class _App:
    """eval 프로파일 컨테이너 하나(빌드·실행). 표준 출력·오류는 로그 파일로."""

    def __init__(self, ev: "Evaluator", app_dir: Path, name: str, log_path: Path, env_path: Path, command: str):
        self.ev, self.name, self.log_path = ev, name, log_path
        cmd = launch.build_command(ev.profile, app_dir, ["bash", "-lc", command], repo_root=ev.repo_root,
                                   name=name, env_file=env_path)
        self.log = open(log_path, "w", encoding="utf-8")
        self.proc = subprocess.Popen(cmd, env=ev.host_env, stdin=subprocess.DEVNULL, stdout=self.log,
                                     stderr=subprocess.STDOUT, text=True)
        self.url: str | None = None

    def wait_ready(self, timeout_s: int) -> tuple[str, str | None]:
        """("UP", None) / ("CONTAINER_ERROR", 상세) / ("FAILED", 원인 분류) — 원인 분류는 classify_start_failure."""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                break
            addr = self.url or _docker_port(self.name, self.ev.host_env)
            if addr:
                self.url = addr
                if _responds(f"http://{addr}/"):
                    return "UP", None
            time.sleep(2)
        log_text = self.log_path.read_text(encoding="utf-8", errors="replace")
        if self.proc.poll() is not None:
            if self.proc.returncode in (125, 126, 127):
                return "CONTAINER_ERROR", f"평가 컨테이너 실행 실패({self.proc.returncode})"
            return "FAILED", classify_start_failure(log_text, self.proc.returncode, False)
        return "FAILED", classify_start_failure(log_text, None, True)

    def stop(self) -> None:
        """정상 종료(SIGTERM, 시간 초과 시 SIGKILL). --rm 컨테이너라 종료 후 이름을 다시 쓸 수 있다."""
        if self.proc.poll() is None:
            subprocess.run(["docker", "stop", "-t", str(STOP_TIMEOUT_S), self.name], capture_output=True,
                           env=self.ev.host_env)
        try:
            self.proc.wait(timeout=STOP_TIMEOUT_S + 30)
        except subprocess.TimeoutExpired:
            subprocess.run(["docker", "kill", self.name], capture_output=True, env=self.ev.host_env)
            self.proc.kill()
        self.log.close()


class Evaluator:
    """단계 스냅샷 하나를 평가한다. Runner(stages.py)가 단계마다 호출하고, CLI 재평가도 같은 경로를 쓴다.

    reset_eval_db(): 평가 DB 재생성·검증 (실패 시 예외)
    install_fault_trigger(sql): 관리자 계정으로 평가 DB에 SQL 실행 (구분자 //, 실패 시 예외).
                                평가가 끝나면 같은 수단으로 fault_cleanup.sql을 실행해 트리거를 지운다.
                                테스트가 끝난 뒤 같은 수단으로 평가 DB 응답을 확인한다(_db_alive).
    재시도: settings.evaluation.infra_retry_max(기본 0)회까지, retry_eligible일 때만. 최종 결과는 마지막 시도이고
            모든 시도는 rec["attempts"]에 남는다(통과한 시도를 골라 쓰지 않는다).
    eval_db: 기본은 experiments/<G>/config.json의 eval_database와 EXPERIMENT_<G>_EVAL_DB_PASSWORD.
             평가 프로젝트의 로컬 검증(참조 구현·결함 변형)은 일회용 DB를 넘긴다.
    """

    def __init__(self, *, group: str, run_id: str, env: dict, workspace_root: Path, settings: dict,
                 reset_eval_db, secrets: list[str], install_fault_trigger=None, eval_db: EvalDb | None = None,
                 repo_root: Path = REPO_ROOT):
        self.group, self.run_id, self.env = group, run_id, env
        self.workspace_root, self.repo_root = workspace_root, repo_root
        self.cfg = settings["evaluation"]
        self.pinned_version = (settings.get("pinned") or {}).get("eval_version")
        self.reset_eval_db, self.install_fault_trigger = reset_eval_db, install_fault_trigger
        self.secrets = list(secrets)
        self.eval_dir = eval_dir_from(env)
        self.python = eval_python(self.eval_dir, env) if self.eval_dir else None
        self.profile = launch.load_profile("eval")
        self.host_env = scrubbed_host_env(env)
        self._eval_db = eval_db

    def _db_alive(self) -> tuple[bool | None, str | None]:
        """평가 DB가 지금 응답하는지 (관리자 계정, SELECT 1). 확인 수단이 없으면 (None, None)."""
        if self.install_fault_trigger is None:
            return None, None
        try:
            self.install_fault_trigger("SELECT 1//")
            return True, None
        except Exception as e:  # noqa: BLE001 - DB 연결 끊김·컨테이너 소멸 등
            return False, mask(str(e), self.secrets)[:300]

    # ------------------------------------------------------------ 하위 프로세스
    def _native(self, path: Path) -> str:
        return hostfs.for_native_program(path, self.python)

    def _eval_env(self, extra: dict[str, str]) -> dict[str, str]:
        env = {**self.host_env, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8", **extra}
        if self.python.lower().endswith(".exe") and not hostfs.is_windows():
            # WSL → Windows 실행 파일에는 WSLENV에 적은 변수만 전달된다
            names = [k for k in extra] + ["PYTHONDONTWRITEBYTECODE", "PYTHONIOENCODING"]
            env["WSLENV"] = ":".join([v for v in [self.host_env.get("WSLENV", "")] if v] + names)
        return env

    def _py(self, args: list[str], timeout: int, extra_env: dict[str, str] | None = None):
        return subprocess.run(python_argv(self.python, args), cwd=self.eval_dir, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout,
                              env=self._eval_env(extra_env or {}))

    def _pytest(self, args: list[str], timeout: int, extra_env: dict[str, str] | None = None):
        return self._py(["-m", "pytest", *args, "-p", "no:cacheprovider"], timeout, extra_env)

    def _state(self, stage: int, url: str, out: Path, log: Path) -> None:
        """seed/prep 자료 생성. 실패는 out의 ok:false로 남고 관련 테스트는 SKIPPED가 된다."""
        try:
            r = self._py(["-m", "evalsuite.state", "--stage", str(stage), "--base-url", f"http://{url}",
                          "--out", self._native(out)], STATE_TIMEOUT_S)
            log.write_text(mask(r.stdout + r.stderr, self.secrets), encoding="utf-8")
        except (OSError, subprocess.TimeoutExpired) as e:
            log.write_text(f"자료 생성 실패: {type(e).__name__}", encoding="utf-8")
        if not out.is_file():
            out.write_text(json.dumps({"ok": False, "stage": stage, "error": "자료 생성 프로세스 실패"}), encoding="utf-8")

    def _maintainability(self, app_dir: Path, prev_dir: Path | None, out: Path) -> dict:
        """정적 지표(evalsuite.maintainability). 실패해도 기능 평가에는 영향이 없고 error로만 남긴다."""
        args = ["-m", "evalsuite.maintainability", "--after", self._native(app_dir), "--out", self._native(out)]
        if prev_dir is not None:
            args += ["--before", self._native(prev_dir)]
        try:
            r = self._py(args, 300)
            if r.returncode != 0 or not out.is_file():
                return {"error": f"종료 코드 {r.returncode}: {mask(r.stderr[-300:], self.secrets)}"}
            data = json.loads(out.read_text(encoding="utf-8"))
            return {k: data[k] for k in ("summary_before", "summary_after", "delta") if k in data}
        except (OSError, subprocess.TimeoutExpired, ValueError) as e:
            return {"error": type(e).__name__}

    # ------------------------------------------------------------ 평가
    def __call__(self, stage: str, tar_path: Path, snapshot_id: str, prev_tar: Path | None = None) -> dict:
        retry_max = int(self.cfg.get("infra_retry_max", 0))
        attempts = []
        for k in range(1, retry_max + 2):
            rec = self._attempt(stage, tar_path, snapshot_id, prev_tar, "" if k == 1 else f"attempt-{k}")
            rec["outcome"] = outcome(rec)
            attempts.append({"attempt": k, "status": rec["status"], "outcome": rec["outcome"], "detail": rec["detail"],
                             "start_failure_cause": rec["start_failure_cause"],
                             "restart_failure_cause": rec["restart_failure_cause"], "seed": rec["seed"],
                             "seed_failure_cause": rec.get("seed_failure_cause"), "failed": rec["failed"],
                             "infra_errors": rec["infra_errors"], "skipped": rec["skipped"],
                             "report_dir": rec["report_dir"], "fault_trigger_removed": rec["fault_trigger_removed"]})
            if not retry_eligible(rec):
                break
        rec["attempts"] = attempts
        rec["retries"] = len(attempts) - 1
        return rec

    def _attempt(self, stage: str, tar_path: Path, snapshot_id: str, prev_tar: Path | None, sub: str) -> dict:
        t0 = time.monotonic()
        n = int(stage.lstrip("S"))
        report_dir = self.eval_dir / "reports" / self.run_id / sub if sub else self.eval_dir / "reports" / self.run_id
        report_dir.mkdir(parents=True, exist_ok=True)
        state_dir = report_dir / f"{stage}.state"
        rec = {"status": None, "eval_version": eval_version(self.eval_dir), "snapshot_id": snapshot_id,
               "report_dir": f"reports/{self.run_id}" + (f"/{sub}" if sub else ""), "startup_time_ms": None,
               "test_time_ms": None, "pytest_exit": None, "pytest_post_exit": None, "start_failure_cause": None,
               "restart_failure_cause": None, "seed": None, "seed_failure_cause": None,
               "fault_trigger_removed": None, "detail": None}
        required: list[str] = []

        def finish(status, results, detail=None, retryable=None):
            rec.update(status=status, detail=detail, **summarize(required, results),
                       eval_time_ms=round((time.monotonic() - t0) * 1000))
            if retryable is not None:
                rec["retryable"] = retryable
            return rec

        if self.pinned_version and rec["eval_version"] != self.pinned_version:
            return finish("INFRA_ERROR", {}, f"평가 버전이 고정값과 다르다(실행 중 평가 코드 변경): 현재 {rec['eval_version']}, "
                          f"고정 {self.pinned_version}", retryable=False)

        try:
            c_main = self._pytest(["--collect-only", "-q", "--stage", str(n)], 300)
            c_post = self._pytest(["--collect-only", "-q", "--stage", str(n), "--phase", "post"], 300)
        except (OSError, subprocess.TimeoutExpired) as e:
            return finish("INFRA_ERROR", {}, f"평가 테스트 수집 실패: {e}")
        main_ids, post_ids = parse_collect(c_main.stdout), parse_collect(c_post.stdout)
        required = main_ids + post_ids
        if c_main.returncode != 0 or c_post.returncode not in (0, 5) or not main_ids:  # 5 = 수집된 테스트 없음
            return finish("INFRA_ERROR", {}, f"평가 테스트 수집 실패(종료 코드 {c_main.returncode}/{c_post.returncode}): "
                          + mask((c_main.stdout + c_main.stderr)[-500:], self.secrets), retryable=False)
        try:
            self.reset_eval_db()
            edb = self._eval_db or eval_db_from_config(self.group, self.env)
        except Exception as e:  # DbCheckError 등
            return finish("INFRA_ERROR", {}, f"평가 DB 준비 실패: {mask(str(e), self.secrets)}")

        if state_dir.exists():
            shutil.rmtree(state_dir)
        state_dir.mkdir(parents=True)
        work = self.workspace_root / f".eval-{self.run_id}-{stage.lower()}"
        prev_work = self.workspace_root / f".eval-{self.run_id}-{stage.lower()}-prev"
        name = f"eval-{self.run_id}-{stage.lower()}"
        logs = {k: report_dir / f"{stage}.{k}.log" for k in ("app", "prev-app", "restart-app")}
        apps: list[_App] = []
        trigger_installed = False
        try:
            app_dir = _extract(tar_path, work)
            prev_dir = _extract(prev_tar, prev_work) if prev_tar and n >= 2 and prev_tar.is_file() else None
            app_env = build_agent_env(self.group, "eval", env=self.env) if self._eval_db is None else {
                "DB_URL": edb.url_container, "DB_USERNAME": edb.username, "DB_PASSWORD": edb.password,
                "JWT_SECRET": pysecrets.token_urlsafe(48)}
            self.secrets += [app_env["JWT_SECRET"], edb.password]
            test_env = {"EVAL_DB_HOST": edb.host, "EVAL_DB_PORT": str(edb.port), "EVAL_DB_NAME": edb.name,
                        "EVAL_DB_USER": edb.username, "EVAL_DB_PASSWORD": edb.password,
                        "EVAL_JWT_SECRET": app_env["JWT_SECRET"]}
            common = ["--stage", str(n), "-q", "--state-dir", self._native(state_dir),
                      "--source-dir", self._native(app_dir)]
            if prev_dir is not None:
                common += ["--prev-source-dir", self._native(prev_dir)]
            if n == MAINTAINABILITY_STAGE and (self.eval_dir / "evalsuite" / "maintainability.py").is_file():
                rec["maintainability"] = self._maintainability(app_dir, prev_dir, report_dir / f"{stage}.maintainability.json")
            with env_file(app_env, forbidden_dirs=[self.repo_root, app_dir] + ([prev_dir] if prev_dir else [])) as ef:
                # 3. 직전 단계 앱으로 seed 자료
                if prev_dir is not None:
                    prev = _App(self, prev_dir, name + "-prev", logs["prev-app"], ef, START_APP)
                    apps.append(prev)
                    state, why = prev.wait_ready(self.cfg["startup_timeout_s"])
                    if state == "UP":
                        self._state(n - 1, prev.url, state_dir / "seed.json", report_dir / f"{stage}.seed.log")
                    else:
                        (state_dir / "seed.json").write_text(json.dumps(
                            {"ok": False, "stage": n - 1, "error": f"직전 단계 앱 기동 실패({why})"}), encoding="utf-8")
                    prev.stop()
                    rec["seed"] = json.loads((state_dir / "seed.json").read_text(encoding="utf-8")).get("ok")
                    if not rec["seed"]:  # 직전 단계 앱 기동 실패 원인, 기동은 됐으면 자료 생성 실패(STATE_ERROR)
                        rec["seed_failure_cause"] = ("STATE_ERROR" if state == "UP" else
                                                     "CONTAINER_ERROR" if state == "CONTAINER_ERROR" else why)
                # 4. 현재 앱
                app = _App(self, app_dir, name, logs["app"], ef, START_APP)
                apps.append(app)
                state, why = app.wait_ready(self.cfg["startup_timeout_s"])
                rec["startup_time_ms"] = round((time.monotonic() - t0) * 1000)
                if state == "CONTAINER_ERROR":
                    return finish("INFRA_ERROR", {}, why)
                if state != "UP":
                    rec["start_failure_cause"] = why
                    if why == "INFRA":  # 평가 환경 문제는 구현 결함이 아니다 → 인프라 오류(실행 중단)
                        return finish("INFRA_ERROR", {}, "앱 기동 실패(평가 환경 원인)")
                    return finish("SERVER_START_FAILURE", {}, f"앱 기동 실패 [원인 분류: {why}]")
                # 5. 오류 주입 트리거
                if n >= FAULT_MIN_STAGE:
                    if self.install_fault_trigger is None:
                        return finish("INFRA_ERROR", {}, "오류 주입 트리거 설치 수단이 없다", retryable=False)
                    try:
                        trigger_installed = True  # 설치가 일부만 됐어도 정리한다
                        self.install_fault_trigger((self.eval_dir / FAULT_SQL).read_text(encoding="utf-8"))
                    except Exception as e:  # noqa: BLE001 - 관리자 권한·설정 문제
                        return finish("INFRA_ERROR", {}, f"오류 주입 트리거 설치 실패: {mask(str(e), self.secrets)}")
                # 6. main 국면
                t1 = time.monotonic()
                main_json, post_json = report_dir / f"{stage}.results.json", report_dir / f"{stage}.post.results.json"
                for p in (main_json, post_json):
                    p.unlink(missing_ok=True)
                try:
                    r = self._pytest(common + ["--base-url", f"http://{app.url}", "--app-log", self._native(logs["app"]),
                                               "--results-json", self._native(main_json)],
                                     self.cfg["test_timeout_s"], test_env)
                except subprocess.TimeoutExpired:
                    return finish("TIMEOUT", {}, f"평가 테스트(main) 실행 상한 {self.cfg['test_timeout_s']}초 초과")
                rec["pytest_exit"] = r.returncode
                (report_dir / f"{stage}.pytest.log").write_text(mask(r.stdout + r.stderr, self.secrets), encoding="utf-8")
                if r.returncode not in (0, 1) or not main_json.is_file():
                    return finish("INFRA_ERROR", {}, f"pytest 실행 오류(종료 코드 {r.returncode})")
                results = parse_results(main_json.read_text(encoding="utf-8"))
                # 재시작 후 국면
                if post_ids:
                    self._state(n, app.url, state_dir / "prep.json", report_dir / f"{stage}.prep.log")
                    app.stop()
                    again = _App(self, app_dir, name, logs["restart-app"], ef, RESTART_APP)
                    apps.append(again)
                    state, why = again.wait_ready(self.cfg["startup_timeout_s"])
                    if state != "UP":
                        cause = "INFRA" if state == "CONTAINER_ERROR" else why
                        rec["restart_failure_cause"] = cause
                        # 재시작 실패: 앱 원인이 확정되면 FAIL, 환경 원인이면 INFRA_ERROR, 불명이면 SKIPPED
                        post_status = {"CODE_DEFECT": "FAIL", "INFRA": "INFRA_ERROR"}.get(cause, "SKIPPED")
                        results.update({t: post_status for t in post_ids})
                    else:
                        try:
                            r2 = self._pytest(common + ["--phase", "post", "--base-url", f"http://{again.url}",
                                                        "--results-json", self._native(post_json)],
                                              self.cfg["test_timeout_s"], test_env)
                        except subprocess.TimeoutExpired:
                            return finish("TIMEOUT", results,
                                          f"평가 테스트(post) 실행 상한 {self.cfg['test_timeout_s']}초 초과")
                        rec["pytest_post_exit"] = r2.returncode
                        (report_dir / f"{stage}.post.pytest.log").write_text(mask(r2.stdout + r2.stderr, self.secrets),
                                                                             encoding="utf-8")
                        if r2.returncode not in (0, 1) or not post_json.is_file():
                            return finish("INFRA_ERROR", {}, f"재시작 후 pytest 실행 오류(종료 코드 {r2.returncode})")
                        results.update(parse_results(post_json.read_text(encoding="utf-8")))
                rec["test_time_ms"] = round((time.monotonic() - t1) * 1000)
                # 평가 도중 DB가 사라지면 요청 시간 초과가 FAIL로 기록된다. 그런 결과를 구현 결함으로 세지 않도록
                # 테스트 뒤 평가 DB 응답을 확인하고, 응답이 없으면 이번 시도 전체를 인프라 오류로 처리한다.
                alive, why = self._db_alive()
                rec["db_alive_after_tests"] = alive
                if alive is False:
                    return finish("INFRA_ERROR", {}, f"평가 중 평가 DB가 응답하지 않게 됨(테스트 결과는 판정에 쓰지 않음): {why}")
                return finish("OK", results)
        except subprocess.TimeoutExpired:
            return finish("TIMEOUT", {}, "평가 준비 단계 시간 초과")
        except (OSError, ValueError, tarfile.TarError) as e:
            return finish("INFRA_ERROR", {}, f"평가 준비 실패: {mask(str(e), self.secrets)}")
        finally:
            for a in apps:
                if a.proc.poll() is None:
                    subprocess.run(["docker", "kill", a.name], capture_output=True, env=self.host_env)
                    try:
                        a.proc.wait(timeout=60)
                    except subprocess.TimeoutExpired:
                        a.proc.kill()
                if not a.log.closed:
                    a.log.close()
            if trigger_installed:  # 평가 종료 후 오류 주입 트리거 정리 (다음 평가 전 DB 재생성과 별개로 바로 지운다)
                try:
                    self.install_fault_trigger((self.eval_dir / FAULT_CLEANUP_SQL).read_text(encoding="utf-8"))
                    rec["fault_trigger_removed"] = True
                except Exception as e:  # noqa: BLE001
                    rec["fault_trigger_removed"] = False
                    rec["fault_trigger_cleanup_error"] = mask(str(e), self.secrets)[:300]
            for log in logs.values():
                if log.exists():
                    log.write_text(mask(log.read_text(encoding="utf-8", errors="replace"), self.secrets)[-200_000:],
                                   encoding="utf-8")
            for f in state_dir.glob("*.json") if state_dir.exists() else []:
                os.chmod(f, 0o600)
            shutil.rmtree(work, ignore_errors=True)
            shutil.rmtree(prev_work, ignore_errors=True)


# ---------------------------------------------------------------- 재평가 CLI


def prev_snapshot(raw: Path, run_id: str, stage: str) -> Path | None:
    n = int(stage.lstrip("S"))
    if n < 2:
        return None
    p = raw / "runs" / run_id / f"S{n - 1}" / "snapshot.tar.gz"
    return p if p.is_file() else None


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty():
            stream.reconfigure(encoding="utf-8")
    import db
    import stages
    from workspace import default_workspace_root
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--run-id")
    ap.add_argument("--stages", default="S1-S7")
    ap.add_argument("--print-version", action="store_true",
                    help="EVAL_PROJECT_DIR의 현재 평가 버전만 출력 (run_settings.json pinned.eval_version에 고정)")
    args = ap.parse_args(argv)
    if args.print_version:
        d = eval_dir_from(os.environ)
        if not d:
            print("EVAL_PROJECT_DIR가 없다", file=sys.stderr)
            return 5
        print(eval_version(d))
        return 0
    if not args.run_id:
        ap.error("--run-id가 필요하다")
    raw = REPO_ROOT / "results" / "raw"
    runs = [json.loads(l) for l in (raw / "runs.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    run = next((r for r in reversed(runs) if r.get("run_id") == args.run_id and r.get("group")), None)
    if not run:
        print(f"실행 기록이 없다: {args.run_id}", file=sys.stderr)
        return 1
    problems = config_problems(os.environ)
    settings = stages.load_settings(REPO_ROOT)
    if not problems:
        problems = version_problems(settings, eval_dir_from(os.environ), run.get("repeat"))
    if problems:
        print("\n".join(problems), file=sys.stderr)
        return 5
    env = os.environ
    group = run["group"]
    secrets = [v for k, v in env.items() if v and (k.startswith("EXPERIMENT_") or k == "RUNNER_DB_ADMIN_PASSWORD")]
    ev = Evaluator(group=group, run_id=args.run_id, env=env, workspace_root=default_workspace_root(REPO_ROOT),
                   settings=settings, secrets=secrets,
                   reset_eval_db=lambda: db.reset_role_database(group, "eval", env=env, run_id=args.run_id),
                   install_fault_trigger=lambda sql: db.run_admin_sql(group, "eval", sql, env=env))
    prev = None
    rc = 0
    for st in stages.parse_stages(args.stages):
        tar = raw / "runs" / args.run_id / st / "snapshot.tar.gz"
        if not tar.is_file():
            continue
        snap = (raw / "runs" / args.run_id / st / "snapshot_id.txt")
        rec = ev(st, tar, snap.read_text().strip() if snap.is_file() else None, prev_snapshot(raw, args.run_id, st))
        rec.update(run_id=args.run_id, group=group, repeat=run.get("repeat"), stage=st, reevaluation=True,
                   regressions=regressions(prev, rec["tests"]))
        stages.write_evaluation(rec, secrets, raw)
        print(f"[{st}] {rec['status']} {rec['passed']}/{rec['required_tests']}", file=sys.stderr)
        prev = rec["tests"]
        if rec["status"] == "INFRA_ERROR":
            rc = 6
            break
    return rc


if __name__ == "__main__":
    sys.exit(main())
