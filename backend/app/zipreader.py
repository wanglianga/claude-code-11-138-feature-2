"""严格的单卷 ZIP 读取器。

只支持：单卷、未加密、非 ZIP64、stored(0)/deflate(8) 的常规文件与目录条目。
其余情况（加密、ZIP64、分卷、不支持的压缩方式、链接/特殊节点等）一律明确拒绝。

身份以中央目录中的序号（seq）为准，文件名可能重复，不能作为唯一身份。
"""
from __future__ import annotations

import os
import stat
import zlib
from dataclasses import dataclass

EOCD_SIG = b"PK\x05\x06"
ZIP64_LOCATOR_SIG = b"PK\x06\x07"
CENTRAL_SIG = b"PK\x01\x02"
LOCAL_SIG = b"PK\x03\x04"
UINT32_MAX = 0xFFFFFFFF

SUPPORTED_METHODS = {0: "stored", 8: "deflate"}
_FLAG_ENCRYPTED = 1 << 0
_FLAG_UTF8 = 1 << 11


class ZipRejectedError(ValueError):
    """归档格式不在本工作台支持范围内。"""


@dataclass
class ZipEntry:
    seq: int                     # 中央目录序号，从 1 开始，条目的唯一身份
    raw_name: bytes              # 中央目录中的原始名字节
    name: str                    # 按 UTF-8 标志或 cp437 解码的名称
    is_dir: bool
    method: int                  # 0=stored, 8=deflate
    method_name: str
    crc32: int
    compressed_size: int         # 声明值
    uncompressed_size: int       # 声明值
    flags: int
    local_header_offset: int
    data_offset: int             # 本地头之后的数据起点
    mode: int | None             # Unix 模式位（若有）
    comment: str

    @property
    def encrypted(self) -> bool:
        return bool(self.flags & _FLAG_ENCRYPTED)


@dataclass
class ZipArchive:
    path: str
    entries: list[ZipEntry]
    file_count: int
    dir_count: int
    total_declared_uncompressed: int


def _u16(buf: bytes, off: int) -> int:
    return int.from_bytes(buf[off:off + 2], "little")


def _u32(buf: bytes, off: int) -> int:
    return int.from_bytes(buf[off:off + 4], "little")


def _find_eocd(data: bytes) -> int:
    """在文件尾部搜索 EOCD（含注释的情况），同时拦截 ZIP64 定位器。"""
    if len(data) < 22:
        raise ZipRejectedError("文件过小，不是有效 ZIP")
    start = max(0, len(data) - (65535 + 22))
    idx = data.rfind(EOCD_SIG, start)
    if idx < 0:
        raise ZipRejectedError("未找到 ZIP 中央目录结束记录(EOCD)")
    # ZIP64 定位器若存在则位于 EOCD 之前
    loc = data.rfind(ZIP64_LOCATOR_SIG, start, idx)
    if loc >= 0:
        raise ZipRejectedError("检测到 ZIP64 定位器，ZIP64 归档不受支持")
    return idx


def _decode_name(raw: bytes, flags: int) -> str:
    if flags & _FLAG_UTF8:
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ZipRejectedError(f"标记为 UTF-8 的条目名解码失败: {exc}") from exc
    return raw.decode("cp437")


