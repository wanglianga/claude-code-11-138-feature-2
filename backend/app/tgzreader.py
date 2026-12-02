"""严格的 gzip+USTAR 扫描器：只建范围索引与链接图，不展开内容。

支持面（除此之外一律明确拒绝）：
- 单个 gzip 成员包裹的 POSIX USTAR 归档（magic "ustar\\0" + version "00"）；
- 成员类型仅普通文件('0'/NUL)、目录('5')、硬链接('1')；
- 路径字段（name/prefix/linkname）按严格 UTF-8 解释，不用系统默认编码；
- 只接收唯一的可移植相对路径（NFC+casefold 口径下不得重复）。

扫描保证：
- gzip 流完整结束且 trailer CRC32/ISIZE 校验通过，尾校验后无多余数据；
- 每个 TAR 头校验和、magic/version、八进制字段均合法（base-256 扩展拒绝）；
- 内容/补齐严格按 512 块边界跳过，载荷里偶然像头的字节不会被当作成员；
- 结束标志为两个全零块，其后只允许全零填充。

硬链接目标按归档根解释，可经多级链接到普通文件，目标可在归档中稍后才
出现（扫描完成后统一解析链接图）；缺失、环路、最终指向目录的链接会被
列明为不能物化，而不是被跳过或当成空文件。
"""
from __future__ import annotations

import zlib
from dataclasses import dataclass, field

from .paths import UnsafePathError, portable_key, validate_rel_path

BLOCK = 512
USTAR_MAGIC = b"ustar\x00"
USTAR_VERSION = b"00"

_TYPE_FILE = {b"\x00", b"0"}
_TYPE_DIR = b"5"
_TYPE_LINK = b"1"

# 明确不支持的 TAR 扩展 / 特殊节点，拒绝时给出具体原因
_TYPE_REJECT = {
    b"2": "符号链接(symlink)不受支持",
    b"3": "字符设备节点不受支持",
    b"4": "块设备节点不受支持",
    b"6": "FIFO/管道节点不受支持",
    b"7": "连续文件(contiguous)类型不受支持",
    b"x": "pax 扩展头不受支持",
    b"g": "pax 全局扩展头不受支持",
    b"L": "GNU 长名扩展不受支持",
    b"K": "GNU 长链接名扩展不受支持",
    b"S": "GNU sparse 文件不受支持",
    b"D": "GNU 目录转储扩展不受支持",
    b"V": "GNU 卷头扩展不受支持",
    b"M": "多卷(GNU multi-volume)扩展不受支持",
}

# 链接解析终态
RESOLVED = "resolved"
MISSING = "missing"
LOOP = "loop"
DIR_TARGET = "dir_target"

STATUS_LABELS = {
    RESOLVED: "已解析",
    MISSING: "目标缺失",
    LOOP: "链接环路",
    DIR_TARGET: "最终指向目录",
}


class TgzRejectedError(ValueError):
    """tar.gz 不在本工作台支持范围内，或归档已损坏。"""


@dataclass
class Member:
    seq: int               # 归档内序号，从 1 开始，成员唯一身份
    kind: str              # "file" | "dir" | "link"
    path: str              # 规范化 POSIX 相对路径（目录不带末尾 /）
    size: int              # 头中声明的大小（目录/链接通常为 0）
    content_start: int     # 内容在未压缩 TAR 流中的起点（仅普通文件有意义）
    content_end: int       # 内容终点（不含 512 补齐）
    link_target: str | None
    mode: int
    mtime: int
    header_offset: int     # 头块在未压缩流中的偏移


@dataclass
class LinkResolution:
    seq: int                   # 链接成员 seq
    status: str                # resolved | missing | loop | dir_target
    chain: list[str]           # 从链接到最终节点的路径链（含未命中的目标名）
    source_seq: int | None     # resolved 时提供内容的普通文件 seq


@dataclass
class TgzIndex:
    members: list[Member]
    resolutions: dict[int, LinkResolution]
    compressed_bytes: int      # gzip 源包字节数（仅信息展示，不作为已读内容）
    uncompressed_bytes: int    # 扫描时实际解码出的 TAR 流字节数
    file_count: int
    dir_count: int
    link_count: int
    total_declared: int        # 普通文件声明大小合计（链接不重复计）

    # ---- 序列化（会话持久化到磁盘） ----
    def to_dict(self) -> dict:
        return {
            "members": [vars(m) for m in self.members],
            "resolutions": {str(k): vars(v) for k, v in self.resolutions.items()},
            "compressed_bytes": self.compressed_bytes,
            "uncompressed_bytes": self.uncompressed_bytes,
            "file_count": self.file_count,
            "dir_count": self.dir_count,
            "link_count": self.link_count,
            "total_declared": self.total_declared,
        }

    @staticmethod
    def from_dict(d: dict) -> "TgzIndex":
        return TgzIndex(
            members=[Member(**m) for m in d["members"]],
            resolutions={int(k): LinkResolution(**v) for k, v in d["resolutions"].items()},
            compressed_bytes=d["compressed_bytes"],
            uncompressed_bytes=d["uncompressed_bytes"],
            file_count=d["file_count"],
            dir_count=d["dir_count"],
            link_count=d["link_count"],
            total_declared=d["total_declared"],
        )

    def member_by_seq(self, seq: int) -> Member | None:
        for m in self.members:
            if m.seq == seq:
                return m
        return None

    def content_source(self, member: Member) -> Member | None:
        """成员的内容来源：普通文件是自身；已解析硬链接回到同一目标文件。"""
        if member.kind == "file":
            return member
        if member.kind == "link":
            res = self.resolutions.get(member.seq)
            if res and res.status == RESOLVED and res.source_seq is not None:
                return self.member_by_seq(res.source_seq)
        return None


