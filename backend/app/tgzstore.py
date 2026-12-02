"""TAR.GZ 导入通道的会话、预览缓存与 ZIP 导出。

预览组织策略（题目允许二选一，本实现选择**范围索引 + 有界缓存**）：
- 扫描只保存成员范围（未压缩 TAR 流偏移）与链接图，不展开全部内容；
- 预览时从 gzip 源重放解码到目标范围，命中内容源写入有界 LRU 缓存；
  硬链接别名与目标文件共用同一内容源，自然命中同一缓存项；
- 取舍：比全量暂存少占磁盘副本，但前后往返预览可能重复解码大片
  gzip 前缀——界面如实显示每次预览解码的字节与当前缓存（暂存）字节，
  不把源包大小当已读内容。

更换源包（指纹变化）会使范围索引与缓存失效；取消会话只删除本次临时
资源（索引/缓存/导出），保留受管原包。
"""
from __future__ import annotations

import json
import os
import shutil
import time
import uuid
import zipfile
import zlib
from pathlib import Path

from .paths import portable_key
from .tgzreader import (
    RESOLVED, STATUS_LABELS, Member, TgzIndex, TgzRejectedError, scan_tgz,
)
from .zipreader import extract_entry_bytes, read_archive

CHUNK = 256 * 1024
FIXED_DATE = (2024, 1, 1, 0, 0, 0)  # 导出 ZIP 使用固定时间戳，产物可复现


class TgzStateError(RuntimeError):
    """会话状态不允许当前操作（不存在/已失效/源包已更换）。"""


class ExportRejected(ValueError):
    """导出前检查未通过：坏链接或路径冲突，逐条列明，绝不静默跳过。"""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


def _fingerprint(path: Path) -> dict:
    st = path.stat()
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "inode": st.st_ino}


def _decode_range(archive_path: Path, start: int, end: int) -> tuple[bytes, int]:
    """从 gzip 源重放解码，取出未压缩流 [start, end) 区间。

    返回 (内容, 实际经 zlib 解码的字节数)。gzip 无法随机定位，
    解码量包含跳过前缀——这是诚实的指标，不按目标大小虚报；
    用 max_length 让解码精确停在 end，不多解一字节。
    """
    dec = zlib.decompressobj(31)
    produced = 0
    collected = bytearray()
    pending = b""
    with open(archive_path, "rb") as fh:
        while produced < end:
            if not pending:
                pending = fh.read(CHUNK)
                if not pending:
                    raise TgzStateError("gzip 流在目标范围之前结束（源包疑似被更换）")
            try:
                out = dec.decompress(pending, end - produced)
            except zlib.error as exc:
                raise TgzStateError(f"预览解码失败（源包疑似被更换）: {exc}") from exc
            pending = dec.unconsumed_tail
            if not out:
                continue
            seg_start = produced
            produced += len(out)
            lo = max(start, seg_start)
            hi = min(end, produced)
            if lo < hi:
                collected += out[lo - seg_start: hi - seg_start]
            if dec.eof and produced < end:
                raise TgzStateError("gzip 流在目标范围之前结束（源包疑似被更换）")
    return bytes(collected), produced


