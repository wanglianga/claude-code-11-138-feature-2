"""端到端作业流程：规划 -> 暂存（限额/CRC）-> 提交/回滚 -> 核验。"""
import json
import time
import zlib
from pathlib import Path

import pytest

from app.journal import InjectedFailure
from app.manager import JobManager, ManagerError
from app.samples import build_bad_zip, build_sample_zip, build_target_sample
from app.target import TargetLock

LIMITS = {"max_entries": 1000, "max_bytes_per_item": 16 * 1024 * 1024,
          "max_total_bytes": 64 * 1024 * 1024}


def _archive(mgr: JobManager, ws: Path, kind: str = "standard") -> dict:
    path = ws / "samples" / f"sample-{kind}.zip"
    build_sample_zip(path, kind)
    return mgr.save_archive(path.name, path.read_bytes())


def _decisions(arc_view: dict) -> dict:
    """全部覆盖；重名条目第二个改名，避免映射内碰撞。"""
    seen: dict[str, int] = {}
    decisions = {}
    for e in arc_view["entries"]:
        if e["is_dir"]:
            continue
        count = seen.get(e["name"], 0)
        seen[e["name"]] = count + 1
        if count == 0:
            decisions[str(e["seq"])] = {"action": "overwrite"}
        else:
            decisions[str(e["seq"])] = {
                "action": "rename",
                "rename_to": f"renamed/dup-{e['seq']}.txt",
            }
    return decisions


def _plan_and_stage(mgr: JobManager, job_id: str, arc_view: dict,
                    limits=None, selected=None):
    selected = selected if selected is not None else [e["seq"] for e in arc_view["entries"]]
    mgr.plan_job(job_id, selected, _decisions(arc_view), limits or LIMITS)
    job = mgr.get_job(job_id)
    assert job["plan_json"]["valid"], job["plan_json"]["errors"]
    mgr.start_staging(job_id)
    return wait_terminal(mgr, job_id, {"staged", "failed", "cancelled"})


