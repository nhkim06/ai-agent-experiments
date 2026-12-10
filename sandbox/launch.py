"""Agent를 Sandbox 컨테이너 안에서 실행하기 위한 docker run 명령을 만든다.

컨테이너에는 해당 실행의 작업 공간 하나만 /workspace 로 마운트한다.
관리자 저장소, 호스트 홈 디렉터리, Docker 소켓, 다른 실험군 작업 공간은 마운트하지 않는다.
API 키는 이름만 넘기고(-e NAME) 값은 명령 문자열·로그에 남기지 않는다.

사용 예:
    py sandbox/launch.py --profile basic --workspace <path> --dry-run -- claude -p "..."
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

SANDBOX_DIR = Path(__file__).resolve().parent
REPO_ROOT = SANDBOX_DIR.parent

# 컨테이너에 전달을 허용하는 환경 변수 "이름". 값은 호스트 환경에서 docker가 직접 읽는다.
PASSTHROUGH_ENV = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY")

FORBIDDEN_MOUNT_SOURCES = ("docker.sock",)


def load_profile(name: str) -> dict:
    return json.loads((SANDBOX_DIR / "profiles" / f"{name}.json").read_text(encoding="utf-8"))


def build_command(profile: dict, workspace: Path, agent_cmd: list[str], *,
                  repo_root: Path = REPO_ROOT, name: str | None = None) -> list[str]:
    workspace = workspace.resolve()
    repo_root = repo_root.resolve()
    home = Path.home().resolve()
    if workspace == repo_root or repo_root in workspace.parents or workspace in repo_root.parents:
        raise ValueError("관리자 저장소(또는 이를 포함하는 경로)는 마운트할 수 없다.")
    if any(s in str(workspace) for s in FORBIDDEN_MOUNT_SOURCES):
        raise ValueError("Docker 소켓은 마운트할 수 없다.")
    if workspace == home or workspace in home.parents:
        raise ValueError("호스트 홈 디렉터리(또는 그 상위)는 마운트할 수 없다.")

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
    for var in PASSTHROUGH_ENV:
        cmd += ["-e", var]
    cmd.append(profile["image"])
    cmd += agent_cmd
    return cmd


def main(argv: list[str] | None = None) -> int:
    if not sys.stdout.isatty():  # 파이프·로그 파일로 보낼 때 Windows 코드페이지 대신 UTF-8
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--profile", required=True, choices=["basic", "hardened", "review"])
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
