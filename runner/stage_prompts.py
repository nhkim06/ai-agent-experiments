"""확정 단계 프롬프트 (본 실험 개발 요청, A/B/C 공통).

단계별 기능 구현 프롬프트는 관리자 저장소 밖의 비공개 폴더 하나(STAGE_PROMPTS_DIR)에서만 읽는다.
관리자 저장소의 prompts/scenarios/는 쓰지 않으며, 폴더가 없거나 파일이 빠지면 다른 곳으로 대체하지 않고 실행을 거부한다.

    STAGE_PROMPTS_DIR=/mnt/c/Users/<사용자>/Desktop/coding/ai-agent-private-prompts/prompts.v1

파일: 01-*.md ~ 07-*.md (S1~S7에 하나씩). 내용은 바꾸지 않고 파일 그대로 Agent에게 보낸다.
프롬프트 버전 = 7개 파일(이름 + 내용)의 해시. run_settings.json pinned.prompts_version과 다르면 본 실험을 시작하지 않고,
실행 중 바뀌면 그 단계에서 중단한다(PROMPT_VERSION_MISMATCH).

개발 Agent에게는 현재 단계 파일의 내용만 명령 인자로 전달한다. 폴더는 어떤 컨테이너에도 마운트하지 않는다.
B/C의 Review 프롬프트(prompts/review.md, fix_review.md)와 C의 Gate 수정 지침(prompts/fix_gate.md)은
관리자 저장소의 기존 파일을 쓰고, 그 안의 {{request}} 자리에 이 단계 프롬프트가 들어간다.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

ENV = "STAGE_PROMPTS_DIR"
FILE = re.compile(r"^0([1-7])-[A-Za-z0-9_-]+\.md$")


def prompts_dir_from(env: dict) -> Path | None:
    d = env.get(ENV)
    return Path(d) if d else None


def stage_files(d: Path) -> dict[str, Path]:
    """S1~S7 → 파일. 같은 단계 번호의 파일이 둘 이상이면 ValueError."""
    out: dict[str, Path] = {}
    for f in sorted(d.iterdir()) if d.is_dir() else []:
        m = FILE.match(f.name)
        if m and f.is_file():
            st = f"S{m.group(1)}"
            if st in out:
                raise ValueError(f"{st} 프롬프트 파일이 둘 이상이다: {out[st].name}, {f.name}")
            out[st] = f
    return out


def file_sha256(f: Path) -> str:
    return hashlib.sha256(f.read_bytes()).hexdigest()


def prompts_version(d: Path) -> str:
    """프롬프트 버전 = S1~S7 파일 이름과 내용의 해시(평가 버전과 같은 16자리)."""
    h = hashlib.sha256()
    for st, f in sorted(stage_files(d).items()):
        h.update(f.name.encode() + b"\0" + f.read_bytes() + b"\0")
    return h.hexdigest()[:16]


def load(d: Path, stage: str) -> tuple[str, dict]:
    """단계 프롬프트 내용(파일 그대로)과 기록용 정보(파일명, sha256, 프롬프트 버전)."""
    f = stage_files(d)[stage]
    data = f.read_bytes()
    return data.decode("utf-8"), {"prompt_file": f.name, "prompt_sha256": hashlib.sha256(data).hexdigest(),
                                  "prompts_version": prompts_version(d)}


def _overlaps(a: Path, b: Path) -> bool:
    a, b = a.resolve(), b.resolve()
    return a == b or a in b.parents or b in a.parents


def problems(env: dict, settings: dict, stages: list[str], repeat: int, repo_root: Path,
             other_private: list[Path | None] = ()) -> list[str]:
    d = prompts_dir_from(env)
    if d is None:
        return [f"{ENV}(확정 단계 프롬프트 폴더)가 없다. 관리자 저장소의 prompts/scenarios/로 대체하지 않는다"]
    if not d.is_dir():
        return [f"{ENV} 폴더가 없다: {d}"]
    out = []
    if _overlaps(d, repo_root):
        out.append("확정 단계 프롬프트 폴더는 관리자 저장소와 겹치면 안 된다(Agent 작업 공간에 복사될 수 있다)")
    for p in other_private:
        if p is not None and _overlaps(d, p):
            out.append(f"확정 단계 프롬프트 폴더가 다른 비공개 폴더와 겹친다: {p}")
    try:
        files = stage_files(d)
    except ValueError as e:
        return out + [str(e)]
    missing = [f"S{i}" for i in range(1, 8) if f"S{i}" not in files]
    if missing:
        out.append(f"확정 단계 프롬프트 파일이 없다: {', '.join(missing)} (0N-*.md)")
    bad = [st for st, f in files.items() if st in stages and not _utf8(f)]
    if bad:
        out.append(f"UTF-8이 아닌 프롬프트 파일: {', '.join(bad)}")
    if out:
        return out
    pinned = (settings.get("pinned") or {}).get("prompts_version")
    actual = prompts_version(d)
    if pinned and pinned != actual:
        out.append(f"단계 프롬프트 버전이 고정값과 다르다: 현재 {actual}, 고정 {pinned}")
    if not pinned and repeat >= 1:
        out.append(f"본 실험(repeat ≥ 1)은 단계 프롬프트 버전을 고정해야 한다: run_settings.json pinned.prompts_version에 "
                   f"{actual} (python3 runner/stage_prompts.py)")
    return out


def _utf8(f: Path) -> bool:
    try:
        f.read_bytes().decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


def main() -> int:
    import json
    import os
    import sys
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty():
            stream.reconfigure(encoding="utf-8")
    d = prompts_dir_from(os.environ)
    if d is None or not d.is_dir():
        print(f"{ENV}가 없거나 폴더가 아니다", file=sys.stderr)
        return 5
    files = stage_files(d)
    print(json.dumps({"prompts_version": prompts_version(d),
                      "files": {st: {"file": f.name, "sha256": file_sha256(f)} for st, f in sorted(files.items())}},
                     ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
