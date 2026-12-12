"""Agent 실행 이미지(agent-sandbox)를 빌드한다. A/B/C 공통 이미지다.

빌드 컨텍스트는 sandbox/ 뿐이고, baseline/ 은 이름 있는 컨텍스트(--build-context baseline=...)로만 넘긴다.
관리자 파일(PROJECT.md, runner/, evaluation/, results/ 등)과 비밀값은 컨텍스트에 들어가지 않는다.
baseline에 build/·.gradle 같은 로컬 산출물이 있으면 빌드를 거부한다(Dockerfile에서도 확인).

사용:
    py sandbox/build_image.py            # agent-sandbox:<profiles의 태그> 빌드
    py sandbox/build_image.py --dry-run  # 명령만 출력
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

SANDBOX_DIR = Path(__file__).resolve().parent
REPO_ROOT = SANDBOX_DIR.parent
BASELINE = REPO_ROOT / "baseline"


def image_tag() -> str:
    tags = {json.loads(p.read_text(encoding="utf-8"))["image"] for p in (SANDBOX_DIR / "profiles").glob("*.json")}
    if len(tags) != 1:
        raise SystemExit(f"프로파일들의 image 값이 서로 다르다: {sorted(tags)}")
    return tags.pop()


def build_command(tag: str) -> list[str]:
    return ["docker", "buildx", "build", "--load", "--progress", "plain",
            "--build-context", f"baseline={BASELINE}",
            "-t", tag, "-f", str(SANDBOX_DIR / "Dockerfile"), str(SANDBOX_DIR)]


def main(argv: list[str] | None = None) -> int:
    if not sys.stdout.isatty():
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    for leftover in ("build", ".gradle"):
        if (BASELINE / leftover).exists():
            print(f"baseline/{leftover} 가 있다. 지운 뒤 다시 빌드한다.", file=sys.stderr)
            return 2
    cmd = build_command(image_tag())
    print(json.dumps(cmd, ensure_ascii=False))
    if args.dry_run:
        return 0
    return subprocess.call(cmd)


if __name__ == "__main__":
    sys.exit(main())