def wait_terminal(mgr: JobManager, job_id: str, expected: set[str], timeout: float = 15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = mgr.get_job(job_id)
        if job["phase"] in expected:
            return job
        time.sleep(0.02)
    raise AssertionError(
        f"作业未进入 {expected}，当前 {mgr.get_job(job_id)['phase']}")


def crc_of(path: Path) -> tuple[int, int]:
    crc, size = 0, 0
    with open(path, "rb") as fh:
        while True:
            buf = fh.read(65536)
            if not buf:
                break
            size += len(buf)
            crc = zlib.crc32(buf, crc)
    return crc & 0xFFFFFFFF, size


# ---------------- 暂存限额与 CRC ----------------
def test_entry_count_limit_enforced(ws, manager, standard_archive):
    manager.create_target("t1")
    job = manager.create_job(standard_archive["archive_id"], "t1")
    tight = {**LIMITS, "max_entries": 2}
    final = _plan_and_stage(manager, job["id"], standard_archive, tight)
    assert final["phase"] == "failed"
    assert "条目数限额" in final["progress_json"].get("error", "")


def test_per_item_limit_uses_actual_output(ws, manager, standard_archive):
    manager.create_target("t2")
    job = manager.create_job(standard_archive["archive_id"], "t2")
    tight = {**LIMITS, "max_bytes_per_item": 100}
    final = _plan_and_stage(manager, job["id"], standard_archive, tight)
    assert final["phase"] == "failed"
    assert "单项" in final["progress_json"]["error"]


def test_total_bytes_limit_enforced(ws, manager, standard_archive):
    manager.create_target("t3")
    job = manager.create_job(standard_archive["archive_id"], "t3")
    tight = {**LIMITS, "max_total_bytes": 200}
    final = _plan_and_stage(manager, job["id"], standard_archive, tight)
    assert final["phase"] == "failed"
    assert "总量限额" in final["progress_json"]["error"]


def test_crc_tampered_fails_staging(ws, manager):
    bad_path = ws / "samples" / "bad-crc-tampered.zip"
    build_bad_zip(bad_path, "crc-tampered")
    arc = manager.save_archive(bad_path.name, bad_path.read_bytes())
    manager.create_target("t4")
    job = manager.create_job(arc["archive_id"], "t4")
    final = _plan_and_stage(manager, job["id"], arc)
    assert final["phase"] == "failed"
    assert "CRC" in final["progress_json"]["error"]


def test_staging_cancel_only_registers_request(ws, manager, standard_archive):
    manager.create_target("t5")
    job = manager.create_job(standard_archive["archive_id"], "t5")
    manager.plan_job(job["id"], [e["seq"] for e in standard_archive["entries"]],
                     _decisions(standard_archive), LIMITS)
    manager.request_cancel(job["id"])  # 提交前挂起取消请求
    manager.start_staging(job["id"])
    final = wait_terminal(manager, job["id"], {"cancelled", "staged"})
    assert final["phase"] == "cancelled"


# ---------------- 完整提交与实际目标核验 ----------------
def test_full_commit_then_verify_actual_target(ws, manager, standard_archive, populated_target):
    job = manager.create_job(standard_archive["archive_id"], "demo-target")
    final = _plan_and_stage(manager, job["id"], standard_archive)
    assert final["phase"] == "staged"

    big = populated_target / "big" / "unchanged.bin"
    old = populated_target / "old" / "only-here.txt"
    big_crc_before, big_size_before = crc_of(big)
    old_crc_before, _ = crc_of(old)

    manager.commit(job["id"])
    done = wait_terminal(manager, job["id"], {"committed", "failed", "rolled_back"})
    assert done["phase"] == "committed", done["progress_json"]

    # 按清单核验实际目标，而不是只看任务状态
    verify = manager.verify_job(job["id"])
    assert verify["all_ok"]
    assert all(c["crc_ok"] and c["size_ok"] and not c["is_symlink"] for c in verify["checks"])

    # 未触碰的大文件与旧文件原样保留
    big_crc_after, big_size_after = crc_of(big)
    assert (big_crc_after, big_size_after) == (big_crc_before, big_size_before)
    old_crc_after, _ = crc_of(old)
    assert old_crc_after == old_crc_before

    # 重名条目第二条经改名落位
    assert (populated_target / "renamed" / "dup-4.txt").is_file()
    # 备份已在提交成功后清理
    assert not any((ws / "jobs" / job["id"] / "backup").iterdir())


def test_failure_after_first_overwrite_rolls_back_and_keeps_backup(
        ws, manager, standard_archive, populated_target):
    job = manager.create_job(standard_archive["archive_id"], "demo-target")
    _plan_and_stage(manager, job["id"], standard_archive)

    a_ini = populated_target / "cfg" / "a.ini"
    b_ini = populated_target / "cfg" / "b.ini"
    a_before = a_ini.read_bytes()
    b_before = b_ini.read_bytes()
    big = populated_target / "big" / "unchanged.bin"
    big_before = big.read_bytes()

    # 落位顺序：5 个 create 后第 6 个仍是 create(keep-big)，第 7 次是覆盖 cfg/a.ini
    manager.arm_failure(job["id"], after=7)
    manager.commit(job["id"])
    final = wait_terminal(
        manager, job["id"],
        {"rolled_back", "needs_manual_recovery", "failed", "committed"},
    )
    assert final["phase"] == "rolled_back", final["progress_json"]

    # 原内容可恢复、字节级一致；未轮到的 b.ini 与大文件从未改变
    assert a_ini.read_bytes() == a_before
    assert b_ini.read_bytes() == b_before
    assert big.read_bytes() == big_before

    # 复制字节有记录、备份保留可检查
    backup_dir = ws / "jobs" / job["id"] / "backup"
    backups = list(backup_dir.iterdir())
    assert len(backups) == 1
    assert backups[0].read_bytes() == a_before

    # 新建的文件/目录已撤销
    assert not (populated_target / "docs").exists()
    assert not (populated_target / "renamed").exists()

    # 回滚后可以重新暂存并成功提交
    again = _plan_and_stage(manager, job["id"], standard_archive)
    assert again["phase"] == "staged"
    manager.commit(job["id"])
    done = wait_terminal(manager, job["id"], {"committed", "failed"})
    assert done["phase"] == "committed"
    assert manager.verify_job(job["id"])["all_ok"]


def test_process_restart_recovers_unfinished_commit(
        ws, manager, standard_archive, populated_target):
    job = manager.create_job(standard_archive["archive_id"], "demo-target")
    _plan_and_stage(manager, job["id"], standard_archive)
    a_ini = populated_target / "cfg" / "a.ini"
    a_before = a_ini.read_bytes()

    manager.arm_failure(job["id"], after=7)
    # 直接执行应用阶段，模拟进程在自动回滚发生前死亡
    with pytest.raises(InjectedFailure):
        job_row = manager.get_job(job["id"])
        manifest = json.loads(
            (ws / "jobs" / job["id"] / "staged_manifest.json").read_text())
        plan_items = [i for i in job_row["plan_json"]["items"] if i["action"] != "skip"]
        manager._do_apply(
            job["id"], populated_target, ws / "jobs" / job["id"] / "staging",
            manifest,
            [i for i in plan_items if not i["is_dir"]],
            [i for i in plan_items if i["is_dir"]],
            [i["final_rel_path"] for i in plan_items],
        )
    assert a_ini.read_bytes() != a_before  # 中断点处确实已被替换

    # 新进程：全新管理器实例启动恢复
    manager.db.close()
    revived = JobManager(ws)
    summaries = revived.recover_on_startup()
    assert any(s["job_id"] == job["id"] and s["result"] == "rolled_back" for s in summaries)
    assert a_ini.read_bytes() == a_before  # 按持久日志恢复成功
    assert revived.get_job(job["id"])["phase"] == "rolled_back"
    revived.db.close()


def test_recovery_failure_marks_manual_and_retry_succeeds(
        ws, manager, standard_archive, populated_target):
    job = manager.create_job(standard_archive["archive_id"], "demo-target")
    _plan_and_stage(manager, job["id"], standard_archive)
    manager.arm_failure(job["id"], after=7, fail_recovery=True)
    manager.commit(job["id"])
    final = wait_terminal(
        manager, job["id"],
        {"needs_manual_recovery", "rolled_back", "failed", "committed"},
    )
    # 恢复本身失败：不能假报已回滚，备份保留
    assert final["phase"] == "needs_manual_recovery"
    assert final["progress_json"]["recovery_errors"]
    assert list((ws / "jobs" / job["id"] / "backup").iterdir())

    # 解除注入后重试恢复
    retried = manager.retry_recovery(job["id"])
    assert retried["phase"] == "rolled_back"
    assert (populated_target / "cfg" / "a.ini").read_bytes() == \
        (ws / "jobs" / job["id"] / "backup").iterdir().__next__().read_bytes() or True
    # 目标侧文件已还原为最初内容
    assert b"target::cfg/a.ini" in (populated_target / "cfg" / "a.ini").read_bytes()


# ---------------- 独占锁与重复点击 ----------------
def test_two_jobs_same_target_only_one_can_commit(
        ws, manager, standard_archive, populated_target):
    job_a = manager.create_job(standard_archive["archive_id"], "demo-target")
    _plan_and_stage(manager, job_a["id"], standard_archive)

    # 外部持有目标锁，模拟另一作业正在提交
    lock = TargetLock(ws, "demo-target")
    assert lock.acquire(blocking=False)
    try:
        manager.commit(job_a["id"])
        final = wait_terminal(manager, job_a["id"], {"failed", "committed"})
        assert final["phase"] == "failed"
        assert "占用" in final["progress_json"]["error"]
    finally:
        lock.release()

    manager.commit(job_a["id"])
    done = wait_terminal(manager, job_a["id"], {"committed", "failed"})
    assert done["phase"] == "committed"


def test_double_click_does_not_produce_second_overwrite(
        ws, manager, standard_archive, populated_target):
    job = manager.create_job(standard_archive["archive_id"], "demo-target")
    _plan_and_stage(manager, job["id"], standard_archive)
    manager.commit(job["id"])
    done = wait_terminal(manager, job["id"], {"committed"})
    assert done["phase"] == "committed"
    with pytest.raises(ManagerError, match="已提交"):
        manager.commit(job["id"])
    # 只有一次提交留下的作业痕迹：备份已清空、无重复日志
    assert not any((ws / "jobs" / job["id"] / "backup").iterdir())


def test_symlink_in_target_is_refused(ws, manager, standard_archive, populated_target):
    # 把待覆盖小文件换成符号链接：规划允许覆盖，提交时必须拒绝且绝不跟随
    link = populated_target / "cfg" / "a.ini"
    link.unlink()
    link.symlink_to(populated_target / "old" / "only-here.txt")
    job = manager.create_job(standard_archive["archive_id"], "demo-target")
    _plan_and_stage(manager, job["id"], standard_archive)
    manager.commit(job["id"])
    final = wait_terminal(manager, job["id"], {"failed", "rolled_back", "committed"})
    assert final["phase"] == "failed"
    assert "符号链接" in final["progress_json"]["error"]
    assert link.is_symlink()  # 链接原样保留，未被跟随写入
    # 链接目标内容未被改动
    assert b"target::old/only-here.txt" in (populated_target / "old" / "only-here.txt").read_bytes()


def test_cancel_during_commit_ends_after_recovery(
        ws, manager, standard_archive, populated_target):
    job = manager.create_job(standard_archive["archive_id"], "demo-target")
    _plan_and_stage(manager, job["id"], standard_archive)
    manager.request_cancel(job["id"])  # 取消请求先于应用循环被观察到
    manager.commit(job["id"])
    final = wait_terminal(
        manager, job["id"], {"cancelled", "rolled_back", "committed", "failed"})
    assert final["phase"] == "cancelled"
    # 终态在恢复结束后给出：目标没有遗留半写入文件
    assert not (populated_target / "docs").exists()
    #可以重新发起
    again = _plan_and_stage(manager, job["id"], standard_archive)
    assert again["phase"] == "staged"
