"""TAR.GZ 样本生成：手工构造 USTAR 归档与 gzip 包装。

手工构造是为了精确控制成员顺序（头尾隔开、前向链接）、补齐边界，
以及生成各种必须被明确拒绝的坏样本（截断、坏校验和、填充错位等）。
所有素材都生成在应用受管工作区内。
"""
from __future__ import annotations

import gzip
import random
from pathlib import Path

BLOCK = 512
MTIME = 1_700_000_000  # 固定时间戳，样本可复现

# 可被扫描接受的好样本
GOOD_KINDS = ("standard", "embedded-header", "bad-links")
# 必须被扫描明确拒绝的坏样本
REJECTED_KINDS = (
    "truncated", "bad-gzip-crc", "bad-header", "bad-padding",
    "symlink", "pax", "non-utf8", "abs-path", "dup-path",
)


def _content(seed: str, size: int) -> bytes:
    """确定性文本内容，便于核对预览/导出后的字节一致性。"""
    base = (seed + "::").encode("utf-8")
    reps = size // len(base) + 1
    return (base * reps)[:size]


def _blob(size: int, seed: int) -> bytes:
    """确定性伪随机内容（不易再压缩，让解码代价在指标中可见）。"""
    return random.Random(seed).randbytes(size)


# ---------------- USTAR 手工构造 ----------------
def _num(value: int, length: int) -> bytes:
    s = ("%0*o" % (length - 1, value)).encode()
    if len(s) > length - 1:
        raise ValueError(f"数值 {value} 超出 {length} 字节八进制字段")
    return s + b"\x00"


def _str_field(text: str, length: int) -> bytes:
    raw = text.encode("utf-8")
    if len(raw) > length:
        raise ValueError(f"字段过长: {text!r}")
    return raw + b"\x00" * (length - len(raw))


def ustar_header(name: str, typeflag: bytes, size: int = 0,
                 linkname: str = "", mode: int = 0o644,
                 mtime: int = MTIME, prefix: str = "") -> bytes:
    h = bytearray(BLOCK)
    h[0:100] = _str_field(name, 100)
    h[100:108] = _num(mode, 8)
    h[108:116] = _num(0, 8)          # uid
    h[116:124] = _num(0, 8)          # gid
    h[124:136] = _num(size, 12)
    h[136:148] = _num(mtime, 12)
    h[148:156] = b"        "         # 校验和计算时按 8 个空格
    h[156:157] = typeflag
    h[157:257] = _str_field(linkname, 100)
    h[257:263] = b"ustar\x00"
    h[263:265] = b"00"
    h[265:297] = _str_field("demo", 32)
    h[297:329] = _str_field("demo", 32)
    h[329:337] = _num(0, 8)          # devmajor
    h[337:345] = _num(0, 8)          # devminor
    h[345:500] = _str_field(prefix, 155)
    checksum = sum(h)
    h[148:156] = ("%06o\x00 " % checksum).encode()
    return bytes(h)


def build_ustar(members: list[tuple]) -> bytes:
    """members: (path, kind, content|None, link_target|None)，kind ∈ dir/file/link。"""
    out = bytearray()
    for path, kind, content, link in members:
        if kind == "dir":
            out += ustar_header(path.rstrip("/") + "/", b"5", 0, mode=0o755)
        elif kind == "file":
            data = content or b""
            out += ustar_header(path, b"0", len(data))
            out += data
            out += b"\x00" * ((BLOCK - len(data) % BLOCK) % BLOCK)
        elif kind == "link":
            out += ustar_header(path, b"1", 0, linkname=link or "")
        else:
            raise ValueError(f"未知成员类型: {kind}")
    out += b"\x00" * (2 * BLOCK)          # 两个全零结束块
    while len(out) % (20 * BLOCK) != 0:   # 按惯例补齐到 20 块记录
        out += b"\x00" * BLOCK
    return bytes(out)


def gzip_wrap(tar: bytes) -> bytes:
    return gzip.compress(tar, compresslevel=6, mtime=MTIME)


def standard_members() -> list[tuple]:
    """标准样包：头尾成员被大文件隔开，含多级与前向硬链接。"""
    return [
        ("head", "dir", None, None),
        ("head/first.txt", "file", _content("HEAD-first", 600), None),
        ("alias", "dir", None, None),
        # 前向硬链接：目标 tail/last.txt 在归档很后面才出现
        ("alias/early-to-tail.txt", "link", None, "tail/last.txt"),
        # 前向 + 多级链：chain-a -> chain-b（更靠后）-> tail/last.txt
        ("alias/chain-a.txt", "link", None, "alias/chain-b.txt"),
        ("mid", "dir", None, None),
        ("mid/blob-1.bin", "file", _blob(1_200_000, 11), None),
        ("mid/blob-2.bin", "file", _blob(800_000, 22), None),
        ("tail", "dir", None, None),
        ("tail/last.txt", "file", _content("TAIL-last", 800), None),
        ("alias/chain-b.txt", "link", None, "tail/last.txt"),
        # 后向硬链接与多级后向链
        ("alias/to-head.txt", "link", None, "head/first.txt"),
        ("alias/to-alias.txt", "link", None, "alias/to-head.txt"),
    ]


