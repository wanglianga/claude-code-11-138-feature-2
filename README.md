# 归档浏览与解压工作台

一个把素材归档 **先看清楚、再安全放进已有工程目录** 的全栈工作台。
技术栈：React 18 + Vite（前端）、Python 3.12 + FastAPI（后端）、SQLite（WAL 持久化）、
应用独占管理的本地目录（归档库 / 隔离目标 / 作业暂存与备份 / 导入会话）。

两条相互独立的通道：

1. **ZIP 解压工作台**：严格解析 ZIP → 规划映射 → 暂存 → 按写前日志提交进隔离目标；
2. **TAR.GZ 导入通道**（本迭代新增）：严格扫描 gzip+USTAR → 范围索引浏览/跳看
   → 把选中的逻辑路径导出为 ZIP（硬链接物化为普通文件），可直接送入 ZIP 通道。

所有文件操作只发生在应用工作区（默认 `/data/workspace`，本地开发为 `backend/.dev-data/workspace`），
应用假定没有外部进程并发修改受管目录；应用内部用目标级 `flock` 独占锁保证同一目标
同一时刻只允许一个提交。

---

## 1. 一键启动（Docker Compose）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

- 前端构建产物由后端在同一端口静态托管，应用根路径即工作台页面。
- 持久化数据位于命名卷 `workbench-data`（容器内 `/data/workspace`）。
- 健康检查：`GET /api/health`。
- FastAPI 自带的 OpenAPI/Swagger 在 `http://localhost:8000/docs`（本项目为全栈应用，
  按任务约定不强制要求 Swagger UI，但该地址可直接使用）。

### 测试账号

| 用户名 | 密码 |
| --- | --- |
| `demo` | `demo1234` |

可用环境变量 `APP_DEMO_USER` / `APP_DEMO_PASSWORD` 覆盖。

---

## 2. 本地开发启动（不用 Docker）

需要 Python 3.12 与 Node 22。

### 后端

```bash
cd backend
/opt/python-3.12/bin/python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
APP_WORKSPACE=$(pwd)/.dev-data/workspace \
APP_STATIC_DIR=../frontend/dist \
.venv/bin/uvicorn app.main:app --reload --port 8000
```

### 前端（热更新开发服务器，自动代理 /api 到 8000）

```bash
cd frontend
/opt/node-22/bin/npm install --cache .npm-cache --registry=https://registry.npmmirror.com
/opt/node-22/bin/npm run dev --cache .npm-cache
# 打开 http://localhost:5173
```

生产构建：`npm run build`，产物在 `frontend/dist`，后端会从 `APP_STATIC_DIR` 托管它。

---

## 3. 验证方式

### 3.1 后端单元/集成测试（94 个）

```bash
cd backend
.venv/bin/pytest
```

ZIP 通道覆盖：严格中央目录解析与坏格式拒绝、路径安全规则、NFC+casefold 碰撞、
文件-后代冲突、递归选择、限额（条目数/单项/总量，按实际输出计数）、CRC 篡改、
故障注入回滚、进程重启恢复、恢复失败转待人工恢复、目标独占锁、重复提交、
符号链接拒绝、提交中取消、FastAPI 鉴权与完整接口生命周期。

TAR.GZ 通道覆盖：截断 gzip（缺尾校验）、gzip trailer CRC 篡改、TAR 头校验和错误、
填充边界错位、载荷里藏合法头块（不得被当作成员）、缺结束零块、结束后非零数据、
尾随垃圾、base-256 扩展、GNU magic 变体、符号链接/pax 扩展/非 UTF-8 路径/绝对路径/
可移植口径重复路径的明确拒绝；前向/多级硬链接解析、环路/缺失/指向目录列明；
预览缓存命中与解码字节指标、别名回到同一内容源、别名选中但目标未选的导出物化、
坏链接导出 422、路径冲突拒绝、源包更换失效与重扫、取消只删临时资源、导出重读核验。

### 3.2 端到端验证脚本（114 项检查，真实 HTTP + 真实进程重启）

```bash
# 先构建前端，再执行（脚本会自行拉起/杀掉 uvicorn）
cd frontend && /opt/node-22/bin/npm run build --cache .npm-cache && cd ..
backend/.venv/bin/python e2e/run_e2e.py
```

