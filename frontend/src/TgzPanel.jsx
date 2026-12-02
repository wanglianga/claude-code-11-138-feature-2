import React, { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api.js";

const TGZ_GOOD_SAMPLES = [
  ["standard", "标准样包（头尾隔开+多级/前向硬链接）"],
  ["embedded-header", "载荷藏假头样包"],
  ["bad-links", "坏链接样包（环路/缺失/指向目录）"],
];
const TGZ_BAD_SAMPLES = [
  ["truncated", "截断 gzip"],
  ["bad-gzip-crc", "gzip 校验错"],
  ["bad-header", "坏 TAR 头"],
  ["bad-padding", "填充边界错位"],
  ["symlink", "符号链接"],
  ["pax", "pax 扩展"],
  ["non-utf8", "非 UTF-8 路径"],
  ["abs-path", "绝对路径"],
  ["dup-path", "重复路径"],
];

const KIND_LABEL = { file: "文件", dir: "目录", link: "硬链接" };
const KIND_BADGE = { file: "blue", dir: "gray", link: "amber" };

function banner(kind, text) {
  if (!text) return null;
  return <div className={`banner ${kind}`}>{text}</div>;
}

function fmt(n) {
  return (n ?? 0).toLocaleString();
}

function StateBadges({ states }) {
  return (
    <span className="row" style={{ gap: 4 }}>
      {states.map((s) => (
        <span key={s}
              className={`badge ${s === "链接未决" ? "red" : s === "内容已核" ? "green" : "gray"}`}>
          {s}
        </span>
      ))}
    </span>
  );
}

export default function TgzPanel() {
  const [sessions, setSessions] = useState([]);
  const [sessionId, setSessionId] = useState("");
  const [session, setSession] = useState(null);
  const [selected, setSelected] = useState(new Set());
  const [preview, setPreview] = useState(null);
  const [exportResult, setExportResult] = useState(null);
  const [exportProblems, setExportProblems] = useState(null);
  const [notice, setNotice] = useState(null);
  const uploadRef = useRef(null);

  const showNotice = useCallback((kind, text) => {
    setNotice({ kind, text });
    setTimeout(() => setNotice(null), 7000);
  }, []);

  const refreshSessions = useCallback(async () => {
    const list = await api.tgzSessions();
    setSessions(list);
    return list;
  }, []);

  const loadSession = useCallback(async (id) => {
    if (!id) return setSession(null);
    const s = await api.tgzSession(id);
    setSession(s);
  }, []);

  useEffect(() => {
    refreshSessions().catch((e) => showNotice("error", e.message));
  }, [refreshSessions, showNotice]);

  useEffect(() => {
    loadSession(sessionId).catch((e) => showNotice("error", e.message));
  }, [sessionId, loadSession, showNotice]);

  // ---------- 导入 ----------
  async function makeSample(kind) {
    try {
      const s = await api.tgzSample(kind);
      await refreshSessions();
      setSessionId(s.session_id);
      setSelected(new Set());
      setPreview(null);
      setExportResult(null);
      showNotice("success",
        `样本 ${kind} 已通过严格扫描：${s.index.file_count} 文件 / ` +
        `${s.index.link_count} 硬链接，扫描解码 ${fmt(s.metrics.scan_decoded_bytes)} 字节`);
    } catch (e) {
      showNotice("error", `样本 ${kind} 被拒绝：${e.message}`);
      refreshSessions().catch(() => {});
    }
  }

  async function uploadFile(e) {
    const file = e.target.files?.[0];
    if (!file) return;
    try {
      const s = await api.tgzUpload(file);
      await refreshSessions();
      setSessionId(s.session_id);
      setSelected(new Set());
      setPreview(null);
      setExportResult(null);
      showNotice("success", `上传成功：索引出 ${s.members.length} 个成员`);
    } catch (err) {
      showNotice("error", `归档被拒绝：${err.message}`);
    } finally {
      e.target.value = "";
    }
  }

  // ---------- 会话操作 ----------
  async function rescan() {
    try {
      const s = await api.tgzRescan(sessionId);
      setSession(s);
      setPreview(null);
      showNotice("success", "已重新扫描，范围索引与缓存已重建");
    } catch (e) {
      showNotice("error", `重新扫描失败：${e.message}`);
    }
  }

  async function clearCache() {
    try {
      const s = await api.tgzClearCache(sessionId);
      setSession(s);
      showNotice("info", "预览缓存已清空（暂存字节归零，累计解码指标保留）");
    } catch (e) {
      showNotice("error", e.message);
    }
  }

  async function cancelSession() {
    try {
      await api.tgzDelete(sessionId);
      setSession(null);
      setSessionId("");
      setSelected(new Set());
      setPreview(null);
      setExportResult(null);
      await refreshSessions();
      showNotice("warn", "会话已取消：只删除本次临时资源（索引/缓存/导出），受管原包保留");
    } catch (e) {
      showNotice("error", e.message);
    }
  }

  // ---------- 预览 ----------
  async function doPreview(seq) {
    try {
      const p = await api.tgzPreview(sessionId, seq);
      setPreview(p);
      const s = await api.tgzSession(sessionId);
      setSession(s);
    } catch (e) {
      showNotice("error", `预览失败：${e.message}`);
    }
  }

  // ---------- 导出 ----------
  async function doExport() {
    setExportProblems(null);
    setExportResult(null);
    try {
      const r = await api.tgzExport(sessionId, Array.from(selected));
      setExportResult(r);
      const s = await api.tgzSession(sessionId);
      setSession(s);
      showNotice("success",
        `导出成功：${r.file_count} 条逻辑路径物化为普通文件，` +
        `重读核验全部通过；本次导出解码 ${fmt(r.decoded_bytes)} 字节`);
    } catch (e) {
      if (e.payload?.problems) setExportProblems(e.payload.problems);
      showNotice("error", `导出被拒绝：${e.message}`);
    }
  }

  async function registerExport(exp) {
    try {
      const r = await api.tgzRegisterExport(sessionId, exp.export_id);
      showNotice("success",
        `已登记进 ZIP 解压工作台：${r.filename}（${r.file_count} 文件），可切到左侧通道继续`);
    } catch (e) {
      showNotice("error", e.message);
    }
  }

  function toggleSeq(seq) {
    const next = new Set(selected);
    if (next.has(seq)) next.delete(seq); else next.add(seq);
    setSelected(next);
  }

  const m = session?.metrics || {};
  const idx = session?.index || {};

  return (
    <div className="layout">
      {notice && banner(notice.kind, notice.text)}

      <section className="card">
        <h2><span className="step-no">1</span>素材导入（独立通道：gzip 包裹的 USTAR，仅普通文件/目录/硬链接）</h2>
        <div className="row">
          {TGZ_GOOD_SAMPLES.map(([k, label]) => (
            <button key={k} className="small" onClick={() => makeSample(k)}>生成{label}</button>
          ))}
          <span className="spacer" />
          <input ref={uploadRef} type="file" accept=".tar.gz,.tgz" hidden onChange={uploadFile} />
          <button className="small primary" onClick={() => uploadRef.current?.click()}>
            上传自己的 tar.gz
          </button>
        </div>
        <div className="row" style={{ marginTop: 10 }}>
          <span className="muted small-text">明确拒绝样本（点击验证 422 与原因）：</span>
          {TGZ_BAD_SAMPLES.map(([k, label]) => (
            <button key={k} className="small danger" onClick={() => makeSample(k)}>{label}</button>
          ))}
        </div>
        <div className="row" style={{ marginTop: 10 }}>
          <select value={sessionId}
                  onChange={(e) => { setSessionId(e.target.value); setSelected(new Set()); setPreview(null); setExportResult(null); }}>
            <option value="">— 选择导入会话 —</option>
            {sessions.map((s) => (
              <option key={s.session_id} value={s.session_id}>
                {s.filename} ({s.session_id}){s.stale ? " [源包已更换]" : ""}
              </option>
            ))}
          </select>
          {session && (
            <span className="muted small-text">
              文件 {idx.file_count} · 目录 {idx.dir_count} · 硬链接 {idx.link_count} ·
              声明总展开 {fmt(idx.total_declared)} 字节
            </span>
          )}
        </div>
      </section>

      {session && (
        <section className="card">
          <h2><span className="step-no">2</span>成员浏览与预览（范围索引 + 有界缓存，指标按实际解码/暂存计）</h2>

          {session.stale && banner("error",
            "源包已更换：范围索引与暂存已失效。请「重新扫描」建立新索引，或「取消会话」清理临时资源。")}

          <dl className="kv">
            <dt>源包（受管原包）</dt>
            <dd className="mono small-text">
              {session.filename} · {fmt(idx.compressed_bytes)} 字节（仅信息，不算已读内容）
            </dd>
            <dt>扫描解码</dt>
            <dd className="mono">{fmt(m.scan_decoded_bytes)} 字节（首次建索引实际解压量）</dd>
            <dt>预览累计解码</dt>
            <dd className="mono">{fmt(m.preview_decoded_bytes)} 字节 / {m.preview_count} 次</dd>
            <dt>导出累计解码</dt>
            <dd className="mono">{fmt(m.export_decoded_bytes)} 字节 / {m.export_count} 次</dd>
            <dt>当前暂存（缓存）</dt>
            <dd className="mono">
              {fmt(session.staged_bytes)} 字节 · {session.cache.entries} 项
              （上限 {session.cache.max_entries} 项 / {fmt(session.cache.max_bytes)} 字节 LRU）
            </dd>
          </dl>

          <div className="row" style={{ margin: "10px 0" }}>
            <button className="small" onClick={rescan}>重新扫描</button>
            <button className="small" onClick={clearCache}>清空预览缓存</button>
            <span className="spacer" />
            <button className="small danger" onClick={cancelSession}>
              取消会话（只删临时资源，保留受管原包）
            </button>
          </div>

          {session.unmaterializable.length > 0 && (
            <div className="banner error">
              <strong>不能物化的硬链接（{session.unmaterializable.length}）：</strong>
              <ul className="conflict-list">
                {session.unmaterializable.map((u) => (
                  <li key={u.seq}>
                    #{u.seq} {u.path} — {u.resolution.label}
                    （{u.resolution.chain.join(" → ")}）
                  </li>
                ))}
              </ul>
            </div>
          )}

          <div className="scroll-box">
            <table>
              <thead>
                <tr>
                  <th></th><th>序号</th><th>类型</th><th>逻辑路径</th>
                  <th className="right">声明大小</th><th>链接目标 / 解析链</th>
                  <th>状态</th><th></th>
                </tr>
              </thead>
              <tbody>
                {session.members.map((mem) => (
                  <tr key={mem.seq}>
                    <td>
                      <input type="checkbox" checked={selected.has(mem.seq)}
                             onChange={() => toggleSeq(mem.seq)} />
                    </td>
                    <td className="tag-seq">#{mem.seq}</td>
                    <td><span className={`badge ${KIND_BADGE[mem.kind]}`}>{KIND_LABEL[mem.kind]}</span></td>
                    <td className="mono small-text">{mem.path}</td>
                    <td className="right mono small-text">{fmt(mem.size)}</td>
                    <td className="small-text">
                      {mem.kind === "link" ? (
                        <span>
                          <span className="mono">{mem.link_target}</span>
                          {mem.resolution && (
                            <span className={mem.resolution.status === "resolved" ? "muted" : ""}
                                  style={mem.resolution.status === "resolved" ? {} : { color: "var(--danger)" }}>
                              {" "}⇒ {mem.resolution.chain.join(" → ")}
                              {mem.resolution.status === "resolved"
                                ? `（内容源 #${mem.resolution.source_seq}）`
                                : `（${mem.resolution.label}）`}
                            </span>
                          )}
                        </span>
                      ) : <span className="muted">—</span>}
                    </td>
                    <td><StateBadges states={mem.states} /></td>
                    <td className="right">
                      <button className="small"
                              disabled={mem.kind === "dir" || session.stale ||
                                        (mem.kind === "link" && mem.resolution?.status !== "resolved")}
                              onClick={() => doPreview(mem.seq)}>
                        预览
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <p className="muted small-text" style={{ marginTop: 8 }}>
            勾选目录会在导出时递归纳入其全部成员；硬链接预览回到同一内容源（命中同一缓存项）。
          </p>

          {preview && (
            <div style={{ marginTop: 12 }}>
              <h3 className="small-text" style={{ margin: "0 0 6px" }}>
                预览：{preview.path}
                {preview.kind === "link" && (
                  <span className="muted">（内容源 #{preview.source_seq} {preview.source_path}）</span>
                )}
              </h3>
              <div className="row" style={{ marginBottom: 6 }}>
                <span className={`badge ${preview.cache_hit ? "green" : "amber"}`}>
                  {preview.cache_hit ? "缓存命中，未新解码" : "缓存未命中"}
                </span>
                <span className="badge blue">
                  本次解码 {fmt(preview.decoded_bytes_this_preview)} 字节
                </span>
                <span className="badge gray">累计解码 {fmt(preview.decoded_bytes_total)} 字节</span>
                <span className="badge gray">当前暂存 {fmt(preview.staged_bytes)} 字节</span>
                <span className="badge gray">内容 {fmt(preview.size)} 字节</span>
              </div>
              <div className="events" style={{ maxHeight: 200 }}>
                {preview.is_text ? preview.text : `（二进制，前 256 字节十六进制）\n${preview.text}`}
                {preview.truncated ? "\n…（已截断显示）" : ""}
              </div>
            </div>
          )}
        </section>
      )}

      {session && (
        <section className="card">
          <h2><span className="step-no">3</span>导出选中为 ZIP（发布前完成全部解析与路径冲突检查）</h2>
          <div className="row" style={{ marginBottom: 10 }}>
            <button className="primary"
                    disabled={selected.size === 0 || session.stale}
                    onClick={doExport}>
              导出选中 {selected.size} 项为 ZIP
            </button>
            <span className="muted small-text">
              坏链接会逐条列明并整体拒绝，不会用空文件蒙混；每条逻辑路径物化为普通文件
            </span>
          </div>

          {exportProblems && (
            <div className="banner error">
              <strong>导出前检查未通过：</strong>
              <ul className="conflict-list">
                {exportProblems.map((p, i) => <li key={i}>{p}</li>)}
              </ul>
            </div>
          )}

          {exportResult && (
            <div>
              {banner("success",
                `导出 ${exportResult.zip_name}：${exportResult.file_count} 文件 + ` +
                `${exportResult.dir_count} 目录，ZIP ${fmt(exportResult.zip_size)} 字节，` +
                `本次导出解码 ${fmt(exportResult.decoded_bytes)} 字节，重读核验全部 ✅`)}
              <div className="scroll-box" style={{ maxHeight: 220 }}>
                <table>
                  <thead>
                    <tr><th>逻辑路径</th><th>内容源</th><th className="right">大小</th>
                    <th>CRC32</th><th>重读核验</th></tr>
                  </thead>
                  <tbody>
                    {exportResult.files.map((f) => (
                      <tr key={f.path}>
                        <td className="mono small-text">{f.path}</td>
                        <td className="mono small-text">#{f.source_seq}</td>
                        <td className="right mono small-text">{fmt(f.size)}</td>
                        <td className="mono small-text">{f.crc32}</td>
                        <td>{f.ok ? "✅" : "❌"}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              <div className="row" style={{ marginTop: 10 }}>
                <button className="small primary"
                        onClick={() => api.tgzDownload(sessionId, exportResult.export_id, exportResult.zip_name)
                          .catch((e) => showNotice("error", e.message))}>
                  下载 ZIP
                </button>
                <button className="small" onClick={() => registerExport(exportResult)}>
                  送入 ZIP 解压工作台（登记为新归档）
                </button>
              </div>
            </div>
          )}

          {session.exports.length > 0 && (
            <div style={{ marginTop: 14 }}>
              <h3 className="small-text" style={{ margin: "0 0 6px" }}>历史导出</h3>
              <table>
                <thead><tr><th>导出 ID</th><th>文件数</th><th className="right">ZIP 大小</th>
                <th className="right">解码字节</th><th></th></tr></thead>
                <tbody>
                  {session.exports.map((e) => (
                    <tr key={e.export_id}>
                      <td className="mono small-text">{e.export_id}</td>
                      <td className="small-text">{e.file_count} 文件 / {e.dir_count} 目录</td>
                      <td className="right mono small-text">{fmt(e.zip_size)}</td>
                      <td className="right mono small-text">{fmt(e.decoded_bytes)}</td>
                      <td className="right">
                        <button className="small"
                                onClick={() => api.tgzDownload(sessionId, e.export_id, e.zip_name)
                                  .catch((err) => showNotice("error", err.message))}>
                          下载
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      )}
    </div>
  );
}
