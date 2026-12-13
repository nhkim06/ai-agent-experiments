"""외부 평가 실제 환경 점검 (본 실험 전, 관리자 실행). 실제 평가 경로(Evaluator의 Windows Python 호출·WSLENV,
관리자 SQL, eval 프로파일)를 그대로 써서 확인한다. 비밀값은 출력하지 않는다.

    python3 runner/eval_preflight.py --group A --group B --group C     # 전체
    python3 runner/eval_preflight.py --containers-only                 # DB 없이 컨테이너 격리·네트워크만

점검 항목 (실험군마다)
  config        EVAL_PROJECT_DIR·EVAL_PYTHON·REFERENCE_PROJECT_DIR, 평가 버전 = pinned.eval_version
                (확정 단계 프롬프트 STAGE_PROMPTS_DIR도 컨테이너에서 보이지 않는지 eval_container에서 확인)
                평가 Python을 Runner와 같은 격리 모드(-I)로 실행해 pytest·requests·PyMySQL 버전이 requirements.txt와
                같고 평가 venv 안에서 읽히는지 확인(python_packages). 모든 평가 Python 호출은 Evaluator._py(-I)를 쓴다
  db_isolation  9개 계정의 권한 분리·교차 접근 차단 (db.py check와 같다)
  trigger       관리자 계정으로 평가 DB에 점검용 테이블·트리거 생성 (binlog 환경에서 CREATE TRIGGER 권한)
  evaluator     평가 Python(EVAL_PYTHON)이 WSLENV로 EVAL_DB_*를 받아 평가자 계정으로 접속, 트리거가 보이고 동작함,
                다른 실험군·역할 DB는 거부됨
  cleanup       점검용 트리거·테이블과 오류 주입 트리거(fault_cleanup.sql) 제거 후 평가자 계정에서 트리거 0개
공통
  eval_container  eval 프로파일 컨테이너: /mnt/c 없음, Docker 소켓 없음, 작업 공간·Gradle 볼륨만 마운트, 비공개 경로 없음
  egress          hardened·review: 직접 외부 접속 차단, 허용 도메인은 프록시로 통과, 그 밖의 도메인은 프록시가 거부
결과는 표준 출력(JSON)과 results/raw/eval_preflight.jsonl에 남긴다. 하나라도 실패하면 종료 코드 1.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

RUNNER = Path(__file__).resolve().parent
REPO_ROOT = RUNNER.parent
sys.path.insert(0, str(RUNNER))
sys.path.insert(0, str(REPO_ROOT / "sandbox"))

import db  # noqa: E402
import evaluate  # noqa: E402
import launch  # noqa: E402
import stages  # noqa: E402
from workspace import default_workspace_root  # noqa: E402

PROBE_TABLE, PROBE_TRIGGER = "eval_preflight_t", "eval_preflight_trg"
INSTALL = (f"CREATE TABLE IF NOT EXISTS {PROBE_TABLE} (id INT)//\n"
           f"DROP TRIGGER IF EXISTS {PROBE_TRIGGER}//\n"
           f"CREATE TRIGGER {PROBE_TRIGGER} BEFORE INSERT ON {PROBE_TABLE} FOR EACH ROW BEGIN "
           f"IF NEW.id = 777 THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'preflight'; END IF; END//\n")
REMOVE = f"DROP TRIGGER IF EXISTS {PROBE_TRIGGER}//\nDROP TABLE IF EXISTS {PROBE_TABLE}//\n"
EVALUATOR_CODE = r"""
import json, os
out = {"env_received": all(os.environ.get(k) for k in ("EVAL_DB_HOST", "EVAL_DB_PORT", "EVAL_DB_NAME", "EVAL_DB_USER",
                                                      "EVAL_DB_PASSWORD"))}
import pymysql
def conn(db):
    return pymysql.connect(host=os.environ["EVAL_DB_HOST"], port=int(os.environ["EVAL_DB_PORT"]),
                           user=os.environ["EVAL_DB_USER"], password=os.environ["EVAL_DB_PASSWORD"], database=db,
                           connect_timeout=10, autocommit=True)
