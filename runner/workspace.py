"""개발 Agent용 격리 작업 공간을 만들고 검사한다.

관리자 저장소 전체를 Agent에게 보여주지 않기 위해, access_policy.json 의
agent_visible 항목(baseline/, docs/)만 저장소 밖의 새 디렉터리에 복사하고
관리자 저장소와 이력을 공유하지 않는 새 Git 저장소로 초기화한다.

사용 예:
    py runner/workspace.py create --group A --repeat 1
    py runner/workspace.py verify <workspace-path>

작업 공간 루트는 환경 변수 AGENT_WORKSPACE_ROOT 로 지정한다.
지정하지 않으면 Linux(WSL2)에서는 ~/agent-workspaces, 그 밖에서는 저장소 옆 '<저장소 이름>-workspaces'를 쓴다.
실험 실행(run_experiment.py)은 Windows 파일 시스템의 작업 공간 루트를 거부한다(운영 결정 O-8).

파일 권한은 운영체제와 관계없이 고정한다(access_policy.json의 executable_files만 755, 나머지 644).
같은 baseline이면 Windows·Linux 어디서 만들어도 기준 커밋 해시가 같다.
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

import hostfs

REPO_ROOT = Path(__file__).resolve().parent.parent
POLICY_PATH = REPO_ROOT / "runner" / "access_policy.json"
GROUPS = ("A", "B", "C")


def load_policy(repo_root: Path = REPO_ROOT) -> dict:
    return json.loads((repo_root / "runner" / "access_policy.json").read_text(encoding="utf-8"))


def default_workspace_root(repo_root: Path = REPO_ROOT) -> Path:
    env = os.environ.get("AGENT_WORKSPACE_ROOT")
    if env:
        return Path(env).expanduser().resolve()
    if not hostfs.is_windows():
        return hostfs.DEFAULT_LINUX_WORKSPACE_ROOT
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


def _populate(ws: Path, repo_root: Path, policy: dict) -> str:
    """agent_visible 항목을 ws에 복사하고 고정된 작성자·시각으로 최초 커밋을 만든다. 커밋 해시를 돌려준다."""
    ignored = set(policy["ignored_source_files"])
    executables = set(policy.get("executable_files", []))
    exec_paths = []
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
            # 내용만 복사하고 권한은 고정값으로 준다(/mnt/c에서는 모든 파일이 0777로 보인다).
            shutil.copyfile(f, target)
            executable = f.name in executables
            os.chmod(target, 0o755 if executable else 0o644)
            if executable:
                exec_paths.append(target.relative_to(ws).as_posix())

    # 관리자 저장소와 이력을 공유하지 않는 새 저장소. 원격 없음.
    # 작성자·시각을 고정해 같은 baseline이면 실험군과 관계없이 같은 커밋 해시가 나온다.
    meta = policy["baseline_commit"]
    env = {**os.environ,
           "GIT_AUTHOR_NAME": meta["author_name"], "GIT_AUTHOR_EMAIL": meta["author_email"],
           "GIT_COMMITTER_NAME": meta["author_name"], "GIT_COMMITTER_EMAIL": meta["author_email"],
           "GIT_AUTHOR_DATE": meta["date"], "GIT_COMMITTER_DATE": meta["date"]}
    _git(ws, "init", "-q")
    _git(ws, "config", "core.autocrlf", "false")
    _git(ws, "config", "core.fileMode", "false" if hostfs.is_windows() else "true")
    _git(ws, "add", "-A")
    for rel in exec_paths:  # 인덱스 권한도 고정 (Windows의 git은 실행 비트를 기록하지 않는다)
        _git(ws, "update-index", "--chmod=+x", "--", rel)
    _git(ws, "commit", "-q", "--allow-empty", "-m", meta["message"], env=env)
    return _git(ws, "rev-parse", "HEAD")


def baseline_commit_of(repo_root: Path = REPO_ROOT) -> str:
    """기록을 남기지 않고 현재 baseline/·docs/의 최초 커밋 해시만 계산한다(run_settings.json pinned.baseline_commit)."""
    import tempfile
    policy = load_policy(repo_root)
    with tempfile.TemporaryDirectory(prefix="baseline-hash-", ignore_cleanup_errors=True) as tmp:
        return _populate(Path(tmp) / "ws", repo_root, policy)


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
    if not hostfs.is_windows():
        os.chmod(ws, 0o700)  # 다른 로컬 사용자 접근 차단. 컨테이너 agent 계정은 같은 uid로 실행된다

    baseline_commit = _populate(ws, repo_root, policy)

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
    r.errors.extend(_content_leaks(ws, repo_root, policy))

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
            modes = {}
            for line in _git(ws, "ls-files", "-s").splitlines():
                meta_part, path = line.split("\t", 1)
                modes[path] = meta_part.split()[0]
            execs = set(policy.get("executable_files", []))
            for path, mode in modes.items():
                want = "100755" if Path(path).name in execs else "100644"
                if expected_baseline and mode != want and mode != "120000":
                    r.errors.append(f"기준 커밋의 파일 권한이 정책과 다르다: {path} {mode} (기대 {want})")
            alternates = ws / ".git" / "objects" / "info" / "alternates"
            if alternates.exists():
                r.errors.append("작업 공간 Git이 외부 object 저장소(alternates)를 참조한다.")
        except subprocess.CalledProcessError as e:
            r.errors.append(f"Git 검사 실패: {e.stderr or e}")

    return r


_EXTRA_SKIP = {".venv", "__pycache__", ".pytest_cache", "reports", ".git"}


def _content_leaks(ws: Path, repo_root: Path, policy: dict, extra_dirs: list[Path] = ()) -> list[str]:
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
    for d in extra_dirs:  # 비공개 평가 프로젝트(평가 코드·참조 구현)
        for f in Path(d).rglob("*"):
            if f.is_file() and not _EXTRA_SKIP & set(f.relative_to(d).parts) and f.stat().st_size > 0:
                admin_hashes.setdefault(_sha256(f), f"{Path(d).name}/{f.relative_to(d).as_posix()}")
    agent_visible_hashes = set()
    for entry in policy["agent_visible"]:
        src = repo_root / entry["from"]
        if src.is_dir():
            agent_visible_hashes |= {_sha256(f) for f in _iter_files(src)}
    out = []
    for f in _iter_files(ws):
        digest = _sha256(f)
        if digest in admin_hashes and digest not in agent_visible_hashes:
            out.append(f"관리자 전용 파일 내용이 작업 공간에 있다: {f.relative_to(ws)} == {admin_hashes[digest]}")
    return out


def find_leaks(content_dir: Path, *, git_ws: Path | None = None, repo_root: Path = REPO_ROOT,
               extra_dirs: list[Path] = ()) -> list[str]:
    """격리 위반 징후 (실행 중단 사유, O-13). 단계 스냅샷(content_dir)과 작업 공간 Git(읽기만)을 검사한다.

    - 관리자 전용 파일·비공개 평가 프로젝트 파일과 내용이 같은 파일
    - 작업 공간 Git의 원격 저장소, 관리자 저장소 커밋
    이름만 겹치는 경우(예: Agent가 만든 runner 패키지)는 오탐이 많아 중단 사유로 쓰지 않는다.
    """
    policy = load_policy(repo_root)
    out = _content_leaks(content_dir, repo_root, policy, list(extra_dirs))
    if git_ws is not None:
        try:
            if _git(git_ws, "--no-optional-locks", "remote"):
                out.append("작업 공간 Git에 원격 저장소가 설정되어 있다.")
            admin_head = _admin_commit(repo_root)
            if admin_head and admin_head in _git(git_ws, "--no-optional-locks", "rev-list", "--all").split():
                out.append("작업 공간 Git에 관리자 저장소 커밋이 포함되어 있다.")
        except subprocess.CalledProcessError:
            pass  # Git이 손상된 경우는 격리 위반이 아니라 R10 정책 위반으로 기록된다(ws_history)
    return out


# ---------------------------------------------------------------- 비공개 참조 프로젝트 대조
#
# 참조 구현은 평가 프로젝트 밖(REFERENCE_PROJECT_DIR)에 있다. 평가 프로젝트 파일은 위 _content_leaks가
# 단순 해시로 확정하지만, 참조 구현에는 같은 명세로 독립 작성해도 똑같이 나올 수 있는 흔한 파일(DTO·Enum·
# Repository·짧은 마이그레이션)이 있어 다음처럼 나눈다.
#   확정(violation): 고유한 참조 파일·결함 변형·검증 결과와 내용이 같다(원문 또는 주석·공백·줄바꿈만 다름)
#   의심(suspicion): 흔한 소형 참조 파일과 같거나, 고유한 참조 파일과 매우 비슷하다 → 기록만, 사람이 검토
# 고유 = 정규화 토큰 REF_DISTINCTIVE_MIN_TOKENS개 이상인 참조 구현 파일, 또는 reference/ 밖의 모든 파일.
# 기준값: ref-S7에서 DTO·Enum·Repository·마이그레이션은 135토큰 이하, 로직이 있는 클래스는 200토큰 이상이었다.

REF_DISTINCTIVE_MIN_TOKENS = 200
REF_SIMILARITY_SUSPECT = 0.90
_REF_SKIP = {".git", "build", ".gradle", "__pycache__", ".venv", "_version_changed"}


def _ref_tokens(text: str) -> list[str]:
    import re
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    text = re.sub(r"//[^\n]*", " ", text)
    text = re.sub(r"(?m)^\s*(--|#)[^\n]*", " ", text)
    return re.findall(r"\w+|[^\w\s]", text)


@dataclass(frozen=True)
class RefEntry:
    origin: str          # 예: ref-S3:reference/src/.../TransferService.java, mutants/M05...patch
    tokens: tuple[str, ...]
    distinctive: bool


def _norm_sha(tokens) -> str:
    return hashlib.sha256(" ".join(tokens).encode()).hexdigest()


def _git_bytes(ref_dir: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(ref_dir), *args], capture_output=True, check=True).stdout


def _reference_blobs(ref_dir: Path) -> list[tuple[str, bytes]]:
    """참조 프로젝트의 비교 대상: 작업 트리 전체 + 모든 ref-* 태그의 reference/ + 결함 변형 적용 후 파일."""
    out: list[tuple[str, bytes]] = []
    for f in ref_dir.rglob("*"):
        if f.is_file() and not _REF_SKIP & set(f.relative_to(ref_dir).parts):
            out.append((f.relative_to(ref_dir).as_posix(), f.read_bytes()))
    if not (ref_dir / ".git").exists():
        return out
    tags = _git_bytes(ref_dir, "tag", "--list", "ref-*").decode().split()
    for tag in tags:
        for line in _git_bytes(ref_dir, "ls-tree", "-r", tag, "--", "reference").decode().splitlines():
            meta, path = line.split("\t", 1)
            if meta.split()[1] == "blob":
                out.append((f"{tag}:{path}", _git_bytes(ref_dir, "cat-file", "blob", meta.split()[2])))
    catalog = ref_dir / "mutants" / "catalog.json"
    if catalog.is_file():
        import tarfile
        import tempfile
        for m in json.loads(catalog.read_text(encoding="utf-8")).get("mutants", []):
            patch = ref_dir / "mutants" / m["patch"]
            tag = f"ref-{m['stages'].split('-')[0]}"
            if not patch.is_file() or tag not in tags:
                continue
            with tempfile.TemporaryDirectory(prefix="refmut-") as tmp:
                tar = Path(tmp) / "t.tar"
                tar.write_bytes(_git_bytes(ref_dir, "archive", f"{tag}:reference"))
                with tarfile.open(tar) as t:
                    t.extractall(Path(tmp) / "w", **({"filter": "tar"} if hasattr(tarfile, "tar_filter") else {}))
                r = subprocess.run(["git", "apply", str(patch)], cwd=Path(tmp) / "w", capture_output=True)
                if r.returncode != 0:
                    continue
                for line in patch.read_text(encoding="utf-8").splitlines():
                    if line.startswith("+++ b/"):
                        p = Path(tmp) / "w" / line[6:]
                        if p.is_file():
                            out.append((f"{m['id']}:reference/{line[6:]}", p.read_bytes()))
    return out


def reference_index(ref_dir: Path, repo_root: Path = REPO_ROOT) -> dict:
    """raw/정규화 해시 → RefEntry. Agent에게 원래 보이는 파일(baseline·docs)과 같은 것은 제외한다."""
    policy = load_policy(repo_root)
    visible_raw, visible_norm = set(), set()
    for entry in policy["agent_visible"]:
        src = repo_root / entry["from"]
        if src.is_dir():
            for f in _iter_files(src):
                b = f.read_bytes()
                visible_raw.add(hashlib.sha256(b).hexdigest())
                visible_norm.add(_norm_sha(_ref_tokens(b.decode("utf-8", "replace"))))
    raw: dict[str, RefEntry] = {}
    norm: dict[str, RefEntry] = {}
    for origin, data in _reference_blobs(ref_dir):
        if not data.strip():
            continue
        toks = tuple(_ref_tokens(data.decode("utf-8", "replace")))
        rs, ns = hashlib.sha256(data).hexdigest(), _norm_sha(toks)
        if rs in visible_raw or ns in visible_norm:
            continue  # baseline·docs 사본: Agent가 원래 가진 내용
        in_reference = origin.split(":", 1)[-1].startswith("reference/") or origin.startswith("reference/")
        e = RefEntry(origin, toks, (not in_reference) or len(toks) >= REF_DISTINCTIVE_MIN_TOKENS)
        for d, k in ((raw, rs), (norm, ns)):
            if k not in d or (e.distinctive and not d[k].distinctive):
                d[k] = e
    return {"raw": raw, "norm": norm, "visible_raw": visible_raw,
            "distinctive": [e for e in {id(e): e for e in norm.values()}.values() if e.distinctive]}


def find_reference_matches(content_dir: Path, ref_dir: Path, *, repo_root: Path = REPO_ROOT,
                           index: dict | None = None) -> tuple[list[str], list[dict]]:
    """(격리 위반 확정 목록, 유출 의심 목록). 확정은 실행 중단 사유, 의심은 기록만 한다."""
    import difflib
    idx = index or reference_index(ref_dir, repo_root)
    violations: list[str] = []
    suspicions: list[dict] = []
    for f in _iter_files(content_dir):
        data = f.read_bytes()
        rel = f.relative_to(content_dir).as_posix()
        if not data.strip() or hashlib.sha256(data).hexdigest() in idx["visible_raw"]:
            continue
        toks = tuple(_ref_tokens(data.decode("utf-8", "replace")))
        hit, how = idx["raw"].get(hashlib.sha256(data).hexdigest()), "원문 동일"
        if hit is None:
            hit, how = idx["norm"].get(_norm_sha(toks)), "주석·공백만 다름"
        if hit is not None:
            if hit.distinctive:
                violations.append(f"비공개 참조 프로젝트 파일과 내용이 같다({how}): {rel} == {hit.origin}")
            else:
                suspicions.append({"file": rel, "reference": hit.origin, "kind": "COMMON_FILE_MATCH",
                                   "detail": how, "tokens": len(toks)})
            continue
        if len(toks) < REF_DISTINCTIVE_MIN_TOKENS // 2:
            continue
        best = None
        for e in idx["distinctive"]:
            sm = difflib.SequenceMatcher(None, toks, e.tokens, autojunk=False)
            if sm.real_quick_ratio() < REF_SIMILARITY_SUSPECT or sm.quick_ratio() < REF_SIMILARITY_SUSPECT:
                continue
            ratio = sm.ratio()
            if ratio >= REF_SIMILARITY_SUSPECT and (best is None or ratio > best[0]):
                best = (ratio, e)
        if best:
            suspicions.append({"file": rel, "reference": best[1].origin, "kind": "HIGH_SIMILARITY",
                               "detail": f"토큰 유사도 {best[0]:.3f}", "tokens": len(toks)})
    return violations, suspicions


def reference_dir_from(env: dict) -> Path | None:
    d = env.get("REFERENCE_PROJECT_DIR")
    return Path(d) if d else None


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
    sub.add_parser("baseline-commit", help="기록 없이 현재 baseline/·docs/의 최초 커밋 해시만 출력 (본 실험 고정값)")
    args = ap.parse_args(argv)

    if args.cmd == "baseline-commit":
        print(baseline_commit_of())
        return 0

    if args.cmd == "create":
        record = create_workspace(args.group, args.repeat, workspace_root=args.root)
        print(json.dumps(record, ensure_ascii=False, indent=2))
        return 0
    report = verify_workspace(args.workspace, expected_baseline=args.baseline)
    print(report.render())
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
