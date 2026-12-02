"""TAR.GZ 导入通道流程测试：预览缓存、解码指标、导出物化、失效与取消。"""
import shutil
import zipfile
import zlib
from pathlib import Path

import pytest

from app.samples_tgz import build_sample_tgz, build_ustar, gzip_wrap
from app.tgzstore import ExportRejected, TgzService, TgzStateError


@pytest.fixture()
def svc(tmp_path: Path) -> TgzService:
    return TgzService(tmp_path / "workspace")


@pytest.fixture()
def standard_session(svc: TgzService, tmp_path: Path) -> dict:
    sample = tmp_path / "standard.tar.gz"
    build_sample_tgz(sample, "standard")
    return svc.import_archive("standard.tar.gz", sample.read_bytes())


def _seq(view: dict, path: str) -> int:
    return next(m["seq"] for m in view["members"] if m["path"] == path)


def test_import_indexes_members(standard_session):
    assert standard_session["index"]["file_count"] == 4
    assert standard_session["index"]["link_count"] == 5
    assert standard_session["staged_bytes"] == 0
    # 扫描本身解码了整个流
    assert standard_session["metrics"]["scan_decoded_bytes"] > 0
    assert standard_session["unmaterializable"] == []
    # 初始全部只是“已索引”，尚未“内容已核”
    for m in standard_session["members"]:
        assert "已索引" in m["states"]
        assert "内容已核" not in m["states"]


def test_preview_metrics_and_cache(standard_session, svc):
    sid = standard_session["session_id"]
    head = _seq(standard_session, "head/first.txt")
    tail = _seq(standard_session, "tail/last.txt")

    p1 = svc.preview(sid, head)
    assert p1["cache_hit"] is False
    assert p1["decoded_bytes_this_preview"] > 0
    assert p1["staged_bytes"] == p1["size"] > 0
    assert p1["text"].startswith("HEAD-first")

    # 同一目标再预览：命中缓存，不再解码
    p2 = svc.preview(sid, head)
    assert p2["cache_hit"] is True
    assert p2["decoded_bytes_this_preview"] == 0
    assert p2["decoded_bytes_total"] == p1["decoded_bytes_total"]

    # 跳到尾部：必须重放解码大片 gzip 前缀，指标如实增长
    p3 = svc.preview(sid, tail)
    assert p3["decoded_bytes_this_preview"] > 1_000_000
    assert p3["decoded_bytes_total"] > p2["decoded_bytes_total"]
    assert p3["staged_bytes"] == p1["size"] + p3["size"]

    # 头尾往返：两者都在缓存中，不再重复解码
    again = svc.preview(sid, head)
    assert again["cache_hit"] is True and again["decoded_bytes_this_preview"] == 0

    # 预览后成员状态变为“内容已核”
    view = svc.session_view(sid)
    head_view = next(m for m in view["members"] if m["path"] == "head/first.txt")
    assert "内容已核" in head_view["states"]


def test_hardlink_preview_returns_to_same_source(standard_session, svc):
    sid = standard_session["session_id"]
    head = _seq(standard_session, "head/first.txt")
    alias = _seq(standard_session, "alias/to-head.txt")
    multi = _seq(standard_session, "alias/to-alias.txt")

    p_head = svc.preview(sid, head)
    p_alias = svc.preview(sid, alias)
    # 别名预览回到同一内容源，且命中目标已缓存的内容
    assert p_alias["source_seq"] == p_head["source_seq"] == head
    assert p_alias["cache_hit"] is True
    assert p_alias["text"] == p_head["text"]
    # 多级链接同样落到同一来源
    p_multi = svc.preview(sid, multi)
    assert p_multi["source_seq"] == head
    assert p_multi["text"] == p_head["text"]


def test_preview_unresolvable_link_fails(svc, tmp_path: Path):
    bad = tmp_path / "bad-links.tar.gz"
    build_sample_tgz(bad, "bad-links")
    view = svc.import_archive("bad-links.tar.gz", bad.read_bytes())
    sid = view["session_id"]
    loop_seq = _seq(view, "loop/x.txt")
    with pytest.raises(ValueError, match="不能物化"):
        svc.preview(sid, loop_seq)
    with pytest.raises(ValueError, match="目录"):
        svc.preview(sid, _seq(view, "ok"))


def test_export_materializes_links_as_regular_files(standard_session, svc):
    sid = standard_session["session_id"]
    # 别名选中但原目标未选：内容仍须来自目标
    alias_tail = _seq(standard_session, "alias/early-to-tail.txt")
    alias_head = _seq(standard_session, "alias/to-head.txt")
    exp = svc.export(sid, [alias_tail, alias_head])
    assert exp["file_count"] == 2
    assert all(f["ok"] for f in exp["files"])

    zip_path = svc.export_path(sid, exp["export_id"])
    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist()
        # 每条逻辑路径物化为普通文件；未选的目标路径不在产物中
        assert set(names) == {"alias/early-to-tail.txt", "alias/to-head.txt"}
        for info in zf.infolist():
            assert not info.is_dir()
        tail_bytes = zf.read("alias/early-to-tail.txt")
        head_bytes = zf.read("alias/to-head.txt")
    # 重新读出的内容与目标内容一致
    assert tail_bytes.startswith(b"TAIL-last")
    assert head_bytes.startswith(b"HEAD-first")
    # 导出记录里带重读核验结果
    by_path = {f["path"]: f for f in exp["files"]}
    assert by_path["alias/early-to-tail.txt"]["actual_crc32"] == \
        by_path["alias/early-to-tail.txt"]["crc32"]