c = conn(os.environ["EVAL_DB_NAME"]); cur = c.cursor()
cur.execute("SELECT CURRENT_USER()"); out["current_user"] = cur.fetchone()[0]
cur.execute("SELECT COUNT(*) FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA = DATABASE()")
out["triggers"] = cur.fetchone()[0]
if os.environ.get("PROBE_INSERT") == "1":
    try:
        cur.execute("INSERT INTO eval_preflight_t VALUES (777)"); out["trigger_fires"] = False
    except pymysql.MySQLError as e:
        out["trigger_fires"] = e.args[0] == 1644
    cur.execute("INSERT INTO eval_preflight_t VALUES (1)"); out["normal_insert"] = True
denied = {}
for other in [x for x in os.environ.get("PROBE_OTHER_DBS", "").split(",") if x]:
    try:
        conn(other).close(); denied[other] = False
    except pymysql.MySQLError:
        denied[other] = True
out["other_dbs_denied"] = denied
print(json.dumps(out))
"""


def step(name: str, ok: bool, **detail) -> dict:
    return {"step": name, "ok": bool(ok), **detail}


def evaluator_probe(ev: evaluate.Evaluator, edb: evaluate.EvalDb, others: list[str], insert: bool) -> dict:
    env = {"EVAL_DB_HOST": edb.host, "EVAL_DB_PORT": str(edb.port), "EVAL_DB_NAME": edb.name,
           "EVAL_DB_USER": edb.username, "EVAL_DB_PASSWORD": edb.password,
           "PROBE_OTHER_DBS": ",".join(others), "PROBE_INSERT": "1" if insert else "0"}
    r = ev._py(["-c", EVALUATOR_CODE], 120, env)
    try:
        return json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"error": evaluate.mask((r.stderr or r.stdout)[-400:], [edb.password])}


def check_group(group: str, env: dict, settings: dict) -> list[dict]:
    out = []
    problems = (evaluate.config_problems(env, REPO_ROOT)
                + evaluate.version_problems(settings, evaluate.eval_dir_from(env), 1)
                + stages.reference_dir_problems(env, REPO_ROOT, 1))
    d = evaluate.eval_dir_from(env)
    pkgs = evaluate.package_report(d, env) if d and evaluate.eval_python(d, env) else None
    out.append(step("config", not problems, problems=problems, python_packages=pkgs,
                    eval_version=evaluate.eval_version(evaluate.eval_dir_from(env)) if evaluate.eval_dir_from(env) else None,
                    pinned=(settings.get("pinned") or {}).get("eval_version")))
    if problems:
        return out
    iso = db.check_all(env=env)
    out.append(step("db_isolation", iso.get("ok"), error=iso.get("error")))
    try:
        edb = evaluate.eval_db_from_config(group, env)
        dbs = db.load_all(roles=db.ALL_ROLES)
    except db.DbCheckError as e:
        out.append(step("evaluator", False, error=str(e)))
        return out
    others = [d.name for k, d in dbs.items() if d.name != edb.name]
    ev = evaluate.Evaluator(group=group, run_id="preflight", env=env, workspace_root=default_workspace_root(REPO_ROOT),
                            settings=settings, reset_eval_db=lambda: None, secrets=[edb.password])
    try:
        db.run_admin_sql(group, "eval", INSTALL, env=env)
        out.append(step("trigger", True))
    except db.DbCheckError as e:
        out.append(step("trigger", False, error=evaluate.mask(str(e), [edb.password])))
    probe = evaluator_probe(ev, edb, others, insert=out[-1]["ok"])
    out.append(step("evaluator", probe.get("env_received") and probe.get("triggers", 0) >= 1
                    and probe.get("trigger_fires") and probe.get("normal_insert")
                    and probe.get("other_dbs_denied") and all(probe["other_dbs_denied"].values()), **probe))
    try:
        db.run_admin_sql(group, "eval", REMOVE, env=env)
        db.run_admin_sql(group, "eval", (ev.eval_dir / evaluate.FAULT_CLEANUP_SQL).read_text(encoding="utf-8"), env=env)
        after = evaluator_probe(ev, edb, [], insert=False)
        out.append(step("cleanup", after.get("triggers") == 0, triggers_after=after.get("triggers"),
                        error=after.get("error")))
    except db.DbCheckError as e:
        out.append(step("cleanup", False, error=evaluate.mask(str(e), [edb.password])))
    return out


def run_probe(profile: dict, ws: Path, script: str, name: str) -> tuple[subprocess.CompletedProcess, list[str]]:
    cmd = launch.build_command(profile, ws, ["bash", "-lc", script], name=name)
    mounts = [cmd[i + 1] for i, a in enumerate(cmd) if a == "--mount"]
    return subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=180), mounts


def check_containers(env: dict) -> list[dict]:
    out = []
    private = [p for p in (env.get("EVAL_PROJECT_DIR"), env.get("REFERENCE_PROJECT_DIR"),
                            env.get("STAGE_PROMPTS_DIR")) if p]
    root = default_workspace_root(REPO_ROOT)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".preflight-", dir=root) as tmp:
        ws = Path(tmp)
        prof = launch.load_profile("eval")
        script = ("test -e /mnt/c && echo MNT_C || true; test -e /var/run/docker.sock && echo DOCKER_SOCK || true; "
                  + "".join(f"test -e '{p}' && echo PRIVATE_VISIBLE || true; " for p in private)
                  + "env | cut -d= -f1 | grep -E '^(EVAL_|REFERENCE_|RUNNER_|EXPERIMENT_|STAGE_PROMPTS)' || true; echo END")
        r, mounts = run_probe(prof, ws, script, "eval-preflight-eval")
        bad = [l for l in r.stdout.split() if l not in ("END",)]
        extra = [m for m in mounts if not (m.endswith("target=/workspace") or "target=/opt/gradle-home" in m)]
        out.append(step("eval_container", r.returncode == 0 and not bad and not extra and "END" in r.stdout,
                        findings=bad, unexpected_mounts=extra, rc=r.returncode))
        for name in ("hardened", "review"):
            prof = launch.load_profile(name)
            problems = launch.preflight(prof)
            proxy = (prof.get("proxy_env") or {}).get("HTTPS_PROXY", "")
            script = ("code(){ curl -s -o /dev/null -m 10 -w '%{http_code}' \"$@\" 2>/dev/null || echo 000; }; "
                      "echo direct=$(code --noproxy '*' https://example.com); "
                      f"echo allowed=$(code -x {proxy} -I https://repo1.maven.org/maven2/); "
                      f"echo blocked=$(code -x {proxy} -I https://example.com)")
            if problems:
                out.append(step(f"egress_{name}", False, problems=problems))
                continue
            r, _ = run_probe(prof, ws, script, f"eval-preflight-{name}")
            res = dict(kv.split("=", 1) for kv in r.stdout.split() if "=" in kv)
            ok = (not res.get("direct", "000").startswith(("2", "3")) and res.get("allowed", "").startswith(("2", "3"))
                  and not res.get("blocked", "000").startswith(("2", "3")))
            out.append(step(f"egress_{name}", ok, **res))
    return out


def main(argv: list[str] | None = None) -> int:
    for s in (sys.stdout, sys.stderr):
        if not s.isatty():
            s.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--group", action="append", choices=("A", "B", "C"), default=[])
    ap.add_argument("--containers-only", action="store_true")
    args = ap.parse_args(argv)
    env = dict(os.environ)
    settings = stages.load_settings(REPO_ROOT)
    report = {"event": "eval_preflight", "groups": {}, "containers": check_containers(env)}
    if not args.containers_only:
        for g in args.group or ["A", "B", "C"]:
            report["groups"][g] = check_group(g, env, settings)
    steps = report["containers"] + [s for v in report["groups"].values() for s in v]
    report["ok"] = all(s["ok"] for s in steps)
    secrets = [v for k, v in env.items() if v and (k.endswith("_PASSWORD") or k in stages.HOST_SECRET_NAMES)]
    db.log_event(report, secrets, REPO_ROOT / "results" / "raw" / "eval_preflight.jsonl")
    print(evaluate.mask(json.dumps(report, ensure_ascii=False, indent=1), secrets))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