脚本实际验证了本任务的关键链路：

1. 登录鉴权、静态页面托管；
2. 样本 ZIP 严格解析（重名条目按序号区分、stored/deflate 并存）；
3. 加密 / ZIP64 / bzip2 / 分卷归档被**明确拒绝**（HTTP 422，含原因）；
4. 隔离目标样本（未改大文件 `big/unchanged.bin` + 两个待覆盖小文件 `cfg/a.ini`、`cfg/b.ini`）；
5. 整份映射校验 → 暂存（CRC + 实际输出量 + 限额）；
6. 在第 7 次落位（首次覆盖 `cfg/a.ini`）注入失败，并模拟**恢复过程本身失败**：
   作业进入 `needs_manual_recovery`，备份保留、字节数有记录，不假报已回滚；
7. **SIGTERM 杀掉服务再启动**：SQLite + 写前日志让作业保持待恢复状态，备份仍完好；
8. 解除注入后重试恢复：`a.ini` 原内容字节级还原、`b.ini` 与大文件从未被改动、
   新建目录被撤销；
9. 重新暂存并正式提交，按清单对**实际目标**逐项核验（存在性、非符号链接、大小、CRC32）；
10. 重复提交返回 409，不产生第二份覆盖；取消请求只登记，终态在处理/恢复结束后给出；
11. **TAR.GZ 通道**：标准样包索引（13 成员/5 硬链接）、前向与多级链接解析链、
    头尾往返预览的解码字节与缓存命中、别名回到同一内容源且内容一致、
    9 类坏样本全部 422、载荷假头不被误认、坏链接列明且导出 422、
    别名选中但目标未选时导出 ZIP 仍含目标内容（下载产物用 zipfile 独立复核）、
    导出 ZIP 登记进 ZIP 通道、源包更换失效→重扫恢复、取消只删临时资源保留受管原包。

> 本 README 只声明上述实际执行过的验证。当前沙箱未安装 Docker 守护进程，
> 因此 `docker compose build` 未在本环境实跑，Dockerfile/Compose 已按多阶段构建配置交付。

### 3.3 手工演练路径（界面）

**ZIP 通道**（页签「ZIP 解压工作台」）：

1. 用 `demo / demo1234` 登录；
2. 点「生成常规样本」与「生成隔离目标样本」；
3. 在归档表勾选条目（勾选目录会递归纳入），表中 `dup.txt` 出现两次、以 `#3`/`#4` 区分；
4. 给第二个 `dup.txt` 选择「改名」填入 `renamed/dup-4.txt`，设置限额后「创建作业并规划」；
5. 观察映射冲突提示与目标树，依次执行「暂存」→ 布置故障注入（第 7 次替换后中断，
   可勾选模拟恢复失败）→「正式提交」；
6. 观察回滚/待恢复状态、事件流与备份字节；解除后重试恢复，再重新暂存提交；
7. 提交成功后点「按清单核验实际目标」查看逐项 ✅。

**TAR.GZ 通道**（页签「TAR.GZ 导入通道」）：

1. 点「生成标准样包」：头尾成员被两个大文件隔开，含前向/多级硬链接；
2. 交替点 `head/first.txt`、`tail/last.txt` 与别名 `alias/to-head.txt` 的「预览」：
   观察「本次解码字节」（跳尾部要重放解码大片前缀）、「当前暂存」与缓存命中，
   别名预览回到同一内容源；成员状态从「已索引」变为「内容已核」；
3. 点各个红色坏样本按钮，观察 422 与具体拒绝原因（截断 gzip、坏 TAR 头、
   填充边界、符号链接、pax、非 UTF-8 等）；
4. 生成「坏链接样包」：成员表列出环路/缺失/指向目录的「链接未决」项，
   勾选 `loop/x.txt` 导出被整体拒绝并逐条列明；只勾 `ok/alias.txt` 导出成功；
5. 回到标准样包，只勾选两个别名（不选目标文件）导出 ZIP：产物中每条逻辑路径
   都是普通文件、内容与目标一致；可「下载 ZIP」或「送入 ZIP 解压工作台」继续；
