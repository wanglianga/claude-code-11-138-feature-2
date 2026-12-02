"""严格 ZIP 解析与格式拒绝测试。"""
from pathlib import Path

import pytest

from app.samples import build_bad_zip, build_sample_zip
from app.zipreader import ZipRejectedError, read_archive


def test_standard_archive_parses_central_directory(tmp_path: Path):
    path = tmp_path / "a.zip"
    build_sample_zip(path, "standard")
    arc = read_archive(str(path))
    assert arc.file_count >= 7
    # 重名条目用 seq 区分
    dups = [e for e in arc.entries if e.name == "dup.txt"]
    assert len(dups) == 2
    assert [e.seq for e in dups] != [e.seq for e in dups][::-1] or dups[0].seq != dups[1].seq
    methods = {e.method_name for e in arc.entries if not e.is_dir}
    assert methods == {"stored", "deflate"}
    # 中央目录与本地头的偏移均已解析
    assert all(e.data_offset > 0 for e in arc.entries if not e.is_dir)


def test_unsafe_names_are_rejected_by_path_validation(tmp_path: Path):
    from app.paths import UnsafePathError, validate_rel_path
    path = tmp_path / "u.zip"
    build_sample_zip(path, "unsafe")
    arc = read_archive(str(path))  # ZIP 本身能读
    bad_names = ["/absolute.txt", "../escape.txt", "back\\slash.txt",
                 "NUL.dat", "trailingdot.", "trailspace ", "con/out.txt"]
    seen = {e.name for e in arc.entries}
    for name in bad_names:
        assert name in seen
        with pytest.raises(UnsafePathError):
            validate_rel_path(name.rstrip("/"))
    # 安全条目正常
    assert validate_rel_path("safe.txt") == "safe.txt"


@pytest.mark.parametrize("kind", ["encrypted", "zip64", "bzip2", "multivolume"])
def test_unsupported_formats_are_explicitly_rejected(tmp_path: Path, kind: str):
    path = tmp_path / f"bad-{kind}.zip"
    build_bad_zip(path, kind)
    with pytest.raises(ZipRejectedError) as exc:
        read_archive(str(path))
    # 错误信息必须说明拒绝原因，而不是含糊的解析异常
    assert any(word in str(exc.value) for word in ("不支持", "不受支持", "拒绝"))


def test_crc_tampered_archive_fails_during_extract(tmp_path: Path):
    path = tmp_path / "crc.zip"
    build_bad_zip(path, "crc-tampered")
    arc = read_archive(str(path))  # 结构可解析
    entry = next(e for e in arc.entries if e.name == "c.txt")
    with open(path, "rb") as fh:
        data = fh.read()
    from app.zipreader import extract_entry_bytes
    with pytest.raises(ZipRejectedError, match="CRC"):
        extract_entry_bytes(data, entry)


def test_truncated_archive_is_rejected(tmp_path: Path):
    path = tmp_path / "t.zip"
    build_sample_zip(path, "standard")
    raw = path.read_bytes()
    path.write_bytes(raw[: len(raw) // 2])
    with pytest.raises(ZipRejectedError):
        read_archive(str(path))


def test_not_a_zip_is_rejected(tmp_path: Path):
    path = tmp_path / "fake.zip"
    path.write_bytes(b"this is definitely not a zip file" * 10)
    with pytest.raises(ZipRejectedError):
        read_archive(str(path))
