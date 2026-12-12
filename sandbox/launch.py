"""Agent를 Sandbox 컨테이너 안에서 실행하기 위한 docker run 명령을 만든다.

컨테이너에는 해당 실행의 작업 공간 하나만 /workspace 로 마운트한다.
관리자 저장소, 호스트 홈 디렉터리, Docker 소켓, 다른 실험군 작업 공간은 마운트하지 않는다.
그 밖에는 이미지의 Gradle 캐시를 복사한 실행 전용 익명 볼륨(GRADLE_USER_HOME)만 붙인다.
환경 변수는 Runner가 만든 env 파일(--env-file)로만 넘긴다. 호스트 환경 변수를 이름으로 물려주는
-e NAME 방식은 쓰지 않으며, 비밀값은 명령 문자열·로그에 남기지 않는다. env 파일은 작업 공간과
관리자 저장소 밖에 있어야 하고 컨테이너에는 마운트되지 않는다.
DB는 모든 프로파일에서 host.docker.internal:3306으로 접속한다(A/B/C 공통). bridge 프로파일은 호스트로 직접,
agent-egress 프로파일은 db-relay 컨테이너(같은 별칭)를 거친다.

사용 예:
    py sandbox/launch.py --profile basic --workspace <path> --dry-run -- claude -p "..."
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

SANDBOX_DIR = Path(__file__).resolve().parent
REPO_ROOT = SANDBOX_DIR.parent

FORBIDDEN_MOUNT_SOURCES = ("docker.sock",)


def load_profile(name: str) -> dict:
    return json.loads((SANDBOX_DIR / "profiles" / f"{name}.json").read_text(encoding="utf-8"))


def build_command(profile: dict, workspace: Path, agent_cmd: list[str], *,
                  repo_root: Path = REPO_ROOT, name: str | None = None,
                  env_file: Path | None = None) -> list[str]:
    workspace = workspace.resolve()
    repo_root = repo_root.resolve()
    home = Path.home().resolve()
    if workspace == repo_root or repo_root in workspace.parents or workspace in repo_root.parents:
        raise ValueError("관리자 저장소(또는 이를 포함하는 경로)는 마운트할 수 없다.")
    if any(s in str(workspace) for s in FORBIDDEN_MOUNT_SOURCES):
        raise ValueError("Docker 소켓은 마운트할 수 없다.")
    if workspace == home or workspace in home.parents:
        raise ValueError("호스트 홈 디렉터리(또는 그 상위)는 마운트할 수 없다.")

    agent_uid = profile.get("agent_uid")
    if agent_uid is not None and hasattr(os, "getuid") and workspace.exists():
        owner = workspace.stat().st_uid
        if owner != agent_uid:
            raise ValueError(f"작업 공간 소유자 uid {owner}가 컨테이너 agent uid {agent_uid}와 다르다. "
                             "Linux 파일 시스템에서는 uid가 맞아야 Agent가 작업 공간에 쓸 수 있다.")

    if env_file is not None:
        env_file = Path(env_file).resolve()
        for forbidden in (workspace, repo_root):
            if env_file == forbidden or forbidden in env_file.parents:
                raise ValueError("env 파일은 작업 공간이나 관리자 저장소 안에 둘 수 없다.")

    mount = f"type=bind,source={workspace},target={profile['workspace_mount']}"
    if profile.get("workspace_readonly"):
        mount += ",readonly"

    cmd = ["docker", "run", "--rm", "-i",
           "--mount", mount,
           "--workdir", profile["workspace_mount"],
           "--user", profile["user"],
           "--network", profile["network"],
           "--memory", profile["memory"],
           "--cpus", str(profile["cpus"]),
           "--pids-limit", str(profile["pids_limit"])]
    if profile.get("gradle_home_volume"):
        # 이름 없는 볼륨: 이미지의 GRADLE_USER_HOME 내용이 복사되고 --rm 시 함께 지워진다(실행 간 공유 없음).
        cmd += ["--mount", f"type=volume,target={profile['gradle_home_volume']}"]
    if profile.get("host_gateway", True):
        # bridge 네트워크: host.docker.internal → 호스트. agent-egress에서는 db-relay 별칭을 쓰므로 넣지 않는다
        # (/etc/hosts 항목이 Docker DNS 별칭보다 우선하기 때문)
        cmd += ["--add-host", "host.docker.internal:host-gateway"]
    if name:
        cmd += ["--name", name]
    if profile.get("read_only_rootfs"):
        cmd.append("--read-only")
    if profile.get("cap_drop_all"):
        cmd += ["--cap-drop", "ALL"]
    if profile.get("no_new_privileges"):
        cmd += ["--security-opt", "no-new-privileges"]
    for t in profile.get("tmpfs", []):
        cmd += ["--tmpfs", t]
    for port in profile.get("publish", []):
        # 외부 평가 전용(eval 프로파일): 앱 포트를 호스트 127.0.0.1의 임의 포트로만 공개한다
        cmd += ["-p", port]
    if env_file is not None:
        cmd += ["--env-file", str(env_file)]
    cmd.append(profile["image"])
    cmd += agent_cmd
    return cmd


def _docker_json(args: list[str]):
    r = subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8")
    return json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip() else None


def preflight(profile: dict, inspect=_docker_json) -> list[str]:
    """컨테이너를 띄우기 전에 실행 환경을 확인한다. 문제 목록을 돌려준다(비어 있으면 통과).

    - 이미지가 로컬에 있어야 한다(실행 중 pull 금지 → 모든 실행이 같은 이미지 ID를 쓴다).
    - require_internal_network 프로파일(C·Review): 네트워크가 internal이고 egress-proxy·db-relay가
      실행 중이어야 한다. 같은 이름의 일반 bridge 네트워크가 먼저 있으면 compose가 그것을 재사용해
      Agent가 인터넷에 직접 나갈 수 있으므로 실행을 막는다.
    """
    problems = []
    img = inspect(["image", "inspect", profile["image"]])
    if not img:
        problems.append(f"이미지 {profile['image']}가 없다. py sandbox/build_image.py로 빌드한다.")
    if profile.get("require_internal_network"):
        net = inspect(["network", "inspect", profile["network"]])
        if not net:
            problems.append(f"네트워크 {profile['network']}가 없다. sandbox/egress/compose.yaml을 기동한다.")
        else:
            net = net[0]
            if not net.get("Internal"):
                problems.append(f"네트워크 {profile['network']}가 internal이 아니다(외부 직접 접속 가능). "
                                "compose down 후 같은 이름의 네트워크를 지우고 다시 기동한다.")
            names = {c.get("Name", "") for c in (net.get("Containers") or {}).values()}
            for svc in profile.get("required_services", []):
                if not any(n.endswith(f"{svc}-1") or n == svc for n in names):
                    problems.append(f"{svc} 컨테이너가 {profile['network']}에서 실행 중이 아니다.")
    return problems


def main(argv: list[str] | None = None) -> int:
    if not sys.stdout.isatty():  # 파이프·로그 파일로 보낼 때 Windows 코드페이지 대신 UTF-8
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--profile", required=True, choices=["basic", "hardened", "review", "eval"])
    ap.add_argument("--workspace", required=True, type=Path)
    ap.add_argument("--dry-run", action="store_true", help="명령만 출력")
    ap.add_argument("agent_cmd", nargs=argparse.REMAINDER)
    args = ap.parse_args(argv)
    agent_cmd = args.agent_cmd[1:] if args.agent_cmd[:1] == ["--"] else args.agent_cmd
    if not agent_cmd:
        ap.error("컨테이너에서 실행할 명령이 필요하다 (-- 뒤에 지정)")

    cmd = build_command(load_profile(args.profile), args.workspace, agent_cmd)
    if args.dry_run:
        print(json.dumps(cmd, ensure_ascii=False))
        return 0
    return subprocess.call(cmd)


if __name__ == "__main__":
    sys.exit(main())
