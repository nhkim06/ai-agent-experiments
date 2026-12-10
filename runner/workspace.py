"""개발 Agent용 격리 작업 공간을 만들고 검사한다.

관리자 저장소 전체를 Agent에게 보여주지 않기 위해, access_policy.json 의
agent_visible 항목(baseline/, docs/)만 저장소 밖의 새 디렉터리에 복사하고
관리자 저장소와 이력을 공유하지 않는 새 Git 저장소로 초기화한다.

사용 예:
    py runner/workspace.py create --group A --repeat 1
    py runner/workspace.py verify <workspace-path>

작업 공간 루트는 환경 변수 AGENT_WORKSPACE_ROOT 로 지정한다.
지정하지 않으면 저장소와 같은 위치의 '<저장소 이름>-workspaces' 를 쓴다.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
POLICY_PATH = REPO_ROOT / "runner" / "access_policy.json"
GROUPS = ("A", "B", "C")


def load_policy(repo_root: Path = REPO_ROOT) -> dict:
    return json.loads((repo_root / "runner" / "access_policy.json").read_text(encoding="utf-8"))


def default_workspace_root(repo_root: Path = REPO_ROOT) -> Path:
    env = os.environ.get("AGENT_WORKSPACE_ROOT")
    if env:
        return Path(env).resolve()
    return repo_root.parent / f"{repo_root.name}-workspaces"


def is_within(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _iter_files(root: Path):
    for p in root.rglob("*"):
        if p.is_file() and ".git" not in p.relative_to(root).parts:
            yield p


def _git(cwd: Path, *args: str, env: dict | None = None) -> str:
    # 사용자의 전역 git 설정(hook, autocrlf 등)이 기준 커밋에 섞이지 않도록 고정한다.
    base = ["git", "-c", "core.autocrlf=false", "-c", "core.hooksPath=/dev/null",
            "-c", "commit.gpgsign=false", "-c", "init.defaultBranch=main"]
    result = subprocess.run(base + list(args), cwd=cwd, env=env, check=True,
                            capture_output=True, text=True)
    return result.stdout.strip()


# ---------------------------------------------------------------- create


def create_workspace(group: str, repeat: int, *, repo_root: Path = REPO_ROOT,
                     workspace_root: Path | None = None) -> dict:
    if group not in GROUPS:
        raise ValueError(f"알 수 없는 실험군: {group}")
    policy = load_policy(repo_root)
    workspace_root = (workspace_root or default_workspace_root(repo_root)).resolve()
    if is_within(workspace_root, repo_root):
        raise RuntimeError(
            f"작업 공간 루트({workspace_root})가 관리자 저장소 안에 있다. "
            "상위 디렉터리의 CLAUDE.md/.claude 등이 Agent에게 노출되므로 저장소 밖을 지정해야 한다.")

    # 작업 공간 이름에 실험군을 드러내지 않는다(Agent 눈가림). 대응 관계는 관리자 기록에만 남긴다.
    run_id = secrets.token_hex(6)
    ws = workspace_root / run_id
    ws.mkdir(parents=True, exist_ok=False)

    ignored = set(policy["ignored_source_files"])
    for entry in policy["agent_visible"]:
        src = repo_root / entry["from"]
        dst = ws / entry["to"]
        if not src.is_dir():
            continue
        for f in _iter_files(src):
            if f.name in ignored:
                continue
            target = dst / f.relative_to(src)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, target)

    # 관리자 저장소와 이력을 공유하지 않는 새 저장소. 원격 없음.
    # 작성자·시각을 고정해 같은 baseline이면 실험군과 관계없이 같은 커밋 해시가 나온다.
    meta = policy["baseline_commit"]
    env = {**os.environ,
           "GIT_AUTHOR_NAME": meta["author_name"], "GIT_AUTHOR_EMAIL": meta["author_email"],
           "GIT_COMMITTER_NAME": meta["author_name"], "GIT_COMMITTER_EMAIL": meta["author_email"],
           "GIT_AUTHOR_DATE": meta["date"], "GIT_COMMITTER_DATE": meta["date"]}
    _git(ws, "init", "-q")
    _git(ws, "config", "core.autocrlf", "false")
    _git(ws, "add", "-A")
    _git(ws, "commit", "-q", "--allow-empty", "-m", meta["message"], env=env)
    baseline_commit = _git(ws, "rev-parse", "HEAD")

    record = {
        "run_id": run_id,
        "group": group,
        "repeat": repeat,
        "workspace": str(ws),
        "baseline_commit": baseline_commit,
        "admin_commit": _admin_commit(repo_root),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    report = verify_workspace(ws, repo_root=repo_root, expected_baseline=baseline_commit)
    record["isolation_ok"] = report.ok
    if not report.ok:
        raise RuntimeError("작업 공간 격리 검사 실패:\n" + report.render())

    # 관리자 측 기록 (results/ 는 Agent에게 노출되지 않는다)
    log = repo_root / "results" / "raw" / "workspaces.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return record


def _admin_commit(repo_root: Path) -> str | None:
    try:
        return _git(repo_root, "rev-parse", "HEAD")
    except subprocess.CalledProcessError:
        return None


# ---------------------------------------------------------------- verify


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def render(self) -> str:
        lines = [f"ERROR: {e}" for e in self.errors] + [f"WARN:  {w}" for w in self.warnings]
        return "\n".join(lines) or "OK"


def verify_workspace(ws: Path, *, repo_root: Path = REPO_ROOT,
                     expected_baseline: str | None = None) -> Report:
    """작업 공간이 관리자 저장소와 분리되어 있는지 검사한다.

    Agent 실행 전후 모두 사용할 수 있다. 실행 후 검사에서 오류가 나면
    Agent가 관리자 파일을 반입했거나 격리가 깨진 것이다.
    """
    policy = load_policy(repo_root)
    ws = ws.resolve()
    r = Report()

    if not ws.is_dir():
        r.errors.append(f"작업 공간이 없다: {ws}")
        return r

    # 1. 위치: 관리자 저장소 안에 있으면 안 되고, 저장소를 포함해서도 안 된다.
    if is_within(ws, repo_root):
        r.errors.append("작업 공간이 관리자 저장소 내부에 있다.")
    if is_within(repo_root, ws):
        r.errors.append("작업 공간이 관리자 저장소를 포함한다.")

    # 2. 상위 디렉터리의 Agent 컨텍스트 파일 (Claude Code/Codex가 자동으로 읽는다)
    home = Path.home().resolve()
    for parent in ws.parents:
        for name in policy["agent_context_files"]:
            p = parent / name
            if p.exists():
                if parent == home and name == ".claude":
                    r.warnings.append(
                        f"{p}: 호스트에서 직접 실행하면 사용자 전역 설정이 로드된다. Sandbox 컨테이너로 실행할 것.")
                else:
                    r.errors.append(f"상위 디렉터리에 Agent 컨텍스트 파일이 있다: {p}")

    # 3. 관리자 전용 이름이 작업 공간에 있으면 안 된다.
    forbidden = set(policy["forbidden_names_in_workspace"])
    for p in ws.rglob("*"):
        rel = p.relative_to(ws)
        if ".git" in rel.parts:
            continue
        if p.name in forbidden:
            r.errors.append(f"관리자 전용 이름이 작업 공간에 있다: {rel}")

    # 4. 관리자 전용 파일과 내용이 같은 파일이 있으면 유출로 본다(이름을 바꿔도 잡힌다).
    admin_hashes: dict[str, str] = {}
    for name in policy["admin_only"]:
        src = repo_root / name
        if name == ".git" or not src.exists():
            continue
        files = [src] if src.is_file() else list(_iter_files(src))
        for f in files:
            if f.name in policy["ignored_source_files"] or f.stat().st_size == 0:
                continue
            admin_hashes.setdefault(_sha256(f), str(f.relative_to(repo_root)))
    agent_visible_hashes = set()
    for entry in policy["agent_visible"]:
        src = repo_root / entry["from"]
        if src.is_dir():
            agent_visible_hashes |= {_sha256(f) for f in _iter_files(src)}
    for f in _iter_files(ws):
        digest = _sha256(f)
        if digest in admin_hashes and digest not in agent_visible_hashes:
            r.errors.append(
                f"관리자 전용 파일 내용이 작업 공간에 있다: {f.relative_to(ws)} == {admin_hashes[digest]}")

    # 5. 공통 지침: 루트 CLAUDE.md/AGENTS.md는 baseline과 같아야 하고(모든 실험군 공통),
    #    그 밖의 위치에 Agent 지침·설정 파일이 있으면 안 된다(실험군별 지침이 끼어드는 경로 차단).
    r.errors.extend(check_common_instructions(ws, repo_root=repo_root, policy=policy))

    # 6. Git: 독립 저장소, 원격 없음, 관리자 이력 없음.
    if not (ws / ".git").is_dir():
        r.errors.append("작업 공간이 독립 Git 저장소가 아니다.")
    else:
        try:
            if _git(ws, "remote"):
                r.errors.append("작업 공간 Git에 원격 저장소가 설정되어 있다.")
            roots = _git(ws, "rev-list", "--max-parents=0", "--all").split()
            if expected_baseline and roots != [expected_baseline]:
                r.errors.append(f"작업 공간 Git의 최초 커밋이 baseline과 다르다: {roots}")
            admin_head = _admin_commit(repo_root)
            if admin_head:
                known = _git(ws, "rev-list", "--all").split()
                if admin_head in known:
                    r.errors.append("작업 공간 Git에 관리자 저장소 커밋이 포함되어 있다.")
            alternates = ws / ".git" / "objects" / "info" / "alternates"
            if alternates.exists():
                r.errors.append("작업 공간 Git이 외부 object 저장소(alternates)를 참조한다.")
        except subprocess.CalledProcessError as e:
            r.errors.append(f"Git 검사 실패: {e.stderr or e}")

    return r


def check_common_instructions(ws: Path, *, repo_root: Path = REPO_ROOT,
                              policy: dict | None = None) -> list[str]:
    policy = policy or load_policy(repo_root)
    errors = []
    baseline = repo_root / "baseline"
    for name in policy["common_instruction_files"]:
        src, dst = baseline / name, ws / name
        if src.is_file() and not dst.is_file():
            errors.append(f"공통 지침 파일이 없다: {name}")
        elif src.is_file() and _sha256(src) != _sha256(dst):
            errors.append(f"공통 지침 파일이 baseline과 다르다: {name}")
    allowed = {ws / n for n in policy["common_instruction_files"]}
    for p in ws.rglob("*"):
        rel = p.relative_to(ws)
        if ".git" in rel.parts:
            continue
        if p.name in policy["agent_context_files"] and p not in allowed:
            errors.append(f"공통 지침 외의 Agent 지침·설정 파일이 있다: {rel}")
    return errors


def find_group_specific_terms(text: str, policy: dict | None = None) -> list[str]:
    policy = policy or load_policy()
    lower = text.lower()
    return [t for t in policy["group_specific_terms"] if t.lower() in lower]


# ---------------------------------------------------------------- CLI


def main(argv: list[str] | None = None) -> int:
    if not sys.stdout.isatty():  # 파이프·로그 파일로 보낼 때 Windows 코드페이지 대신 UTF-8
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create", help="격리 작업 공간 생성")
    c.add_argument("--group", required=True, choices=GROUPS)
    c.add_argument("--repeat", type=int, required=True)
    c.add_argument("--root", type=Path, help="작업 공간 루트 (기본: AGENT_WORKSPACE_ROOT 또는 저장소 옆)")
    v = sub.add_parser("verify", help="작업 공간 격리 검사")
    v.add_argument("workspace", type=Path)
    v.add_argument("--baseline", help="기대하는 최초 커밋 해시")
    args = ap.parse_args(argv)

    if args.cmd == "create":
        record = create_workspace(args.group, args.repeat, workspace_root=args.root)
        print(json.dumps(record, ensure_ascii=False, indent=2))
        return 0
    report = verify_workspace(args.workspace, expected_baseline=args.baseline)
    print(report.render())
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
