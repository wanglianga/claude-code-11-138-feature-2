"""暂存解压：先逐条落到作业独占暂存目录，再核 CRC 与实际输出量。

限额（条目数、单项展开字节、总展开字节）全部按*实际*输出计数，
不能只信中央目录里的声明大小——压缩炸弹与篡改声明都会在这里被拦住。
"""
from __future__ import annotations

import os
import zlib
from dataclasses import dataclass
from pathlib import Path

from .paths import resolve_managed
from .planner import PlannedItem
from .zipreader import ZipArchive, ZipEntry

CHUNK = 64 * 1024


class StagingError(RuntimeError):
    pass


class LimitExceeded(StagingError):
    pass


@dataclass
class StagedFile:
    seq: int
    rel_path: str
    actual_size: int
    crc32: int
    method: str
    declared_size: int


@dataclass
class StageReport:
    files: list[StagedFile]
    total_files: int
    total_bytes: int
    cancelled: bool
    limit_errors: list[str]


def _stream_one(
    archive_path: str,
    entry: ZipEntry,
    dest: Path,
    max_item_bytes: int,
) -> tuple[int, int]:
    """流式写出单个条目，返回 (实际字节数, CRC32)，超限即中止并清理。"""
    crc = 0
    written = 0
    tmp = dest.with_name(dest.name + ".part")
    try:
        with open(archive_path, "rb") as src, open(tmp, "wb") as out:
            src.seek(entry.data_offset)
            remaining = entry.compressed_size
            if entry.method == 0:
                # stored：直接分块落盘
                while remaining > 0:
                    buf = src.read(min(CHUNK, remaining))
                    if not buf:
                        raise StagingError(f"#{entry.seq} 压缩数据提前结束")
                    remaining -= len(buf)
                    out.write(buf)
                    written += len(buf)
                    crc = zlib.crc32(buf, crc)
                    if written > max_item_bytes:
                        raise LimitExceeded(
                            f"#{entry.seq} 单项展开超过限额 {max_item_bytes} 字节"
                        )
            else:
                # deflate：边解压边计数，声明大小不能被信任
                dec = zlib.decompressobj(-15)
                while remaining > 0:
                    raw = src.read(min(CHUNK, remaining))
                    if not raw:
                        raise StagingError(f"#{entry.seq} 压缩数据提前结束")
                    remaining -= len(raw)
                    data = dec.decompress(raw)
                    while data:
                        out.write(data)
                        written += len(data)
                        crc = zlib.crc32(data, crc)
                        if written > max_item_bytes:
                            raise LimitExceeded(
                                f"#{entry.seq} 单项展开超过限额 {max_item_bytes} 字节"
                            )
                        data = dec.decompress(b"")
                tail = dec.flush()
                if tail:
                    out.write(tail)
                    written += len(tail)
                    crc = zlib.crc32(tail, crc)
                if not dec.eof:
                    raise StagingError(f"#{entry.seq} deflate 流未正常结束")
            out.flush()
            os.fsync(out.fileno())
        os.rename(tmp, dest)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return written, crc & 0xFFFFFFFF


def stage_plan(
    archive: ZipArchive,
    items: list[PlannedItem],
    staging_root: Path,
    limits: dict,
    cancel_check=None,
) -> StageReport:
    """把规划中未跳过的文件解压到暂存目录并逐条核验。

    limits: {"max_entries": int, "max_bytes_per_item": int, "max_total_bytes": int}
    """
    max_entries = int(limits["max_entries"])
    max_item = int(limits["max_bytes_per_item"])
    max_total = int(limits["max_total_bytes"])

    active = [p for p in items if p.action != "skip" and not p.is_dir]
    if len(active) > max_entries:
        raise LimitExceeded(
            f"待解压文件 {len(active)} 个超过条目数限额 {max_entries}"
        )

    staging_root.mkdir(parents=True, exist_ok=True)
    staged: list[StagedFile] = []
    errors: list[str] = []
    total = 0
    cancelled = False
    entry_by_seq = {e.seq: e for e in archive.entries}

    for item in active:
        if cancel_check is not None and cancel_check():
            cancelled = True
            break
        entry = entry_by_seq[item.seq]
        # 声明大小也要先过单项/总量限额的初筛，但最终以实际输出为准
        if entry.uncompressed_size > max_item:
            errors.append(
                f"#{item.seq} 声明大小 {entry.uncompressed_size} 已超单项限额 {max_item}"
            )
            break
        if total + entry.uncompressed_size > max_total:
            errors.append(
                f"#{item.seq} 声明累计展开将超总量限额 {max_total}"
            )
            break

        dest = resolve_managed(staging_root, item.final_rel_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            actual_size, actual_crc = _stream_one(archive.path, entry, dest, max_item)
        except LimitExceeded as exc:
            errors.append(str(exc))
            break
        except StagingError as exc:
            errors.append(str(exc))
            break

        if actual_size != entry.uncompressed_size:
            errors.append(
                f"#{item.seq} 实际输出 {actual_size} 与声明 {entry.uncompressed_size} 不符"
            )
            break
        if actual_crc != entry.crc32:
            errors.append(
                f"#{item.seq} CRC 核验失败: 期望 {entry.crc32:08x} 实际 {actual_crc:08x}"
            )
            break
        total += actual_size
        if total > max_total:
            errors.append(f"#{item.seq} 实际累计展开 {total} 超总量限额 {max_total}")
            break
        staged.append(StagedFile(
            seq=item.seq, rel_path=item.final_rel_path, actual_size=actual_size,
            crc32=actual_crc, method=entry.method_name,
            declared_size=entry.uncompressed_size,
        ))

    if errors:
        raise StagingError("; ".join(errors))
    return StageReport(
        files=staged, total_files=len(staged), total_bytes=total,
        cancelled=cancelled, limit_errors=errors,
    )
