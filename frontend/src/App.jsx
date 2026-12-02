import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  api, clearToken, getToken, PHASE_LABELS, TRANSIENT_PHASES,
} from "./api.js";
import TgzPanel from "./TgzPanel.jsx";

const TERMINAL = new Set([
  "committed", "failed", "cancelled", "rolled_back", "needs_manual_recovery",
]);

function banner(kind, text) {
  if (!text) return null;
  return <div className={`banner ${kind}`}>{text}</div>;
}

function PhaseBadge({ phase }) {
  const cls =
    phase === "committed" ? "green"
    : phase === "failed" || phase === "needs_manual_recovery" ? "red"
    : phase === "rolled_back" || phase === "cancelled" ? "amber"
    : TRANSIENT_PHASES.has(phase) ? "blue" : "gray";
  return <span className={`badge ${cls}`}>{PHASE_LABELS[phase] || phase}</span>;
}

function ProgressBar({ value, max, danger }) {
  const pct = max > 0 ? Math.min(100, Math.round((value / max) * 100)) : 0;
  return (
    <div className="row">
      <div className="progress-wrap">
        <div className={`progress-bar ${danger ? "danger" : ""}`} style={{ width: `${pct}%` }} />
      </div>
      <span className="muted small-text nowrap">{value}/{max}</span>
    </div>
  );
}

