# vendor/

本目录是**上游 SDK 的 git subtree 镜像**（`--squash`），随本仓分发：

| 目录 | 上游 | 供应分支 |
|---|---|---|
| `weflow_sdk` | weflow-server `clients/python/src/weflow_sdk` | `sdk-dist` |
| `qqflow_sdk` | qqflow-server `clients/python/src/qqflow_sdk` | `sdk-dist` |

## 纪律：vendor 内禁止任何本地修改

本目录内容是上游的纯镜像。**补丁一律先落在上游仓，再经 `scripts/sync_vendor.ps1` 同步进来**；
直接改这里的文件会在下次同步时产生冲突、需要人工解决（不是自动丢弃，也不是静默接受）——
这是有意的：静默分叉比构建失败贵得多。

## 同步流程

同步分两步：上游重建供应分支并推送，briefdesk 侧再拉取镜像。

```powershell
# 首次在本机登记上游 remote（占位符替换为本机上游仓路径或远端 URL；
# 单分支追踪 sdk-dist 且禁用 tag 跟随，防止上游 tag 渗入本仓）：
git remote add --no-tags -t sdk-dist weflow-upstream <path-to-weflow-server>
git remote add --no-tags -t sdk-dist qqflow-upstream <path-to-qqflow-server>

# 上游侧（weflow-server / qqflow-server）：SDK 变更提交推送后，重建供应分支。
# 本地分支必须一起更新：下游按路径 fetch 的是分支本身，只推 origin 会让下游继续拿到旧镜像。
git subtree split -P clients/python/src/weflow_sdk -b sdk-dist-new
git branch -f sdk-dist sdk-dist-new
git branch -D sdk-dist-new
git push origin sdk-dist --force-with-lease
# qqflow 同构

# briefdesk 侧：拉取同步
powershell -File scripts/sync_vendor.ps1
```

同步脚本按顺序执行以下步骤：

1. 校验两个上游 remote 已配置，自动锁定 `tagOpt = --no-tags`，并在 `fetch` 缺失或为默认通配时收窄为 `sdk-dist`。
2. 以 `git fetch --no-tags` 拉取 `sdk-dist` 并 `subtree pull` 两个镜像。
3. 从 merge 提交的**第二父**解析 squash 标记并打印可直接粘贴的同步记录行；merge 提交自身标题只写 `Merge commit … as …`，解析不到时打印两方正文并响亮报错。
4. 执行 import 冒烟（解释器取 `$env:PYTHON`，未设时用 `python`）。

请勿对上游 remote 手动执行 `git fetch --tags`（CLI 的 `--tags` 优先级高于 `tagOpt`，会把上游版本标签拉进本仓）。

## 同步记录

记录按时间顺序保留每次同步的两仓 commit 与上游改动，供对账与回溯。

