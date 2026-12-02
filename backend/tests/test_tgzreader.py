"""严格 gzip+USTAR 扫描器测试：格式校验、边界、链接图解析。"""
import gzip
import zlib
from pathlib import Path

import pytest

from app.samples_tgz import (
    REJECTED_KINDS, build_sample_tgz, build_ustar, gzip_wrap, ustar_header,
)
from app.tgzreader import (
    DIR_TARGET, LOOP, MISSING, RESOLVED, TgzRejectedError, scan_tgz,
)


@pytest.fixture()
def standard(tmp_path: Path):
    path = tmp_path / "standard.tar.gz"
    build_sample_tgz(path, "standard")
    return scan_tgz(str(path))


def test_standard_members_and_ranges(standard, tmp_path: Path):
    assert standard.file_count == 4
    assert standard.dir_count == 4
    assert standard.link_count == 5
    # 范围索引切出的内容必须与生成时的真实内容一致
    raw = gzip.decompress((tmp_path / "standard.tar.gz").read_bytes())
    for m in standard.members:
        if m.kind != "file":
            continue
        chunk = raw[m.content_start:m.content_end]
        assert len(chunk) == m.size
        if m.path == "head/first.txt":
            assert chunk.startswith(b"HEAD-first")
        if m.path == "tail/last.txt":
            assert chunk.startswith(b"TAIL-last")
    # 头尾成员被大文件隔开
    head = next(m for m in standard.members if m.path == "head/first.txt")
    tail = next(m for m in standard.members if m.path == "tail/last.txt")
    assert tail.content_start - head.content_end > 1_000_000


def test_forward_and_multilevel_links_resolve(standard):
    res = standard.resolutions
    by_path = {m.path: m for m in standard.members}
    # 前向链接：目标在归档后部才出现
    early = res[by_path["alias/early-to-tail.txt"].seq]
    assert early.status == RESOLVED
    assert early.chain == ["alias/early-to-tail.txt", "tail/last.txt"]
    # 多级 + 前向：chain-a -> chain-b -> tail/last.txt
    chain_a = res[by_path["alias/chain-a.txt"].seq]
    assert chain_a.status == RESOLVED
    assert chain_a.chain == ["alias/chain-a.txt", "alias/chain-b.txt", "tail/last.txt"]
    # 多级后向：to-alias -> to-head -> head/first.txt
    to_alias = res[by_path["alias/to-alias.txt"].seq]
    assert to_alias.status == RESOLVED
    assert to_alias.chain == ["alias/to-alias.txt", "alias/to-head.txt", "head/first.txt"]
    # 所有别名与目标共用同一内容源
    tail = by_path["tail/last.txt"]
    assert early.source_seq == chain_a.source_seq == tail.seq


def test_bad_links_are_listed_not_dropped(tmp_path: Path):
    path = tmp_path / "bad-links.tar.gz"
    build_sample_tgz(path, "bad-links")
    idx = scan_tgz(str(path))
    res = idx.resolutions
    by_path = {m.path: m for m in idx.members}
    assert res[by_path["loop/x.txt"].seq].status == LOOP
    assert res[by_path["loop/y.txt"].seq].status == LOOP
    assert res[by_path["self.txt"].seq].status == LOOP
    assert res[by_path["dangling.txt"].seq].status == MISSING
    assert res[by_path["dir-target.txt"].seq].status == DIR_TARGET
    assert res[by_path["ok/alias.txt"].seq].status == RESOLVED


@pytest.mark.parametrize("kind", REJECTED_KINDS)
def test_rejected_kinds_have_clear_reasons(tmp_path: Path, kind: str):
    path = tmp_path / f"{kind}.tar.gz"
    build_sample_tgz(path, kind)
    with pytest.raises(TgzRejectedError) as exc:
        scan_tgz(str(path))
    msg = str(exc.value)
    assert any(w in msg for w in ("不受支持", "截断", "校验", "不可移植", "重复", "UTF-8"))


def test_payload_that_looks_like_header_is_not_a_member(tmp_path: Path):
    path = tmp_path / "embedded.tar.gz"
    build_sample_tgz(path, "embedded-header")
    idx = scan_tgz(str(path))
    paths = [m.path for m in idx.members]
    assert paths == ["real", "real/a.txt", "real/b.txt"]
    assert not any("ghost" in p for p in paths)