def _parse_octal(raw: bytes, field_name: str) -> int:
    """POSIX 八进制数字段；base-256（高位扩展）明确不支持。"""
    if raw and raw[0] & 0x80:
        raise TgzRejectedError(f"{field_name} 使用 base-256 扩展编码，不受支持")
    s = raw.split(b"\x00")[0].strip()
    if not s:
        return 0
    if any(c < ord("0") or c > ord("7") for c in s):
        raise TgzRejectedError(f"{field_name} 不是合法八进制: {s!r}")
    return int(s, 8)


def _parse_string(raw: bytes, field_name: str) -> str:
    """路径相关字段按严格 UTF-8 解释（不用系统默认编码）。"""
    s = raw.split(b"\x00")[0]
    try:
        return s.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise TgzRejectedError(f"{field_name} 不是合法 UTF-8: {exc}") from exc


class _TarParser:
    """TAR 流状态机：header -> payload(按块跳过) -> header ... -> end。

    载荷块只按计数跳过、绝不解释内容，因此载荷里偶然像头的字节
    不会被误认为成员。
    """

    def __init__(self) -> None:
        self._buf = bytearray()
        self.block_off = 0       # 下一个完整块在未压缩流中的偏移
        self.state = "header"    # header | payload | end
        self.payload_left = 0    # 当前成员剩余载荷块数
        self.zero_run = 0        # 连续全零块计数
        self.members: list[Member] = []
        self._seen_keys: set[str] = set()
        self.uncompressed = 0

    def feed(self, data: bytes) -> None:
        self.uncompressed += len(data)
        self._buf += data
        while len(self._buf) >= BLOCK:
            block = bytes(self._buf[:BLOCK])
            del self._buf[:BLOCK]
            self._block(block)

    def finish(self) -> None:
        if self._buf:
            raise TgzRejectedError("TAR 流未按 512 字节块对齐（尾部不足一块）")
        if self.state == "payload":
            raise TgzRejectedError("归档在成员载荷中途结束（截断）")
        if self.state != "end":
            raise TgzRejectedError("缺少两个全零结束块，TAR 归档不完整")

    # ---------------- 内部 ----------------
    def _block(self, block: bytes) -> None:
        off = self.block_off
        self.block_off += BLOCK
        if self.state == "payload":
            # 载荷块：绝不解释内容
            self.payload_left -= 1
            if self.payload_left == 0:
                self.state = "header"
            return
        if self.state == "end":
            if any(block):
                raise TgzRejectedError("结束零块之后存在非零数据，归档已损坏")
            return
        if not any(block):
            self.zero_run += 1
            if self.zero_run >= 2:
                self.state = "end"
            return
        self.zero_run = 0
        self._header(block, off)

    def _header(self, block: bytes, off: int) -> None:
        # 先核校验和：坏头/错位块在这一步就被拦下，不会去解释字段
        stored = _parse_octal(block[148:156], "校验和字段")
        computed = sum(block[:148]) + 8 * 0x20 + sum(block[156:])
        if stored != computed:
            raise TgzRejectedError(
                f"偏移 {off} 处的 TAR 头校验和不符: 声明 {stored} 实际 {computed}"
            )
        if block[257:263] != USTAR_MAGIC or block[263:265] != USTAR_VERSION:
            raise TgzRejectedError(
                f"偏移 {off} 处不是 POSIX USTAR 头（magic/version 不符），"
                "GNU/V7 等 TAR 变体不受支持"
            )

        typeflag = block[156:157]
        name = _parse_string(block[0:100], "name 字段")
        prefix = _parse_string(block[345:500], "prefix 字段")
        raw_path = f"{prefix}/{name}" if prefix else name
        if not raw_path:
            raise TgzRejectedError(f"偏移 {off} 处的成员名为空")

        if typeflag in _TYPE_FILE:
            kind = "file"
        elif typeflag == _TYPE_DIR:
            kind = "dir"
        elif typeflag == _TYPE_LINK:
            kind = "link"
        else:
            reason = _TYPE_REJECT.get(typeflag, f"未知类型标志 {typeflag!r}")
            raise TgzRejectedError(f"成员 {raw_path!r} {reason}")

        size = _parse_octal(block[124:136], "size 字段")
        mode = _parse_octal(block[100:108], "mode 字段")
        mtime = _parse_octal(block[136:148], "mtime 字段")

        if kind == "dir":
            raw_path = raw_path.rstrip("/")
        elif raw_path.endswith("/"):
            raise TgzRejectedError(f"成员 {raw_path!r} 类型为文件/链接却以 / 结尾")
        try:
            path = validate_rel_path(raw_path)
        except UnsafePathError as exc:
            raise TgzRejectedError(f"成员路径不可移植: {exc}") from exc
        key = portable_key(path)
        if key in self._seen_keys:
            raise TgzRejectedError(f"归档内路径在可移植口径下重复: {path!r}")
        self._seen_keys.add(key)

        link_target = None
        if kind == "link":
            link_target = _parse_string(block[157:257], "linkname 字段").rstrip("/")
            if not link_target:
                raise TgzRejectedError(f"硬链接 {path!r} 缺少目标（linkname 为空）")
            try:
                link_target = validate_rel_path(link_target)
            except UnsafePathError as exc:
                raise TgzRejectedError(f"硬链接目标不可移植: {exc}") from exc

        seq = len(self.members) + 1
        content_start = off + BLOCK
        self.members.append(Member(
            seq=seq, kind=kind, path=path, size=size,
            content_start=content_start,
            content_end=content_start + size,
            link_target=link_target, mode=mode, mtime=mtime, header_offset=off,
        ))
        if size > 0:
            # 任何类型声明了载荷都要按 512 块边界跳过，保持流对齐
            self.state = "payload"
            self.payload_left = (size + BLOCK - 1) // BLOCK


