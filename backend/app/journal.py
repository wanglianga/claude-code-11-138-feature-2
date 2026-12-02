"""写前恢复日志（write-ahead recovery journal）。

提交策略（开发者选择的方案）：不复制整棵影子树，只对本次触碰的文件做日志。
- 覆盖：先把原文件复制到作业备份区并 fsync，再原子替换；
- 新建：记录意图后写入临时文件再 os.replace 落位；
- 新目录：记录意图后 mkdir。
每条变更先追加 intended 记录、执行后再追加 done；恢复时按反向次序处理，
以记录中的最新状态为准，可在进程重开后重入。
恢复本身失败：保留全部备份，把作业标成 needs_manual_recovery，绝不假报已回滚。
"""
from __future__ import annotations

import json
import os
import shutil
import time
import zlib
from dataclasses import dataclass, field
from pathlib import Path

from .paths import is_relative_to, resolve_managed


class JournalError(RuntimeError):
    pass


class InjectedFailure(RuntimeError):
    """测试用故障注入：在完成指定次数替换后主动中断提交。"""


@dataclass
class JournalOp:
    id: int
    kind: str                  # mkdir | backup | overwrite | create
    rel: str
    state: str = "intended"    # intended | done
    backup_rel: str | None = None
    staged_rel: str | None = None
    size: int = 0