def _spool_ranges(archive_path: Path, sources: list[Member],
                  spool_dir: Path) -> tuple[dict[int, int], int]:
    """单趟顺序解码，把每个需要的内容源范围流式写入 spool 文件。

    返回 ({源seq: crc32}, 实际解码字节数)。只解码到最后一个所需范围为止。
    """
    spool_dir.mkdir(parents=True, exist_ok=True)
    handles = {}
    crcs: dict[int, int] = {}
    try:
        for s in sources:
            handles[s.seq] = open(spool_dir / f"{s.seq}.bin", "wb")
            crcs[s.seq] = 0
        dec = zlib.decompressobj(31)
        produced = 0
        last_end = max(s.content_end for s in sources)
        pending = b""
        with open(archive_path, "rb") as fh:
            while produced < last_end:
                if not pending:
                    pending = fh.read(CHUNK)
                    if not pending:
                        raise TgzStateError("gzip 流在目标范围之前结束（源包疑似被更换）")
                try:
                    out = dec.decompress(pending, last_end - produced)
                except zlib.error as exc:
                    raise TgzStateError(f"导出解码失败（源包疑似被更换）: {exc}") from exc
                pending = dec.unconsumed_tail
                if not out:
                    continue
                seg_start = produced
                produced += len(out)
                for s in sources:
                    lo = max(s.content_start, seg_start)
                    hi = min(s.content_end, produced)
                    if lo < hi:
                        piece = out[lo - seg_start: hi - seg_start]
                        handles[s.seq].write(piece)
                        crcs[s.seq] = zlib.crc32(piece, crcs[s.seq])
                if dec.eof and produced < last_end:
                    raise TgzStateError("gzip 流在目标范围之前结束（源包疑似被更换）")
        for s in sources:
            handles[s.seq].flush()
            os.fsync(handles[s.seq].fileno())
            handles[s.seq].close()
            actual = os.path.getsize(spool_dir / f"{s.seq}.bin")
            if actual != s.size:
                raise TgzStateError(
                    f"内容源 #{s.seq} 实际 {actual} 字节与头声明 {s.size} 不符"
                )
        return ({k: v & 0xFFFFFFFF for k, v in crcs.items()}, produced)
    finally:
        for h in handles.values():
            try:
                h.close()
            except OSError:
                pass


