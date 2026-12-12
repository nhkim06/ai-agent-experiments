"""운영체제·파일 시스템 차이를 한곳에서 다룬다 (Runner·Sandbox 공통).

실험 작업 공간은 A/B/C 모두 WSL2 Linux 파일 시스템(ext4)에 둔다(운영 결정 O-8).
Windows 드라이브(C:\\ 또는 WSL의 /mnt/c, 9p/drvfs)를 바인드 마운트하면 컨테이너의 파일 접근이 매우 느려
실행 시간 측정이 불안정해지기 때문이다.

경로는 pathlib로만 다루고, Windows 실행 파일(mysql.exe)에 넘길 때만 wslpath로 변환한다.
"""

from __future__ import annotations

import os
import posixpath
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath

# WSL에서 Windows 드라이브를 붙이는 파일 시스템 종류
WINDOWS_FS_TYPES = {"9p", "drvfs", "v9fs"}

DEFAULT_LINUX_WORKSPACE_ROOT = Path.home() / "agent-workspaces"


def is_windows() -> bool:
    return os.name == "nt"


def is_wsl(osrelease: str | None = None) -> bool:
    if sys.platform != "linux" and osrelease is None:
        return False
    if osrelease is None:
        try:
            osrelease = Path("/proc/sys/kernel/osrelease").read_text(encoding="utf-8")
        except OSError:
            return False
    return "microsoft" in osrelease.lower()


def _unescape_mount(field: str) -> str:
    # /proc/mounts는 공백 등을 8진수(\040)로 적는다
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def parse_mounts(text: str) -> list[tuple[str, str]]:
    """/proc/self/mounts 내용 → [(마운트 지점, 파일 시스템 종류)]"""
    out = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 3:
            out.append((_unescape_mount(parts[1]), parts[2]))
    return out


def mount_fstype(path: Path, mounts: list[tuple[str, str]] | None = None) -> str | None:
    """path가 속한 마운트의 파일 시스템 종류. 아직 없는 경로는 존재하는 가장 가까운 상위로 판단한다."""
    if mounts is None:
        try:
            mounts = parse_mounts(Path("/proc/self/mounts").read_text(encoding="utf-8"))
        except OSError:
            return None
    p = PurePosixPath(posixpath.abspath(Path(path).as_posix()))
    best, best_len = None, -1
    for point, fstype in mounts:
        mp = PurePosixPath(point)
        if (p == mp or mp in p.parents) and len(mp.parts) > best_len:
            best, best_len = fstype, len(mp.parts)
    return best


def linux_fs_problem(path: Path, *, windows: bool | None = None,
                     mounts: list[tuple[str, str]] | None = None) -> str | None:
    """작업 공간 루트로 쓸 수 없는 이유. 문제가 없으면 None."""
    windows = is_windows() if windows is None else windows
    if windows:
        return (f"{path}: Windows 파일 시스템이다. Runner를 WSL2(Ubuntu) 안에서 실행하고 "
                f"작업 공간 루트를 Linux 경로(기본 {DEFAULT_LINUX_WORKSPACE_ROOT.as_posix()}의 WSL 홈 아래)에 둔다.")
    fstype = mount_fstype(path, mounts)
    if fstype in WINDOWS_FS_TYPES:
        return (f"{path}: Windows 드라이브({fstype})다. WSL Linux 파일 시스템(예: ~/agent-workspaces)을 쓴다.")
    return None


def for_native_program(path: Path, program: str) -> str:
    """WSL에서 Windows 실행 파일(*.exe)에 넘길 경로는 Windows 형식으로 바꾼다."""
    if not is_windows() and program.lower().endswith(".exe"):
        return subprocess.run(["wslpath", "-w", str(path)], capture_output=True, text=True,
                              check=True).stdout.strip()
    return str(path)


def windows_program_files() -> list[Path]:
    """Windows 'Program Files' 위치. Windows에서는 C:\\Program Files, WSL에서는 /mnt/c/Program Files."""
    if is_windows():
        return [Path(os.environ.get("ProgramFiles", r"C:\Program Files"))]
    if is_wsl():
        return [Path("/mnt/c/Program Files")]
    return []