6. 在「取消会话」后确认临时资源被清理、受管原包仍保留在归档库。

---

## 4. 功能与安全设计要点

### 4.1 严格 ZIP 支持面（`app/zipreader.py`）

手工解析 EOCD 与完整中央目录，并交叉校验每个本地文件头：

- **支持**：单卷、未加密、非 ZIP64、压缩方式仅 stored(0)/deflate(8) 的常规文件与目录；
- **明确拒绝**：加密条目、ZIP64（定位器/占位字段/扩展头）、分卷多磁盘、
  其他压缩方式（如 bzip2）、符号链接与特殊 inode 节点、截断/尾随异常/非 ZIP 文件；
- 条目唯一身份是中央目录**序号 seq**，文件名允许重复，绝不以文件名作唯一键；
- 展示原始名称、压缩方式、声明压缩/展开大小、CRC32、标志位、Unix 模式位。

### 4.2 可移植路径口径（`app/paths.py`）

- 碰撞身份：`unicodedata.normalize("NFC", 路径).casefold()`，不依赖底层文件系统大小写敏感性；
- 拒绝：绝对路径与驱动器号、反斜杠、空/`.`/`..` 分量、控制字符（含 NUL/DEL）、
  Windows 保留设备名（`NUL`、`COM1`、`LPT9`，含 `NUL.txt` 形式）、分量首尾空格、
  分量末尾点；
- 所有目标路径拼接后再次 `resolve()` 确认未逃逸受管根目录；
- 文件与其后代路径同时存在（如 `dir` 是文件又要写 `dir/child`）按冲突拒绝；
- 目标树扫描与提交前检查均使用 `lstat` 语义，**符号链接/重解析点只记录不跟随**，
  归档中的链接/特殊节点在解析阶段即被拒绝。

### 4.3 先整份校验、再逐条暂存（`app/planner.py` / `app/staging.py`）

- 规划阶段为每个文件确定 `skip / overwrite / rename` 与最终相对路径，整份映射
  存在任何错误即 `valid=false`，不能进入暂存；
- 暂存目录为作业独占：流式解压（64 KiB 分块），**按实际输出字节**强制三项限额
  （条目数、单项展开、总展开），声明大小只做初筛、不被信任（防压缩炸弹/篡改声明）；
- 每个条目落盘后核对实际大小与 CRC32，失败立即中止并报错，任务进入 `failed`，
  不会显示“已完成”。

### 4.4 提交策略：写前恢复日志（`app/journal.py`）

题目给出两种方案，本实现选择**写前恢复日志（journal）**：

- 相比影子树：不必复制未改动的大文件；代价是需要为每个覆盖/新建文件与新目录
  记录意图、备份与恢复次序；
- 每条变更先 `fsync` 追加 `intended` 日志，再动文件系统，完成后追加 `done`；
- 覆盖：先把原文件流式复制到作业 `backup/` 并 fsync，再用临时文件 + `os.replace`
  原子落位；新建：同样临时文件 + 原子替换；新目录：先记意图再 `mkdir`；
- 恢复按日志**反向次序**执行：覆盖项用备份原子还原、新建项删除、新目录仅在空时移除；
- 恢复本身任何一步失败：保留全部备份，作业标记 `needs_manual_recovery`，
  **绝不假报已回滚**；界面与 API 均显示待恢复原因与保留字节，可在排除原因后
  调用 `/api/jobs/{id}/recover` 重试；
- 成功提交并核验通过后才清理备份。

### 4.5 独占、取消与终态语义

- 目标级 `flock` 独占锁：两个作业争同一目标时只有一个能进入提交，另一个立即失败且
  不会触碰目标；已提交作业再次提交返回 409（重复点击不产生第二份覆盖）；
- 取消只是**登记请求**（持久化到 SQLite）：暂存/应用循环观察到请求后停止，
  已应用的部分走完日志恢复，**恢复结束后才给出 `cancelled` 终态**；
- 作业状态机：
  `draft → planning → staging → staged → applying → verifying → committed`，
  异常分支为 `failed / rolled_back / cancelled / needs_manual_recovery`；
