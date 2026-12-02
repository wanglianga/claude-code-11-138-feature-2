"""提交前的选择展开与映射规划。

- 选择目录时递归纳入其全部成员。
- 每个文件确定 skip / overwrite / rename 及最终相对路径。
- 碰撞口径：NFC + casefold；文件与其后代路径同时存在也算冲突。
- 条目身份是中央目录序号 seq，重名条目互不覆盖。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .paths import UnsafePathError, portable_key, validate_rel_path
from .zipreader import ZipArchive, ZipEntry


@dataclass
class PlannedItem:
    seq: int
    source_name: str
    is_dir: bool
    action: str                      # "skip" | "overwrite" | "rename"
    final_rel_path: str              # 归档内目录也以 / 结尾保留目录语义
    crc32: int
    declared_size: int
    conflicts: list[str] = field(default_factory=list)
    existing_type: str | None = None   # "file" | "dir" | "symlink" | "other" | None
    collision_seqs: list[int] = field(default_factory=list)


@dataclass
class PlanResult:
    items: list[PlannedItem]
    valid: bool
    errors: list[str]
    total_files: int
    total_bytes: int
    collision_count: int
    existing_conflict_count: int


def _is_descendant(desc: str, ancestor: str) -> bool:
    """desc 是否为 ancestor 的严格后代（POSIX 相对路径，不带末尾 /）。"""
    return desc.startswith(ancestor.rstrip("/") + "/")


def expand_selection(archive: ZipArchive, selected_seqs: list[int]) -> list[ZipEntry]:
    """选中目录则递归纳入后代；返回按 seq 排序的去重条目列表。"""
    chosen: dict[int, ZipEntry] = {}
    selected = set(selected_seqs)
    dirs = [e for e in archive.entries if e.seq in selected and e.is_dir]
    for entry in archive.entries:
        if entry.seq in selected:
            chosen[entry.seq] = entry
            continue
        for d in dirs:
            base = d.name  # 以 / 结尾
            if entry.name.startswith(base):
                chosen[entry.seq] = entry
                break
    return [chosen[k] for k in sorted(chosen)]


def build_plan(
    archive: ZipArchive,
    selected_seqs: list[int],
    decisions: dict[int, dict],
    existing_rel_paths: set[str],
) -> PlanResult:
    """构造完整映射并做整份校验。

    decisions: {seq: {"action": "skip|overwrite|rename", "rename_to": "新相对路径或新名"}}
    existing_rel_paths: 目标树中已存在的相对 POSIX 路径集合（文件与目录）。
    目标侧符号链接信息由调用方通过 existing_rel_paths 标记（以 "link:" 前缀或集合外判断），
    这里只做路径层面的规划，文件系统属性检查在提交阶段强制执行。
    """
    errors: list[str] = []
    entries = expand_selection(archive, selected_seqs)
    if not entries:
        errors.append("未选择任何条目")
        return PlanResult([], False, errors, 0, 0, 0, 0)

    # 现有路径的碰撞键 -> 原路径
    existing_keys: dict[str, str] = {}
    for rel in existing_rel_paths:
        existing_keys.setdefault(portable_key(rel.rstrip("/")), rel)

    planned: list[PlannedItem] = []
    # 本次映射内部的碰撞键：键 -> 占用它的条目
    used_keys: dict[str, int] = {}
    collision_count = 0
    existing_conflict_count = 0

    for entry in entries:
        decision = decisions.get(str(entry.seq)) or decisions.get(entry.seq) or {}
        # 目录默认确保存在（合并写入）；文件默认跳过，需用户显式选择动作
        action = decision.get("action", "overwrite" if entry.is_dir else "skip")
        if action not in ("skip", "overwrite", "rename"):
            errors.append(f"#{entry.seq} 动作非法: {action}")
            action = "skip"

        item = PlannedItem(
            seq=entry.seq, source_name=entry.name, is_dir=entry.is_dir,
            action=action, final_rel_path=entry.name.rstrip("/"),
            crc32=entry.crc32, declared_size=entry.uncompressed_size,
        )

        if action == "rename":
            target = decision.get("rename_to", "")
            if entry.is_dir:
                errors.append(f"#{entry.seq} 目录条目不支持改名动作，请使用跳过")
                item.action = "skip"
            else:
                try:
                    candidate = validate_rel_path(target)
                except UnsafePathError as exc:
                    errors.append(f"#{entry.seq} 改名被拒绝: {exc}")
                    item.action = "skip"
                    candidate = None
                if candidate is not None:
                    item.final_rel_path = candidate
        else:
            # 原始名称同样必须通过安全校验（坏样本要在规划阶段就被挡住）
            try:
                base = validate_rel_path(entry.name.rstrip("/"))
            except UnsafePathError as exc:
                errors.append(f"#{entry.seq} 原始路径不安全: {exc}")
                item.action = "skip"
                base = entry.name.rstrip("/")
            item.final_rel_path = base

        if item.action == "skip":
            planned.append(item)
            continue

        key = portable_key(item.final_rel_path)

        # 1) 映射内同名/大小写碰撞
        if key in used_keys:
            other = used_keys[key]
            item.conflicts.append(f"与本次选择的条目 #{other} 发生可移植路径碰撞")
            item.collision_seqs.append(other)
            collision_count += 1
            errors.append(
                f"#{entry.seq} 与 #{other} 最终路径碰撞: {item.final_rel_path}"
            )
        else:
            used_keys[key] = entry.seq

        # 2) 文件与其后代同时存在（映射内部）：a 与 a/b 不能同时是文件语义
        for prior in planned:
            if prior.action == "skip" or prior.is_dir:
                continue
            if _is_descendant(item.final_rel_path, prior.final_rel_path):
                item.conflicts.append(f"条目 #{prior.seq} 的路径是其后代的父文件")
                errors.append(
                    f"#{entry.seq} 的路径位于文件 #{prior.seq} 之下，文件与后代不能同时存在"
                )
            if not item.is_dir and _is_descendant(prior.final_rel_path, item.final_rel_path):
                item.conflicts.append(f"其路径是条目 #{prior.seq} 的父文件")
                errors.append(
                    f"#{entry.seq} 作为文件会压在条目 #{prior.seq} 的父路径上"
                )

        # 3) 与目标现有路径的关系
        existing_match = existing_keys.get(key)
        if existing_match is not None:
            item.existing_type = "present"  # 具体类型由提交阶段用 lstat 确认
            existing_conflict_count += 1
            if action == "overwrite":
                if entry.is_dir:
                    # 覆盖目录仅在同名目录存在时合法，文件/链接冲突交给提交阶段拒绝
                    item.conflicts.append("目标已存在同名目录（合并写入）")
                else:
                    item.conflicts.append(f"目标已存在 {existing_match}，将覆盖")
            else:
                errors.append(
                    f"#{entry.seq} 目标路径已存在但动作为 {action}: {existing_match}"
                )
        else:
            # 父路径是否已是现有文件（文件-后代冲突的目标侧版本）
            parts = item.final_rel_path.split("/")
            for i in range(1, len(parts)):
                ancestor_key = portable_key("/".join(parts[:i]))
                if ancestor_key in existing_keys:
                    item.conflicts.append("目标中父路径已被文件占用")
                    errors.append(
                        f"#{entry.seq} 的父路径 {existing_keys[ancestor_key]} 在目标中是现有文件"
                    )
                    break

        planned.append(item)

    active = [p for p in planned if p.action != "skip"]
    total_files = sum(1 for p in active if not p.is_dir)
    total_bytes = sum(p.declared_size for p in active if not p.is_dir)
    return PlanResult(
        items=planned, valid=not errors, errors=errors,
        total_files=total_files, total_bytes=total_bytes,
        collision_count=collision_count, existing_conflict_count=existing_conflict_count,
    )