- 初始挂载：weflow `sdk-dist`（55cb066，源自 weflow-server master `d8d191b`）、qqflow `sdk-dist`（fdc3f0c，源自 qqflow-server master `a4f0d0e`）。
- 生成层去空白同步：weflow `sdk-dist`（`04bcbb7`，源自 weflow-server master `a192767`）、qqflow `sdk-dist`（`b6f1f06`，源自 qqflow-server master `c840db5`）。上游生成管线新增确定性规范化（逐行去行尾空白、折叠结尾空行、保证单个结尾换行），镜像随之更新；此次同步后 vendor 内不再有条目级空白问题，范围级空白门禁对镜像部分归零。
- 顶层包类型标记同步：weflow `sdk-dist`（`c7d9b3a`，源自 weflow-server master `8b5c009`）、qqflow `sdk-dist`（`81ad924`，源自 qqflow-server master `10991a1`）。上游给顶层手写包补了 `py.typed`（此前只有生成层内部有）：缺它时消费方 mypy 报 `import-untyped`、SDK 的注解全部失效——本仓引入 SDK 后正是这样被拦下的。
- `list_all_sessions` 页大小参数同步：weflow `sdk-dist`（`5345d6d`，源自 weflow-server master `12d68f2`）、qqflow `sdk-dist`（`819690b`，源自 qqflow-server master `cdf7418`）。上游改动：该方法新增 `page_size`（服务端上限 10000 条/页）与 `keyword`，供**每轮都重读列表**的轮询消费者一次取满——否则 4000 个会话要发 40 个请求。传 `None` 保持服务端默认页，默认值未变。
- SDK 0.8.0 公共面扩展同步：weflow `sdk-dist`（`682fee7`，源自 weflow-server master `9d26033`）、qqflow `sdk-dist`（`4ca7666`，源自 qqflow-server master `dbd090f`）。上游改动：**新增七项公共面**（`health` / `accounts` / `register`（非阻塞，原始 `state`/`status`）/ `wait_ready` /`list_messages`（原生消息面，含 `offset` 翻页与 `media=1`）/ `contacts` / `media_bytes_by_id`）、**删除 `search`**（`list_messages` 是其严格超集）、`ensure_ready` 对 200 拒绝态**立即失败**（Rust 侧新增 `ClientError::Refused`，Python 侧维持 `StatusError`）、时间界校验放宽为「`YYYYMMDD` 或 unix 秒」。同步经 `scripts/sync_vendor.ps1` 完成，本行两个 commit 取自 merge 提交的第二父。
- 行为层修复与包内许可证同步：weflow `sdk-dist`（`8456773`，源自 weflow-server master `c8c7392`）、qqflow `sdk-dist`（`d6d7550`，源自 qqflow-server master `58856b9`）。上游改动：`watch` 的退避只在干净结束时复位、1 MiB 上限同时约束单个完整帧与未成帧累计、一帧多条 `data:` 行按规范以 LF 拼接、撤销从未生效的 `poll_interval` 形参；包目录新增 `LICENSE`（本仓 `package-data` 同步声明，vendor 全量清单随之 109 → 111 项）。同步经 `scripts/sync_vendor.ps1` 完成，脚本打印的记录行即本节两行的来源（squash 标记取自 merge 提交的第二父）。

- SDK 0.9.0 行为层与文档面同步：weflow `sdk-dist`（`09e7bee`，源自 weflow-server master `9d18764`）、qqflow `sdk-dist`（`c2a733e`，源自 qqflow-server master `72bf8ab`）。上游改动（两 SDK 同构）：**新增四项公共面** `sync_now()` / `pull_page()` / `chatlab_messages()` / `group_members()`；**传输失败进 SDK 错误树**——新增 `TransportError(ClientError)`，`httpx` 的传输失败与不可解析 URL 一律在 `raise TransportError(...) from exc` 下重抛，`except ClientError` 从此能兜住网络故障；**超时分层并发布为常量** `CONNECT_TIMEOUT` 5s /`READ_TIMEOUT` 30s / `STALL_TIMEOUT` 90s，`Client.__init__` 随之新增 `stall_timeout` 形参（体积或服务端耗时不定的请求走 stall 预算，按读操作计费而非总时限）；**`media_bytes()` 新增必填 `talker`**（导出侧门需要会话 id，重试也改用会话 id）；路径段改百分号编码；空 `chatroom` / 空 `media_id` 立即 `ShapeError` 拒绝（此前会向服务端问出一个语义不同的问题）；生成层随版本号重生成（内嵌 `info.version` 0.8.0 → 0.9.0）。本轮只改既有文件、没有新增或删除条目，全量清单保持 113 项（含本说明文件则 `vendor/` 共 114 项；该数字是 `git ls-files` 派生量，不被任何门禁钉死）。**本仓受影响处**：SDK 承载 HTTP 后 `with_connect_retry` 原先只 except httpx 原类型的写法在 weflow / qqflow 两源上永不命中、连接级重试静默失效，判定已改为顺 `__cause__` 链识别（回归见 `tests/test_client_retry.py`）。镜像与上游逐 blob 相同（`git ls-tree` 全量比对）。同步经 `scripts/sync_vendor.ps1` 完成，本行两个 commit 取自 merge 提交的第二父。

