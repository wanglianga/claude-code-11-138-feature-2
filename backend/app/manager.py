"""作业管理器：归档/目标/作业的生命周期编排。

状态机：
  draft -> planned -> staging -> staged -> committing
        -> committed | rolled_back | needs_manual_recovery | failed | cancelled
所有关键状态写 SQLite，提交变更走写前日志；进程重开在启动时按持久状态恢复。
"""
from __future__ import annotations

import json
import threading
import time
import uuid
import zlib
from pathlib import Path

from .db import Database, row_to_job
from .journal import InjectedFailure, Journal, JournalError
from .paths import resolve_managed, validate_rel_path
from .planner import build_plan
from .staging import stage_plan
from .target import TargetLock, TargetError, assert_no_link_in_way, list_target_tree
from .zipreader import ZipRejectedError, read_archive

VALID_PHASES = {
    "draft", "planning", "staging", "staged", "applying", "verifying",
    "committed", "failed", "cancelled", "rolled_back", "needs_manual_recovery",
}


class ManagerError(RuntimeError):
    pass


class JobManager:
    def __init__(self, workspace: Path):
        self.ws = Path(workspace).resolve()
        self.archives_dir = self.ws / "archives"
        self.targets_dir = self.ws / "targets"
        self.jobs_dir = self.ws / "jobs"
        for d in (self.archives_dir, self.targets_dir, self.jobs_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.db = Database(self.ws / "app.db")
        self._cancel = threading.Event()
        self._commit_locks: dict[str, threading.Lock] = {}
        self._commit_locks_guard = threading.Lock()

    # ---------------- 归档 ----------------
    def save_archive(self, filename: str, content: bytes) -> dict:
        archive_id = uuid.uuid4().hex[:12]
        path = self.archives_dir / f"{archive_id}.zip"
        path.write_bytes(content)
        try:
            archive = read_archive(str(path))
        except ZipRejectedError:
            path.unlink(missing_ok=True)
            raise
        return self._archive_view(archive_id, filename, archive)

    def get_archive_model(self, archive_id: str):
        path = self._archive_path(archive_id)
        return read_archive(str(path))

    def _archive_path(self, archive_id: str) -> Path:
        p = self.archives_dir / f"{archive_id}.zip"
        if not p.exists():
            raise ManagerError("归档不存在")
        return p

    def list_archives(self) -> list[dict]:
        out = []
        for p in sorted(self.archives_dir.glob("*.zip")):
            archive_id = p.stem
            try:
                arc = read_archive(str(p))
                out.append(self._archive_view(archive_id, p.name, arc))
            except ZipRejectedError as exc:
                out.append({"archive_id": archive_id, "filename": p.name,
                            "rejected": True, "error": str(exc)})
        return out

    @staticmethod
    def _archive_view(archive_id: str, filename: str, arc) -> dict:
        return {
            "archive_id": archive_id,
            "filename": filename,
            "file_count": arc.file_count,
            "dir_count": arc.dir_count,
            "total_declared_uncompressed": arc.total_declared_uncompressed,
            "entries": [
                {
                    "seq": e.seq, "name": e.name, "is_dir": e.is_dir,
                    "method": e.method_name, "crc32": f"{e.crc32:08x}",
                    "compressed_size": e.compressed_size,
                    "uncompressed_size": e.uncompressed_size,
                    "encrypted": e.encrypted, "flags": e.flags,
                    "mode": f"{e.mode:o}" if e.mode is not None else None,
                }
                for e in arc.entries
            ],
        }

    # ---------------- 目标 ----------------
    def create_target(self, target_id: str) -> dict:
        validate_rel_path(target_id)
        root = self.targets_dir / target_id
        root.mkdir(parents=True, exist_ok=False)
        return {"target_id": target_id, "tree": self.target_tree(target_id)}

    def list_targets(self) -> list[dict]:
        if not self.targets_dir.exists():
            return []
        return [{"target_id": p.name} for p in sorted(self.targets_dir.iterdir()) if p.is_dir()]

    def target_root(self, target_id: str) -> Path:
        validate_rel_path(target_id)
        root = (self.targets_dir / target_id).resolve()
        if not root.is_relative_to(self.targets_dir.resolve()):
            raise ManagerError("目标 ID 非法")
        if not root.exists():
            raise ManagerError("目标目录不存在")
        return root

    def target_tree(self, target_id: str) -> list[dict]:
        root = self.target_root(target_id)
        return [n.__dict__ for n in list_target_tree(root)]

    def _existing_rel_paths(self, target_id: str) -> set[str]:
        return {n.rel_path for n in list_target_tree(self.target_root(target_id))}

    # ---------------- 作业 ----------------
    def create_job(self, archive_id: str, target_id: str) -> dict:
        # 提前校验两者存在
        self._archive_path(archive_id)
        self.target_root(target_id)
        job_id = uuid.uuid4().hex[:12]
        (self.jobs_dir / job_id).mkdir(parents=True, exist_ok=True)
        now = time.time()
        self.db.execute(
            "INSERT INTO jobs(id, archive_id, target_id, status, phase, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (job_id, archive_id, target_id, "draft", "draft", now, now),
        )
        self.db.add_event(job_id, "draft", "info", "作业已创建")
        return self.get_job(job_id)

    def get_job(self, job_id: str) -> dict:
        row = self.db.query_one("SELECT * FROM jobs WHERE id=?", (job_id,))
        if row is None:
            raise ManagerError("作业不存在")
        job = row_to_job(row)
        job["events"] = self.db.events(job_id)
        return job

    def list_jobs(self) -> list[dict]:
        rows = self.db.query("SELECT id FROM jobs ORDER BY created_at")
        return [self.get_job(r["id"]) for r in rows]

    def _update(self, job_id: str, **fields) -> None:
        if not fields:
            return
        fields["updated_at"] = time.time()
        sets = ", ".join(f"{k}=?" for k in fields)
        params = tuple(
            json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v
            for k, v in fields.items()
        )
        self.db.execute(f"UPDATE jobs SET {sets} WHERE id=?", (*params, job_id))

    def plan_job(self, job_id: str, selected_seqs: list[int], decisions: dict,
                 limits: dict) -> dict:
        job = self.get_job(job_id)
        if job["phase"] not in ("draft", "planning", "staged", "failed",
                                "rolled_back", "cancelled"):
            raise ManagerError(f"当前阶段 {job['phase']} 不允许重新规划")
        archive = self.get_archive_model(job["archive_id"])
        self._update(job_id, phase="planning", selected_seqs=selected_seqs,
                     decisions=decisions, limits_json=limits,
                     progress_json={"phase": "planning"})
        existing = self._existing_rel_paths(job["target_id"])
        result = build_plan(archive, selected_seqs, decisions, existing)
        plan_json = {
            "valid": result.valid,
            "errors": result.errors,
            "total_files": result.total_files,
            "total_bytes": result.total_bytes,
            "collision_count": result.collision_count,
            "existing_conflict_count": result.existing_conflict_count,
            "items": [item.__dict__ for item in result.items],
        }
        self._update(job_id, plan_json=plan_json,
                     phase="planned" if result.valid else "draft",
                     progress_json={"phase": "planned" if result.valid else "draft"})
        self.db.add_event(job_id, "planning", "info" if result.valid else "error",
                          f"规划完成: valid={result.valid}, 错误 {len(result.errors)} 条")
        return self.get_job(job_id)

    # ---------------- 暂存（后台线程） ----------------
    def request_cancel(self, job_id: str) -> dict:
        self._update(job_id, cancel_requested=1)
        self.db.add_event(job_id, self.get_job(job_id)["phase"], "warning",
                          "收到取消请求（取消只登记请求，终态待当前恢复/处理结束）")
        return self.get_job(job_id)

    def _cancel_flag(self, job_id: str):
        def check() -> bool:
            row = self.db.query_one("SELECT cancel_requested FROM jobs WHERE id=?", (job_id,))
            return bool(row and row["cancel_requested"])
        return check

    def start_staging(self, job_id: str) -> dict:
        job = self.get_job(job_id)
        plan = job["plan_json"]
        if not plan or not plan.get("valid"):
            raise ManagerError("规划未通过校验，不能进入暂存")
        if job["phase"] not in ("planned", "staged", "rolled_back", "cancelled", "failed"):
            raise ManagerError(f"当前阶段 {job['phase']} 不能启动暂存")
        # 仅在失败/取消后的重试中清掉旧取消请求；首次暂存保留预先登记的取消意图
        if job["phase"] in ("rolled_back", "cancelled", "failed"):
            self._update(job_id, cancel_requested=0)
        self._update(job_id, phase="staging",
                     progress_json={"phase": "staging", "done": 0,
                                    "total": plan["total_files"], "message": "开始暂存"})
        self.db.add_event(job_id, "staging", "info", "暂存线程启动")
        t = threading.Thread(target=self._staging_worker, args=(job_id,), daemon=True)
        t.start()
        return self.get_job(job_id)

    def _staging_worker(self, job_id: str) -> None:
        job = self.get_job(job_id)
        archive = self.get_archive_model(job["archive_id"])
        from .planner import PlannedItem
        items = [PlannedItem(**i) for i in job["plan_json"]["items"]]
        staging_root = self.jobs_dir / job_id / "staging"
        # 重入时清空旧暂存
        import shutil
        if staging_root.exists():
            shutil.rmtree(staging_root)
        try:
            report = stage_plan(
                archive, items, staging_root, job["limits_json"],
                cancel_check=self._cancel_flag(job_id),
            )
        except Exception as exc:  # StagingError / LimitExceeded / ZipRejectedError
            self._update(job_id, phase="failed",
                         progress_json={"phase": "staging", "error": str(exc)})
            self.db.add_event(job_id, "staging", "error", f"暂存失败: {exc}")
            return
        if report.cancelled:
            self._update(job_id, phase="cancelled",
                         progress_json={"phase": "staging", "cancelled": True})
            self.db.add_event(job_id, "staging", "warning", "暂存被取消")
            return
        staged_json = [f.__dict__ for f in report.files]
        self._update(job_id, phase="staged",
                     progress_json={"phase": "staged", "total_files": report.total_files,
                                    "total_bytes": report.total_bytes})
        self.db.add_event(
            job_id, "staged", "info",
            f"暂存完成并通过 CRC/实际输出量核验: {report.total_files} 文件, "
            f"{report.total_bytes} 字节",
        )
        # 暂存清单另存一份，提交与核验使用
        (self.jobs_dir / job_id / "staged_manifest.json").write_text(
            json.dumps(staged_json, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    # ---------------- 故障注入 ----------------
    def arm_failure(self, job_id: str, after: int | None,
                    fail_recovery: bool = False) -> dict:
        job = self.get_job(job_id)
        if job["phase"] not in ("staged", "failed", "rolled_back",
                                "needs_manual_recovery", "planned"):
            raise ManagerError("仅能在提交前布置故障注入")
        self._update(job_id, fail_inject_after=after, fail_recovery=1 if fail_recovery else 0)
        self.db.add_event(job_id, job["phase"], "warning",
                          f"故障注入已布置: 第 {after} 次替换后中断; "
                          f"恢复失败模拟={fail_recovery}")
        return self.get_job(job_id)

    # ---------------- 正式提交 ----------------
    def commit(self, job_id: str) -> dict:
        with self._job_lock(job_id):
            job = self.get_job(job_id)
            if job["phase"] in ("committed",):
                raise ManagerError("作业已提交，重复点击不会产生第二份覆盖")
            # 锁竞争等提交期失败后允许重试，但暂存清单必须仍在
            if job["phase"] not in ("staged", "failed"):
                raise ManagerError(f"当前阶段 {job['phase']}，仅 staged 作业可提交")
            if not (self.jobs_dir / job_id / "staged_manifest.json").exists():
                raise ManagerError("暂存清单缺失，请重新暂存后再提交")
            manifest_now = json.loads(
                (self.jobs_dir / job_id / 'staged_manifest.json').read_text())
            # 立即进入应用中，避免观察者把上一轮的 failed 当成新一轮结果
            self._update(job_id, phase='applying',
                         progress_json={'phase': 'applying', 'placed': 0,
                                        'total': len(manifest_now),
                                        'message': '等待目标独占锁'})
            thread = threading.Thread(target=self._commit_worker, args=(job_id,), daemon=True)
            thread.start()
            return self.get_job(job_id)

    def _job_lock(self, job_id: str) -> threading.Lock:
        with self._commit_locks_guard:
            lock = self._commit_locks.setdefault(job_id, threading.Lock())
        return lock

    def _commit_worker(self, job_id: str) -> None:
        job = self.get_job(job_id)
        target_root = self.target_root(job["target_id"])
        staging_root = self.jobs_dir / job_id / "staging"
        manifest = json.loads(
            (self.jobs_dir / job_id / "staged_manifest.json").read_text(encoding="utf-8")
        )
        plan_items = [i for i in job["plan_json"]["items"] if i["action"] != "skip"]
        file_items = [i for i in plan_items if not i["is_dir"]]
        dir_items = [i for i in plan_items if i["is_dir"]]
        touched = [i["final_rel_path"] for i in plan_items]

        try:
            with TargetLock.held(self.ws, job["target_id"], blocking=False):
                self._do_apply(job_id, target_root, staging_root, manifest,
                               file_items, dir_items, touched)
        except TargetError as exc:
            self._update(job_id, phase="failed",
                         progress_json={**self.get_job(job_id)["progress_json"],
                                        "error": str(exc)})
            self.db.add_event(job_id, "applying", "error", f"未取得目标独占锁: {exc}")
        except Exception as exc:  # 包含注入失败、取消、IO 错误
            self.db.add_event(job_id, "applying", "error", f"提交中断: {exc}")
            self._handle_apply_failure(job_id, exc)

    def _do_apply(self, job_id, target_root, staging_root, manifest,
                  file_items, dir_items, touched) -> None:
        job = self.get_job(job_id)
        # 提交前链接/重解析点防御：触碰路径及全部父级
        link_problems = assert_no_link_in_way(target_root, touched)
        if link_problems:
            raise ManagerError(f"目标路径上存在符号链接/重解析点，拒绝提交: {link_problems}")

        journal = Journal(self.jobs_dir / job_id, target_root).open()
        journal.set_status("applying")
        self._update(job_id, phase="applying",
                     progress_json={"phase": "applying", "placed": 0,
                                    "total": len(file_items)})
        self.db.add_event(job_id, "applying", "info",
                          f"取得目标独占锁，开始按日志应用 {len(file_items)} 个文件")

        cancel = self._cancel_flag(job_id)
        # 1) 目录：归档目录条目 + 文件的父目录，按深度排序，仅记录真实新建
        all_dirs = {i["final_rel_path"].rstrip("/") for i in dir_items}
        for f in file_items:
            parts = f["final_rel_path"].split("/")
            for k in range(1, len(parts)):
                all_dirs.add("/".join(parts[:k]))
        for rel in sorted(all_dirs, key=lambda p: (p.count("/"), p)):
            target = resolve_managed(target_root, rel)
            if target.exists() or target.is_symlink():
                if target.is_symlink() or not target.is_dir():
                    raise ManagerError(f"目录路径被非目录占用: {rel}")
                continue
            journal.mkdir(rel)

        # 2) 文件：存在常规文件则备份后覆盖，否则新建
        placements = 0
        backup_bytes = 0
        for item in file_items:
            if cancel():
                raise InjectedFailure("提交过程中收到取消请求，停止应用并回滚")
            rel = item["final_rel_path"]
            staged_file = resolve_managed(staging_root, rel)
            if not staged_file.is_file():
                raise JournalError(f"暂存文件缺失: {rel}")
            target = resolve_managed(target_root, rel)
            if target.is_symlink():
                raise JournalError(f"拒绝覆盖符号链接: {rel}")
            if target.exists():
                if not target.is_file():
                    raise JournalError(f"目标存在且不是常规文件: {rel}")
                written, copied = journal.backup_and_replace(rel, staged_file)
                backup_bytes += copied
                placements += 1
            else:
                written = journal.create_file(rel, staged_file)
                placements += 1
            self._update(job_id, progress_json={"phase": "applying", "placed": placements,
                                                "total": len(file_items),
                                                "backup_bytes": backup_bytes})
            injected = self.get_job(job_id).get("fail_inject_after")
            if injected is not None and placements >= int(injected):
                journal.close()
                raise InjectedFailure(
                    f"故障注入：第 {placements} 次替换后中断（模拟进程失败）"
                )

        # 3) 按清单核验实际目标，而不是只看任务状态
        journal.set_status("verifying")
        verify = journal.verify_target(
            [{"rel_path": m["rel_path"], "size": m["actual_size"], "crc32": m["crc32"]}
             for m in manifest]
        )
        if not verify["all_ok"]:
            journal.close()
            raise JournalError(f"提交后目标核验失败: {json.dumps(verify, ensure_ascii=False)}")

        journal.set_status("committed")
        journal.discard_backups()
        journal.close()
        self._update(job_id, phase="committed", cancel_requested=0,
                     progress_json={"phase": "committed", "placed": placements,
                                    "total": len(file_items), "backup_bytes": backup_bytes,
                                    "verify": verify})
        self.db.add_event(job_id, "committed", "info",
                          f"提交成功并核验通过：{placements} 个文件落位，备份 {backup_bytes} 字节已清理")

    def _fail_recovery_set_status(self, journal: Journal):
        # fail_recovery 时让回滚在第一个还原动作上失败
        original = journal.set_status

        def wrapped(status):
            if status == "rolling_back":
                raise JournalError("故障注入：恢复过程本身失败（模拟备份不可用）")
            return original(status)
        return wrapped

    def _handle_apply_failure(self, job_id: str, exc: Exception) -> None:
        job = self.get_job(job_id)
        # 注入性故障只生效一次，避免回滚后的正常重试再次被打断
        self._update(job_id, fail_inject_after=None)
        target_root = self.target_root(job["target_id"])
        journal = Journal(self.jobs_dir / job_id, target_root)
        try:
            journal.open()
        except FileNotFoundError:
            self._update(job_id, phase="failed",
                         progress_json={"error": str(exc), "recoverable": False})
            return
        if not journal.path.exists() or not journal.needs_recovery():
            self._update(job_id, phase="failed",
                         progress_json={"error": str(exc), "recoverable": False})
            return
        try:
            if job.get("fail_recovery"):
                journal.set_status = self._fail_recovery_set_status(journal)
            report = journal.rollback()
        except JournalError as rb_exc:
            # 恢复本身抛错：保留备份，标记待人工恢复，不假报回滚
            kept = journal._backup_bytes()  # noqa: SLF001
            journal.close()
            self._mark_manual(job_id, exc, [str(rb_exc)], kept)
            return
        journal.close()
        if report.needs_manual:
            self._mark_manual(job_id, exc, report.errors, report.backup_bytes_kept)
            return
        due_to_cancel = bool(job.get("cancel_requested"))
        phase = "cancelled" if due_to_cancel else "rolled_back"
        self._update(job_id, phase=phase, cancel_requested=0,
                     progress_json={"phase": phase, "rolled_back": True,
                                    "restored": report.restored,
                                    "origin_error": str(exc)})
        self.db.add_event(
            job_id, phase, "warning",
            f"已按日志反向恢复 {len(report.restored)} 项，终态={phase}，原故障: {exc}",
        )

    def _mark_manual(self, job_id, origin_exc, errors, backup_bytes=0) -> None:
        self._update(job_id, phase="needs_manual_recovery",
                     progress_json={"phase": "needs_manual_recovery",
                                    "origin_error": str(origin_exc),
                                    "recovery_errors": errors,
                                    "backup_bytes_kept": backup_bytes})
        self.db.add_event(
            job_id, "needs_manual_recovery", "error",
            f"恢复失败，备份已保留并标记待人工恢复: {errors}",
        )

    def retry_recovery(self, job_id: str, clear_injection: bool = True) -> dict:
        job = self.get_job(job_id)
        if job["phase"] != "needs_manual_recovery":
            raise ManagerError("仅 needs_manual_recovery 作业可重试恢复")
        if clear_injection:
            self._update(job_id, fail_recovery=0)
        target_root = self.target_root(job["target_id"])
        journal = Journal(self.jobs_dir / job_id, target_root)
        journal.open()
        # 重入：把状态从 needs_manual_recovery 拉回再回滚
        journal.status = "rolling_back"
        report = journal.rollback()
        journal.close()
        if report.needs_manual:
            self._mark_manual(job_id, "retry", report.errors, report.backup_bytes_kept)
            return self.get_job(job_id)
        self._update(job_id, phase="rolled_back",
                     progress_json={"phase": "rolled_back", "restored": report.restored})
        self.db.add_event(job_id, "rolled_back", "info", "重试恢复成功，备份仍保留备查")
        return self.get_job(job_id)

    def verify_job(self, job_id: str) -> dict:
        job = self.get_job(job_id)
        if job["phase"] != "committed":
            raise ManagerError("仅已提交作业可做目标核验")
        manifest = json.loads(
            (self.jobs_dir / job_id / "staged_manifest.json").read_text(encoding="utf-8")
        )
        target_root = self.target_root(job["target_id"])
        journal = Journal(self.jobs_dir / job_id, target_root)
        result = journal.verify_target(
            [{"rel_path": m["rel_path"], "size": m["actual_size"], "crc32": m["crc32"]}
             for m in manifest]
        )
        # 同时核验被跳过/未触碰文件仍在（只统计本次清单外目标完整性由 tree 接口查看）
        result["target_tree"] = [n.__dict__ for n in list_target_tree(target_root)]
        return result

    # ---------------- 启动恢复 ----------------
    def recover_on_startup(self) -> list[dict]:
        rows = self.db.query("SELECT * FROM jobs")
        summaries = []
        for row in rows:
            job = row_to_job(row)
            jid = job["id"]
            journal = Journal(self.jobs_dir / jid, self.target_root(job["target_id"]))
            # 待人工恢复是显式终态：重启后原样保持，等用户解除原因后手动重试
            if job["phase"] == "needs_manual_recovery":
                summaries.append({"job_id": jid, "result": "needs_manual_recovery"})
                continue
            # 仅当确实存在写前日志时才恢复；applying 但无日志说明进程死在拿锁之前
            if journal.path.exists() and (
                job["phase"] in ("applying", "verifying") or journal.needs_recovery()
            ):
                self.db.add_event(jid, "startup", "warning",
                                  "进程重启：检测到未完成提交，启动恢复")
                try:
                    journal.open()
                    report = journal.rollback()
                    journal.close()
                except Exception as exc:  # noqa: BLE001
                    self._mark_manual(jid, "process restart", [str(exc)])
                    summaries.append({"job_id": jid, "result": "needs_manual_recovery"})
                    continue
                if report.needs_manual:
                    self._mark_manual(jid, "process restart", report.errors,
                                      report.backup_bytes_kept)
                    summaries.append({"job_id": jid, "result": "needs_manual_recovery"})
                else:
                    self._update(jid, phase="rolled_back",
                                 progress_json={"phase": "rolled_back",
                                                "restored": report.restored,
                                                "reason": "process_restart"})
                    self.db.add_event(jid, "rolled_back", "warning",
                                      "进程重启后已按日志恢复到提交前状态")
                    summaries.append({"job_id": jid, "result": "rolled_back"})
            elif job["phase"] == "staging":
                self._update(jid, phase="failed",
                             progress_json={"error": "进程重启中断了暂存，可重新发起暂存"})
                summaries.append({"job_id": jid, "result": "staging_interrupted"})
        return summaries

    # ---------------- 工具 ----------------
    @staticmethod
    def crc_file(path: Path) -> tuple[int, int]:
        crc = 0
        size = 0
        with open(path, "rb") as fh:
            while True:
                buf = fh.read(64 * 1024)
                if not buf:
                    break
                size += len(buf)
                crc = zlib.crc32(buf, crc)
        return crc & 0xFFFFFFFF, size
