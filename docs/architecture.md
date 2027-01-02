# 架构（Architecture）

> 本文档是 briefdesk 架构细节的单一汇总处，面向需要理解或修改代码的开发者与 AI agent。
> **同步更新义务**：修改模块职责、插件体系、DB schema、server 路由或配置项时，必须同步更新本文对应小节。
> 分工：`README.md` 面向使用者的快速上手；根目录 `USAGE.md` 面向普通用户的日常使用手册；`AGENTS.md` 只承载协作规则与质量门禁；本文承载全部架构细节。

## 目录

- [定位](#定位)
- [总览与数据流](#总览与数据流)
- [核心模块](#核心模块)
- [插件框架](#插件框架)
- [数据库](#数据库)
- [前端](#前端)
- [配置](#配置)
- [出站假名化与还原](#出站假名化与还原)
- [设计要点与陷阱](#设计要点与陷阱)

## 定位

简报台（Brief Desk）是本地网页应用：可插拔消息源采集群聊消息，经 AI 分类、跨群去重与可选 OCR 后输出结构化简报。

- **消息源**：weflow（微信 4.x，接 weflow-server）、weflow-legacy（安装版 WeFlow）、qqflow（QQ NT，接 qqflow-server）各是一个可选插件，**默认都不启用**；经 `PLUGINS` 显式列名或设置页「插件」面板开启，多源可同时运行。
- **处理链**：分类、去重、同话题合并与 OCR 都是管道阶段插件，核心只保留存储、管道骨架、HTTP 与状态总线。
- **出厂状态**：分类与停用态、图片/视觉路由、存量库补种口径分散在下文对应小节（核心模块、图片与 OCR、数据库），此处不重复。

## 总览与数据流

数据从消息源经统一过滤与四个阶段槽位写入 SQLite，再由进程内事件总线经 SSE 推到前端；核心不 import 任何消息源或 AI 实现。

```
weflow-server :5033        WeFlow(legacy) :5031        qqflow-server :5032
  ├─ SSE  /api/v1/push/messages（三源同路径）
  ├─ REST /api/v1/messages（三源同路径）
  ├─ REST /api/v1/media/...（图片字节：weflow 为 /{talker}/{type}/{file}，
  │                          qqflow 为 /{id}）
  └─ weflow/qqflow：POST /api/v1/accounts 客户端驱动注册 + GET /health 标量账号阶段
                    （账号明细走需鉴权的 GET /api/v1/accounts）
              │                    │                        │
              └────────────────────┼────────────────────────┘
                                   ↓
        briefdesk/plugins/weflow|weflow_legacy|qqflow/
        （sse.py 实时监听 / poller.py 回填 / normalize.py 归一化为 InternalMessage 并预滤噪音）
                               ↓
        pipeline 入口统一过滤（IGNORE_SELF 自消息 / 启用会话 / 已处理 /
        OCR 未启用时纯占位符图片屏蔽）+ raw_messages 批量落库
                               ↓
        阶段槽位 enrich：plugins/ocr（源客户端下载图片字节 → RapidOCR 文字脱敏后替换 content；
                                    vision 开启时图片字节经 imaging 归一化后随批暂存供 classify 直读）
                               ↓
        阶段槽位 classify：plugins/classify（并行分批 → AI 经 ai_ports → plugins/ai_provider）
                               ↓
        阶段槽位 dedup：plugins/dedup（嵌入余弦预筛（可选）+ AI 语义判重 → 入库/缓存）
                               ↓
        阶段槽位 post_insert：plugins/merge（会话内同话题片段合并判官）
                               ↓
        briefdesk/db.py（SQLite via aiosqlite）
                               ↓
        briefdesk/realtime.py（进程内 pub/sub）→ server `/api/stream` SSE
                               ↓
        briefdesk/server/（FastAPI :3000 —— 中间件/路由/媒体代理/静态托管/插件注入）
                               ↓
        ui/（原生 HTML/CSS/JS SPA，无框架）
```

## 核心模块

模块按入口、核心服务、消息源、阶段插件与插件框架分层；跨模块契约集中在 `types.py` 与 `sources_base.py`，核心只依赖协议不依赖实现。

- **`main.py`**（根目录）— 5 行（2 行代码）的兼容 shim：`from briefdesk.main import main` + `main()`，撑起 `python main.py` 这条旧启动路径。
- **`briefdesk/main.py`** — Real entry point — runtime lifecycle only（启动顺序、关停编排、信号处理）。[详见下文](#briefdeskmainpy)
- **`briefdesk/__main__.py`** — Enables `python -m briefdesk`.
- **`briefdesk/poll_cycle.py`** — 轮询周期业务编排（应用层控制流，不属源包）：`run_poll_cycle` 拉取→管道→水位推进。[详见下文](#briefdeskpoll_cyclepy)
- **`briefdesk/types.py`** — Cross-module base types：`InternalMessage`/`BatchContext`/`ClassifyOutcome` 等跨模块 dataclass。[详见下文](#briefdesktypespy)
- **`briefdesk/masking.py`** — 共享文本净化（纯函数）：`mask_content` 把手机号/身份证/邮箱/银行卡替换为占位符（幂等）。[详见下文](#briefdeskmaskingpy)
- **`briefdesk/pseudonym.py`** — 出站显示名假名化：安装级别名注册表（盐 + 「完整哈希 → 别名」）与请求级还原上下文。[详见下文](#briefdeskpseudonympy)
- **`briefdesk/imaging.py`** — 图片字节归一化（vision 路由的 classify 输入预处理，Pillow 为直接依赖）：`downscale_image` 把任意可解码图片归一为受限 JPEG。
  - EXIF 转正、透明通道平铺白底（防透明区落黑底干扰识别）、超 1568px 等比缩放（LANCZOS）、超 `max_bytes` 先降质量再降边长各一次（仍超尽力而为返回最后一次结果）。
  - 任何解码/处理失败返回 None，由调用方逐图跳过；**输出恒为 JPEG** → classify 侧 data URL 无需格式嗅探。
- **`briefdesk/ai_ports.py`** — AI 供应商端口：引擎经 `chat`/`embed_texts`/`rag_chat` 等端口函数调用，不直接依赖供应商插件。[详见下文](#briefdeskai_portspy)
- **`briefdesk/ai_egress.py`** — 出境可观测性：本地端点纯 URL/IP 判定（`is_local_endpoint`，不解析 DNS）与发送/排队/SDK 重试计数助手。[详见下文](#briefdeskai_egresspy)
- **`briefdesk/plugins/ai_provider/engine.py`** — OpenAI 兼容供应商实现：共享 `AsyncOpenAI` 客户端、`chat`（thinking 开关）与嵌入端点封装。[详见下文](#briefdeskpluginsai_providerenginepy)
- **`briefdesk/plugins/ai_provider/plugin.py`** — `AiProviderPlugin`（显式实现 Plugin + AIProvider）：setup 构造 `Provider` 并注册到 `ctx.ai` 与 `briefdesk.ai_ports`；teardown 清除注册（幂等）。classify/dedup/merge 依赖本插件（拓扑序保证其先就绪）。
- **`briefdesk/plugins/classify/engine.py`** — AI 分类引擎：sysb/sysc 两阶段 prompt、截断与边界、解析容错。[详见下文](#briefdeskpluginsclassifyenginepy)
- **`briefdesk/plugins/classify/allocator.py`** — 类别分配器（就绪+待校准组件）：实例锚定的零训练分类——每类原型向量集 + mean-of-top-k 聚合 + 逐类 p5 阈值 + recat 覆盖层；嵌入未启用/缓存空时回退 API 链路。[详见下文](#briefdeskpluginsclassifyallocatorpy)
- **`briefdesk/plugins/dedup/engine.py`** — `DedupEngine`（实现 DedupService 端口）语义去重判定管线：精确短路→字符重叠→嵌入→AI 判官。[详见下文](#briefdeskpluginsdedupenginepy)
- **`briefdesk/plugins/merge/engine.py`** — 会话内同话题片段合并判官（与去重互补的第二个 AI 判定），判定字段与合并证据。[详见下文](#briefdeskpluginsmergeenginepy)
- **`briefdesk/plugins/ocr/engine.py`** — RapidOCR（基于 ONNX Runtime，CPU 推理）图片文字识别（懒加载、进程内单例）。[详见下文](#briefdeskpluginsocrenginepy)
- **`briefdesk/temporal/`** — 时间解析器（语言无关内核 + 按语言规则包）：`TemporalParser` 协议、`ParsedTime` 产出形状与影子采集。[详见下文](#briefdesktemporal)
- **`briefdesk/announcements.py`** — 应用级公告注册表——持续性条件的顶部横幅：置位/撤销契约与 SSE 下发。[详见下文](#briefdeskannouncementspy)
- **`briefdesk/context/`** — 群聊关联核心：输入统计、共享单条正文预嵌入、已提交近窗召回、影子采集与离线标定；不依赖插件实现，契约集中在「群聊关联旁路与提交可见性」。
- **`briefdesk/telemetry.py`** — 最小遥测集（进程内、无依赖）：计数器 + 耗时样本窗口分位 + merge 余弦-真值明细；record/observe 永不抛错。
  - 落盘用户数据目录 `telemetry/`（latest.json + 每日 jsonl + cosine_truth 每日 jsonl），轮询周期尾部汇总与落盘。[详见下文](#briefdesktelemetrypy)
- **`briefdesk/negcache.py`** — 去重判官负向缓存（判官减负）：`(查询侧键, item_id)` 对子级 DIFFERENT 结论的有界 LRU + item 侧反向索引；查询侧键 = 判官输入文本哈希 `query_key(title, quote)`。
  - 实例归 `DedupEngine` 所有，失效挂在引擎 `remove_items`/`add_to_cache` 内部路径 + recat 路由显式失效（`invalidate_negcache`）；命中率/失效计数进遥测（`negcache.hit/miss/evict/invalidate`）。[详见下文](#briefdesknegcachepy)
- **`briefdesk/realtime.py`** — 进程内发布/订阅：`publish_items_updated()`（列表刷新）与 `publish_sync_progress()`（同步进度事件）把事件推给所有订阅队列。
  - 队列项为 `(事件名, data JSON)` 二元组，由 server 的 `/api/stream` SSE 按事件名转发给前端；订阅队列满丢弃事件累计 `_dropped_count`（`get_dropped_count()` 只读诊断口）。
- **`briefdesk/status.py`** — 应用运行时状态 + 消息源注册表：`set_status`/`is_syncing`/同步进度计数与源客户端注册。[详见下文](#briefdeskstatuspy)
- **`briefdesk/sync.py`** — 同步服务：`set_sync_callback` + `trigger_sync()`（fire-and-forget 全源轮询任务，syncing 互斥）。
  - 结束后经 realtime 的 `items_updated` 事件广播 `{"synced": true}`——`synced` 是 payload 键，事件名是 `items_updated`；main 启动（`startup`）/ 周期同步（`periodic`）与 `/api/sync`（`api`）共用。
- **`briefdesk/paths.py`** — 路径计算（函数式，只算不建目录、每次调用求值）：`user_config_dir`/`user_data_dir`/`user_cache_dir`（platformdirs，**必须 `appauthor=False`**，否则 Windows 多一层 `briefdesk`）。
  - 其余入口：`database_path`（用户数据目录 `data/briefdesk.sqlite`）、`benchmark_{cases,reports,runs}_dir`、`settings_file`、`project_dotenv_path`（源码/editable 判定）。
  - `BRIEFDESK_DATA_DIR`/`BRIEFDESK_CACHE_DIR`/`BRIEFDESK_SETTINGS_FILE` **只读进程环境变量**，不读 `.env`。
- **`briefdesk/config.py`** — `pydantic-settings` 配置（.env + UI 暂存文件；密钥 `SecretStr` 掩码；解析链见「配置」节）。[详见下文](#briefdeskconfigpy)
- **`briefdesk/settings_env.py`** — UI「启动配置」暂存层：`get_settings_file()`（委托 `paths.settings_file()`，可经 `BRIEFDESK_SETTINGS_FILE` 覆盖）、`read_staged`/`write_staged`（`KEY=VALUE` 行、原子写、空则删文件）。
  - `dotenv_layers()`（**唯一的有序层定义**：项目 .env → 用户暂存，解析与展示共用）、`source_of`（env/dotenv/override/default；大小写不敏感、空串算已提供）、`field_env_key`（字段 → 环境变量键，与 settings_schema 共用）。
  - 值查询 `composed_value`：env > 项目 .env > 暂存，PUT 预检可按写后暂存态取值。
  - 启动快照**登记与计算分离**：`register_model` 登记运行快照（兼容入口 `capture_model_sources`），`model_source_snapshot` 纯计算不登记——渲染未登记模型时现算用后者，登记表只收生效时刻的模型；核心另有 `capture_startup_sources`/`startup_source`。不 import config。
- **`briefdesk/settings_base.py`** — `KeyringSettingsBase`——app 级与各源插件 Settings 的公共基类：密钥环源挂载 + 两个独立 dotenv 来源（项目 .env 高于暂存）+ 显式 `_env_file` 契约（ContextVar 捕获显式性，`model_config["env_file"]` 恒为 None）。[详见下文](#briefdesksettings_basepy)
- **`briefdesk/settings_schema.py`** — 从核心或插件 `BaseSettings` 模型生成 JSON 安全的设置 schema（字段类型、默认值、约束、密钥配置状态）。
  - 每项带三个时点的取值：运行快照 `current`/`source`、下次启动 `expected_value`/`expected_source`；另带 `applyWhen` 采用时点——`restart` 缺省 / `next_run` / `next_cleanup`，由调用方经 `apply_when` 参数按字段声明，前端按它显示采用时点文案。
  - 统一规范化/校验前端暂存值，密钥不回传明文。
- **`briefdesk/plugins/weflow_legacy/normalize.py`** — Two normalization paths: `normalize_sse` and `normalize_rest` both produce **lists** of `InternalMessage`。[详见下文](#briefdeskpluginsweflow_legacynormalizepy)
- **`briefdesk/pipeline.py`** — `process_all_batches()` — 管道**骨架**：入口过滤、raw 落库、批次编排与阶段调度（不 import 任何 AI/OCR 实现）。[详见下文](#briefdeskpipelinepy)
- **`briefdesk/db.py`** — All SQLite via `aiosqlite`（主连接单例 + 向量专用连接、存储锁、schema 迁移与备份/恢复）。[详见下文](#briefdeskdbpy)
- **`briefdesk/server/`** — FastAPI HTTP 服务子包（按职责分组）：app/middleware/核心路由/媒体代理/SPA 托管。[详见下文](#briefdeskserver)
- **`briefdesk/plugins/calendar/plugin.py` + `router.py` + `db.py`** — `CalendarPlugin`（实现 WebPlugin）：`/api/calendar` 日历视图路由；数据访问随插件分发。[详见下文](#briefdeskpluginscalendarpluginpy--routerpy--dbpy)
- **`briefdesk/plugins/reminders/plugin.py` + `router.py`** — `RemindersPlugin`（实现 WebPlugin）：卡片提醒的设置/清除路由与浏览器通知轮询。[详见下文](#briefdeskpluginsreminderspluginpy--routerpy)
- **`briefdesk/plugins/benchmark/`** — 实验性基准插件（可选、默认禁用，WebPlugin + StagePlugin 双能力）：基准路由与自带前端。[详见下文](#briefdeskpluginsbenchmark)
- **`briefdesk/sources_base.py`** — 消息源抽象（核心契约模块）：SourceClient/Runtime 协议、批缓冲、连接重试与 URL 拼接助手。[详见下文](#briefdesksources_basepy)
- **`briefdesk/plugins/weflow/plugin.py`** — `WeFlowPlugin`（实现 SourcePlugin）：必填配置校验与 runtime 注册（缺失自禁用）。[详见下文](#briefdeskpluginsweflowpluginpy)
- **`briefdesk/plugins/weflow/`** — weflow 消息源（实现 `SourceRuntime`，接入 weflow-server 默认 :5033，微信 4.x 活库直读）。[详见下文](#briefdeskpluginsweflow)
- **`briefdesk/plugins/weflow_legacy/plugin.py`** — `WeFlowLegacyPlugin`（显式实现 SourcePlugin）：setup 构造 `WeFlowLegacySource` 并经 `ctx.register_source` 注册。
  - activate 无副作用（监听启动由应用层编排）；teardown 关闭 runtime。必填校验经 `validate_required_config`（缺 `WEFLOW_LEGACY_API_TOKEN` → setup 抛 `PluginDisabledError` 自禁用，与 weflow/qqflow 一致）。
  - 模块底部暴露 `plugin` 实例供 entry point 引用。
- **`briefdesk/plugins/qqflow/plugin.py`** — `QqFlowPlugin`（显式实现 SourcePlugin）：setup 校验 `QQFLOW_API_TOKEN`/`QQFLOW_QQ`/`QQFLOW_KEY` 必填配置，缺失抛 `PluginDisabledError` 自禁用；齐备则构造 `QqFlowSource` 并经 `ctx.register_source` 注册。teardown 关闭 runtime。
- **`briefdesk/plugins/weflow_legacy/runtime.py`** — `WeFlowLegacySource`（实现 `SourceRuntime`）— weflow-legacy 源装配门面。[详见下文](#briefdeskpluginsweflow_legacyruntimepy)
- **`briefdesk/plugins/qqflow/`** — qqflow 消息源（实现 `SourceRuntime`，接入 qqflow-server 默认 :5032）。[详见下文](#briefdeskpluginsqqflow)
- **`briefdesk/plugins/weflow_legacy/client.py`** — `WeFlowLegacyClient`（实现 `SourceClient`）— 封装全部 WeFlow HTTP 通信 + API 数据类型。[详见下文](#briefdeskpluginsweflow_legacyclientpy)
- **`briefdesk/plugins/weflow_legacy/sse.py`** — SSE 实时监听：指数退避 + 抖动自动重连、读超时与 FIFO 去重。[详见下文](#briefdeskpluginsweflow_legacyssepy)
- **`briefdesk/plugins/rag/*`** — `RagPlugin`（**双能力插件先例**：StagePlugin + WebPlugin）：检索问答的路由、库层与维护循环。[详见下文](#briefdeskpluginsrag)
- **`briefdesk/plugins/weflow_legacy/poller.py`** — REST 历史回填（**按会话窗口**：水位下界 + BACKFILL_HOURS 回退 + 翻页早停）。[详见下文](#briefdeskpluginsweflow_legacypollerpy)
- **`briefdesk/logger.py`** — 标准 logging 配置（根 handler、查询串掩码、access 日志门控）。[详见下文](#briefdeskloggerpy)
- **`briefdesk/events.py`** — 内部事件总线（topic pub/sub）：核心与插件间的通用解耦通道（realtime 只管前端 SSE）。
  - 同步/异步处理器均支持，处理器异常只记日志不向发布方传播；模块级单例 `event_bus` 由 main 注入 PluginContext。
  - 核心删除卡片后发布 `EVENT_ITEMS_DELETED`（"items_deleted"），去重插件订阅后同步清理内存缓存；`purge_expired_ignored`（main 直调 db、不经路由）提交后发布 `EVENT_ITEMS_PURGED`（"items_purged"，同载荷语义），dedup 插件同口径订阅；类别路由增删改名/停用后发布 `categories_changed`（fire-and-forget 信号），classify 插件订阅重建分配器原型。
- **`briefdesk/stages.py`** — 管道阶段注册表与装配期上下文：StagePlugin 经 `ctx.register_stage` 注册（main 把端口接到本模块），pipeline 骨架按槽位（enrich → classify → dedup → post_insert）读取，同槽按 priority 升序。
  - `set_context` 注入装配期 PluginContext（阶段 run(batch, ctx) 经此获得 `ctx.dedup` 等服务端口）；模块级单例，测试用 `reset()` 隔离。
- **`briefdesk/plugins/ocr/plugin.py`** — `OcrPlugin`（实现 StagePlugin，slot=enrich）：懒加载引擎、逐图下载容错与 vision stash。[详见下文](#briefdeskpluginsocrpluginpy)
- **`briefdesk/plugins/classify/plugin.py`** — `ClassifyPlugin`（显式实现 StagePlugin，slot=classify）：run 调引擎 `classify_batch` 并把 `ClassifyOutcome` 写入 `batch.outcomes`。
- **`briefdesk/plugins/dedup/plugin.py`** — `DedupPlugin`（显式实现 StagePlugin，slot=dedup）：setup 构造 `DedupEngine` + **预热去重缓存**（HTTP 服务启动前、源监听启动前），注册为 `ctx.dedup` 服务端口并订阅 `EVENT_ITEMS_DELETED` 与 `EVENT_ITEMS_PURGED`（同步处理器，发布方持锁时保持原子）。
  - `before_run`（锁外）行规划 + 批内预嵌入，`run`（锁内）判重/入库/缓存，`after_run`（批尾）向量落库——内部自持 `storage_lock` 过滤已删条目后再 upsert。
- **`briefdesk/plugins/merge/plugin.py`** — `MergePlugin`（实现 StagePlugin，slot=post_insert，依赖 dedup）：锁内 AI 合并判定与卡片更新；生成通道激活时 after_run 锁外补写合并标题。[详见下文](#briefdeskpluginsmergepluginpy)
- **`briefdesk/plugin/__init__.py`** — 插件框架包（核心侧）：导出协议与 PluginManager。实现层在 `briefdesk/plugins/`。
- **`briefdesk/plugin/base.py`** — 插件最小契约：`Plugin` Protocol（name/version/dependencies + setup/activate/teardown 生命周期）、`PluginContext`（核心注入给插件的服务端口集合，见下「插件框架」）。
  - 异常 `PluginError`（致命）/`PluginDisabledError`（自禁用，非致命）。内置插件类显式继承对应能力协议（mypy 强制实现完整性；第三方插件亦可鸭子实现，manager 只做结构校验）。
- **`briefdesk/plugin/config_helpers.py`** — 插件配置验证助手：`validate_required_config(settings, {字段名: 环境变量名})` 统一必填项检查。
  - SecretStr 自动解包、非 str 标量（如 property 返回的 dict）按真值判定，缺失任一项抛 `PluginDisabledError` 一次性列出**全部**缺失环境变量名。
  - weflow/weflow-legacy/qqflow 三个源插件 setup 共用；调用方应把所有必填项放进同一次调用以聚合报错，勿拆成多次。
- **`briefdesk/plugin/manager.py`** — `PluginManager`：发现/过滤/拓扑排序/生命周期编排（setup → activate → teardown）/失败隔离/`infos()`。详见下方「插件框架」。

```
briefdesk/
├── main.py                 # 入口 shim，转发至 briefdesk/main.py（DB → 插件装配（含源注册/去重缓存预热）→ HTTP 服务器 → 插件激活 + 源监听启动 → 首轮回填）
├── .env.example            # 环境配置模板（复制为 .env 后填写）
├── .env                    # 密钥配置（本地生成，不入库）
├── briefdesk/
│   ├── __main__.py         # python -m briefdesk 入口
│   ├── config.py           # pydantic Settings 读 .env（.env 与默认 DB 路径以项目根目录为基准）
│   ├── logger.py           # 日志配置（格式/级别/uvicorn 统一）
│   ├── masking.py          # 消息内容脱敏（mask_content）
│   ├── events.py           # 内部事件总线（核心 ↔ 插件解耦）
│   ├── plugin/             # 插件框架：Plugin 协议 + PluginManager（entry points / PLUGIN_PATH 发现）
│   │   ├── base.py             # Plugin 协议、PluginContext、加载约定
│   │   └── manager.py          # 发现、过滤、拓扑排序、生命周期编排
│   ├── db.py               # aiosqlite 数据库操作（主连接 + 向量连接，WAL + 外键）
│   ├── pipeline.py         # 管道骨架（入口统一过滤 → 并行 enrich/classify → 锁内 dedup/跳过标记/post_insert → 通知）
│   ├── poll_cycle.py       # 轮询周期业务编排（按会话增量窗口）
│   ├── realtime.py         # 进程内发布/订阅（前端 SSE）
│   ├── status.py           # 运行时状态 + 消息源注册表（/api/status 数据源）
│   ├── sync.py             # 同步服务（trigger_sync：启动首轮回填与 /api/sync 共用）
│   ├── stages.py           # 管道阶段注册表（槽位 enrich → classify → dedup → post_insert）
│   ├── ai_ports.py         # AI 供应商端口（引擎经端口函数调用，核心不依赖具体供应商）
│   ├── sources_base.py     # 消息源核心契约（SourceClient / RealtimeListener / SourceRuntime）
│   ├── types.py            # 跨模块基础类型（含管道跨插件契约）
│   ├── server/             # FastAPI 服务子包（app/中间件/核心路由/类别路由/设置与环境键路由/媒体代理/静态托管/插件注入/回调）
│   └── plugins/            # 内置插件（消息源 + AI 供应商 + 管道阶段 + Web 插件）
│       ├── weflow/             # weflow 消息源（微信 4.x，weflow-server :5033；同构六文件分层；API 契约见上游文档）
│       ├── weflow_legacy/      # WeFlow Legacy 消息源（plugin.py + client/config/normalize/poller/runtime/sse）
│       ├── qqflow/             # qqflow 消息源（plugin.py + 同构六文件分层；API 契约见上游文档）
│       ├── ai_provider/        # AI 供应商插件（plugin.py 注册端口 / engine.py OpenAI 兼容 chat + 嵌入）
│       ├── ocr/                # OCR 阶段插件（plugin.py 槽位 enrich / engine.py RapidOCR；依赖可选，未安装时自禁用）
│       ├── classify/           # AI 分类阶段插件（plugin.py 槽位 classify / engine.py 提示词与解析）
│       ├── dedup/              # 语义去重阶段插件（plugin.py 槽位 dedup / engine.py DedupEngine）
│       ├── merge/              # 同话题合并阶段插件（plugin.py 槽位 post_insert / engine.py 判官）
│       ├── calendar/           # 日历 Web 插件（plugin.py + router.py + db.py：/api/calendar；ui/ 含完整前端）
│       ├── reminders/          # 提醒 Web 插件（plugin.py + router.py：提醒设置 + 到期轮询；ui/ 含完整前端）
│       ├── rag/                # 检索问答 Web 插件（plugin.py + router.py + db.py + engine.py + prompts.py；ui/ 含完整前端）
│       └── benchmark/           # 实验基准（case 样例 + runner + 报告生成，见 benchmark/README.md；可选插件，默认禁用，PLUGINS 显式列名启用）
│   ├── ui/                 # 核心 SPA（随包分发；挂载见 server/static.py）
│   │   ├── index.html      # 桌面端页面
│   │   ├── app.js          # 前端逻辑
│   │   ├── style.css       # 样式
│   │   ├── icons/          # 图标资源（Lucide SVG 子集，见 icons/README.md）
│   │   └── icon-manifest.txt  # 图标清单（源码维护资源，不进 wheel）
└── tests/
```

### 核心模块详解

#### briefdesk/main.py

Real entry point — runtime lifecycle only (业务编排见 `poll_cycle.py`). **新增消息源 = 在 `briefdesk/plugins/` 实现 `SourceRuntime` 并以插件发布（entry point 组 `briefdesk.plugins`；消息源为可选插件，启用走 `PLUGINS` 显式列表或设置页「插件」面板）**（其余接线走 `SourceRuntime` 协议）。

Startup order: apply pending restore (`apply_pending_restore`) → init DB → purge expired ignored（`IGNORED_EXPIRY_HOURS` > 0 时）→ `PluginManager.setup_all()`（发现并装配插件：源插件经 `ctx.register_source` 注册、阶段插件经 `ctx.register_stage` 注册、dedup 插件在 setup 内完成去重缓存预热、`ctx.dedup` 服务端口就绪、Web 插件经 `ctx.register_router`/`ctx.register_plugin_assets` 注册；按名注册到 server，零源降级启动（warning + UI 明示，不再中止））→ Web 插件挂载（`include_plugin_router` 展开路由插到 SPA mount 前 + 静态资源注册 + `set_plugins_info_callback(manager.infos)` + `set_settings_schema_callback(manager.settings_schema)` + `set_plugin_meta_callback(manager.plugin_meta)` + `set_plugin_validation_callback(manager.validate_selection)`）→ start uvicorn（创建 `server.serve()` 任务）→ `activate_all()` + 逐个 `source.start()`（启动实时监听）→ background initial sync (`trigger_sync`) → wait for `server.started`（随后才安装信号 handler，见下）. Registers SIGINT/SIGTERM graceful shutdown via `_install_signal_handlers` (Windows falls back to `signal.signal` + `call_soon_threadsafe`)，**安装在 `server.started` 之后**——此前启动窗口期（DB 初始化/插件装配/去重预热）的 Ctrl+C 由 `asyncio.Runner` 自带的 SIGINT handler 取消主任务，`_run` 的 finally（唯一清理点）照常跑完（finally 开头 `uncancel()` 吸收该取消请求，保证后续清理 await 不被打断）；清理 finally 开头再将 SIGINT/SIGTERM 置 SIG_IGN（uvicorn capture_signals 退出时已还原默认 handler，二次 Ctrl+C 否则会打断 close_db 令 aiosqlite 线程挂死）。The Ctrl+C handler only does what must precede `should_exit` — `signal_shutdown()` (otherwise uvicorn's graceful exit waits on the long-lived `/api/stream` ASGI tasks) — then sets `server.should_exit`; all cleanup lives in `_run()`'s single `finally`, whose `try` opens at `apply_pending_restore`（启动段全程纳入唯一清理点——PLUGINS_REQUIRED 失败等启动期异常同样必达清理，否则 aiosqlite 非 daemon worker 线程令解释器退出挂死）and covers both graceful and exception paths: `_reap_task(server_task)` → `_reap_task(initial_sync_task)` (cancel + shield 限时等待，幂等) → `PluginManager.teardown_all()` (插件逆序关闭：消息源 listener + client) → DB (`close_db`, stops aiosqlite's non-daemon worker thread) → `_cancel_pending_tasks`.

#### briefdesk/poll_cycle.py

轮询周期业务编排（应用层控制流，不属源包）。`run_poll_cycle(source: SourceRuntime)` (查启用会话 → `_compute_session_windows` 按会话算增量窗口 → `source.fetch_history(enabled_sessions, window_start_by_session=...)` → 结果 `contacts`（经 `bulk_upsert_contacts` 单事务批量写——曾逐条 upsert + 逐条 commit，每行一次 fsync；同一库上单事务批量写远快于逐行 commit）；`sessions` 经 `bulk_upsert_sessions` 批量单事务，同一动机——锁内逐行 commit 拉长存储锁窗口）统一写库 → `process_all_batches` → 成功后按会话批量推进水位 `update_session_last_polls`（值为本轮 cycle 开始时刻；只推进不在 `result.failed_sessions` 中的会话——失败会话（如 qqflow 索引期 503 静默跳过）的消息未落 raw_messages、钉窗机制看不到，照常推进会永久漏拉），guarded by `_poll_lock`)，供 `/api/sync` 与首轮回填共用；周期内错误写入 status。

窗口规则：会话水位 `sessions.last_poll_ts`（NULL=待回填 → 按 `BACKFILL_HOURS` 回填一次）与该会话最早未处理消息取 min，再减 `POLL_OVERLAP_SECONDS`；仅含未处理消息的会话被其最久远未处理消息钉住窗口，其余会话水位不受影响。

**已知限制（钉窗死状态）**：`get_oldest_unprocessed_by_session` 以「已落 raw_messages 且未标 processed」为准。若某行在任何路径上都不会再被标记 processed——典型序列：`IGNORE_SELF=false` 期间自消息落 raw 且分类失败 → 之后开启 `IGNORE_SELF`，三个 poller 预滤与 pipeline 入口过滤都不再让它进管道——该会话窗口下界会被永久钉在该行时间戳，每轮从该时刻全窗重拉重滤。不丢消息，仅浪费拉取；停用/启用会话清水位也解不了钉。现阶段接受该限制（当前未观察到启用会话长期钉在窗口下界）。

#### briefdesk/types.py

Cross-module base types: `InternalMessage` dataclass (msg_id, content, sender_name, sender_id, session_id, group_name, timestamp, `source`（源标识，由 pipeline 入口按客户端 name 统一盖章）, `is_self`（是否自己发送，normalize 阶段盖章、pipeline 按 `IGNORE_SELF` 过滤）, `image_urls`, `article_url`（文章卡片原文链接，独立于 content 供前端可点跳转）, `is_article`（内存态文章拆条标记，覆盖无 URL 的公众号文章拆条）, `reply_to_msg_id`（被回复消息的同源 msg_id，上游缺契约或未命中时留空）, `reply_quote`（被回复消息正文摘录，构造时经 `clean_quote_text` 清洗换行/控制字符并经 `mask_content` 脱敏）; content 构造时即经 `mask_content` 脱敏), `PollResult` (单源一次轮询结果，含源无关的 `sessions`/`contacts` 产出数据与 `failed_sessions: set[str]`——本轮未成功拉取的会话集合，poll_cycle 据此跳过这些会话的水位推进), `SessionInfo`（`is_group`/`is_official` 双维度：公众号为第三类会话，weflow 与 weflow-legacy 均产出）/`ContactInfo`（源产出、应用层写库的源无关描述）, and `ContextMsg` TypedDict. **管道跨插件契约**（`BurstUnit`/`ClassifyResult`/`ClassifyOutcome`/`DedupResult`/`InsertedRow`/`BatchContext`）均定义在本模块；`BatchContext.classify_units` 承载 enrich 后、classify 前构造的不可变聚合单元（未显式填充时经 `effective_units()` 按单条消息兼容包装），`BatchContext.classify_skipped_indexes` 记录按单元粒度跳过 classify 的孤立短句下标，`BatchContext.item_redirects` 记录 merge 吸收合并后的卡片重定向映射；`CachedItem` 留在 `plugins/dedup/engine.py`（引擎内部）。

#### briefdesk/burst.py

同人连发聚合纯函数与共享纯图判定模块（无 I/O、无 DB 或插件依赖）。`IMAGE_SHORTCUT_SOURCES` 作为图片精确短路限定源的单点事实源供 `db.py` 与 `plugins/dedup/engine.py` 共用；`burst_sender_key` 优先按非空 `sender_id` 标识同人，实时流缺 `sender_id` 时回退同会话内非空且非「未知」的 `sender_name`（空名与「未知」严禁聚合）；`is_article_message` 排除公众号与转发文章拆条；`build_burst_units` 按完整成员边界受 8 条、750 字、相邻时间差 120 秒、首尾跨度 300 秒与 `AI_VISION_MAX_IMAGES` 约束构造 `BurstUnit` 与单元级 `unit_vision_images` 映射，不改写原始单条 `InternalMessage`。回归：`tests/test_burst.py` 的 `TestBurstPureFunctions`。

`BatchContext.vision_images` 为 vision 路由的运行时图片通道：`(source, msg_id)` → enrich 归一化的图片字节，enrich 写、classify 读、批结束即弃（按消息身份作键，`_split_retry` 切片递归无需搬移）。

#### briefdesk/masking.py

共享文本净化（纯函数、只依赖标准库 re/unicodedata）：`mask_content` 把手机号/身份证/邮箱/银行卡替换为占位符（幂等），被 `types.py`（InternalMessage 构造即脱敏）、ocr 插件（OCR 文本替换 content 前）与 db（主体时间线查询）调用。正则同时覆盖**全角数字０-９**、**15 位一代身份证**、**+86/86 国家码前缀手机号**（86+11 位，含分隔符写法 `+86 138 0013 8000`）与**全角＠邮箱**。分隔符容错二次扫描 `_SEP_RUN_RE`：捕获「数字 + 半/全角连字符/空格（±前导 +/-）」候选串，按分隔符切段后要求**段数 ≤ 5**（真实 PII 分组至多 5 段）且去分隔符总位数构成已知 PII 形态才整体替换——段数守卫防数字列表/日期范围按总位数撞型的聚合误伤（`12 13 … 19`、`301-302-…-306`）；整段不构成 PII 时再按空白切分逐段判定，空白分隔符以捕获组原样回填（不丢字符、保证幂等）。已脱敏文本（占位符不含数字）天然幂等。

**已知盲区（有意保留）**：其它分隔符写法不在覆盖面内——`+86 (138) 0013-8000`（括号分组）这类写法两个扫描都命中不了。不扩面是有意取舍：分隔符表每多一类（点号/冒号/括号），IP、时间、版本号与普通分组的误伤面就同步增大，现有守卫（`SeparatorAggregationGuardTest` 的日期范围/数字列表/房间号链样本）只锚定了当前分隔符表。脱敏因此只是概率性缓解而非全面保证，文本外发风险按「数据与隐私」口径自行评估。命中面以 `tests/test_masking.py`（`MaskContentTest` / `SeparatorRunEdgeTest` / `MixedSeparatorTest` / `CountryCodePrefixTest`）与 `SeparatorAggregationGuardTest` 的误伤守卫为准。

#### briefdesk/pseudonym.py

出站显示名的安装级别名注册表与请求级还原上下文：`Pseudonymizer` 负责盐、哈希与别名的原子提交，`NameContext` 负责一次请求内的别名准备与逆映射，身份键与策略判定同在本模块单源。注册表在用户数据目录 `pseudonym/mapping.json`，同文件存安装级盐与「HMAC-SHA256 完整哈希 → 别名」映射——分开存会在两次写入之间出现「映射已更新、盐还是旧的」半发布态，重启后同一身份算出另一个别名。文件里只有盐与哈希，不写人名、群名、`sender_id` 与会话 ID；盐与哈希同处一文件意味着拿到文件即可穷举常见昵称，它是不出明文的下限，不是不可逆的安全边界。新别名先落盘再出境（合并窗口只减少写盘次数，不改变这个顺序），因此重启后同一身份的别名保持稳定；「模型见过的别名仍能还原」只在本次上下文重新准备过该身份时成立——逆映射（别名 → 显示名）只存在于请求级 `NameContext`，注册表不保存显示名。已提交身份命中内存缓存，零 I/O（注册表文件损坏并不让命中缓存的请求立即失败，只有未缓存身份的准备会失败）。任何一步失败都停：注册表损坏、版本不支持、盐缺失或与进程内盐不一致、加锁超时、写盘失败一律抛 `PseudonymError`，不自动重盐、不退回真名。`NameContext` 不落盘、不进日志，`__repr__` 只暴露计数。回归见 `tests/test_pseudonym.py`（注册表校验、锁竞争、还原边界）与 `tests/test_classify.py` 的 `TestPseudonymOutbound`/`TestPseudonymRestore`。

#### briefdesk/ai_ports.py

AI 供应商端口：ai_provider 插件在 setup 阶段把实例注册到 `ctx.ai` 与本模块（`set_ai`），引擎（classify/dedup/merge）经端口函数 `chat`/`embed_texts`/`is_embedding_enabled`/`embed_model_name` 调用，核心不依赖具体供应商。`rag_chat` 为问答专用端口：模型/端点/Key 以 override 参数由调用方传入（端口不认识 `RAG_` 前缀），供应商未实现时回退复用 `chat`（**静默丢弃 override**），并记一次 `rag.chat_fallback`（专用通道没生效只能从读数看出来）。端口层的遥测维度有两个：`telemetry_kind`（任务，如 `judge.dedup`/`classify.sysb`）与 `telemetry_source`（消息源），两者都只进遥测、**绝不进传给供应商的 kwargs**——旧测试桩零感知，供应商参数集不因遥测变化。未注册时 chat/embed 抛 RuntimeError（配置错误明示），`embed_model_name` 回退 config、`is_embedding_enabled` 安全返回 False（引擎/实验离线可用）。`loads_json`（JSON 修复解析）与 `top_k_similar`（余弦 Top-K）为供应商无关工具，亦收于本模块。模块级单例，测试用 `set_ai(None)` 复位。判官类调用额外传 `max_retries=0` 且许可等待纳入 `timeout`：锁内单次判官最坏持有 ≈ 2×45s（排队 + 请求），此前 SDK 默认 2 次重试且排队不计时，最坏可达数分钟。`AIProvider.chat` 的 `max_retries` 为可选参数，第三方供应商可忽略。

#### briefdesk/ai_egress.py

出境可观测性与本地端点判定：`is_local_endpoint` 是纯 URL/IP 函数（不建连接、不解析 DNS），端口与角色的固定词表、`EgressMetadata` 上下文与 `ai.*` 指标名同在本模块单源。本地判定只认 `localhost`（大小写无关）、127.0.0.0/8、`::1` 与 `0.0.0.0`；空串、畸形 URL、含控制字符、带凭据段或空 userinfo、非法端口、私网地址与近似域名一律按远端处理——判错方向时多假名化一次，远好过多发一次真名。`use_metadata` 用 ContextVar 而不是全局变量：并发请求各自携带端口与源标签，共享全局值会把一个请求的计数记到另一个请求的源上；`kind`/`source` 标签过形态过滤，不承诺挡住所有身份信息，接线的调用方须自己传固定词。指标口径与全部指标名见[出境与排队指标](#出境与排队指标)；回归见 `tests/test_ai_egress.py`。

#### briefdesk/plugins/ai_provider/engine.py

OpenAI 兼容供应商实现：共享 `AsyncOpenAI` 客户端（`get_ai_client`）、`chat`（推理强度 `AI_REASONING_EFFORT`、**严格 JSON 输出**（`_use_json_object`：ollama api key 或 deepseek-v4-flash/pro 模型名命中时传 `response_format={"type":"json_object"}`，配合各任务对象根输出）、`AI_MAX_CONCURRENCY` 并发预算）与嵌入（`EMBED_API_BASE` 启用、按 `EMBED_BATCH_SIZE` 分批；每 chunk 校验返回向量数量、不符抛 ValueError——防向量错位被持久化进 item_embeddings 永久污染余弦通道，调用方整批回退字符重叠）。`Provider` 类显式实现 AIProvider 端口（薄封装委托）。`loads_json`/`top_k_similar` re-export（实验脚本兼容）。`close_clients()`：插件 teardown 关闭主/嵌入/备用三类惰性客户端（按对象身份去重）并复位缓存与信号量。

#### briefdesk/plugins/classify/engine.py

AI 分类引擎。分类类别由 DB `categories` 表驱动（用户可增删改/启用停用，见 db.py），`build_system_prompt` 按启用类别动态构建 system prompt，按群分组构建 prompt，解析统一外壳 `{"task":"classify","data":[...]}` 中的 data 数组 → `ClassifyResult`。**两阶段 prompt（sysb/sysc）**：分类引擎内部由两个系统 prompt 阶段构成——**sysb 紧凑分类阶段**（`build_system_prompt` + `_build_user_message`，显式 include 判定：AI 对每条消息给出分类或显式排除，产出 results / retry_indexes / time_indexes；对字面模糊 quote 先经 `_char_quote_verdict` 字面关、再经 `_quote_aligned` 语义关复核，漂移条目移出 results 进 retry）与 **sysc 时间提取阶段**（`_build_time_system_prompt` + `extract_times`：只消费 sysb 产出的 `time_indexes`，逐条解析时间并输出可选 `times` 数组（{type,time,label}）——下述「多时间点」描述即归属 sysc；解析失败/超长同样整段本轮抛弃，不标 processed）。两阶段均为一次 AI 调用、独立解析，互不共享失败。遥测：`classify.sysb`、`classify.sysc` 与 `summarize.classify` 三处共用同一 `_uniform_source` 判定的消息源维度（生产按源送批、批内一致取该源；批内混源留空不猜），sysc 的不可解析输出在影子汇总里归因 `parse_error`——与「模型确实没给时间」分开，否则规则解析器的替换收益会被系统性低估。

`_parse_response` 对结构错误抛错（整段本轮抛弃）、对未知类别（AI 幻觉，不在 allowed 集合）逐条 defer 进 retry_indexes：均不标记 processed、由下一轮回填重试。`finish_reason=length` 输出截断按消息数拆半递归重试（不可再拆则本轮抛弃）；传输失败/空响应/解析失败同样整段本轮抛弃。整批字符预算 `_MAX_BATCH_CHARS` 超限时超限消息**整条剔除**并并入 failed 重试（防"未分类却被标 processed"的静默丢失）。**时间提取截断 800 字**（`_TIME_MAX_MSG_CHARS`，与分类侧 `_MAX_MSG_CHARS` 对齐）：长消息的时间线索常落在前 300 字之后。**多时间点**：prompt 要求含多个时间点的消息把全部时间点列入可选 `times` 数组（{type,time,label}），`_parse_extra_times` 逐项校验（脏项丢弃、与主字段 (type,time) 去重、上限 20 项、label 折叠截断 40 字）；key 中的时间必须写绝对日期（合并后相对时间失去锚点）。

**无年份日期推断**：“X月X日/号”取与消息发送时刻**最接近**的那一次（无论已过还是未来）——任务清单里已过的截止日仍取当年（严禁滚动次年），明显更接近次年才取次年。**per-instance 观察记录**：`_parse_response` 返回四元组（多带 `observations`）——每条参与分类的消息一条 `ClassifyObservation`（include/exclude/uncertain/error + 输入摘要截断 80 字），挂 `ClassifyOutcome.observations`、由 classify 插件转入 `batch.classify_checks` 供观察型插件（benchmark recorder）在真实处理时点采集微调数据；全部失败路径（传输失败/空响应/解析失败/不可拆截断）同口径产出全批 error 记录。

#### briefdesk/plugins/classify/allocator.py

类别分配器（实例锚定的零训练分类，「就绪 + 待校准」组件）：类别指纹 = **原型向量集**（每类近 90 天最新 100 条样本的「title + quote」逐条嵌入，与去重嵌入文本同口径）而非规则文本——默认 prompt 是规则程序（含互斥排除句），余弦不建模否定/前置条件；分配 = 查询向量对每类原型取 mean-of-top-3 余弦，达到该类阈值才接受，多类达标取最高分；逐类阈值 = p5 覆盖 > 类内两两自相似 p5（`_p5_self_similarity`）> 全局默认 0.60，校准建议经 `scripts/calibrate_allocator.py`（recat_log 留一，输出 p25 建议表）回填 `THRESHOLD_OVERRIDES`。**recat 覆盖层**：纠错样本按 category_after 计入（weight=2）、与普通样本同 content 去重时胜出（等价「计入新类 + 从原类剔除同源」）。**冷启动回退**：嵌入未启用 / 样本为空 / 缓存空 / 查询嵌入失败 → `allocate_with_vector` 返回 None，调用方回退 API 链路。

重建（`rebuild`）从 items 主源 + recat_log 覆盖层合成样本（db 层 `get_category_sample_contents`/`get_recat_overlay_samples`），300s 节流合并（`force` 跳过）；类别改名/新增/停用经 `categories_changed` 事件（类别路由 fire-and-forget 发布、classify 插件订阅转锁外任务）触发重建。遥测：`allocator.rebuild/allocate/unmatched`。**本阶段不接入判定主链路**（旧 sysb 链路全程保留），消费方式 = 影子打分与留一校准。

#### briefdesk/plugins/dedup/engine.py

`DedupEngine`（显式实现 DedupService 服务端口）语义去重，判定管线：**image_urls 精确短路**（图片路径集合完全一致 → 直接判重、零 AI；同图重发是确定性证据，分类标题措辞变体不影响；集合相等而非子集，防多图卡片共享装饰图误判；**源限定 `_IMAGE_SHORTCUT_SOURCES`（当前仅 weflow-legacy**：该源图片消息无混合文本、同图必同文；qqflow 存在图片+文字混合消息、同图可配不同文字，不得短路——查询与缓存条目双方同属限定源才命中）→ **原文哈希精确短路**（`content_hash` = sha256(source_quote)[:16]，**仅对原文取哈希**：原文非空且非纯占位符（多片段化正则单源 `briefdesk.masking.PLACEHOLDER_ONLY_RE`，与 pipeline 入口过滤共用——qqflow 同文异图消息防误判 SAME；本项目超出上游的本地修正）时哈希全等 → 直接判重、零 AI，同时覆盖原文逐字节等价与标题+描述哈希等价两类精确判定）→ 候选选取（嵌入余弦 Top-K 以 `DEDUP_EMBED_FALLBACK_THRESHOLD` 召回，或余弦零候选时字符重叠单候选兜底，阈值 `config.dedup_similarity_threshold`——重叠度量为**字符 bigram Jaccard**（`_title_overlap`；单字符标题退回字符集 Jaccard。换度量 = 改判定行为：该分数同时是召回门禁与加权多数票票权，重标定流程见 `scripts/recalibrate_similarity.py`）；q_emb 由调用方锁外预计算，缺失一律降级字符重叠通道——存储锁内禁止远程嵌入，`ensure_cache` 懒加载兜底仅限进程首批次一次性场景）→ 门禁分级（normal ≥ `DEDUP_EMBED_THRESHOLD` 走 strong 短路/加权多数票；weak 区间 [fallback, threshold) 仅当无 normal 候选时参与，全员判 SAME 才判重）→ 同文本短路（≥ `DEDUP_STRONG_THRESHOLD` 候选 AI 判 SAME 即直接判重、判 DIFFERENT 只剔除该候选；strong 候选判定失败降级参与后续多数票（异常不抛穿、不构成短路命中）→ 其余候选**并行**送 LLM（`gather(return_exceptions=True)` 隔离：加权多数票中单候选 API 异常剔除出计权——既无 SAME 票也不占分母，全部失败退化为保守不判重——并打 WARNING，不中止整批；weak 复核中失败候选按反对票计；并行判定与异常整形单源于 `_collect_verdicts`（异常整形为 None + WARNING），两条容错策略差异留在各自调用点）。**判官单候选判定统一走 `_verdict_with_negcache`**：负向缓存（`briefdesk/negcache.py`）命中直接回 False 省掉 AI 调用，DIFFERENT 结论回填缓存——判定语义与直调判官完全等价；**加权多数票**（票权 = 候选相似度，SAME 权重和 > 总权重一半才命中；等权时等价原 >K/2 规则，单候选退化为一次判定）；AI 输出裸对象 `{"same": true\|false}`（解析器兼容旧版 `{"task":"dedup","data":{"same":...}}` 外壳）；`_ask_ai` 两次输出均无法解析返回 **None（判定未知）而非 False**——与 `_parse_same` 的 None 及 `_collect_verdicts` 异常整形语义一致，False 会把「最强证据从未成立」伪装成「已否证」令 strong 短路剔除候选、多数票分母悄然变小。无候选路径打 DEBUG 诊断（含 cosine/overlap top-1 差距；无候选是每条全新消息的常规路径而非异常，不占 WARNING）。检索通道**降级**（缓存无向量 / 维度不一致/ 余弦异常）是 WARNING，但三者都对进程内每条消息恒成立，故各带一个实例级一次性闸门（`_no_emb_logged` / `_dim_mismatch_logged` /`_cosine_fail_logged`），首条默认可见、其后降 DEBUG；三者不共用一个闸门，否则 numpy 真异常也会被压成 DEBUG 连栈都看不到。命中时合并 `source_group`（逗号分隔、精确匹配去重，群名互为子串不误判）——五条命中路径统一走 `_hit`，令「判 SAME 却漏合并 source_group」在结构上不可能发生；`check_dedup` 按管线阶段拆为 `_exact_shortcut`（纯内存精确短路）/ `_select_candidates`（候选选取 + 无候选诊断）/ `_judge_weak`/ `_judge_normal`（strong 短路与多数票耦合，同处一地）。`add_to_cache` 同步内存追加（嵌入由调用方在锁外 `preembed_batch` 预计算后传入，原文随条传入并按原文重算 content_hash）；向量落库由锁外 `flush_pending_embeddings` 批量完成。模块级单例 `dedup_engine` 暴露 `check_dedup`/`add_to_cache`（实验脚本兼容）。遥测：判官调用（`judge.dedup`）按条目自带来源（`CachedItem.source`）分维度——混合源部署下才分得清哪一路的去重判官在拖耗时。

#### briefdesk/plugins/merge/engine.py

会话内同话题片段合并判官（与去重互补的第二个 AI 判定）：同一会话里一个话题常由前后多条消息拼成（物品名/价格/运费各一句），逐条分类会各成一张卡。`judge_merge` 判断两张卡是否同话题片段（应合并为一张卡），输出裸对象 `{"merge": true\|false}`，失败保守返回 False（不合并）；`summarize_title` 在合并后依据「原标题+关键信息+原文引用」重拟概括性标题（输出裸对象 `{"title":"..."}`，失败/超长回退原标题）；两者解析器均兼容旧版 `{"task":"merge"\|"title","data":{...}}` 外壳。重拟标题 user 消息为**单遍占位符替换**（`_fill_template` 正则单遍，数据值含 `{key_info}` 类字面量不会被二次替换）。遥测：判官与标题重拟按**触发本次判定的新消息侧** source 分维度（生产是落库的新消息；基准恒记 `bench`——网页导出的用例会带着当时的真实源，混进去就污染生产桶），与余弦-真值记录同侧——两处口径不一致时「耗时按源分布」和「真值按源分布」指向不同的源，读数无法互证。

#### briefdesk/plugins/ocr/engine.py

RapidOCR（基于 ONNX Runtime，CPU 推理）图片文字识别。只接收图片字节（`ocr_image_bytes`/`ocr_images_bytes`），不接触 URL/HTTP/鉴权；下载归消息源客户端（`SourceClient.download_media`）。无文字图片（rapidocr 抛 `RapidOCRError`）视为“未识别到文字”返回空串，不向调用方抛错；引擎故障等其余异常仍向上抛（pipeline 侧对 OCR 调用有 try 兜底，单条失败不拖垮批次）。OCR 文本经 `mask_content` 脱敏后以 `[OCR]` 前缀**替换** content。懒加载单例引擎。**依赖可选**：rapidocr/onnxruntime 为 `ocr` extra（`pip install briefdesk[ocr]`），未安装时本模块不可导入、OCR 插件自禁用。

#### briefdesk/temporal/

时间解析器（语言无关内核 + 按语言规则包的分层架构）：协议与数据类型在包根（`TemporalParser` 协议、`ParsedTime`/`LexicalHint`/`ParseResult`——产出形状与 classify 的 sysc 时间提取对齐，date-only 或分钟级两种合法粒度）；语言相关物（词法模式、相对表达、词表、触发线索）只住规则包（现 `rules_zh.py`），新语言 = 新规则包。**影子运行**（`shadow.py`，`TEMPORAL_SHADOW=on` 开启）：解析器只记录不生效——sysc 完成后（classify 引擎 `_record_temporal_shadow`）把「sysc 产出 vs 规则解析产出」的逐字段 diff（missing/extra、粒度分布、强/弱词法线索、强线索漏检标志）追加到用户数据目录 `temporal_shadow/` 每日 jsonl；`summarize_shadow_file` 汇总覆盖率/漏检/误检，作为解析器切生效前定词表的数据依据。影子采集全部吞异常，绝不连坐管道。

#### briefdesk/announcements.py

应用级公告注册表——持续性条件的顶部横幅（如嵌入服务未启用/不可用）：`announce(code, level, message)`/`revoke(code)` 仅内容变化时发布 `announcements_updated` SSE 事件（失败重试不刷屏），`get_announcements()` 返回 since 升序快照。快照同时经 `/api/status` 的 `announcements` 字段下发。探测点：ai_provider setup（未配置 → `embedding_disabled`）与 `engine.embed_texts` 唯一咽喉（异常 → `embedding_unreachable`、成功 → 撤销）；dedup 判重候选选取（等长失配或余弦计算异常/缓存混维 → `embedding_dim_mismatch`，余弦通道跑通的后续判重撤销——同步层置位标志、`check_dedup` 的 async 层统一 announce/revoke）；vision 路由两个探测点——classify 含图请求级失败（`vision_fallback`，vision 成功撤销）与 pipeline 入口「vision 开启但 enrich 槽为空」（`vision_without_ocr`，配置组合守卫，`pipeline._check_vision_without_ocr`）。「条件解除方撤销」范式见 `vision_without_ocr`：`announce` 幂等（已置位且内容未变返回 False），WARNING 仅在首次置位分支输出，持续实时消息不逐批刷屏；enrich 阶段恢复或 vision 关闭时同函数走 `revoke` 撤销横幅，复发时自动重新置位——范式代码（逐字对应 `pipeline._check_vision_without_ocr`）：

```python
# 发现方置位：announce 幂等（已置位且内容未变返回 False）→ WARNING 只输出一次
if await announcements.announce("vision_without_ocr", "warning", "……"):
    logger.warning("AI_VISION_ENABLED 已开启但 ocr 插件未启用：图片不会送入模型")
# 条件解除方撤销：revoke 幂等（无公告时仅一次 dict 查询、不发事件）
else:
    await announcements.revoke("vision_without_ocr")
```

与 `lastWarning`（管道成功产出即清空的瞬态提示）互补；前端公告条 `#announcements` 复用 warning 横幅样式，× 关闭仅当次会话。

#### briefdesk/telemetry.py

最小遥测集（验收门基线测量的基础设施）：进程内计数器（`record(kind, source)`）与耗时样本窗口（`observe(kind, ms, source)`，上限抽稀保窗口、全量 count/total 独立累计）+ merge 余弦-真值明细（`record_cosine_truth(source, cosine, verdict)`，预筛门限 ROC 标定输入）。全部记录入口与读路径（`snapshot`/`format_summary`）兜底吞异常——遥测故障绝不连坐判定路径。AI 调用计时在 `ai_ports.chat` 统一挂（调用方传 `telemetry_kind` 标注任务维度，如 `judge.dedup`/`classify.sysb`；传 `telemetry_source` 标注消息源维度，读数按「指标 → 源」两层聚合，混合源部署才分得清是哪一路；取消单列 `.cancelled` 不进延迟分布，失败记 `.error`）。落盘用户数据目录 `telemetry/`：`latest.json`（验收门读数入口）、每日 `telemetry-YYYYMMDD.jsonl`（快照流）、每日 `cosine_truth-YYYYMMDD.jsonl`（标定明细，权威存储；内存只是待写缓冲，flush 增量追加）。写盘点只有轮询周期尾部（`poll_cycle` 汇总 + flush，30s 节流，失败后窗口内不重试防风暴）。

**开关与保留期**：`TELEMETRY_ENABLED`（默认开、重启生效）关闭时四个入口（`record`/`observe`/`record_cosine_truth`/`flush`）在**建目录之前**早退——不计数、不写入，已落盘文件原样保留（关闭不等于清理）。开关每次调用现读配置单例，不缓存成模块常量（缓存会把「重启后生效」退化成「导入时生效」），也不在热路径构造 `Settings()`（构造走密钥环）。`flush` 的执行顺序固定：开关门 → 节流 → 建目录 → 清理过期文件 → `snapshot()` → 条件写快照 → 增量写余弦真值；清理只删**直属且严格命名**的文件（快照 14 天、余弦-真值 180 天，本地日期口径，`latest.json.tmp` 一类中间文件不匹配），且随同步触发而非日历触发——空闲进程不清理是接受的，代价只是多留几天文件；余弦-真值留长是因为消费者（标定脚本）在仓外，静默删除等于丢掉预筛门限的唯一标定输入。快照为空（本进程无任何计数与耗时样本）时跳过 `latest.json` 与当日快照行：重启后首个轮询周期通常没有 AI 流量，无条件覆盖会把上一会话的验收读数清成空；待落盘的余弦真值不受该守卫影响，照常增量写入。汇总行打 DEBUG（默认 INFO 下每轮一行近千字符会把业务行冲散），验收读数以落盘的 `latest.json` 为准。

#### briefdesk/negcache.py

去重判官负向缓存（判官减负）：记录「完全相同的判官输入 → DIFFERENT」的确定性结论，命中时判官直接返回 False（该候选照常按 DIFFERENT 参与各自门禁计权），省掉一次 AI 调用。对子键 = `(query_key(title, quote), item_id)`——查询侧取判官输入文本哈希而非消息 id：判定是两段文本的函数，文本相同判定即相同；且查询消息在判定时点还没有 item_id。**只缓存 False**：None（判定未知）与 True（SAME 后通常触发合并改写）都不是可复用的确定性结论；候选缺 id（测试桩/异常形状）降级直通判官不写脏键。`NegativeCache` 实例归 `DedupEngine` 所有（基准引擎每用例新建即天然隔离），OrderedDict LRU 上限 `DEFAULT_NEGCACHE_CAPACITY`（5 万对量级）+ item 侧反向索引（item_id → 对子键集），失效统一「使该 item 全部对子失效」。

**失效钩子**：引擎内部两路径自动挂钩——`remove_items`（删除卡片全部路径单点收口）与 `add_to_cache`（条目文本变更/新建，覆盖合并重写与标题补写后置的批尾覆盖）；引擎外部触发源走 `invalidate_negcache`——recat 改类（merge 候选查询按 category 过滤而条目 id/文本不变，不会经过任何内部失效点）。过期忽略清理（`purge_expired_ignored`）经 `EVENT_ITEMS_PURGED` 事件 → dedup 插件订阅 → `remove_items` 收口。遥测：`negcache.hit/miss`（引擎判定入口）、`negcache.evict/invalidate`（类内）。

#### briefdesk/status.py

应用运行时状态 + 消息源注册表：`set_status`/`get_status_info`/`is_syncing`、`register_source_client`/`get_source_client`、`set_listener`/`get_listener`。pipeline/poll_cycle 与 server 都只依赖本模块（不互相依赖），避免业务层反向依赖 HTTP 层。**相对时间展示在前端**：卡片行 `relativeTime` 与状态面板 `relativeSync` 均由前端按 `msg_time`/`lastSync` 自行计算（`relativeTimeStr`/`itemRelativeTime`/`syncRelativeText`），本模块只下发原始时间数据。**同步进度（新增消息数）**：`SyncProgress` 快照（startedAt/newCount/pendingCount/processedCount/done）+ `note_sync_batch_start`/`note_sync_batch_done` 由 pipeline 入口/出口调用（单事件循环内同步原子，无需加锁），经 `get_status_info().syncProgress` 与 `sync_progress` SSE 事件下发，突发边界按 pending 归零划分；**startedAt 同突发内严格递增**（同微秒连续触发时 +1µs，`5e85d46`——前端以 startedAt 区分突发，相等时间戳会被误认成同一突发）。

#### briefdesk/config.py

`pydantic-settings` 从两个独立来源读取（项目根 .env 高于 UI 暂存文件；密钥型字段以 `SecretStr` 持有，repr/序列化自动掩码；解析链见「配置解析链」小节）。含 `plugins`（`PLUGINS`，默认 `[]`，JSON 数组，无通配语义，只过滤**可选插件**——不列出即禁用；核心插件恒装配，亦可在设置页「插件」面板逐个开关）、`plugins_required`/`plugin_path`、`db_path`（`DB_PATH`，默认 `paths.database_path()`——用户数据目录 `data/briefdesk.sqlite`；相对路径按 cwd 解析、`~` 不展开）、`server_port`（3000）、`backfill_hours`（24）、`log_level`（`LOG_LEVEL`，默认 `"INFO"`，logger.py 读取）、`telemetry_enabled`（`TELEMETRY_ENABLED`，默认 `true`，本地运行指标开关，重启生效）、`realtime_batch_max_count`/`realtime_batch_timeout_ms`（实时批缓冲，跨源公共）、`backfill_batch_max_count`（回填切批）、AI 模型等。

插件专属配置（`WEFLOW_*`/`WEFLOW_LEGACY_*`/`QQFLOW_*`/`RAG_*`）在各插件包的 `config.py`，不占 app 级配置——前缀归插件所有，核心 `Settings` 不得声明同前缀字段（会被 `build_settings_schema` 派生成「核心密钥」抢占插件条目）。

#### briefdesk/settings_base.py

`KeyringSettingsBase`——六个 Settings（app 级与 weflow/weflow-legacy/qqflow/rag/benchmark）的公共基类：`settings_customise_sources` 单点实现（来源优先级 init > 密钥环 > 环境变量 > 项目根 .env > 用户暂存文件 > 默认值）。两个 dotenv 层是**独立来源**，顺序取自 `settings_env.dotenv_layers()`（解析、`source_of` 与启动快照共用同一份定义）；项目 .env 只在源码 / editable 模式存在，wheel 模式不读任何隐式 .env。显式传入 `_env_file`（含显式 `None`）时完全取代两层，其显式性由 `__init__` 的 ContextVar 捕获——`model_config["env_file"]` 恒为 `None`：pydantic-settings 会**先**构造 DotEnvSettingsSource（构造即读文件）**再**调用来源钩子，「路径哨兵」写法会让文件在判定之前先被读一次（哨兵指向非法编码文件时直接抛错；wheel 模式下等于读 site-packages/.env）。

子类以 `ClassVar KEYRING_FIELDS`（字段名 → 环境变量名）声明密钥字段即自动挂 `KeyringSource`（非空才挂）；`model_config` 须注解 `ClassVar[SettingsConfigDict]`（经中间基类继承时 ruff 对 pydantic 模型的 RUF012 豁免不再传导），其余键（env_file/encoding/extra）由 pydantic 自动从基类合并、子类只需写 `env_prefix`。

#### briefdesk/plugins/weflow_legacy/normalize.py

Two normalization paths: `normalize_sse` and `normalize_rest` both produce **lists** of `InternalMessage`. 三源共用 `briefdesk/plugins/_common/short_filter.py` 执行短句分层预滤：源头仅硬丢弃撤回、系统消息、附件占位符、空串、纯表情/纯标点与固定纯寒暄白名单（如「好的」「收到」「+1」「ok」，保留孤立数字「1」），其余 1–4 字有效短句（如「已出」「50r」「运费aa」「改明晚」）放行进入 `raw_messages`；**图片消息照常保留**（`[图片]` passes SSE filter, `localType=3` + mediaUrl passes REST filter）供 OCR。SSE images require REST lookback for `mediaUrl`；weflow-legacy 上游无标准引用契约，`reply_to_msg_id` 与 `reply_quote` 默认留空。**文章卡片**（`localType=0x500000031`，公众号推送与群聊转发同格式的 `<msg><appmsg>` XML）：`parse_appmsg_xml` 提取 `mmreader/category/item[]` 的 title（缺省回退 title_v2）/summary/url（无 item 时退化解析外层 appmsg），`_article_messages` 按篇拆条（msg_id=`{serverId}_1..{serverId}_n` 文档序 1 起），content=「标题：…\n摘要：…」，原文链接存 `article_url`（不进 content）；REST 解析失败返回空列表（维持丢弃语义），SSE 解析失败按原文单条放行。回归：`tests/test_short_filter.py` 的 `TestShortFilter`。

#### briefdesk/pipeline.py

富化正文档案（enriched message archive，`enriched_messages`）保存处理时的 `msg.content`，与 `processed_messages` 标记同事务提交；写入失败或取消时一起回滚，避免标记已处理却丢失 OCR 正文。回归：`test_mark_message_processed_archives_content_in_one_transaction`、`test_mark_messages_processed_bulk_archives_content`、`test_archive_write_rolls_back_with_marker`。

去重阶段的重复与新增两条标记路径都传入富化后的单条正文，不以分类摘要或空串代替正文。单成员新增路径经 `insert_item_with_marker`、多成员聚合单元新增路径经 `insert_item_with_burst_markers` 在同一原子事务内写卡片、全组成员标记、各自单条档案与成员归属，成功后才更新缓存与 `batch.inserted`；档案失败或取消不能留下无法进入缓存的卡片，重试可完整写入。判重按单成员或多成员同事务标记，其它调用方的 `insert_item` 仍自行提交。回归：`test_dedup_marking_archives_enriched_content`、`test_new_card_archive_failure_rolls_back_and_retries`、`test_insert_item_with_marker_commits_once_and_keeps_real_id`、`tests/test_burst.py` 的 `TestBurstPipelineEndToEnd`。

`process_all_batches()` — 管道**骨架**（不 import 任何 AI/OCR 实现）：入口对每条消息统一盖章 `msg.source = client.name`（源身份单一权威点）并在首个 `await` 之前按 `(source, session_id)` 同步向跨调用传递屏障协调器 `_session_commit_tails` 预留调用级提交票据 → **统一过滤（自己发送（`IGNORE_SELF`，`msg.is_self` 由各源 normalize 盖章）→ 纯占位符图片（enrich 槽位为空即 OCR 未启用时，`image_urls` 非空且 content 为纯附件占位符的消息直接屏蔽——`PLACEHOLDER_ONLY_RE`（单源定义于 masking）整条仅由方括号片段构成，`[图片][图片]` 等多片段拼接同样命中；不标记 processed（⚠️ 但不落 raw、钉窗看不到、水位照常推进——重新启用 OCR 并不会自动重拉，需重新停用/启用会话清水位或 `BACKFILL_HOURS=-1` 全量回填才能找回）；图片+文字混合消息不受影响；vision 开启而 enrich 槽为空时置 `vision_without_ocr` 公告——announce 幂等防刷屏）→ 启用会话（空启用集 → 全滤——upsert_session 默认 enabled=0，全新安装/全部停用即常态空集，保持原监听器语义）→ 已处理，替代源内查重）→ raw_messages 批量落库（OCR 前原文，单事务；富化正文另存档案，不覆写 raw）** → `_split_batches` 按 `(source, session_id)` 边界保序切批（每批仅含单会话）→ 批间并行跑 enrich → 同人连发聚合构造 `classify_units` → 孤立短句分流（聚合后仍无图、无 `unit_vision_images`、非文章且不足 5 字的孤立短句单元记入 `classify_skipped_indexes` 跳过 classify，零 LLM 调用、零 `exclude` 观察；部分跳过时按严格子集坐标校验并以 `dataclasses.replace` 不可变重映射回 `bctx.classify_units` 单元坐标系，防浅拷贝二次映射与越界误入卡；全批跳过直接置空 `ClassifyOutcome`）→ classify 槽位（锁外全批并发）→ 按会话派生 `_drain_session` 消费者在锁外等待同会话跨调用前驱屏障后按批序号顺序串行执行 `before_run` → `_storage_lock` 内（提交前复查已处理状态 → dedup 判重/入库/缓存 → `_mark_skipped` 标记未选中与孤立短句单元全成员为 processed 并归档单条 `enriched_messages` 防钉窗 → post_insert 合并与检索落库）→ 批尾 `after_run` → 计数/状态/实时通知，不同会话互不阻塞。取消或早退的中间票据通过前驱回调延迟结清（保持传递屏障不断裂），外层 `finally` 兜底回收任务、释放票据并仅在已计数时补扣进度。回归：`tests/test_pipeline.py` 的 `TestSessionOrderedCommit` 与 `TestIsolatedShortMessageSkip`。

**双视图连发聚合与提交前并发交叠复查**：`_run_front` 在 `enrich` 前记录每条消息原始纯图标志，在 `enrich` 后经 `build_burst_units` 生成 `bctx.classify_units` 与 `unit_vision_images`，保留 `bctx.messages` 单条视图供 `enriched_messages` 与 `RagEngine` 单条粒度消费；按单元判定孤立短句跳过（多条不足 5 字同人连发合体达标后自然送审），送入 `classify` 与 `_split_retry` 时以 `BurstUnit` 为不可拆原子。`_drain_session` 进入 `_storage_lock` 后先复查 `are_messages_processed`，对并发前驱已完整处理的单元幂等跳过、对部分交叠单元按失败退让（不抢占已处理成员归属、不标记未处理成员已处理）。入卡、判重或排除均在同事务内提交全组成员 `processed_messages`、各自单条 `enriched_messages` 与可选扩展表 `burst_members`；分类失败单元整组不标已处理。回归：`tests/test_burst.py` 的 `TestBurstPipelineEndToEnd` 与 `TestMergeRagRestartCascadeChain`。

零产出（全部失败）不刷新 lastSync 且 `process_all_batches` 返回 False——poll_cycle 据此跳过水位推进（实时路径忽略返回值）；零产出语义以「返回值 False ⇒ 调用方跳过水位推进」表达。被滤自消息不标记 processed（可恢复路径同纯占位符图片：重新停用/启用会话或全量回填，非自动重拉）。**benchmark 暂停门闸**：`set_processing_paused(paused)` 置位后本函数顶部直接返回 False（批次保留待回填，不触 DB/AI），benchmark 插件 Web/CLI 共用（见 `plugins/benchmark/` 行）。阶段实现见 `briefdesk/plugins/{ocr,classify,dedup,merge}/`。

#### briefdesk/db.py

All SQLite via `aiosqlite`. **双连接 + WAL mode + foreign keys + busy_timeout（5000ms，双侧对称）**：连接初始化统一经 `_init_connection`（aiosqlite 连接 + row_factory + 默认 PRAGMA（WAL/busy_timeout/synchronous=NORMAL）+ schema 幂等初始化；`_init_connection` 自 connect 起全程受 try 保护并捕 `BaseException`（含取消）——PRAGMA 循环与 commit 也在 try 内，任一失败即关连接再上抛（aiosqlite 连接带非 daemon worker 线程，泄漏会让退出挂死）；主连接额外 `validate_schema` 与 `foreign_keys=ON`，向量连接免验证）——主连接（`get_db` 单例）+ 向量持久化专用连接（`get_embed_db`，`load_embeddings`/`upsert_embeddings` 走它，`_embed_lock` 语句级串行、游标先 close 再 commit、锁竞争指数退避重试 3 次——杜绝活动语句阻断 COMMIT 的 `cannot commit transaction - SQL statements in progress`）。DB path from `config.db_path`. Schema: `items`, `sessions`, `processed_messages`, `raw_messages`, `contacts`, `item_embeddings`, `categories`, `recat_log`（人工改类样本：item_id/改类前后/时间，供导出微调）, `filter_state`（筛选判定器第三态计数可选表：`(source, msg_id)` 主键 + uncertain_count/adapter_version/updated_at；CREATE IF NOT EXISTS 幂等补建、不进 EXPECTED_SCHEMA）, `enriched_messages`（处理时富化正文快照，与 processed 标记同事务提交；可选扩展表，不进 EXPECTED_SCHEMA）。助手 `note_filter_uncertain`（+1，adapter_version 只在建行时落——同条消息的计数溯源自首次判 uncertain 的判定器）、`get_filter_state`/`clear_filter_state`（判定翻案清行 = 连续计数归零）/`count_filter_state`（采集量盘点）；计数只在解耦链路开关 ON 时递增、开关拨动不重置。多源命名空间：sessions/contacts/processed_messages/raw_messages/enriched_messages 以 `(source, id)` 复合主键，items 以 `UNIQUE(source, source_msg_id)` 区分；所有相关函数签名首参为 `source`。schema 单一来源为 `init_schema` 的 CREATE TABLE；启动时若检测到已有数据库（存在任意应用表），会通过 `validate_schema` 严格校验表/列/类型，不匹配则记录 CRITICAL 并 FATAL 退出，不做自动迁移；`sessions.last_poll_ts` 为按会话增量轮询水位，NULL=待回填；`toggle_session` 启用会话时清空。`get_items_page` 用一条共享 CTE 语句，在同一套类别/状态/搜索/来源群/时间范围/截止状态/启用类别与会话条件及同一 SQLite 快照下返回稳定分页、完整条数/组数、来源群选项与下一偏移（日历区间查询 `get_calendar_items` 随 calendar 插件分发，见 `plugins/calendar/db.py`）。TypedDict row shapes (`ItemRow`, `ItemInput`, etc.). **`categories`**：用户自定义分类类别（name UNIQUE/prompt/color/enabled），空表时启动播种 `DEFAULT_CATEGORIES` 13 类（出厂启用 5 类、其余停用；v0→1 迁移补齐同款 13 类）；改名时同事务同步 `items.category`；`delete_category(purge_items=True)` 级联删 items/raw_messages/enriched_messages/item_embeddings（保留 processed_messages），调用方需同步清 dedup 内存缓存。color 由 `/api/items` 聚合携带，前端侧边栏/卡片/色板数据驱动渲染；类别图标不入库，由前端按 color 从预设色板（`_CAT_PALETTE`，颜色+图标组合）映射派生。**游标纪律**：新增查询一律经 `_fetchone`/`_fetchall`/`_cursor` 三个助手（db.py 内定义，游标 try/finally 自动 close）；流式迭代（async for）用 `_cursor` 作用域，需 rowcount/lastrowid 的 DML 同样用 `_cursor`（须在 with 块内读取），executemany 后必须 `await cursor.close()`——未终结语句会残留连接并可能阻断后续 COMMIT。`close_db` 同时关闭主连接与向量连接（aiosqlite worker 线程非 daemon，漏关解释器退出挂死）；close 后置 `_db_closed` 终态门闩，`get_db`/`get_embed_db` 一律抛 RuntimeError 拒绝重建——防关闭期残余任务复活连接。**多步写统一走 `atomic_transaction` 上下文管理器**（成功 commit、异常 rollback 后上抛——防悬挂事务被后续不相干 commit 收尾提交、部分写入提前可见；delete_items / update_item_merged / purge_expired_ignored（提交后对将删 ids 发布 `EVENT_ITEMS_PURGED`——直调 db 路径历史不发删除事件，订阅方失效去重负缓存等派生态）/toggle_session / update_category / delete_category / bulk_insert_raw_messages / update_items_verify / mark_message_processed / mark_messages_processed）；IN 列表分块统一走 `_execute_chunked`（`{placeholders}` 模板 + 可选 `extra_params` 前置参数，chunk 口径 `_SQL_VARS_CHUNK = 900`，防超 SQLite 变量上限整批崩；用点：are_messages_processed / delete_category 级联 / get_item_texts_by_ids /get_items_verified_flags / get_session_last_polls，update_items_verify/delete_items 已迁（fetch=False 逐块累计返回 rowcount，overload 按 fetch 字面量区分返回类型）。**默认分类迁移（PRAGMA user_version 门控）**：v0→1 补齐 5→13 类；v1→2 活动通知口径追加「面向全群的多项任务/材料提交截止通知（含各项截止日期）按本类收录」，仅更新仍等于旧版原文的行（尊重用户编辑），一次性不覆盖。

档案只为新处理的消息写入，旧库启动幂等补建空表，不回填存量消息；不加外键，允许未落 raw 的消息被标记。删除原文时，`delete_items`、`purge_expired_ignored` 与 `delete_category` 在同事务内以原文删除的相同谓词清理档案；`delete_items(keep_raw_messages=True)` 同时保留原文与档案。`raw_messages` 额外建立联合索引 `idx_raw_messages_session_ts ON raw_messages(source, session_id, timestamp)`（不改核心表列，不触碰 `EXPECTED_SCHEMA`，旧库启动自动补建）。回归：`test_archive_optional_table_not_in_expected_schema`、`test_mark_message_processed_archives_content_in_one_transaction`、`test_archive_rows_removed_with_raw`、`TestRawMessagesSessionIndex`。

**`burst_members` 可选扩展表、合并归属转移与上下文回填**：`init_schema` 幂等补建 `burst_members(burst_id, item_id, source, msg_id, member_idx, created_at)` 及索引（不进 `EXPECTED_SCHEMA`）。`insert_item_with_burst_markers` 同事务写卡片与全组成员标记、单条档案及成员归属（唯一键冲突绝不覆盖已有归属）；`merge_absorbed_item` 在单事务内更新存活卡、将吸收卡全部成员及单条头消息归属转移至存活卡并删除被吸收卡；`delete_items`、`purge_expired_ignored` 与 `delete_category(purge_items=True)` 共用事务内无提交级联助手 `_delete_items_cascade` 同步清理 `burst_members` 关联全部成员的 `raw_messages` 与 `enriched_messages`（保留 `processed_messages`，不误删 `item_id=""` 记录）。`get_all_item_texts` 与 `get_item_texts_by_ids` 共用 `_attach_image_shortcut_flags` 结合 `burst_members` 与 `raw_messages` 计算 `allow_image_shortcut`，`routes_items._resync_dedup_cache`、`DedupEngine`、`MergePlugin` 与 `_ProbeDedupEngine` 全路径透传并双侧收窄图片精确短路（仅纯图片占位符或纯 `[OCR]` 无人工文字时命中）。`get_context_messages` 优先 `LEFT JOIN enriched_messages` 回填单图及多段纯图占位符（`[图片][图片]`）的单条 OCR 正文，缺失时回退 `items.source_quote`。`RagEngine` 的实时 `run()`、`_backfill_bodies()` 与 `_pending_content()` 三入口统一以核心 `items` 与 `burst_members` 为 `item_id` 权威，`run()` 即时重定向既有被吸收 chunk，`maintenance_gc()` 同锁序对账兜底。回归：`tests/test_burst.py` 的 `TestMergeRagRestartCascadeChain` 与 `TestImageShortcutContextCascadeAndExport`。

#### briefdesk/server/

FastAPI HTTP 服务子包（按职责分组的模块）：`app.py`（FastAPI 实例）、`middleware.py`（Host 白名单 + 同源校验 + CSP 头；CSRF 收口：/api 变更请求 Origin/Referer 双缺失直接 403，不再静默放行）、`web_plugins.py`（Web 插件注入点）、`routes_items.py`（核心数据路由）、`routes_categories.py`（类别管理）、`routes_settings_env.py`（启动配置与环境键的设置页路由：`GET/PUT /api/settings/env`、密钥的 `POST/DELETE /api/settings/secrets`）、`media.py`（媒体代理）、`static.py`（SPA 托管）、`callbacks.py`（会话刷新回调）。**组装顺序有语义**：`__init__.py` 按 中间件 → 插件路由 → 核心路由 → 类别路由 → 媒体代理 → SPA mount 依次导入（web_plugins 必须先于 static，否则被 SPA 兜底截胡；`# ruff: noqa: I001` 豁免排序）。

Routes: `GET /api/items`, `POST /api/items/:id/verify`, `POST /api/items/:id/recategorize`（手动修正分类，仅允许改到启用类别；锁外调 `ctx.dedup.invalidate_negcache`——改类使 merge 候选按 category 失配而条目 id/文本不变，须经外部失效口清判官负缓存）, `POST /api/items/batch`（批量 memo/ignore/unverify/delete；delete 在存储锁内删库并发布 `EVENT_ITEMS_DELETED` 清去重内存缓存，非 delete 分支同样持锁；审核态变更统一经 `_resync_dedup_cache`：进入忽略态发 `items_deleted` 清缓存，退出忽略态（unverify/memo，单卡与批量同口径）幂等回加缓存——此前单卡恢复与批量转备忘漏回加，相似新消息会重复建卡直到重启）。

**server 写路径统一持 pipeline 存储锁**：类别 create/update/toggle/delete 全端点、api_verify、sessions toggle、recategorize（`update_item_category` 读-改-写多步事务）、上述 batch，以及 reminders 的 set_reminder 与 sessions/refresh 的落库段（后者回调内持锁、网络拉取在锁外）——单连接隐式事务下锁外 commit 会把管道未完成的多步写一并提交（部分写入提前可见）；verify(-1) 同样在锁内发布 `EVENT_ITEMS_DELETED` 同步清去重内存缓存, `GET /api/export/items`（CSV 导出，筛选参数与 `/api/items` 一致）, `GET /api/export/recat-samples`（导出人工改类样本 jsonl/csv，内容已脱敏；两处导出均经 `_csv_cell` 公式注入转义——`=`/`+`/`-`/`@`/TAB/CR/LF 前缀前置单引号）, `GET /api/backup`（SQLite 在线备份下载，WAL 安全可运行中执行）/`POST /api/restore`（上传校验后暂存 `{db_path}.restore-pending`，重启应用生效；临时文件必须落在库文件同目录——`os.replace` 不允许跨文件系统，mkstemp 缺省走系统 TEMP 时与 DB_PATH 跨盘（Windows 典型）必然 WinError 17 使恢复整体不可用；启动应用时原库先改名为 `{db_path}.pre-restore`（三件）再替换，替换失败自动改回并保留 pending（改回本身失败也不抛出：副本与 pending 都保留，下次启动检测到「主库缺失且存在副本」先补完回滚再重试恢复——否则下次启动会把这份唯一副本当上一代副本删掉）；副本只留最近一代、下次恢复覆盖，含隐私数据，与 `*.sqlite` 同口径 gitignore）, `GET /api/sessions`, `POST /api/sessions/:source/:session_id/toggle`, `POST /api/sessions/refresh`, `POST /api/sync`, `GET /api/context`（`source`+`session_id` 查询参数）, `GET /api/status`, `GET /api/stream` (SSE push channel), `GET /api/media/:source/:path` (媒体代理，经对应源的 `SourceClient.download_media` 转发；`MediaError` → 404；Content-Type 白名单：仅魔数嗅探命中的安全位图 png/jpeg/gif/webp/bmp 内联，其余一律 application/octet-stream + Content-Disposition attachment——扩展名不可信，封死伪装 SVG/HTML 的 XSS 面), `GET /api/subject/items`（主体时间线，核心视图保留），`/api/rag/*`（rag WebPlugin 注入：ask/status/reindex，详见插件行）, 类别管理：`GET /api/categories`、`POST /api/categories`、`POST /api/categories/:id/update`、`POST /api/categories/:id/toggle`、`POST /api/categories/:id/delete`（body `purgeItems` 控制级联删除，级联后发布 `EVENT_ITEMS_DELETED` 清 dedup 内存缓存），启动配置：`GET /api/settings/env`（核心 schema 从 `Settings.model_fields` 自动生成，并合并全部已发现插件的可选 `settings_schema()`；返回生效/暂存/来源徽标、插件开关数据 `plugins`（声明元数据 + 期望启用态 + 当前进程装配状态）、密钥状态和暂存文件路径）、`PUT /api/settings/env`（批量暂存，动态 schema + 类型/约束校验 + PLUGINS 依赖/互斥复检（`validate_selection` 不合法返回 409 + issue 明细）+ 原子写；响应携带受影响键的最终 staged/source，供前端行级贴片 + 单写锁，`null`=恢复默认；text 型值拒绝 CR/LF 与「 #」——值含换行会被回读拆成独立 KEY=VALUE 行，可借任一 text 字段注入白名单外配置甚至密钥，绕过「暂存文件只存非密钥键 + 密钥走 keyring」分层）、`POST /api/settings/secrets`、`DELETE /api/settings/secrets/:name`（keyring 写入/清除；明文永不下发，fake keyring 守卫见 tests/test_settings_env.py）。

**Web 插件注入点**：`GET /api/plugins`（插件装配摘要，前端设置区与入口可见性据此渲染；每项含 `has_frontend`——插件是否声明前端资源，前端加载器据此只对带前端的插件注入 `ui.css`/`ui.js`，避免无资源插件的 404 触发浏览器严格 MIME 检查告警）、`GET /plugin-assets/{name}/{path}`（插件静态资源，目录穿越/非法路径一律 404，且 404 返回纯文本而非 JSON——本端点服务 `<link>`/`<script>` 资源请求）、`register_plugin_assets`/`set_plugins_info_callback`/`set_settings_schema_callback`/`include_plugin_router`（展开 APIRoute 插到 SPA mount 之前——新版 Starlette 的惰性 `_IncludedRouter` 会被 SPA 兜底截胡；按 `id(router)` 幂等，重复挂载跳过）日历/提醒路由位于 `plugins/{calendar,reminders}`。

`/api/items` 接受 `sourceGroup`/`minMsgTime`/`hideExpired`/`filterNow`，并返回与完整过滤条件一致的 `totalCount`/`groupCount`/`sourceGroups`/`hasMore`/`nextOffset`/`filterNow`；启用隐藏截止时，客户端在同一分页链复用服务端首次返回的 `filterNow` 以固定时间边界。侧边栏计数仍为全局口径。Serves `briefdesk/ui/` with SPA fallback（except 改捕 `starlette.exceptions.HTTPException` 基类——原 fastapi 子类 except 恒不匹配、fallback 从未生效；path 反斜杠归一化后再判 api/前缀（Windows starlette>=1.3 行为）；带扩展名的资源请求 404 即 404、不回退 index.html——避免 200 + text/html 应答脚本/样式触发严格 MIME 告警）。 仅保留 `set_refresh_sessions_callback` 注入点；状态查询走 `briefdesk.status.get_status_info`，同步走 `briefdesk.sync.trigger_sync`。

#### briefdesk/plugins/calendar/plugin.py` + `router.py` + `db.py

`CalendarPlugin`（显式实现 WebPlugin）：`/api/calendar` 日历视图路由（区间带开始/截止卡片，排除已忽略）；**数据访问随插件分发**——`db.py` 的 `get_calendar_items`（start/end/extra_times 任一命中区间，`_extra_times_in_range` JSON 过滤）属日历专属查询，不在核心 `briefdesk/db.py`；`asset_dir()` 返回插件包内 `ui/`（**日历完整前端**：`ui/ui.js` 自建侧边栏入口（核心 `index.html` 的 `#nav-top` 工具容器首位——搜索框正下方、过滤条与分类导航之上，横线分隔，恒排问一问之前；旧核心无容器时回退「订阅」前）/视图容器/浮层并注册核心视图钩子、`ui/ui.css` 日历样式，经 `/plugin-assets/calendar/` 由核心加载器注入，核心 `briefdesk/ui/` 无任何日历前端残留——由 tests/test_web_plugins.py 的核心前端边界守卫测试覆盖）；区间查询 LIMIT 后置——SQL 不截断、内存过滤后应用 `_MAX_CALENDAR_ITEMS = 1000`（防 NULL 时间 extra_times 干扰行把真命中卡片挤出结果集），路由参数经 `date.fromisoformat` 真实日期校验；卡片行相对时间由前端计算（后端不再附加）。

#### briefdesk/plugins/reminders/plugin.py` + `router.py

`RemindersPlugin`（显式实现 WebPlugin）：`POST /api/items/:id/reminder`（设置/清除卡片提醒，aware→本地墙钟换算、参数校验）与 `GET /api/reminders/due`（到期提醒轮询）；`asset_dir()` 返回插件包内 `ui/`（**提醒完整前端**：`ui/ui.js` 自建卡片「提醒」按钮/菜单、设置弹窗「通知」面板自动提醒控件与到期轮询定时器，经核心 `registerItemRowExtension` 行内扩展钩子接入 `renderItemRow`/`renderCard` 动作区与 `handleRowAction`，`ui/ui.css` 提醒菜单样式，经 `/plugin-assets/reminders/` 由核心加载器注入；核心 `briefdesk/ui/` 无任何提醒前端残留——由 tests/test_web_plugins.py 的核心前端边界守卫测试覆盖）。

`GET /api/reminders/due` 返回项经 `db.get_items_verified_flags` 批量补查合并 `is_verified`（核心查询契约不变、游标纪律收口在 db.py；前端据此决定「查看」跳转目标）；`POST .../reminder` 清除分支限定 `remind_at IS NOT NULL`——对无提醒卡片清除返回 False（多标签页「先清后通知」互斥判据）；前端首次设提醒申请桌面通知权限，到期「查看」定位跳转（备忘录卡进备忘录视图，其余卡定位主列表高亮）。到期检查在页面隐藏且无桌面通知权限时**不清除**（否则提醒被静默消费），`visibilitychange` 回到前台立即补查；重设提醒会清掉本地「已通知」标记，同卡可再次触发。

#### briefdesk/plugins/benchmark/

实验性基准插件（可选插件，默认禁用，显式实现 WebPlugin + StagePlugin 双能力）：`/api/benchmark/*` 路由 + 自带前端（设置弹窗内运行，前端轮询门控——仅设置弹窗打开或基准运行中保活 3s 轮询）+ CLI 入口（`python -m briefdesk.plugins.benchmark.cli`）+ 插件自有配置 `briefdesk/plugins/benchmark/config.py`（`BENCHMARK_` 前缀归插件所有，经 `settings_schema()` 自动出现在设置页）。

**基准运行的进程级隔离**（`supervisor.py` 父进程侧 + `runner.py` 子进程侧）：

1. **启动**：`supervisor.start()` 在「判定 → 登记」之间不留 await，两个并发 POST 只会起一个运行；随后建运行目录 `paths.benchmark_runs_dir()/<时间戳>-<run_id 前 8 位>/`（用户缓存目录）、把 `meta.json` **先落盘**（被杀/崩溃的运行也要能被识别成「历史结果」而不是残目录）、把用例快照进运行目录（包内示例在前、用户用例在后，同名以用户为准）、关闭父进程侧的 `run.log` 句柄，再 spawn 子进程（`python -m briefdesk.plugins.benchmark.runner`）。父进程**生效中**的 benchmark 非密钥行为配置（模型、推理/JSON/视觉/分类输出、嵌入与去重参数）经环境变量下传：设置页改动是「暂存、重启后生效」，子进程若自己读 `.env` 会拿到尚未生效的值；密钥不下传，子进程走自己的钥匙串。报告记录这些配置的快照，但不记录 API 地址或密钥——只记**脱敏后的供应商归类**（`chat_provider`/`embed_provider`，取值 `ollama`/`deepseek`/`custom`，空配置为空串）：同模型名打到本机与云端的结果不可互比，只记 `model` 会让事后对账把两轮当成同配置比较；而完整 URL 含主机名与端口，属隐私面（报告 JSON 长期落盘、也可能被贴进 issue）。
2. **运行期**：父进程只做三件事——按 `progress.jsonl` 的**行数增长**判进展（阈值按 `BENCHMARK_RUN_STALL_SECONDS × --progress-every` 放大，因为进度是节流写入的；`--progress-every` 只在 CLI 直跑时由参数给出，Web 路径恒为 1、等于不放大）、终态行落盘后的宽限 kill、可选的总时长上限；取消/超时/无进展一律经**本进程持有的句柄**终止。**采用时点**：`start` 解析成功时把 `pause_pipeline` / `run_timeout_seconds` / `run_stall_seconds` 冻结进 `_Run`，监控协程只消费这份快照——运行中改配置不影响已发布的运行（改的是「下次运行采用」，由 `expected_*` 表达，设置页 `current` 显示「本次基准运行采用」）。`BENCHMARK_KEEP_RUNS` 不同：它在**每次运行目录轮转**时重新读取，作用于下一次清理，不进运行快照。`_finish` 先撤销 `_current` 再轮转——轮转抛错也不让已结束的运行继续以 `current` 身份露出。子进程在自己的库上跑（`--db` 就是它自己的路径，起进程时单例为空，不可能碰到生产库），产物写进运行目录：`progress.jsonl` / `report.json` / `report.html` / `run.log`。
3. **收尾**：判定三态——`completed`（终态行 + 两份报告齐全）/ `failed-recorded`（有 error 终态行，报告可能缺失）/ `aborted`（没有终态行，父进程在 `meta.json` 里补记原因）。退出码只承诺「0 成功 / 2 用法错误 / 非 0 其它」。报告端点只认最近一次 **completed** 的运行目录；轮转保留 `BENCHMARK_KEEP_RUNS` 个，但**最新一个已完成的永不删除**（报告页依赖它）。

界面侧：运行期间父进程**不重定向自己的连接**、也没有任何闸门，界面照常可用；只是把生产管道暂停（`benchmark_paused` 公告）——实时消息延后到下轮回填，结束后如未开启周期同步需点一次同步。手工 CLI（`python -m briefdesk.plugins.benchmark.cli`）与子进程同口径：自建临时目录作库、改指 `config.db_path`、建表并按数据集换类别、注入 AI 端口，退出先关连接再还原路径与删目录。用例与产物落用户目录：网页导出与「记录导出」写 `BRIEFDESK_DATA_DIR/benchmark/cases/`、CLI 报告默认写 `benchmark/reports/`、运行目录在缓存目录；缺省用例查找为「用户用例目录 → 包内示例」，显式 `--cases-dir` 只查该目录、不回落包内示例。

**五功能套件、顺序会话流回放与来源闸门**：`briefdesk/plugins/benchmark/schema.py` 作为单一事实源定义五功能 `FEATURES = ("classify", "dedup", "merge", "attach", "title")` 与回放模型 `ReplaySessionCase`，同时承载包内安装态可用的无 I/O 确定性证据哈希单点（`safe_prefixed_hash`、`compute_session_key`、`compute_session_cluster`、`extract_case_evidence`）及统一规范摘要 `canonical_case_digest`（消除运行态对 `scripts/` 的反向依赖）。每条用例除受控 `origin`（`manual` / `recorder` / `cards` / `synthetic`）与内容派生 `batch_fingerprint` 外，新增显式 `source_kind`（`real` / `synthetic` / `unknown`，缺省 `"unknown"` 绝不默认视作 `"real"`）；`export_fromweb` 仅在可信生产采集路径显式传 `source_kind="real"`，缺省不洗白外部来源。`ClassifyCase` 支持只读 `context` 列表（非空时经 `classify_case_identity` 参与 `stable_case_id` 派生防碰撞）与 `standalone` / `burst` / `ctx_rescue` / `ctx_distractor` 切片；`AttachCase` 评测拆分为三层（Layer 1 规则检索严禁修补缺失头卡，独立报告 `retrieval_positive_recall` 与 `retrieval_decision_accuracy`；Layer 2 经核心无状态模块 `briefdesk/attach_judge.py` 调附着判官且未知返回记 `error`；Layer 3 调 `briefdesk.temporal.rules_zh.parse` 验证幂等追加与头卡旧时间保留）。`briefdesk/plugins/benchmark/replay.py` 经独立隔离子进程（独占临时数据、缓存和设置路径，移除继承的 `DB_PATH`，首次打开前按 `--db` 改指临时库，`PLUGINS` 与 `PLUGINS_REQUIRED` 均设为 `[]`，单 DB 生命周期例间清表并播种启用 `sessions` 与 `categories`，按源专用伪客户端保持消息来源）驱动真实生产管道核对终态卡片集合、连发完整率与噪声泄漏。`BenchmarkPlugin` 位于 `post_insert` 槽末尾（`priority=100`），通过锁外 `after_run` 采集 `batch.attach_checks`，历史四功能报告在终端与 HTML 渲染中无缝兼容。回归：`tests/test_attach_judge.py`、`tests/test_benchmark_attach_and_replay.py`、`tests/test_build_offline_candidates.py`、`tests/test_judge_evidence_and_training_v2.py`。

`export_fromweb` 是来源字段的单点写入处（默认 `origin=cards` + 按内容派生指纹；recorder 复用时显式传 `origin=recorder` 且仅可信生产路径显式传 `source_kind="real"`），写入为**合并语义**（按 `(origin, id)` 合并、同源新覆盖旧）。离线候选工具 `scripts/build_offline_candidates.py` 以只读 URI（`mode=ro`）从 `raw_messages` 与 `enriched_messages` 复用 `burst_params_for_debounce` 正序切片产出 `classify`/`attach`/`replay` 候选（输出强制位于仓库外）；`scripts/mark_benchmark_manual.py` 覆盖五功能与 `--replay-candidates`，硬拒非 `real` 来源、保护 `*.candidates.json` 源文件、支持 61–66 拒绝码与交互 `e` 键人工修正（切换 `attach.head` 自动重派生 ID 并保留 `parent_case_ids`），在 `annotations.log` 写入 `digest_version=2` 的 `canonical_case_digest` 最终落盘摘要。消费侧 `scripts/eval_denominators.py` 对验收分母执行 `origin="manual"`、`source_kind="real"` 与最终审计摘要三重校验；跨任务互斥覆盖 `fingerprint`、`case_id`、底层全成员 `message_key`（经 `ItemText` / `DedupService.add_to_cache` / `CachedItem` / `DedupCandidate` / `DedupCheck.query_member_msg_ids` / `MergeCard` / 审核恢复回加 / 合并回写 / `import-current` 全链闭合，且不破坏 legacy `dedup` case ID）及 `--cluster-granularity session|day`（`day` 严格用多日桶 `session_clusters` 绝不以 `session_keys` 兜底），严格先校验后写 `--out`。训练导出全路径默认硬拒 `origin="manual"` 黄金验收集入训（计 `acceptance_case_forbidden`），升级至 `filter-record-v2`（含上下文与连发）与三任务 `export_judge_training.py`（`dedup`/`merge`/`attach` + `--format canonical` 未截断脱敏 `judge-canonical-v1`），同例实现实体对齐及正文受控姓名与群名替换（歧义名替换 `[PERSON]`/`[GROUP]`），每条记录 `provenance` 无损落盘 `session_keys` 与 `session_clusters` 哈希并过精确路径白名单 PII 自检。**数据集裁剪**（`scripts/prune_benchmark_cases.py`）：按 id 删除用例的专用工具，默认 dry-run、必须显式 `--apply` 才写盘。

离线候选工具在 `mode=ro` 连接的首次查询前执行 `BEGIN`，在同一快照中读取 `enriched_messages`、`raw_messages`、`burst_members` 与 `items`，取完即结束事务并关闭连接。只读模式本身不保证跨查询一致；并发合并可能让新卡片正文配上旧成员，导致已吸收消息被误判为未成卡。回归：`test_offline_candidates_share_one_wal_snapshot`。

`eval_denominators.py` 按每份训练清单、每条 JSONL 记录和每条入选用例核对主 ID、批次指纹、消息、会话和日桶证据，父项只补充碰撞检查。新协议的主标识显式损坏时拒绝读取；旧产物、残缺证据及 `--training-ids` / `--training-fingerprints` 清单只能按已有证据只读排查，认证降级时不写 `--out`。未指定任何训练输入时仍可导出未剔除同源的对照基线。输出不得与本次读取的用例、训练文件或 `@` 清单指向同一文件，独立旧输出可替换。回归：`test_damaged_jsonl_row_rejected_even_after_complete_row`、`test_partial_evidence_still_filters_but_cannot_export`、`test_comparison_output_cannot_replace_read_inputs`、`test_comparison_output_rejects_input_alias`。

**训练脱敏策略**：清单的 `masking_policy_version=training-export-v2` 表示全例对齐、原文单遍名称替换、歧义占位与标识闸门。它独立于清单结构 `training-export-manifest-v1`、`evidence_version=2` 和各记录的 schema。旧策略 `training-export-v1` 的证据仍按实际完整性核对，但不会自动升级脱敏保证；需要新策略时必须重导。回归：`test_masking_policy_is_independent_of_evidence_version`、`test_export_help_matches_records_and_manifest`。

判官 SFT 和 canonical 共用完整原文净化后的标题与正文，缺省标题从净化后的正文派生。`TrainingSanitizer.canonical_metadata` 仅处理原始身份元数据，避免把假名前缀「同学」再次当作显示名。判官 CLI 在构造记录时遇到 `PseudonymError` 只显示固定诊断，退出码为 2，不回退明文、不替换旧产物。回归：`test_judge_alias_prefix_is_not_replaced_twice`、`test_registry_failure_preserves_export_pair`。

**训练数据导出管线**（`scripts/export_training_common.py` 共享单点 + `export_judge_training.py` / `export_filter_training.py`）：三个脚本入口只在**源码直跑**时做源码根引导（`python scripts/xxx.py` 在无 `PYTHONPATH` 的干净环境可直接运行；作为 `scripts.*` 包导入时不改 `sys.path`，同时确保直跑导入的是本工作树的 `briefdesk` 而不是别处 editable 安装）。输出默认落在 `paths.user_data_dir()/training/`，显式 `--out` 落在仓库工作区（`.git` 祖先、源码树根或符号链接指向工作区）会被拒绝——训练数据含真实群聊内容，写进工作区下一次 `git add .` 就带进提交；源码树发现从模块文件位置真实推导（测试用临时假源码树覆盖发现路径，不替换发现函数）。共享单点负责：用例扫描（文件名兼容 `<feature>.json`/`.fromweb.json`/`.example.json`，通过公开的 `get_case_model(feature).model_validate` 逐条校验，坏文件与非法用例分别计数。扫描器自行生成脱敏校验诊断，不回显未校验的 ID 或正文；分类期望下标重复按用例计，越界按下标计。回归：`test_error_diagnostics_hide_unvalidated_case_id`、`test_duplicate_expected_index_rejected_and_counted`、`test_out_of_range_expected_indexes_reject_case_and_count_each`）、脱敏（生产假名化注册表注入且导出侧用零合并窗口；**在原始文本上先按完整 token 边界整体替换**——已知前缀 token 与无前缀高熵长串都先于掩码识别，避免先掩码把串切成占位符残片；再走 `mask_content`；最后高熵兜底）、写盘前 PII 自检（命中即中止并列出字段路径，不回显原文；`provenance.case_id`/`batch_fingerprint` **不做任何重映射**：派生用例 id 必须与按 feature 用 `store.stable_case_id` 从消息/候选身份重算的值逐字节一致（或属于受控手写 id 形状），批次指纹必须通过「16 位小写 hex + 无 11 位连续数字」闸门；校验失败整例跳过并计 `case_id_mismatch`/`unsafe_case_id`/`unsafe_fingerprint`，观察来源无法重算时同形状闸门不过则计 `unsafe_observation_id`/`unsafe_fingerprint`——保留原值使训练与评测两端 id/指纹逐字节一致，`eval_denominators` 的 `--training-ids/--training-fingerprints` 对合并批次与观察来源都能正确剔除；被占位符切碎的残片按「连续 ASCII 片段 + 官方占位符」整链拼接判定（链内全部残片合计 ≥20 字符且香农熵 ≥3.5），单占位符/多占位符链共用同一逻辑）、内容派生批次指纹互斥（与 `eval_denominators` 同口径）、`<out>.manifest.json`（来源文件 sha256、条数、指纹清单、prompt 来源标识、脱敏策略版本、跳过/缺失计数、`data_sha256`）与**顺序原子替换**（数据与 manifest 两临时文件就绪后按「数据 → manifest」顺序替换；这不是跨文件事务——崩溃或并发下两文件仍可能不一致，一致性由消费端校验 manifest 的 `data_sha256` 与数据文件摘要兜底；manifest 失败时回滚数据并明确报告状态，连回滚都失败时保留新数据与含新 manifest 的临时文件作为可恢复材料。回归：`test_pair_commits_both_and_stamps_data_digest`、`test_second_replace_failure_rolls_back_data`、`test_rollback_failure_reports_state_and_keeps_material`）。判官导出直接 import 生产 `JUDGE_PROMPT` 与 user 消息组装函数（dedup 的组装从 `_ask_ai` 内联抽成共用函数，merge 描述复用生产 400 字截断），逐字节一致性由 mock `chat` 回归与独立字面量快照共同钉住（只互相比较的话生产与导出同时漂移仍会绿）；多候选正例因逐候选真值未声明而跳过计数。筛选导出只产 prompt 无关的 `filter-record-v2` canonical 数据（`prompt_template_id: pending.stage4`），不复制生产 prompt；recorder 用例的非 expected 条目无法区分 exclude 与 uncertain/error，跳过计数而不改标负样本；观察指纹在读取阶段即校验（类型 str、strip 非空、16 位小写 hex；空白计 `missing_fingerprint`、形状或长数字段不符计 `unsafe_fingerprint`），观察自带 case_id 必须匹配派生形状（无长数字段）否则整条跳过计 `unsafe_observation_id`（保留原值、不改写）；观察文件路径与 sha256 一并进 manifest；`--dry-run` 不写输出、不写假名化注册表，也不打开原文库（观察记录不展开，避免 WAL 辅助文件被创建）。回归：`test_dry_run_writes_no_files`、`test_dry_run_observations_skips_database`。`--out`/manifest 目标若与本次读入的输入（用例文件、观察落盘、join 的原文库）重合则拒绝写出——覆盖输入会让下一次导出把训练产物当成坏用例/坏观察；独立训练产物仍允许覆盖。回归：`test_out_must_not_overwrite_source_case`、`test_out_must_not_overwrite_observation_input`、`test_out_must_not_overwrite_joined_database`。用例与观察文件只读一次字节、解码/解析/摘要共用同一份快照（防读取后原子替换造成来源摘要与内容不一致），扫描诊断只输出文件名/下标/字段路径/错误类型而不回显用例 id 与输入值。回归：`test_source_digest_and_parse_share_one_read`、`test_observation_source_digest_uses_single_read`、`test_error_diagnostics_hide_unvalidated_case_id`。判官 merge 描述先对完整描述脱敏、再走生产 400 字截断（先截断会漏掉跨边界的密钥残片）。回归：`test_merge_secret_crossing_clip_boundary_scrubbed_before_clip`。无原生批指纹的手写/示例用例回退加载器派生的来源文件指纹，最终值仍过形状闸门。回归：`test_unstamped_cases_use_loader_derived_fingerprint`、`test_package_examples_export`。

写盘前必须过 `schema.load_dataset_file` 的结构校验，且**待删 id 未全部命中即整体拒绝**（部分删除会让 "重复已清理"的结论不成立；一条都没命中通常意味着选错了文件——用例 id 前缀形态相近）。用途是去掉逐字重复的用例：同一份证据计入分母两次，同一张历史卡片还可能同时支持 `same=true` 与 `same=false`。**classify 处理记录采集**：recorder 经 `build_classify_cases` 把批级 `ClassifyObservation`（classify 引擎产出、`batch.classify_checks` 携带）聚合为一条 ClassifyCase（per-instance 期望挂 expected 列表，**只收 include**——uncertain/error 无类别真值不入评分，其存在记入 note 供训练导出侧盘点）。**观察落盘**：与节律导出同一时机把 per-instance 观察（outcome/category/key/quote、本批用例稳定 id 与批次指纹）追加到用户数据目录 `training/classify_observations-YYYYMMDD.jsonl`，只存判定要素、不落完整正文（训练导出侧按 `(source, msg_id)` 只读 join `raw_messages`）；批次指纹在导出时统一改写进观察缓冲为本次写出的 classify 用例文件整批指纹（写盘失败或开关关闭时缓冲保留，重试仍用同一口径；多批累积后训练指纹与评测指纹咬合，另有 `case_id` 供 id 级对撞）；追加前先解析尾片段：完整可解析的有效尾行只补分隔换行并保留，确实损坏才截断；按 `(batch_fingerprint, source, msg_id)` 幂等去重，部分追加失败后重试只补剩余行（回归：`test_partial_append_failure_retried_without_losing_rows`、`test_valid_tail_without_newline_preserved`），写盘失败只告警、不连坐基准导出；`--source both` 下同一条 recorder 判定只写一份（join 成功的观察记录优先于用例记录，计 `overlapped_by_observation`），同一条消息的重复分类期望整例拒绝并计 `duplicate_expected_index`，观察文件解码失败计入 `unreadable_files` 后继续；判官结论未知（`DedupResult.judgment_known=False`，判官票全部失败/无法解析时管道只能保守判不重复）的 recorder 负例不导出、计 `dedup.obs.unknown`——未知不是确定负例。回归：`test_source_both_prefers_joined_observation_over_case_record`、`test_duplicate_expected_index_rejected_and_counted`、`test_undecodable_observation_file_counted_and_skipped`、`test_unknown_dedup_judgment_not_exported`。`stats.total` 与 `clear()` 返回数保持旧口径（只算用例），观察数用独立字段暴露；记录开关关闭时不写不建目录，缓冲保留到重新开启后随下一次导出落盘。**节律导出**：`scheduled_export` 批尾检查，24h 间隔且有累积才自动导出（首见调用只锚定不导出——防首批记录立即清空）；失败回退时间戳下个节律重试。纯内存记录重启即丢是已知语义（定节律导出为显式缓解）。

**回放隔离与失败语义**：公开执行入口只有 `run_replay_dataset_isolated`。私有 worker 在改 AI 配置前核验独占令牌、隔离数据/缓存/设置路径及 SQLite 主连接和向量连接的实际文件归属。每例清表前重新核验，并确认当前主连接仍是 worker 传入的同一连接。缺少授权、主连接被替换或实际库不符时，回放在写库、解除暂停和重置阶段注册表前拒绝执行。回归：`test_live_singleton_is_untouched_and_worker_direct_call_is_rejected`、`test_single_case_rechecks_worker_connections_before_clear`、`test_single_case_rechecks_worker_authorization_before_clear`。

清表和播种只用已核验的主连接。删除语句显式指定 `main`，缺表时直接报错，不会误清附加库中的同名表。回归：`test_replay_clear_never_falls_back_to_an_attached_database`。

目录中的每个数据集使用独立库，每例清空并重播默认或显式类别；父进程冻结并下传生效中的连发防抖秒数，报告保留该值。超时、中断与失败均先回收实际 worker 再清理临时目录。回归：`test_directory_categories_and_large_burst_window_are_independent`、`test_owned_worker_is_reaped_and_temp_directory_removed`。

生产管道返回 `True` 不保证整例处理完成。回放在评分前按源检查已落库但未标记处理的消息；只要仍有待回填消息，或管道明确返回 `False`，整例计入 `error_cases`，不参与终态计分。正常过滤仍为空卡成功。回归：`test_replay_incomplete_classification_excluded_from_scores`、`test_actual_pipeline_classification_failure_and_disabled_session_contrast`。

连续同源片段先完成生产连发聚合，再按每批至多 50 个分类单元与真实提示字符预算顺序分类；预算超限的后续单元滚动到下一批处理，避免长流把延迟消息留到评分时误计错误，单条自身超限仍保留生产失败语义。回归：`test_replay_classify_batches_preserve_result_and_failure_indexes`、`test_replay_long_source_finishes_budgeted_batches_without_splitting_bursts`。

回放真值中的必含、禁含和全局排除列表只能引用本例消息，各列表内的 ID 非空且唯一。必含成员不得同时被本卡禁含或全局排除；连发基数和噪声泄漏数按唯一消息 ID 计算。回归：`test_replay_invalid_references_rejected_by_schema_and_dry_run`、`test_invalid_replay_truth_cannot_be_approved`、`test_replay_counts_unique_members_and_one_real_leak`。

**训练来源与脱敏边界**：两导出器在占用去重键前排除 `*.candidates.json` 待审占位标签与 `manual` 用例，并显式记录跳过计数；观察通道兼容无来源字段的原生 recorder 行，但显式 `manual` 或矛盾来源在 join 前拒绝。判官仅用原输入对判定，却从全部 `items`、`query`、`head`、`candidate` 和 `candidate_pool` 收集同例实体；完整正文净化后才派生缺省标题。显式日桶簇、父用例 ID 与父指纹须通过各自形状和内容闸门，否则整例拒导。回归：`test_pending_candidates_do_not_occupy_training_dedup_keys`、`test_observation_manual_and_conflicting_sources_never_relabel_or_hide_valid`、`test_all_candidate_entities_are_scrubbed_before_title_fallback`、`test_explicit_invalid_provenance_rejects_entire_case`。

筛选导出按 `(batch_fingerprint, case_id)` 为成功关联的观察和匹配的 recorder 用例共建实体替换表；单独导出观察也能识别同例其他消息声明的姓名。每行只写本单元及显式上下文的正文。生成标签前重新校验分类期望，非法下标整例跳过。混合导出时，同组中 `(source, msg_id)` 相同的观察优先，合并双方已验证的成员、会话、日桶和父血缘，任一侧残缺则保留残缺标记。清单仅汇总最终输出行的可信证据和残缺条数。回归：`test_independent_observations_share_case_entities_only`、`test_case_fallback_and_join_share_entities_in_both_directions`、`test_builder_revalidates_mutated_expected_indexes`、`test_joined_evidence_matches_manifest_and_disjoint_cli`。

**证据协议与降级口径**：会话键保持 `sess-<16hex>`，日桶簇使用 `sc-<12hex>`；证据侧按模型补齐缺省 `source="bench"`，显式空来源仍保留空值，审计始终消费未注入元字段的原始字典。新训练 manifest 以 `evidence_version=2` 携带父用例与父指纹集合，任何已出现证据维度非字符串列表都报错，旧清单或缺失维度仅宣称已有证据互斥通过、认证降级。标题录制保留旧 case ID，同时记录双方原始头卡、全部吸收成员及各自时间锚点，跨日互斥不漏头卡日桶。回归：`test_missing_default_source_keeps_audit_and_all_evidence_identical`、`test_manifest_alone_retains_parent_lineage_conflict`、`test_manifest_bad_dimension_is_rejected_and_old_manifest_degrades`、`test_title_evidence_contains_both_heads_absorbed_members_and_day_buckets`。

**分类期望校验**：`ClassifyCase` 允许空期望，每条期望的 `index` 必须是用例内唯一的整数（不含布尔值），且满足 `0 <= index < len(messages)`，只读上下文不参与编号。候选导出、人工审批与规范摘要核验共用此约束，旧摘要即使与非法内容匹配也不能进入验收分母。回归：`test_invalid_classify_indexes_block_validation_digest_and_export`、`test_invalid_classify_indexes_cannot_be_approved`、`test_invalid_classify_indexes_excluded_despite_matching_old_digest`。

**人工核对与分层报告**：审批入口拒绝显式功能声明冲突，逐例绑定实际源路径与类别；输出保护集合始终包含目录内所有候选实体和显式外部 replay 源。交互详情展示完整附着三层真值、头卡原时间及回放卡片类别、成员、关键词与时间，编辑后再次确认，并允许独立修正召回期望。有效最新审计的源摘要和源到最终 ID 映射用于跳过已纠偏且源未变的候选，最终目标由其它源占有时拒绝覆盖。附着未知判定在 JSON 为 `null`、HTML 为 `-`；判官与写回异常保留已测量层，写回失败不抹掉判定分母，HTML 并列正例召回和决策准确率。回归：`test_wrong_feature_is_rejected_before_any_audit_write`、`test_details_show_complete_replay_and_attach_truth_and_original_times`、`test_two_round_review_uses_source_digest_and_preserves_edits`、`test_edited_target_collision_is_rejected_without_changing_existing`、`test_selected_actual_source_and_categories_drive_audit_and_rejection`、`test_implicit_replay_candidate_alias_is_protected_even_when_bad`、`test_actual_attach_preserves_completed_layers_and_serializes_unknown`、`test_feature_lists_and_both_retrieval_bars_with_missing_values`。

**重审批与证据完整性**：交互和批量审批共同读取最新有效审计的源到最终 ID 映射；已有核定源再次批准改变最终 ID 时整批拒绝且零写入，不实现自动迁移或审计废止协议。同最终 ID 更新须确认旧记录仍匹配审计且目标只归该源所有，日志源摘要或原始 ID 损坏也拒绝；回滚后数据和审计仍成对保持。类别预检只考虑来源过滤、已审批跳过与 `--limit` 后的实际队列。训练 JSONL 的 `provenance.incomplete_evidence` 与 manifest 的非负整数 `incomplete_evidence_records` 传播缺失原始成员、会话或日桶的残缺标记；消费端合并降级，缺完整性标记的旧 JSONL、仅兼容单值日桶而缺完整数组的记录也不宣称完整认证。全部被拒时仍显示原因，空用例库与有效观察共存时仍将库级跳过数并入清单。回归：`test_reapproval_cannot_create_second_audited_final_id`、`test_same_final_update_requires_matching_audit_unique_owner_and_atomic_write`、`test_interactive_categories_only_consider_actual_review_queue`、`test_incomplete_training_evidence_survives_jsonl_manifest_and_degrades_certification`、`test_legacy_single_cluster_does_not_claim_complete_cluster_array`、`test_source_rejection_counts_survive_early_exit_and_empty_case_library`、`test_judge_attach_retries_parse_once_and_keeps_identical_request`、`test_attach_production_and_sft_messages_match_independent_literal_snapshot`。

**审计映射**：原始与最终 ID 均须非空且无首尾空白。审批和验收只读每个最终 ID 的最新有效审计行，以 `content_digests` 键为最终集合，显式 `ids` 须无重复且与之相符。仅有最终摘要和功能的旧行可用于验收，缺少源摘要则拒绝重审。回归：`test_approval_refuses_untrimmed_ids`、`test_latest_final_id_list_must_match_digests`、`test_latest_audit_invalid_final_ids_or_missing_source_refuses_review`。

审批校验整份日志的结构，只对本次涉及功能的全部核定目标核对当前候选，显式回放入口只核对 `replay` 候选。未改 ID 可省略 `original_ids`；带父血缘的编辑结果省略映射时，须由唯一同 ID 候选的源摘要证明。回归：`test_filtered_review_does_not_require_unrelated_attach_candidate`、`test_batch_checks_all_reviewed_targets_in_selected_feature`、`test_unchanged_id_can_be_reapproved_without_mapping_or_ids`。

重新派生的目标须显式映射到父血缘中的原始 ID，映射键须属于本行最终集合，自映射或多份有效同源核定均拒绝重审。换头不改变附着候选消息。多父时源摘要必须唯一匹配映射指向的当前候选，不按父项顺序推断；单父允许源内容变化，但摘要不得指向其他候选。回归：`test_changed_head_requires_original_mapping_before_reapproval`、`test_inherited_parent_cannot_replace_audited_source`、`test_unique_source_digest_allows_same_target_with_inherited_parent`、`test_damaged_original_id_mapping_rejects_reapproval_without_second_truth`、`test_latest_valid_original_mapping_supersedes_damaged_older_metadata`。

验收只在最终摘要通过的附着用例之间检查冲突。同源多目标或无法消歧的同消息父子记录一起隔离并计入 `lineage_conflicts`，不影响继承自其他候选消息的父记录。旧工具漏记换头映射且只有唯一同消息父项时，仍只剔除重复父记录并计入 `superseded_parents`。回归：`test_multi_parent_conflict_quarantines_both_verified_targets`、`test_multiple_active_final_claims_for_one_source_are_not_automatically_chosen`、`test_verified_changed_head_excludes_reapproved_parent_despite_damaged_mapping`、`test_edited_attach_preserves_inherited_parent_with_different_candidate`。

**逐消息证据**：取证逐消息检查自身底层 ID，不能由正常 context 或其他候选补足；显式连发至少需要两个去重成员，否则传播残缺标记。程序化 judge builder 默认使用无持久化中性名称，占位符为 `[PERSON]` 与 `[GROUP]`，调用者可显式注入隔离注册表的假名化策略。回归：`test_each_message_and_declared_burst_require_their_own_evidence`、`test_default_programmatic_judge_builders_use_nonpersistent_neutral_names`。

**回放配置与结果类型**：回放专属环境冻结并下传生效的 `IGNORE_SELF`、`MERGE_WINDOW_MINUTES`、`MERGE_MAX_CANDIDATES` 及连发防抖值，汇总报告以 `pipeline_settings` 记录快照。`--model` 和 `--reasoning-effort` 只覆盖回放子进程的主通道，判官和生成角色仍按各自配置逐字段解析。报告中的 `model`、`reasoning_effort` 和脱敏的 `ai_roles` 来自子进程的生效配置。报告标记为 `replay-report-v1`，目录枚举同时排除新标记和明确的旧报告结构，输出与输入同目录不会在下次运行混入报告。处理记录提示并列分类、去重、合并、附着和标题计数。回归：`test_replay_cli_overrides_reach_isolated_worker_and_preserve_roles`、`test_replay_freezes_self_and_merge_settings_and_skips_own_reports`、`test_replay_disabled_merge_matches_actual_pipeline_setting`、`test_recorded_export_toast_includes_classification_count`。

**分类替身的消息行**：生产分类提示在时间戳为零时省略发送时间。`--ai-provider stub` 保留原始行号，不按群组展示顺序重新编号；仅在行号之后恰有一个 `: ` 分隔符时提取摘录。多个分隔符使昵称与正文无法唯一切分，日期样式也可能属于昵称，替身保留分类结果但将 `quote` 与 `key` 留空，避免把昵称尾部当作引文。遇到无法识别的数据行时整批报错，避免只返回部分结果。回归：`test_stub_parses_production_classify_rows`、`test_stub_omits_ambiguous_untimed_quote_and_key`、`test_stub_rejects_unknown_classify_rows_even_in_partial_batch`、`test_stub_replay_cards_with_optional_timestamps`。

**当前列表导出**：`import-current` 在生产写入共用的 `storage_lock` 内读完当前视图与忽略视图的所有分页，并为卡片补齐头消息、连发和吸收成员，避免并发合并后旧正文与新归属错配。成员缺失或为空时返回 HTTP 409，不写入任何用例；快照完整后才在锁外构造、校验并写入用例。回归：`test_import_current_preserves_non_head_and_absorbed_members`、`test_import_current_keeps_snapshot_during_absorption`、`test_import_current_rejects_vanished_card_before_export`。

**判重测量的两条契约**（`engine._run_dedup` + `_ProbeDedupEngine`）：基准必须与生产同路径，否则量出来的不是同一件事——

1. **query 向量与生产同口径**：先 `insert_item` 落卡片，再 `ensure_cache()` → `preembed_batch()` → `check_dedup(q_emb=...)`。`ensure_cache()` 不是优化：`preembed_batch` 首行判 `_embed_cache_ok`，缓存未加载时恒返回 None，跳过预热基准就会在「配置了嵌入、实际全程走字符重叠」的假象下跑完整轮。反过来也**不许**在 `check_dedup` 内补嵌入——存储锁内禁远程嵌入是生产约束（见去重章节），不为基准放宽。
2. **每例只见自己的 items**：`DedupEngine._load_cache_rows()` 是缓存取数接缝，默认全量（生产行为不变）；探针覆写为按本用例插入的行 id 取数。缺它的后果：全表加载让后面的用例把前面用例的卡片当"历史重复卡"（一轮里 116 个进入判官的用例只有 18 例命中自己的卡片），而"每例删库 + 强制串行"的替代做法把隔离押在执行顺序上，`--concurrency>1` 即失效——接缝让可见集合成为构造期常量。回收（`delete_items`）只用于控制 scratch 体积，且**按整批决定**：`insert_item` 的唯一键是 `(source, source_msg_id)`，两条用例共享同一张历史卡片时（recorder 导出的常见形态）两边拿到同一个行 id，先跑完的那条一删就把另一条的缓存掏空、静默判成"无候选"——故 `_run_feature` 用 `schema.shared_dedup_item_keys` 查出共享键就整批关掉回收。配套地，dedup 用例不允许「同键不同卡」（撞键时 `insert_item` 返回别人的行 id，作用域指向错卡；装载期由 `schema.dedup_item_key_conflicts` 校验，网页导出路径按 WARNING 点名）。

探针另记两字段进 `BinaryCaseEval`：`channel`（实际判定通道 `exact`/`cosine`/`overlap`/`cosine_no_candidate`/`none`）与 `cosine_ran`（余弦链路是否跑通）。通道必须在候选选取那一刻取：零候选时生产会把 `metric` 改写回 `overlap`，用 `metric` 反推就丢掉"余弦其实跑过"。dedup 摘要另有 `channel_*` 计数与 `ai_judged_cases`/`ai_judged_rate`（**经判官裁决的用例数**，不是 API 调用数——一例可对多个候选各调一次）——候选门阈值属判定行为，不写出代价就把 "召回低"错归因给判官。

**指标口径的三条解释规则**（报告与 JSON 同时体现）：classify 主指标剔除纯占位符用例（正文全是 `[图片]` 一类占位符，生产里进不了分类阶段；`placeholder_only_*` 单独计数、另给 `category_recall_incl_placeholder` 供历史对比）并按 `mode` 切片（`by_mode`，验收按切片读数）；误报按用例形态拆 `false_positives_noise`（全噪声用例）/`false_positives_partial`；时间点区分**回声点**（期望值就是该消息自己的发送时间，非正文抽取；`*_ex_echo` 系列才是解析能力读数，旧键保留作历史口径）；title 撤除精确匹配率（开放生成任务里逐字相等衡量抄写不是质量），改给字符相似度均值/中位数与「仅标题期望」用例的软通过线 `TITLE_SOFT_RATIO`。新增字段一律带默认值，历史报告 payload 必须仍能渲染（缺字段显示「-」）。

出境摘要（egress summary，`egress_summary`）按运行开始时的计数快照逐键取差量，只汇总本轮的发送尝试、SDK 重试与观测状态，不继承同进程历史计数，也不清空共享遥测（回归：`test_empty_run_excludes_historical_egress`、`test_consecutive_runs_report_per_key_egress_deltas`）。

#### briefdesk/sources_base.py

消息源抽象（核心契约模块，无 sources 包）：`SourceClient` Protocol（`name`/`connection_status`/`download_media`/`close` 客户端能力契约）——pipeline 与 server 只依赖该协议，新消息源实现它即可被消费；`RealtimeListener[S]`（`start`/`stop`/`invalidate_session_cache` 监听器生命周期契约，泛型参数绑定监听器所服务的客户端类型；本仓库监听器另实现可选 `aclose()`——等待关停冲刷（残余缓冲 + in-flight 批任务）收尾，runtime 经 getattr 探测调用）——server 只依赖它；`SourceRuntime`（`client`/`listener`/`fetch_history(enabled_sessions, is_processed)`/`refresh_sessions() -> list[SessionInfo]`/`start`/`close` 已装配源单元，**源只产出源无关数据、不触碰 DB**，`is_processed` 为应用层注入的已处理查询端口 `ProcessedQuery`）——main 依赖它编排启动/关闭，**新增源 = 实现 `SourceRuntime` 并以插件发布（`briefdesk/plugins/*`，entry point 组 `briefdesk.plugins`，启用走 `PLUGINS`）**。

通用类型 `ConnectionStatus`、`BatchHandler`、`ProcessedQuery`、异常 `SourceError`/`MediaError`（`download_media` 失败统一抛 `MediaError`，server 据此映射 404）；**`with_connect_retry`**（连接类失败短退避重试：0.5s/1s 共 2 次等待、3 次尝试，耗尽上抛 `request_fn` 抛出的那个异常对象；不重试 HTTP 状态错误与 503 门控、不用于 SSE 流（监听器已有退避重连））。**连接阶段的判定经 `_connect_error` 顺 `__cause__` 链找 `httpx.ConnectError`/`ConnectTimeout`**，因为 vendor SDK 0.9.0 起把全部传输失败包进自己的错误树（`raise TransportError(...) from exc`）：只 except httpx 原类型时，「HTTP 由 SDK 承载」的两个源上重试会**静默失效**（第一次拒连即冒泡，重试次数 0，测试不红、日志不报错）；自持 httpx 的 weflow-legacy 仍直接抛原类型，故两条路径都要认。

只认 `__cause__`、不认 `__context__`——后者是「处理期间又起异常」的偶然关系，按它判定会把无关失败误判成可重试、在轮询热路径白付退避延迟（回归见 `tests/test_client_retry.py`）。**`iter_sse_data_events(resp, log=...)`：三源 SSE 帧解析的唯一实现**——按字节以 LF 切行（剥行尾 CR），空行分帧，逐 `data:` 行 JSON 解析；**不用 `aiter_lines`**（其 `splitlines` 语义把 U+0085/U+2028/U+2029 当换行，会拆断含这些字符的 JSON——上游 serde_json 不转义它们）；解析失败 WARNING（只记字节数）；缓冲上限按**帧内累计字节**计量（已切出未成帧的行 + 未切行残留，帧结束归零）——只量未切行残留会漏掉「行连续但无空行」的畸形流（每行切出即归零，上限永远撞不到），超限记 WARNING 后结束流。

**另提供共享 `BatchBuffer`（实时批缓冲）/`DrainableListenerMixin`（关停冲刷收尾）与 `make_sse_timeout`（SSE 读超时构造），weflow-legacy/qqflow 监听器共用**；`session_log_prefix(index, total, label)` 为会话级日志行首（`  [3/12] 群名: `）的单源定义，三个轮询器共 15 处日志共用（缩进宽度/分隔符改一处即全局生效，见「日志行格式与来源列」）。**列表端点分页**：`fetch_all_pages(get, path, key=...)` 按 `offset` 翻页取尽（`LIST_PAGE_SIZE`=5000，非上限——大库下 page_size 越小请求数越多、越大单次响应越重，取 5000 兼顾请求数、响应大小与「分页路径真实生效」），终止条件优先 `hasMore`、缺失回退「短页即末页」，并带三道防御：跨页重复按 `dedup_key` 去重（翻页期上游数据变动）、**本页零新增即终止 + WARNING**（上游忽略 `offset` 时防死循环，告警带上游版本号）、`max_pages` 守卫。`LIST_MAX_LIMIT`=10000 仅用于**不支持 offset** 的端点（weflow-legacy contacts），是天花板而非取尽。

**按会话隔离的实时防抖状态机（`BatchBuffer`）**：当 `REALTIME_BURST_DEBOUNCE_SECONDS > 0`（默认 25 秒）时，`BatchBuffer` 按 `(source, session_id)` 独立建桶；同会话续发重置 `idle_seq` 静默定时而不干扰独立 `bucket_gen` 约束的最长总等待硬上限（`max(90 秒, 防抖秒数)`；批内相邻时间差与首尾跨度同步按 `max(120 秒, 防抖秒数)` 与 `max(300 秒, 2 × 防抖秒数)` 扩展），换人、不可聚合消息（文章拆条或未知发送者）、条数达 8 或字符越 750（按完整成员边界切组）立即刷出，同会话经传递屏障票据 `_FlushTicket` 保序（中间任务取消不放行后继越过仍在执行的前驱）；设为 0 严格退回 `REALTIME_BATCH_MAX_COUNT` / `REALTIME_BATCH_TIMEOUT_MS` 模式。`main._start_listener` 在防抖开启时将实时批大小放宽至 `max(REALTIME_BATCH_MAX_COUNT, len(batch))`，避免默认 1 条拆散已防抖的同人连发。回归：`tests/test_burst.py` 的 `TestPerSessionDebounceBuffer` 与 `test_realtime_listener_preserves_debounced_batch_size`。

**为何必须翻页**：上游列表端点 `limit` 默认 100 且截断时无任何错误提示——两个源在大库上都只取到前 100 条，静默丢掉其余联系人（weflow 下发送者显示名因此退化成 UID；qqflow 已改为直取消息自带 `senderName`，contacts 仅为旧上游兜底）。轮询拉取/实时监听等源内控制流留在各插件包内，跨源编排在 `poll_cycle.py`。

#### briefdesk/plugins/weflow/plugin.py

`WeFlowPlugin`（显式实现 SourcePlugin）：setup 校验 `WEFLOW_API_TOKEN`/`WEFLOW_WXID`/`WEFLOW_DB_KEYS` 必填配置，缺失任一抛 `PluginDisabledError` 自禁用（无密钥无法解密微信库，注册必然失败，自禁用比调用期报错更早暴露问题）；齐备则构造 `WeFlowSource` 并经 `ctx.register_source` 注册。`settings_schema()` 经 `build_settings_schema` 暴露到设置 UI（密钥字段标注「只保存到系统钥匙串」）。teardown 关闭 runtime。

#### briefdesk/plugins/weflow/

weflow 消息源（实现 `SourceRuntime`，接入 weflow-server 默认 :5033，微信 4.x 活库直读）。与 qqflow / weflow-legacy 同构六文件分层（config/client/sse/poller/normalize/runtime）。**契约细节见上游 API 文档 [weflow-server-api.md（v0.5.1）](https://github.com/ren-yc/weflow-server/blob/v0.5.1/docs/weflow-server-api.md)（本仓库不再镜像副本；原「下游补注」小节已并入文档正文并移除）**。

要点：**账号引导注册**（`ensure_ready` 健康检查驱动：先读 `/health` 的**标量** `account` 阶段（`unregistered\|indexing\|ready\|error`，上游 v0.5.0 起不再下发账号数组——该接口免鉴权，账号清单等于向任何调用方枚举本机账号；明细改走需鉴权的 `GET /api/v1/accounts`），**`ready`/`indexing` 短路前必须先过身份闸门**（详见「设计要点与陷阱」中「`/health` 的标量阶段不含身份」一条：标量阶段说 ready 不等于 ready 的是**我们的**账号，故 `fetch_accounts` 现在是身份判定的快路而非纯诊断），确认自有才短路**不重复注册**，`unregistered`/`error` 才 `POST /api/v1/accounts`；注册响应有两套独立词表——`state`（`accepted`/`already_ready`/`in_progress`/`account_conflict`，本次注册结果）与 `status`（账号状态机值 `awaiting_key\|indexing\|ready\|error`），**勿混用**（注意 `awaiting_key` 只出现在 `status`/明细里，不是 `account` 阶段的取值）；上游注册幂等仅对**同一** wxid 成立，重复注册 ready/indexing 不重建索引；被拒态不记忆化，下轮重试自愈；`error` 阶段额外拉一次明细接口把 `error` 字符串打 WARNING 暴露根因——标量化后这是唯一的根因来源，诊断失败仅降级 debug、不挡注册重试）、**单账号绑定**（上游 v0.5.0 起强制：同时只绑一个 wxid，第二个账号注册回 `account_conflict` 而非覆写，且冲突判定在密钥校验**之前**——占用中的服务器不会顺带告诉调用方密钥对不对；下游 `register_account` 就地抛 `WeFlowAccountMismatchError`（**不继承** `WeFlowNotReadyError`，故不被静默跳过）且不记忆化——重试不会自愈，需人工注销占用方 `DELETE /api/v1/accounts/{wxid}`（别名 `POST .../deregister`，可选 `purge_media`）或改配置后才恢复；下游不实现注销调用，注销是运维动作——占用期探测碰不到密钥校验（冲突判定在前），自动接管等于拿不可逆操作换无法验证的假设；SSE 流内 `ensure_ready(force=True)` 抛出同款 mismatch 时 `stream_events` 先落 `connection_status="offline"` 再冒泡中止，监听器以 60s 固定长退避（`_MISMATCH_RETRY_SECONDS`，WARNING 无栈、不递增指数退避计数），解除占用或改配置后自动恢复、无需重启）、**503 就绪门控**（索引期瞬态，`WeFlowNotReadyError` 静默跳过不污染 lastError；503 复位 `_ready_checked` 以自愈服务端重启导致的内存注册表丢失——不会引发注册风暴，因下轮先查 health 会命中 indexing 短路）、**密钥**（26 个库各自独立 SQLCipher enc_key，整份 JSON 映射按 `DB_KEYS_SEGMENT_LIMIT`（1100B）在字符边界切成动态多段存系统钥匙串（段名规范名 + `_2`/`_3`…，读取时按序拼接），见 `config.py`）、**媒体**（图片经 `media=1&image=1` 触发上游导出，消息 `media` 对象回填完整 URL → `_extract_media_path` 取相对路径 → `GET /api/v1/media/{talker}/{type}/{file}` 取字节做 OCR；轮询页大小 `_PAGE_LIMIT`=200 与上游单请求媒体导出上限（200 项）对齐，防单页超限图片静默丢失；SSE 推送的 `media` 元数据（无 url）用于 `[图片]` 回查预检——type 非 image 跳过、缺失/null 保持回查）、**fetch_contacts 经 `fetch_all_pages` 按 offset 翻页取尽**（默认 limit 截断，翻页后全量；上游已补 `offset`/`total`/`hasMore` 与 `(displayName, username)` 唯一排序键），**fetch_sessions 经 `fetch_all_pages` 按 offset 翻页取尽**（page_size=10000=上游 limit 上限，(lastTimestamp, username) 全序稳定；旧上游忽略 offset 时共享「本页无新增」防御回退 10000 天花板，零回退）、**显示名直取消息自带的 `senderName`**（上游 index 期由全局 contacts 算出「备注 > 昵称 > wxid」，与 SSE `sourceName` 同值）——**故不再调 `/api/v1/group-members`**（该接口的 `groupNickname` 出自 `store.group_cards`，而上游全仓含测试**没有任何一处写入**该字段，两个 `Store` 构造点都是 `Default::default()` 的恒空 map；其 `displayName` 走 `sender_display()`，群名片分支恒落空后掉到 `contacts.display_name()`，与 `senderName` 在 `index.rs` 的算法逐字相同。抽样核对过 `groupNickname` 恒为空、`senderName` 与两链解析同值，逐群再查纯属冗余），contacts 仍必要：`senderName` 退化为 wxid 时让位于它，而私聊/公众号对端可能不在上游 contacts 集合、由 poller 用会话显示名回填——那是唯一名字来源、msg_id 用 `serverId`（SSE `rawid` 同值）、会话类型以 `sessionType` 为权威（`group`/`private`/`official`/`other`）、数字 `type` 按 `SessionKind` 枚举序兜底（private=0/group=1/official=2/other=3）、监听器按 `(event, rawid)` FIFO 去重（上限 1024）。

**上游已知缺陷兜底**：`sessions` 端点会列出无消息表的聚合会话（如 `brandsessionholder`，`messageCount=0`）但 `messages` 对其 404，故 poller 用 `fetch_messages(not_found_ok=True)` 降级为空信封、静默跳过不中断整轮。**文章卡片与引用回复**：`localType=0x500000031` 的文章卡片直接解析 `rawContent` 拆条无需回查；`localType=(57<<32)|49`（或 `baseType=49, appmsgSubtype=57`）的引用回复消息通过线性单遍扫描器从 `rawContent` 剥离 `<refermsg>` 子树后提取外层 `<appmsg><title>`（严格防 CDATA 伪标签逃逸与超长/损坏 XML），并透传 `replyToMessageId`（缺省回退 `quote.platformMessageId`）与脱敏后的 `quote.content`（SSE 暂缺引用字段，自动降级为空串）。**正序回填**：poller 在单会话翻页去重后按 `(createTime, sortSeq, localId, -orig_idx)` 数值升序输出，禁用字符串 `serverId` 字典序。回归：`tests/test_short_filter.py` 的 `TestWeflowQuoteReplyXml` 与 `tests/test_poll_incremental.py` 的 `TestChronologicalBackfillAndQqReplyMapping`。

#### briefdesk/plugins/weflow_legacy/runtime.py

`WeFlowLegacySource`（实现 `SourceRuntime`）— weflow-legacy 源装配门面：构造 `WeFlowLegacyClient`（参数缺省时读 `WeFlowLegacySettings` 的 `WEFLOW_LEGACY_*`）、`fetch_history`（= `poller.poll`）、`refresh_sessions`（拉会话返回 `list[SessionInfo]`，**不写库**，由应用层 main 的 `_refresh_all` 统一落库 + 失效监听器缓存）、`start(on_batch)`（建 `WeFlowLegacySseClient` 并启动）、`close()`（stop → 等待监听器 `aclose` 冲刷残余缓冲与 in-flight 批任务收尾 → 关客户端，消除关停竞态丢批）。main 经 PluginManager（WeFlowLegacyPlugin）接入，不接触 weflow-legacy 具体类型。

#### briefdesk/plugins/qqflow/

qqflow 消息源（实现 `SourceRuntime`，接入 qqflow-server 默认 :5032）。与 weflow-legacy 同构六文件分层（config/client/sse/poller/normalize/runtime）。**契约细节见上游 API 文档 [qqflow-server-api.md（v0.5.2）](https://github.com/ren-yc/qqflow-server/blob/v0.5.2/docs/qqflow-server-api.md)（本仓库不再镜像副本）**。

差异源于 qqflow-server API：**媒体**（图片消息经 `mediaId` + `GET /api/v1/media/{id}` 获取字节做 OCR 与前端展示；`mediaId` 仅在上游注册可读取的本地缓存时提供——REST 与 SSE 同一规则、同一承诺（出现即保证可取）；SSE 事件直接携带 `mediaId`，`media` 对象为无路径元数据视图（上游推送不下发 `localPath`）；语音/视频无下游消费方仍整体过滤）、**引导注册**（`ensure_ready`：读 `/health` 的**标量** `account` 阶段（`unregistered\|indexing\|ready\|error`，上游 v0.5.0 起不再下发账号数组——该接口免鉴权，账号清单等于向任何调用方枚举本机账号；明细改走需鉴权的 `GET /api/v1/accounts`），**`ready`/`indexing` 短路前必须先过身份闸门**（详见「设计要点与陷阱」中「`/health` 的标量阶段不含身份」一条；`fetch_accounts` 现在是身份判定的快路而非纯诊断），确认自有才短路不注册，其余阶段（含 `error`——上游 error 不释放绑定但同一账号可重试恢复）`POST /api/v1/accounts`，配置 `QQFLOW_QQ`/`QQFLOW_KEY`/`QQFLOW_DB_PATH`；注册响应的 `state`（`accepted`/`already_ready`/`in_progress`/`account_conflict`…）与 health 的 `account` 阶段是**两套不相交词表**，v0.5.0 前此处拿前者比对后者，分支恒为假、索引期每轮 poll 都在重复注册；引导被拒态不记忆化——保持未检查标志，下一轮 ensure_ready 重试自愈）、**单账号绑定**（上游内存索引无账号维度，同时只能绑一个账号：第二个账号注册返回 `account_conflict` 而非覆写，下游 `register_account` 就地抛 `QqFlowAccountMismatchError`（**不继承** `QqFlowNotReadyError`，故不被静默跳过）且不记忆化——重试不会自愈，需人工注销占用方 `DELETE /api/v1/accounts/{qq}` 或改配置后才恢复）、**503 就绪门控**（索引期视为瞬态，`QqFlowNotReadyError` 静默跳过不污染 lastError）、fetch_sessions 经 `fetch_all_pages` 按 offset 翻页取尽（上游默认 limit=100 截断会话发现；page_size=10000=上游 limit 上限，旧上游忽略 offset 时共享「本页无新增」防御回退 10000 天花板，零回退）、**fetch_contacts 经 `fetch_all_pages` 按 offset 翻页取尽**（默认 limit 截断，翻页后全量；上游已补 `offset`/`total`/`hasMore` 与 `(displayName, username)` 唯一排序键）、**显示名直取消息自带的 `senderName`**（上游 v0.3.1 起下发，已按「本会话群名片(40090) > 备注(20009) > 最新消息昵称(40093) > 档案昵称(20002) > UID」解析，与 SSE `sourceName` 同值；`senderUsername` 非空即非空）——**故不再调 `/api/v1/group-members`**（其 `groupNickname` 出自上游同一条 `display_sender` 链，逐群再查纯属冗余；群名片是 per-conversation 的，全局 contacts 结构上表达不了，活跃群里两者解析结果经常不同），contacts 仅作无该字段的旧上游兜底、`senderName` 退化为 UID 时才让位、msg_id 统一用 rowid（SSE `rawid` = REST `localId`）、监听器按 `(event, rawid)` FIFO 去重缓存（上限 1024，pre_filter 之后 normalize 之前）；ready/sync/ping 控制事件直接跳过、不计入事件统计（ready 基线载荷 `{"status":"ok"}` 无 event 键，按空 etype 兜底；保住无消息静默语义）。

**SSE 细节**：推送地址以 `httpx.URL` join 拼接；读超时可配置（`QQFLOW_SSE_READ_TIMEOUT_MS`，上游 25s KeepAlive 的 ≈2.4 个周期），超时转化为 ReadTimeout 走既有重连路径自愈半开连接；**账号不符**：`QqFlowAccountMismatchError` 冒泡中止本轮流（`stream_events` 抛出前先落 `connection_status="offline"`），监听器以 60s 固定长退避重试（`_MISMATCH_RETRY_SECONDS`，WARNING 无栈、不递增指数退避计数），区别于网络抖动的指数退避；runtime.close() 按 stop → await listener.aclose（冲刷残余缓冲与 in-flight 批任务）→ 关客户端收尾，消除关停竞态。**IGNORE_SELF 与 `sender_id` 回填**：REST 按 `senderUsername == self_uid`（`u_<QQFLOW_QQ>`）在 poller 预滤并独立计数（`X 自己`）；SSE 事件无发送者标识，开启 `IGNORE_SELF` 后按 `(sessionId, rawid, timestamp)` 回查 REST（`client.lookup_message`，limit 放宽至 `_LOOKUP_LIMIT`=200），命中时除判定自消息外顺带回填并缓存 `sender_id`（`_self_check_cache` 存 `(ts, is_self, sender_id)`）。**正序回填与跨命名空间引用映射**：poller 按 `(createTime, localId, -orig_idx)` 数值升序输出；基于单会话本轮全部原始消息建立唯一 `serverId(seq) → str(localId)` 映射表传给 `normalize_rest`，将上游 `replyToMessageId`（seq）翻译为同命名空间 `msg_id`（歧义或未命中一律留空，SSE 暂缺引用字段自动降级）。回归：`tests/test_self_filter.py` 的 `TestSelfCheckCache` 与 `tests/test_poll_incremental.py` 的 `TestChronologicalBackfillAndQqReplyMapping`。

`QQFLOW_API_TOKEN`/`QQFLOW_QQ`/`QQFLOW_KEY` 必填，缺失任一 → QqFlowPlugin.setup 抛 PluginDisabledError 自禁用。**REST 连接类失败短退避重试**：`_get`/`fetch_health`/`register_account` 经 `with_connect_retry` 包裹（连接拒绝/超时自动重试 3 次——SDK 把拒连包成 `TransportError` 后仍生效，见上；耗尽上抛 `TransportError`，原 httpx 异常在其 `__cause__`；503 门控语义不变）。

#### briefdesk/plugins/weflow_legacy/client.py

`WeFlowLegacyClient` class（实现 `SourceClient`）— 封装所有 WeFlow HTTP 通信 + API 数据类型（`WeFlowLegacyEvent`, `WeFlowLegacyMessage`, `ChatLabSession`, `WeFlowLegacyContact`）。含 `stream_events()`（SSE 异步迭代器）、`fetch_sessions()`（**chatlab 格式 + 显式 limit=10000**：JSON 格式的 `type` 恒为 0，不可靠、默认 limit=100 截断会话发现）、`fetch_contacts()`（显式 `LIST_MAX_LIMIT`；**不翻页**——上游是 WeFlow 安装版，contacts 端点无 `offset` 参数，只能取天花板，真实通讯录超 10000 时仍会被截断，属该上游固有限制）、`session_kind()`/`is_group_session`/`is_private_session`/`is_official_session`（channel→ 公众号）、`fetch_message_media()`（SSE rawid 回查 REST 获取 mediaUrl；limit 放宽至 `_LOOKUP_LIMIT`=200 且 `retry_on_empty=False`——miss 是常见路径，不在热路径对空结果重试）、`download_media()`（带鉴权下载媒体文件字节，供 OCR）、`connection_status`、`close()`。

**REST 连接类失败短退避重试**：`_get`（含 `retry_on_empty` 二次请求，重试响应非 2xx 走与主路径相同的 RuntimeError 出口——静默保留首次空 data 会把上游错误伪装成正常空结果）经 `with_connect_retry` 包裹（连接拒绝/超时自动重试 3 次，耗尽原样上抛；本源自持 httpx、不经 SDK 错误树，抛出的就是 `httpx` 原类型）；`fetch_messages` 查询参数经 `params=` 由 httpx 编码（防会话 ID 含保留字符时手拼查询串出错）。

#### briefdesk/plugins/weflow_legacy/sse.py

SSE 实时监听，指数退避 + 抖动自动重连（退避参数由 `WeFlowLegacySettings` 构造注入）；SSE 读超时可配置（`WEFLOW_LEGACY_SSE_READ_TIMEOUT_MS`=300000，上游无心跳默认 5 分钟），超时转化为 ReadTimeout 走既有重连路径自愈半开连接。共享 `BatchBuffer`（sources_base）按数量/超时刷新并跟踪 in-flight 批任务、`flush()` 等待其收尾；`stop()` 经共享 `DrainableListenerMixin._start_final_drain()` 启动后台冲刷残余缓冲，`aclose()`（mixin 提供）供 `runtime.close()` 关客户端前等待（stop → aclose → client.close）。监听器补 `(event, rawid)` FIFO 去重缓存（上限 1024，pre_filter 之后 normalize 之前；被挡消息未标 processed、可经回填窗口恢复）。**退避计数在连接成功时复位**（经 client `stream_events(on_connected=…)` 回调）——legacy 上游无 ready 帧，复位挂在首个事件上会让空闲群每次成功重连后退避翻倍、实时恢复延迟逐次爬到 reconnect_max。

**不触碰 DB**：启用会话过滤、已处理过滤与 raw 落库由 pipeline 入口统一完成；`invalidate_session_cache()` 为 no-op（保留以兼容调用）。

#### briefdesk/plugins/rag/*

`RagPlugin` 同时继承 `StagePlugin` 与 `WebPlugin`。装配时注册引擎、路由与前端资源；`activate` 持核心存储锁调用 `prepare`，退出锁后先 `recover_pending()`，恢复就绪后再预热向量缓存，最后启动维护循环。`prepare` 只初始化独立索引，不初始化或提交核心库。退出先取消并回收维护与删除对账任务，即使任务失败也关闭索引并清除单例；核心连接仍由核心生命周期管理。回归：`test_prepare_creates_only_index_tables_without_committing_core`、`test_failed_plugin_task_still_closes_index_and_reaps_other_task`、`test_teardown_clears_engine_singleton_and_state`。

索引存储（index storage，`RagStorage`）独占 `paths.rag_index_dir(core_db_path)/index.sqlite`，与 `RagJournal` 共用数据库键和隔离数据根。只允许 `rag_chunks`、`rag_chunk_embeddings`、`rag_fts`、`rag_meta`、`rag_skipped` 及 FTS 影子表；首次开库发现非索引表就隔离连接；事务体返回后立即撤销写视图，再以同连接查询排空已接受的操作并复查 `sqlite_schema`，非索引表与同批写入一起回滚，不接管核心数据文件。`_ensure_db_ready()` 不返回原始连接，读写只能使用存储单元的受限视图。库层不查询核心表，启用会话、发送者身份、回填正文与 GC 宿主键均由引擎先在核心侧读取再传入。FTS 优先 trigram，短词走 LIKE；作用域过滤在 LIMIT 之前执行，隐私边界由 `scope_sql` 单源定义。纯占位符复用 `masking.PLACEHOLDER_ONLY_RE`，混合正文仍可索引。状态汇总的 `rag_chunks` 只计带正文的行，出域留下的路由占位行不计入（回归：`test_count_status_shape`）。回归：`test_foreign_index_tables_are_quarantined_without_core_writes`、`test_transaction_rechecks_table_whitelist_before_commit`、`test_successful_transaction_revokes_view_before_publication`、`test_cancelled_unit_revokes_view_before_queue_settlement`、`test_index_db_sql_never_mentions_core_tables`、`test_scope_filters_before_limit_without_core_tables`、`test_core_facts_are_never_read_under_index_lock`。

批次索引异常由 `RagPlugin.run` 记录并隔离，不中断核心批次循环或取消其余并发分类；取消异常仍向上传播。实时候选先读取核心事实并记录意图，再检查索引连接；清单仍有容量且写入成功时，隔离期间的新消息保留未确认键。清单满时新键不进清单，整批索引写入被拒绝；未记录的新键只能靠重启后的回填或差异发现兜底，不保证超出回填窗口的旧消息自动补齐。清单写入失败（例如清单已满）时该批索引写入被跳过，异常在引擎内部被捕获，`recovery_state` 不会因此转为 `failed`——恢复就绪只表示闸门已打开，**不代表每一批都已入索引**。失败同步写入恢复状态与原因，连接隔离后须重启恢复，核心 raw、处理标记、富化档案与卡片继续落库。回归：`test_quarantined_index_keeps_pipeline_and_classify_running`、`test_index_plugin_does_not_swallow_cancellation`、`test_journal_limit_skips_entire_index_write`。

回填正文查询用 VALUES 支撑的公共表表达式（common table expression，`candidate_keys`）将候选键组织为键表，与 `raw_messages` 按 `(source, msg_id)` 连接并驱动主键查找；档案与卡片的两个 LEFT JOIN 不变。`by_key` 按传入候选重建结果，保留重复候选及各自的 chunk 正文，跳过不存在的宿主。回归：`test_backfill_bodies_only_candidates_in_candidate_order`、`test_backfill_bodies_candidate_cte_drives_primary_key_lookup`。

跳过账本只登记没有正文的行——出域清理留下的路由占位行正文为空，按没有正文处理，否则这类行永远登记不上账本、每轮重新占满回填预算。chunk 落库时在同一索引单元事务内清除同名账本；因此回填早于 OCR 处理的占位符判定会在正文进入索引后自动失效，不会永久阻断模型切换后的重嵌入。账本有效性也由 GC 周期复核：已有正文的登记、无正文但档案中出现与 raw 不同的可索引正文的登记会被清除，后者在下一个维护周期回填，无须重新处理消息；单轮档案复核以 `_SKIPPED_RECHECK_BUDGET` 为上限，超出部分由多轮收敛。占位符档案保留登记，仍无可索引正文的占位符只登记一次，随后不再被反连接选中，不反复占用 LIMIT 预算窗口。回归：`test_mark_skipped_keeps_keys_with_existing_chunks`、`test_skip_ledger_cleared_when_realtime_indexes`、`test_upsert_chunks_skip_cleanup_rolls_back`、`test_backfill_skips_placeholder_without_archive`、`test_gc_prunes_skipped_when_chunk_exists`、`test_gc_recovers_skipped_when_archive_is_indexable`、`test_gc_keeps_skipped_for_placeholder_archive`、`test_route_only_row_without_indexable_body_does_not_churn`、`test_route_only_row_reindexes_after_archive_becomes_indexable`。

**回填正文按可索引性择优**：SELECT 分别返回档案、chunk 与 raw 正文，Python 助手 `_pick_backfill_content` 按档案 → chunk → raw 的顺序取第一个可索引正文，都不可索引时取第一个非空白正文。SQL 空白过滤以三列任一非空白为准，不让前面的空白遮蔽后面的正文；只按来源优先会让一次 OCR 失败的档案遮蔽更早成功写入的 chunk 正文，把可索引行误判为占位符。可用档案保留处理时的富化快照，chunk 丢失时仍能恢复 OCR 正文；存量无档案消息按 chunk → raw 回退，不补写历史档案。回归：`test_backfill_prefers_indexable_chunk_over_placeholder_archive`、`test_backfill_prefers_archived_content_over_raw`、`test_backfill_falls_back_to_chunk_then_raw`。

不可索引的历史 chunk 在回填选中时持 `storage_lock` 清空正文、发送者与卡片关联并删除 FTS 行与向量，保留路由后由跳过账本吸收，否则账本无法登记、维护循环无法排空；整行删除会丢掉迁移后的归属，只能回退 raw 首次路由，整行删除留给 `gc_orphans`。正文为空的路由占位行同样保留。清空判据在持锁后按当前正文复核，锁外快照只用于挑候选，避免撤销实时管道已恢复的有效索引；FTS 删除与告警计数也只使用复核后仍不可索引的键。回归：`test_backfill_clears_unindexable_chunk_and_drains`、`test_backfill_keeps_chunk_recovered_during_embed_wait`、`test_clear_unindexable_chunks_rechecks_current_content`、`test_clear_unindexable_chunks_respects_sqlite_variable_limit`、`test_route_only_row_without_indexable_body_does_not_churn`。

档案复核窗口按 `(source, msg_id)` 稳定轮转，取满时将内存游标推进到本批末尾，未取满时复位，下轮从头复核；不可索引的档案不会永久占满窗口。回归：`test_skipped_recheck_rotates_through_stuck_window`。

回填在锁外等待嵌入时，实时批次仍可能改写同一 chunk，随后回填写回旧正文与自洽向量。可索引档案是不可变正文权威，既有竞态限于无档案的未处理重试窗口；正文择优与账本失效修复不扩展既有正文并发写入契约。

索引落库统一经过 `_persist_chunks`：先持久化本批全部 chunk 键，再用 `RagStorage.transaction()` 将 chunks、跳过账本、FTS 与向量一次发布。库层函数只执行 SQL，不提交或回滚；提交尚未发布时取消或异常会回滚整个单元，不能留下新正文配旧向量，也不能靠后续元数据提交发布半批。成功提交后确认已写向量的键，以及整批因出域被裁掉、载荷已清空的键；无向量、提交等待被取消或确认清单失败时保留意图，恢复会重新嵌入。回归：`test_unit_publishes_all_legs_once_without_library_commits`、`test_failed_unit_rolls_back_every_leg_and_retains_intent`、`test_journal_recovers_missing_vectors_after_restart`、`test_recovery_reembeds_pending_key_with_matching_chunk`。

索引意图清单（Journal，`RagJournal`）只存键，不存正文：路径为 `paths.user_data_dir()/rag/<db-key>/pending.json`，`db-key` 由 `paths.rag_database_key` 单源计算，索引与清单共用此键。格式为 `{"v": 1, "seq": <int>, "keys": [[source, msg_id, seq], ...]}`；追加推进序列并按消息键去重，确认只删除指定键，清空后保留空清单。写入使用同目录临时文件、flush、文件 `os.fsync` 与 `os.replace`；POSIX 替换后同步父目录；目录持久化（directory durability，`DirectoryDurability`）是索引与清单共用的创建协议，索引打开连接之前也必须完成；同路径消费者共用首次创建的待同步链，链为空时新实例重新同步 `rag/<库键>`、`rag` 与数据根三层，并对 `mkdir(parents=True)` 在数据根之上新建的目录逐层同步父目录项——目录项持久化要同步其父目录，漏掉新建的那几层等于没建。同步范围到「第一个既有祖先」为止：它因为直接装着新建的目录仍要同步，再往上的既有祖先不参与。因此只有数据根已存在时，只可穿越而不可读的上层目录才不影响索引；数据根本身缺席、需要沿着不可读祖先往下建时，那层祖先仍要打开。目录已存在不代表祖先目录项已持久化，新实例接管已完成状态时重做三层；未完成的上级目录链保留在进程内的路径注册表，只覆盖同进程新实例接管；跨进程待办持久化尚未实现。待同步清单在首次建目录之前就确定，`mkdir(parents=True)` 建到一半失败也不丢，同路径的索引与清单共享待同步状态及可重入互斥，接管者下次写入重试整条链，全部成功才清空并允许写入成功；常态写入只同步清单目录。同步清单在同路径状态未完成时只算一次，前提是数据根在一次进程生命周期内保持稳定：运行期被整体删除再重建时，重建出来的祖先目录项不会重算。相对数据根在构造时锚定为绝对路径，进程 `chdir` 后清单不会落到别处。回归：`test_directory_chain_syncs_created_ancestors_only`、`test_directory_chain_syncs_for_new_instance`、`test_directory_chain_failure_retries_after_same_process_takeover`、`test_journal_skips_unreadable_ancestor_above_data_root`、`test_mkdir_failure_keeps_chain_for_retry`、`test_index_directory_failure_retains_chain_before_journal_write`、`test_directory_sync_failure_survives_consumer_handoff`、`test_directory_sync_holds_shared_lock_until_chain_finishes`、`test_relative_data_root_anchors_to_absolute_path`、`test_symlinked_data_root_syncs_through_alias`。这些守卫只核对目录同步清单，真实掉电耐久仍需 POSIX 实测。Windows 不支持普通目录描述符而跳过目录同步。任何同步失败都抛 `JournalIOError`，调用方跳过本批索引写入，旧完整文件不被半写覆盖。键上限为 `MAX_KEYS = 4096`，超限保留最早写入的键并 WARNING 丢弃数量，同时抛 `JournalIOError` 拒绝整批索引写入，避免被丢弃的键没有持久意图却照常落索引；损坏或未知版本改名为 `pending.corrupt-<UTC 时间戳>` 后按无清单处理并 WARNING。无清单、损坏与超限都不触发全量重建，避免昂贵重嵌入且默认回填窗口仍覆盖不到旧消息。回归：`test_atomic_write_and_roundtrip`、`test_ack_keeps_empty_manifest`、`test_limit_keeps_oldest_and_warns`、`test_corrupt_manifest_is_quarantined`、`test_unknown_version_is_quarantined`、`test_write_failure_preserves_previous_manifest`、`test_empty_journal_does_not_rebuild_legacy_database`、`test_posix_directory_fsync_orders_and_errors`、`test_directory_sync_retries_ancestors_after_failure`、`test_directory_sync_failure_skips_index_write`、`test_journal_limit_skips_entire_index_write`。

路径状态注册表使用弱引用（weak reference，`WeakValueDictionary`），已完成且无人引用的状态随 GC 回收，同路径重新打开获得未计算的新状态；未完成链在建目录前登记到强引用表，整链同步成功后才移除，避免旧消费者释放后丢失尚未同步的祖先。注册表操作在全局互斥内完成，目录创建、整链重试与清单写入仍持同路径共享锁。回归：`test_completed_directory_states_are_collected`、`test_pending_directory_state_survives_collection`、`test_directory_sync_holds_shared_lock_until_chain_finishes`。

启动顺序是锁内 `prepare()` → 锁外清单恢复 → 恢复就绪后预热 → 启动维护循环；循环每轮按清单恢复 → 回填 → GC 与账本复核执行。`activate` 在预热之前等待 `recover_pending()` 完成，未就绪则跳过预热交维护循环重试，维护循环每轮无条件重读清单，包含启动已就绪后运行期遗留的键；空清单直接保持或恢复 `ready`，不短暂进入 `running`，只有确有待办才关闭闸门。恢复失败沿用嵌入指数退避，成功立即回到 `ready`。回归：`test_maintenance_rechecks_journal_after_ready`、`test_maintenance_retries_recovery_before_backfill_and_backs_off`、`test_recovery_failure_retains_intent_and_retries`。

恢复按 `backfill_batch` 分批，对仍在启用会话与 `group_only` 范围内的待办键重新嵌入，纯 FTS 缺口也通过一次重嵌修复。旧向量无法证明与当前正文同版本，即使当前模型向量已存在且 chunk 正文与择优正文一致，也不能跳过重嵌。存储锁内读取档案、chunk 与 raw，复用 `_pick_backfill_content` 取正文与宿主，同时按已提交路由判定范围（有 chunk 用 chunk 的会话，首次建索引才回退 raw）；锁外嵌入，锁内重新核对当前范围、宿主与正文后经 `_persist_chunks` 写入并确认。清单记录、FTS 同步、向量写入或确认失败仍保留待办，不误确认未完成写入。回归：`test_recovery_reembeds_pending_key_with_matching_chunk`、`test_recovery_repairs_fts_via_reembed`、`test_recovery_fts_reembed_failure_keeps_intent`、`test_recovery_reembeds_when_current_vector_is_not_reusable`、`test_recovery_rechecks_hosts_after_embedding`、`test_recovery_scope_follows_route_not_raw`。

已退出索引范围、已删除宿主或不可索引的键，清空正文、发送者与卡片关联并删除 FTS、向量与跳过账本后确认，正文不得因为恢复而重新出境；键、会话与群名保留下来作为路由事实——整行删掉就只能回退 raw 首次路由，已迁出旧会话的消息会被旧会话重新问出来。不创建 raw 消息。宿主只认 raw 或 chunk，只剩档案的键按无宿主处理，不创建空会话的 chunk。回归：`test_recovery_drops_out_of_scope_without_embedding`、`test_recovery_rechecks_scope_after_embedding`、`test_recovery_allows_enabled_direct_session_when_group_only_off`、`test_journal_recovers_deleted_raw_content`、`test_journal_drops_keys_without_host`、`test_recovery_drops_archive_only_key`、`test_recovery_scope_follows_route_not_raw`、`test_out_of_scope_cleanup_keeps_route_drops_payload`。

租约互斥守卫 `_lease_guard()` 使用同目录的 `lease.lock`，将过期检查、抢占、创建与失败清理串行化；POSIX 使用 `fcntl.flock`，Windows 使用首字节的 `msvcrt.locking`，接口缺失或加锁失败均拒绝恢复。锁文件只做互斥、不承载租约状态，保留在目录中；`release()` 与创建、抢占、失败清理共用同一守卫，mtime 归属判断与删除都在锁内完成，避免检查后被接管再误删。守卫退出失败时，补偿先以 `_lease_guard(wait=False)` 非阻塞重取互斥锁，再在锁内核对设备号、inode 与租约时间戳后删除；互斥锁忙时 WARNING 保留文件并在本实例的 `_pending_discards` 中记住这一代的身份（路径、设备号、inode 与时间戳）；各代整体去重并存，超过八条按时间戳淘汰最旧一代，被淘汰的代退回年龄检查等过期抢占。同一实例下次 `acquire_lease()` 先非阻塞重试补偿再获取新租约；重试时身份不符的代直接出队，删除失败保留待办，租约创建失败后的清理同样把删不掉的文件登记为待重试（`test_failed_creation_retains_identity_when_unlink_fails`），清理已删掉文件而只是守卫退出失败时不重新入队，仍抛最初的 `JournalIOError`——设备号与 inode 会被文件系统复用，时间戳一起比对才分得清本代文件与接管者新建的文件；三者都相同的不同文件仍无法区分，这是既有身份模型的限制，互斥锁只保护检查到删除这一段。非阻塞重取避免退出失败残留的锁描述符造成自锁死；锁外补偿若在检查后挂起至租约过期，竞争者合法接管后会被恢复的删除误伤。回归：`test_lease_cleanup_when_guard_exit_fails`、`test_lease_cleanup_unlinks_under_guard`、`test_lease_cleanup_keeps_file_when_guard_busy`、`test_pending_discard_retried_on_next_acquire`、`test_pending_discard_survives_cleanup_failure`、`test_pending_discard_distinguishes_same_stamp`、`test_pending_discard_overflow_keeps_newest`、`test_pending_discard_keeps_distinct_generations`、`test_resolved_discard_is_not_requeued`、`test_failed_creation_retains_identity_when_unlink_fails`、`test_lease_cleanup_keeps_lease_with_reused_inode`、`test_lease_cleanup_keeps_original_error`、`test_lease_cleanup_warns_when_compensation_exit_fails`、`test_lease_guard_nonblocking_busy`。文件租约 `lease` 以 `O_CREAT|O_EXCL` 写入 pid，mtime 超过 10 分钟可抢占；未取得租约的进程跳过本轮恢复，不阻塞实时索引。租约创建后写 PID、更新时间或读取 `fstat` 失败时关闭描述符：文件年龄不超过 `LEASE_SECONDS` 时清理本次创建的文件（`fstat` 成功时还须核对设备号与 inode 一致），过期文件保留并 WARNING，交由后续抢占。回归：`test_failed_lease_creation_cleans_up_when_fstat_fails`、`test_failed_lease_creation_preserves_stale_when_fstat_fails`、`test_lease_release_uses_guard`、`test_lease_release_is_idempotent`、`test_lease_guard_does_not_wrap_body_errors`、`test_lease_guard_tolerates_concurrent_byte_init`。年龄与设备号、inode 比较保留为纵深防御；跨进程互斥消除检查之后长时间挂起再恢复而误删竞争者租约的窗口。回归：`test_failed_lease_creation_removes_owned_file`、`test_failed_lease_creation_preserves_replacement`、`test_failed_lease_creation_preserves_stale_replacement`、`test_recovery_lease_contention_does_not_block_index_writes`、`test_lease_competition_and_stale_takeover`、`test_lease_guard_serializes_takeover`、`test_lease_guard_released_on_error`、`test_lease_guard_platform_protocol`、`test_lease_guard_failure_closes_descriptor`。

恢复闸门按 `recovery_state` 的 `pending` / `running` / `ready` / `failed` 判定，只有 `ready` 允许问答和重建索引；未就绪返回 503，失败文案含 `recovery_reason`，退役提示优先。嵌入长期不可用时，无向量批次的待嵌键会累积，重启恢复须等嵌入可用并补齐索引才放行，不丢弃意图以回避闸门。状态接口仍返回 200，`recovery` 报状态，`available` 仅在未退役且恢复就绪时为真；HTTP 早于 `activate` 到达时，状态路由也只读取内存快照，不补做 `prepare()`、不建表或取锁，也不提前放行恢复闸门。省略清单（journal，`RagJournal`）只跳过清单 I/O；未传存储对象（storage，`RagStorage`）时，`prepare()` 仍按 `config.db_path` 打开或创建索引。需要隔离的调用方必须传入使用独立数据根的 `RagStorage`；插件装配才按 `config.db_path` 注入清单。所有侧车路径经 `paths.user_data_dir()`，尊重 `BRIEFDESK_DATA_DIR`，benchmark 真子进程与 wheel 安装态探针真写清单，额外通过 Windows `WIN_PD_OVERRIDE_LOCAL_APPDATA` 或 POSIX `XDG_DATA_HOME` 注入测试独占的平台默认根，先断言真子进程打印的默认根位于注入目录内，以该根下没有 RAG 侧车文件判断泄漏，不把应用在真实用户目录的并发写入误报为泄漏。泄漏扫描使用 `os.scandir` 与 `DirEntry` 检查文件和目录，避免 Python 3.13+ 的 `Path.rglob` 与 3.14+ 的 `Path.is_file` 吞掉 `OSError`；只有默认根下的 `rag` 目录不存在时判为无泄漏，在条目类型检查时消失的条目按不存在处理，排队后消失的子目录仍按检查失败处理，其余检查错误在探针失败时给原异常附加说明、探针成功时抛带原因链的 `SmokeFailure`。回归：`test_persist_records_intent_without_vectors`、`test_recovery_gate_blocks_ask_and_reindex`、`test_status_reports_recovery_state`、`test_status_before_activate_reports_pending`、`test_default_engine_has_no_journal_io`、`test_setup_injects_journal_for_configured_database`、`test_rag_journal_sidecar_uses_injected_data_root`、`test_journal_probe_checks_writes_and_leaks`、`test_journal_probe_verifies_subprocess_default_root`、`test_journal_probe_handles_leak_check_failure`、`test_journal_probe_inspection_failure_reaches_main_output`、`test_journal_probe_missing_rag_directory_has_no_leak`。

启动预热必须等恢复就绪，恢复失败交由维护循环重试，避免空缓存用旧维度多数删除已确认的新维度向量。关键词检索按 `storage_lock → 索引锁` 顺序，将会话权限读取与关键词召回放在同一个核心锁区间；停用提交之后开始的检索不得召回该会话。两条查询路径的会话过滤共用 `json_each` 单绑定，过滤在 `LIMIT` 之前完成。历史回填以核心 `items` 的 `(source, source_msg_id)` 恢复卡片关联；没有关联时保留空 `item_id`。跳过账本的复核游标只在索引事务提交后推进，回滚后下一轮仍从原位置读取。回归：`test_activate_recovers_dimensions_before_warming`、`test_keyword_scope_remains_locked_while_waiting_for_index`、`test_large_session_scope_uses_one_binding_before_limit`、`test_backfill_restores_core_card_links_on_empty_index`、`test_skipped_recheck_cursor_stays_on_rolled_back_page`。

不可索引历史 chunk 的复核与清理按固定键块执行，每块最多 400 个复合键，避免大回填预算超过 SQLite 绑定变量上限；仍在锁内按当前正文复核，已恢复的正文不得误删。回归：`test_clear_unindexable_chunks_respects_sqlite_variable_limit`、`test_clear_unindexable_chunks_rechecks_current_content`。

清单恢复不改变既有 GC 的 raw 宿主契约：raw 永久缺失时，即使档案允许本轮恢复富化 chunk，后续孤儿对账仍会清走该派生索引。清单只保证补齐记录过的写入，不替代消息生命周期或扩大检索作用域。回归：`test_journal_recovers_deleted_raw_content`、`test_gc_orphans_across_connections`、`test_maintenance_gc_removes_orphans_on_both_connections`。

回填经 `_persist_chunks` 向 `upsert_chunks` 传入 `sender_id_fill_only=True`，冲突时仅填空 ID；实时路径仍允许非空新 ID 覆盖旧值，两条路径都不让空输入擦掉已知 ID。嵌入等待在锁外，回填快照的非空身份也可能落后于实时重索引，单纯保护空输入仍会把较新的身份换回旧值。回归：`test_backfill_only_fills_identity_after_realtime_reindex`、`test_upsert_identity_rules`、`test_backfill_preserves_ocr_item_and_watermark`。

**路由归属以已提交 chunk 为准**：核心 `sessions` 决定权限，`rag_chunks.session_id` 决定归属，只有首次建索引（库中还没有该键）才回退 `raw_messages` 的首次路由。后台回填与恢复都在索引单元内重读已提交路由后再写：嵌入在锁外等待期间，实时批次可能已把消息迁到别的会话，按锁外快照写回会把归属拉回旧会话，出现「新会话问不出、旧会话反而问得出」。实时重处理是唯一允许迁移路由的写入面。回归：`test_realtime_write_migrates_route`、`test_backfill_follows_committed_route_not_raw_first_route`、`test_background_write_preserves_route_changed_after_snapshot`、`test_reenabled_route_reindexes_without_route_fallback`、`test_backfill_ignores_out_of_scope_route`。

姓名仅在保留非空既有 ID 时保留，否则使用传入姓名。已有 ID 且传入 ID 为空时，两种模式都保留原 ID 与姓名；已有 ID 且仅补空值时，即使传入相同 ID 也保留原姓名；实时写入非空 ID 时则使用传入 ID 与姓名。既有 ID 为空时，两种模式都使用传入姓名，包括两侧 ID 都空的改名，避免缺 ID 的发送者永远沿用旧名。回归：`test_upsert_identity_rules`。

FTS 以 `rag_chunks` 的已落库值为单一事实源，不从调用方快照复制姓名。`sync_fts` 保持 `list[ChunkRow]` 参数契约，但只提取去重后的 `(source, msg_id)` 键，删除与插入分别批量执行 `executemany`，插入用 `INSERT ... SELECT` 直接读取 `rag_chunks`，不增加逐行回读；保留身份时，关键词索引与展示姓名因此不会分叉。回归：`test_fts_matches_persisted_identity`。

核心锁与索引锁按核心在前、索引在后的顺序取得，网络嵌入与快照解析均在索引锁外执行。`_read_embedding_snapshot` 在一个读单元内取得计数、行与水位，返回后释放视图，再解析和安装缓存；过期视图与游标不能继续读写。检索在作用域读取之后复查存储可用性再捕获快照，隔离后即使缓存里还有条目也不再服务。索引取消收尾只影响索引连接，不使用核心去重的嵌入锁。回归：`test_core_facts_are_never_read_under_index_lock`、`test_cursor_cannot_outlive_its_storage_unit`、`test_identity_update_reaches_retrieval_without_full_refresh`。

**检索命中按当前行回填证据**：缓存只用于打分与作用域裁剪，答案的正文、身份与排序时间一律按命中键回读 `rag_chunks` 的当前行。失败模式：身份更新（发送者、群名、发送者 ID）与消息迁移都不产生新的向量行，`created_at` 水位增量永远看不到它们；把缓存行当证据会把旧姓名发给模型，或把已迁出会话的消息从旧会话答出来。回读缺行或载荷已清空（出域清理留下的路由占位行）的命中直接剔除；缓存路由与已提交行的 `session_id` 不一致时丢弃该向量腿、整表重读缓存后重试，三轮仍不一致则本轮拒答而不猜归属；重读必须走 `force_full`——增量读取按水位取行，路由迁移不改水位，用它重试会一直看到旧归属。作用域裁剪仍用缓存里的会话元组在打分前完成，保留「作用域内 top_k」语义。快照同时记下自己覆盖的会话白名单：白名单变化（会话重新启用）让刷新改走整表重读——重新启用的会话向量早于当前水位，增量读取取不到；检索在打分前还要确认本次冻结的作用域被这份快照覆盖，否则现场按本次作用域读一份局部快照作答：局部快照只解出本次可用的条目，维度沿用已安装快照、不匹配的行跳过而不删除，水位与计数也不回写——拿一个会话的子集去决定全局维度判据，会删掉别的会话里仍有效的新维度向量（回归：`test_reenabled_session_vectors_reenter_cache`、`test_scoped_refresh_does_not_hide_other_query_scope`）。关键词腿在融合态里带上它召回时的可搜索字段（正文、发送者名、群名）：回读时这些字段变了，这一腿的依据就不存在了，只走关键词的命中直接丢弃、两路都有的摘掉关键词标记并撤销它带来的融合加分；向量腿同样记着打分时的正文，正文改了这条腿的分数就不再适用（只改姓名与群名不影响向量打分，照常保留）——否则低相似度的失效命中会排在向量第一名前面，拒答门按它判定就会把正确候选一起丢掉（回归：`test_keyword_hit_on_rewritten_body_does_not_pass_gate`、`test_keyword_hit_on_rewritten_identity_does_not_pass_gate`、`test_stale_keyword_boost_is_revoked_before_gate`、`test_scope_not_covered_by_shared_cache_reads_local`、`test_vector_score_not_applied_to_rewritten_content`）。路由世代（`_route_epoch`）补齐了这条裁剪的自愈能力：事务提交成功且确实改了 `rag_chunks.session_id` 的写入推进它，身份更新不推进（身份由命中回读负责，不该让检索整表重读）；提交结果无法确认时（等待被取消或事务异常）只在「确实改过会话」或「还没比对到路由」的批次上保守推进一次——多算一次只让下一次检索多一次整表重读，漏算会让新会话一直问不出（回归：`test_cancelled_route_migration_still_heals_new_scope`、`test_cancelled_commit_that_published_reaches_retrieval`）。刷新发现世代不一致就改走整表重读，检索在打分前再比一次，覆盖「刷新之后、打分之前」提交的迁移。没有这个信号，刚迁入的消息在新会话里会一直问不出，直到旧会话查询或维护预热顺带纠正；世代只存在内存里：进程重启后缓存本来就是空的，跨进程读无需对齐。回归：`test_hit_identity_and_order_come_from_current_row`、`test_deleted_row_cannot_be_answered_from_cached_vector`、`test_route_move_stops_answering_from_old_scope`、`test_fts_hit_moving_out_of_scope_mid_retry_is_not_answered`、`test_persistent_route_mismatch_refuses_after_bounded_readback`、`test_route_move_heals_new_scope_without_old_scope_query`、`test_route_move_after_refresh_is_caught_before_scoring`、`test_engine_route_write_advances_route_epoch`、`test_identity_only_write_keeps_route_epoch`。

检索=向量缓存（created_at 水位增量填充、解析在工作线程、模型切换/GC 行数回退整表重建）+FTS 双路 RRF 融合→拒答门（无 FTS 命中且 top1 余弦 < min_score 即 None）；**查询嵌入失败降级**：嵌入端点故障时不再整体拒答，降级 FTS-only（关键词可命中的问题仍可回答，日志 WARNING 标注）；回答强制 `[n]` 引用（未标注回退全部证据）并按 JSON 契约输出（`ask` 的引用语义：JSON 契约给出 `citations` 列表即以其为准——空列表 = 无依据，不回退；仅无 JSON 契约的纯文本回答才回退 `[n]` 正则、再回退全部证据，此为有意的兼容行为；空 choices/空答案按拒答返回而非伪装成正常回答；编号只收 int（排除 bool）、整数值浮点（JSON 模式下部分供应商把整数输出为 1.0）与纯数字字符串）（`{"answer","citations"}`——rag_chat 与 chat 共用 `_use_json_object` 的 `AI_JSON_MODE` 与生效模型/Key 启发式，`allow_local_auto=False`，命中时传 `response_format`，引擎双态解析，纯文本供应商回退正则），证据块压平换行防伪造、单条超长截断（`RAG_EVIDENCE_CHARS`，默认 600，截断以「…」标注），system prompt 含防指令注入条款。

向量表与 chunks、FTS 同属独立索引库；常驻维护循环=排空回填（逐批数量守卫、失败指数退避）→ GC 孤儿对账 → 缓存预热 → 休眠。嵌入硬依赖 EMBED_*（缺失 setup 抛 PluginDisabledError 自禁用）。**问答独立 AI 通道**：`RagSettings`（`env_prefix="RAG_"`）除检索参数外还持有 `model`/`api_base`/`api_key` 三项模型通道配置（`api_key` 为 `SecretStr` 且自带 `KeyringSource`，`RAG_API_KEY` 已登记进 `secrets_store.SECRET_NAMES`），留空即回退主链路；引擎按 override 参数传给 `ai_ports.rag_chat`，`ai_provider` 只按 `(base_url, api_key)` 缓存备用客户端，不读 `RAG_*`——保持 rag → ai_provider 的单向依赖。隐私口径：索引/嵌入/问答内容会发送至所配置的第三方 AI API（与 classify/dedup 同口径），mask_content 不覆盖 Token/Key 形态

`_ensure_db_ready` 使用单飞锁（single-flight lock，`_schema_lock`）串行化首次 schema 初始化，并在锁内二次检查 `_schema_ready`，避免并发首次调用重复迁移与提交（回归：`test_concurrent_ensure_db_ready_migrates_once`）。

历史回填按时间戳降序、来源与消息 ID 升序组成的稳定键分页读取核心元数据，每页释放核心存储锁；先排除窗口外、按已提交路由判定的作用域外、已索引和已跳过的键，再读取候选正文，空正文不占候选预算。索引状态反连接先查询该页的全部候选键，再在 Python 里按已提交路由筛掉出域项，不读取整份索引；相同时间戳不影响分页续进，最新消息仍优先处理。回归：`test_backfill_pages_keys_before_budget_and_reads_only_candidate_bodies`、`test_backfill_skips_placeholder_without_archive`、`test_scope_filters_before_limit_without_core_tables`。

GC 的跳过登记复核先按稳定键取得无正文的键页，再读取这些键的富化档案与原文；空账本不读取正文，未变化的档案不占差异复核预算，最终事务再次检查登记仍在且没有正文。孤儿清理仍读取核心和索引的完整键集合，正文只投影成布尔标志，不把正文搬进内存。回归：`test_gc_reads_only_pending_archive_pages`、`test_gc_rechecks_pending_key_after_content_read`、`test_skipped_recheck_rotates_through_stuck_window`。

索引视图的 SQL 在 SQLite worker 上临时安装授权器（authorizer，`set_authorizer`），拒绝事务和保存点控制动作，执行与移除授权器同属一个队列操作；调用方任务上下文只标记视图 SQL，存储对象的提交与回滚不受此授权器阻挡。目录创建与同步在工作线程执行，仍共享待同步链及目录锁，返回事件循环后复核关闭和隔离状态。首次连接由独立任务初始化，调用方取消只隔离存储，清理任务等待初始化结果后关闭连接并回收 worker，不依赖旧版驱动是否捕获取消。回归：`test_view_rejects_sqlite_transaction_statements`、`test_directory_sync_runs_off_loop_and_rechecks_terminal_state`、`test_cancelled_initial_connect_is_drained_with_legacy_cancel_semantics`。

向量缓存不因索引写入而作废：缓存只用于打分与作用域裁剪，命中证据、身份与路由一律按命中键回读当前行（见下文「检索命中按当前行回填证据」）。新增或替换的向量靠 `created_at` 水位（`>=` 比较，同秒写入也能拾取）增量拾取；删除（清载荷、GC 孤儿行）与写入时间早于已提交最大版本、跨模型覆盖同一个键这几种不产生可见新行的改动，都登记整表重读义务，由下一次成功的全量读取清除；坏向量清理走的是按已确认版本精确逐出，不依赖整表重读；路由迁移靠路由世代。写入路径因此不再持有失效世代、未收尾写入计数与确认围栏。失败模式：把每次写入都当作缓存作废信号时，身份更新这类不产生向量行的写入会让检索整表重读并全量解析，大库上每次写入都要付一次全表成本，而它们对答案的唯一影响已经由命中回读承担。回归：`test_identity_update_reaches_retrieval_without_full_refresh`、`test_identity_update_after_snapshot_still_reaches_retrieval`、`test_cancelled_commit_wait_uses_committed_rows_only`、`test_cancelled_commit_that_published_reaches_retrieval`、`test_failed_chunk_batch_cannot_publish_via_later_meta_commit`、`test_unknown_outcome_keeps_recovery_intent`。

强制全量刷新（full refresh，`force_full`）只给查询传空水位，未切换模型时成功前保留原水位与计数。维度决策仅在未切换模型时用 `created_at >= previous_watermark` 的已解析子批，子批为空才回退整批；模型切换时用全批，不能让旧模型水位排除新模型的有效向量，安装仍用全批，让整表读取覆盖旧水位之前的行。维度漂移先清空缓存再整表重读，只发布一次最终快照，不做增量安装再递归补读。决策维度与安装继承是两件事：决策维度可能来自上一轮漂移留下的目标维度（整表里旧维度占多数时也不推翻它），而安装基线只收与决策维度一致的已安装条目——删除阶段失败会让旧快照与目标维度同时留下，重试时漂移判定为假，若按旧快照整批继承就会把旧维度条目与新维度批次混装，快照构造抛维度不一致，且该异常在每次重试里复现。刷新自身改读整表的分支（漂移）同时登记全量重试标记：重读失败后下一次刷新仍按整表口径读取，空表分支才会清理遗留的目标维度；否则残留的旧目标维度会让之后整表读取按旧维度判多数，把新维度行当坏行删除。回归：`test_identity_full_refresh_uses_pre_full_batch_dimension`、`test_dimension_decision_ignores_previous_watermark_after_model_switch`、`test_dimension_delete_failure_preserves_retry_basis`、`test_dimension_drift_reads_full_table_once_and_publishes_final`、`test_drift_retry_after_failed_full_read_keeps_full_obligation`、`test_drift_retry_does_not_inherit_incompatible_cached_entries`。

向量缓存以单个快照（`_VecSnapshot`）发布：条目、矩阵、键、会话、维度、模型与水位一起构造、一起替换，矩阵在局部构造并校验维度对齐后才安装。失败与清空的边界分四种：普通的解析、读取与构造失败只丢弃本次结果，已安装快照保持可用；换模型、行数回退与维度漂移先发布空快照，这正是它们的语义，漂移的目标维度随整表重读保留；本批已提交过坏向量删除、随后快照构造又失败时同样发布空快照，而不是保留可能仍含已删键的旧快照，并登记全量重试；已提交删除的结算重建由 `RagStorage` 按确认版本收尾，重建构造失败时保持原快照并由连接隔离兜底。检索在作用域读取之后、快照捕获之前复查存储可用性，隔离后不服务缓存。回归：`test_parse_failure_and_cancel_keep_previous_snapshot`、`test_model_switch_failure_clears_old_vectors`、`test_retrieve_refuses_quarantined_storage_before_snapshot`、`test_drift_to_new_dimension_survives_old_majority`、`test_full_refresh_drift_drops_incompatible_cached_entries`、`test_empty_full_snapshot_clears_drift_target`、`test_settlement_rebuild_failure_keeps_previous_snapshot`、`test_bad_vector_delete_failure_keeps_cached_entry`、`test_bad_vector_cleanup_survives_settlement_cancelled`。

坏向量清理只删除来源、消息 ID、模型、时间戳与向量原文均匹配的完整快照版本，避免误删已被实时重嵌的行。正常删除由独立索引单元提交，返回实际删除的键，再同步逐出并重组矩阵；异常后只按已提交版本回读确认逐出，回读失败或缺少计数也隔离整个索引，不能保留已删行的缓存继续服务。回归：`test_bad_vector_cleanup_preserves_replaced_snapshot`、`test_bad_vector_cleanup_evicts_only_deleted_keys`、`test_bad_vector_cleanup_retires_connection_when_settlement_fails`。

异常结算由 `RagStorage._settle` 统一保护：同连接查询排空此前 SQL，事务仍打开时回滚，再确认终态和计数；坏向量清理还在同一个持锁结算任务里用受限只读视图确认完整版本并收尾缓存，不重新获取索引锁。调用方取消不传给排空任务；任务自身取消可重启幂等排空，但调用方与排空任务共用有限重试额度。原始写入异常仍向上传播，取消 COMMIT 等待不会撤回已排队的提交。回归：`test_bad_vector_cleanup_survives_settlement_cancelled`、`test_settlement_cancellation_budget_shared_between_tasks`、`test_bad_vector_readback_parent_cancel_shares_settlement_budget`、`test_bad_vector_readback_never_reacquires_contended_index_lock`、`test_cancelled_commit_wait_uses_committed_rows_only`、`test_cancelled_commit_that_published_reaches_retrieval`。

结算整体受 `storage.SETTLEMENT_TIMEOUT` 的统一截止时间约束，默认总预算为 5 秒，最后 1 秒预留给取消确认。超时不依赖外部取消，工作线程卡住时也会进入隔离；重新开始排空不领取新的截止时间。回归：`test_bad_vector_cleanup_settlement_timeout_retires_engine`、`test_queued_sql_timeout_quarantines_whole_connection`。

结算回归使用存储模块专属的受控时钟，并握手确认排空、取消与回收状态，不修改事件循环的真实时钟；虚拟等待另有真实兜底期限，时钟未推进时明确报错，不替代虚拟预算。回归：`test_bad_vector_cleanup_settlement_timeout_retires_engine`、`test_clock_without_advance_fails_on_real_fallback`、`test_clock_virtual_deadline_keeps_original_timeout_semantics`。

租约回归显式推进到过期边界与新世代，避免平台时钟粒度让旧持有者误删测试中的接管租约。回归：`test_lease_competition_and_stale_takeover`。

环境变量 `BRIEFDESK_TEST_TIMEOUT_SECONDS` 启用的看门狗覆盖整个用例协议，包括失败后的夹具清理，正常或异常结束均撤销定时器并清除用例截止时间。pytest 的异常交互会取消全进程唯一的 faulthandler 定时器，外层 hook 在交互结束后按原截止时间的剩余预算重新武装，不给失败用例续期；收集期异常或未启用看门狗时不武装。异常交互本身若挂起，定时器仍可能处于已取消状态。用例协议之外的启动、收集、会话清理与解释器退出不受这条看门狗保护，其他插件在重武装后覆盖或取消同一定时器也可能造成保护空隙。回归：`test_watchdog_covers_entire_test_protocol`、`test_watchdog_survives_failure_before_hanging_teardown`、`test_watchdog_rearms_after_exception_interaction_with_remaining_budget`、`test_watchdog_normal_protocols_do_not_accumulate_or_leak`、`test_watchdog_always_disarms_and_clears_deadline`、`test_watchdog_does_not_arm_outside_active_protocol`。

异步生成器夹具的清理统一由 `tests/conftest.py` 的 `pytest_fixture_setup` 包装，使用真实 `asyncio.wait`，默认等待上限为 10 秒；超时先记录未完成任务的名称与协程等待链，再取消本夹具启动的任务，取消确认另限 1 秒，不使用会继续等待取消完成的 `wait_for`。RAG 用例的异常收尾与基准监管的 `asyncTearDown` 也使用同一清理入口；协程拒绝取消时不继续等待，由整个用例协议的看门狗兜底。回归：`test_fixture_cleanup_bounds_unreleased_event_and_dumps_coroutine`、`test_cleanup_cancel_confirmation_is_also_bounded`、`test_fixture_cleanup_without_limit_mutation_is_rejected`。

基准监管的测试清理即使超时，仍在 `finally` 中撤销 patch、复位运行与报告缓存、删除临时目录，原清理超时继续向上传播。清理守卫保留子进程超时与自然退出检查，不把 pytest 插件加载或收集时间计入清理期限；启动前故意延迟也不误报清理超时。回归：`test_supervisor_cleanup_timeout_still_restores_state`、`test_fixture_cleanup_bounds_unreleased_event_and_dumps_coroutine`、`test_fixture_cleanup_does_not_count_pytest_startup`。

任务对象栈与线程栈共用 `BRIEFDESK_HANG_DUMP` 指定的文件，未设置时退回 stderr；看门狗在终止进程前额外记录任务对象栈，避免去掉夹具清理上限后只剩事件循环的线程栈。不同诊断路径的句柄保留到会话结束，避免切换路径时关闭已武装看门狗的文件描述符。任务诊断仅写任务标识与源码帧，不输出帧的局部变量值。回归：`test_watchdog_without_dump_path_falls_back_to_stderr`、`test_fixture_cleanup_without_limit_mutation_is_rejected`、`test_dump_path_change_preserves_armed_stream`。

RAG 退役锁竞争用例必须在 `finally` 中放行 `_GateLock.release` 并回收 GC 任务；进入门闩的握手因调度延迟失败时，不能跳过放行，否则 `_MemoryEngineBase._autouse_setup` 的 `engine.teardown()` 与 `rag-index-close` 会再次等待同一门闩。连接回收放在独立的 `finally` 中，避免引擎关闭异常后遗留 SQLite worker。回归：`test_rag_gate_handshake_failure_releases_waiter_and_closes_workers`、`test_rag_unreleased_gate_dumps_actual_teardown_and_waiter_stack`。

真实文件库路径夹具不拥有连接，使用方必须关闭主库与嵌入库；子进程守卫同时覆盖用例成功与失败后的工作线程回收。回归：`test_core_connection_fixture_reaps_workers`。

自消息回查用例在断言后停止监听器并等待冲刷，不能把批缓冲定时任务留给测试运行器取消。回归：`test_lookback_miss_fails_open`、`test_same_rawid_looks_up_once`。

放弃结算时先隔离整个索引并撤销视图，再取消所有排空任务，在同一总截止内等待取消完成。未决任务超过总截止时可以释放索引锁，但连接永久不可复用，后台关闭仍继续回收工作线程；清缓存不能解除隔离。回归：`test_bad_vector_cleanup_exhausted_retries_does_not_release_unsettled`、`test_cancelled_unit_revokes_view_before_queue_settlement`、`test_quarantine_rejects_retained_views_and_close_never_revives`。

索引工作线程的 `join` 使用独立真实期限，超过期限仍存活时隔离索引并记录“索引 worker 未能回收”，关闭以明确异常返回，不把无限等待留给默认线程池。回归：`test_close_unresponsive_worker_is_bounded_and_quarantined`、`test_cancelled_close_still_reaps_index_worker`、`test_close_error_still_joins_the_index_worker`。

队列是否排空只能由同连接查询返回确认，不能从 `in_transaction` 的旧值推断。取消时已排队的 BEGIN、DELETE 或 COMMIT 可能尚未执行；查询或事务终态未确认就隔离整个索引，避免下一位写入者发布遗留 SQL。回归：`test_pending_begin_is_not_mistaken_for_finished_transaction`、`test_queued_sql_timeout_quarantines_whole_connection`。

异常收尾的缓存逐出以回读的已提交状态为准，事务已结束不等于提交成功，SQLite 自动回滚也会清除 `in_transaction`。逐键使用 `source = ? AND msg_id = ? AND model = ? AND created_at = ? AND embedding = ?` 完整版本条件查询计数，仅逐出计数为零的版本，保留回滚恢复的版本；被替换的旧版本也算消失，新向量由增量刷新拾取。所有回读完成后同步逐出并只重组一次矩阵，逐出到矩阵重组之间不再 await。回归：`test_bad_vector_cleanup_does_not_evict_after_automatic_rollback`、`test_bad_vector_cleanup_evicts_only_committed_versions`、`test_bad_vector_cleanup_survives_settlement_cancelled`。

引擎不可用状态由 `embed_settlement_failed` 汇总索引隔离、索引关闭和引擎关闭状态。结算失败保留日志与原始异常；关闭不可逆，不能通过重建单个引擎状态或清缓存重新打开旧连接。回归：`test_bad_vector_cleanup_retires_connection_when_settlement_fails`、`test_quarantine_rejects_retained_views_and_close_never_revives`。

未决索引恢复要求重启并读取保留的意图清单，核心去重连接不受索引隔离影响。索引关闭即使被取消、超时或底层 close 抛错，也继续回收自己的工作线程；核心生命周期不等待索引重建。回归：`test_index_quarantine_does_not_poison_dedup_connection`、`test_close_timeout_quarantines_without_stalling_core`、`test_cancelled_close_still_reaps_index_worker`、`test_close_error_still_joins_the_index_worker`。

退役对路由层可见。状态接口只读取内存快照，未准备索引时也不建表或取锁，继续返回计数与回填窗口，但 `available` 为 `false`；问答与索引维护端点返回 503，响应体带重启提示，页面仍沿用通用不可用文案，不回读服务端消息。回归：`test_retired_engine_reports_unavailable_and_blocks_writes`、`test_status_does_not_take_storage_lock_when_ready`。

索引隔离后所有索引写腿一起拒绝，不再按连接分工继续写 chunks 或 FTS；`_persist_chunks` 先保留意图，再拒绝写入。回填与 GC 同样拒绝，等锁后也必须复查不可用状态。核心嵌入写入即使正在等核心锁也继续成功，不存在 RAG 污染核心去重的连接级标记。回归：`test_retired_engine_rejects_all_index_writes_and_keeps_intent`、`test_journal_retired_write_keeps_intent`、`test_retired_backfill_step_refuses_without_consuming`、`test_maintenance_gc_refuses_retirement_while_waiting_for_lock`、`test_index_quarantine_during_core_lock_wait_does_not_block_write`。

整表重读义务（full refresh obligation，`_vec_full_retry` 加登记序号 `_vec_full_obligation`）在全量读取开始时设置，刷新自身在中途改读整表（维度漂移分支）时同样登记，失败后没有新写入也必须全量重试，不能让行数回退检测失效后又跳过 key 差集裁剪。惰性写入本身不作废缓存，但四类不产生可见新行的改动必须登记它：索引单元清空了载荷（出域清理、不可索引键），或者改写了正文却没有同时写入新向量（嵌入失败、只更新了 chunk），后者会顺手删掉那个键的旧向量行——两种情况向量行都没了，而水位与行数都可能看不出这次删除；`_delete_pending_indexes` 与 GC 删掉的孤儿行，它们的键不会再有新版本推着水位前进；写入时间早于已提交最大版本或已安装水位（系统校时回退、并发已发布更高水位），因为增量读取按 `created_at >= 水位` 取行永远取不到这批版本；换模型之后才落地的旧模型批次，因为同一个键只有一行向量，这次覆盖会顶掉当前模型的那一行而命中回读只看 chunk。取消与异常出口按「可能已提交」登记同类义务。确认只认序号：刷新在首个 `await` 之前记下序号，安装时只有序号未变才清除，读取期间新登记的义务留给下一轮——否则并发清理会被这次安装顺手吞掉。全表已空时同步清空缓存与矩阵，并更新水位、计数和重试标记。回归：`test_failed_full_refresh_retries_without_chunk_write`、`test_failed_full_refresh_retries_with_unchanged_total`、`test_drift_retry_after_failed_full_read_keeps_full_obligation`、`test_removed_vector_does_not_starve_other_candidates`、`test_embedding_stamped_before_watermark_forces_full_refresh`、`test_payload_clear_during_refresh_keeps_full_obligation`、`test_stale_model_write_requires_full_refresh`。

索引单元的提交终态无法确认时隔离整个索引并保留恢复意图，不允许通过继续刷新或后续提交猜测终态。此前已提交的元数据不受回滚影响；库层没有保存点或内部提交，不能加入别人的未提交事务。回归：`test_failed_chunk_batch_cannot_publish_via_later_meta_commit`、`test_unknown_outcome_keeps_recovery_intent`、`test_unit_cleanup_failure_with_open_transaction_is_unknown`、`test_cancelled_commit_confirms_whole_unit_without_ack`。

全量刷新在解析与坏向量删除事务确认后才逐出或裁剪缓存，未切换模型时失败或取消后仍存在的完整版本保留缓存、矩阵和原水位，已消失版本按回读的已提交状态逐出并重组矩阵。模型切换会在读取前清空缓存，切换后失败不保留原缓存内容；整包在局部构造并校验维度对齐后才单次安装，普通构造失败时已安装快照不动，而本批已提交过坏向量删除时改为发布空快照并登记整表重读——旧快照可能仍含已删键，宁可先不服务也不留着可疑缓存。GC 与坏向量删除不额外作废缓存，由行数回退检测、命中回读缺行或整表重读义务拾取。回归：`test_dimension_delete_failure_preserves_retry_basis`、`test_identity_failed_full_refresh_keeps_cache_and_matrix_coherent`、`test_bad_vector_cleanup_cancelled_after_delete_finalizes_transaction`、`test_bad_vector_cleanup_does_not_evict_after_automatic_rollback`、`test_bad_vector_cleanup_evicts_only_committed_versions`。

#### briefdesk/plugins/weflow_legacy/poller.py

REST 历史回填（**按会话窗口**：`window_start_by_session` 提供各会话增量下界（会话水位-overlap）；缺省/无水位会话回退 `BACKFILL_HOURS`（默认 24h，启用即回填一次）；**-1 = 拉取全部历史**：不传 start、无年龄截止、offset 翻页至 hasMore=False，单会话守卫上限 2000 页，并打 WARNING；所有模式统一翻页，无单页硬顶）。`poll(client, enabled_sessions, is_processed, window_start_by_session=...)` 返回 `PollResult`（messages / sessions / contacts / session_count），**不触碰 DB**：联系人/会话/消息只产出数据，写库由 `poll_cycle` 统一完成；只轮询传入的已启用会话，`is_processed` 为应用层注入的已处理查询端口；每会话必打 INFO 汇总行（含 0 条，标注窗口=增量/回填/全量）。会话类型来自 chatlab 格式（`id`/`name`/`type`，channel→公众号）。**IGNORE_SELF 预滤**：`isSend==1` 的消息在候选循环直接丢弃并独立计数（`X 自己`），不标记 processed；同时检测整轮是否含 isSend 字段，缺失打 WARNING（该 WeFlow 版本过滤未生效）。

占位符卡回查 XML 后的拆条已处理判定改为**一次批量 `is_processed`**（此前逐卡一次，N 张卡 N 次 DB 往返；首轮 `msg_ids` 批量查不变）。候选在回查与归一化前按 `(createTime, -orig_idx)` 升序重排（同秒以倒序列表反向序号保旧先新后，不按字符串 `serverId` 字典序排序，文章拆条保持单条内 XML 文档序）。翻页仅首页（offset=0）保留 `retry_on_empty` 竞态兜底，翻页空结果即末页不再重试（否则每个空闲会话每轮固定多付 500ms 串行延迟）。**文章占位符回查**：回填固定 `media=True`（图片 OCR），而 WeFlow 在 media=True 时把文章卡片 XML 渲染成占位符（如 `[视频号] 标题`）——poller 对 localType=文章卡片且 content 非 XML 的候选调 `client.fetch_message_raw()`（media=False 回查原始 XML）后再拆条解析。

#### briefdesk/logger.py

标准 logging 配置。`setup_logging()` 安装彩色 `_BriefFormatter`（格式 `_LOG_FORMAT` = `时间戳 LEVEL: 来源 message`，级别名补齐对齐；「来源」为定宽 `%(shortname)s` 列，见「日志行格式与来源列」小节），日志级别由 `config.log_level`（`LOG_LEVEL`，默认 INFO，DEBUG 开逐条细节）驱动，数值解析单源 `configured_level()`（额外认 uvicorn 的 TRACE=5）；uvicorn/FastAPI 日志经 `uvicorn.Config(log_config=None)` + uvicorn 系 logger 清 handler、`propagate=True` 统一走根 handler，访问日志在 `formatMessage` 中还原 HTTP 状态短语（如 `200 OK`）并着色；**访问日志（uvicorn.access）仅 DEBUG 输出**，判据单源 `access_log_enabled()`，见「访问日志的级别门」小节；降低 httpx/httpcore/openai/aiosqlite/PIL（Pillow 解码字节流噪音，压到 WARNING）的日志噪音；`fmt_dur()` 统一耗时格式。

#### briefdesk/plugins/ocr/plugin.py

`OcrPlugin`（显式实现 StagePlugin，slot=enrich）：setup 延迟导入引擎——rapidocr/onnxruntime（可选依赖）缺失时抛 `PluginDisabledError` 自禁用（非致命，与 qqflow 缺配置自禁用同语义），图片消息仍以原文入库；run 下载图片字节（`batch.client.download_media`）→ 引擎识别 → 脱敏后以 `[OCR]` 替换 content；单条失败（MediaError/引擎异常）只跳过该条、不拖垮整批。**vision 路由**：`AI_VISION_ENABLED` 开启时，下载成功后（OCR 之前、独立于其结果——OCR 失败或无文字时图片仍可送模型）把 `imaging.downscale_image` 归一化的 JPEG 字节按 `(source, msg_id)` 暂存进 `batch.vision_images`（`asyncio.to_thread` 执行，归一化失败逐图跳过）；vision 关闭时零额外开销。

#### briefdesk/plugins/merge/plugin.py

`MergePlugin`（显式实现 StagePlugin，slot=post_insert，依赖 dedup）：run（锁内）把 `batch.inserted` 新卡与同会话近期未核实卡经 AI 判官合并（折入最早头卡、多时间点集合化、保留片段 raw 行、已设提醒卡不参与）；**余弦预筛门**：`MERGE_PREFILTER_THRESHOLD` ≥ 0 且候选对两侧向量齐备时，余弦低于阈值的候选直接判不合并不经 AI（判官减负；被拦候选记遥测 `merge.prefilter_skip`，按消息源分维度；默认 -1 关闭——门限须由余弦-真值记录的 ROC 标定产生，benchmark merge 指标不降是开启前提；未启用嵌入/向量缺失时整门跳过，照常判官）；判官返回后旁路记录余弦-真值（`_candidate_cosine` 单点计算，预筛门与标定记录共用；仅记录预筛放行的候选——被门挡下的候选没有判定真值）；去重缓存同步走 `ctx.dedup` 服务端口；生成通道激活时 run 只登记 `PendingTitleRewrite`，after_run 锁外取标题 → 持 `storage_lock` 单语句改 title → 按最终 title+quote 补嵌 → `add_to_cache` 全字段覆盖（见「合并重拟标题的锁外补写」）；未激活时 run 内即时重拟，after_run 只做原有的存活卡补嵌（`is_embedding_enabled` 门控，嵌入禁用时静默跳过）。

同批再次遍历已更新的存活卡时，候选查询和判官记录使用同一份数据库快照中的会话与消息时间。按 `(source, source_msg_id)` 复用已有卡片时，批次行可能仍带旧会话。回归见 `tests/test_pipeline.py` 的 `test_updated_survivor_uses_db_session_and_judge_evidence`。

合并继承 `article_url`（存活卡优先、缺失则继承被吸收卡——文章拆条同话题多卡合并后原文链接不从卡片上消失）；合并纯函数（`_merge_quote`/`_merge_key_info`/`_merge_time_points` 等）在 `plugins/merge/engine.py`。

## 插件框架

插件框架用 entry point 发现、依赖拓扑排序与分阶段生命周期装配，核心只依赖协议不依赖实现。

> 第三方插件从零上手请阅读 [plugin-dev.md](plugin-dev.md)（最小示例、槽位契约、生命周期与失败补偿、配置与密钥、测试建议）；本节面向理解既有装配与契约细节。

**依赖方向单向**：核心与 `briefdesk/plugin/*` 永不静态 import `briefdesk.plugins.*`，由 `tests/test_no_core_imports_plugins.py` 的 AST 守卫强制执行；插件实现层可自由依赖核心与 `briefdesk/plugin/*`。

### 发现与分层

- **发现**：打包插件经 `[project.entry-points."briefdesk.plugins"]` 声明；开发期插件放 `PLUGIN_PATH` 目录（每个 `*.py` 暴露 `plugin` 实例即被加载，免打包）。
- **核心/可选分层**：插件声明 `core`（协议必填属性）。核心插件（ai_provider/classify/dedup/merge/rag/calendar/reminders）**恒装配**、不受 `PLUGINS` 控制、设置页无启停开关；可选插件（weflow/weflow-legacy/qqflow/ocr/benchmark）默认禁用，经 `PLUGINS` 显式列名或设置页「插件」面板逐个开关启用（写暂存、重启生效，操作时校验依赖与互斥）。
- **互斥**：插件声明 `conflicts`（协议必填属性，对称声明即可，manager 归一化为无序对）。互斥对同时入选（手工改 .env 才可能）时按 `PLUGINS` 列表位置先列者保留，后者降级 disabled + 原因供 `/api/plugins` 展示；核心插件恒胜（不得声明 conflicts，`_accept` 拒绝）。设置 API 写入 PLUGINS 前经 `PluginManager.validate_selection` 复检（unknown/missing_dep/conflict/cycle），不合法返回 409。
- **过滤**：`PLUGINS` 显式列表（无通配语义），只过滤可选插件——不列出即禁用（标 disabled + 原因供 `/api/plugins` 展示），未知名打 WARNING。weflow 与 weflow-legacy 互斥：同一上游的新旧采集器，同开会重复采集。
- **排序**：依赖拓扑排序（未知依赖/依赖环降级 disabled）。

### 生命周期与失败隔离

- **生命周期**：`setup_all`（HTTP 启动前、DB 就绪后）→ `activate_all`（服务器就绪后）→ `teardown_all`（逆序幂等）。消息源预热（去重缓存等）与监听启动等顺序约束由该阶段划分承载。
- **失败隔离**：单插件失败只降级 disabled/failed 并记日志；setup/activate 异常路径先 best-effort teardown 回收半装配副作用再标 failed（teardown 异常吞成 DEBUG 不掩盖原始错误；`PluginDisabledError` 自禁用不走此路径）。
- **`PLUGINS_REQUIRED` 校验**贯穿**发现 → 装配 → 激活**：名单内插件未发现、未列入 `PLUGINS`、互斥落选、未知依赖/依赖环、setup/activate 失败、**依赖插件 activate 失败**，任一情形都抛 `PluginError` 致命中止；可选插件的依赖 activate 失败时依赖方一并标 failed（`_verify_required` 在 `setup_all`/`activate_all` 末尾各核对一次）。
- **setup 失败补偿契约（规范性）**：资源获取先于注册；任何注册行为（`ctx.ai`/`ctx.dedup`/`register_stage`/`subscribe_event`/`set_ai` 等）必须可被插件自身 teardown 幂等回收——setup 内所有可失败步骤完成后再做端口注册，失败窗口即不残留半装配端口（内置 ai_provider/dedup 已按此实现：注册后无可失败步骤，teardown 清 `ai_ports`/`ctx.ai`/`ctx.dedup`）；第三方插件同受此约束。

### 能力协议与服务端口

- **能力协议**：
  - `SourcePlugin`：消息源，经 `ctx.register_source` 注册 `SourceRuntime`；零源降级启动。
  - `StagePlugin`：管道槽位 enrich → classify → dedup → post_insert，注册表 `briefdesk/stages.py`，骨架 `briefdesk/pipeline.py` 只做编排。
  - `DedupService`：`ctx.dedup` 服务端口，供 merge 阶段同步缓存与 recat 失效钩子（`invalidate_negcache`）。
  - `AIProvider`：`briefdesk/ai_ports.py` 端口（供应商实现位于 `briefdesk/plugins/ai_provider/`）；classify/dedup/merge 声明依赖 ai_provider，被禁用时随依赖降级，pipeline 骨架对「阶段缺失」整批保留不标记防消息丢失。`chat` 带 keyword-only 的 `role/model/api_base/api_key`（默认空 = 主通道）：classify 三处用空 role，dedup 判票与 merge 判官传 `judge`，merge 标题生成传 `gen`；五处正式签名（`ai_ports.chat`、`AIProvider` 协议、ai_provider 委托层、engine 模块 `chat`、engine 的 `Provider.chat`）必须一并对齐，第三方旧实现属显式破坏（迁移见 [plugin-dev.md](plugin-dev.md#ai-供应端口与角色通道)）。
  - `WebPlugin`：router + asset_dir（示范插件 `briefdesk/plugins/{calendar,reminders,rag}/`）；核心提供 `GET /api/plugins` 元数据与 `GET /plugin-assets/<name>/` 静态资源，`include_plugin_router` 展开 APIRoute 插到 SPA mount 之前——新版 Starlette 的惰性 `_IncludedRouter` 会被 SPA 兜底截胡。
  - 可选 `SettingsSchemaPlugin`：实现 `settings_schema()` 即可按插件当前配置动态暴露设置字段；`PluginManager` 在插件 setup 成功后经可选的 `settings_instance()` 钩子保存运行实例并下发 `settings_schema(instance, running=...)`，`running=False` 表示没有运行值——旧插件不实现这两个钩子也能工作，只是字段不带运行快照。
- **双能力插件**：同一插件类可显式继承多个能力协议并同时注册（先例：rag = StagePlugin[post_insert] + WebPlugin，setup 内既 register_stage 又 register_router/register_plugin_assets）。
- **PluginContext 服务端口**：config、事件总线（`event_bus`，核心删除卡片发布 `EVENT_ITEMS_DELETED`（`purge_expired_ignored` 发布同载荷的 `EVENT_ITEMS_PURGED`），去重插件订阅清内存缓存）、`register_source`、`register_stage`、`dedup`、`ai`、`register_router`/`register_plugin_assets`（默认 noop，未注入时静默丢弃）。
- **插件前端随插件包分发**：约定 `ui/ui.js` 以 IIFE 暴露 `window.briefdeskPlugins.<name>.init(api)`，DOM/样式/交互全在插件包内；核心只留通用加载器与两类扩展钩子（详见「前端」节）。
- **图标不随插件分发**：插件前端复用核心 `/icons/` 路径或在 `ui.js` 内联 Lucide SVG（约定与守卫见「前端」节「插件图标通道」）。

### 三源行为契约

- **同构分层**：weflow / weflow-legacy / qqflow 同构六文件分层（config/client/sse/poller/normalize/runtime），已统一——必填配置缺失/空值即装配期 `PluginDisabledError` 自禁用（零源降级启动兜底）。
- **空发送者**：消息保留，归一化回退 `sender_name="未知"`。
- **会话级失败**：拉取失败记入 `PollResult.failed_sessions`/`session_errors`，不中止整轮。翻页守卫触顶同样记入：水位不推进，保留尾部消息的可恢复性；但该状态**不会自愈**——翻页只能从最新向旧推进、窗口只增不减，下轮必再触顶，需调大翻页上限或停用再启用会话缩小回填窗口；`lastWarning` 附带首个会话的原因文案。大库最大会话可达数万条，上限 40 万。
- **翻页与脏会话**：翻页 age 早停（`hit_old`）；脏会话 404 → 空信封（`not_found_ok=True`）；SSE `(event, rawid)` FIFO 去重；SSE 帧解析共用 `iter_sse_data_events`。
- **legacy REST/SSE 过滤口径统一**：`pre_filter_rest` 的附件占位符过滤（`_ATTACHMENT_RE`）与图片 `mediaType == "image"` 校验与 SSE 路径同口径——同一消息不因到达路径（实时 SSE/回填 REST）不同而入库结果不同。
- **URL 拼接契约**：`*_API_BASE`（base_url）必须是**服务根地址或反代子路径前缀**，不得携带查询串、不得填完整端点路径；三源 SSE/媒体经共享助手 `sources_base.build_endpoint_url` 按 base 的路径前缀拼接（保留 base 自带查询串），与 REST 的相对路径合并三路一致——反代子路径部署下不再 404。
- **刻意保留的上游契约差异**：SSE 心跳/读超时（weflow/qqflow 上游 25s ping→60s；legacy 上游无心跳→300s）、自消息检测（weflow/legacy 信任上游不推自消息；qqflow 每消息 REST 回查）、`retry_on_empty`（仅 legacy 上游存在「刚入库查不到」竞态）、`WEFLOW_DB_KEYS` 存储层自动分片（Windows 凭据管理器单条上限，配置语义恒为一份完整 JSON）。

### vendor SDK 与就绪门控

- **共享就绪门控**：weflow/qqflow 两客户端的「身份状态机」（健康检查驱动的记忆化、绑定账号身份闸门、良性/被拒态注册分诊）收敛为 `briefdesk/plugins/_sdk_base.ReadinessGate`。
  - HTTP 细节以**属性名**注入（调用时解析，测试的实例级打桩对门控可见）；每次 SSE 实际建连交付消息前强制重检（周期轮询默认关闭，身份闸门不可移交 poller）；绑定账号不符抛 Mismatch 并置 offline，禁止继续读流。
  - force 重检在第一次 await 前就失效成功标志：任何一条 force 失败路径（被拒 / 网络错 / Mismatch / 取消）都不留过期记忆，否则「force 意为重新验证」恰好反转。
  - 注册前的平台化 INFO（含 wxid/qq、db_path、keys 数）经 `register_desc_attr` 回调由 owner 供词——门控跨平台拿不到这些身份上下文，丢了这行日志排查面即回退；结果日志按「有无 status」两种文案（qqflow 面的回调不带 status，恒打会多一个 None）。
- **vendor 纯镜像**：`vendor/weflow_sdk` 与 `vendor/qqflow_sdk` 是两个上游 SDK 的 git subtree 纯镜像（`--squash`，供应分支 `sdk-dist`），随包分发且**运行期已被两插件消费**——REST / 分页 / 媒体 / 错误分类都经 vendor Client（各插件 `self._api()`）；`scripts/wheel_smoke.py` 的 `assert_vendor_importable` 验证随包可达性与公共形状（运行期消费者是两插件，不是冒烟脚本）。
- **SSE 例外**：插件自持 `httpx.AsyncClient`——SDK 的 `watch` 没有「每次建连成功」的接缝，而身份闸门要求每次建连强制重检。分帧两处与 SDK 的刻意口径差异（多 `data:` 行的拼接、上限是否约束单个完整帧）见 `sources_base.iter_sse_data_events` 文档串与两仓 SDK 的 `watch` 文档串，两边各自成立、只记录不统一。
- **vendor 内禁改**：补丁一律上游先行再经 `scripts/sync_vendor.ps1` 同步；本地修改的失败模式是下次同步产生冲突、需人工解决（不是自动丢弃）。

## 数据库

SQLite 单文件、双连接 + WAL，按 `(source, id)` 做多源命名空间，schema 启动时严格校验、不做自动迁移。

SQLite file: `<user data dir>/data/briefdesk.sqlite` (configurable via `DB_PATH`; relative paths resolve against the process cwd). Key tables:

- **`items`**: Classified/deduped information cards with category, title, structured fields, source tracking (`source` + `UNIQUE(source, source_msg_id)`), verification status (`is_verified`: 0 unverified / 1 memo / -1 ignored), `image_urls` (JSON), `article_url`（文章卡片原文链接，前端渲染可点跳转）, `content_hash`。
  - `extra_times`（多时间点 JSON：每项 `{"type":"start"|"end", "time":"YYYY-MM-DD[ HH:MM]", "label":"任务名"}`）——单条消息含多个截止/开始时间时，主字段取最早、其余全部结构化存此列，供卡片徽章与日历逐点渲染。
- **`sessions`**: Discovered conversations, composite PK `(source, session_id)`, each with an `enabled` flag。
  - `is_group`/`is_official` 双维度区分群聊/私聊/公众号（公众号由 weflow 与 weflow-legacy 均产出：weflow 按原生格式 `sessionType==official` 判定，weflow-legacy 由 chatlab 格式的 channel 类型映射而来）。
  - `last_poll_ts` 为按会话增量轮询水位（NULL=待回填，启用会话时由 toggle 清空 → 下轮按 BACKFILL_HOURS 回填一次）。
- **`processed_messages`**: Tracks processed message IDs to avoid re-processing; composite PK `(source, msg_id)`。
- **`raw_messages`**: Original message content for context lookups (joined with `contacts` for display names); composite PK `(source, msg_id)`。
  - `article_url` 列存文章卡片链接供 `/api/context` 返回；与 processed_messages 的反连接（未处理消息按会话分组）驱动增量轮询的按会话重试钉窗。
- **`contacts`**: Display name mappings for sender identifiers; composite PK `(source, sender_id)`。
  - 仅在 `raw_messages.sender_name` 为空或等于 UID 时兜底参与显示（见 `get_context_messages` 的 COALESCE），qqflow 下因消息自带 `senderName` 而基本不触发。
- **`item_embeddings`**: Item embedding vectors (`item_id` PK, `model`, JSON-encoded `embedding`, `created_at`); model change overwrites rows per `item_id` (re-embed on next load)。
- **`categories`**: User-defined classification categories (`id` PK autoincrement, `name` UNIQUE, `prompt` (per-category AI hint), `color`, `enabled`)。
  - seeded with the 13 defaults when empty (5 enabled at factory, 8 disabled; the v0→1 migration tops old databases up to the same 13); managed via `/api/categories` endpoints and the settings modal.
  - Icons are not stored — the frontend derives them from the preset color palette. Legacy cards of deleted categories (no row left) are intentionally included in the all/memo/ignored counts and lists — the only entry point to recover or recategorize them; they are excluded from the per-category breakdown only (`get_category_counts`), so "全部" ≥ sum of categories is the expected contract.

> **插件自管表**（不在 EXPECTED_SCHEMA 内，`validate_schema` 取交集校验不受影响；建表随插件惰性执行）：calendar 无自有表；reminders 见其插件行；rag 五表位于独立索引库，不在核心文件内；（`rag_chunks`/`rag_chunk_embeddings`/`rag_fts`/`rag_meta`/`rag_skipped`）为 raw_messages 的派生检索索引。

独立索引的 `rag_chunks` 保留追加列演进：`ensure_rag_schema(index, sender_ids)` 先查列形状，缺列才追加 `sender_id TEXT NOT NULL DEFAULT ''`，再用核心侧提供的身份映射只回填空值。迁移和回填同属外层索引单元，实际回填写入后失败或取消时，列和身份一起回滚且可重跑；不在索引 SQL 中查询 `raw_messages`。读取仍用 `chunk_from_row` 字段投影，未知列丢弃、缺列取默认。回归：`test_sender_id_backfill_failure_rolls_back_whole_migration`、`test_backfill_gc_and_sender_fill_use_supplied_core_facts`、`test_rollback_reader_ignores_unknown_columns`。

## 前端

前端是无构建步骤的原生 JS SPA，`app.js` 以同源 classic script 与插件共享全局作用域，插件前端随插件包分发。

Vanilla JS SPA in `briefdesk/ui/` (`index.html`, `app.js`, `style.css`, `icons/`), shipped inside the package (`[tool.setuptools.package-data]`; `server/static.py` 以包内相对路径挂载). No build step, no framework.

### `app.js` 的形态约束

- 插件前端以**同源 classic `<script>` 注入、与 `app.js` 共享全局作用域**；`tests/ui_*_test.mjs` 也以 `vm.runInContext` 整文件加载后按裸名取符号。
- 故 `app.js` **不可 ESM 化、不可 IIFE 包裹、不可拆分为多文件**。
- 供插件复用的助手（`esc`/`escAttr`/`showToast`/`reqJson` 系列/`makeItemQuery`/`catColor`/`renderItemRow` 等）必须写成 `function` 声明——顶层 `function` 会挂到 `window`，`const` 箭头不会，收敛内部实现时不可顺手改成后者。

### `setupEvents` 搬运无自动化守卫，顺序即正确性

**结论**：这批 handler 调用顺序＝注册顺序，搬错不报错，只在用户点击控件时现形。

- **历史与现状**：接线原本是一个 926 行函数体，改后 `setupEvents` 只做派发，拆成 27 个 `bindXxxEvents`。
- **三条纪律**（写在 `app.js` 该处注释里）：
  - 各 `bindXxxEvents` 必须是**顶层 `function` 声明**——嵌套定义等于没拆，顶层 `const` 箭头与文件内既有 200+ 个顶层 `function` 不同口径。
  - `setupEvents` 里的调用顺序 = 注册顺序 = 同 target 同事件类型的触发顺序；`document` 上有多个 `click`/`keydown`（状态面板、引用折叠、「⋯」菜单、Esc、搜索历史 `mousedown`）彼此顺序敏感，新增区块只往后追加、不要插队。
  - 区块局部的 `$元素` 常量留在各自函数内（当前 19 个）——跨区块引用就该报 `ReferenceError`，这是拆分换来的唯一结构性保证。
- **守卫缺失**：`tests/ui_harness.mjs` 的 `addEventListener` 是空函数、`querySelectorAll()` 返回 `[]`、`closest()` 返回 `null`，各 `ui_*_test.mjs` 只取纯函数，且**无任何测试调用 `setupEvents`**，pytest 也不启浏览器——搬错一个 handler 不会有任何 gate 报警。
- **搬运方法**：按 `setupEvents` 调用顺序拼接各函数体、与改动前逐字节比对，另查「深度 1 声明不被区间外引用」兜住作用域。

Key behaviors:

- **关键词清单单源 `createKeywordList`**：「关键词订阅」与「降噪黑名单」本是同一套东西（localStorage 存 `[{id, keywords, enabled}]`、同款 `.subs-row` 渲染、添加/启停/删除三组事件、命中判定都是「启用组按空格分词、OR 命中即真、大小写无关」），此前各写一份共 8 函数 6 处理器。
  - 现两侧均由该工厂产出实例（`subsList` / `blockList`），条目状态收敛进实例（`items` 为工厂内 `const` 数组，删除走 `splice` 原地改，故外部持有的引用不会失效——`updateSubsBadge` 正是直接读它）。
  - 差异全部收进选项：`key`（localStorage 键）、`ids`（DOM id 前缀，`index.html` 里 `subs-*` / `block-*` 两套 id 严格平行）、`idPrefix`、`fields`、`emptyHtml`、`addedToast`。
  - **唯一的语义差异是 `fields`**：黑名单额外读 `sender_name`（按发送人降噪是其主要用法），订阅不读（按发送人订阅无意义）——这一条极易在改一侧时被抹平或反向抹平，故 `tests/ui_keyword_list_test.mjs` 既测工厂机制，也**经真实 localStorage 键 + `loadSubscriptions()`/`loadBlocklist()` 灌入后从 `isSubscribed`/`isBlocked` 观察生产实例**（只测自建实例的话，改错生产侧的 `fields` 或键名测试全绿）。
  - 两份清单纯前端、只存浏览器 localStorage，不上行后端、不入库、不进任何 AI 请求。
- **localStorage 单源 `lsGet`/`lsSet`/`lsGetJson`/`lsSetJson`**：隐私模式、配额耗尽、站点存储被策略禁用时 `getItem`/`setItem` 都会抛异常（极端情况连 `localStorage` 本身的访问都抛）。
  - 此前 24 个调用点只有一半包了 `try`，未包的一旦抛出会中断整个事件处理函数，把「持久化失败」升级成「功能不响应」——主题芯片不再调 `applyTheme()`、折叠开关不重渲染、隐藏已截止开关连按钮态都不更新。
  - 现读写一律经这四个助手：异常在助手内吞掉，读退回 `fallback`（空串是有效值、不退回）、写返回 `false`，调用点只需处理「取不到值」一种情况，**功能路径与持久化解耦**。
  - `lsGetJson` 把解析失败也归入 fallback（坏数据不让功能崩），但合法的非对象存值（标量/`null`）原样返回，取字段的调用点需自行兜（如 `loadSettings` 的 `|| {}`）。守卫见 `tests/ui_localstorage_test.mjs`（注入「必抛的 localStorage」）。
  - **插件前端亦须复用**（calendar/reminders 已改），`tests/test_web_plugins.py::PluginFrontendCoreHelperTest` 双向对账：插件里零裸 `localStorage.`，且插件调用到的核心助手在 `app.js` 必须有顶层 `function`/`let` 声明——这层跨文件耦合没有模块系统兜底，改名或改成 `const` 箭头只会在用户点到控件时才炸。
- **HTTP 单源 `reqJson`**：所有 JSON 接口调用只走 `reqJson` 及其薄封装 `getJson`/`postJson`/`putJson`/`deleteJson`（另有 `postVerify(id, value)` 收敛卡片标记的 4 处调用点）。
  - 错误形状唯一——非 2xx 抛 `HTTP <code>`；「失败静默降级」由调用点显式写 `.catch(() => null)`，不藏进各自的 `res.ok` 分支。
  - 保留裸 `fetch` 的场景各自在注释注明原因：插件资源/favicon 非 JSON、`/api/restore` 是 multipart、`/api/sync` 要按 409 分流状态码、CSV 导出要读响应头取文件名。
  - **前端测试的 fetch 桩必须带 `ok`/`status`**——缺 `ok` 会被判成失败请求，把契约缺口伪装成业务 bug（`tests/ui_harness.mjs` 是共用的 DOM/BOM 桩）。**`fetchData` 的 `catch` 同样受 `fetchSeq` 守卫**：过期请求的失败不覆盖最新连接状态（此前只有成功路径与 finally 有守卫，快速切换查询时旧请求晚失败会把状态胶囊改成「连接失败」并覆盖已渲染的新数据提示）。

- **主视图**：Category sidebar with counts + 备忘录 (memo) / 已忽略 (ignored) views (from `/api/items`)；Item cards with three-state verification: 加入备忘录 (1) / 忽略 (-1) / 未处理 (0)；Expandable quote section (fetches context via `/api/context`)。
- **顶栏与会话筛选**：Top bar 有同步按钮（`/api/sync`，`briefdesk/ui/index.html` 的 `#sync-btn`）；设置弹窗管会话启用/停用并支持全选。
  - 群聊列表支持类型筛选（全部/群聊/私聊/公众号，多选）与消息源筛选（多选，芯片按 `/api/status` 的 `sources` 实际启用源动态渲染，单源部署整行隐藏），两者与名称搜索、按时间过滤叠加生效（仅显示层，不影响保存 diff）；行标签「群/私/公」按 is_group/is_official 渲染。
  - **会话筛选单源 `createSessionFilter`**：设置「群聊筛选」与首次使用向导 step2 是同一套筛选（`sessionRowMatches` 的四维 AND：类型多选 + 源多选 + 名称搜索 + `last_active` 时间窗口，各维空集/空值 = 不筛选），两侧均由该工厂产出实例（`sessionFilter` / `onboardFilter`），状态收敛进实例、模块级只留两侧真共享的 `enabledSources`/`sessionDefaultBackfill`。
  - 差异仅三个显式选项：`storageKey`（时间档位是否持久化——设置持久化、向导每次进入 `reset()` 回「全部」）、`emptyHint`（无匹配时是否显示提示行——仅向导有）、`pruneSources`（源芯片重渲染时是否清理失效选中项——仅设置侧）。行为守卫见 `tests/ui_session_filter_test.mjs`。
- **「启动配置」分组**：`GET /api/settings/env` 渲染白名单表单（select/number/boolean/多选/文本；`PLUGINS` 项带 hidden 标记、由「插件」面板编辑），显示「已暂存 · 重启生效」与「环境变量优先」徽标与暂存文件路径。
  - 「恢复默认」PUT null 后由写响应携带的该键最新 staged/source 做**行级贴片**（不整面重载，保住其它行未暂存编辑与「插件」面板开关草稿）；`DB_PATH`/`SERVER_PORT` 有警示确认。
  - 「密钥」区显示两枚独立状态——`configured`（按当前解析链 keyring > 环境变量 > 项目 .env > 暂存是否有有效值，**每请求活判定**）与 `keyringConfigured`（仅钥匙串条目真值，决定输入框隐藏与「替换/清除」入口）；未配置项输入后 POST 写入 keyring、可清除（明文不回传、提交后按响应就地重绘该行）。
- **统一保存与脏检查**：底部全局「保存」一次点击提交全部未保存草稿（env/PLUGINS 暂存 PUT + 类别/会话 ops + 刷新间隔 localStorage；同步进行中 ops 延迟为 `pendingChanges`）。
  - 收尾按提交内容分流（仅暂存保持弹窗打开，其余关闭；皆无更改静默关闭）；按钮计数、关闭确认（`_hasPendingChanges`）与实际提交共用同一 diff 函数（`_diffCategoryOps`/`_collectEnvChanges`/`_pluginChanges`，`_pendingChangeCount` 聚合）——改了又改回、行内动作后的残留不再误问「是否放弃」。
  - 类别新增/行内编辑表单打开中仍视为有未保存修改（保守项）。已无「非草稿控件排除清单」机制。
- **插件面板逐插件启停**：设置弹窗「插件」分组由 `GET /api/settings/env` 的 `plugins` 数组渲染（声明元数据 core/dependencies/conflicts + 期望启用态 + `/api/plugins` 的当前进程装配状态）。
  - 核心插件恒启用无开关（「核心 · 始终启用」徽章）、可选插件 `env-switch` 开关改本地草稿集——启用被拒（互斥/缺依赖）、禁用被拒（被启用中可选插件或核心插件依赖）时 toast 点名原因，通过后仅更新本插件草稿。
  - 「保存」把草稿 diff 成单个 `PLUGINS` JSON 并入 PUT（服务端复检 409 时逐条 toast issues），重启生效。
- **插件前端随插件包分发**：核心前端只留通用加载器 `loadPluginFrontends`——读取 `/api/plugins` 取 loaded 名单 → 隐藏所有 `[data-plugin-entry="<name>"]` 声明入口（该约定**当前零实例**：核心页面与内置插件都自行注入 DOM，选择器恒空转，仅为「插件往核心页面放静态入口」预留）→ **仅对声明了前端资源的插件**（`has_frontend`，`asset_dir()` 非 None）注入 `/plugin-assets/<name>/ui.css` 与 `/plugin-assets/<name>/ui.js`（无前端资源的插件不请求，避免 404 触发浏览器严格 MIME 检查告警）→ 调用 `window.briefdeskPlugins.<name>.init({isLoaded})`（异常仅 console.warn）。
  - **插件的完整前端（DOM/样式/交互/入口）随插件包分发**：calendar 的按钮、视图容器、两个浮层全部由其 `calendar/ui/` 下的 `ui.js` 自建，核心 `briefdesk/ui/` 不写死任何插件功能入口（由 `tests/test_web_plugins.py` 的 `TestCoreFrontendBoundary` 覆盖）。
  - 核心提供两类插件扩展钩子——**视图钩子** `registerPluginView`（hash 路由 / fetchData 委派 / Esc 消费 / 侧边栏数据就绪通知，calendar 视图 `#calendar` 据此接入）与**行内扩展** `registerItemRowExtension`（renderItemRow/renderCard 动作区按钮与行末菜单渲染、handleRowAction 委派、文档点击关闭菜单、verifyItem 成功后 onVerify 通知——`reminders/ui/` 的提醒按钮/菜单/自动提醒据此接入），另设 `data-plugin-slot` 设置面板注入点（reminders 注入「自动提醒」控件）。
- **文章卡与多时间点**：Article cards 在卡片与浮层的「原文引用」内容末尾、上下文引用的文本行尾渲染可点原文链接（`article_url`，http/https 校验后新窗口打开）。
  - 多时间点卡片：`parseExtraTimes` 解析 `extra_times`，`timeBadgeHtml` 在主徽章后逐点渲染补充徽章（「截止 8月15日·部门宣传视频」）；卡片头部 `flex-wrap` 换行防多徽章被裁剪。
  - **部分截止状态**：主截止已过但仍有未过期时间点（`allTimePoints`/`nextUpcomingTime` 判定）→ `timeBadgeInfo` 返回「部分截止」（`partial` 类，琥珀色、`expired=false`，不置灰、不被「隐藏已截止」过滤），提醒菜单默认值与自动提醒基准也改用下一个未过期时间点。
  - 日历 `calDaySet` 把主时间与 extra_times 的每个日期都计入格子与当日浮层（同卡多日出现），`dayTimeEntry`/`timeExpired` 让每个格子按**该日对应的时间点**渲染时间标签与过期样式（而非整卡主字段）。
- **上下文装载单源 `expandQuoteContext(scope, srcEl = scope)`**：主列表卡片点击、视图切换后的展开态恢复（`applyExpandedState`）、组浮层行恢复（`renderOverlayList`）、浮层/时间线行展开（`toggleRowDetail`）四处共用。
  - `scope` 是含 `.card-quote-context` 的容器，`srcEl` 提供 `data-source`/`session-id`/`msgtime`/`msgid`——浮层行两者不同（ctxDiv 在 `.ov-detail` 里、dataset 在 `.ov-row` 上）故需传两参。
  - 以「ctxDiv 仍带 `hidden`」为首次展开判据（幂等，重复展开不重复请求）；缺 `session_id` 的旧数据显示提示而不发请求。行为守卫见 `tests/ui_context_cache_test.mjs`；**`tests/ui_harness.mjs` 的 `classList` 桩必须真实记账**——恒返回 `false` 的 `contains` 会让这类幂等分支永远走「首次」路径，把缺陷测成通过。
- **行内动作单源 `handleRowAction(e, ctx)`**：主列表卡片、组浮层行、主体时间线行、calendar 详情四处共用一套按钮分派（`⋯` 菜单 / 复制 / 改分类 / 备忘 / 忽略），插件行内按钮经 `consumeItemRowExtension` 优先委派。
  - `ctx` 契约：`{ rowOf(btn), closeRowMenusOnMore, copyItemOf(row), recatOption(id, cat), verify(id, btn, row) }`——`closeRowMenusOnMore` 仅列表卡为 `true`（开 `⋯` 时一并收起插件行内菜单），其余三处只收起同类菜单。
  - **修改分类只有一条路径**：`renderMoreMenu` 产出的 `.more-recat`；早期并存的独立分类浮层（`renderRecatMenu` / `.btn-recat` / `.recat-option` / `.card-recat-menu`）自迁入 `⋯` 后再无产出点，已整体移除（连同 `.tl-date`、`.more-sep` 两个无引用样式），历史版本在 git 中可回溯。
  - **行容器须是定位上下文**：`renderItemRowMenus()` 把插件菜单注入为 `.ov-row` / `.item-card` 的直接子元素，菜单的 `position:absolute` 随插件包分发，故核心两个行容器都必须保留 `position: relative`——少了不报错，菜单静默锚到更外层祖先。这条与「插件菜单确实用绝对定位」成对由 `tests/test_web_plugins.py` 的 `PluginFrontendCoreHelperTest` 守卫。
  - 插件侧同理不必自行关闭核心 `⋯` 菜单：点击落在插件按钮上时既不命中 `.btn-more` 也不命中 `.card-more-menu`，核心的 document click 处理会把它关掉。
  - **类别标签跳转单源 `gotoCategory(cat)`**：同样四处（主列表卡片、组浮层行、主体时间线行、calendar 详情）的可点类别标签落到同一套动作——清搜索 → 切分类 → 回「未处理」→ `updateActiveNav()`/`syncHash()`/`fetchData()`；各处的「先关掉自己」（`closeGroupOverlay` / `closeSubjectTimeline` / `closeCalDetail` + `exitCalendarMode`）留在调用点。
  - **插件不得直写核心视图状态**：calendar 原先自己改 `currentCategory` / `currentVerified` 再手动补那三步，共享全局作用域让这种赋值语法上完全合法、核心多一步就漏；现由 `PluginFrontendCoreHelperTest` 守卫插件前端不出现对 `currentCategory`/`currentVerified`/`currentSearch`/`preSearchCategory`/`currentItems` 的赋值（比较不算）。
- **搜索态单源 `updateSearchingClass`**：`body.searching`（`body.searching #category-nav` 的禁用与「搜索中 · 分类导航已停用」说明）必须与 `currentSearch` 同真假，由 `applySearch`/`clearSearch`/`applyHashView` 三个会改 `currentSearch` 的函数统一经 `updateSearchingClass()` 同步。
  - 任何一处漏摘牌都会复现「搜索框已清空、分类导航仍停用且不可点」的整段侧栏卡死（曾只 `applySearch` 切换，备忘录/已忽略/hash 恢复路径踩坑）。行为守卫见 `tests/ui_search_state_test.mjs`。
- **分页与过滤**：主列表固定每页 100 张卡片；类别/状态/搜索/来源群/时间范围/“隐藏已截止”均由 `/api/items` 统一过滤，头部“共 n 条/组”使用完整查询总数，“加载更多”沿服务端 `nextOffset` 追加下一页并复用当前 `filterNow`。
  - 定时刷新与 SSE 刷新会从第一页重拉当前已加载页数，保留用户的分页深度；卡片状态操作后也按该深度刷新，使卡片与条/组数收敛；侧边栏计数不随主列表局部筛选变化。
- **列表显示三态（按主体/按群聊/逐条）**：`#collapse-toggle` 分段控三态 `listMode`（`"merged"|"group"|"flat"`，localStorage `briefdesk.listMode`；旧两态键 `briefdesk.collapseGroups` 迁移读取、不回写不删除，非法值回退 `merged` 即历史默认折叠）。
  - `merged` 分组键 = `subject\x01category`（`groupVisibleItems`，组数口径=服务端 `groupCount`）；`group`（按群聊折叠）分组键 = `source_group` 按逗号拆分的**群显示名**（`chatGroupsOfSourceGroup`/`groupVisibleItemsByChat`）——去重合并的多群卡（`"群A, 群B"`）按「每个来源群各出现一次」展开进组，但折叠态各组仍只渲染代表卡（`.group-collapsed.by-chat`，组头带 `data-chat`），全部成员经组浮层查看。
  - `openChatOverlay(群名)` 复用 `#group-overlay` 与 `renderOverlayList`（`overlayKey`=群名，**按群模式下 `groupMap` 即以群名为键**——批量整组选择/新卡组高亮/浮层刷新 `syncOverlayWithData` 与按主体模式共用同一数据源；群名不是主体 → 浮层标题不带 `subject-link`、不设 `dataset.subject`，标题点击进主体时间线的分支自然跳过）。
  - **按群模式强制全量渲染**（多群卡多份渲染 + 群键组块令主体组增量 diff 失效，`renderItems` 重定向到 `renderByChat`）：`fullRenderItems` 内 `confirmNewItems` 会清空新卡集合 → `renderByChat` 在渲染后按渲染前 diff 重建新卡提示链路（`markNewCards`/浮条/后台标签页计数与通知）。
  - 头部计数 group 模式显示「共 N 群」，N 为渲染时前端统计的来源群数（`viewCounts.chatGroups`，**无服务端口径**，与 merged 的 `groupCount` 服务端全查询口径并列）。
  - 已知限制：跨源同名群会并组（组内显示名相同）；私聊卡的 `source_group` 是对方昵称，按会话名统一成组（实为"按会话折叠"）。同一卡多份渲染 → `data-id` 重复：`applyExpandedState` 以 `querySelectorAll` 对全部同 id 卡恢复展开态，批量勾选经 `selectedIds` + `syncBatchGroupStates` 全量同步（键盘导航会经过重复卡，接受）。行为守卫见 `tests/ui_group_by_chat_test.mjs`（vm 中顶层 let 不在 sandbox 上，listMode 迁移/三态经受控 localStorage 多实例 + 计数文本分流观察；`tests/ui_harness.mjs` 的 `loadAppJs` 支持可选注入 localStorage）。
- **实时更新**：Real-time updates via `EventSource("/api/stream")` SSE channel (plus poll-based auto-refresh, settings persisted to `localStorage`)。
- **图标库**：使用 [Lucide](https://lucide.dev)（ISC 许可）的 vendored 子集，位于 `briefdesk/ui/icons/`（英文 kebab-case 扁平命名，经 `/icons/<name>.svg` 引用；旧中文图标库 `ui/图标/` 已整体移除，历史版本在 git 中可回溯）。
  - 单一事实来源为 `briefdesk/ui/icon-manifest.txt`，`tests/test_icon_manifest.py` 双向守卫：代码引用 ⊆ 清单且文件存在、`briefdesk/ui/icons/` 文件集合 == 清单集合、旧路径 `/图标/` 不得回流。
  - **来源版本钉定**：`scripts/fetch_icons.py` 钉定 lucide-static 版本（`LUCIDE_STATIC_VERSION`，当前 v1.34.0，现有文件头注释核对一致）；`add` 从钉定版本逐个拉取并自动登记清单、`check` 校验清单全部图标在钉定版本可拉取且格式可接受、`show` 显示版本；升级须先 `check` 再改常量并更新 `briefdesk/ui/icons/README.md`「版本记录」。
  - **插件图标通道**：插件前端不携带图标目录——复用核心 `/icons/` 路径（引用守卫自动覆盖插件文件），或在插件 `ui.js` 内联 Lucide SVG（须 `currentColor` 跟随主题色、无 `on*` 事件属性、无 `<script>`，由 `test_plugin_inline_svg_follows_theme_and_stays_safe` 覆盖）；新增图标一律走核心「新增图标流程」。
  - **新增图标流程**：拷贝单个 Lucide SVG 到 `briefdesk/ui/icons/`（或 `python scripts/fetch_icons.py add <name>`）→ manifest 登记 → 代码引用（动态渲染的图标须加入 `app.js` 的 `preloadSvgIcons` 预取集合或 `_CAT_ICONS`/`_CAT_PALETTE`/`_STATUS_ICONS` 映射）→ 守卫测试通过。
  - 禁止引入第二图标库或整库拷贝；许可归属与流程见 `briefdesk/ui/icons/README.md`。图标由 JS fetch 后内联（`currentColor` 随 CSS color 着色），favicon 由 `layout-grid.svg` 加随机主题色动态生成。

## 配置

配置按 init > 系统钥匙环 > 环境变量 > 项目 `.env` > 用户暂存 > 默认值解析，密钥只进钥匙环、写入后重启生效。

All via `.env` file, with an additional UI-staged overlay layer (see 「配置解析链」下方). Required: `AI_API_KEY`; `WEFLOW_API_TOKEN`/`WEFLOW_WXID`/`WEFLOW_DB_KEYS` when the `weflow` plugin is enabled; `WEFLOW_LEGACY_API_TOKEN` when the `weflow-legacy` plugin is enabled; `QQFLOW_API_TOKEN`/`QQFLOW_QQ`/`QQFLOW_KEY` when the `qqflow` plugin is enabled (missing any required field of `weflow`/`qqflow` → that plugin self-disables via `PluginDisabledError`). Optional (with defaults):

> 密钥型字段（`AI_API_KEY`/`AI_JUDGE_API_KEY`/`AI_GEN_API_KEY`/`EMBED_API_KEY`/`WEFLOW_API_TOKEN`/`WEFLOW_IMG_AES_KEY`/`WEFLOW_IMG_XOR_KEY`/`WEFLOW_DB_KEYS`/`WEFLOW_LEGACY_API_TOKEN`/`QQFLOW_API_TOKEN`/`QQFLOW_KEY`/`RAG_API_KEY`）以 pydantic `SecretStr` 持有：`repr()`/`str()`/序列化输出一律为 `**********` 掩码，明文只能在「配置→客户端」边界经 `get_secret_value()` 取用；`tests/test_secrets_hygiene.py` 对全部密钥字段做了防泄露守卫。

> 默认值的事实来源是 `briefdesk/config.py` 与各插件包的 `config.py`；本节仅为速查，修改代码默认值时须同步本节。

### 插件装配

- **`PLUGINS`**：默认 `[]`。**JSON array** of enabled *optional* plugin names (explicit list, no wildcard)。
  - 核心插件（ai_provider/classify/dedup/merge/rag/calendar/reminders）恒装配、不受本项控制；可选插件（weflow/weflow-legacy/qqflow/ocr/benchmark）不列出即禁用。
  - 亦可在设置页「插件」面板逐个开关（暂存后重启生效，写入时校验依赖与互斥——weflow 与 weflow-legacy 互斥，先列者保留）。
- **`PLUGINS_REQUIRED`**：默认 `[]`。**JSON array** of plugins whose setup/activate failure is fatal (`PluginError` 中止启动)；仅对可选插件有意义（核心插件恒装配）。
- **`PLUGIN_PATH`**：默认 `` (disabled)。开发期插件目录：目录下每个 `*.py` 暴露 `plugin` 实例即被加载（免打包）。

### 消息源

- **`WEFLOW_API_BASE` / `WEFLOW_WXID` / `WEFLOW_DB_PATH` / `WEFLOW_SSE_RECONNECT_INITIAL_MS` / `WEFLOW_SSE_RECONNECT_MAX_MS` / `WEFLOW_SSE_READ_TIMEOUT_MS`**：默认 `http://127.0.0.1:5033` / `` / `` / `1000` / `60000` / `60000`。
  - weflow source-specific 非密钥项（read by `briefdesk/plugins/weflow/config.py`, only when the `weflow` plugin is enabled）。
  - `WXID` 必填（参与注册与库路径推导）；`DB_PATH` 可留空（上游按 wxid 推导 `xwechat_files/<wxid>`）。
  - SSE 读超时默认 60s = 上游 25s ping 的 ≈2.4 个周期，与 qqflow 同口径（曾误取 weflow-legacy 的 5 分钟，那个源上游无心跳）。
- **`WEFLOW_API_TOKEN` / `WEFLOW_IMG_AES_KEY` / `WEFLOW_IMG_XOR_KEY` / `WEFLOW_DB_KEYS`**：默认全为空。
  - weflow 密钥项，**只走系统钥匙串（keyring），不落 .env 明文**。`WEFLOW_DB_KEYS` 配置语义恒为**一份完整 JSON**（`{库相对路径: 64位hex enc_key}`，微信 4.x 每库独立密钥）。
  - 因 Windows 凭据管理器单条约 1280 字节上限，存储层（`secrets_store.split_db_keys`/`join_db_keys`）按 `DB_KEYS_SEGMENT_LIMIT=1100` **自动切成动态多段**（规范名 + `_2`/`_3`…），段对用户/CLI/UI 隐藏。
  - `db_keys_map` property 经 `KeyringSource` 读到合并后的完整 JSON 再解析（非法 JSON / 形状不符 → 空 dict + WARNING，由 plugin 决定自禁用）。`API_TOKEN` 与 `WEFLOW_DB_KEYS` 缺失 → 插件自禁用。
- **`WEFLOW_LEGACY_API_BASE` / `WEFLOW_LEGACY_API_TOKEN` / `WEFLOW_LEGACY_SSE_RECONNECT_INITIAL_MS` / `WEFLOW_LEGACY_SSE_RECONNECT_MAX_MS`**：默认 `http://127.0.0.1:5031` / `` / `1000` / `60000`。WeFlow source-specific (read by `briefdesk/plugins/weflow_legacy/config.py`, only when the `weflow-legacy` plugin is enabled)。
- **`QQFLOW_API_BASE` / `QQFLOW_API_TOKEN` / `QQFLOW_QQ` / `QQFLOW_KEY` / `QQFLOW_DB_PATH` / `QQFLOW_SSE_RECONNECT_INITIAL_MS` / `QQFLOW_SSE_RECONNECT_MAX_MS`**：默认 `http://127.0.0.1:5032` / `` / `` / `` / `` / `1000` / `60000`。
  - qqflow source-specific (read by `briefdesk/plugins/qqflow/config.py`, only when the `qqflow` plugin is enabled)。
  - `API_TOKEN`/`QQ`/`KEY` **required** — missing any → the plugin self-disables (`PluginDisabledError`)。`DB_PATH` optional (empty → upstream qqflow-server falls back to platform defaults, e.g. Windows `Documents\Tencent Files`)。
- **`WEFLOW_LEGACY_SSE_READ_TIMEOUT_MS`**：默认 `300000`。WeFlow SSE 读超时（毫秒）：上游无心跳，默认 5 分钟防半开连接下监听静默死亡；超时转化为 ReadTimeout 走监听器既有退避重连路径。
- **`QQFLOW_SSE_READ_TIMEOUT_MS`**：默认 `60000`。qqflow SSE 读超时（毫秒）：上游每 25s 发 KeepAlive，默认 ≈2.4 个周期（兼作半开连接自愈检测时限）；超时转化为 ReadTimeout 走监听器既有退避重连路径。

### AI 与视觉

- **`AI_API_BASE`**：默认 `https://api.deepseek.com`。OpenAI-compatible API base。
- **`AI_MODEL`**：默认 `deepseek-v4-flash`。Model name for classify/dedup。
- **`AI_MAX_CONCURRENCY`**：默认 `4`。Max concurrent AI API requests, `0` = unlimited; set `1` for local models with concurrency limit 1。
- **`AI_REASONING_EFFORT`**：默认 `auto`。推理强度意图（取值见 `config.REASONING_EFFORT_VALUES`，必须全小写）。
  - `auto` 不干预 / `off` 发送 `reasoning_effort="none"` 尽力关闭思考（端点明确拒收该参数时自动改为不发送并记忆）/ `omit` 永不发送 / `minimal`…`max` 固定强度；非法值启动期报错。
  - ⚠️ DeepSeek/思考系模型建议 `off`：思考输出计入 max_tokens 预算，会挤压时间提取/分类 JSON 造成 length 截断整批丢失。
- **`AI_JSON_MODE`**：默认 `auto`。JSON 严格输出开关（`response_format={"type": "json_object"}`）：`auto`（默认，启发式：ollama 端点或 deepseek-v4 系列模型）/ `on`（强制开启）/ `off`（强制关闭）。非默认 key 的 ollama 端点或其它支持 json_object 的模型经 `on` 强制开启。
- **`AI_VISION_ENABLED`**：默认 `false`。**视觉路由开关**：主模型（`AI_MODEL`）支持图片输入时开启——含图消息将 OCR 文本连同图片一并送入 classify（多模态 content parts）；关闭时维持纯文本 OCR 路径（现状）。
  - **需启用 ocr 插件**（图片字节由 enrich 下载归一化后随批暂存；缺失时纯占位符图片被入口过滤并常驻 `vision_without_ocr` 公告）。
  - 请求级失败（异常/空 choices）自动同批降级纯文本重试并置 `vision_fallback` 公告。
- **`AI_VISION_MAX_IMAGES`**：默认 `4`。单条消息随分类请求附图上限（多图超出只发 OCR 文本）；单次请求另有总量预算兜底（classify 引擎内 `_MAX_IMAGES_PER_REQUEST=12`）。
- **`MAX_CLASSIFY_TOKENS`**：默认 `8192`。Max output tokens per classify call (DeepSeek cap 8192; truncation breaks JSON)。
- **`AI_PSEUDONYMIZE_NAMES`**：默认 `auto`。出站展示名替换开关：`auto`（默认，只在**生效端点**为远端时替换，本地端点不改写输入）/ `on`（强制替换）/ `off`（强制关闭）；留空等同 `auto`，非法值启动期报错（`config.PSEUDONYMIZE_NAMES_VALUES` 是取值的唯一来源，设置页下拉与校验共用）。
  - 只换展示名（分类 prompt 的群头与发送者、时间提取的发送者、RAG 证据行的人名与群名），正文、类别、编号与 citation 原样外发；这是展示名的形态替换而不是全字段匿名，也不取代手机号/邮箱脱敏。机制与已知边界见[出站假名化与还原](#出站假名化与还原)。

### AI 角色通道（判官 / 生成）

判官与生成两组配置在不填任何字段时逐字节回退主通道；填了才按「参数 > role 级 > 主通道」逐字段生效，并只在激活的角色上多建一层并发许可。

| 声明 | 判官角色（`AI_JUDGE_*`） | 生成角色（`AI_GEN_*`） | 留空语义 |
|---|---|---|---|
| 模型 / 端点 / Key | 同名六项 | 同名六项 | 逐项继承主通道 |
| JSON 模式 | `auto`/`on`/`off` | 同左 | 判官有「条件默认」（见下） |
| 推理强度 | 同 `AI_REASONING_EFFORT` 取值 | 同左 | 判官有「条件默认」 |
| 并发上限 | 默认 `0` | 默认 `1` | 空 = 继承主预算 `AI_MAX_CONCURRENCY` |

- **调用点**：dedup 判票与 merge 判官传 `role=judge`，merge 标题生成传 `role=gen`；classify 三处继续空 role。空 role 与保留的 classify 角色没有独立配置段，也没有通道层——CLI/旧调用不因新增字段改变行为。
- **判官条件默认**：只有**原始**判官模型或端点非空时，留空的 JSON 模式按 `on`、推理强度按 `off`；显式写 `auto` 覆盖该默认。仅 Key/JSON/effort/并发或调用级参数不触发——看回退后的端点会让未配置 judge 的部署在主端点本地化时莫名改变 JSON 与思考开关。
- **激活与预算**：角色激活条件为非空 role 字段、显式非空 role 并发或调用级三元组；单有 `role=gen` 与模型缺省值 1 不算激活。生成通道激活后峰值 1（慢生成不占满全局预算）；判官默认只受全局层限制。`AI_MAX_CONCURRENCY` 是进程级总预算，判官/生成/主通道/RAG/嵌入合计不超它。
- **两级许可**：固定先全局后通道、释放反序；两级共享同一个排队 deadline（第二级只拿剩余时间），但请求仍使用完整 timeout。二级超时/取消/SDK 异常都会归还已拿到的全局许可（回归：`tests/test_ai_channel_budget.py`）。
- **JSON/推理强度按生效值**：`_use_json_object(base, model, key, mode, *, allow_local_auto)` 是不读 config 的纯函数；环回推断只对原始 role 模型/端点非空开放，主通道 auto 启发式零扩大。`_reasoning_kwargs`/`_create_with_effort_fallback` 接受显式生效强度，只有生效 off 在端点 400/422 点名该参数后允许一次 omit 降级，固定强度拒收直接报错。
- **客户端复用**：生效端点与 Key 都等于主通道（含「只换模型」）时走 `get_ai_client`；只有真正不同的地址/Key 才进备用缓存。
- **快照**：设置页 `GET /api/settings/env` 的 `aiChannels` 展示生效模型、去掉凭据与 query 的端点、JSON/effort、预算与继承状态（不含 Key，核心侧纯数据解析见 `briefdesk/ai_roles.py`）；基准报告用另一份更严的脱敏快照（只有供应商枚举，无 URL/host/port）。
- **基准父子进程**：父进程把每个角色的 model/base/json/effort/并发冻结成生效档案（`BRIEFDESK_BENCH_AI_PROFILE`，JSON、不含 Key），连同十个非密钥覆盖键下传；子进程加载 Settings 后先应用档案再解析请求，空串无法表达的「未设置 vs 显式继承」因此不会让父子跑出不同峰值。
- **已知边界**：两级预算只覆盖单个 Python 进程——服务进程、benchmark 子进程与外部本地模型服务互不共享许可，生成通道的 1 不证明主机显存最坏驻留；生成通道激活时标题重拟已移出存储锁（见「合并重拟标题的锁外补写」）。

### 去重与嵌入

- **`DEDUP_SIMILARITY_THRESHOLD`**：默认 `0.07`。Dedup pre-filter: title overlap (character bigram Jaccard; 单字符标题退回字符集) ratio that triggers AI semantic dedup（嵌入整体不可用时为主通道；嵌入模式下余弦零候选时作兜底通道）。
  - 取值按 bigram Jaccard 口径重标定（dedup 用例集的自有 item 对：0.07 时 same 对放行约九成、负例约九成九；旧值 0.3 属单字符交/min 口径，沿用会让无嵌入部署召回掉到两成），重标定流程见 `scripts/recalibrate_similarity.py`。
- **`EMBED_API_BASE`**：默认 `` (empty = disabled)。Embedding API base URL; non-empty enables embedding cosine pre-filter (falls back to `AI_API_BASE` if empty within enabled mode)。
- **`EMBED_MODEL`**：默认 `` (falls back to `AI_MODEL`)。Embedding model name。
- **`EMBED_API_KEY`**：默认 `` (falls back to `AI_API_KEY`)。Embedding API key（SecretStr 持有）。
- **`EMBED_BATCH_SIZE`**：默认 `20`。Batch size for all embedding calls (history cache load + per-batch pre-embedding)。
- **`DEDUP_EMBED_THRESHOLD`**：默认 `0.80`。Cosine similarity threshold that promotes a candidate to AI judgment。
- **`DEDUP_EMBED_TOP_K`**：默认 `3`。Max candidates (by similarity desc) sent to the AI judge。
- **`DEDUP_STRONG_THRESHOLD`**：默认 `0.99`。同文本短路阈值：候选相似度 ≥ 此值时 AI 判 SAME 即直接判重、不参与多数票（防高相似但不同话题的干扰候选稀释成平票漏判）。
- **`DEDUP_EMBED_FALLBACK_THRESHOLD`**：默认 `0.65`。低置信复核阈值：余弦候选落在 [fallback, `DEDUP_EMBED_THRESHOLD`) 区间且无 normal 候选时，全员判 SAME 才判重（覆盖中段相似度、低于 normal 门禁但确实重复的情形，如余弦略低于阈值但标题逐字相同）。

### 同话题合并

- **`MERGE_WINDOW_MINUTES`**：默认 `10`。会话内同话题片段合并窗口（分钟）：新卡与同会话同类别、msg_time 相差不超过该值的未核实卡进入 AI 合并判定；`0` = 禁用合并。
- **`MERGE_MAX_CANDIDATES`**：默认 `3`。每张新卡最多送合并判官判定的候选头卡数。
- **`MERGE_PREFILTER_THRESHOLD`**：默认 `-1`（关闭）。合并判官余弦预筛门：候选对余弦低于该阈值直接判不合并、不经 AI（仅嵌入向量齐备时生效；与 dedup 阈值体系独立）。
  - 默认 -1 = 关闭——门限须由余弦-真值记录（telemetry cosine_truth jsonl）的 ROC 标定产生（保 99.5% 真阳性的安全下限），未标定前不许拍脑袋设值。

### 群聊关联影子

关联配置只控制旁路采集与标记，采用时点均为重启。

| 环境变量 | 默认值 |
|---|---|
| `CONTEXT_SHADOW_ENABLED` | `false` |
| `CONTEXT_RECALL_THRESHOLD` | `-1.0` |
| `CONTEXT_ATTACH_THRESHOLD` | `-1.0` |

两项浮点门限接受有限 `[-1,1]` 值，负值代表未标定；非负时按群倍率计算并 clamp 到 `[0,1]`，只参与影子分层。中文设置页提供默认关闭、重启和未标定说明。回归：`tests/test_settings_schema.py` 的 `test_context_settings_schema_defaults_limits_and_restart`、`tests/test_settings_env.py` 的 `test_context_thresholds_stage_restore_and_reject_nonfinite`。

### 检索问答（RAG）

- **`RAG_MODEL` / `RAG_API_BASE` / `RAG_API_KEY`**：默认全为空（分别回退 `AI_MODEL` / `AI_API_BASE` / `AI_API_KEY`）。rag 问答专用模型通道（read by `briefdesk/plugins/rag/config.py`）。
  - 主链路 `AI_MODEL` 常为分类/去重用的微调模型，引用式问答可单独指向另一模型（未微调通用版/云端）。三项留空 = 与主链路共用。
  - **`RAG_API_KEY` 为 `SecretStr` 密钥项，建议只走系统钥匙串**（`briefdesk secrets set RAG_API_KEY` / UI 密钥区）。
  - 三项由插件配置域读取后经 `ai_ports.rag_chat` 的 override 参数下传，`ai_provider` 侧只提供机制、不认识 `RAG_` 前缀（否则供应商插件反向依赖 rag）。
- **`RAG_TOP_K` / `RAG_FTS_LIMIT` / `RAG_MAX_EVIDENCE`**：默认 `12` / `12` / `10`。rag 插件：向量召回条数 / 关键词召回条数 / 注入 prompt 的证据上限。
- **`RAG_MIN_SCORE`**：默认 `0.25`。rag 余弦拒答门限：top1 低于它且关键词路无命中即诚实拒答。
- **`RAG_EVIDENCE_CHARS`**：默认 `600`。rag 单条证据注入 prompt 的字符上限，超出以「…」截断并提示模型勿臆测（防超长消息打满上下文）。
- **`RAG_BACKFILL_DAYS`**：默认 `7`。rag 历史回填窗口天：`0`=关闭 `-1`=全量。
- **`RAG_BACKFILL_BATCH` / `RAG_BACKFILL_BUDGET_PER_CYCLE`**：默认 `256` / `2000`。rag 回填嵌入子批大小 / 单轮总预算（超预算下轮续跑）。
- **`RAG_GROUP_ONLY`**：默认 `true`。rag 仅索引/检索群聊会话（启用会话恒为前提；停用会话即时不可问出）。
- **`RAG_MAINTENANCE_INTERVAL_SECONDS`**：默认 `3600`。rag 维护循环空闲间隔（GC 对账 + 缓存预热周期）。

### 轮询与回填

- **`POLL_OVERLAP_SECONDS`**：默认 `300`。增量轮询窗口与上次水位间的重叠秒数：吸收边界秒/时钟偏差/翻页偏移，重叠部分由 processed_messages 去重。
- **`POLL_INTERVAL_SECONDS`**：默认 `0`（禁用）。周期同步间隔（秒）：SSE 断连窗口的消息补齐兜底；大于 0 时按该周期自动触发与 `/api/sync` 同路径的同步（进行中互斥）。
- **`BACKFILL_HOURS`**：默认 `24`。REST 回填窗口：会话启用/从未轮询时按该窗口回填一次，此后按会话增量；`-1` = pull all history (warns at startup, pages to hasMore end)。
- **`IGNORED_EXPIRY_HOURS`**：默认 `0` (disabled)。On startup, purge ignored items older than this many hours (deletes from `items` + `raw_messages`, keeps `processed_messages`)。
- **`IGNORE_SELF`**：默认 `true`。过滤自己发送的消息（所有消息入口：SSE 实时 + REST 回填）。
  - weflow / weflow-legacy REST 按 `isSend` 判定；两源 SSE 上游都不推自消息（weflow-server 推送端据 `isSend=1` 主动跳过，weflow-legacy 的 SSE 上游已不推送）。
  - qqflow REST 先按 `isSend`（上游 40013 方向列归一化为 `{0,1}`）判，`isSend=0` 时再按自身 UID（`u_<QQFLOW_QQ>`）兜底（部分 QQ 版本缺该列）；SSE 事件无发送者标识、开启后按消息回查 REST（每消息 +1 次本机 HTTP）。
  - **注意 qqflow 的 `self_uid` 由配置推导而非取自上游**：服务端若绑着别的账号，自过滤会静默失效（把对方的消息当别人发的收进来，同时漏掉真正的自消息）——这是账号身份闸门在 qqflow 侧比 weflow 更要紧的原因（weflow 用数据自带的 `isSend`，不受影响）。
- **`REALTIME_BATCH_MAX_COUNT` / `REALTIME_BATCH_TIMEOUT_MS`**：默认 `1` / `180000`。Realtime batch buffer flush thresholds (跨源公共：监听器攒批 + 实时路径 pipeline 切批)。
- **`REALTIME_BURST_DEBOUNCE_SECONDS`**：默认 `25`（整数，范围 `0`–`300`，`applyWhen="restart"`）。按 `(source, session_id)` 隔离的实时同人连发静默防抖秒数；大于 0 时等待同发送者短间隔补充文字或图片后成组送审，换人、不可聚合消息或触达硬上限（8 条 / 750 字 / `max(90 秒, 防抖秒数)` 最长总等待）即刷；设为 `0` 关闭防抖并退回 `REALTIME_BATCH_MAX_COUNT` / `REALTIME_BATCH_TIMEOUT_MS` 行为。回归：`tests/test_settings_schema.py` 的 `test_core_settings_expose_realtime_burst_debounce` 与 `tests/test_burst.py` 的 `TestPerSessionDebounceBuffer`。
- **`BACKFILL_BATCH_MAX_COUNT`**：默认 `10`。Backfill batch size per AI classify call (independent of SSE batching)。⚠️ 长批 + 多群易引发 AI 输出 index 漂移/漏回，默认已由 20 调为 10。

### 运行与存储

- **`LOG_LEVEL`**：默认 `INFO`。日志级别（DEBUG / INFO / WARNING / ERROR / CRITICAL，另接受 uvicorn 的 TRACE）。
  - DEBUG 开启逐条细节（事件/请求/过滤决策），INFO 只保留阶段与汇总；同时驱动 uvicorn 自身 logger 的级别门，并决定 **uvicorn.access 请求日志是否输出（仅 DEBUG/TRACE）**。
- **`DB_PATH`**：默认用户数据目录 `data/briefdesk.sqlite`（Windows `%LOCALAPPDATA%\briefdesk\data\briefdesk.sqlite`）。SQLite file path；相对路径按进程 cwd 解析、`~` 不展开。
- **`BRIEFDESK_DATA_DIR` / `BRIEFDESK_CACHE_DIR`**：默认平台用户数据/缓存目录（Windows `%LOCALAPPDATA%\briefdesk` 与 `%LOCALAPPDATA%\briefdesk\Cache`）。数据/缓存目录覆盖（**只读进程环境变量**，写进 `.env` 无效）：数据库、Benchmark 用例与报告、运行目录都随之迁移。
- **`BRIEFDESK_SETTINGS_FILE`**：默认用户配置目录下的 `settings.env`。UI 暂存配置文件覆盖（**只读进程环境变量**）。
- **`SERVER_PORT`**：默认 `3000`。FastAPI/uvicorn port。
- **`TELEMETRY_ENABLED`**：默认 `true`。本地运行指标开关（只记计数与耗时，**不含消息正文**）：关闭后不再计数也不落盘，已落盘文件保留；重启后生效，只约束本进程（基准子进程按自己的配置解析）。保留期：快照 14 天、余弦-真值明细 180 天，随同步触发清理。

### benchmark 插件

- **`BENCHMARK_PAUSE_PIPELINE`**：默认 `true`。benchmark 插件：运行期间暂停消息处理管道（实时消息延后到下一轮回填窗口，不丢失；read by `briefdesk/plugins/benchmark/config.py`, only when the `benchmark` plugin is enabled）。
- **`BENCHMARK_KEEP_RUNS`**：默认 `5`。benchmark 插件：保留运行产物数，按启动时间从旧到新轮转删除，**最新一次已完成**的运行永不删除（报告页依赖它）。
- **`BENCHMARK_RUN_TIMEOUT_SECONDS`**：默认 `0`（不限）。benchmark 插件：单次运行总时长上限（秒），非零时仅作兜底，到点终止。
- **`BENCHMARK_RUN_STALL_SECONDS`**：默认 `600`。benchmark 插件：无进展阈值（秒），以进度文件行数增长为信号；不应低于单用例最坏耗时（分类 120s×3 重试=360s）。放大只在 CLI 直跑传 `--progress-every` 时生效——Web 路径该值恒为 1、不放大。
- **`BENCHMARK_AUTO_RECORD`**：默认 `false`。benchmark 插件：启动装配（`setup`）时自动初始化处理时点判定记录开关（`True` 开、`False` 关，重启生效，`applyWhen="restart"`），并将启动采用值纳入 `settings_snapshot()` 展示；`teardown` 时关闭开关但保留已累积内存缓冲，运行期仍可通过 `/api/benchmark/record` 手动切换。回归：`tests/test_benchmark_plugin.py` 的 `TestAutoRecordPersistence`。
- **角色生效档案**：父进程（`supervisor._child_env`）把判官/生成两组配置的原始值以十个非密钥环境键下传，另冻结一份 `BRIEFDESK_BENCH_AI_PROFILE`（JSON、不含 Key，每个角色五字段各带 `unset`/`inherit`/`explicit` 状态）；子进程 `runner` 加载 Settings 后先应用档案再解析请求。档案存在的理由：env 空串只能表达「显式继承」，表达不了「未设置」，而生成角色缺省预算 1 只在激活时生效——混用会让父子跑出不同并发峰值。两把角色 Key 不由父配置解密注入，父环境原有的同名 Key 自然继承。
- **报告角色快照**：`report.json` 新增 `ai_roles`（供应商枚举、模型、JSON/effort、预算、active，禁 URL/host/port）、`stub_role_counts`（替身收到的 `role` 纯计数回执，不是出境计数）与 `ai_errors`（AI 端口错误合计）；`egress_summary` 同报告保留，并拆出本地/远端发送合计与 `observed_total`。HTML 报告把发送尝试标为「总发送尝试（本地 X、远端 Y）」；`sdk_retry_observed` 只表示「至少一次观测可用」，只有 `observed_total >= attempt_total` 才写「全部发送均被观测」，否则显示「已观测…可能偏小」；遥测关闭时显示未知，未观测到重试头时不把 0 当成已确认的重试次数，历史报告缺字段显示「-」。回归：`tests/test_benchmark_supervisor.py` 的父子档案与峰值对照、`tests/test_benchmark_runner_contract.py` 的 `test_spawned_run_with_ai_stub` 与 `test_spawned_real_provider_unreachable_counts_attempt_and_error`、`tests/test_benchmark_report_layout.py` 的出境头部用例（含部分观测与全部观测）。

### 时间解析

- **`TEMPORAL_SHADOW`**：默认 `off`。时间解析器影子采集开关，仅 `on` 开启；**只读进程环境变量，写 `.env` 无效**（不经 Settings 解析链）。
  - sysc 各出口（成功与失败形态）采集「sysc 产出 vs 影子解析器产出」逐字段差异，追加到用户数据目录 `temporal_shadow/` 每日 jsonl（只记录、不影响判定）。为切规则包积累离线对照数据，未积累前不切换。

### 配置解析链（keyring + UI 暂存）

配置按优先级解析：**init 参数 > 系统密钥环（仅密钥）> 环境变量 > 项目根 `.env` > 用户暂存文件 > 默认值**（实现：`briefdesk/secrets_store.py` + `briefdesk/settings_env.py` + `briefdesk/settings_base.py`；`KeyringSource` 由 `KeyringSettingsBase.settings_customise_sources` 单点挂载，六个 Settings（app 级与 weflow/weflow-legacy/qqflow/rag/benchmark）经 `ClassVar KEYRING_FIELDS` 声明密钥字段继承之，位于 env 源之前；两个 dotenv 层由 `settings_env.dotenv_layers()` 统一给出顺序——解析、`source_of` 与启动快照**共用这一份定义**，避免「显示的来源」与「实际生效值」漂移：已复现的一例是小写键（解析按大小写不敏感采纳，判定若精确匹配就会误报 `default`）。

- **三个时点必须分清**（设置页每行同时带这三组字段，混用会显示「已生效」而实际没有）：`current`/`source` 是**运行快照**（本进程正在用的值；来源读按模型登记的快照——核心 Settings 在 `config` 构造后登记，插件模型在插件 setup 成功后由 PluginManager 登记；渲染**未登记**模型时按当前层序现算、不登记，见 `settings_env.register_model`/`model_source_snapshot`）；
  - `staged` 是草稿；`expected_value`/`expected_source` 是**按当前文件重新解析**的「下次启动生效值/来源」（`source_of()` 实时判定）。
  - 覆盖态 `overridden`/`override_source`/`override_value` 属**预期**语义（与 `expected_*` 同源）：草稿存在且下次启动会被 env / 项目 .env 压住时为真；`override_value` 给的是压住它的那一层的值。插件未装配/无运行实例时字段带 `running: false` 且不下发 `current`/`source`——显式表达「没有运行值」，不拿下次启动值冒充。
  - **采用时点在运行期的插件**（benchmark）不走「setup 快照」：它声明 `settings_model()` 与 `settings_snapshot()`，manager 只登记模型类型，三个运行参数由 supervisor 在**每次 start** 解析并冻结进 `_Run`，schema 组装时从内存现读（`source` 下发 `run`，前端显示「本次基准运行采用」）；空闲时不给 `current`——空闲没有运行值，`expected_*` 表达的才是「下次运行 / 下次清理采用」。
  - 旧插件的 `settings_instance()` 契约保留不变（见 docs/plugin-dev.md）。
  - **没有 `current` 的行仍可预配置**：前端 `_envControl` 把它渲染成空控件，`_collectEnvChanges` 必须用同一套归一（`null/undefined → ""`）算基准——两侧不一致时「没动过」会被判成改动并提交空串，数字项必被 `normalize_setting` 以「须为数字（留空不等于恢复默认）」422 拦下，整次保存失败（界面只显示笼统的「暂存失败，请检查输入后重试」）。
  - 清掉已暂存的值走行内「恢复默认」，不要靠清空输入框。
- **全量 schema 每请求至多两份快照**（`routes_settings_env.py`）：一次 GET 恰好核心与插件 schema 各构建一遍（非密钥项与密钥项共用同一份插件结果）；一次成功 PUT 恰好写前（白名单+规范化）、写后（行级贴片的 `expected_*` 要反映提交后的文件）各构建一遍，**与提交键数无关**。
  - 构建是同步读盘而路由是 `async def`，旧实现按键重建（K 键 = 3K 次全量）会冻结事件循环、SSE 与全部 API 一起停摆——回归由 `tests/test_settings_env.py` 的 `SchemaRebuildCountTest` 计数钉住，改这两个路由前先想清楚新增的 `_all_schema()` 调用属于哪个时点。
  - 密钥路由（POST/DELETE）的回传判定走 `_secret_effective` 活链现读，DELETE 不再需要删除后的第二次 schema 构建（旧口径「核心密钥 configured 来自 import 期常量、删除后回传不反映本次删除」已被活判定取代；回归见 `tests/test_settings_env.py` 的 `SecretConfiguredLiveTest`）。
- **密钥徽章 `configured` 的时点 = 「下次启动是否会生效」**（`_secret_effective`，每请求按 keyring > 环境变量 > 项目 .env > 暂存的**胜出值真值**现读；不是「本进程正在用」——密钥与非密钥项一样无热应用，运行中删除钥匙串条目后进程内存仍有旧值，徽章表达的是重启后的生效性；与时点小节的 `expected_*` 同一语义）。
  - 判定只认胜出值真值、不认层存在性（env 留空串行时真实链采纳 `''`＝未配置，按层存在判会谎报）。
  - 成立前提：各 Settings 模型零参构造且不传 `_env_file`（核心与全部插件均满足；`composed_value` 看不见 init/file_secret 层）；插件 `KEYRING_FIELDS` 值必须与 `field_env_key` 同串（活判定用 schema 键查 keyring，真实链用 KEYRING_FIELDS 值查，分叉即静默假未配置——parity 由 `SecretConfiguredLiveTest` 钉住）。
  - 成本：每密钥 +2 次 dotenv 解析，相对 `_core_schema()` 基线属次要项——这是「不加缓存」的依据；密钥随插件增长线性放大，可见时再按请求 memo 层内容。
  - 已知 exotic 边界：同一 dotenv 文件内大小写变体键并存时 `parse_env_vars`（末个胜）与 `_lookup_value`（首个非 None 胜）口径不同，徽章可能与真实链不一致——与 `source_of` 共享该既有缺陷，未另修。隐私：判定经文件读取，只返回 bool，任何日志/异常 detail/响应都不得带出取值。

- **环境变量会压住项目 `.env`**：同名键只要在进程环境里存在，`.env` 的改动就不生效（设置页会标「已被环境变量覆盖」，但排查「改了没反应」时要先看 `Get-ChildItem env:<KEY>` / `printenv <KEY>`）。已踩过的一例：shell 或启动脚本导出过旧的 `PLUGINS`，往 `.env` 里补插件后插件始终不启用。
  - 插件装配完成后，启动期还会对「被环境变量压住**且取值不同**」的键打一条 WARNING（只列键名、不回显取值；同值覆盖不报，避免噪音；密钥键跳过——它们还有 keyring 层，判据看不到。回归见 `tests/test_settings_env.py` 的 ShadowedEnv 用例）。
- **项目根 `.env`**：仅源码 / editable 模式存在（`paths.project_dotenv_path()` 以文件系统判据识别；不用 `importlib.metadata`——源码树的 egg-info 会遮蔽 site-packages 的 dist-info，把 editable 误判成 wheel）；wheel 安装不读用户目录、site-packages 或 cwd 的隐式 `.env`
- **UI 暂存文件**：`briefdesk/paths.py` 的 `settings_file()`——platformdirs 用户配置目录下的 `settings.env`（Windows `%LOCALAPPDATA%\briefdesk\settings.env`；macOS `~/Library/Application Support/briefdesk/`；Linux `~/.config/briefdesk/`）。
  - ⚠ Windows 必须传 `appauthor=False`：缺省 platformdirs 把 `appauthor` 回退为 appname，路径会多出一层 `briefdesk\briefdesk`。也可经 `BRIEFDESK_SETTINGS_FILE` 显式指定（测试/便携）；只存非密钥键值，不存在时静默跳过；原子写（临时文件 + `os.replace`）+ 单写锁
- **UI「设置 → 启动配置」面板**：GET/PUT `/api/settings/env`（核心字段从 `Settings.model_fields` 自动生成，并合并全部已发现插件实现的 `settings_schema()`；支持 select/number/boolean/multi/text 与约束校验，`null`=恢复默认）、POST/DELETE `/api/settings/secrets`（keyring 写入/清除，明文永不下发；密钥状态同时区分有效配置 `configured` 与钥匙串条目 `keyringConfigured`）；写入后**重启生效**（配置在启动时快照，无热应用）。
  - GET 每行给三组值（见「三个时点」）：实际生效徽章按 `override_source` 措辞（「已被「项目 .env」覆盖」），并在有草稿时显示「下次启动生效」；`expectedAvailable=false` 表示按当前文件解析失败（坏配置不 500，仍给脱敏摘要与全部字段元数据）。
  - 每项 schema 带 `applyWhen` 采用时点（`restart` 缺省 / `next_run` / `next_cleanup`，由插件 `settings_schema()` 经 `apply_when` 参数按字段声明；benchmark 三个运行参数为 `next_run`、`keep_runs` 为 `next_cleanup`）——前端暂存徽章、草稿生效行与保存 toast 按它措辞，写死「重启生效」会把运行参数误标成要重启（与 `expected_*` 的「下次运行/清理采用」语义一致）。
  - PUT 的插件组合复检（`PLUGINS` / `PLUGINS_REQUIRED` 任一被写都要跑）按**候选字节**判定：先在写锁内严格读取现有暂存并合成「提交后会落盘的那份字节」，再用与真实回读同一套 dotenv 规则解析（暂存层**字面量、不展开 `${VAR}`**，见下）——内存 dict 合并直接 `json.loads` 看到的是原文，预检结论必须与提交后的实际组合同源。
  - 名单解析失败 / 元素非字符串**不是**「无冲突」：显式返回 409 + `unavailable` issue，不写盘（旧实现回落 `config.plugins` 或过滤坏元素，会放行「保存成功、重启必失败」的组合）；所有层都未提供时按模型默认 `[]`，不回落启动快照。`validate_selection` 未接入（无 manager）时同样以 409 报「无法完成组合校验」，不当作无问题放行。
- **逐层解码判可用性、胜出值判类型**（`settings_env.resolve_alias_layers` 是层序的唯一定义，展示用的 `composed_value` 就是它的首层视图——两处各写一份判定必然漂移）：任一层提供了该键但 JSON 解码失败（含空串）就判不可用，因为真实 `Settings()` 构造时**每一层**都会解码，高层合法压不住低层的坏 JSON（例：env 合法 + 项目 `.env` 写 `not-json`，PUT 旧实现回 200 而下次启动必失败）；元素是否全为字符串**只对胜出值**判——低层是合法 JSON 但类型错（如 `[17]`）且被高层覆盖时，pydantic 的最终合并结果不受影响，不得新增「每层类型都必须合法」的过严规则。
  - 回归见 `tests/test_settings_env_round2.py` 的 `PerLayerDecodeTest`。
- **预检的键匹配与真实解析同口径**：dotenv 解析按大小写不敏感采纳键，暂存文件被外部编辑器写成小写 `plugins_required=` 时读盘命中；预检若用大小写敏感的精确查表就查不到该层，会放行「必选含 benchmark、启用列表不含」的矛盾组合（写锁只串行化本进程 API，锁不住外部编辑器，所以这是常态路径）。
  - 因此 `staged_override` 分支走 `_lookup_value`；不要在 `read_staged_from_bytes` 里另做键归一化（那会引入第二份口径）。回归：`PrecheckCaseSensitivityTest`。
- **暂存层是字面量层（`${VAR}` 不展开）**：用户暂存 `settings.env` 在**全部读取入口**（展示 `read_staged`/`read_staged_strict`、来源判定 `_file_value`、PUT 预检 `read_staged_from_bytes`、pydantic 解析侧 `settings_base.LiteralDotEnvSource`）统一以 `interpolate=False` 解析——项目 `.env` 层仍按 dotenv 默认插值。
  - 为什么必须关：开启插值时读到的是环境变量展开值而非用户原文，写入路径随后会把展开值重新序列化落成明文（进程环境里的秘密经「往暂存写一个 `${AI_API_KEY}`」→ 无关字段的下一次保存持久化），且展示与解析同用户所见分叉。
  - 配套约束：`normalize_setting` 对**一切类型**（含 multi 的 JSON 内）拒绝 `${` 表达式（422），此前「整值模板草稿落盘原文、回读展开」的放宽随之删除——字面量化后模板草稿只会被当真值消费，没有合法形态。需要跨层引用写在项目 `.env`（dotenv 语义层）或进程环境。
  - 解析侧与展示/写入侧必须同口径：只关展示侧的话，用户看到的原文与进程实际消费的展开值会静默分叉。回归：`tests/test_settings_env.py` 的 `LiteralStagedLayerParseTest`、`tests/test_settings_env_round2.py` 的 `WholeValueTemplateTest`。
- 暂存文件读不出来（权限/编码）时 PUT 直接拒绝写入（`StagedReadError` → 409；旧行为把读失败当空文件，下一次写入会抹掉整个暂存态）。
  - **写方向同样不得静默**：`commit_staged_write` 的写入/替换/删除失败抛 `StagedCommitError`（继承 `OSError`，只忽略「文件本就不存在」），路由统一映射为 500 + `{type: "staged_commit_failed", stage: mkdir|write|replace|delete}`——删除失败被吞成 `ok:true` 是静默丢写入（文件仍在磁盘、内容原样），而裸 `OSError` 穿出路由只会留下无 detail 的 500；不用 409（那是「客户端可调整后重试」，OS 占用改多少次都一样）。
  - 写后回传状态用严格读取 `read_staged_strict()`：吞异常的展示口径会把「已写入但读不出」变成 `ok:true` + 空明细（比报错更坏），此时返回 500 + `{type: "staged_state_unknown"}` 并明确「已写入、状态未知」，不得谎报未保存。回归：`StagedCommitFailureTest`。
  - GET 不 500，改为把预期标为不可用：`pluginsExpectedError` 下发脱敏说明，插件项 `enabled` 置 `null`（显式未知，不是「关闭」），前端停用开关并禁用「全关」推断——把未知折进空集合会凭空生成 `PLUGINS=[]` 的假更改。可选插件禁用后仍显示其配置入口，便于启用前预配置；未实现可选 schema 的旧插件不受影响
- 系统密钥环经 `keyring` 库（Windows=凭据管理器/DPAPI，随用户账号加密；macOS=钥匙串；Linux=Secret Service），由 CLI `briefdesk secrets set|get|rm|list` 或 UI 密钥区管理（白名单 `SECRET_NAMES`）；
- 密钥环不可用（无桌面会话 / 无 Secret Service / 未安装 keyring）或 `BRIEFDESK_KEYRING=0` 时**静默回退**环境变量 → `.env` → 默认值（读路径永不阻断启动）；`.env` 与既有使用方式完全兼容，已配置密钥无需迁移；
- 密钥**绝不回写 `.env` / 暂存文件明文**；CLI `get` 默认只显示「是否配置 + 长度」，`--reveal` 才打印明文；
- **Gotcha（pydantic-settings 合并语义）**：各 source 的输出键必须一致——Env 源按**字段别名**输出（`AI_API_KEY`），自定义源若按字段名输出（`ai_api_key`）会出现同字段双键，传给 pydantic 时**别名键总是胜出**，与 source 顺序无关，导致 keyring 层被环境变量静默覆盖。
  - `KeyringSource._key_for_field` 按别名输出键规避此陷阱（守卫测试：`tests/test_secrets_store.py` 的优先级链用例）。
- **预提交密钥扫描**：`scripts/secret_scan.py` 只扫描 staged 新增行中的密钥形态（`sk-`/`AKIA`/PEM 私钥块/本项目密钥环境变量非空赋值），命中即拒绝提交；经 `scripts/install-hooks.ps1` 安装为 pre-commit 钩子（守卫测试：`tests/test_secret_scan.py`；Windows 控制台 cp1252 下 stdout 重配 utf-8/replace，中文输出不再 UnicodeEncodeError）。
  - git diff 失败以退出码 2 拒绝放行（不是静默通过——空 diff 不等于干净）；命中输出只含行号/规则名与脱敏片段（首 4 字符 + 总长），CI 日志不回显密钥。

## 出站假名化与还原

展示名假名化（name pseudonymization，`AI_PSEUDONYMIZE_NAMES`）只替换指定 prompt 位置的群名与发送者名，需要读写的别名注册表不可用时整批拒绝出站而不退回真名。

开关默认 `auto` 且显式留空等同 `auto`，省略键仍沿配置解析链取值，项目 `.env` 优先于暂存层，删键不等于重置为 `auto`。本地或远端由供应商声明的目的地决定（内置供应商按生效端点的 URL 判定），请求与注册表契约如下。

- `auto` 仅在生效端点为远端时替换（回归：`test_remote_auto_replaces_names_and_keeps_pii_out`、`test_evidence_names_kept_for_local_endpoint`）。
- `on` 强制替换，包括本地端点（回归：`test_restored_history_round_trip_respects_pseudonymization`）。
- `off` 强制关闭，非法值启动期报错（回归：`test_disabled_sender_renames_keep_each_original_prompt_bytes`；配置解析见 `briefdesk/config.py`）。
- 端点的「远端/本地」判定问供应商，不问配置：`ai_ports.effective_remote(base)` 采信供应商声明的目的地（可选能力 `effective_remote(base) -> bool`，内置实现按 URL 判定），供应商没声明或声明抛错时一律按远端——第三方插件可能把请求改路由到配置没写的地址，`localhost` 不代表真名没出门；判定失败往隐私侧倒，代价只是本地输入多做一次可还原的化名。声明能力按类查而非按实例查，避免 `Mock` 一类会自动生成属性的桩被误当成真声明。RAG 的回退路径仍按实际派发端点传参（回归：`test_rag_fallback_pseudonymizes_for_actual_main_endpoint`、`test_unregistered_declaration_treats_local_url_as_remote`、`test_declared_local_destination_is_honoured`、`test_declaration_failure_falls_back_to_remote`、`test_instance_only_declaration_is_not_trusted`、`test_builtin_provider_declares_url_based_destination`，集成侧见 `test_undeclared_provider_does_not_trust_local_endpoint`、`test_undeclared_provider_pseudonymizes_local_dispatch`）。
- 替换面只有展示名：分类 prompt 的群头与发送者、时间提取的发送者、RAG 证据行的群名与人名，正文、类别、编号与 citation 原样外发；它不是全字段匿名，也不取代 `mask_content` 的文本脱敏（回归：`test_remote_auto_replaces_names_and_keeps_pii_out`、`test_evidence_pseudonymized_for_remote_endpoint`）。

- **别名形态**：人用 `同学` 前缀加 6 位 base32 短码（30 bit），群用 `群` 前缀加短码；域前缀让人与群各自成域，还原时不必只靠短码反查另一个域。
- **身份键**：人优先 `(source, sender_id)`，缺 ID 时退化为 `(source, session_id, 已掩码显示名)`；群身份键（group identity key，`group_identity_key`）优先 `(source, session_id)`，缺会话 ID 才用群名，同一个人改名、换会话仍是同一别名，同名不同群不合并（回归：`test_same_sender_id_uses_same_alias_in_sysb_and_sysc`、`test_group_without_session_id_uses_name_key`）。
- 群头与分组在假名化生效时统一按 `group_identity_key`，缺会话 ID 的不同群名不再被合并；本地 `auto` 或 `off` 保留旧会话分组并逐条使用原显示名，保持 prompt 字节一致（回归：`test_idless_groups_split_only_when_pseudonymizing`、`test_disabled_sender_renames_keep_each_original_prompt_bytes`）。
- RAG 在假名化生效时丢弃客户端回传的非空历史并记录 `rag.history_dropped`，历史只用于页面展示，防止上一轮还原出的真名再次外发；本地 `auto` 或 `off` 沿用原有的裁剪规则传递历史，注入 prompt 前仅保留最近 6 条，每条内容最多 200 字符（回归：`test_restored_history_round_trip_respects_pseudonymization`、`test_history_trimmed_over_cap`）。
- 注册表读入拒绝重复 JSON 键、顶层键集合不恰为 `version` / `salt` / `aliases`、非整数或布尔版本，任一不满足即整批拒绝出站（回归：`test_read_registry_rejects_duplicate_keys`、`test_read_registry_requires_exact_fields`、`test_read_registry_requires_integer_version`）。
- 注册表用 `os.replace` 原子替换，POSIX 随后对父目录执行 `fsync`，目录同步失败仍按写盘失败拒绝出站；失败后同一实例上的重试会强制重写一次并重新同步，确认持久后才发布别名——否则「盘上已有该摘要」会让重试跳过同步、把从未确认持久的别名发出去，崩溃后别名与映射对不上。该确认状态只是实例内存里的旗标，新实例无法继承（生产入口按目录复用实例，正常重试路径走同一实例）；Windows 只承诺原子可见性，不承诺目录项在崩溃后的持久性（回归：`test_atomic_write_directory_fsync_failure_is_write_error`、`test_atomic_write_windows_skips_directory_fsync`、`test_directory_fsync_failure_retry_rewrites_before_publishing`）。
- 网络路由按目标收口：内置供应商的本地端点客户端设置 `trust_env=False` 与 `follow_redirects=False`，防止未假名化的本地请求经环境代理或重定向转发至远端；显式传入 `verify=httpx.create_ssl_context(trust_env=True)` 仅继承 `SSL_CERT_FILE` / `SSL_CERT_DIR` 的 CA，避免禁代理同时破坏本地 HTTPS 验证。远端端点保留 SDK 默认的环境代理、环境 CA 与重定向行为（回归：`test_http_clients_local_https_uses_env_ca_without_proxy`、`test_http_clients_ignore_proxy_env`、`test_http_clients_never_follow_local_to_remote_redirects`、`test_http_clients_preserve_remote_sdk_defaults`）。
- **维护位置**：安装级注册表在用户数据目录 `pseudonym/mapping.json`（盐与「完整哈希 → 别名」同文件原子提交），请求级逆映射只在 `NameContext` 内存里，不落盘、不进日志。
- **准备序**：分类分批判的展示名在**任何 AI 调用之前**一次性并发准备，sysb / sysc / 摘要三次请求共用同一份请求内逆映射；准备失败整批进 failed 回填，不发明文也不重试明文。
- RAG 证据中的新身份并发准备，共享一次注册表提交，避免逐个等待新身份的落盘窗口（回归：`test_new_identities_share_exactly_one_commit_increment`）。
- **还原序**：模型输出里的已知别名换回真名，只替换完整 token；本请求已写回过的显示名整体受保护，不会被当成别名再换一次。抄错形态的别名保留原样并按字段计一次失败，不猜测替换。

已知边界按影响面列在下面，读数与排障前先看这些前提。

- 真实跨进程锁竞争（Windows 多进程同时登记）尚未实测，锁超时按失败处理。
- 大库每次启动都会执行回填语句 `UPDATE ... WHERE sender_id = ''`，全表扫描，启动期耗时随 `rag_chunks` 行数增长。
- 幂等只在单次请求内保证（`NameContext` 用完即弃），跨请求不做去重或缓存复用。
- 保护范围是「本请求写回过的显示名」的完整文本区间，不是实体识别：显示名之外与被改写过的别名仍按启发式处理。
- 假名化生效时，展示名的还原目标统一为「该身份在本请求内最后一次非空显示名」，人与群同规则；空显示名不作为还原目标，同名多条消息按最终名字还原（回归：`test_same_sender_id_uses_same_alias_in_sysb_and_sysc`）。
- 还原后的标题与摘要会作为后续判官与重排的输入出站（dedup 传正文与标题、merge 传标题与摘要），与「正文原样外发」同面；引用（quote）不在此列——远端语义对齐的嵌入请求只收模型原始摘录与正文，还原值仅用于本地字面对齐与展示，否则只在群头出现的姓名会被本地映射「补」进远端嵌入请求，构成新增暴露（回归：`test_semantic_judge_embeds_raw_alias_quote`、`test_quote_and_key_alias_restored_at_parse`；后续发送路径见 `briefdesk/plugins/dedup/plugin.py` 与 `briefdesk/plugins/merge/plugin.py`）。
- 消息源采集客户端遵循环境代理属于部署面行为，不在 AI 出站网络收口范围内，客户端构造见 `briefdesk/plugins/weflow_legacy/client.py`、`briefdesk/plugins/weflow/runtime.py` 与 `briefdesk/plugins/qqflow/runtime.py`；AI 收口回归为 `test_http_clients_ignore_proxy_env`。

### 出境与排队指标

指标名由固定词表拼成（端口与角色），标签里不出现 URL、密钥、人名、群名、别名或各类 ID；口径以「逻辑发送」为界，改计数点前先读这一节。

| 指标形态 | 递增时机 |
|---|---|
| `ai.egress.remote_attempt.<port>.<role>` | 生效端点为远端时，一次显式 create 之前 |
| `ai.local.attempt.<port>.<role>` | 生效端点为本地时，同上 |
| `ai.queue.timeout.<port>.<role>` | 并发许可排队超时（未发生发送） |
| `ai.queue.cancelled.<port>.<role>` | 排队阶段被取消（未发生发送） |
| `ai.egress.sdk_retry.<port>.<role>` | 远端请求被 SDK 内部重试一次 |
| `ai.local.sdk_retry.<port>.<role>` | 本地请求被 SDK 内部重试一次 |
| `ai.egress.retry_observed.*` | 读重试头且计数从未失败 |
| `ai.local.retry_observed.*` | 同上 |
| `rag.history_dropped` | 因假名化丢弃非空历史 |
| `ai.pseudonym.prepare_failed` | 别名准备失败一次（按准备次数计，不按消息条数计） |
| `ai.pseudonym.restore_failed` | 还原失败一次（启发式信号：按字段去重，同一字段不重复计；不代表精确还原覆盖率，前缀后少量 ASCII 字母的自然行文会各计一次） |
| `ai.egress.blocked.<port>.<role>` | 仅保留指标名，本版没有递增路径 |

`<port>` 取 `chat` / `rag` / `embed`，`<role>` 取 `main` / `judge` / `gen` / `classify`；judge/gen 已接线（dedup 判票、merge 判官与标题生成），classify 保留为空 role 即 `main`，`retry_observed.*` 的通配部分同样为 `<port>.<role>`，口径要点如下。

- 发送尝试按「调用方发起几次显式 create」计：排队失败、替身短路与 create 之前的入参校验都不计，进了 SDK 之后失败（序列化错误、4xx/5xx）照常计一次。
- SDK 内部重试单列，读请求头 `x-stainless-retry-count` 并兼容不带前缀的 `retry-count`，与逻辑尝试分开，不把内部重试当成新的显式 create（回归：`test_sdk_retry_separate_from_logical_attempt`）。
- `ai.egress.retry_observed.*` 与 `ai.local.retry_observed.*` 仅在本次 create 读到重试序号头且重试计数从未失败时递增；计数失败既包括包装函数抛错，也包括计数入口自身吞掉的写失败（计数入口返回是否真的落账），失败会锁存，即使后续计数成功也不恢复本次观测可用状态；未完整观测的 create 不递增观测计数，其重试次数可能未完整计入报告（回归：`test_retry_record_failure_latches_observation_unavailable`、`TestSendBoundary::test_hook_failure_never_breaks_the_request`、`TestSendBoundary::test_swallowed_counter_write_failure_never_claims_retry_observed`）。
- `rag.history_dropped` 按因假名化丢弃非空客户端历史的问答请求计次，本地 `auto` 或 `off` 不递增（回归：`test_restored_history_round_trip_respects_pseudonymization`）。
- 排队超时与排队取消只进 `ai.queue.*`，不占发送桶——否则「一直排队到被取消」与「真发出去了」在读数上没法区分。两级许可的失败都按请求的实际角色分桶（判官在存储锁内排队超时记到 `judge`），端口仍由调用点决定。
- 关闭遥测（`TELEMETRY_ENABLED=false`）时不写零值键，读数为空表示未知，不能当成「零出境」；基准报告的 `sdk_retry_observed` 仅表示本轮 `retry_observed` 逐键差量之和大于零，即至少一次 create 的重试观测完整可用；即使其他 create 观测失败，该标志仍可能为 `true`，不保证整轮重试总数完整（回归：`test_disabled_telemetry_writes_no_zero_keys`、`test_egress_summary_uses_header_observation_not_telemetry_switch`、`test_empty_run_excludes_historical_egress`）。

## 设计要点与陷阱

下列每条都按「机制 + 失败模式 + 回归位置」组织，改动相关代码前先读对应条目。

### 群聊关联旁路与提交可见性

`briefdesk/context/` 是纯核心旁路，只处理 `enabled=1 AND is_group=1 AND is_official=0` 的会话，默认不改变任何分类、判重、合并、标题或评分结果。

模块按数据类型、缓存世代、预嵌入、滑窗统计、召回、影子记录、运行时与标定拆分，不新增插件、依赖或阶段槽位。前置阶段 P 位于 `enrich → build_burst_units` 之后、孤立短句分流之前，解析元数据、观察输入、冻结内存策略并锁外预嵌入；全短句仍经过 P。顺序阶段 Q 在当前 front 与同会话前驱票据结束后、`before_run` 之前取得已提交快照，释放锁后才打分和写 JSONL。回归：`tests/test_context_pipeline.py` 的 `test_ordered_pipeline_publishes_after_after_run_only`。

批句柄在会话资格查询之前建立，资格、冷种子与已提交事实查询返回后均复核有效性，reset 期间返回的旧任务不能重新安装缓存或公告。第九个连接出现时，受活跃句柄或脏状态保护的批次仍可完成；reset 等待正在刷盘的事务，取消的刷盘保留 dirty。回归：`test_reset_during_core_read_cannot_install_old_batch`、`test_ninth_state_keeps_active_embedding_handle_working`、`test_reset_waits_for_inflight_flush_and_cancelled_flush_keeps_dirty`。

P 仅在私有消息帧完整构造后置位批句柄的 `prepared`；局部准备失败时 Q 不读取或安装缓存，发布阶段保留 `needs_reload`，后继有效批从 DB 恢复旧历史与失败批已实际提交的终态。回归：`test_partial_prepare_failure_keeps_warm_cache_and_recovers_next_batch`。

`message_context_meta` 与 `session_context_stats` 均仅经 `CREATE TABLE IF NOT EXISTS` 补建，不加入 `EXPECTED_SCHEMA`，不修改核心七表。前者以 `(source,msg_id)` 为主键，保存会话、清洗后的引用目标、保序去重且至多 20 个直接提及 token、连发组、卡片关联与更新时间；不复制引用正文，不回溯旧消息。后者以 `(source,session_id)` 为主键，只保存滑窗派生的消息小时率、平均长度、连发率、成卡率、合并率与事件锚点。它们与既有可选表 `burst_members`、`enriched_messages`、`recat_log`、`filter_state` 并列；跨批成员归属仍以 `burst_members` 为权威。回归：`tests/test_context_db.py` 的 `test_optional_schema_and_indexes_are_idempotent`。

元数据候选与实际进入终态的消息键求交，并在每个既有终态助手自身的原子事务中写入，不把整批包成大事务。真正新增卡片才设置新关联；已有非空关联不覆盖，冲突旧卡只确认实际终态子集。可选 `InsertOutcome` 通道在提交等待正常返回后才追加事实，取消或异常不确认成卡；已确认前单元不随后单元失败回滚。分类失败与交叠退让不写新元数据。回归：`test_conflict_reports_only_head_and_never_claims_extra_members`、`test_outcome_is_published_only_after_commit_confirmation`、`test_failed_second_unit_keeps_first_committed_metadata`。

删除卡片、过期忽略清理与级联删除类别共用事务内删除助手，从头消息、连发成员与元数据关联收集完整消息集合，清理原文、富化档案与元数据并保留 processed 标记。`keep_raw_messages=True` 保留原文、档案与元数据，只清空关联；非级联类别删除不动元数据。吸收合并在同一事务中迁移关联后删卡。批量条件分块，删除与合并的 finally 保守递增全局缓存世代，即使 COMMIT 已落地但等待被取消，也不能继续相信旧缓存。回归：`test_delete_cascades_linked_only_members_and_keeps_markers`、`test_mutation_epoch_bumps_even_when_commit_ack_is_lost`。

Q 仅在短 `storage_lock` 内读取世代、核心已提交消息、关联与活跃头卡事实并复制快照；不在锁内嵌入、打分、写 JSONL 或获取 RAG 索引锁。世代不一致会清空该连接状态下全部会话缓存，再重建当前会话；其他会话下次 Q 重建。`needs_reload` 同样只从已提交表恢复，不把未处理 raw 统计种子当作召回历史。发布检查沿用 Q 保存的 `snapshot_epoch`，不得用新世代替旧快照盖章。回归：`test_q_waits_for_storage_transaction_and_sees_only_committed_state`、`test_global_epoch_clears_all_sessions_but_not_other_database`。

| 存储与收尾结果 | 内存动作 |
|---|---|
| 全部终态、无失败或交叠、after_run 成功 | 短锁核对原快照世代后发布 |
| after_run 失败或取消 | 不追加，置重载；保留已确认统计 |
| 部分提交、分类失败或交叠退让 | 不增量发布，置重载 |
| 写入异常或未知提交 | 不增量发布，置重载并记诊断 |
| 未进入 Q 的既有早退 | 保持缓存 |

发布只能发生在 `after_run` 成功后；从 Q 到发布之间任一删除或合并使世代变化，都放弃增量发布。检查与追加之间无 await，失败标记先于票据释放；后继 Q 可读到真实已提交终态。回归：`test_prepare_is_private_and_publish_requires_original_epoch`、`test_ordered_pipeline_publishes_after_after_run_only`。

删除、保留原文删除与合并发生在 Q 返回后、`before_run`、存储段或阻塞的 `after_run` 时，均由原快照世代阻止旧批发布。提交等待取消后，下一次 Q 依据真实提交结果恢复消息、关联和头卡；确认回滚时仍恢复旧状态。回归：`test_mutation_anywhere_after_q_forces_reload_before_publication`、`test_q_reloads_real_state_after_mutation_ack_failure`。

统计使用左开右闭 `(anchor-1800,anchor]`，额外保留前 30 秒用于左边缘连发邻接。消息键唯一，富化批属性优先于富化种子与原文种子；无效时间戳不推进锚点。连发是同会话同有效发送者在 30 秒内存在另一消息的无向关系，未知身份不互配，完全独立于工程批与连发单元。消息容量 2000，按 `(timestamp,msg_id)` 确定淘汰；小时率为消息数乘 2，长度与连发率以窗口消息数为分母。成卡与合并结果只统计确认提交且触发消息时间在窗口内的事件，未知提交只记 `context.stats.uncertain_commit`，冷启动不回填结果事件，两项结果比率不参与策略。回归：`test_stream_statistics_are_batch_independent`、`test_unknown_senders_namespaces_and_attribute_priority`、`test_window_lookback_unordered_burst_and_result_event_time`。

在线策略消费 P 观察后的内存快照，不读落盘统计值；无有效观测取 normal，低频首条有效消息可落入 announcement 并跳过预嵌入与影子。每连接以 dirty 序号和单飞锁节流批量刷盘，间隔 30 秒，无周期任务；pipeline 正常和非取消异常收尾触发，取消不等待。刷盘在一个存储锁、一个事务中 upsert，旧锚点不得覆盖新行，相同锚点允许最新派生值；期间输入前进则保留 dirty，失败也不确认。回归：`test_flush_singleflight_dirty_sequence_failure_and_policy`、`test_stats_upsert_rejects_old_anchor_and_uses_one_transaction`。

取消是否传播以捕获的 `CancelledError` 为准，不能只看当前任务的取消计数：子任务或阶段直接传播取消时，该计数仍可为零。此时同样不等待刷盘。回归：`tests/test_pipeline.py` 的 `test_context_flush_does_not_wait_after_propagated_cancellation`。

策略版本为 `context-policy-v1`，基础召回窗 1800 秒、附着窗 10800 秒、同人半衰期 900 秒。announcement 为非零小时率低于 10；active 为小时率至少 60 或连发率至少 0.40，窗口乘 0.75、半衰期乘 0.50、门限乘 1.10；market 为其余小时率至少 20 且连发率至少 0.15，窗口和半衰期乘 1.50、门限乘 0.90；其余 normal 倍率为 1。消息候选严格早于锚点的 `(timestamp,msg_id)`，时间差严格小于召回窗，排除自身与同连发组；头卡未核实且无提醒，活跃时间取卡时间与关联已提交消息最大时间，再按严格附着窗过滤。回归：`test_candidate_direction_boundaries_burst_and_half_life`、`test_policy_constants_and_clamp`。

已提交消息按 `(timestamp,msg_id)` 保留最近 64 条，头卡先按严格窗口过滤再按 `(active_time,source_msg_id,item_id)` 降序保留 12 张，会话缓存 LRU 128；当前批消息全部私有保留。发布只追加到 Q 安装且仍在 LRU 中的同一缓存对象；若该会话缓存已被淘汰，则保留重载标记并在下次 Q 从 DB 重建，避免从空缓存确认残缺历史。完整 frame 先打分再截取运行时消息 8、头卡 4，影子从截取前总体采样；并列顺序为 `(-score,delta_seconds,raw_id)`。节点预计算词面、实体、提及与身份特征；回复精确同源同会话匹配，同人复用 `burst_sender_key` 的 id/name 命名空间，提及忽略广播 token，词面采用 NFKC、ASCII 词与中文二元组，词面/实体二进制余弦按 0.6/0.4 融合。头卡发送者只从同会话头消息取证，卡片标题、要点与引文共用消息提取器。回归：`test_capacity_order_heads_and_stable_top_k`、`test_missing_evidence_rule_signals_and_namespace`、`test_publish_after_lru_eviction_preserves_reload_and_committed_history`。

消息冷读只按有效时间戳与相同容量排序取最近历史，方向和时间窗由每个锚点分别筛选；影子开启时，头卡先查询 ID、头消息 ID 与活跃时间，逐锚点按严格窗口及 `(active_time,source_msg_id,item_id)` 降序选最多 12 张，再仅加载并集的正文、向量与已提交链接。链接按头卡 ID 一次性分组，避免解码时逐卡重扫；不能按整批最大时间裁掉早期锚点的候选。热发布、强制重载与空缓存重建保持相同的有界候选总体和采样结果；非 announcement 窗口即使仅有未终态 raw 输入，也会写出两任务零候选观察。回归：`test_wide_batch_early_anchor_keeps_committed_candidates`、`test_db_capacity_publish_reload_frames_and_samples_are_stable`、`test_head_payloads_limited_to_per_anchor_union_before_decoding`、`test_normal_window_writes_both_zero_candidate_observations`。

影子关闭时 Q 跳过头卡、链接查询及解码，仍读取已提交历史、按失效世代重建会话缓存并记录 `snapshot_epoch`，发布继续核对原快照世代后追加已确认消息。回归：`test_shadow_off_skips_heads_but_preserves_history_epoch_and_publication`。

评分版本 `context-score-v1` 共用 `SCORE_WEIGHTS`，信号顺序为回复、同人衰减、提及、词面实体、余弦、活跃头卡锚点；召回权重为 `0.30/0.10/0.20/0.15/0.20/0.05`，附着为 `0.35/0.10/0.15/0.10/0.20/0.10`。规则缺证据为 0，仅余弦可为 null；向量必须同模型、同维度、有效，头卡优先单条正文向量，缺失才用卡片模板向量并标 `card_fallback`。回归：`test_six_signals_provenance_privacy_and_roundtrip`。

余弦计算同时检查范数乘积和原始商的有限性；极大有限向量导致中间量溢出或任一向量为零时，余弦为 null，来源为 `none`，模型、维度与模板字段全部清空。回归：`test_vector_arithmetic_preserves_valid_cosine_provenance`。

共享嵌入使用完整单条富化正文与 `msg-content-v1`，按实际送嵌文本 SHA-256、模型、维度和模板构成只读批缓存，同正文批内请求一次。空串、纯占位符与无邻居的孤立短句不送嵌；短句有回复、个人提及或近期 raw 邻居才放行。坏数量、空或非有限向量整批拒用，混维及同名模型漂移不自愈，不删旧索引。RAG 在锁外 `before_run` 复制命中到自己的可弹出映射，缺失按既有路径补嵌；不回写共享缓存，不复用 dedup 的标题引文向量。`RagPlugin.core=True`、恢复维护门与实时 run 既有职责不变，锁序继续为核心存储锁在前。回归：`test_full_text_deduplication_and_immutable_lookup`、`test_dimension_baseline_and_mixed_batch_latch`、`test_shared_cache_keeps_scope_and_pending_realtime_contract`。

预嵌入使用模块常量 `PREEMBED_TIMEOUT_SECONDS` 限定整体等待为 5 秒，超时返回无向量的 `unavailable`，分类与生产终态继续；provider 自身超时及重试契约不变，外部取消继续传播。请求返回后先复核句柄与同模型模板的漂移门闩，其他在途请求已锁存混维时，即使本次返回原维度也只给 `dim_mismatch`。回归：`test_pending_embedding_times_out_without_installing_vectors`、`test_context_sidepath_does_not_change_cards_or_notifications`、`test_inflight_embedding_respects_concurrent_dimension_latch`。

存量向量维度集合在连接运行时首次核验后缓存，空集合与混维集合也复用；reset 清空，模型切换或缓存失效世代变化时重新查询，避免每批持存储锁扫描同模型全部向量。每次嵌入响应仍对照维度基线，查询缓存刷新不会解除漂移门闩，同名模型迁移后仍须显式 reset 或重启。回归：`test_stored_dimensions_cached_until_reset_model_or_epoch_change`、`test_cached_stored_dimensions_still_detect_response_drift`。

运行时以实时主连接对象身份隔离，路径仅作配置来源；状态持强引用、boot token、批序、epoch 与活跃句柄。状态软上限 8，仅淘汰无 dirty、无刷盘且无活跃句柄的状态；无法淘汰时保留在途工作并记告警。显式 reset 等待在飞刷盘、作废旧句柄、清窗口和维度基线并撤销自身公告 owner；旧嵌入或 Q 返回后不得安装状态、写库或写影子。`embedding_dim_mismatch` 按 owner 聚合，legacy API 只控制 legacy 原因，最高严重级与最早登记原因决定展示，切换原因保留首次 since；其他 legacy-only 公告仍在内容变化时刷新 since。回归：`test_connection_identity_and_reset_drops_inflight_embedding`、`test_state_soft_limit_protects_dirty_and_active_work`、`test_reason_owners_preserve_since_and_publish_only_visible_changes`。

普通公告首次进入原因聚合时，旧 legacy 原因与新原因共用严重级归一化，保留首次 since 与同级登记顺序，仅可见快照变化产生 SSE 事件；未提升的普通码继续保留原级别字面与内容更新时刷新 since 的行为。回归：`test_legacy_promotion_normalizes_severity_and_preserves_owner_order_and_sse`、`test_legacy_clock_and_aggregate_clock_are_independent`。

影子文件按采集 UTC 日期追加到用户数据目录 `context_shadow/`，只输出白名单哈希、信号、版本与采样元数据。稳定边界哈希含源、会话、对象类型，事件 `obs_key` 另含随机 boot token、批序、任务与记录序号，文件复制可去重而真实重试仍保留。每任务每批预算 64，优先配额依次为零候选 8、双头卡竞争 16、低余弦互补 12、无锚点 8、门下 12，余量并入 regular；层内稳定哈希抽样并赋 `N/k` 权重。零候选是消息级覆盖，不伪造负对。日志无正文、姓名、原始标识或 URL；写失败只旁路告警。回归：`test_sampling_inverse_probability_budget_and_observation_identity`、`test_six_signals_provenance_privacy_and_roundtrip`。

标定严格验证版本、有限数值、信号融合、倍率和有效门限、向量模板、任务组合及零候选字段，任何坏行或冲突均拒绝全部数值建议。相同 obs_key 一致内容只计一次，不同观察保留权重；充分性按唯一标注对计数，零分母永不给数值。按任务、候选与向量来源、模型、维度、模板、评分和策略版本分 cohort，使用 Fraction 精确累计权重并比较目标 TPR，以群倍率/clamp 求基础门限并向下量化四位；放行复核直接使用运行时浮点 `effective_threshold`，边界不足时下调一个量化步长再评估，报告实际加权及分群 TPR。分析模式和规则/卡片回退仅有 observed，只有显式预期模型维度唯一匹配且充分的 msg_content 才可给 recommended；脚本只读，不提供输出路径。回归：`tests/test_calibrate_context_thresholds.py` 的 `test_illegal_or_inconsistent_records_fail_closed`、`test_small_sample_uses_unique_pairs_and_preserves_events`、`test_effective_threshold_clamp_fraction_and_conservative_quantization`、`test_market_float_boundary_rechecks_runtime_tpr`、`test_runtime_tpr_preserves_exact_weight_target_comparison`。

JSON 解码深度超限会转成不回显原值的输入错误，CLI 输出结构化失败报告并退出 2；API 在字符串操作前验证期望模型类型，错误参数不生成数值建议，取消和退出控制异常继续传播。回归：`test_cli_invalid_json_reports_structured_failure_without_traceback`、`test_invalid_parameters_are_errors`、`test_calibration_does_not_swallow_control_exceptions`。

顺序回放显式覆盖嵌入端点、模型和环境密钥为空，影子关闭、两门限为 -1，在供应商装配前核对生效非密钥配置；不要求系统密钥环返回的 embed key 为空，不全局禁用角色凭据解析。例间清两张扩展表并在 finally 按当前主连接 reset，父进程逐值核对冻结设置。报告独立的 `card_evidence` 与 cases 同序，按 `card-projection-v1` 对确定性业务列与排序去重成员集合取摘要，保留 TEXT 字面与数据库整数，排除随机卡片 ID 和创建时间，重复摘要保留；不向逐例评分字典加字段。回归：`test_worker_embedding_validation_accepts_keyring_credentials`、`test_card_projection_retains_types_text_and_duplicate_digests`、`test_case_finally_resets_context_even_on_failure`。

运行时 reset 也在 worker 授权边界内，未经授权的逐例调用不能撤销生产连接的缓存或公告。父入口拒绝缺失、乱序或非法摘要证据，并按值和类型核对冻结配置；假密钥环与虚构 dotenv 同时含嵌入配置时，显式禁用仍阻止嵌入调用。回归：`test_live_singleton_is_untouched_and_worker_direct_call_is_rejected`、`test_parent_requires_frozen_values_and_native_evidence`、`test_worker_disables_embedding_with_fake_keyring_and_dotenv`。

### 事件循环与 uvicorn 启动

- SSE client 与 uvicorn 共享同一个 `asyncio` 事件循环（无 worker 进程）。
- `Server(config).serve()` 被直接调用——注意 `reload=True` 在该路径下是 no-op（reload 只经 `uvicorn.run()` 的 supervisor 路径生效），故不配置。回归位置：`briefdesk/main.py` 的 `server.serve()` 调用点（无独立测试）。

### 运行时与优雅关闭

- 优雅关闭：Ctrl+C handler（经 `_install_signal_handlers`）先调 `signal_shutdown()` 结束所有 `/api/stream` SSE 流（它们是长驻 ASGI task，不结束会让 uvicorn 优雅退出永远等待），再置 `server.should_exit`。
- handler 只做这两件事，全部清理在 `_run()` 的唯一 `finally` 里；`try` 自 `apply_pending_restore` 起——启动段全程纳入唯一清理点，`PLUGINS_REQUIRED` 失败等启动期异常同样必达清理，否则 aiosqlite 非 daemon worker 线程令解释器退出挂死。
- 清理顺序：`_reap_task(server_task)` → `_reap_task(initial_sync_task)`（cancel + shield 限时等待，幂等）→ `teardown_all` → `close_db` → `_cancel_pending_tasks`。
  - `close_db` 入口置 `_db_closed` 终态门闩：此后 `get_db`/`get_embed_db` 抛 `RuntimeError` 拒绝重建——兜底期残余任务复活连接会令退出挂死。
- `timeout_graceful_shutdown=5` 是卡住任务的兜底。
- **Gotcha**：uvicorn 的 `serve()` 启动时经 `capture_signals()` 安装自己的 `handle_exit`，会覆盖此前注册的 handler——所以 `_install_signal_handlers` 必须在 `server.started` 为真**之后**运行，否则 Ctrl+C 永不调用 `signal_shutdown()`，SSE 流会拖到 5s 超时被强制取消。
- 回归位置：`tests/test_main_lifecycle.py` 的 `TestMainRunCleanupOnSetupFailure` / `TestMainRunServerStartFailure`（启动期失败仍必达清理）。

### 去重管线

- 去重内存缓存由 dedup 插件的 `setup` 预热（在 `PluginManager.setup_all()` 内、HTTP 服务器与消息源启动之前——全量历史加载 + 缺失向量补齐）；`check_dedup` 内的惰性 `ensure_cache` 保留为首次使用兜底。实例 `DedupEngine` 归 `DedupPlugin` 所有。
- 嵌入去重（`EMBED_API_BASE` 已设置时）：余弦预筛（fallback 阈值召回，分 normal/weak 两档）为主通道；嵌入整体不可用时字符重叠仍是兜底通道，余弦零候选时它还是单候选兜底（例：余弦略低于阈值但标题逐字相同的真实重复，由重叠兜底兜回）。向量持久化在 `item_embeddings`，重启不必重嵌历史。
- 逐级降级：缓存加载失败 → 整个进程退回字符重叠；单条查询嵌入失败 → 该次判重退回；批级 `preembed_batch` 失败 → 整批退回字符重叠；无向量的条目跳过余弦候选（下次重启由 `_ensure_cache` 的缺失向量检查补嵌）。
- 嵌入预计算（`ensure_cache` / `preembed_batch`）与向量落库（`flush_pending_embeddings`）全部在 `_storage_lock` **之外**；锁内只剩判重判定与 DB 写。
- **存储锁内禁止远程嵌入**：`check_dedup` 的 q_emb 缺失一律降级字符重叠通道；`ensure_cache` 懒加载兜底仅限「进程首个批次」的一次性场景（生产由 dedup 插件 setup 预热覆盖，不会在锁内触发）。回归位置：`tests/test_dedup.py` 的 `TestLockEmbedFallback`。

### 去重判定的出口与候选选取

- **判定出口成对：`_hit` / `_miss`**。`_hit` 是五条命中路径（图片短路/哈希短路/weak 全员一致/同文本短路/加权多数票）的唯一出口，令「判 SAME 却漏调 merge_source_group」在结构上不可能发生。
  - `_miss(compared, note)` 是「确实比较过但判不重复」的唯一出口，带候选快照供 benchmark 记录负例。
  - 两者各打**恰好一行 INFO**（`note` 说明判定依据，含候选标题/分数/票面摘要，见 `_vote_digest`），逐条候选与逐票明细一律 DEBUG——默认级别上「有候选却看不到判定结果」是最难排查的组合，成对的单行出口把它消掉，同时守住 logger 模块「INFO 只保留阶段与汇总行」的约定。
- `_miss` 必须收参而非固定取 `candidates[0]`：strong 候选判 DIFFERENT 且无其余候选那条路径上候选列表已被 `remove` 清空，取 `candidates[0]` 会 IndexError，取成别的条目则不报错但负例记到另一条上。
- **无候选（未发生比较）不走 `_miss`**，由 `check_dedup` 返回裸 `DedupResult(is_duplicate=False)`（无快照）——这个区分正是观察型插件筛「发生了实际比较」的依据。
- **候选选取的两处纪律**（`_select_candidates`）：
  - ① 字符重叠全缓存扫描（`_best_overlap_candidate`，O(n)）每次判重最多做一次——兜底采纳与无候选诊断共用同一个结果；「无候选」是每条不重复消息的常规路径，算两遍不会有任何可观测的错误、只白烧一倍 CPU，故靠 `test_no_candidates_logs_diagnosis` 的调用计数钉住。
  - ② 无候选诊断区分三种成因：`cosine top-1=… < fallback`、`overlap top-1=… < 阈值`、`overlap 全零（缓存 N 条无共同字符）`/`缓存为空`——后两者都让 `_best_overlap_candidate` 返回 None（它要求分数严格 > 0），混为一谈会把排查引向「缓存没预热」的错误方向。
- **`add_to_cache` 的向量登记对新建/更新同口径**：两条分支（新建条目、同 id 幂等更新）先合流到同一个 `target`，再统一做一次「`embedding` 非空且 `_embed_cache_ok` → 写 embedding + 追加 `_pending_embeds`」。
  - 更新分支只在并发/唯一键冲突重试路径上走到，漏登记的后果是该条永远不落库向量、重启后才由 `_ensure_cache` 补齐，期间静默不参与余弦候选。
- **已知限制（跨群判重 × 会话停用）**：卡片只有一个原始会话（`items.session_id`），后续来源仅以群名并入 `source_group`。`_items_where` 按原始会话的 `enabled` 过滤，因此「A 群产生卡片 → 停用 A → 启用中的 B 群转发同一消息」时判重命中并合并进 A 的卡，卡片对用户不可见。数据不丢，重新启用 A 即可见。根治需引入 `item_sources` 来源表并配套 schema 迁移入口，另行立项；立项前的本地探测未发现受影响行。

### 去重维度漂移与向量重建

- **维度不一致不自愈**：`load_embeddings` 按模型名取向量，模型名不变而维度变了（代理换实现 / 供应商原地升级 / 改维度参数）时旧向量每次重启都照样读出、`missing` 为空、永不重嵌 → 该进程判重全程退化为字符重叠。
- 告警文案因此显式写明「需重建 `item_embeddings` 向量」——只打一次的 WARNING 若读起来像瞬态抖动就会被放过去。
- 自动重建（检测维度变化即丢弃旧向量全量重嵌）未实现：检测点在锁外的 `_ensure_cache`，而可观察到不一致的 `_select_candidates` 在锁内且禁远程嵌入；且触发一次等于全历史重嵌，成本与用户显式改 `EMBED_MODEL` 等价，不宜静默发生。
- 换模型/换维度的人工步骤收口在 `scripts/migrate_embed_model.py`：
  - `--check` 只读盘点向量分组；`--execute` 前置校验（目标模型已知、端点探测、库内分组核对——一切已一致时拒绝执行防误清）后在线备份库文件（SQLite 备份 API 单文件一致快照）再清空向量表。
  - 重启后去重向量按新模型全量重嵌；rag 向量默认窗口回填只覆盖近 7 天、需临时 `RAG_BACKFILL_DAYS=-1` 全量回填（脚本收尾有提示）。应用停机窗口内人工执行，脚本只做校验与准备、不自动改配置。回归位置：`scripts/migrate_embed_model.py` 与 `tests/test_migrate_embed_model.py`（脚本解析面）；维度漂移本身不自愈、无自动化守卫，告警文案与降级分支由 `tests/test_dedup.py` 的 `DegradedChannelLogGateTest::test_dim_mismatch_warns_once_then_debug` 钉住。

### 管道并行与锁

- 批分类全量并行（`asyncio.create_task`，一批一个 task，锁外执行 enrich + 孤立短句分流 + classify）；`_split_batches` 按 `(source, session_id)` 切批，各会话消费者经跨调用传递屏障 `_session_commit_tails` 仅串行同会话的 `before_run → _storage_lock（dedup + _mark_skipped + post_insert）→ after_run`，跨会话互不阻塞。回归：`tests/test_pipeline.py` 的 `TestSessionOrderedCommit`。
- server 写路径共用同一把锁（类别 CRUD 全端点、api_verify、batch 非 delete 分支、sessions toggle），见「核心模块」server 行。
- **锁内判官的耗时有界**：dedup 判票/strong 与 merge 判官均传 `max_retries=0`（关掉 SDK 默认 2 次重试）且 `timeout` 同时约束信号量排队与请求本身，单次判官最坏锁内持有 ≈ 2×45s；`summarize_title` 在生成通道未激活的锁内旧路径也传 `max_retries=0`。
- 启用会话过滤、已处理过滤与 raw_messages 落库统一在 pipeline 入口（`process_all_batches`）完成，每批实时查询（无缓存）；`RealtimeListener.invalidate_session_cache()` 保留为 no-op 兼容调用。
- `SourceRuntime.refresh_sessions()` 返回 `list[SessionInfo]` 由应用层（main 的 `_refresh_all`）统一写库；`fetch_history(enabled_sessions)` 的启用会话由 `poll_cycle` 查询传入（源不触碰 DB）。回归位置：`tests/test_pipeline.py` 的 `TestRawInsertHoldsStorageLock`。

### 角色通道与两级并发预算

结论：通道层只在角色被配置激活时存在，且二级失败必须归还一级许可，否则全局预算会逐次静默变小。

- **缓存键是 (role, limit)**：同一端点/角色在不同上限下不能共用一个信号量；配置改动后上限变化自然换键，旧实例不再被取用。`close_clients` 清空两级缓存——信号量绑定创建它的事件循环，teardown 后重建插件会起新循环。
- **固定取得顺序（先全局后通道）与反序释放**：颠倒顺序时两个不同角色的请求可能各持一层互相等待。只有真正的 acquire 成功才 release；没拿到就 release 会凭空放大信号量，并发预算静默变宽且不报错。
- **共享排队期限、请求完整 timeout**：第二级不能重新拿一份完整 timeout，否则锁内判官最坏持有时长翻倍（本仓用短 timeout 限制锁内最坏持有，见「管道并行与锁」）。排队的 deadline 用 monotonic 计算，请求阶段仍用调用方给的 timeout。
- **失败必须还许可**：二级超时/取消、SDK 异常都走 `finally`；取消继续向上抛，不吞成成功。回归位置：`tests/test_ai_channel_budget.py` 的 `TestFailureReleases` 与 `TestAcquisitionOrder`；发送边界回归见 `tests/test_ai_client.py` 的 `TestChatSemaphoreWait`。
- **预算边界**：这些许可只在当前 Python 进程内生效，不跨服务进程/基准子进程/外部模型服务；`AI_MAX_CONCURRENCY` 是全局总量，角色层只是在其之下再加一道上限。

### 合并重拟标题的锁外补写

结论：生成通道激活时，merge 的标题重拟在 `after_run` 锁外完成——锁外取标题、持 `storage_lock` 单语句改 title、按最终 title+quote 补嵌、全字段覆盖缓存；未配置生成通道时保持原锁内路径。

- **激活门控**：`ai_roles.resolve_role(config, ai_ports.ROLE_GEN).active` 为真才把标题待办交给 `after_run`（`BatchContext.title_rewrite_queue`）；没配任何 `AI_GEN_*` 时 `merge.run` 仍即时调用 `summarize_title`，行为逐字不变。
- **固定顺序**：`after_run` 先锁外 `summarize_title`，再持 `storage_lock` 调 `update_item_title`（单语句 UPDATE，WHERE 同时核对 title、key_info、source_quote、image_urls 与 is_verified=0 的整行快照，防并发合并、忽略或核实后用旧标题覆盖新内容）→ 锁内 `invalidate_negcache` 与 `add_to_cache`（最终标题）→ 按最终 title+quote `embed_texts` → `add_to_cache` 全字段覆盖带向量。`summarize_title` 返回 None 保持旧标题并照常补嵌；快照不匹配或条目已删则跳过，不复活。
- **为什么**：存储锁内不得等待慢生成；存储锁只保留判官 chat 的原有有界网络调用。
- **回滚**：清掉生成通道配置即回到锁内旧路径；不要以放宽 `timeout` 或去掉 `max_retries=0` 的方式规避锁内耗时。
- **回归**：`tests/test_pipeline.py` 的 `test_gen_channel_active_defers_title_to_after_run`、`test_gen_channel_inactive_rewrites_title_in_run`、`test_after_run_title_rewrite_is_under_lock_and_feeds_final_title_to_embedding`、`test_after_run_title_none_keeps_old_title`、`test_after_run_title_stale_snapshot_does_not_override`、`test_after_run_title_rewrite_skips_deleted_item`、`test_after_run_title_rewrite_deleted_during_summary_not_resurrected`、`test_after_run_title_rewrite_without_dedup_service`；`tests/test_db.py` 的 `test_update_item_title_is_single_statement_and_snapshot_guarded`。

### 图片与 OCR

- 图片流：SSE `[图片]` / REST `localType=3` 消息保留 → `normalize` 提取相对媒体路径 → 源客户端 `download_media()` 取字节（直带鉴权、不过本地代理）→ OCR（`ocr_images_bytes`）识别 → OCR 文本经 `mask_content` 脱敏后以 `[OCR]` 块替换 content。
- 无文字图片（`RapidOCRError`）在 `plugins/ocr/engine.py` 视为空结果；下载失败（`MediaError`）与识别异常在 ocr 阶段插件（`plugins/ocr/plugin.py`）只跳过该条 OCR、不拖垮批次（失败消息以原文入库）。
- `/api/media/:source/:path` 代理仍为前端保留（浏览器无法携带源 token）；响应类型按魔数嗅探白名单放行内联（png/jpeg/gif/webp/bmp），其余强制 attachment 下载（伪装 SVG/HTML 的 XSS 面封死）。回归位置：`tests/test_ocr.py` 的 `TestOcrImageBytes`（单图语义）、`TestOcrImagesBytesPerImageTolerance` 与 `OcrPartialDownloadFailureTest`（单张失败不拖垮批次）、`TestOcrPluginVisionStash`（vision 暂存）。

### vision 路由与占位符屏蔽

- OCR 未启用（enrich 槽位为空）时，纯占位符图片消息（`image_urls` 非空且 content 整条仅由方括号片段构成——`PLACEHOLDER_ONLY_RE`（单源定义于 masking）多片段正则，`[图片][图片]` 等拼接同样命中）在 pipeline 入口被直接屏蔽：不落 raw、不进分类、不标记 processed。
  - 但这些消息钉窗机制看不到、水位照常推进，重新启用 OCR 并不会自动重拉，需重新停用/启用会话（清水位触发回填）或 `BACKFILL_HOURS=-1` 全量回填才能找回。
  - **图片+文字混合消息**（qqflow-server 存在：`localType=3` + `mediaId` 非空且 content 为真实文字）不受影响——文字仍有信息价值，照常处理；屏蔽判定用 `PLACEHOLDER_ONLY_RE`（与源侧 normalize 占位符语义一致）而非 `image_urls` 非空，避免误伤混合消息。
- **vision 路由（`AI_VISION_ENABLED`）**：含图消息按模型能力二选一——纯文本模型维持「OCR 文本」路径（默认，关闭即字节级现状）；视觉模型走「OCR 文本 + 图片直读」。
  - 数据通路是**单次下载、批内复用**：enrich 下载字节后归一化暂存 `BatchContext.vision_images`，classify 构建多模态 parts，协议零改动（`chat` 透传）。
- 三个 gotcha：
  - ① **vision 依赖 ocr 插件**——enrich 槽为空时纯占位符图片被入口过滤、混合消息拿不到图片字节，pipeline 置 `vision_without_ocr` 公告提示。
  - ② **图片逐批重下载、无缓存**（上游 media 有过期/清理风险，`MediaError` → 该条纯文本降级），批内字节随 `BatchContext` 生命周期即弃，内存上界 ≈ 批大小 × 附图上限 × 归一化后体积（约 16MB/回填批）。
  - ③ **`_use_json_object` 与图片共存**按模型名独立判定——ollama json 模式兼容图片、deepseek 文本模型不会开 vision；若某端点拒绝该组合属请求级失败，触发同批纯文本降级重试（解析失败/length 拆半等**内容级**失败不触发）。
- **dedup/merge 刻意不接入视觉输入**：dedup 已有图片短路+哈希短路+文本三通道（候选端是库内历史条目，跨源图片需另修下载管线，成本不成比例）；merge 在 `_storage_lock` 内运行禁网络、且其输入正是 classify 产出（间接受益）；「灰区定向附图判重」（两侧有图且文本相似度落灰区时才附图，候选端图经 `status.get_source_client` 下载）留作二期方向。回归位置：`tests/test_pipeline.py` 的 `TestImageFilterWhenNoEnrich` 与 `tests/test_ocr.py` 的 `TestOcrPluginVisionStash`。

### 实时推送与前端联动

- 前端实时更新走进程内 pub/sub（`realtime.py`）→ `/api/stream` SSE，每个订阅者一条队列（maxsize 32，drop-if-full；丢弃事件累计于 `_dropped_count`，`get_dropped_count()` 只读诊断口）。
- 事件按名分型：`items_updated`（列表刷新/同步完成）、`announcements_updated`（公告增删，携快照；前端 `renderAnnouncements` 渲染到 `#announcements`，× 仅本会话隐藏）与 `sync_progress`。
  - `sync_progress` 是**同步进度，并入状态指示器胶囊**——新增消息数含处理中：pipe 入口 `note_sync_batch_start` 计数、每批完成 `note_sync_batch_done` 递减、pending 归零置 done；快照同时经 `/api/status` 的 `syncProgress` 下发。
  - 前端 `renderSyncProgress` 渲染到 `#status-indicator`：处理中仅显示「＋N 条新消息 · 处理中 M」（源状态文本隐藏、连接圆点保留），收尾「✓ 已同步 N 条」约 3s 后经 `restoreStatusTextAfterProgress` 用 `lastStatusInfo` 恢复源状态文案；`updateStatus` 在进度非空闲（`syncProgressPhase`）时不覆盖进度文本；刷新中途由 `restoreSyncProgress` 恢复。回归位置：`tests/test_sync_progress.py` 的 `TestRealtimePublishEvent` / `TestRealtimeDropCounter`。

### 日志与配置

- 数据库路径统一经 `config.db_path` 读取（`db.get_db()` 直读；`experiments/dedup_compare.py` 等实验脚本通过给 `config.db_path` 赋值指向临时库）。
- 日志体系：格式/级别/uvicorn 统一见 `briefdesk/logger.py` 行；`uvicorn.Config(log_config=None)` 必须与 `setup_logging()` 的 uvicorn logger 清理配合，否则启动阶段 dictConfig 会重新挂回 uvicorn 自带 handler（无时间戳、propagate=False）。
- **日志行格式与来源列**（跨模块契约，新增日志按此写）：行格式为 `时间戳 LEVEL: 来源 message`。
  - 「来源」由 `logger.short_logger_name()` 从真实 logger 名派生：剥掉 `briefdesk.`/`plugins.` 两段公共前缀（每行重复且零信息量）、按 `_NAME_ALIASES` 把 `weflow_legacy` 归一为源名形态 `weflow-legacy`（模块名用下划线、插件名/`sessions.source`/`poll_cycle` 的 `[%s]` 用连字符，不归一则按源名 grep 会漏一半）、再 `ljust(_NAME_WIDTH=26)` 定宽补齐。
  - 列宽取**建了 logger 的模块**中最长短名 `server.routes_settings_env`——没建 logger 的模块其名字永远不进该列，不参与定宽；该值随**建了 logger 的模块集合**变化，由 `tests/test_log_redaction.py` 的 `ShortLoggerNameTest` 从真实包树枚举兜住（列宽不足即红）；超宽不截断，只让该行消息起点右移。第三方 logger（uvicorn/httpx/PIL）原样保留。
  - 只改**显示**：真实 `record.name` 不变——大量 `assertLogs("briefdesk.plugins.<pkg>.<mod>")` 依赖它，`briefdesk.*` 也要能整树设级别。
  - **消息体内不得重复写源名**（来源已独占一列）。唯一例外是 logger 名本身不含源的通用模块（`poll_cycle`/`pipeline`/`main` 代某个源干活），以 `[%s]` 传入源名作前缀。会话级明细行的行首（`  [3/12] 群名: `）由 `sources_base.session_log_prefix()` 单源提供，三个轮询器共用（原为 15 处 f-string 各自拼接）。
  - **调用风格恒为 %-惰性**（`logger.info("... %s", x)`，禁 f-string/`+`/`.format()`）：被级别过滤掉的行不付格式化代价，且同一条日志在不同参数下仍是同一个可 grep 的模板。由 ruff `G`（flake8-logging-format）+ `LOG` 规则组把关（见 `pyproject.toml` 的 `[tool.ruff.lint] extend-select`），G004 回归会直接红门禁。
  - 守卫测试：`tests/test_log_redaction.py::ShortLoggerNameTest`（前缀剥离/别名归一/第三方不动/列宽足够/格式串不退回 `%(name)s`）。
- **访问日志脱敏**：uvicorn.access 请求行重建前经 `logger.redact_query_string` 按参数键名掩码疑似密钥查询参数。
  - 键名按 `[_-]` 分段任一段命中 token/key/secret/auth/sig(n)/password 等敏感词、或去分隔符整名以后缀命中——覆盖 `auth_token`/`session_token`/`secret_key`/`AccessToken` 等复合与 CamelCase 变体，且不误伤 `keyword`/`tokenizer`。
  - 命中替换为 `***`。weflow-legacy SSE 长连接按上游文档以 `?access_token=` 携带令牌（与 Bearer 头同时携带），本进程侧由该掩码兜底；httpx 调试日志已压制 WARNING 之下，不输出请求 URL。
  - 掩码是 DEBUG 放出访问日志时的兜底（默认级别下访问日志根本不输出，见下条），两者叠加而非互替——**不要因为默认静默就删掉掩码**。守卫测试：`tests/test_log_redaction.py`。
- **访问日志的级别门**（`uvicorn.access` 仅 DEBUG/TRACE 输出，判据单源 `logger.access_log_enabled()`）：
  - **为什么默认关**：访问日志是 uvicorn 硬编码的 INFO 级记录，而本项目是单用户本机服务——`server/middleware.py` 的 Host 白名单只放 `localhost`/`127.0.0.1`/`::1`，请求行里 client_addr 恒为本机、状态码绝大多数 200，三个字段两个是常量。前端有 `setInterval(fetchData, ≥30s)` 轮询与逐卡片 `/api/media/...` 懒加载，逐请求刷屏会把同步/去重/分类/OCR 等真正的业务行冲散。4xx/5xx 的排障出口另有其人（中间件的 400/403 自己记、应用异常走 `uvicorn.error`、业务链路有各层 logger），access log 的增量信息只有「请求确实到了」。
  - **两道防线，都要留**：① `main.py` 传 `uvicorn.Config(access_log=access_log_enabled())`——为 False 时 uvicorn 清空 `uvicorn.access` 的 handler 并置 `propagate=False`，协议层按 `hasHandlers()` 取假，连 `LogRecord` 都不构造（逐请求零开销）；② `setup_logging()` 给该 logger 挂 `_AccessLogGate` filter。留 ② 的理由：`setup_logging()` 里的 uvicorn logger 循环**无条件**把 `propagate` 重置为 True，任何在 `Config` 之后再次调用它的路径（测试、未来的重配）都会把 ① 关掉的访问日志复活；直接用 `uvicorn` CLI 起服务也绕过 ①。filter 挂在 **logger 上而非 handler 上**，故不随 `handlers.clear()` 消失。
  - **级别现取**：`_AccessLogGate.filter` 每条记录都问一次 `access_log_enabled()`，不在构造时固化——否则 `setup_logging` 与 `uvicorn.Config` 的调用先后会决定行为。
  - 格式化逻辑（状态短语还原 + 着色 + 查询参数掩码）**原样保留**，DEBUG 放行时照常生效；这是级别门，不是格式改动。
  - 守卫测试：`tests/test_log_access_gate.py`（级别映射含 TRACE/`WARN` 别名、闸门按级别放行且不按状态码放行、重复 setup 不叠加 filter、`handlers.clear()` 后仍生效、INFO 静默但 `uvicorn.error`/业务 logger 照常、以及钉住 uvicorn `access_log=False` 外部契约与 main.py 接线的防回归断言）。

### 启动期上游连接竞态

- briefdesk 启动即发起「首轮回填（REST）+ SSE 首连」，若上游（qqflow-server / WeFlow）TCP 尚未监听，REST 侧由 `with_connect_retry` 短退避自愈（3 次尝试、2 次等待 ≈0.5s/1s，耗尽仍写 lastError；判定顺 `__cause__`，故上游 SDK 的传输失败包装不影响它）；SSE 侧由监听器退避重连自愈。
- 上游就绪慢于重试窗口时仍会记一次 lastError——彻底消除需「启动回填前置探活」（暂未实施）。回归位置：`tests/test_client_retry.py` 的 `TestWithConnectRetry`。

### `/health` 的标量阶段不含身份 → 「服务端就绪」≠「我的账号就绪」

- 两个上游的 `/health` 都只下发**标量** `account` 阶段（`unregistered|indexing|ready|error`），**刻意**不含账号身份：该端点免鉴权，列出账号等于允许任何本机调用方枚举有哪些账号。同时两个上游都**强制单账号绑定**（内存索引无账号维度）。两者相乘就有了这个坑：服务端绑着**别人的**账号时，`/health` 一样报 `ready`——只看阶段就短路，等于把他人的消息静默当自己的入库，全程无告警。
- 因此 `ensure_ready` 的短路前置一道**身份闸门**，双层判定：
  - ① 快路——从鉴权的 `GET /api/v1/accounts` 取绑定账号比对配置（`_check_bound_identity`）。
  - ② 兜底——明细取不到（401/抖动）时**不硬失败**，照常走注册，由上游的 `account_conflict` 定夺。兜底之所以可靠：两个上游的注册决策顺序都是「参数 → 幂等/占用守卫 → 路径解析 → 密钥校验」，**占用检查在密钥校验之前**，所以 `already_ready`/`in_progress` 证明是同一账号、`account_conflict` 证明是别的账号，与本地密钥对不对无关。
- 判定绑定方一律**排除 `awaiting_key`**（与上游 `bound_account()` 的负向判据一致），而非正向枚举 `indexing/ready/error`：上游若新增状态值，负向写法默认判「已占用」，是保守的那一侧。weflow 的明细还会把启动扫描发现但未注册的账号合成进来（`state=awaiting_key`），那些不代表绑定。
- 不符抛 `*AccountMismatchError(SourceError)`，**刻意不继承 `*NotReadyError`**——后者是启动期瞬态、poller/runtime 会静默跳过本轮；不符是稳态故障（要人改配置或注销占用方），必须冒泡到 lastError。SSE 自愈块（`ensure_ready(force=True)`）也为它单开一个 `except ... : raise`，绕过「自愈尽力而为」的宽口兜底：继续读流就是在收他人的消息。
- **不做自动接管/注销**：占用期的探测碰不到密钥校验（冲突判定在前），所以「先探测再注销」拿不到「本地密钥是对的」这个前提，等于用不可逆操作换无法验证的假设。注销留作运维动作。
- 两源错钥的**可知时机**不同，别误以为是实现不一致：weflow 的 WCDB 有逐页 HMAC，`start_account` 内 `verify_page1` 能同步判错 → HTTP 400；SQLCipher 无等价的轻量页校验，qqflow 只能校验密钥**格式**（16 字节可打印 ASCII），真解密推迟到后台建索引 → 数分钟后异步转 `error`。各自都是在「能真正知道」的最早时刻报错。故格式合法但错的密钥在 qqflow 侧会先返回 `accepted`。回归位置：`tests/test_sdk_base.py` 的 `test_identity_mismatch_propagates_instead_of_falling_back` 与 `test_accounts_unavailable_falls_through_to_register`。

### 别名注册表 fail-closed 且不自动换盐

注册表不可用时出站直接失败，不重建、不换盐、不退回真名——三条捷径各自对应一种「看起来恢复了」的静默泄漏。

- **不自动换盐**：盐缺失或损坏时重建注册表等于让历史别名永久失效（同一身份换一个化名），而模型侧无从得知这次换名，历史别名在还原时只会被当成未知 token 保留。损坏、版本不支持、盐缺失一律抛 `PseudonymRegistryError`；只有「文件不存在」这一种状态允许在锁内新建初始表，读失败与解码失败都不算「不存在」。
- **不退回真名**：准备失败在分类侧整批进 failed 回填，在 RAG 侧让这次回答的请求根本不发生；既不发送明文也不重试明文——把失败降级成真名等于用一次故障换一次出境。
- **加锁失败与写盘失败同样算失败**：跨进程锁超时说明另一个写者卡住，此时继续写盘或出站都可能让两个进程为同一身份发出不同别名；替换前失败保留旧文件，POSIX 替换后的目录同步失败可能让新文件已可见，但仍拒绝出站、不发布新别名（回归：`test_atomic_write_directory_fsync_failure_is_write_error`）。
- 回归：`tests/test_pseudonym.py` 的 `test_corrupt_salt_never_auto_rotates`、`test_replace_failure_keeps_old_map_and_prevents_send`、`test_lock_contention_fails_closed`；分类侧见 `tests/test_classify.py` 的 `test_prepare_failure_fails_batch_without_sending`，RAG 侧见 `tests/test_rag_plugin.py` 的 `test_prepare_failure_skips_answer_request`。

### RAG 派生索引的回滚前提：投影读取器 + 追加列

`rag_chunks` 的读取必须先过字段投影，回滚也只有保留这两样才成立——只做一半会在启动后立刻 `TypeError`。

- **为什么必须投影**：`SELECT c.*` 的列集合随表结构变化，`ChunkRow(**dict(row))` 在表多一列时直接 `TypeError`；投影按 dataclass 字段取值，旧 shape（列少，取默认值）与新 shape（列多，多余列丢弃）都能读。
- **回滚必须同时保留追加列**：直接退到更早的基线会重新假设「列恰好等于 dataclass 字段」，库里的 `sender_id` 会让关键词检索腿在读取时抛 `TypeError`（旧代码的 `ChunkRow(**row)` 遇新列直接失败）；向量腿不依赖该读取器，但 FTS 腿的读取失败会中止整次 `retrieve`、不会自动只返回已算好的向量命中，因此两条腿实际都不可用。保留投影读取器的版本两条腿都不受影响。
- **回填只填空串**：非空值可能是回填之后原始消息被删除、现在查不到的那一份，覆盖等于用「现在没有」擦掉「当时有」。
- 回归：`tests/test_rag_plugin.py` 的 `test_rollback_reader_ignores_unknown_columns`、`test_sender_id_migration_is_idempotent`、`test_upsert_identity_rules`、`test_fts_and_vector_share_sender_id`。

### quote 先还原再走字面漂移守卫

`quote` 必须在字面漂移守卫之前还原成真名，顺序反了会让守卫拿别名与原文逐字比对，把正常条目判成索引漂移。

- **机制**：sysb 解析出条目后先 `NameContext.restore(quote)`，再做 `_char_quote_verdict` 的字面包含率比较与语义复核；守卫的比对基准是全批原文（真名），带别名的引文会凭空掉字符。
- **失败模式**：顺序反了不报错，表现是多消息批被整条判「quote 与内容不对齐」进重试，重试仍带别名，形成空转；单条批没有「标到别人头上」的对象，这类漂移反而发现不了。
- **还原失败不阻断守卫**：抄错形态的别名原样保留、只计一次失败，守卫照常按真名基准工作，不因还原问题改判。
- 回归：`tests/test_classify.py` 的 `test_quote_and_key_alias_restored_at_parse` 锚定「还原发生在解析阶段」，`tests/test_classify_alignment_guard.py` 锚定漂移判定本身；先后顺序没有单独的自动化守卫，改动这段时按源码注释的契约复核。

### 冒烟命令的进程所有权（scripts/smoke_process.py）

`wheel_smoke.py` 的全部外部命令（构建、建 venv、pip、探测、runner）与长驻应用都经 `SmokeCommands` 执行：许可包装进程 + **文件日志** + **原子状态文件**（`exit` / `error` 两态；文件存在但 JSON/schema 非法立即失败，缺失才按总期限等待）。为什么不用管道捕获：Windows 上 `subprocess.run(timeout)` 杀掉直接子进程后再读管道，孙进程若继承了管道写端，读取会挂到孙进程退出——冒烟进程树（console script → 应用 → 基准 runner）层层嵌套，一处挂住就拖死整个 job。

- **Windows**：包装进程被指进 `KILL_ON_JOB_CLOSE` 的 Job，句柄取自 `Popen` **持有的**进程句柄（不按 PID 重新 `OpenProcess`——句柄已退出、PID 被复用时会把无关进程指进 Job）；清理先 `TerminateJobObject` 再等 `ActiveProcesses` 归零，最后关句柄并回收包装进程，确认计数之前不关句柄（关了就没有内核兜底的依据）。
  - **归零确认才算清理成功**：查询失败（`None`）与等待超时都不算归零，按清理失败上抛（`close_all` 聚合），不静默放过。嵌套 Job 被 runner 拒绝时显式失败，不绕开其管理。父进程硬死时由内核兜底。
- **唯一规范顺序**（`run()` 与 `start_app()` 共用）：`_spawn_wrapper`（写 PENDING → Popen → 记组号，**不放行**）→ 立即 `proc.poll()`（此时还没放行，已退出只可能是 wrapper 自身启动失败 → 报「包装进程提前退出」并清理，不得当成命令完成，也不得报成嵌套 Job 被拒）→ `_assign_to_job` → `_release`（写 GO）。
  - **纳管成功后才释放许可**：反过来写会让慢启动的实际命令（pip / venv / runner）在 `AssignProcessToJobObject` 之前就创建，它和它的后代全部落在 Job 外，内核兜底整体旁路——`ActiveProcesses` 计数抓不到这种错序（只有 wrapper 在内也满足 ≥1），断言必须**按实际命令的 PID** 查（`_process_in_job`，测试用哨兵文件取 PID）。纳管失败路径保持 PENDING，实际命令永不启动。
- **命令成败只以状态文件为事实**：放行后不得用 wrapper 的退出码反推命令失败——发布完成状态后 wrapper 被 `TerminateJobObject` 收尾是正常路径（`_cleanup` 对此先等 `_WRAPPER_EXIT_GRACE` 让它自然退出，超时才升级），而「句柄已回收」导致的纳管失败也与 runner 是否允许嵌套 Job 无关。误用反推会让 CI 随机假红并把排查引向错误方向。回归：`tests/test_smoke_process.py` 的 `TestSpawnReleaseOrdering`。
- **POSIX**：包装进程以 `start_new_session` 成为组长，实际命令与正常后代继承进程组；先对组发 SIGTERM、宽限后最后一次 SIGKILL，之后才回收。这是**脚本级**所有权，不承诺父进程被 SIGKILL 后仍能执行清理——不要当作 Windows Job 的等价物。
- **收尾顺序**：全部所属进程确认退出 → 才做最终检查（真实用户目录前后快照、site-packages 无产物）→ 成功才删临时目录。任何失败（含意外异常与超时）都保留现场并打印路径；成功路径的目录清理失败也算不通过。
  - 现场保留覆盖**任意 `BaseException`**（脚本自身的 `ValueError`/`AttributeError`、`KeyboardInterrupt` 与 `TimeoutError`/`OSError`/`SubprocessError` 同等对待），并按原类型继续传播以保留 traceback 与中断语义；「冒烟通过」只在 finally 的现场删除成功后打印——非成功路径绝不出现通过文案。回归：`tests/test_wheel_smoke_isolation.py` 的异常参数化用例。
- **路径探针只导入 `briefdesk.paths`**（模块常量 `RUNTIME_DIR_PROBE`）：算真实默认缓存目录时若导入 `supervisor`/`config`，会连带构造 `Settings`、访问真实钥匙串与 `.env`——探针本身就成了它要防的泄漏源。形态守卫是文本断言（`tests/test_wheel_smoke_lifecycle.py::TestRuntimeDirProbeGuard`），行为面由前后快照对比覆盖。
- **基准终态按 `run_id` 核对**（`wait_benchmark_terminal`）：状态获取为非 200 时**不得**当成「已收尾」——连接失败与临时 5xx 在同一 monotonic 期限内重试，4xx 等确定错误立即失败，200 但 JSON 损坏 / 非 dict / `running` 非 bool 属协议失败；只有 `running is False` 且 `run_id` 与 POST 一致、且按 `run_id`（不是名字最新的目录）定位到 `meta.terminal` 三态与实际整数 `exit_code`（bool/None 不算）才算完成。`exit_code` 允许非零——这一步验证的是「失败也能收尾」。回归：`tests/test_wheel_smoke_lifecycle.py`。

### 发行脚本的两条硬契约

- **版本改写按原始字节**（`scripts/release_check.py`）：`[project].version` 的瞬态改写与还原全程 `read_bytes` / `write_bytes`，替换目标用 tomllib 定位静态值本身（不是「第一行 version」），替换后再做双断言——TOML 仍可解析、且除该值外语义树逐项相等。
  - 为什么不能走文本模式：`read_text`/`write_text` 的 universal newlines 会把 LF 规范化成 CRLF，还原后 bytes 已变而文本比较相等，自校验检不出文件被动过；首次写入也在 `try` 内，部分写入同样走恢复。
- **sdist 检查的现场留存**（`scripts/sdist_check.py`）：用显式成功状态而不是 `finally` 里的 `sys.exc_info()`——`except` 分支 `return` 时该值已回到 `None`，用它判断会把检查失败的现场照常删掉，而提示同时声称「现场保留在 …」。
  - 失败分两类：**检查类失败**（`CheckFailure`）打印说明、保留现场、返回 1；**意外异常/中断**打印现场路径后**按原类型继续传播**（含 `KeyboardInterrupt`）——吞掉它落回 `return 1` 会让「保留现场后再传播」的说明与实现相反：排查者按堆栈找线索却没有堆栈，也分不清是检查失败还是脚本自身的 bug。
  - 清理取消 `ignore_errors`，清理失败计入退出码——「检查通过」包含「清理成功」。回归：`tests/test_sdist_check_entry.py`（其修正过程本身就是教训：清理用例的 `build_sdist` 桩返回了错误类型，被旧实现的吞异常转成预期退出码，用例长期假通过、清理分支从未被执行——桩必须返回 `Path`）。

### Windows 控制台编码与 CI 门禁基线

两个只在 CI 上暴露、本地全绿的坑（都属「验收自己出错」而不是代码出错）：

- **入口必须把 stdout/stderr 重配为 UTF-8**：GitHub 的 Windows runner 控制台是 ANSI 代码页（cp1252），入口脚本第一行 `print` 中文就抛 `UnicodeEncodeError`，验收会在第一步失败。`benchmark/cli.py`、`benchmark/runner.py`、`scripts/wheel_smoke.py`、`scripts/fetch_icons.py` 都在入口用 `stream.reconfigure(encoding="utf-8", errors="replace")` 兜底（`errors=replace` 保证即使流不可重配也不会因日志字符崩掉验收）；**新增任何会打印非 ASCII 的入口都要照做**。
  - **读取侧是同一件事的另一半**：`subprocess` 的 `text=True` 缺省按 **locale** 解码，而子进程按上面的约定输出 UTF-8——CI（cp1252）上解 UTF-8 续字节会在**读取线程**里抛 `UnicodeDecodeError`，该异常只被 `threading.excepthook` 打印、不冒泡：`subprocess.run` 照常返回、`stdout` 静默变成 `None`（解析输出的调用点随后 `AttributeError`，宽松判断则直接漏判）。捕获型调用一律写 `encoding="utf-8", errors="replace"`，并让子进程也按 UTF-8 输出（注入 `PYTHONIOENCODING=utf-8`）；守卫见 `tests/test_subprocess_encoding.py`。
- **文件内容一律 UTF-8、不带 BOM**：上面的重配只管**流的编码**，文件本身另有一层约定——文本类文件必须是 UTF-8 且不带 BOM，守卫见 `tests/test_text_encoding.py`。「文本类」由 git 的内容判定给出（`git ls-files --eol` 工作区侧 `w/` ≠ `-text`，含空文件与工作区缺失），不按后缀白名单，故新增扩展名自动覆盖；git 判为二进制的文件（含 NUL 的 UTF-16、内容为二进制却挂文本后缀）豁免。编辑器侧见 `.editorconfig`。
- **CI 扫描范围只认事件载荷里的固定 SHA**，由 `scripts/ci_scan.py` 单点解析与编排（workflow 里只有一次 `python scripts/ci_scan.py`）。三个扫描器共用同一范围：**内容扫描比较两端树的差异**（双端 `--base/--head`，直接 `git diff base head`，不构造三点范围——三点会引入 merge-base 这个隐藏基线），**提交信息扫描**比较 reachable 差集（`--commits`，逐条 `git show` 读取，不写临时文件）。
  - 范围契约：PR 用 `pull_request.base.sha` / `head.sha` 的 merge-base 到事件 head（没有共同祖先或有多个 merge-base 即拒绝，不擅自选一个）；push 用 `before` / `after`；非零 `before` 本地缺失时先**精确 fetch 该 SHA**，仍取不到就返回 2 阻断（不做全历史兜底、不静默换范围）；全零 `before` 是首次推送的**已知空边界**（空树 → after，提交集合取 head 全部祖先，含根提交）；`before == after` 是合法空范围；删除分支事件明确无操作。
  - 旧实现用推送载荷 `commits` 数组的长度推算 `HEAD~N`——数组长度不等于第一父链步数（含合并会错位、载荷截断会漏扫），首次推送的根提交会越界，数组为空时 HEAD~0 扫了个空 diff 还报成功。回归：`tests/test_ci_scan.py` 用临时仓库构造真实 DAG 覆盖上述各分支与退出码承诺。
- **「读不到」不等于「不存在」**（`scripts/forbidden_refs.py` 的双端内容扫描）：**有新增行就要求新端读得到**——能走到读取这一步的路径都带着新增行，说明新端该有这个文件；读不到（git 异常、对象损坏、索引被改写）一律抛错并由入口转退出码 2。
  - 不做存在性分流：纯删除在新端是 `+++ /dev/null`，根本不入新增行表，不需要「存在性判否即跳过」这个分支，留着它只会掩盖「有新增行却读不到」。
  - 也不再按 `git cat-file -e` 的退出码或 stderr 英文文案判定——退出码不足以区分「rev 非法」与「路径缺失」（同为 128），文案判定让结论随 git 的 locale 漂移，且与 `_git` 各写一份 subprocess 参数口径必然漂移。一律 continue 等于漏扫还打印「未发现编号引用」——门禁失守比扫不出来更糟。
  - **已知限制**：git 的 `core.quotePath`（默认开）会给非 ASCII 路径加引号并转义，新增行表的 `b/` 前缀剥除随之错位、该路径读不到，扫描于是按未执行退出 2——方向正确（宁可阻断不放过），彻底修法（按 `-z` 或 `--no-prefix` 解析）另立跟进。回归：`tests/test_no_plan_refs.py` 的读取用例（桩返回 None 而非抛错——抛错在旧实现下同样得到退出码 2，零判别力）。
- **编号扫描的采集面按「注释/文档在语法上的真实位置」切，而不是按后缀切一行扫一行**（`scripts/forbidden_refs.py` 的 `iter_segments`）：
  - Python 取 tokenize 的 COMMENT **加上所有字符串表达式语句**（不止各节点首位 docstring——类体中部、fixture 之后的说明串同样入扫，旧实现用 `ast.get_docstring` 只收首位，测试类把规范写在中部就整段失明）。
  - JS 走**逐字符状态机**，整行 `//`、行尾 `//` 与 `/* */` 一并收，字符串与模板串里的 `//` `/*` 不算注释起点（旧实现按行找标记，`cases/*.fromweb.json` 这类**字符串内的 `/*`** 会被当成块注释开口，此后整段代码都按「注释正文」扫）。
  - CSS 取 `/* */`、HTML 取 `<!-- -->`、`.example` 模板取 `#` 行注释（这三类此前整体在面外，`.env.example` 里的章外指针因此漏拦）；Markdown 取围栏外正文。
  - 十六进制颜色在 `_EXEMPT` 剥离，要求至少含一位 A-F：纯数字的 `#` 编号仍归规则判定。**命中形态与豁免的口径以 AGENTS.md「注释、文档与提交信息规范」为准**（词表、条目码正反面、§ 指针、裸归因短语、量纲豁免）；两处任何一侧改动都须同步另一侧与 `tests/test_no_plan_refs.py` 的 `_CASES`。
- **两条规则刻意带语境限制，不是「漏了就补正则」**：反置条目码（数字在前）只在「见 / 决策 / 条目 / 序号 / 表」一类指针词邻近时判定——裸的「数字+字母」与 3D、5G、2FA 这类技术名词同形，按形状硬判会把正常注释一起拦下，代价是孤立的「1B」不再命中（那种写法本身也没有可还原的上下文）；裸归因短语只认标签位（后随冒号 / 括号 / 编号 / 行尾），动词连写（「审查修复了竞态」）不命中。同理，公开标准的章节号（RFC / ISO / IEEE 等紧邻的 `§N`）与标准编号一起豁免，孤立章节指针照常命中。
- **「点名的 `.md` 必须在树内」这条规则需要文件树**，因此只在全量扫描生效（`--tree` 与 pytest 守卫），增量模式传 `known_paths=None` 让规则休眠：diff 侧没有稳定快照，当场判「不存在」会误伤同一次改动里新增的文档。判定不猜文件名，只做可证伪的比对——路径或裸文件名能在 `git ls-files` 里找到即通过；带 URL 的行整体跳过（上游 API 文档以链接形式引用，文件名是链接标签而非仓内路径）。
