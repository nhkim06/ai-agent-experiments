"""USAGE_LIMIT 일시 중단과 체크포인트 기반 재개 (A/B/C 공통, 재개 프로토콜 resume-v1).

AI 제공자가 이용 한도(USAGE_LIMIT)를 명시적으로 돌려주면 실행을 버리지 않고 일시 중단(PAUSED_USAGE_LIMIT)한다.
Runner는 Claude·Codex 호출 직전마다 체크포인트를 만들고, 관리자가 한도 초기화 후 명시적으로 재개하면
(run_experiment.py --resume <RUN_ID>) 호출 직전 상태로 작업 공간과 그 실험군 DB를 되돌린 뒤 중단된 논리적 호출부터
다시 실행한다. 이미 끝난 호출·Review·검증은 다시 실행하지 않고 기록(journal)으로 재생한다.

저장 위치: 관리자 저장소 results/checkpoints/<run_id>/ (Agent·Review·평가 컨테이너에 마운트되지 않는다)
    state.json                 실행 상태(RUNNING / PAUSED_USAGE_LIMIT / RESUMING / FINISHED / ABORTED_<사유>),
                               호출 시도, 일시 중단 기록. 원자적으로 쓰고 sha256으로 손상을 확인한다
    cp-<순번>-<논리 호출>/      체크포인트(호출 직전): checkpoint.json(+sha256), workspace.tar(작업 공간 전체:
                               추적·미추적·무시 파일, .git, build·.gradle 포함), workspace_manifest.json(파일별 sha256·권한),
                               db/<역할>.sql(개발·공개 테스트 DB 덤프: 스키마·데이터·루틴·트리거)
    interrupted/<물리 호출>/   중단 시점의 작업 공간·DB(부분 변경 보존, 복원에는 쓰지 않음)와 체크포인트 대비 변경 목록
비밀값(비밀번호·API 키·토큰)은 쓰지 않는다. 환경 변수는 이름만 남기고, 저장 전에 비밀값이 들어 있지 않은지 확인한다.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import tarfile
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROTOCOL_VERSION = "resume-v1"
STATE_FILE = "state.json"
CHECKPOINT_FILE = "checkpoint.json"
EXIT_PAUSED = 7

RUN_STATES = ("RUNNING", "PAUSED_USAGE_LIMIT", "RESUMING", "FINISHED")  # + ABORTED_<사유>


class CheckpointError(RuntimeError):
    """체크포인트 저장·검증·복원 실패. 재개를 거부한다."""


# ---------------------------------------------------------------- 이용 한도 판정·초기화 시각

# 제공자 메시지(Claude 결과 이벤트, Codex 오류 이벤트)에 이 표현이 있을 때만 '명시적 이용 한도'로 본다.
# 일반 429(rate limit)·네트워크 오류·stderr에만 나온 문자열은 기존 처리(실행 중단)를 유지한다.
_EXPLICIT_LIMIT = re.compile(r"(?i)usage limit|hit your (\S+ )?limit|(5|five)-hour limit|weekly limit|"
                             r"insufficient_quota|exceeded your (current )?quota|limit (will )?resets?|resets? (at )?\d")
_RESET = re.compile(r"(?i)resets?\s+(?:at\s+)?(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>am|pm)?\s*(?:\((?P<tz>[^)]+)\))?")


def explicit_usage_limit_claude(summary: dict) -> bool:
    """Claude 결과 이벤트가 이용 한도를 알렸는지 (HTTP 429·rate_limit_error와 한도 문구가 함께 있어야 한다)."""
    text = str(summary.get("result_text") or "")
    provider_429 = summary.get("api_error_status") == 429 or summary.get("api_error_type") == "rate_limit_error"
    return bool(_EXPLICIT_LIMIT.search(text)) and (provider_429 or bool(summary.get("agent_error")))


def explicit_usage_limit_codex(messages: list[str]) -> bool:
    """Codex 오류 이벤트(error, turn.failed) 메시지가 이용 한도·할당량 소진을 알렸는지."""
    return any(_EXPLICIT_LIMIT.search(m or "") for m in messages)


def parse_reset(text: str, now: datetime) -> str | None:
    """'resets 11:30am (UTC)' → now 이후 가장 가까운 그 시각(ISO 8601). UTC가 아닌 시간대는 해석하지 않는다."""
    m = _RESET.search(text or "")
    if not m:
        return None
    tz = (m.group("tz") or "UTC").strip().upper()
    if tz not in ("UTC", "GMT", "Z"):
        return None
    h, minute = int(m.group("h")), int(m.group("m") or 0)
    ap = (m.group("ap") or "").lower()
    if ap:
        if not 1 <= h <= 12:
            return None
        h = h % 12 + (12 if ap == "pm" else 0)
    if not (0 <= h <= 23 and 0 <= minute <= 59):
        return None
    now = now.astimezone(timezone.utc)
    at = now.replace(hour=h, minute=minute, second=0, microsecond=0)
    if at <= now:
        at += timedelta(days=1)
    return at.isoformat()


# ---------------------------------------------------------------- 공통


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write_sealed(path: Path, obj: dict, secrets: list[str]) -> str:
    """JSON을 sha256 봉인과 함께 원자적으로 쓴다. 비밀값이 들어 있으면 쓰지 않는다."""
    body = canonical(obj)
    text = body.decode("utf-8")
    leaked = [s for s in secrets if s and len(s) >= 8 and s in text]
    if leaked:
        raise CheckpointError(f"{path.name}에 비밀값이 들어갈 뻔했다(쓰지 않음)")
    digest = sha256_bytes(body)
    _atomic_write(path, json.dumps({"sha256": digest, "body": obj}, ensure_ascii=False, indent=1).encode("utf-8"))
    return digest


def read_sealed(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        body, digest = data["body"], data["sha256"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise CheckpointError(f"{path}: 읽을 수 없다 ({type(e).__name__})")
    if sha256_bytes(canonical(body)) != digest:
        raise CheckpointError(f"{path}: 내용이 봉인(sha256)과 다르다(손상 또는 수정됨)")
    return body


# ---------------------------------------------------------------- 실행 잠금 (같은 Run ID 동시 실행 차단)


class RunLock:
    """run_id별 배타 잠금. 프로세스가 끝나면 운영체제가 풀어 준다(오래된 잠금 파일이 남아도 막히지 않는다)."""

    def __init__(self, path: Path):
        self.path, self._f = path, None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        f = self.path.open("a+")
        try:
            if os.name == "nt":
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            f.close()
            if e.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK, getattr(errno, "EWOULDBLOCK", errno.EAGAIN)) \
                    or os.name == "nt":
                raise CheckpointError(f"같은 실행이 이미 진행 중이다(잠금: {self.path})") from None
            raise
        f.seek(0)
        f.truncate()
        f.write(json.dumps({"pid": os.getpid(), "since": now_iso()}))
        f.flush()
        self._f = f

    def release(self) -> None:
        if self._f:
            try:
                if os.name == "nt":
                    import msvcrt
                    self._f.seek(0)
                    msvcrt.locking(self._f.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self._f.fileno(), fcntl.LOCK_UN)
            finally:
                self._f.close()
                self._f = None

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()


# ---------------------------------------------------------------- 작업 공간 보관·복원


def manifest(root: Path) -> dict:
    """작업 공간 전체(숨김·무시·미추적 파일, .git, build 포함)의 경로별 종류·권한·크기·sha256·링크 대상."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        d = Path(dirpath)
        for name in sorted(dirnames + filenames):
            p = d / name
            rel = p.relative_to(root).as_posix()
            st = p.lstat()
            mode = st.st_mode & 0o7777 if os.name != "nt" else None
            if p.is_symlink():
                out[rel] = {"t": "l", "target": os.readlink(p)}
            elif p.is_dir():
                out[rel] = {"t": "d", "mode": mode}
            else:
                out[rel] = {"t": "f", "mode": mode, "size": st.st_size, "sha256": sha256_file(p)}
    return out


