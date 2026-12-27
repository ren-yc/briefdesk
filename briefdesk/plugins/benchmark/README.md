# LLM 功能基准测试插件（benchmark）

对五个 LLM 功能（**分类 classify / 去重 dedup / 合并判定 merge / 活跃卡片附着 attach / 标题重拟 title**）及**顺序会话流回放（`--replay`）**做**输出质量**评估：与生产管道**同引擎、同 AI 供应商**（真实 API），逐用例判定并聚合指标。五功能评测另支持 HTML 图表报告（兼容渲染历史四功能报告）。

> ⚠️ 默认会**真实调用 AI**（读 `.env` 的 `AI_API_KEY` / `AI_API_BASE` / `AI_MODEL`），按用例数产生 API 费用。Web 基准以**独立子进程**运行：父子只经文件交换，**运行期间界面照常可用**（写操作、备份与导出都不受影响，列表区显示真实卡片），产物落在用户缓存目录 `benchmark/runs/`（Windows `%LOCALAPPDATA%\briefdesk\Cache\benchmark\runs`）下并按 `BENCHMARK_KEEP_RUNS` 轮转。运行期间 **消息处理会暂停**：实时消息延后到下一轮回填窗口处理（不丢失），结束后如未开启周期同步，请在界面上点一次同步补齐。测试数据请使用虚构/脱敏内容（AGENTS.md 隐私规范）。

## 配置（`.env`，全部可选）

五项配置分别在「启动时」「每次运行开始」与「每次运行目录轮转」生效。

| 键 | 默认 | 采用时点 | 说明 |
|---|---|---|---|
| `BENCHMARK_PAUSE_PIPELINE` | `true` | 每次运行开始 | 运行期间暂停消息处理（结束后点一次同步补齐） |
| `BENCHMARK_RUN_TIMEOUT_SECONDS` | `0` | 每次运行开始 | 单次运行总时长上限（0 = 不限） |
| `BENCHMARK_RUN_STALL_SECONDS` | `600` | 每次运行开始 | 运行期的「无进展」阈值（按进度行数增长判定） |
| `BENCHMARK_KEEP_RUNS` | `5` | 每次运行目录轮转 | 保留多少次运行的产物；最新一次**已完成**的永不删除 |
| `BENCHMARK_AUTO_RECORD` | `false` | 重启生效 | 启动装配插件时自动开启处理时点判定记录，避免重启后静默关闭 |

「采用时点」的含义：**运行开始**的那三个参数在 start 时冻结，运行中改它们不影响已发布的运行，只改变下一次运行（设置页 `current` 显示本次采用值、`expected` 显示下次运行值）；**每次轮转**的 `BENCHMARK_KEEP_RUNS` 在下一次清理运行目录时生效；**重启生效**的 `BENCHMARK_AUTO_RECORD` 在插件启动装配时采用，运行期仍可通过界面开关手动切换。

## 用法一：Web（插件）

Web 入口把用例导出、处理记录与运行都收在设置弹窗的「基准测试」区块。

插件**默认禁用**（实验性工具，属可选插件，`PLUGINS` 默认 `[]` 不会加载它）：需在 `.env` 中显式列名启用，如 `PLUGINS=["benchmark"]`，或在应用内「设置 → 插件」面板打开开关。启用后随应用加载，设置弹窗 → **「关于」面板 → 「基准测试」区块**：