def _resolve_link(link: Member, by_key: dict[str, Member]) -> LinkResolution:
    """沿链接图解析：多级链、前向目标均可；缺失/环路/指向目录列明。"""
    chain = [link.path]
    visited = {portable_key(link.path)}
    cur = link
    while True:
        target = by_key.get(portable_key(cur.link_target or ""))
        if target is None:
            return LinkResolution(link.seq, MISSING, chain + [cur.link_target], None)
        chain.append(target.path)
        if target.kind == "file":
            return LinkResolution(link.seq, RESOLVED, chain, target.seq)
        if target.kind == "dir":
            return LinkResolution(link.seq, DIR_TARGET, chain, None)
        if portable_key(target.path) in visited:
            return LinkResolution(link.seq, LOOP, chain, None)
        visited.add(portable_key(target.path))
        cur = target


def scan_tgz(path: str) -> TgzIndex:
    """完整扫描 gzip+USTAR 归档，返回范围索引与链接解析结果。"""
    parser = _TarParser()
    # wbits=31：zlib 校验 gzip 头，并在流尾校验 trailer 的 CRC32 与 ISIZE
    dec = zlib.decompressobj(31)
    compressed = 0
    try:
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(256 * 1024)
                if not chunk:
                    break
                compressed += len(chunk)
                try:
                    out = dec.decompress(chunk)
                except zlib.error as exc:
                    raise TgzRejectedError(f"gzip 流无效或校验失败: {exc}") from exc
                if out:
                    parser.feed(out)
                if dec.eof:
                    # 尾校验之后不得再有任何字节（多段成员/尾随垃圾均拒绝）
                    if dec.unused_data or fh.read(1):
                        raise TgzRejectedError(
                            "gzip 尾校验后存在多余数据（多段成员或尾随垃圾），不受支持"
                        )
                    break
    except OSError as exc:
        raise TgzRejectedError(f"无法读取归档: {exc}") from exc
    if not dec.eof:
        raise TgzRejectedError("gzip 流未完整结束：缺少 CRC32/ISIZE 尾校验（截断）")
    parser.finish()

    if not parser.members:
        raise TgzRejectedError("空归档没有可浏览的成员")

    by_key = {portable_key(m.path): m for m in parser.members}
    resolutions = {
        m.seq: _resolve_link(m, by_key) for m in parser.members if m.kind == "link"
    }
    files = [m for m in parser.members if m.kind == "file"]
    links = [m for m in parser.members if m.kind == "link"]
    return TgzIndex(
        members=parser.members,
        resolutions=resolutions,
        compressed_bytes=compressed,
        uncompressed_bytes=parser.uncompressed,
        file_count=len(files),
        dir_count=len(parser.members) - len(files) - len(links),
        link_count=len(links),
        total_declared=sum(m.size for m in files),
    )