@dataclass
class RecoveryReport:
    rolled_back: bool
    needs_manual: bool
    restored: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    backup_bytes_kept: int = 0


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Journal:
    """单作业的追加式 JSONL 日志与备份区。"""

    def __init__(self, job_dir: Path, target_root: Path):
        self.job_dir = job_dir
        self.target_root = target_root.resolve()
        self.path = job_dir / "journal.jsonl"
        self.backup_root = job_dir / "backup"
        self._fh = None
        self.ops: dict[int, JournalOp] = {}
        self._counter = 0
        self.status = "new"

    # ---------- 持久化 ----------
    def open(self) -> "Journal":
        self.job_dir.mkdir(parents=True, exist_ok=True)
        self.backup_root.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            self._reload()
        self._fh = open(self.path, "a", encoding="utf-8")
        if not self.ops:
            self._write({"type": "begin", "ts": time.time()})
        return self

    def close(self) -> None:
        if self._fh is not None:
            self._fh.flush()
            os.fsync(self._fh.fileno())
            self._fh.close()
            self._fh = None

    def _reload(self) -> None:
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            if rec["type"] == "status":
                self.status = rec["status"]
            elif rec["type"] == "op":
                op = JournalOp(
                    id=rec["id"], kind=rec["kind"], rel=rec["rel"],
                    state=rec.get("state", "intended"),
                    backup_rel=rec.get("backup_rel"),
                    staged_rel=rec.get("staged_rel"),
                    size=rec.get("size", 0),
                )
                self.ops[op.id] = op
                self._counter = max(self._counter, op.id)
            elif rec["type"] == "op-state":
                if rec["id"] in self.ops:
                    self.ops[rec["id"]].state = rec["state"]

    def _write(self, rec: dict) -> None:
        self._fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self._fh.flush()
        os.fsync(self._fh.fileno())

    def set_status(self, status: str) -> None:
        self.status = status
        self._write({"type": "status", "status": status, "ts": time.time()})

    def _intend(self, kind: str, rel: str, **extra) -> JournalOp:
        self._counter += 1
        op = JournalOp(id=self._counter, kind=kind, rel=rel, **extra)
        self.ops[op.id] = op
        rec = {"type": "op", "id": op.id, "kind": kind, "rel": rel,
               "state": "intended", "ts": time.time()}
        rec.update({k: v for k, v in extra.items() if v is not None})
        self._write(rec)
        return op

    def _done(self, op: JournalOp) -> None:
        op.state = "done"
        self._write({"type": "op-state", "id": op.id, "state": "done", "ts": time.time()})

    # ---------- 提交期变更（全部先写日志再动文件系统） ----------
    def mkdir(self, rel: str) -> None:
        op = self._intend("mkdir", rel)
        target = resolve_managed(self.target_root, rel)
        target.mkdir(parents=True, exist_ok=True)
        self._done(op)

    def backup_and_replace(self, rel: str, staged_file: Path) -> tuple[int, int]:
        """覆盖既有常规文件：备份原文件 -> 原子替换。

        返回 (新文件字节数, 备份复制字节数)。
        """
        target = resolve_managed(self.target_root, rel)
        # 不跟随符号链接：到这里之前已做 lstat 拒绝，这里再防御一次
        if target.is_symlink():
            raise JournalError(f"拒绝覆盖符号链接: {rel}")
        self._counter += 1
        backup_rel = f"backup/{self._counter:05d}.bin"
        backup = self.job_dir / backup_rel
        original_size = target.stat().st_size
        bop = self._intend("backup", rel, backup_rel=backup_rel, size=original_size)
        # copy2 保留内容与元数据；流式复制并 fsync
        with open(target, "rb") as src, open(backup, "wb") as dst:
            shutil.copyfileobj(src, dst, length=64 * 1024)
            dst.flush()
            os.fsync(dst.fileno())
        self._done(bop)

        op = self._intend("overwrite", rel, staged_rel=str(staged_file), backup_rel=backup_rel)
        self._atomic_place(staged_file, target)
        self._done(op)
        return target.stat().st_size, original_size

    def create_file(self, rel: str, staged_file: Path) -> int:
        op = self._intend("create", rel, staged_rel=str(staged_file))
        target = resolve_managed(self.target_root, rel)
        if target.exists() or target.is_symlink():
            raise JournalError(f"新建目标意外已存在: {rel}")
        self._atomic_place(staged_file, target)
        self._done(op)
        return target.stat().st_size

    @staticmethod
    def _atomic_place(staged_file: Path, target: Path) -> None:
        tmp = target.with_name(target.name + ".zwb-tmp")
        with open(staged_file, "rb") as src, open(tmp, "wb") as dst:
            shutil.copyfileobj(src, dst, length=64 * 1024)
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(tmp, target)
        _fsync_dir(target.parent)

    # ---------- 恢复 ----------
    def needs_recovery(self) -> bool:
        if not self.path.exists():
            return False
        if not self.ops and self.path.stat().st_size > 0:
            self._reload()
        return any(op.state != "done" for op in self.ops.values()) or \
            self.status in ("applying", "rolling_back")

    def rollback(self) -> RecoveryReport:
        """按反向次序撤销已记录的变更。任何一步失败都转为待人工恢复。"""
        report = RecoveryReport(rolled_back=False, needs_manual=False)
        self.set_status("rolling_back")
        # 反向处理；同一 rel 上 backup->overwrite 的顺序天然由 id 保证
        for op in sorted(self.ops.values(), key=lambda o: o.id, reverse=True):
            try:
                target = resolve_managed(self.target_root, op.rel)
                if op.kind == "overwrite":
                    # 只回滚已落地的替换；intended 且未 done 说明替换没发生
                    if op.state == "done":
                        backup = self.job_dir / op.backup_rel
                        if not backup.exists():
                            raise JournalError(f"备份缺失，无法恢复 {op.rel}")
                        tmp = target.with_name(target.name + ".zwb-rb")
                        shutil.copy2(backup, tmp)
                        os.replace(tmp, target)
                        _fsync_dir(target.parent)
                        report.restored.append({"rel": op.rel, "action": "restored_backup",
                                                "size": backup.stat().st_size})
                elif op.kind == "create":
                    if op.state == "done":
                        if target.is_symlink() or target.is_file():
                            target.unlink()
                            report.restored.append({"rel": op.rel, "action": "removed_created"})
                        elif not target.exists():
                            report.restored.append({"rel": op.rel, "action": "already_absent"})
                        else:
                            raise JournalError(f"新建路径类型异常，拒绝删除: {op.rel}")
                elif op.kind == "mkdir":
                    if op.state == "done" and target.exists() and not target.is_symlink():
                        try:
                            target.rmdir()  # 仅空目录可删，非空会抛错
                            report.restored.append({"rel": op.rel, "action": "removed_dir"})
                        except OSError:
                            # 目录非空：可能含已回滚失败的残留，保留并上报
                            raise JournalError(f"目录非空，无法移除: {op.rel}")
                elif op.kind == "backup":
                    # 备份记录本身无需回滚，备份文件保留到提交成功后清理
                    continue
            except JournalError as exc:
                report.errors.append(str(exc))
                report.needs_manual = True
                break
            except OSError as exc:
                report.needs_manual = True
                report.errors.append(f"恢复 {op.rel} 失败: {exc}")
                break

        if report.needs_manual:
            self.set_status("needs_manual_recovery")
            report.backup_bytes_kept = self._backup_bytes()
            self.close()
            return report

        self.set_status("rolled_back")
        report.rolled_back = True
        return report

    def _backup_bytes(self) -> int:
        total = 0
        if self.backup_root.exists():
            for f in self.backup_root.rglob("*"):
                if f.is_file():
                    total += f.stat().st_size
        return total

    def discard_backups(self) -> None:
        """提交成功并核验通过后清理备份。"""
        if self.backup_root.exists():
            shutil.rmtree(self.backup_root)
        self.backup_root.mkdir(parents=True, exist_ok=True)

    def verify_target(self, manifest: list[dict]) -> dict:
        """按清单核验实际目标：存在性、类型（非符号链接）、大小与 CRC。"""
        results = []
        all_ok = True
        for item in manifest:
            rel = item["rel_path"]
            target = resolve_managed(self.target_root, rel)
            check = {"rel_path": rel, "exists": False, "is_symlink": target.is_symlink(),
                     "size_ok": False, "crc_ok": False, "actual_size": 0}
            if target.exists() and not target.is_symlink() and target.is_file():
                check["exists"] = True
                actual = target.stat().st_size
                check["actual_size"] = actual
                check["size_ok"] = actual == item["size"]
                crc = 0
                with open(target, "rb") as fh:
                    while True:
                        buf = fh.read(64 * 1024)
                        if not buf:
                            break
                        crc = zlib.crc32(buf, crc)
                check["crc_ok"] = (crc & 0xFFFFFFFF) == item["crc32"]
            if not (check["exists"] and check["size_ok"] and check["crc_ok"]
                    and not check["is_symlink"]):
                all_ok = False
            results.append(check)
        return {"all_ok": all_ok, "checks": results}
