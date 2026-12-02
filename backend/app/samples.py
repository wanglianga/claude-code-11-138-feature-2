"""样本生成：可复现地生成测试 ZIP 与隔离目标样本。

所有素材都生成在应用受管工作区内，不触碰应用外路径。
"""
from __future__ import annotations

import io
import struct
import zipfile
from pathlib import Path

from .paths import validate_rel_path

BIG_SIZE = 2 * 1024 * 1024  # 目标里“未改的大文件” 2 MiB
SMALL_SIZE = 256


def _add(zf: zipfile.ZipFile, name: str, data: bytes, method: int) -> None:
    info = zipfile.ZipInfo(name)
    info.compress_type = method
    zf.writestr(info, data)


def _content(seed: str, size: int) -> bytes:
    # 确定性内容，便于核对恢复后的字节一致性
    base = seed.encode("utf-8")
    reps = size // len(base) + 1
    return (base * reps)[:size]


def build_sample_zip(path: Path, kind: str = "standard") -> dict:
    """生成样本 ZIP。kind:
    standard  - 常规：stored + deflate、重名条目、目录、深层文件
    collision - 含仅大小写不同/归一化碰撞的条目
    unsafe    - 含危险路径（绝对路径、..、反斜杠、保留设备名、末尾点）
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = {"kind": kind, "entries": []}
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        if kind == "standard":
            _add(zf, "docs/readme.txt", _content("readme", 400), zipfile.ZIP_DEFLATED)
            _add(zf, "docs/notes.txt", _content("notes", 300), zipfile.ZIP_STORED)
            # 重名成员：用序号区分，文件名不是唯一身份
            _add(zf, "dup.txt", _content("dup-one", 128), zipfile.ZIP_DEFLATED)
            _add(zf, "dup.txt", _content("dup-two", 128), zipfile.ZIP_STORED)
            zf.writestr("data/", b"")
            _add(zf, "data/nested/deep.bin", _content("deep", 2048), zipfile.ZIP_DEFLATED)
            _add(zf, "keep-big.bin", _content("big-in-archive", 512), zipfile.ZIP_STORED)
            # 两个待覆盖小文件在目标侧准备，这里放同名新版本
            _add(zf, "cfg/a.ini", _content("a-new", SMALL_SIZE), zipfile.ZIP_DEFLATED)
            _add(zf, "cfg/b.ini", _content("b-new", SMALL_SIZE), zipfile.ZIP_DEFLATED)
        elif kind == "collision":
            _add(zf, "Report.txt", _content("upper", 64), zipfile.ZIP_DEFLATED)
            _add(zf, "report.txt", _content("lower", 64), zipfile.ZIP_DEFLATED)
            _add(zf, "Dir/File.txt", _content("dirfile", 64), zipfile.ZIP_DEFLATED)
            # 文件与其后代冲突：先放文件 dir，再放 dir/child
            _add(zf, "dir", _content("iamfile", 32), zipfile.ZIP_STORED)
            _add(zf, "dir/child.txt", _content("child", 32), zipfile.ZIP_DEFLATED)
        elif kind == "unsafe":
            # 手工写危险名字，绕过 zipfile 的 name 清洗（zipfile 本身允许斜杠等）
            zf.writestr("safe.txt", _content("safe", 32))
            for bad in ("/absolute.txt", "../escape.txt", "back\\slash.txt",
                        "NUL.dat", "trailingdot.", "trailspace ", "con/out.txt"):
                info = zipfile.ZipInfo(bad)
                zf.writestr(info, _content("bad", 16))
        else:
            raise ValueError(f"未知样本类型: {kind}")

    with zipfile.ZipFile(path) as zf:
        meta["entries"] = [
            {"name": i.filename, "method": i.compress_type,
             "size": i.file_size, "crc": f"{i.CRC:08x}"}
            for i in zf.infolist()
        ]
    return meta


def build_bad_zip(path: Path, kind: str) -> None:
    """生成必须被明确拒绝的归档。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    if kind == "encrypted":
        # 手工构造带加密标志位的本地/中央头较繁琐，改用 zipfile + 位标志改写
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("secret.txt", _content("secret", 64))
        raw = bytearray(buf.getvalue())
        # 中央目录头与本地头的通用位标志偏移分别 +8 / +6，置加密位 0x1
        for sig in (b"PK\x01\x02", b"PK\x03\x04"):
            idx = raw.find(sig)
            flag_off = idx + (8 if sig == b"PK\x01\x02" else 6)
            raw[flag_off] |= 0x01
        path.write_bytes(bytes(raw))
    elif kind == "zip64":
        # 带 ZIP64 定位器即应被拒绝
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("x.txt", _content("x", 16))
        raw = bytearray(buf.getvalue())
        eocd = raw.rfind(b"PK\x05\x06")
        locator = b"PK\x06\x07" + struct.pack("<I", 0) + struct.pack("<II", 0, 1)
        raw[eocd:eocd] = locator
        path.write_bytes(bytes(raw))
    elif kind == "bzip2":
        # 压缩方式 12 (bzip2) 不受支持：写 deflate 数据但把方法字段改成 12
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("m.txt", _content("m", 32))
        raw = bytearray(buf.getvalue())
        for sig, method_off in ((b"PK\x01\x02", 10), (b"PK\x03\x04", 8)):
            idx = raw.find(sig)
            raw[idx + method_off:idx + method_off + 2] = struct.pack("<H", 12)
        path.write_bytes(bytes(raw))
    elif kind == "multivolume":
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("v.txt", _content("v", 16))
        raw = bytearray(buf.getvalue())
        eocd = raw.rfind(b"PK\x05\x06")
        raw[eocd + 4:eocd + 6] = struct.pack("<H", 1)   # 当前磁盘号
        raw[eocd + 6:eocd + 8] = struct.pack("<H", 1)   # 中央目录所在磁盘
        path.write_bytes(bytes(raw))
    elif kind == "crc-tampered":
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("c.txt", _content("c", 64))
        raw = bytearray(buf.getvalue())
        idx = raw.find(b"PK\x01\x02")
        raw[idx + 16:idx + 20] = struct.pack("<I", 0xDEADBEEF)  # 篡改中央目录 CRC
        path.write_bytes(bytes(raw))
    else:
        raise ValueError(f"未知坏样本类型: {kind}")


def build_target_sample(root: Path) -> dict:
    """隔离目标：未改的大文件 + 两个待覆盖小文件 + 普通目录。"""
    root.mkdir(parents=True, exist_ok=True)
    layout = {
        "big/unchanged.bin": BIG_SIZE,
        "cfg/a.ini": SMALL_SIZE,
        "cfg/b.ini": SMALL_SIZE,
        "old/only-here.txt": 128,
    }
    for rel, size in layout.items():
        validate_rel_path(rel)
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(_content(f"target::{rel}", size))
    return {"root": str(root), "files": layout,
            "big_size": BIG_SIZE, "small_size": SMALL_SIZE}