def diff_manifest(before: dict, after: dict) -> dict:
    added = sorted(k for k in after if k not in before)
    deleted = sorted(k for k in before if k not in after)
    changed = sorted(k for k in before if k in after and before[k] != after[k])
    return {"added": added, "deleted": deleted, "modified": changed,
            "changed_total": len(added) + len(deleted) + len(changed)}


def archive_workspace(ws: Path, out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(out, "w", format=tarfile.PAX_FORMAT) as tar:
        for name in sorted(os.listdir(ws)):
            tar.add(ws / name, arcname=name, recursive=True)


def _clear_dir(d: Path) -> None:
    import stat

    def retry(func, p, _exc):
        os.chmod(p, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        func(p)
    for child in list(d.iterdir()):
        if child.is_symlink() or child.is_file():
            try:
                child.unlink()
            except PermissionError:
                os.chmod(child, stat.S_IWRITE)
                child.unlink()
        else:
            shutil.rmtree(child, onerror=retry)


def restore_workspace(ws: Path, tar_path: Path, expected_manifest: dict) -> dict:
    """작업 공간 내용을 모두 지우고 보관본으로 되돌린 뒤, 체크포인트 매니페스트와 같은지 확인한다."""
    if not ws.is_dir():
        raise CheckpointError(f"작업 공간이 없다: {ws}")
    _clear_dir(ws)
    with tarfile.open(tar_path, "r") as tar:
        for m in tar.getmembers():
            if m.name.startswith(("/", "..")) or ".." in Path(m.name).parts:
                raise CheckpointError(f"보관본에 작업 공간 밖 경로가 있다: {m.name}")
        try:
            tar.extractall(ws, filter="tar")
        except TypeError:  # filter 인자가 없는 Python
            tar.extractall(ws)
    got = manifest(ws)
    d = diff_manifest(expected_manifest, got)
    if d["changed_total"]:
        raise CheckpointError(f"복원한 작업 공간이 체크포인트와 다르다: {json.dumps(d, ensure_ascii=False)[:600]}")
    return {"files": sum(1 for v in got.values() if v["t"] == "f"), "verified": True}


# ---------------------------------------------------------------- 체크포인트 저장소


class CheckpointStore:
    def __init__(self, root: Path, run_id: str, secrets: list[str]):
        self.dir = root / run_id
        self.run_id, self.secrets = run_id, secrets

    # ---- 실행 상태

    @property
    def state_path(self) -> Path:
        return self.dir / STATE_FILE

    def exists(self) -> bool:
        return self.state_path.is_file()

    def load_state(self) -> dict:
        if not self.exists():
            raise CheckpointError(f"재개할 실행 상태가 없다: {self.state_path}")
        return read_sealed(self.state_path)

    def save_state(self, state: dict) -> None:
        state["updated_at"] = now_iso()
        write_sealed(self.state_path, state, self.secrets)

    def lock(self) -> RunLock:
        return RunLock(self.dir / ".lock")

    # ---- 체크포인트

    def save(self, meta: dict, ws: Path, db_dumps: dict[str, str]) -> dict:
        """호출 직전 체크포인트. 임시 폴더에 모두 쓴 뒤 이름을 바꿔 원자적으로 만든다."""
        seq = len(self.list()) + 1
        cid = f"cp-{seq:04d}-{meta['stage']}-{meta['next_call']['agent']}-{meta['next_call']['n']}"
        final = self.dir / cid
        tmp = Path(tempfile.mkdtemp(prefix=f".{cid}.", dir=self._ensure_dir()))
        try:
            archive_workspace(ws, tmp / "workspace.tar")
            man = manifest(ws)
            _atomic_write(tmp / "workspace_manifest.json", canonical(man))
            dbs = {}
            for role, sql in sorted(db_dumps.items()):
                p = tmp / "db" / f"{role}.sql"
                _atomic_write(p, sql.encode("utf-8"))
                dbs[role] = {"file": f"db/{role}.sql", "sha256": sha256_bytes(sql.encode("utf-8")),
                             "bytes": len(sql.encode("utf-8"))}
            body = {**meta, "checkpoint_id": cid, "created_at": now_iso(), "protocol_version": PROTOCOL_VERSION,
                    "workspace": {"archive": "workspace.tar", "archive_sha256": sha256_file(tmp / "workspace.tar"),
                                  "manifest": "workspace_manifest.json",
                                  "manifest_sha256": sha256_file(tmp / "workspace_manifest.json"),
                                  "files": sum(1 for v in man.values() if v["t"] == "f")},
                    "databases": dbs}
            write_sealed(tmp / CHECKPOINT_FILE, body, self.secrets)
            os.replace(tmp, final)
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        self._prune(keep=cid)
        return body

    def _ensure_dir(self) -> Path:
        self.dir.mkdir(parents=True, exist_ok=True)
        return self.dir

    def list(self) -> list[Path]:
        if not self.dir.is_dir():
            return []
        return sorted(p for p in self.dir.iterdir() if p.is_dir() and p.name.startswith("cp-"))

    def _prune(self, keep: str) -> None:
        """이전 체크포인트의 큰 파일(작업 공간·DB 보관본)만 지운다. 메타데이터·매니페스트는 남긴다."""
        for p in self.list():
            if p.name != keep:
                (p / "workspace.tar").unlink(missing_ok=True)
                shutil.rmtree(p / "db", ignore_errors=True)

    def latest(self) -> Path | None:
        cps = self.list()
        return cps[-1] if cps else None

    def verify(self, cp_dir: Path) -> dict:
        """봉인·보관본 sha256 확인. 손상이면 CheckpointError."""
        body = read_sealed(cp_dir / CHECKPOINT_FILE)
        if body.get("protocol_version") != PROTOCOL_VERSION:
            raise CheckpointError(f"재개 프로토콜이 다르다: {body.get('protocol_version')} (현재 {PROTOCOL_VERSION})")
        w = body["workspace"]
        for rel, want in ((w["archive"], w["archive_sha256"]), (w["manifest"], w["manifest_sha256"])):
            p = cp_dir / rel
            if not p.is_file():
                raise CheckpointError(f"체크포인트 파일이 없다: {p}")
            if sha256_file(p) != want:
                raise CheckpointError(f"체크포인트 파일이 손상되었다: {p}")
        for role, d in body["databases"].items():
            p = cp_dir / d["file"]
            if not p.is_file() or sha256_file(p) != d["sha256"]:
                raise CheckpointError(f"DB 보관본이 없거나 손상되었다: {p}")
        return body

    def load_manifest(self, cp_dir: Path, body: dict) -> dict:
        return json.loads((cp_dir / body["workspace"]["manifest"]).read_text(encoding="utf-8"))

    def db_dump(self, cp_dir: Path, body: dict, role: str) -> str:
        return (cp_dir / body["databases"][role]["file"]).read_text(encoding="utf-8")

    def save_interrupted(self, physical_id: str, ws: Path, db_dumps: dict[str, str], cp_dir: Path | None,
                         cp_body: dict | None) -> dict:
        """중단 시점의 작업 공간·DB를 따로 보존하고, 체크포인트 대비 부분 변경을 식별한다."""
        d = self._ensure_dir() / "interrupted" / physical_id
        d.mkdir(parents=True, exist_ok=True)
        archive_workspace(ws, d / "workspace.tar")
        man = manifest(ws)
        _atomic_write(d / "workspace_manifest.json", canonical(man))
        out = {"dir": d.name, "workspace_archive_sha256": sha256_file(d / "workspace.tar"), "databases": {}}
        for role, sql in db_dumps.items():
            _atomic_write(d / "db" / f"{role}.sql", sql.encode("utf-8"))
            changed = None
            if cp_body and role in cp_body["databases"]:
                changed = sha256_bytes(sql.encode("utf-8")) != cp_body["databases"][role]["sha256"]
            out["databases"][role] = {"sha256": sha256_bytes(sql.encode("utf-8")), "changed_since_checkpoint": changed}
        if cp_dir is not None and cp_body is not None:
            out["workspace_changes"] = diff_manifest(self.load_manifest(cp_dir, cp_body), man)
        _atomic_write(d / "summary.json", canonical(out))
        return out