1. **导出当前列表为基准用例**：把当前筛选条件下的卡片导出为**四类**基准用例（期望 = 卡片当前状态；无类别卡片跳过；与「导出卡片 CSV」同口径），逐功能**合并写入**用户用例目录 `cases/<feature>.fromweb.json`（文件存储，不写数据库；同 id 用例更新为新状态、其余既有用例保留——要移除旧用例请先「清空基准用例」）。每条用例带 `origin=cards` 与按本批用例 ID 集派生的 `batch_fingerprint`。跨路径核对底层成员请用训练 JSONL 或 manifest，见[训练与验收互斥](#训练与验收互斥)。四类期望推导：
   - **classify**：期望 = 卡片当前分类/主体/时间字段（按批上限拆分多例）；**已忽略卡片（is_verified=-1）作为噪声样本进入 messages、不写期望**—— 它们是 AI 误分类上来的闲聊（人工标记应丢弃），模型不应输出分类结果（输出即计为误报）；噪声样本恒被纳入，与当前视图的"未核实"筛选无关；
   - **title**：每卡一例，期望 = 卡片关键词包含（`key_info` 拆分；无 key_info 回退期望标题 = 卡片当前标题）；已忽略卡片排除（噪声不作标题期望）；
   - **dedup**：same=true = 同 `content_hash` 却共存的卡片对（同一信息）；same=false = 时间相邻且类别不同的共存卡片对（不同信息）；已忽略卡片排除；
   - **merge**：同会话同类别、时间窗（`MERGE_WINDOW_MINUTES`）内的相邻卡片对，同主体同发送者 → merge=true（同话题片段），主体均非空且不同 → merge=false；已忽略卡片排除。注意：title/dedup/merge 用例数与列表规模成正比（每卡/每对一例），请先用筛选控制规模再导出。
2. **记录处理过程**（可选，默认关闭）：开启后在管道处理时采集判定并暂存于内存，可补充当前列表中已看不到的去重或合并命中对。
   - **classify**：按批记录分类用例，只有 `include` 写入期望；逐条判定另存于用户数据目录 `training/`，`uncertain` 和 `error` 不作为筛选负例。
   - **dedup**：判重命中的 (query, 命中候选) → same=true；候选被判定为不同的 (query, 最高分候选) → same=false（真实 AI 判定依据，非相邻类别近似）；
   - **merge**：合并判定命中/未命中的 (head, tail) 对 → merge=true/false；
   - **attach**：预留采集入口，仅当管道提供已知的附着判定时记录头卡与候选消息；开启记录不会主动触发附着判定。
   - **title**：合并后重拟标题事件（old_title + 合并后 key_info/quote → 期望 = key_info 关键词包含，与网页导出同口径）。

   **导出处理记录**把累积记录逐功能合并写入用户用例目录的 `cases/<feature>.fromweb.json`（`origin=recorder`，批次指纹由写入单点按本批用例内容派生，与卡片导出按来源字段区分），导出后清空累积器；**丢弃记录**不清文件。记录含真实聊天内容，请勿长时间开启后忘记导出。
3. **运行基准测试**：后台真实调用 AI（耗时数分钟），状态实时轮询；完成后显示各功能核心指标，可**打开图表报告**（自包含 HTML，可另存分享）。
4. **清空基准用例**：删除用户用例目录下全部 `cases/*.fromweb.json`（不影响卡片数据与包内示例）。

> `*.fromweb.json` 含真实聊天内容，现落在用户数据目录（不再进仓库），样例仍**禁止提交**（AGENTS.md 隐私规范）。

API：`GET/DELETE /api/benchmark/cases`（列出/删除导出用例）、`POST /api/benchmark/import-current`（导出当前列表）、`GET/POST /api/benchmark/record`（记录状态/开关）、`POST /api/benchmark/export-recorded`（导出处理记录）、`DELETE /api/benchmark/record`（丢弃记录）、`POST/GET/DELETE /api/benchmark/run`（运行/状态/取消）、`GET /api/benchmark/report(.json)`（结果）。

## 用法二：CLI

普通模式与 Web 共用同一引擎与数据集；`--replay` 接受回放数据集文件或目录（下例的 `<file>`）。

```bash
python -m briefdesk.plugins.benchmark.cli --dry-run          # 校验文件数据集（不调用 AI）
python -m briefdesk.plugins.benchmark.cli --feature classify  # 跑单功能（文件数据集）
python -m briefdesk.plugins.benchmark.cli --feature attach    # 跑附着三层评测（检索/判定/写回）
python -m briefdesk.plugins.benchmark.cli --replay <file>     # 独立隔离子进程跑顺序会话流回放
python -m briefdesk.plugins.benchmark.cli --charts            # 普通模式额外生成 HTML 图表报告
python -m briefdesk.plugins.benchmark.cli --model deepseek-v4-flash --concurrency 4
```

- 文件数据集缺省查两个目录：**用户用例目录优先**（手写 `<feature>.json` 与网页导出的 `<feature>.fromweb.json`），未命中再回落**包内示例目录**（`<feature>.example.json`，复制后手动编辑；结构与 schema 校验见下）。单目录内查找顺序不变：`<feature>.json` → `<feature>.fromweb.json` → `<feature>.example.json`；显式 `--cases-dir` 只查该目录、不回落包内示例；
- 普通模式下，自动查找的文件和 `--dataset` 指定的文件都须声明与所选功能一致的 `feature`。`--dataset` 只能搭配单个功能。
- 两种模式的报告默认写入用户数据目录 `benchmark/reports/`，可用 `--out` 改目录。`--dry-run` 只校验并打印统计，不显示运行进度、不写报告。
- 普通模式按功能每完成 5 条用例输出一次进度，最后一条也会输出。完成后写入 `run-<时间戳>.json`（指标和逐用例明细），加 `--charts` 另写 `run-<时间戳>.html`（自包含 SVG 图表报告）。
- `--replay` 不逐批显示进度，完成后打印汇总并只写入 `replay-<运行 ID>.json`。回放不支持 `--charts`，即使加了 `--dry-run` 也会报参数错误。
- `--ai-provider stub` 仅允许与 `--replay` 一起使用；普通功能 CLI 显式传入会报参数错误，不会静默调用真实供应商。

## 五个功能与评估口径

五个功能各有独立的用例形状与主指标，验收按功能与 mode 切片读数。

- 功能：classify — 引擎入口（与生产同路径）：`classify_batch(messages)`；测试集输入：一批 InternalMessage；期望标注：每条应分类消息的 `index`/`category`，可选 `start`/`end`/`times`；可选 `mode` 切片维度；主要指标：类别准确率/精确率/召回率/F1（不含纯占位符用例，按 mode 切片另列）、时间点完全一致率、时间点召回率（含回声 / 剔回声）、失败率
- 功能：dedup — 引擎入口（与生产同路径）：`DedupEngine.check_dedup`；测试集输入：`items`（历史卡片）+ `query`（新消息）；期望标注：`same: true/false`；主要指标：准确率/精确率/召回率/F1、未触发判官数、经判官裁决用例数与占比、判定通道分布
- 功能：merge — 引擎入口（与生产同路径）：`judge_merge`；测试集输入：`head` + `tail` 两张卡；期望标注：`merge: true/false`；主要指标：准确率/精确率/召回率/F1
- 功能：attach — 引擎入口：共享附着判官；输入：`head`、`candidate` 与可选 `candidate_pool`；三层指标分别为候选正例召回与决策准确率、附着判定质量、幂等写回与旧时间保留。未知判定显示 `-`，不伪装成 `false`；后层失败保留已完成的前层结果。
- 功能：title — 引擎入口（与生产同路径）：`summarize_title`；测试集输入：一张卡 + `old_title`/`key_info`；期望标注：`title` 精确 与/或 `keywords` 包含；主要指标：关键词命中率、字符相似度均值/中位数、平均长度、超长数、回退数

## 测试集格式（手动添加 / 网页导出共用）

手写文件数据集与网页导出的 `*.fromweb.json` 共用同一 schema。顶层结构：

```json
{
  "feature": "classify",
  "description": "可选说明",
  "categories": [],          // 可选，仅 classify：覆盖默认五类的 [{name, prompt?, color?}]
  "cases": [ ... ]
}
```

### 消息输入（InternalMessage 形状，五个功能通用）

字段与 `briefdesk.types.InternalMessage` 对齐：`msg_id`、`content`、`sender_name`、`sender_id`、`session_id`、`group_name`、`timestamp`、`source`、`is_self`、`image_urls`、`article_url`。必填仅 `msg_id` + `content`，其余可省略。

- `timestamp` 除整数 epoch 秒外，**推荐直接写本地时间字符串**：`"2026-04-05 14:30"`（或 `"2026-04-05"`），自动换算；分类的时间提取以该时刻为相对时间锚点，请写真实意图对应的时间。
- 两个基准扩展字段（模拟"已分类卡片"）：
  - `title`：可选，卡片的标题（缺省取 content 前 50 字）；
  - `key_info`：可选，卡片关键词（title 判官使用）。

### classify

```json
{
  "id": "cls-001",
  "note": "可选说明",
  "messages": [ { ...InternalMessage... }, ... ],
  "expected": [
    { "index": 0, "category": "活动通知", "subject": "校园十佳歌手大赛",
      "start": "2026-04-20 19:00", "end": "2026-04-15",
      "times": [ {"type": "start", "time": "2026-05-01", "label": "决赛"} ] },
    { "index": 3, "category": "交易" }
  ]
}
```

- `expected` 列出**所有应被分类**的消息（按在 `messages` 中的下标）；不在列表中的消息视为闲聊/噪声——模型若输出其分类结果计为误报。
- `category` 必须是启用类别之一（默认五类：活动通知/社团招新/学术/交易/实习；可用顶层 `categories` 覆盖）。
- 时间字段为期望值：`start`/`end` 对应卡片主时间字段，`times` 对应 `extra_times`（同一条消息的其它时间点）。**期望应写全**：时间点按 `(type, time)` 精确集合比对（忽略 label 措辞）。相对时间按引擎规则换算：`"4月15日"` 取与发送时刻最近的一次（已过的截止日仍取当年）。
- 无明确时间的消息不写时间字段（写了会被严格比对扣分）。

### dedup / merge / title

```json
{ "id": "dd-001", "items": [ { ...InternalMessage..., "title": "摄影社招新面试" } ],
  "query": { ...InternalMessage..., "title": "摄影社周三下午三点在体育馆招新" },
  "expected": { "same": true } }

{ "id": "mg-001", "head": { ...InternalMessage... }, "tail": { ...InternalMessage... },
  "expected": { "merge": true } }

{ "id": "tt-001", "message": { ...InternalMessage... }, "old_title": "...", "key_info": "...",
  "expected": { "title": "精确期望（可选）", "keywords": ["关键词", "包含匹配（可选）"] } }
```

- **dedup 候选预筛注意**：未配置 `EMBED_API_BASE` 时用标题字符重叠预筛（阈值 `DEDUP_SIMILARITY_THRESHOLD`=0.07，bigram Jaccard 口径标定值），重叠不足的 pair **不会触发 AI**、直接判为不同。要评测 LLM 判重质量，请让 `query.title` 与某条 `items.title` 保持足够重叠（如相同标题、不同正文）；结果中会标注"预筛跳过"的用例数。
- title 期望的 `title` 精确匹配 与 `keywords` 包含匹配至少提供一种；标题是开放生成，**建议主要用 `keywords`**（精确率对多次运行有抖动，仅作参考）。

## 指标定义

指标以「期望集合 vs 模型输出」为口径，主指标不含纯占位符用例。

- **类别准确率** = 期望集合中类别精确命中数 / 期望条数（漏检即扣分，与召回率同值）；**精确率** = 命中数 / 模型输出条数（误报扣分）；F1 为两者调和平均。三项主指标**不含**纯占位符用例（正文全是 `[图片]` 一类附件占位符，生产里根本进不了分类阶段）；这类用例单独计数并另给一条 `含其召回`，便于与旧报告对比。
- **分 mode 读数**：报告按 `mode` 分别给出召回、精确和误报。分类切片包括独立消息 `standalone`、连发 `burst`、上下文补足 `ctx_rescue` 和上下文干扰 `ctx_distractor`，也支持 `prod`、`oov`、`mix`、`fictional`、`single`、`real`、`unspecified` 及自定义值。优先取用例的 `mode` 字段，字段为空时回退解析 `note` 里的 `mode=xxx` 或独立的 `real` 标记。
- **时间点完全一致率** = 时间点集合与期望精确相等（多提/漏提都扣）的消息占比；另有逐点召回率/精确率（只按 `(type, time)` 比对，忽略 label）。逐点召回给两口径：`时间点召回率(含回声)` 是历史口径（与旧报告可比），`(剔回声)` 才是解析能力读数——**回声点**指期望值就是这条消息自己的发送时间（标注时从界面复制而来，不是从正文抽取），它留在分母里量的是"模型会不会复读时间戳"。date-only 与带时刻另外分开统计。
- **失败率** = `outcome.failed` 条数 / 消息总数（解析失败、未知类别、网络错误等本轮无法入库的消息；生产中这些消息会在回填窗口重试）。
- **dedup/merge**：以 true 为正类，accuracy/precision/recall/F1 + TP/FP/TN/FN；dedup 额外统计**未触发判官的用例数**、**经判官裁决的用例数与占比**（`ai_judged_cases`/ `ai_judged_rate`——是"用例数"而不是 API 调用数，一例可对多个候选各调一次判官）与 **逐例判定通道**（`exact` 图片/原文哈希短路、`cosine` 余弦候选、`overlap` 字符重叠候选、`cosine_no_candidate` 余弦跑通但零候选、`none` 无任何候选）。通道必须逐例记录：候选门阈值属于判定行为，配置写了嵌入也不代表这轮真走了余弦。另注意 dedup 的"未触发判官"含三种成因——精确短路（正确的零 AI 判定）、判官负缓存命中（同上）、候选门拒绝（没比成）；靠通道列区分，别把总数当漏判数。merge 的同名计数只有余弦预筛门一种成因。
- **title**：关键词命中率（有 `keywords` 期望的用例，硬判定）、平均输出长度、超长（>30 字，与 `TITLE_PROMPT` 约束一致）数与回退原标题数；另给**字符相似度**均值/中位数（输出与期望标题的序列比对分，0~1）。精确匹配率已撤除：标题是开放生成，逐字相等衡量的是抄写而不是质量。只有 `title` 期望、没有 `keywords` 的用例按字符相似 ≥0.70 给**软通过**（明细中标「软」），该线只是描述线，不作门槛——能作门槛的只有关键词。

## 回放与人工核对

回放只通过独立隔离子进程执行，人工核对只批准来源为 `real` 且功能声明匹配的候选。

- `--replay <file_or_dir>` 为每份数据集分配独立临时库，每例重播默认或声明的类别和启用会话；采用当前生效的 `REALTIME_BURST_DEBOUNCE_SECONDS` 并写入报告。管道明确失败计错误，正常过滤仍为空卡成功；退出后回收 worker 与临时目录。
- `scripts/mark_benchmark_manual.py --interactive` 展示完整附着真值、头卡原时间和回放终态卡片要求；`e` 可修正独立召回期望，修正后须再次确认。已经纠偏、源候选与最终审计摘要均未变的记录默认跳过，换头派生的最终 ID 不会令原候选反复入队。
- 审批和拒绝记录绑定实际源文件；所选来源类别冲突或修正目标属于其它源时拒绝合并。所有候选文件实体均受输出别名保护，包括未显式选中的 replay 候选。
- 已有核定源再次批准时不自动迁移最终 ID；若会改变最终 ID，整批拒绝且不写数据或审计。同最终 ID 更新须核对最新审计及唯一归属。类别预检只考虑实际可审队列，不受非真实候选或本轮未显示项影响。
- 回放报告记录自消息过滤、合并窗口和候选上限的生效快照；关闭合并或允许自消息不会在 worker 回退为默认值。输入与输出同目录时，已有回放报告不会成为下一次输入。

## 训练与验收互斥

待人工核定的 `*.candidates.json` 与黄金 `manual` 记录永不进入默认训练导出。

- `python scripts/export_filter_training.py --source both` 把分类用例与观察导出为 `filter-record-v2` canonical JSONL，包含只读上下文、连发信息和切片模式，不渲染提示词。
- `python scripts/export_judge_training.py` 支持 `dedup`、`merge` 和 `attach`。默认 `--format sft` 复用生产提示词和截断规则；`--format canonical` 输出未渲染、正文未截断的 `judge-canonical-v1`。两种格式都只在原文上替换一次名称，假名注册失败时退出码为 2，不改写已有数据和清单。
- `scripts/eval_denominators.py` 可用 `--training-jsonl` 或 `--training-manifest` 做跨任务全证据互斥，核对用例 ID、批次指纹、父血缘、底层消息成员及会话或日桶。仅有 `--training-ids` 或 `--training-fingerprints` 时只能只读排查，不能认证或写出分母。
- 两导出器在清单中标记 `masking_policy_version=training-export-v2`。旧策略 `training-export-v1` 或未标明策略的产物不能视作已按新规则脱敏；需要新策略时请从源数据重导。脱敏版本不替代证据完整性校验。
- 两导出器在去重前拒绝待审候选并计数，合法 `cards`、`recorder` 与 `synthetic` 用例仍可导出；观察通道兼容原生无来源行，但显式 `manual` 或矛盾来源不会被重标。
- 判官导出从同例全部候选收集姓名和群名，先净化完整正文再生成缺省标题；显式会话簇、父 ID 或父指纹不合法时整例拒导。
- 会话证据键统一为 `sess-<16hex>`。新 manifest 携带完整父血缘，`--training-manifest` 单独使用也校验父冲突；损坏证据维度报错，旧清单和缺失证据明确降级，不宣称完整认证。
- JSONL 和 manifest 显式传播残缺证据及计数；旧记录缺少完整性标记、仅有兼容单值日桶或缺少原始成员、会话、日桶时，互斥认证降级。全部来源被拒仍显示原因，混合来源的清单保留所有跳过计数。
- 每条消息必须具有自身底层标识，显式连发必须有足够成员，不能靠同例其他消息补齐完整性。程序化判官 builder 缺省使用不落盘的中性名称占位符；需要稳定人物假名时显式提供隔离的脱敏策略。

## 常见问题

以下四类问题最常见，先按对应入口排查。

- **`DatasetError: 用例校验失败`**：`--dry-run` 会列出全部非法用例与字段错误，按提示修正。
- **dedup 大量"预筛跳过"**：标题重叠不足，未走到 AI；参考上文候选预筛注意。
- **想测不同模型**：`--model` 覆盖模型名，同一测试集多跑几次可观察判定稳定性。该覆盖**只改主通道**：配置为继承主通道的判官/生成角色会跟着变，显式配置了 `AI_JUDGE_MODEL` / `AI_GEN_MODEL` 的角色保持原值——报告的角色快照记录的就是实际生效值，交叉对比前先看它。
- **Web 导出的用例去哪了**：用户用例目录 `cases/*.fromweb.json`（当前列表导出 classify/dedup/merge/title 四类，处理记录另有预留的 attach 采集；合并式文件，不写数据库；含真实聊天内容，禁止提交）；CLI 未找到 `<feature>.json` 时会自动回退使用它们。
