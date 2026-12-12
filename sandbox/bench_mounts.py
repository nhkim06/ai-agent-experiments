"""작업 공간 위치별 성능 비교 (운영 결정 O-8 근거). WSL2(Ubuntu) 안에서 실행한다.

비교 대상 (나머지 조건은 모두 같다: 이미지, basic 프로파일의 자원 제한·사용자, 새 Gradle 캐시 볼륨, JVM 설정, DB):
  windows  : Windows 드라이브(/mnt/c, 9p)의 baseline 복사본을 바인드 마운트
  wsl      : WSL ext4(~)의 baseline 복사본을 바인드 마운트
  internal : WSL 복사본을 읽기 전용으로 붙이고 컨테이너 안(/tmp)에 복사해 빌드 (복사 시간은 측정에서 제외)

한 회차 = 새 baseline 복사본 + 새 컨테이너 + 새 Gradle 캐시 볼륨 + 비운 DB. 각 회차에서
  build_s  : ./gradlew --no-daemon compileJava compileTestJava checkstyleMain checkstyleTest bootJar 경과 시간
  test_s   : ./gradlew --no-daemon test 경과 시간 (Gradle 기동 + 테스트 JVM + 테스트)
  suite_s  : 테스트 결과 XML의 testsuite time (테스트 JVM 안에서 잰 테스트 시간)
  startup_s: Spring Boot 'Started BankApplicationTests in X seconds'
를 기록한다. 순서 효과를 줄이려고 회차마다 환경 순서를 돌리고, 첫 회차는 예열로 버린다.

사용:
    python3 sandbox/bench_mounts.py --runs 5 --warmup 1
결과: results/raw/mount_bench.jsonl (회차별), results/raw/mount_bench_summary.json (통계)
"""

from __future__ import annotations

import argparse
import json
import secrets
import shutil
import statistics
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

SANDBOX = Path(__file__).resolve().parent
REPO = SANDBOX.parent
sys.path.insert(0, str(SANDBOX))
sys.path.insert(0, str(REPO / "runner"))

import launch  # noqa: E402
from agent_env import env_file  # noqa: E402
import hostfs  # noqa: E402

ENVS = ("windows", "wsl", "internal")
METRICS = ("build_s", "test_s", "suite_s", "startup_s")
MYSQL = "bench-mysql"

SCRIPT = r"""
set -e
if [ -n "$COPY_FROM" ]; then cp -a "$COPY_FROM"/. /tmp/ws && cd /tmp/ws; fi
now() { date +%s.%N; }
t0=$(now)
./gradlew --no-daemon -q compileJava compileTestJava checkstyleMain checkstyleTest bootJar
t1=$(now)
./gradlew --no-daemon -q test
t2=$(now)
x=build/test-results/test/TEST-com.experiment.bank.BankApplicationTests.xml
echo "BENCH build=$(awk "BEGIN{print $t1-$t0}") test=$(awk "BEGIN{print $t2-$t1}") suite=$(grep -o '<testsuite [^>]*' $x | grep -o ' time="[0-9.]*"' | head -1 | tr -dc '0-9.') startup=$(grep -o 'Started BankApplicationTests in [0-9.]* seconds' $x | head -1 | tr -dc '0-9.')"
"""


def fresh_copy(dst: Path) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(REPO / "baseline", dst, ignore=shutil.ignore_patterns("build", ".gradle"))
    for f in dst.rglob("*"):  # 작업 공간과 같은 권한 규칙 (/mnt/c 원본은 0777로 보인다)
        f.chmod(0o755 if f.is_dir() or f.name == "gradlew" else 0o644)


def start_mysql(password: str) -> int:
    subprocess.run(["docker", "rm", "-f", MYSQL], capture_output=True)
    subprocess.run(["docker", "run", "-d", "--name", MYSQL, "-p", "127.0.0.1::3306",
                    "-e", "MYSQL_RANDOM_ROOT_PASSWORD=yes", "--env-file", "/dev/stdin", "mysql:8.4"],
                   input=f"MYSQL_USER=bench\nMYSQL_PASSWORD={password}\nMYSQL_DATABASE=bench\n",
                   text=True, check=True, capture_output=True)
    for _ in range(90):
        r = subprocess.run(["docker", "exec", "-e", f"MYSQL_PWD={password}", MYSQL,
                            "mysql", "-ubench", "-e", "SELECT 1", "bench"], capture_output=True)
        if r.returncode == 0:
            break
        time.sleep(2)
    port = subprocess.run(["docker", "port", MYSQL, "3306"], capture_output=True, text=True, check=True)
    return int(port.stdout.splitlines()[0].rsplit(":", 1)[1])