def read_archive(path: str) -> ZipArchive:
    """完整读取并校验中央目录，返回严格的归档视图。"""
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError as exc:
        raise ZipRejectedError(f"无法读取归档: {exc}") from exc

    eocd = _find_eocd(data)
    comment_len = _u16(data, eocd + 20)
    if eocd + 22 + comment_len != len(data):
        raise ZipRejectedError("EOCD 之后存在非注释尾随数据，归档已损坏或为非常规格式")

    disk_no = _u16(data, eocd + 4)
    disk_with_cd = _u16(data, eocd + 6)
    entries_on_disk = _u16(data, eocd + 8)
    total_entries = _u16(data, eocd + 10)
    cd_size = _u32(data, eocd + 12)
    cd_offset = _u32(data, eocd + 16)

    if disk_no != 0 or disk_with_cd != 0:
        raise ZipRejectedError("分卷/多磁盘 ZIP 不受支持")
    if entries_on_disk != total_entries:
        raise ZipRejectedError("中央目录条目数跨磁盘，疑似分卷 ZIP")
    if total_entries == 0:
        raise ZipRejectedError("空归档没有可浏览的条目")
    if cd_offset == UINT32_MAX or cd_size == UINT32_MAX:
        raise ZipRejectedError("EOCD 出现 ZIP64 占位值，ZIP64 归档不受支持")
    if cd_offset + cd_size > eocd:
        raise ZipRejectedError("中央目录范围越界，归档已损坏")

    entries: list[ZipEntry] = []
    pos = cd_offset
    end = cd_offset + cd_size
    for seq in range(1, total_entries + 1):
        if pos + 46 > end:
            raise ZipRejectedError("中央目录被截断")
        if data[pos:pos + 4] != CENTRAL_SIG:
            raise ZipRejectedError(f"第 {seq} 个中央目录头签名错误")

        made_by = _u16(data, pos + 4)
        flags = _u16(data, pos + 8)
        method = _u16(data, pos + 10)
        crc = _u32(data, pos + 16)
        comp_size = _u32(data, pos + 20)
        uncomp_size = _u32(data, pos + 24)
        name_len = _u16(data, pos + 28)
        extra_len = _u16(data, pos + 30)
        comment_len_e = _u16(data, pos + 32)
        disk_start = _u16(data, pos + 34)
        ext_attr = _u32(data, pos + 38)
        local_off = _u32(data, pos + 42)

        if comp_size == UINT32_MAX or uncomp_size == UINT32_MAX or local_off == UINT32_MAX:
            raise ZipRejectedError("条目使用 ZIP64 占位字段，ZIP64 归档不受支持")
        if disk_start != 0:
            raise ZipRejectedError("条目起始磁盘非 0，分卷 ZIP 不受支持")
        if method not in SUPPORTED_METHODS:
            raise ZipRejectedError(
                f"第 {seq} 个条目压缩方式 {method} 不受支持（仅 stored/deflate）"
            )
        if flags & _FLAG_ENCRYPTED or method == 99:
            raise ZipRejectedError(f"第 {seq} 个条目已加密，加密 ZIP 不受支持")

        name_start = pos + 46
        raw_name = data[name_start:name_start + name_len]
        if len(raw_name) != name_len:
            raise ZipRejectedError("条目名被截断")
        extra = data[name_start + name_len:name_start + name_len + extra_len]
        comment_raw = data[name_start + name_len + extra_len:
                           name_start + name_len + extra_len + comment_len_e]
        # 额外字段里若带 ZIP64 扩展(0x0001) 也是 ZIP64 信号
        ep = 0
        while ep + 4 <= len(extra):
            tag = _u16(extra, ep)
            size = _u16(extra, ep + 2)
            if tag == 0x0001:
                raise ZipRejectedError("条目带 ZIP64 扩展字段，ZIP64 归档不受支持")
            ep += 4 + size
        name = _decode_name(raw_name, flags)
        is_dir = name.endswith("/")

        host_system = made_by >> 8
        mode = ext_attr >> 16 if host_system == 3 else None
        if mode is not None:
            kind = stat.S_IFMT(mode)
            if is_dir:
                if kind not in (stat.S_IFDIR, 0):
                    raise ZipRejectedError(f"条目 {name!r} 不是常规目录，特殊节点不受支持")
            elif kind not in (stat.S_IFREG, 0):
                raise ZipRejectedError(
                    f"条目 {name!r} 是链接或特殊节点(mode=0o{mode:o})，本工作台不跟随、不支持"
                )

        # 校验本地文件头并取得真实数据起点
        if local_off + 30 > len(data) or data[local_off:local_off + 4] != LOCAL_SIG:
            raise ZipRejectedError(f"条目 {name!r} 的本地文件头缺失或损坏")
        local_method = _u16(data, local_off + 8)
        local_name_len = _u16(data, local_off + 26)
        local_extra_len = _u16(data, local_off + 28)
        if local_method != method:
            raise ZipRejectedError(f"条目 {name!r} 本地头压缩方式与中央目录不一致")
        local_name = data[local_off + 30:local_off + 30 + local_name_len]
        if local_name != raw_name:
            raise ZipRejectedError(f"条目 {name!r} 本地头名称与中央目录不一致")
        data_offset = local_off + 30 + local_name_len + local_extra_len
        if data_offset + comp_size > cd_offset:
            raise ZipRejectedError(f"条目 {name!r} 压缩数据越界，归档已损坏")

        try:
            comment = comment_raw.decode("utf-8") if (flags & _FLAG_UTF8) else comment_raw.decode("cp437")
        except UnicodeDecodeError:
            comment = comment_raw.decode("utf-8", errors="replace")

        entries.append(ZipEntry(
            seq=seq, raw_name=raw_name, name=name, is_dir=is_dir,
            method=method, method_name=SUPPORTED_METHODS[method],
            crc32=crc, compressed_size=comp_size, uncompressed_size=uncomp_size,
            flags=flags, local_header_offset=local_off, data_offset=data_offset,
            mode=mode, comment=comment,
        ))
        pos = name_start + name_len + extra_len + comment_len_e

    if pos != end:
        raise ZipRejectedError("中央目录实际长度与 EOCD 声明不符")

    file_count = sum(1 for e in entries if not e.is_dir)
    return ZipArchive(
        path=path,
        entries=entries,
        file_count=file_count,
        dir_count=len(entries) - file_count,
        total_declared_uncompressed=sum(e.uncompressed_size for e in entries if not e.is_dir),
    )


def extract_entry_bytes(data: bytes, entry: ZipEntry) -> bytes:
    """解压单个条目并校验 CRC 与实际输出量，返回原始文件字节。"""
    payload = data[entry.data_offset:entry.data_offset + entry.compressed_size]
    if len(payload) != entry.compressed_size:
        raise ZipRejectedError(f"条目 #{entry.seq} 压缩数据不足")
    if entry.method == 0:
        out = payload
    else:
        try:
            out = zlib.decompress(payload, -15)
        except zlib.error as exc:
            raise ZipRejectedError(f"条目 #{entry.seq} deflate 解压失败: {exc}") from exc
    if len(out) != entry.uncompressed_size:
        raise ZipRejectedError(
            f"条目 #{entry.seq} 实际展开 {len(out)} 字节与声明 {entry.uncompressed_size} 不符"
        )
    actual_crc = zlib.crc32(out) & 0xFFFFFFFF
    if actual_crc != entry.crc32:
        raise ZipRejectedError(
            f"条目 #{entry.seq} CRC 校验失败: 期望 {entry.crc32:08x} 实际 {actual_crc:08x}"
        )
    return out