- SDK 0.9.0 空白卫生同步：weflow `sdk-dist`（`0a6fd8b`，源自 weflow-server master `7723af0`）、qqflow `sdk-dist`（`53c0899`，源自 qqflow-server master `57d630e`）。上游改动**只动字节、不动语义**：机械改写把 `_validate(gen.X, ` 续行的 7+7 处行尾空白写进了两 SDK 手写层 `client.py`，另有若干文件末尾多余空行；上游把残留一次洗完，并在各仓 CI 加了空树口径的空白门禁（与本仓 `quality-gates.yml` 同口径）。本仓镜像随之更新（每包 `client.py` 各 7 增 7 删），全量清单保持 113 项（含本说明 `vendor/` 共 114 项，均为纯字节变更、无条目增删）。镜像与上游逐 blob 相同（`git ls-tree` 全量比对，两包各 59 / 54 项一致）。同步经 `scripts/sync_vendor.ps1` 完成，本行两个 commit 取自 merge 提交的第二父。上游已洗净并各加了同口径门禁，本仓对镜像的空白豁免（`.gitattributes`）随之移除——镜像纪律仍是禁改；若上游未来回潮脏字节，处理路径是「上游洗 → 重建 sdk-dist（本地分支与 origin 一起快进）→ 本仓重跑同步」，而不是动镜像或恢复豁免。

- SDK 0.9.1 发布同步：weflow `sdk-dist`（`7f06d22`，源自 weflow-server master `99c96e9`）、qqflow `sdk-dist`（`d193366`，源自 qqflow-server master `636fc3d`）。上游改动：新增 Python 同步门面 `SyncClient`（与 `Client` 方法一一对应，内部专属事件循环线程；`watch()` 返回普通迭代器，`drain_session` 的 `on_page` 在调用方线程执行）；accounts 响应加入可选 `progress` 对象对应的生成模型（`index_progress_dto.py`）；两 SDK 版本串升 0.9.1。镜像与上游逐 blob 相同（`git ls-tree` 全量比对：weflow 60 项、qqflow 55 项，差异 0）；同步经 `scripts/sync_vendor.ps1` 完成，本行两个 commit 取自 merge 提交的第二父。

- SDK 0.9.2 发布同步：weflow `sdk-dist`（`86ccd09`，源自 weflow-server master `902a6e9`）、qqflow `sdk-dist`（`8becbab`，源自 qqflow-server master `a4842b4`）。上游改动**只动版本串、不动行为**：0.9.2 收口重生成生成层（docstring 内嵌版本与 spec `info.version` 0.9.1 → 0.9.2），手写层与条目集合无变化——全量清单保持 115 项（含本说明）。镜像与上游逐 blob 相同（`git ls-tree` 全量比对：weflow 60 项、qqflow 55 项，差异 0）。本批发布同时是上游 crates.io Trusted Publishing（OIDC）的首个实发验证：两仓四 crate 与两个 PyPI 包全部由 CI 自主发布成功，本仓 vendor 走既有 subtree 通道不受影响。同步经 `scripts/sync_vendor.ps1` 完成，本行两个 commit 取自 merge 提交的第二父。

- SDK 0.9.3 发布同步：weflow `sdk-dist`（`70cd859`，源自 weflow-server master `3199da5`）、qqflow `sdk-dist`（`e245b30`，源自 qqflow-server master `d481e2f`）。上游改动集中在 SDK 手写层：`wait_ready` 在账号清单成功到达但无此账号时快速失败（新错误类 `UnknownAccount`，附已注册清单，此前伪装成超时未注册）；`watch` 生成器被放弃时的清理错误不再误报断线；生成层随版本串重生成（0.9.2 → 0.9.3）。镜像与上游逐 blob 相同（`git ls-tree` 全量比对：weflow 60 项、qqflow 55 项，差异 0）。