def reset_db(password: str) -> None:
    # bench 계정은 자기 DB를 지우고 만들 수 있다(MYSQL_DATABASE 권한). 회차마다 빈 DB에서 시작한다.
    subprocess.run(["docker", "exec", "-e", f"MYSQL_PWD={password}", MYSQL, "mysql", "-ubench", "-e",
                    "DROP DATABASE IF EXISTS bench; CREATE DATABASE bench"], check=True, capture_output=True)


def run_once(env_name: str, dirs: dict, ef: Path) -> dict:
    profile = dict(launch.load_profile("basic"))
    agent_cmd = ["bash", "-c", SCRIPT]
    if env_name == "internal":
        fresh_copy(dirs["wsl"])
        profile.update(workspace_mount="/src", workspace_readonly=True)
        cmd = launch.build_command(profile, dirs["wsl"], agent_cmd, repo_root=REPO, env_file=ef)
        cmd[cmd.index(profile["image"]):cmd.index(profile["image"])] = ["-e", "COPY_FROM=/src", "--workdir", "/tmp"]
    else:
        fresh_copy(dirs[env_name])
        cmd = launch.build_command(profile, dirs[env_name], agent_cmd, repo_root=REPO, env_file=ef)
    started = time.monotonic()
    p = subprocess.run(cmd, capture_output=True, text=True)
    wall = time.monotonic() - started
    line = next((ln for ln in p.stdout.splitlines() if ln.startswith("BENCH ")), None)
    rec = {"env": env_name, "rc": p.returncode, "wall_s": round(wall, 2)}
    if line:
        vals = dict(kv.split("=", 1) for kv in line.split()[1:])
        rec.update({f"{k}_s": float(v) if v else None for k, v in vals.items()})
    else:
        rec["error"] = (p.stdout + p.stderr)[-2000:]
    return rec


def summarize(records: list[dict]) -> dict:
    out = {}
    for env_name in ENVS:
        rows = [r for r in records if r["env"] == env_name and r["rc"] == 0 and not r.get("warmup")]
        out[env_name] = {"n": len(rows)}
        for m in METRICS:
            xs = [r[m] for r in rows if r.get(m) is not None]
            if xs:
                out[env_name][m] = {"mean": round(statistics.mean(xs), 2), "median": round(statistics.median(xs), 2),
                                    "stdev": round(statistics.stdev(xs), 2) if len(xs) > 1 else 0.0,
                                    "min": round(min(xs), 2), "max": round(max(xs), 2)}
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", type=int, default=5)
    ap.add_argument("--warmup", type=int, default=1)
    ap.add_argument("--windows-dir", type=Path, default=REPO.parent / f"{REPO.name}-bench")
    ap.add_argument("--wsl-dir", type=Path, default=Path.home() / "agent-mount-bench")
    args = ap.parse_args(argv)
    if not hostfs.is_wsl():
        ap.error("WSL2 안에서 실행한다")
    if hostfs.mount_fstype(args.windows_dir) not in hostfs.WINDOWS_FS_TYPES or hostfs.linux_fs_problem(args.wsl_dir):
        ap.error("--windows-dir는 /mnt/<드라이브> 아래, --wsl-dir는 Linux 파일 시스템이어야 한다")

    dirs = {"windows": args.windows_dir / "ws", "wsl": args.wsl_dir / "ws"}
    password = secrets.token_hex(16)
    port = start_mysql(password)
    raw = REPO / "results" / "raw" / "mount_bench.jsonl"
    raw.parent.mkdir(parents=True, exist_ok=True)
    session = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    image = subprocess.run(["docker", "image", "inspect", launch.load_profile("basic")["image"], "-f", "{{.Id}}"],
                           capture_output=True, text=True, check=True).stdout.strip()
    records = []
    agent_vars = {"TEST_DB_URL": f"jdbc:mysql://host.docker.internal:{port}/bench",
                  "TEST_DB_USERNAME": "bench", "TEST_DB_PASSWORD": password}
    try:
        with env_file(agent_vars, forbidden_dirs=[REPO, args.windows_dir, args.wsl_dir]) as ef:
            for rnd in range(args.warmup + args.runs):
                order = ENVS[rnd % 3:] + ENVS[:rnd % 3]
                for env_name in order:
                    reset_db(password)
                    rec = run_once(env_name, dirs, ef)
                    rec.update(session=session, round=rnd, warmup=rnd < args.warmup, image=image)
                    records.append(rec)
                    with raw.open("a", encoding="utf-8") as f:
                        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    print(json.dumps(rec, ensure_ascii=False), flush=True)
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", MYSQL], capture_output=True)
        for d in (args.windows_dir, args.wsl_dir):
            shutil.rmtree(d, ignore_errors=True)
    summary = {"session": session, "image": image, "runs": args.runs, "warmup": args.warmup,
               "profile": "basic", "results": summarize(records)}
    (raw.parent / "mount_bench_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
                                                          encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if all(r["rc"] == 0 for r in records) else 1


if __name__ == "__main__":
    sys.exit(main())