def bad_links_members() -> list[tuple]:
    """链接坏包：扫描可通过，但部分链接不能物化（环路/缺失/指向目录）。"""
    return [
        ("ok", "dir", None, None),
        ("ok/real.txt", "file", _content("REAL-content", 300), None),
        ("ok/alias.txt", "link", None, "ok/real.txt"),
        ("loop", "dir", None, None),
        ("loop/x.txt", "link", None, "loop/y.txt"),   # 环路 x <-> y
        ("loop/y.txt", "link", None, "loop/x.txt"),
        ("self.txt", "link", None, "self.txt"),        # 自环
        ("dangling.txt", "link", None, "nope/not-here.txt"),  # 目标缺失
        ("dir-target.txt", "link", None, "ok"),        # 最终指向目录
    ]


def _embedded_header_members() -> list[tuple]:
    """载荷里藏一个完整合法的头块：扫描必须把它当载荷跳过。"""
    ghost = ustar_header("evil/ghost.txt", b"0", 100)
    payload = ghost + _content("PAYLOAD-after-ghost", 600)
    return [
        ("real", "dir", None, None),
        ("real/a.txt", "file", payload, None),
        ("real/b.txt", "file", _content("BEE", 200), None),
    ]


def _small_members() -> list[tuple]:
    return [
        ("a.txt", "file", _content("AAA", 100), None),
        ("sub", "dir", None, None),
        ("sub/b.txt", "file", _content("BBB", 200), None),
    ]


def build_sample_tgz(path: Path, kind: str) -> dict:
    """生成样本 tar.gz；返回样本描述。坏样本也能生成（用于验证拒绝路径）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    if kind == "standard":
        data = gzip_wrap(build_ustar(standard_members()))
    elif kind == "bad-links":
        data = gzip_wrap(build_ustar(bad_links_members()))
    elif kind == "embedded-header":
        data = gzip_wrap(build_ustar(_embedded_header_members()))
    elif kind == "truncated":
        raw = gzip_wrap(build_ustar(standard_members()))
        data = raw[: int(len(raw) * 0.6)]  # 截断：gzip 尾校验缺失
    elif kind == "bad-gzip-crc":
        raw = bytearray(gzip_wrap(build_ustar(_small_members())))
        raw[-5] ^= 0xFF  # 篡改 trailer CRC32 区
        data = bytes(raw)
    elif kind == "bad-header":
        tar = bytearray(build_ustar(_small_members()))
        tar[10] ^= 0x01  # 改 name 字段但不改校验和
        data = gzip_wrap(bytes(tar))
    elif kind == "bad-padding":
        # 文件载荷不按 512 补齐，直接跟下一个头：边界错位必须被发现
        h1 = ustar_header("a.txt", b"0", 100)
        body = _content("PAD", 100)          # 100 字节，缺 412 字节补齐
        h2 = ustar_header("b.txt", b"0", 10)
        tar = h1 + body + h2 + _content("BB", 10) + b"\x00" * (BLOCK - 10)
        tar += b"\x00" * (2 * BLOCK)
        data = gzip_wrap(bytes(tar))
    elif kind == "symlink":
        members = [("t.txt", "file", _content("T", 32), None)]
        tar = bytearray()
        for m in members:
            tar += ustar_header(m[0], b"0", len(m[2])) + m[2]
            tar += b"\x00" * ((BLOCK - len(m[2]) % BLOCK) % BLOCK)
        tar += ustar_header("link.txt", b"2", 0, linkname="t.txt")  # 符号链接
        tar += b"\x00" * (2 * BLOCK)
        data = gzip_wrap(bytes(tar))
    elif kind == "pax":
        ext = b"30 mtime=1700000000.0\n"
        tar = ustar_header("PaxHeaders.0/x", b"x", len(ext)) + ext
        tar += b"\x00" * ((BLOCK - len(ext) % BLOCK) % BLOCK)
        tar += ustar_header("f.txt", b"0", 4) + b"data"
        tar += b"\x00" * (BLOCK - 4) + b"\x00" * (2 * BLOCK)
        data = gzip_wrap(bytes(tar))
    elif kind == "non-utf8":
        h = bytearray(ustar_header("bad-name.txt", b"0", 4))
        h[4] = 0xFF  # name 字段塞入非 UTF-8 字节并重修校验和
        h[148:156] = b"        "
        h[148:156] = ("%06o\x00 " % sum(h)).encode()
        tar = bytes(h) + b"data" + b"\x00" * (BLOCK - 4) + b"\x00" * (2 * BLOCK)
        data = gzip_wrap(tar)
    elif kind == "abs-path":
        tar = ustar_header("/etc/abs.txt", b"0", 4) + b"data"
        tar += b"\x00" * (BLOCK - 4) + b"\x00" * (2 * BLOCK)
        data = gzip_wrap(tar)
    elif kind == "dup-path":
        members = [
            ("Report.txt", "file", _content("UP", 32), None),
            ("report.txt", "file", _content("LOW", 32), None),  # 可移植口径重复
        ]
        data = gzip_wrap(build_ustar(members))
    else:
        raise ValueError(f"未知 tar.gz 样本类型: {kind}")
    path.write_bytes(data)
    return {"kind": kind, "path": str(path), "size": len(data)}