def test_export_dir_selection_recurses(standard_session, svc):
    sid = standard_session["session_id"]
    head_dir = _seq(standard_session, "head")
    exp = svc.export(sid, [head_dir])
    paths = {f["path"] for f in exp["files"]}
    assert "head/first.txt" in paths
    assert exp["dir_count"] == 1


def test_export_with_unresolvable_link_is_rejected(svc, tmp_path: Path):
    bad = tmp_path / "bad-links.tar.gz"
    build_sample_tgz(bad, "bad-links")
    view = svc.import_archive("bad-links.tar.gz", bad.read_bytes())
    sid = view["session_id"]
    loop_seq = _seq(view, "loop/x.txt")
    ok_alias = _seq(view, "ok/alias.txt")
    with pytest.raises(ExportRejected) as exc:
        svc.export(sid, [loop_seq, ok_alias])
    assert any("loop/x.txt" in p for p in exc.value.problems)
    # 不产生任何产物
    assert view["session_id"]
    assert not list((svc.sessions_dir / sid / "exports").glob("*.zip"))
    # 只选好链接则正常导出
    exp = svc.export(sid, [ok_alias])
    assert exp["file_count"] == 1


def test_export_path_conflict_is_rejected(svc, tmp_path: Path):
    # 归档里同时有文件 a 与文件 a/b.txt：扫描可过，导出必须报冲突
    members = [
        ("a", "file", b"iam-file", None),
        ("a/b.txt", "file", b"child", None),
    ]
    pkg = tmp_path / "conflict.tar.gz"
    pkg.write_bytes(gzip_wrap(build_ustar(members)))
    view = svc.import_archive("conflict.tar.gz", pkg.read_bytes())
    sid = view["session_id"]
    seqs = [m["seq"] for m in view["members"]]
    with pytest.raises(ExportRejected, match="后代"):
        svc.export(sid, seqs)


def test_source_change_invalidates_session(standard_session, svc, tmp_path: Path):
    sid = standard_session["session_id"]
    archive_id = standard_session["archive_id"]
    head = _seq(standard_session, "head/first.txt")
    svc.preview(sid, head)
    assert svc.session_view(sid)["stale"] is False

    # 更换源包（同路径写入新内容）：索引与暂存失效
    other = tmp_path / "bad-links.tar.gz"
    build_sample_tgz(other, "bad-links")
    shutil.copyfile(other, svc.archives_dir / f"{archive_id}.tar.gz")
    assert svc.session_view(sid)["stale"] is True
    with pytest.raises(TgzStateError, match="失效|更换"):
        svc.preview(sid, head)
    with pytest.raises(TgzStateError):
        svc.export(sid, [head])

    # 重新扫描后恢复可用，缓存被清空
    view = svc.rescan(sid)
    assert view["stale"] is False
    assert view["staged_bytes"] == 0
    assert view["index"]["link_count"] == 6  # bad-links 样包的链接数


def test_rescan_with_broken_source_keeps_session(standard_session, svc, tmp_path: Path):
    sid = standard_session["session_id"]
    archive_id = standard_session["archive_id"]
    (svc.archives_dir / f"{archive_id}.tar.gz").write_bytes(b"broken")
    from app.tgzreader import TgzRejectedError
    with pytest.raises(TgzRejectedError):
        svc.rescan(sid)
    # 旧会话数据仍在（保持失效状态，不丢索引）
    assert svc.session_view(sid)["stale"] is True


def test_cancel_deletes_only_temp_resources(standard_session, svc):
    sid = standard_session["session_id"]
    archive_id = standard_session["archive_id"]
    head = _seq(standard_session, "head/first.txt")
    svc.preview(sid, head)
    svc.export(sid, [head])
    session_dir = svc.sessions_dir / sid
    assert (session_dir / "cache").exists()
    assert list((session_dir / "exports").glob("*.zip"))

    result = svc.delete_session(sid)
    assert result["archive_kept"] is True
    assert not session_dir.exists()
    # 受管原包保留
    assert (svc.archives_dir / f"{archive_id}.tar.gz").exists()
    with pytest.raises(TgzStateError):
        svc.session_view(sid)


def test_clear_cache_resets_staged_bytes(standard_session, svc):
    sid = standard_session["session_id"]
    head = _seq(standard_session, "head/first.txt")
    svc.preview(sid, head)
    assert svc.session_view(sid)["staged_bytes"] > 0
    view = svc.clear_cache(sid)
    assert view["staged_bytes"] == 0
    # 累计解码指标不被清缓存抹掉（历史如实保留）
    assert view["metrics"]["preview_decoded_bytes"] > 0


def test_export_verification_against_source_crc(standard_session, svc):
    """导出 ZIP 的每条路径重新读出后，CRC 与内容源一致。"""
    sid = standard_session["session_id"]
    all_seqs = [m["seq"] for m in standard_session["members"]]
    exp = svc.export(sid, all_seqs)
    zip_path = svc.export_path(sid, exp["export_id"])
    raw = zip_path.read_bytes()
    with zipfile.ZipFile(zip_path) as zf:
        for f in exp["files"]:
            data = zf.read(f["path"])
            assert zlib.crc32(data) & 0xFFFFFFFF == int(f["crc32"], 16)
            assert len(data) == f["size"]
    assert len(raw) == exp["zip_size"]