class TgzService:
    """独立导入通道：归档库 + 会话（范围索引/预览缓存/导出）。"""

    def __init__(self, workspace: Path):
        self.ws = Path(workspace).resolve()
        self.archives_dir = self.ws / "tgz_archives"   # 受管原包
        self.sessions_dir = self.ws / "tgz_sessions"   # 本次临时资源
        for d in (self.archives_dir, self.sessions_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.cache_max_entries = int(os.environ.get("APP_TGZ_CACHE_ENTRIES", "8"))
        self.cache_max_bytes = int(os.environ.get("APP_TGZ_CACHE_BYTES",
                                                  str(32 * 1024 * 1024)))

    # ---------------- 导入 ----------------
    def import_archive(self, filename: str, content: bytes) -> dict:
        archive_id = uuid.uuid4().hex[:12]
        path = self.archives_dir / f"{archive_id}.tar.gz"
        path.write_bytes(content)
        try:
            index = scan_tgz(str(path))
        except TgzRejectedError:
            path.unlink(missing_ok=True)
            raise
        return self._create_session(archive_id, filename, path, index)

    def import_from_file(self, path: Path, filename: str) -> dict:
        return self.import_archive(filename, path.read_bytes())

    def _create_session(self, archive_id: str, filename: str,
                        archive_path: Path, index: TgzIndex) -> dict:
        session_id = uuid.uuid4().hex[:12]
        session_dir = self.sessions_dir / session_id
        (session_dir / "cache").mkdir(parents=True)
        (session_dir / "exports").mkdir()
        meta = {
            "session_id": session_id,
            "archive_id": archive_id,
            "filename": filename,
            "created_at": time.time(),
            "fingerprint": _fingerprint(archive_path),
            "index": index.to_dict(),
            "metrics": {"preview_decoded_bytes": 0, "export_decoded_bytes": 0,
                        "preview_count": 0, "export_count": 0},
            "verified_sources": [],
            "cache": {"order": [], "sizes": {}},
            "exports": {},
        }
        self._save_meta(session_dir, meta)
        return self.session_view(session_id)

    # ---------------- 会话存取 ----------------
    @staticmethod
    def _check_id(value: str, what: str) -> None:
        if not value or not value.isalnum() or len(value) > 16:
            raise TgzStateError(f"{what} 标识非法")

    def _session_dir(self, session_id: str) -> Path:
        self._check_id(session_id, "会话")
        d = self.sessions_dir / session_id
        if not d.is_dir():
            raise TgzStateError("会话不存在或已取消")
        return d

    @staticmethod
    def _save_meta(session_dir: Path, meta: dict) -> None:
        tmp = session_dir / "index.json.tmp"
        tmp.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, session_dir / "index.json")

    def _load_meta(self, session_id: str) -> tuple[Path, dict]:
        session_dir = self._session_dir(session_id)
        try:
            meta = json.loads(
                (session_dir / "index.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise TgzStateError(f"会话元数据损坏: {exc}") from exc
        return session_dir, meta

    def _archive_path(self, meta: dict) -> Path:
        return self.archives_dir / f"{meta['archive_id']}.tar.gz"

    def _is_stale(self, meta: dict) -> bool:
        try:
            return _fingerprint(self._archive_path(meta)) != meta["fingerprint"]
        except OSError:
            return True

    def _assert_fresh(self, meta: dict) -> Path:
        path = self._archive_path(meta)
        if not path.exists():
            raise TgzStateError("受管原包已不存在，范围索引与暂存失效")
        if _fingerprint(path) != meta["fingerprint"]:
            raise TgzStateError("源包已更换，范围索引与暂存已失效，请重新扫描")
        return path

    # ---------------- 视图 ----------------
    def list_sessions(self) -> list[dict]:
        out = []
        for d in sorted(self.sessions_dir.iterdir()):
            if not d.is_dir():
                continue
            try:
                meta = json.loads((d / "index.json").read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            out.append({
                "session_id": meta["session_id"],
                "archive_id": meta["archive_id"],
                "filename": meta["filename"],
                "created_at": meta["created_at"],
                "stale": self._is_stale(meta),
                "file_count": meta["index"]["file_count"],
                "link_count": meta["index"]["link_count"],
            })
        return out

    def session_view(self, session_id: str) -> dict:
        session_dir, meta = self._load_meta(session_id)
        index = TgzIndex.from_dict(meta["index"])
        verified = set(meta["verified_sources"])
        members = [self._member_view(index, m, verified) for m in index.members]
        unmat = [v for v in members
                 if v["kind"] == "link" and v["resolution"]["status"] != RESOLVED]
        return {
            "session_id": meta["session_id"],
            "archive_id": meta["archive_id"],
            "filename": meta["filename"],
            "created_at": meta["created_at"],
            "stale": self._is_stale(meta),
            "fingerprint": meta["fingerprint"],
            "metrics": {
                "scan_decoded_bytes": index.uncompressed_bytes,
                **meta["metrics"],
            },
            "staged_bytes": self._staged_bytes(session_dir),
            "cache": {"entries": len(meta["cache"]["order"]),
                      "max_entries": self.cache_max_entries,
                      "max_bytes": self.cache_max_bytes},
            "index": {k: getattr(index, k) for k in (
                "compressed_bytes", "uncompressed_bytes", "file_count",
                "dir_count", "link_count", "total_declared")},
            "members": members,
            "unmaterializable": unmat,
            "exports": sorted(meta["exports"].values(),
                              key=lambda e: e["created_at"]),
        }

    @staticmethod
    def _member_view(index: TgzIndex, m: Member, verified: set[int]) -> dict:
        view = {
            "seq": m.seq, "kind": m.kind, "path": m.path, "size": m.size,
            "link_target": m.link_target,
            "mode": f"{m.mode:o}", "mtime": m.mtime,
            "verified": False, "states": ["已索引"], "resolution": None,
        }
        if m.kind == "file":
            view["verified"] = m.seq in verified
        elif m.kind == "link":
            res = index.resolutions[m.seq]
            src = index.member_by_seq(res.source_seq) if res.source_seq else None
            view["resolution"] = {
                "status": res.status, "label": STATUS_LABELS[res.status],
                "chain": res.chain, "source_seq": res.source_seq,
                "source_path": src.path if src else None,
            }
            if res.status == RESOLVED:
                view["verified"] = res.source_seq in verified
            else:
                view["states"].append("链接未决")
        if view["verified"]:
            view["states"].append("内容已核")
        return view

    @staticmethod
    def _staged_bytes(session_dir: Path) -> int:
        cache_dir = session_dir / "cache"
        if not cache_dir.is_dir():
            return 0
        return sum(f.stat().st_size for f in cache_dir.iterdir() if f.is_file())

    # ---------------- 预览 ----------------
    def preview(self, session_id: str, seq: int) -> dict:
        session_dir, meta = self._load_meta(session_id)
        archive_path = self._assert_fresh(meta)
        index = TgzIndex.from_dict(meta["index"])
        member = index.member_by_seq(seq)
        if member is None:
            raise ValueError(f"成员序号不存在: {seq}")
        if member.kind == "dir":
            raise ValueError("目录没有可预览的内容")
        source = index.content_source(member)
        if source is None:
            res = index.resolutions.get(member.seq)
            label = STATUS_LABELS[res.status] if res else "未解析"
            raise ValueError(f"该硬链接不能物化（{label}），无内容可预览")

        cache = meta["cache"]
        cache_file = session_dir / "cache" / f"{source.seq}.bin"
        hit = str(source.seq) in cache["sizes"] and cache_file.exists()
        decoded = 0
        if hit:
            content = cache_file.read_bytes()
        else:
            content, decoded = _decode_range(
                archive_path, source.content_start, source.content_end)
            if len(content) != source.size:
                raise TgzStateError(
                    f"内容源 #{source.seq} 实际 {len(content)} 字节与头声明 "
                    f"{source.size} 不符（源包疑似被更换）"
                )
            tmp = cache_file.with_suffix(".part")
            tmp.write_bytes(content)
            os.replace(tmp, cache_file)
            cache["sizes"][str(source.seq)] = len(content)
            cache["order"] = [s for s in cache["order"] if s != source.seq]
            cache["order"].append(source.seq)
            self._evict_cache(session_dir, cache)

        meta["metrics"]["preview_decoded_bytes"] += decoded
        meta["metrics"]["preview_count"] += 1
        if source.seq not in meta["verified_sources"]:
            meta["verified_sources"].append(source.seq)
        self._save_meta(session_dir, meta)

        try:
            text = content.decode("utf-8")
            is_text, preview_text = True, text[:32 * 1024]
            truncated = len(text) > 32 * 1024
        except UnicodeDecodeError:
            is_text = False
            preview_text = content[:256].hex(" ")
            truncated = len(content) > 256
        return {
            "seq": member.seq, "path": member.path, "kind": member.kind,
            "source_seq": source.seq, "source_path": source.path,
            "size": source.size, "cache_hit": hit,
            "decoded_bytes_this_preview": decoded,
            "decoded_bytes_total": meta["metrics"]["preview_decoded_bytes"],
            "staged_bytes": self._staged_bytes(session_dir),
            "is_text": is_text, "text": preview_text, "truncated": truncated,
        }

    def _evict_cache(self, session_dir: Path, cache: dict) -> None:
        """LRU 逐出：超过条数/字节上限时淘汰最久未用的缓存项。"""
        while len(cache["order"]) > 1:
            total = sum(cache["sizes"].values())
            over_entries = len(cache["order"]) > self.cache_max_entries
            over_bytes = total > self.cache_max_bytes
            if not over_entries and not over_bytes:
                break
            victim = cache["order"].pop(0)
            cache["sizes"].pop(str(victim), None)
            (session_dir / "cache" / f"{victim}.bin").unlink(missing_ok=True)

    def clear_cache(self, session_id: str) -> dict:
        session_dir, meta = self._load_meta(session_id)
        shutil.rmtree(session_dir / "cache", ignore_errors=True)
        (session_dir / "cache").mkdir()
        meta["cache"] = {"order": [], "sizes": {}}
        self._save_meta(session_dir, meta)
        return self.session_view(session_id)

    # ---------------- 导出 ZIP ----------------
    def export(self, session_id: str, selected_seqs: list[int]) -> dict:
        session_dir, meta = self._load_meta(session_id)
        archive_path = self._assert_fresh(meta)
        index = TgzIndex.from_dict(meta["index"])
        material, dir_entries = self._expand_and_check(index, selected_seqs)

        # 单趟解码需要的内容源（按流中顺序），链接别名复用同一来源
        needed = {src.seq: src for _, src in material}
        sources = sorted(needed.values(), key=lambda s: s.content_start)
        export_id = uuid.uuid4().hex[:10]
        exports_dir = session_dir / "exports"
        spool_dir = exports_dir / ".spool"
        shutil.rmtree(spool_dir, ignore_errors=True)
        try:
            crcs, decoded = _spool_ranges(archive_path, sources, spool_dir)
            zip_path = exports_dir / f"{export_id}.zip"
            self._write_zip(zip_path, material, dir_entries, spool_dir)
            checks = self._verify_export(zip_path, material, crcs)
        finally:
            shutil.rmtree(spool_dir, ignore_errors=True)

        if not all(c["ok"] for c in checks):
            zip_path.unlink(missing_ok=True)
            raise TgzStateError("导出后重读核验失败，产物已删除")

        zip_size = zip_path.stat().st_size
        record = {
            "export_id": export_id,
            "created_at": time.time(),
            "zip_name": f"{Path(meta['filename']).stem}-selected.zip",
            "zip_size": zip_size,
            "file_count": len(material),
            "dir_count": len(dir_entries),
            "decoded_bytes": decoded,
            "files": checks,
        }
        meta["exports"][export_id] = record
        meta["metrics"]["export_decoded_bytes"] += decoded
        meta["metrics"]["export_count"] += 1
        for src in sources:
            if src.seq not in meta["verified_sources"]:
                meta["verified_sources"].append(src.seq)
        self._save_meta(session_dir, meta)
        return {"ok": True, **record}

    @staticmethod
    def _expand_and_check(index: TgzIndex, selected_seqs: list[int]):
        """展开选择（目录递归），并完成物化与路径冲突检查。

        坏链接逐条列明拒绝，绝不用“跳过/空文件”掩盖。
        """
        if not selected_seqs:
            raise ExportRejected(["未选择任何成员"])
        problems: list[str] = []
        selected = set(selected_seqs)
        unknown = [s for s in selected if index.member_by_seq(s) is None]
        if unknown:
            raise ExportRejected([f"成员序号不存在: {sorted(unknown)}"])

        dir_paths = [m.path for m in index.members
                     if m.seq in selected and m.kind == "dir"]
        chosen: dict[int, Member] = {}
        for m in index.members:
            if m.seq in selected:
                chosen[m.seq] = m
                continue
            if any(m.path.startswith(d + "/") for d in dir_paths):
                chosen[m.seq] = m
        members = [chosen[k] for k in sorted(chosen)]

        material: list[tuple[Member, Member]] = []   # (逻辑成员, 内容源)
        dir_entries: list[Member] = []
        for m in members:
            if m.kind == "dir":
                dir_entries.append(m)
                continue
            source = index.content_source(m)
            if source is None:
                res = index.resolutions.get(m.seq)
                label = STATUS_LABELS[res.status] if res else "未解析"
                chain = " -> ".join(res.chain) if res else m.path
                problems.append(
                    f"#{m.seq} {m.path} 硬链接不能物化（{label}: {chain}），"
                    "不允许用空文件蒙混"
                )
            else:
                material.append((m, source))

        # 路径冲突：可移植键重复、文件-后代冲突
        seen: dict[str, str] = {}
        for m, _ in material:
            key = portable_key(m.path)
            if key in seen:
                problems.append(f"路径在可移植口径下冲突: {m.path!r} 与 {seen[key]!r}")
            else:
                seen[key] = m.path
        file_paths = sorted(m.path for m, _ in material)
        for p in file_paths:
            for q in file_paths:
                if q != p and q.startswith(p + "/"):
                    problems.append(f"文件 {p!r} 与其后代路径 {q!r} 不能同时导出")
        if problems:
            raise ExportRejected(sorted(set(problems)))
        if not material and not dir_entries:
            raise ExportRejected(["选择展开后没有任何可导出的成员"])
        return material, dir_entries

    @staticmethod
    def _write_zip(zip_path: Path, material, dir_entries, spool_dir: Path) -> None:
        with zipfile.ZipFile(zip_path, "w") as zf:
            for d in sorted(dir_entries, key=lambda x: x.path):
                zi = zipfile.ZipInfo(d.path.rstrip("/") + "/", date_time=FIXED_DATE)
                zi.compress_type = zipfile.ZIP_STORED
                zi.external_attr = (0o40755 << 16) | 0x10
                zf.writestr(zi, b"")
            for m, src in sorted(material, key=lambda t: t[0].seq):
                zi = zipfile.ZipInfo(m.path, date_time=FIXED_DATE)
                zi.compress_type = zipfile.ZIP_DEFLATED
                zi.external_attr = 0o100644 << 16  # 每条逻辑路径物化为普通文件
                with zf.open(zi, "w") as dest, \
                        open(spool_dir / f"{src.seq}.bin", "rb") as spool:
                    while True:
                        buf = spool.read(CHUNK)
                        if not buf:
                            break
                        dest.write(buf)

    @staticmethod
    def _verify_export(zip_path: Path, material, crcs: dict[int, int]) -> list[dict]:
        """重新读出各路径，与内容源的实际大小/CRC 对比。"""
        arc = read_archive(str(zip_path))  # 用本应用的严格 ZIP 解析复验
        data = zip_path.read_bytes()
        by_name: dict[str, list] = {}
        for e in arc.entries:
            by_name.setdefault(e.name, []).append(e)
        checks = []
        for m, src in material:
            entries = by_name.get(m.path, [])
            ok = True
            actual_crc = None
            actual_size = None
            if len(entries) != 1:
                ok = False
            else:
                out = extract_entry_bytes(data, entries[0])
                actual_size = len(out)
                actual_crc = zlib.crc32(out) & 0xFFFFFFFF
                ok = (actual_size == src.size and actual_crc == crcs[src.seq])
            checks.append({
                "path": m.path, "kind": m.kind, "source_seq": src.seq,
                "size": src.size, "crc32": f"{crcs[src.seq]:08x}",
                "actual_size": actual_size,
                "actual_crc32": f"{actual_crc:08x}" if actual_crc is not None else None,
                "ok": ok,
            })
        return checks

    def export_path(self, session_id: str, export_id: str) -> Path:
        session_dir = self._session_dir(session_id)
        self._check_id(export_id, "导出")
        path = session_dir / "exports" / f"{export_id}.zip"
        if not path.is_file():
            raise TgzStateError("导出产物不存在")
        return path

    # ---------------- 失效与取消 ----------------
    def rescan(self, session_id: str) -> dict:
        session_dir, meta = self._load_meta(session_id)
        archive_path = self._archive_path(meta)
        if not archive_path.exists():
            raise TgzStateError("受管原包已不存在，无法重新扫描")
        index = scan_tgz(str(archive_path))  # 失败时抛 422，旧会话数据不动
        meta["index"] = index.to_dict()
        meta["fingerprint"] = _fingerprint(archive_path)
        meta["metrics"] = {"preview_decoded_bytes": 0, "export_decoded_bytes": 0,
                           "preview_count": 0, "export_count": 0}
        meta["verified_sources"] = []
        meta["cache"] = {"order": [], "sizes": {}}
        shutil.rmtree(session_dir / "cache", ignore_errors=True)
        (session_dir / "cache").mkdir()
        self._save_meta(session_dir, meta)
        return self.session_view(session_id)

    def delete_session(self, session_id: str) -> dict:
        """取消会话：只删除本次临时资源（索引/缓存/导出），保留受管原包。"""
        session_dir = self._session_dir(session_id)
        shutil.rmtree(session_dir)
        return {"ok": True, "deleted": session_id, "archive_kept": True}