def test_truncated_mid_payload_is_rejected(tmp_path: Path):
    tar = build_ustar([("big.bin", "file", b"x" * 5000, None)])
    raw = gzip_wrap(tar)
    # 截断在载荷中部（但保留 gzip 头）
    cut = tmp_path / "cut.tar.gz"
    cut.write_bytes(raw[: len(raw) // 2])
    with pytest.raises(TgzRejectedError, match="截断|未完整结束"):
        scan_tgz(str(cut))


def test_gzip_trailing_garbage_is_rejected(tmp_path: Path):
    tar = build_ustar([("a.txt", "file", b"hello", None)])
    path = tmp_path / "trail.tar.gz"
    path.write_bytes(gzip_wrap(tar) + b"GARBAGE")
    with pytest.raises(TgzRejectedError, match="多余数据"):
        scan_tgz(str(path))


def test_missing_end_zero_blocks_is_rejected(tmp_path: Path):
    # 只有成员、没有两个全零结束块
    h = ustar_header("a.txt", b"0", 4) + b"data" + b"\x00" * 508
    path = tmp_path / "noend.tar.gz"
    path.write_bytes(gzip_wrap(h))
    with pytest.raises(TgzRejectedError, match="结束块"):
        scan_tgz(str(path))


def test_nonzero_after_end_marker_is_rejected(tmp_path: Path):
    tar = build_ustar([("a.txt", "file", b"hi", None)])
    # 两个全零结束块之后的填充区里塞非零字节
    tar = tar[: 512 * 4] + b"\x01" + tar[512 * 4 + 1:]
    path = tmp_path / "nonzero.tar.gz"
    path.write_bytes(gzip_wrap(tar))
    with pytest.raises(TgzRejectedError, match="非零数据"):
        scan_tgz(str(path))


def test_not_gzip_is_rejected(tmp_path: Path):
    path = tmp_path / "fake.tar.gz"
    path.write_bytes(b"this is not gzip at all" * 20)
    with pytest.raises(TgzRejectedError):
        scan_tgz(str(path))


def test_base256_size_field_is_rejected(tmp_path: Path):
    h = bytearray(ustar_header("a.txt", b"0", 4))
    h[124] = 0x80  # base-256 扩展编码标志
    h[148:156] = b"        "
    h[148:156] = ("%06o\x00 " % sum(h)).encode()
    tar = bytes(h) + b"data" + b"\x00" * 508 + b"\x00" * 1024
    path = tmp_path / "b256.tar.gz"
    path.write_bytes(gzip_wrap(tar))
    with pytest.raises(TgzRejectedError, match="base-256"):
        scan_tgz(str(path))


def test_gnu_tar_variant_magic_is_rejected(tmp_path: Path):
    h = bytearray(ustar_header("a.txt", b"0", 4))
    h[257:265] = b"ustar  " + b"\x00"  # GNU 变体 magic
    h[148:156] = b"        "
    h[148:156] = ("%06o\x00 " % sum(h)).encode()
    tar = bytes(h) + b"data" + b"\x00" * 508 + b"\x00" * 1024
    path = tmp_path / "gnu.tar.gz"
    path.write_bytes(gzip_wrap(tar))
    with pytest.raises(TgzRejectedError, match="USTAR"):
        scan_tgz(str(path))


def test_link_with_empty_target_is_rejected(tmp_path: Path):
    h1 = ustar_header("real.txt", b"0", 1) + b"x" + b"\x00" * 511
    h2 = ustar_header("l.txt", b"1", 0, linkname="")
    tar = h1 + h2 + b"\x00" * 1024
    path = tmp_path / "emptylink.tar.gz"
    path.write_bytes(gzip_wrap(tar))
    with pytest.raises(TgzRejectedError, match="缺少目标"):
        scan_tgz(str(path))


def test_prefix_field_is_joined(tmp_path: Path):
    # 用 prefix 字段构造长路径成员
    prefix = "d" * 120
    h = ustar_header("f.txt", b"0", 3, prefix=prefix)
    tar = h + b"abc" + b"\x00" * 509 + b"\x00" * 1024
    path = tmp_path / "prefix.tar.gz"
    path.write_bytes(gzip_wrap(tar))
    idx = scan_tgz(str(path))
    assert idx.members[0].path == f"{prefix}/f.txt"


def test_scan_does_not_trust_declared_source_size(tmp_path: Path):
    """扫描报告的解码量是实际解压出的字节，不是源包大小。"""
    path = tmp_path / "standard.tar.gz"
    build_sample_tgz(path, "standard")
    idx = scan_tgz(str(path))
    assert idx.uncompressed_bytes == len(gzip.decompress(path.read_bytes()))
    assert idx.compressed_bytes == path.stat().st_size
    assert idx.uncompressed_bytes != idx.compressed_bytes