- 进程重开：启动时扫描 SQLite，配合写前日志恢复未完成提交；`staging` 中断标记为
  失败可重新发起；待人工恢复状态在重启后原样保持。

### 4.6 界面联动

条目表（序号/原始名/压缩方式/声明大小/CRC/标志位）、递归选择、映射动作与冲突列表、
三项限额、目标树（标注 symlink）、暂存与提交的逐步进度条、备份复制字节、
持久事件流、故障注入面板、恢复与按清单核验结果，全部通过作业轮询实时联动。

### 4.7 TAR.GZ 导入通道（`app/tgzreader.py` / `app/tgzstore.py`）

**严格支持面**（其余一律 422 并给出具体原因）：

- 单个 gzip 成员包裹的 POSIX USTAR（magic `ustar\0` + version `00`）；
- 成员类型仅普通文件(`0`/NUL)、目录(`5`)、硬链接(`1`)；
  符号链接、字符/块设备、FIFO、pax 扩展头、GNU 长名/sparse 等扩展明确不支持；
- 路径字段（name/prefix/linkname）按**严格 UTF-8** 解释，不用系统默认编码；
- 只接收**唯一的可移植相对路径**（NFC+casefold 口径下重复即整包拒绝），
  路径安全规则与 ZIP 通道共用同一套 `app/paths.py`。

**扫描校验**：gzip 流必须完整结束且 trailer CRC32/ISIZE 校验通过、尾校验后无多余
数据；每个 TAR 头先核校验和再解释字段；内容/补齐严格按 512 块边界跳过——载荷里
偶然像头的字节（哪怕校验和都合法）只会被当载荷跳过；结束标志为两个全零块，
其后只允许全零填充。

**链接图**：硬链接目标按归档根解释，可经多级链接到普通文件；扫描完成后统一解析，
因此**前向目标**（稍后才出现的成员）自然支持。缺失、环路、最终指向目录的链接
被列明为「不能物化」，前端标记「链接未决」，绝不静默跳过或当成空文件。

**预览组织（范围索引 + 有界缓存）**：题目允许「首次全展开暂存」或「只存范围索引」
二选一，本实现选择后者——扫描只记录成员在未压缩流中的偏移范围与链接图；
预览时从 gzip 源重放解码到目标范围（`zlib` 的 `max_length` 精确停在范围末尾），
命中内容源写入有界 LRU 缓存（默认 8 项 / 32 MiB，可用
`APP_TGZ_CACHE_ENTRIES` / `APP_TGZ_CACHE_BYTES` 调整）。

- 取舍：比全量暂存少占磁盘副本，但前后往返预览可能重复解码大片 gzip 前缀；
- 界面如实显示**每次预览解码的字节**（含跳过前缀，不把源包大小当已读内容）与
  **当前暂存字节**（缓存实际占用）；硬链接别名与目标共用同一内容源，命中同一缓存项；
- 成员状态三态：**已索引**（扫描完成）/ **内容已核**（内容实际解码并核对过大小）/
  **链接未决**（坏链接，附原因）。

**导出 ZIP**：发布前完成全部所选文件的解析与路径冲突检查（可移植键重复、
文件-后代冲突、坏链接逐条列明，整体 422，不用空文件蒙混）；然后**单趟顺序解码**
把所需内容源落 spool，每条逻辑路径（含别名）以**普通文件**写入 ZIP；
最后用本应用的严格 ZIP 解析器**重新读出各路径**，与内容源的实际大小/CRC32
逐一比对，全部一致才交付。别名选中但目标未选时，内容仍来自目标范围，
目标路径本身不进产物。

**失效与取消**：会话绑定源包指纹（大小/mtime/inode），更换源包即失效，
预览/导出返回 409，需「重新扫描」重建索引与缓存；「取消会话」只删除本次临时
资源（索引/缓存/导出产物），受管原包保留在 `tgz_archives/`。

---

## 5. 目录结构