function Login({ onLogin }) {
  const [username, setUsername] = useState("demo");
  const [password, setPassword] = useState("demo1234");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function submit(e) {
    e.preventDefault();
    setBusy(true);
    setError("");
    try {
      const r = await api.login(username, password);
      localStorage.setItem("zwb_token", r.token);
      onLogin(r.username);
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="login-wrap">
      <form className="card login-card" onSubmit={submit}>
        <h2><span className="step-no">🔐</span> 归档工作台登录</h2>
        {banner("error", error)}
        <label>用户名</label>
        <input value={username} onChange={(e) => setUsername(e.target.value)} />
        <label>密码</label>
        <input type="password" value={password}
               onChange={(e) => setPassword(e.target.value)} />
        <button className="primary" disabled={busy}>
          {busy ? "登录中…" : "登录"}
        </button>
        <p className="muted small-text" style={{ marginTop: 12 }}>
          演示账号：demo / demo1234
        </p>
      </form>
    </div>
  );
}

const BAD_KINDS = [
  ["encrypted", "加密 ZIP"], ["zip64", "ZIP64"], ["bzip2", "bzip2 压缩"],
  ["multivolume", "分卷 ZIP"], ["crc-tampered", "CRC 篡改"],
];
const SAMPLE_KINDS = [
  ["standard", "常规样本（含重名/stored/deflate）"],
  ["collision", "碰撞样本（大小写/文件-后代）"],
  ["unsafe", "危险路径样本"],
];

export default function App() {
  const [user, setUser] = useState(() => (getToken() ? "session" : ""));
  const [tab, setTab] = useState("zip");
  if (!user) return <Login onLogin={setUser} />;
  const logout = () => { clearToken(); setUser(""); };
  return (
    <div>
      <header className="app-header">
        <h1>🗜️ 归档工作台</h1>
        <div className="pill-group">
          <button className={tab === "zip" ? "active" : ""} onClick={() => setTab("zip")}>
            ZIP 解压工作台
          </button>
          <button className={tab === "tgz" ? "active" : ""} onClick={() => setTab("tgz")}>
            TAR.GZ 导入通道
          </button>
        </div>
        <div className="user">
          <span>{user}</span>
          <button className="small" onClick={logout}>退出登录</button>
        </div>
      </header>
      {tab === "zip"
        ? <Workbench />
        : <TgzPanel />}
    </div>
  );
}

function Workbench() {
  const [archives, setArchives] = useState([]);
  const [targets, setTargets] = useState([]);
  const [jobs, setJobs] = useState([]);
  const [archiveId, setArchiveId] = useState("");
  const [targetId, setTargetId] = useState("");
  const [targetTree, setTargetTree] = useState([]);
  const [jobId, setJobId] = useState("");
  const [job, setJob] = useState(null);
  const [notice, setNotice] = useState(null);
  const [selected, setSelected] = useState(new Set());
  const [decisions, setDecisions] = useState({});
  const [limits, setLimits] = useState({
    max_entries: 1000,
    max_bytes_per_item: 16 * 1024 * 1024,
    max_total_bytes: 64 * 1024 * 1024,
  });
  const [verifyResult, setVerifyResult] = useState(null);
  const [failAfter, setFailAfter] = useState(1);
  const [failRecovery, setFailRecovery] = useState(false);
  const uploadRef = useRef(null);

  const showNotice = useCallback((kind, text) => {
    setNotice({ kind, text });
    setTimeout(() => setNotice(null), 6000);
  }, []);

  const refreshAll = useCallback(async () => {
    const [a, t, j] = await Promise.all([api.archives(), api.targets(), api.jobs()]);
    setArchives(a);
    setTargets(t);
    setJobs(j);
  }, []);

  useEffect(() => { refreshAll().catch((e) => showNotice("error", e.message)); },
            [refreshAll, showNotice]);

  const archive = useMemo(
    () => archives.find((a) => a.archive_id === archiveId) || null,
    [archives, archiveId],
  );

  const refreshTree = useCallback(async (id) => {
    if (!id) return setTargetTree([]);
    const r = await api.targetTree(id);
    setTargetTree(r.tree);
  }, []);

  useEffect(() => { refreshTree(targetId).catch(() => {}); },
            [targetId, refreshTree, job?.phase]);

  // 作业轮询：瞬态阶段每 800ms 刷新
  useEffect(() => {
    if (!jobId) return;
    let timer = null;
    const tick = async () => {
      try {
        const j = await api.job(jobId);
        setJob(j);
        if (j.phase === "committed") {
          api.verify(jobId).then(setVerifyResult).catch(() => {});
        }
        if (!TERMINAL.has(j.phase)) {
          timer = setTimeout(tick, 800);
        }
      } catch (e) {
        showNotice("error", e.message);
      }
    };
    tick();
    return () => clearTimeout(timer);
  }, [jobId, showNotice]);

  // ---------- 样本与素材 ----------
  async function makeSample(kind) {
    try {
      await api.sampleArchive(kind);
      const r = await api.registerSample(kind);
      await refreshAll();
      setArchiveId(r.archive_id);
      showNotice("success", `样本 ${kind} 已生成并通过严格解析登记`);
    } catch (e) {
      showNotice("error", e.message);
    }
  }

  async function makeBad(kind) {
    try {
      await api.sampleBad(kind);
      const r = await api.registerBad(kind);
      showNotice("error", `意外：坏样本被接受：${JSON.stringify(r)}`);
    } catch (e) {
      showNotice("warn", `已按预期拒绝 ${kind}：${e.message}`);
    }
    refreshAll();
  }

  async function makeTargetSample() {
    const id = `target-${Date.now().toString(36)}`;
    try {
      const r = await api.sampleTarget(id);
      await refreshAll();
      setTargetId(id);
      setTargetTree(r.tree);
      showNotice("success", `隔离目标 ${id} 已生成（大文件+两个待覆盖小文件）`);
    } catch (e) {
      showNotice("error", e.message);
    }
  }

  async function createEmptyTarget() {
    const id = `empty-${Date.now().toString(36)}`;
    try {
      await api.createTarget(id);
      await refreshAll();
      setTargetId(id);
      showNotice("success", `空白目标 ${id} 已创建`);
    } catch (e) {
      showNotice("error", e.message);
    }
  }

  async function uploadFile(e) {
    const file = e.target.files?.[0];
    if (!file) return;
    try {
      const r = await api.upload(file);
      await refreshAll();
      setArchiveId(r.archive_id);
      showNotice("success", `上传成功，中央目录解析出 ${r.file_count} 个文件`);
    } catch (err) {
      showNotice("error", `归档被拒绝：${err.message}`);
    } finally {
      e.target.value = "";
    }
  }

  // ---------- 选择与决策 ----------
  function toggleSeq(seq) {
    const next = new Set(selected);
    if (next.has(seq)) next.delete(seq); else next.add(seq);
    setSelected(next);
  }

  function selectAll() {
    if (!archive) return;
    if (selected.size === archive.entries.length) setSelected(new Set());
    else setSelected(new Set(archive.entries.map((e) => e.seq)));
  }

  function setDecision(seq, patch) {
    setDecisions((prev) => ({
      ...prev,
      [seq]: { action: "overwrite", ...prev[seq], ...patch },
    }));
  }

  async function createJobAndPlan() {
    if (!archiveId || !targetId) {
      return showNotice("error", "请先选择归档与目标");
    }
    try {
      const j = await api.createJob(archiveId, targetId);
      setJobId(j.id);
      setVerifyResult(null);
      await doPlan(j.id);
      refreshAll();
    } catch (e) {
      showNotice("error", e.message);
    }
  }

  async function doPlan(id = jobId) {
    try {
      // 未显式设置动作的选中文件默认为覆盖；目录由后端按合并写入处理
      const merged = {};
      for (const e of archive?.entries || []) {
        if (!selected.has(e.seq) || e.is_dir) continue;
        merged[e.seq] = decisions[e.seq] || { action: "overwrite" };
      }
      const j = await api.plan(id, Array.from(selected), merged, limits);
      setJob(j);
      if (j.plan_json?.valid) showNotice("success", "整份映射校验通过，可以暂存");
      else showNotice("error", `映射校验未通过：${j.plan_json?.errors?.join("；")}`);
    } catch (e) {
      showNotice("error", e.message);
    }
  }

  async function stage() {
    try {
      await api.stage(jobId);
      showNotice("info", "暂存已开始：逐条解压并核验 CRC 与实际输出量");
    } catch (e) {
      showNotice("error", e.message);
    }
  }

  async function commit() {
    try {
      await api.commit(jobId);
      showNotice("info", "提交已开始：取得目标独占锁后按写前日志应用");
    } catch (e) {
      showNotice("error", e.message);
    }
  }

  async function cancel() {
    await api.cancel(jobId);
    showNotice("warn", "已登记取消请求；终态将在当前处理/恢复结束后给出");
  }

  async function armFailure() {
    await api.failInject(jobId, { after: Number(failAfter), fail_recovery: failRecovery });
    showNotice("warn", `故障注入已布置：第 ${failAfter} 次替换后中断`);
  }

  async function retryRecovery() {
    try {
      const j = await api.recover(jobId);
      setJob(j);
      showNotice("success", "重试恢复完成");
    } catch (e) {
      showNotice("error", e.message);
    }
  }

  async function runVerify() {
    try {
      setVerifyResult(await api.verify(jobId));
    } catch (e) {
      showNotice("error", e.message);
    }
  }

  const planItems = job?.plan_json?.items || [];
  const progress = job?.progress_json || {};
  const busy = job && !TERMINAL.has(job.phase);

  return (
    <div className="layout">
        {notice && banner(notice.kind, notice.text)}

        <section className="card">
          <h2><span className="step-no">1</span>素材准备（全部生成在应用受管目录）</h2>
          <div className="row">
            {SAMPLE_KINDS.map(([k, label]) => (
              <button key={k} className="small" onClick={() => makeSample(k)}>生成{label}</button>
            ))}
            <span className="spacer" />
            <input ref={uploadRef} type="file" accept=".zip" hidden onChange={uploadFile} />
            <button className="small primary" onClick={() => uploadRef.current?.click()}>
              上传自己的 ZIP
            </button>
          </div>
          <div className="row" style={{ marginTop: 10 }}>
            <span className="muted small-text">明确拒绝样本：</span>
            {BAD_KINDS.map(([k, label]) => (
              <button key={k} className="small danger" onClick={() => makeBad(k)}>{label}</button>
            ))}
          </div>
          <div className="row" style={{ marginTop: 10 }}>
            <button className="small" onClick={makeTargetSample}>生成隔离目标样本</button>
            <button className="small" onClick={createEmptyTarget}>新建空白目标</button>
          </div>
        </section>

        <section className="card">
          <h2><span className="step-no">2</span>归档浏览（序号是唯一身份，重名不靠文件名区分）</h2>
          <div className="row" style={{ marginBottom: 10 }}>
            <select value={archiveId} onChange={(e) => { setArchiveId(e.target.value); setSelected(new Set()); }}>
              <option value="">— 选择归档 —</option>
              {archives.map((a) => (
                <option key={a.archive_id} value={a.archive_id}>
                  {a.filename} ({a.archive_id}){a.rejected ? ` [已拒绝: ${a.error}]` : ""}
                </option>
              ))}
            </select>
            {archive && (
              <span className="muted small-text">
                文件 {archive.file_count} · 目录 {archive.dir_count} ·
                声明总展开 {archive.total_declared_uncompressed.toLocaleString()} 字节
              </span>
            )}
          </div>
          {archive && !archive.rejected && (
            <div className="scroll-box">
              <table>
                <thead>
                  <tr>
                    <th className="nowrap">
                      <input type="checkbox"
                             checked={selected.size === archive.entries.length && archive.entries.length > 0}
                             onChange={selectAll} />
                    </th>
                    <th>序号</th><th>原始名称</th><th>类型</th><th>压缩方式</th>
                    <th className="right">压缩/声明大小</th><th>CRC32</th><th>标志位</th>
                  </tr>
                </thead>
                <tbody>
                  {archive.entries.map((e) => (
                    <tr key={e.seq}>
                      <td><input type="checkbox" checked={selected.has(e.seq)}
                                 onChange={() => toggleSeq(e.seq)} /></td>
                      <td className="tag-seq">#{e.seq}</td>
                      <td className="mono small-text">{e.name}</td>
                      <td>{e.is_dir ? <span className="badge gray">目录</span>
                                     : <span className="badge blue">文件</span>}</td>
                      <td>{e.method}</td>
                      <td className="right mono small-text">
                        {e.compressed_size.toLocaleString()} / {e.uncompressed_size.toLocaleString()}
                      </td>
                      <td className="mono small-text">{e.crc32}</td>
                      <td className="muted small-text">{e.flags}（{e.encrypted ? "加密" : "未加密"}）</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          <p className="muted small-text" style={{ marginTop: 8 }}>
            勾选目录会在后端递归纳入其全部成员；同名条目以 #序号 区分。
          </p>
        </section>

        <section className="card">
          <h2><span className="step-no">3</span>目标与映射规划（先整份校验，再允许提交）</h2>
          <div className="row" style={{ marginBottom: 12 }}>
            <select value={targetId} onChange={(e) => setTargetId(e.target.value)}>
              <option value="">— 选择目标 —</option>
              {targets.map((t) => <option key={t.target_id} value={t.target_id}>{t.target_id}</option>)}
            </select>
            <button className="primary small"
                    disabled={!archiveId || !targetId || selected.size === 0}
                    onClick={createJobAndPlan}>
              {jobId ? "重新规划" : "创建作业并规划"}
            </button>
            <span className="muted small-text">已选 {selected.size} 个条目（目录递归展开）</span>
          </div>

          <div className="limits-grid" style={{ marginBottom: 12 }}>
            <label>条目数限额
              <input type="number" value={limits.max_entries}
                     onChange={(e) => setLimits({ ...limits, max_entries: Number(e.target.value) })} />
            </label>
            <label>单项展开限额（字节，按实际输出）
              <input type="number" value={limits.max_bytes_per_item}
                     onChange={(e) => setLimits({ ...limits, max_bytes_per_item: Number(e.target.value) })} />
            </label>
            <label>总展开限额（字节，按实际输出）
              <input type="number" value={limits.max_total_bytes}
                     onChange={(e) => setLimits({ ...limits, max_total_bytes: Number(e.target.value) })} />
            </label>
          </div>

          {archive && selected.size > 0 && (
            <div className="scroll-box">
              <table>
                <thead>
                  <tr><th>序号</th><th>源名称</th><th>动作</th><th>改名后相对路径</th><th>冲突/提示</th></tr>
                </thead>
                <tbody>
                  {archive.entries.filter((e) => selected.has(e.seq)).map((e) => {
                    const d = decisions[e.seq] || { action: "overwrite" };
                    return (
                      <tr key={e.seq}>
                        <td className="tag-seq">#{e.seq}</td>
                        <td className="mono small-text">{e.name}</td>
                        <td>
                          {e.is_dir ? <span className="badge gray">目录（随文件创建）</span> : (
                            <select value={d.action || "overwrite"}
                                    onChange={(ev) => setDecision(e.seq, { action: ev.target.value })}>
                              <option value="skip">跳过</option>
                              <option value="overwrite">覆盖</option>
                              <option value="rename">改名</option>
                            </select>
                          )}
                        </td>
                        <td>
                          {d.action === "rename" && !e.is_dir ? (
                            <input className="mono" style={{ width: 260 }}
                                   placeholder="例如 renamed/x.txt"
                                   value={d.rename_to || ""}
                                   onChange={(ev) => setDecision(e.seq, { rename_to: ev.target.value })} />
                          ) : <span className="muted small-text mono">{e.name.replace(/\/$/, "")}</span>}
                        </td>
                        <td className="small-text">
                          {planItems.find((p) => p.seq === e.seq)?.conflicts?.length ? (
                            <ul className="conflict-list">
                              {planItems.find((p) => p.seq === e.seq).conflicts.map((c, i) => <li key={i}>{c}</li>)}
                            </ul>
                          ) : <span className="muted">—</span>}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}

          {job?.plan_json && (
            <div style={{ marginTop: 12 }}>
              {job.plan_json.valid
                ? banner("success",
                    `映射有效：${job.plan_json.total_files} 个文件，声明合计 ${
                      job.plan_json.total_bytes.toLocaleString()} 字节；` +
                    `映射内碰撞 ${job.plan_json.collision_count} 处，目标已存在冲突 ${
                      job.plan_json.existing_conflict_count} 处`)
                : banner("error", `整份映射校验失败：\n${job.plan_json.errors.join("\n")}`)}
            </div>
          )}

          <h3 className="small-text" style={{ margin: "14px 0 6px" }}>目标现状（lstat 扫描，不跟随符号链接）</h3>
          <div className="scroll-box" style={{ maxHeight: 200 }}>
            <table>
              <thead><tr><th>相对路径</th><th>类型</th><th className="right">大小</th></tr></thead>
              <tbody>
                {targetTree.map((n) => (
                  <tr key={n.rel_path}>
                    <td className="mono small-text">{n.rel_path}</td>
                    <td>
                      <span className={`badge ${n.type === "symlink" ? "red" : n.type === "dir" ? "gray" : "blue"}`}>
                        {n.type}
                      </span>
                    </td>
                    <td className="right mono small-text">{n.size.toLocaleString()}</td>
                  </tr>
                ))}
                {targetTree.length === 0 && <tr><td colSpan={3} className="muted">空目录</td></tr>}
              </tbody>
            </table>
          </div>
        </section>

        {job && (
          <section className="card">
            <h2><span className="step-no">4</span>暂存校验与逐步提交</h2>
            <dl className="kv">
              <dt>作业 ID</dt><dd className="mono">{job.id}</dd>
              <dt>当前阶段</dt><dd><PhaseBadge phase={job.phase} />
                {job.cancel_requested && <span className="badge amber" style={{ marginLeft: 8 }}>取消请求已登记</span>}
              </dd>
              <dt>进度</dt>
              <dd>
                {progress.phase === "applying" || progress.phase === "committed" ? (
                  <ProgressBar value={progress.placed ?? 0} max={progress.total ?? 0}
                               danger={job.phase === "failed"} />
                ) : progress.phase === "staging" ? (
                  <ProgressBar value={progress.done ?? 0} max={progress.total ?? 0} />
                ) : <span className="muted small-text">{progress.message || progress.phase || "—"}</span>}
              </dd>
              {progress.backup_bytes !== undefined && (
                <><dt>备份复制字节</dt><dd className="mono">{progress.backup_bytes.toLocaleString()}</dd></>
              )}
              {progress.error && <><dt>错误</dt><dd style={{ color: "var(--danger)" }}>{progress.error}</dd></>}
            </dl>

            <div className="row" style={{ margin: "12px 0" }}>
              <button className="primary" disabled={!job.plan_json?.valid || busy} onClick={stage}>
                ① 暂存（CRC/实际输出量核验）
              </button>
              <button className="primary" disabled={job.phase !== "staged"} onClick={commit}>
                ③ 正式提交
              </button>
              <button className="danger" disabled={!busy} onClick={cancel}>登记取消请求</button>
              <span className="spacer" />
            </div>

            <div className="row" style={{ background: "#fffbeb", padding: 10, borderRadius: 8, border: "1px solid #fde68a" }}>
              <strong className="small-text">故障注入（演练）：</strong>
              <label className="small-text">第
                <input type="number" min={1} value={failAfter} style={{ width: 80, margin: "0 6px" }}
                       onChange={(e) => setFailAfter(e.target.value)} />
                次替换后中断
              </label>
              <label className="small-text">
                <input type="checkbox" checked={failRecovery}
                       onChange={(e) => setFailRecovery(e.target.checked)} />
                同时模拟恢复过程失败
              </label>
              <button className="small danger" disabled={!["staged", "failed", "rolled_back",
                "needs_manual_recovery", "planned"].includes(job.phase)} onClick={armFailure}>
                布置注入
              </button>
              {job.phase === "needs_manual_recovery" && (
                <button className="small" onClick={retryRecovery}>解除注入并重试恢复</button>
              )}
              {job.phase === "committed" && (
                <button className="small" onClick={runVerify}>按清单核验实际目标</button>
              )}
            </div>

            {job.phase === "needs_manual_recovery" && banner("error",
              `恢复本身失败，备份已保留（${progress.backup_bytes_kept ?? 0} 字节），标记待人工恢复，不假报回滚。\n` +
              `原因：${(progress.recovery_errors || []).join("；")}`)}
            {job.phase === "rolled_back" && banner("warn",
              `已按写前日志反向恢复 ${progress.restored?.length ?? 0} 项，可重新暂存后再次提交。`)}
            {job.phase === "committed" && banner("success",
              `提交成功：${progress.placed}/${progress.total} 个文件落位并核验通过，备份已清理。`)}

            {verifyResult && (
              <div style={{ marginTop: 12 }}>
                <h3 className="small-text">实际目标核验清单（不只看任务状态）</h3>
                <div className="scroll-box" style={{ maxHeight: 220 }}>
                  <table>
                    <thead><tr><th>相对路径</th><th>存在</th><th>非链接</th><th>大小</th><th>CRC</th>
                    <th className="right">实际字节</th></tr></thead>
                    <tbody>
                      {verifyResult.checks?.map((c) => (
                        <tr key={c.rel_path}>
                          <td className="mono small-text">{c.rel_path}</td>
                          <td>{c.exists ? "✅" : "❌"}</td>
                          <td>{!c.is_symlink ? "✅" : "❌"}</td>
                          <td>{c.size_ok ? "✅" : "❌"}</td>
                          <td>{c.crc_ok ? "✅" : "❌"}</td>
                          <td className="right mono small-text">{c.actual_size.toLocaleString()}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            )}

            <h3 className="small-text" style={{ margin: "14px 0 6px" }}>作业事件（持久）</h3>
            <div className="events">
              {job.events?.map((ev) => (
                <div key={ev.id} className={`ev-${ev.level}`}>
                  [{ev.phase}] {ev.message}
                </div>
              ))}
            </div>
          </section>
        )}

        <section className="card">
          <h2><span className="step-no">5</span>作业列表（重启后按 SQLite + 日志恢复）</h2>
          <table>
            <thead><tr><th>作业</th><th>归档</th><th>目标</th><th>阶段</th><th>取消请求</th><th></th></tr></thead>
            <tbody>
              {jobs.map((j) => (
                <tr key={j.id}>
                  <td className="mono small-text">{j.id}</td>
                  <td className="small-text">{j.archive_id}</td>
                  <td className="small-text">{j.target_id}</td>
                  <td><PhaseBadge phase={j.phase} /></td>
                  <td>{j.cancel_requested ? "是" : "否"}</td>
                  <td className="right">
                    <button className="small" onClick={() => { setJobId(j.id); setJob(j); }}>查看</button>
                  </td>
                </tr>
              ))}
              {jobs.length === 0 && <tr><td colSpan={6} className="muted">暂无作业</td></tr>}
            </tbody>
          </table>
        </section>
    </div>
  );
}