- SDK 0.10.0 发布同步：weflow `sdk-dist`（`70cd859`，同上——0.9.3 与 0.10.0 两次上游发布间的 SDK 侧改动合并进了同一批 vendor 快进，镜像已含两版全部内容）、qqflow `sdk-dist`（`e245b30`，同上）。上游 0.10.0 的破坏性变更（serve 日志通道、空会话语义、群成员 404）全部在服务端，Python SDK 无行为变化；版本串随链到 0.10.0。镜像与上游逐 blob 相同（`git ls-tree` 全量比对：weflow 60 项、qqflow 55 项，差异 0）。同步经 `scripts/sync_vendor.ps1` 完成，import smoke 通过（0.9.3 起 SDK 生成层依赖 `python-dateutil`，smoke 的解释器需已安装）。

- SDK 0.11.0 发布同步：weflow `sdk-dist`（`c01f9ac`，源自 weflow-server master `5f7474a`）、qqflow `sdk-dist`（`99d18fa`，源自 qqflow-server master `1b07022`）。上游改动：新增定向媒体导出端点 `POST /api/v1/media/export` 与 `MediaExportRequest` / `MediaExportResult` 生成模型；`PullSync` 增可选 `nextCursor`（进度游标 v2，编码进程、账号、会话、注册代次与数据源世代）；手写层新增 `pull_page_cursor` / `drain_session_cursor` / `export_media_by_message` 与 `CursorReset` 错误类（409 带 `reason: cursor_reset_required` 时独立成类，且翻页拒绝不推进的游标；该批的游标三项只落在 weflow 侧——qqflow 镜像当时连异步 `Client` 都没有游标面，随下条 0.11.1 补齐）；`media_bytes` 的 404 回填由重发 `media=1` 改为定向导出，展示名与句柄的分工随之写进文档。**本仓不受影响**：三个插件经生成层调用的七个方法（`health` / `register` / `accounts` / `contacts` / `list_all_sessions` / `list_messages` / `media_bytes_by_id`）签名与行为均未变，改动的 `media_bytes` 属 chatlab 消息面、本仓不调；新端点与新字段目前无人消费。镜像与上游逐 blob 相同（`git ls-tree` 全量比对：weflow 62 项、qqflow 57 项，差异 0；两包各增两个生成模型，全量清单 115 → 119 项）。同步经 `scripts/sync_vendor.ps1` 完成，import smoke 通过。

- SDK 0.11.1 发布同步：weflow `sdk-dist`（`5c085a5`，源自 weflow-server master `d649a50`）、qqflow `sdk-dist`（`5290a51`，源自 qqflow-server master `7220f8e`）。上游改动：**weflow 的 Python `SyncClient` 补齐 `pull_page_cursor` / `drain_session_cursor`**（0.11.0 只把两个入口加在异步 `Client` 上，同步门面掉队，与它「方法面一一对应」的承诺不符；两条排空循环的形状守卫抽成 `_advanced_cursor` 单点）；**qqflow 两个 SDK 补齐整层游标面**——`pull_page_cursor` / `drain_session_cursor`（Rust 与 Python 同名）、`CursorReset`（409 且体里 `reason: cursor_reset_required`；Python 侧继承 `StatusError`，只按状态码分支的旧调用方仍接得住）、Python `SyncClient` 两个转发（CLI 批量导出仍走 `since` / `offset`：qqflow 的游标只带一条 rowid 水位，首页按时间窗定界、续页按入库序推进会跨过「rowid 更小、时间更晚」的乱序行，切游标留待游标编码补上排除线）。两包都新增反射式守卫 `test_sync_client_surface_mirrors_client`：门面再掉队即红。**本仓不受影响**：三个插件只经异步 `Client` 的七个方法取数，不碰同步门面与游标面；镜像与上游逐 blob 相同（`git ls-tree` 全量比对：weflow 62 项、qqflow 57 项，差异 0），全量清单保持 119 项。同步经 `scripts/sync_vendor.ps1` 完成，import smoke 通过。