```
.
├── backend/
│   ├── app/
│   │   ├── main.py        # FastAPI 路由、鉴权中间件、静态托管（含 tgz 通道端点）
│   │   ├── manager.py     # ZIP 作业生命周期编排、后台线程、启动恢复
│   │   ├── zipreader.py   # 严格中央目录/本地头解析与 CRC 校验
│   │   ├── tgzreader.py   # 严格 gzip+USTAR 扫描：范围索引 + 链接图（本迭代新增）
│   │   ├── tgzstore.py    # tgz 会话/预览缓存/单趟解码导出 ZIP/失效与取消（新增）
│   │   ├── samples_tgz.py # tgz 标准/坏链接/各类坏格式样本构造（新增）
│   │   ├── paths.py       # 路径安全与 NFC+casefold 碰撞口径
│   │   ├── planner.py     # 递归选择与整份映射规划
│   │   ├── staging.py     # 流式暂存、实际输出限额、CRC
│   │   ├── journal.py     # 写前恢复日志、回滚、目标核验
│   │   ├── target.py      # lstat 目标树与 flock 独占锁
│   │   ├── db.py          # SQLite(WAL) 持久层
│   │   └── samples.py     # 可生成的 ZIP / 隔离目标 / 坏格式样本
│   ├── tests/             # pytest 94 个
│   └── requirements.txt
├── frontend/
│   ├── src/               # React 工作台（App.jsx / TgzPanel.jsx / api.js / styles.css）
│   ├── package.json
│   └── vite.config.js
├── e2e/run_e2e.py         # 真实 HTTP + 进程重启的端到端脚本（114 项检查）
├── Dockerfile             # 前端构建 + 后端运行多阶段镜像
└── docker-compose.yml
```

## 6. 主要 API 摘要

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/auth/login` | 演示账号登录，返回 Bearer Token |
| POST | `/api/samples/archive?kind=` | 生成 standard/collision/unsafe 样本 ZIP |
| POST | `/api/samples/bad-archive?kind=` | 生成 encrypted/zip64/bzip2/multivolume/crc-tampered 坏样本 |
| POST | `/api/samples/target` | 生成隔离目标（大文件+两个待覆盖小文件） |
| POST | `/api/archives/upload` | 上传 ZIP，注册时即做严格解析（不合格 422） |
| GET | `/api/archives/{id}` | 中央目录条目视图（seq/名称/方式/大小/CRC） |
| GET | `/api/targets/{id}/tree` | lstat 目标树（不跟随符号链接） |
| POST | `/api/jobs/{id}/plan` | 提交选择、动作、限额，返回整份映射校验结果 |
| POST | `/api/jobs/{id}/stage` | 后台暂存（CRC/实际输出量/限额） |
| POST | `/api/jobs/{id}/fail-inject` | 布置故障注入（第 N 次替换后中断/模拟恢复失败） |
| POST | `/api/jobs/{id}/commit` | 取独占锁并按写前日志正式提交 |
| POST | `/api/jobs/{id}/cancel` | 只登记取消请求 |
| POST | `/api/jobs/{id}/recover` | 待人工恢复后的重试恢复 |
| GET | `/api/jobs/{id}/verify` | 按清单核验实际目标（存在/类型/大小/CRC） |
| POST | `/api/tgz/upload` | 上传 tar.gz，注册时即严格扫描（不合格 422） |
| POST | `/api/tgz/samples/{kind}` | 生成并导入 tgz 样本（standard/embedded-header/bad-links + 9 类坏样本） |
| GET | `/api/tgz/sessions` | 导入会话列表（含失效标记） |
| GET | `/api/tgz/{id}` | 会话详情：成员/解析链/状态/指标/不能物化清单 |
| POST | `/api/tgz/{id}/preview` | 预览成员：重放解码到范围，返回内容与解码/暂存指标 |
| POST | `/api/tgz/{id}/export` | 导出选中为 ZIP（发布前检查，坏链接 422 列明） |
| GET | `/api/tgz/{id}/exports/{eid}/download` | 下载导出的 ZIP |
| POST | `/api/tgz/{id}/exports/{eid}/register` | 把导出 ZIP 登记进 ZIP 通道 |
| POST | `/api/tgz/{id}/rescan` | 源包更换后重新扫描，重建索引与缓存 |
| POST | `/api/tgz/{id}/cache/clear` | 清空预览缓存（暂存归零，累计指标保留） |
| DELETE | `/api/tgz/{id}` | 取消会话：只删临时资源，保留受管原包 |
