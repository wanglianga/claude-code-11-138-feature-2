"""受管目标目录：树扫描（不跟随符号链接）与目标级独占锁。

应用假定没有外部进程并发修改受管目录；锁用于保证同一应用内两个作业
争同一目标时只准一个进入提交，重复点击不会产生第二份覆盖。
"""
from __future__ import annotations

import fcntl
import os
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .paths import is_relative_to, resolve_managed


@dataclass
class TargetNode:
    rel_path: str
    type: str            # file | dir | symlink | other
    size: int


class TargetError(RuntimeError):
    pass


def list_target_tree(root: Path) -> list[TargetNode]:
    """用 lstat 语义扫描，符号链接/重解析点只记录为 symlink，绝不跟随。"""
    root = root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    nodes: list[TargetNode] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dp = Path(dirpath)
        # os.walk 对含链接目录的处理：followlinks=False 时不会进入链接目录，
        # 但它仍出现在 dirnames，需要单独识别并从递归中剔除。
        kept_dirs = []
        for name in list(dirnames):
            full = dp / name
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            if full.is_symlink():
                nodes.append(TargetNode(rel, "symlink", 0))
            else:
                nodes.append(TargetNode(rel, "dir", 0))
                kept_dirs.append(name)
        dirnames[:] = kept_dirs
        for name in filenames:
            full = dp / name
            rel = str(os.path.relpath(full, root)).replace(os.sep, "/")
            if full.is_symlink():
                nodes.append(TargetNode(rel, "symlink", 0))
            elif full.is_file():
                nodes.append(TargetNode(rel, "file", full.stat().st_size))
            else:
                nodes.append(TargetNode(rel, "other", 0))
    return sorted(nodes, key=lambda n: n.rel_path)


def assert_no_link_in_way(root: Path, rel_paths: list[str]) -> list[str]:
    """提交前对本次触碰路径及其所有父级做 lstat 检查，链接一律拒绝。"""
    problems = []
    root = root.resolve()
    for rel in rel_paths:
        parts = rel.split("/")
        for i in range(1, len(parts) + 1):
            ancestor = root.joinpath(*parts[:i])
            if ancestor.is_symlink():
                problems.append("/".join(parts[:i]))
                break
    return sorted(set(problems))


class TargetLock:
    """基于 flock 的目标级独占锁，锁文件存放在受管工作区的 locks 目录。"""

    def __init__(self, workspace: Path, target_id: str):
        locks = workspace / "locks"
        locks.mkdir(parents=True, exist_ok=True)
        safe = target_id.replace("/", "_")
        self._lock_file = locks / f"{safe}.lock"
        self._fh = None

    def acquire(self, blocking: bool = False) -> bool:
        self._fh = open(self._lock_file, "a+")
        flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
        try:
            fcntl.flock(self._fh.fileno(), flags)
        except BlockingIOError:
            self._fh.close()
            self._fh = None
            return False
        self._fh.write(f"pid={os.getpid()}\n")
        self._fh.flush()
        return True

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            self._fh.close()
        finally:
            self._fh = None

    @contextmanager
    @staticmethod
    def held(workspace: Path, target_id: str, blocking: bool = False):
        lock = TargetLock(workspace, target_id)
        if not lock.acquire(blocking=blocking):
            raise TargetError(f"目标 {target_id} 正被另一个作业占用，本次提交被拒绝")
        try:
            yield lock
        finally:
            lock.release()
