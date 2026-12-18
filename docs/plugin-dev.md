# briefdesk 插件开发指南

面向第三方开发者的插件编写手册：从最小可运行示例到生命周期契约、配置与密钥、测试建议。

> 架构背景先读 [architecture.md](architecture.md) 的「插件框架」与「核心模块」两节；本文只讲「怎么写」。

## 目录

1. [最小 WebPlugin 示例](#最小-webplugin-示例)
2. [StagePlugin 槽位契约](#stageplugin-槽位契约)
3. [生命周期与失败补偿](#生命周期与失败补偿)
4. [发现方式与配置：entry points / PLUGINS / PLUGIN_PATH](#发现方式与配置)
5. [事件订阅与端口获取](#事件订阅与端口获取)
6. [AI 供应端口与角色通道](#ai-供应端口与角色通道)
7. [配置与密钥](#配置与密钥)
8. [测试建议](#测试建议)

---

## 最小 WebPlugin 示例

WebPlugin 在核心 REST 之外挂自己的路由与前端资源（日历、提醒、rag 问答均如此实现），最小实现只需一个类加模块级 `plugin` 实例；下面的示例可直接复制（假设放在你的包 `myplug` 中）。

```python
# myplug/plugin.py
from pathlib import Path

from fastapi import APIRouter
from starlette.responses import JSONResponse

from briefdesk.plugin.base import Plugin, PluginContext, WebPlugin


class MyPlugin(Plugin, WebPlugin):
    name = "myplug"          # 全局唯一；/plugin-assets/<name>/ 与 /api/plugins 元数据用它
    version = "1.0.0"
    dependencies: tuple[str, ...] = ()   # 依赖其它插件则写名字，如 ("ai_provider",)
    conflicts: tuple[str, ...] = ()      # 互斥声明：同时入选时按 PLUGINS 先列者保留
    core = False             # False = 可选插件，受 PLUGINS 过滤

    def router(self) -> APIRouter:
        r = APIRouter()

        @r.get("/api/myplug/hello")
        async def hello() -> JSONResponse:
            return JSONResponse({"hello": "world"})

        return r

    def asset_dir(self) -> Path | None:
        # 可选：返回你的前端资源目录，核心以 /plugin-assets/myplug/ 动态服务
        return Path(__file__).parent / "ui"

    async def setup(self, ctx: PluginContext) -> None:
        ctx.register_router(self.router())
        asset_dir = self.asset_dir()
        if asset_dir is not None:
            ctx.register_plugin_assets(self.name, str(asset_dir))

    async def activate(self, ctx: PluginContext) -> None: ...

    async def teardown(self) -> None: ...


plugin = MyPlugin()  # 模块底部必须暴露名为 plugin 的实例（entry point 指向它）
```

- `asset_dir` 目录下的文件经 `/plugin-assets/myplug/<path>` 服务，浏览器直连，可引用 `briefdesk/ui/app.js` 导出的助手。
- `app.js` 提供的公共助手清单见 `tests/test_web_plugins.py` 的对账表（`esc`/`escAttr`/`showToast`/`registerPluginView` 等）。

## StagePlugin 槽位契约

StagePlugin 参与消息处理管道，管道骨架 `briefdesk/pipeline.py` 按槽位顺序 enrich → classify → dedup → post_insert 调度，同槽位按 `priority` 升序（数字小者先跑）。

### `enrich`

- **调用时机**：入口过滤后、分类前（OCR 等输入增强）；管道对每批在**锁外**直接调 `run`。
- **锁纪律**：**前段相：`run` 在 storage_lock 外**——取图字节等网络调用就是这里的正常工作。
- **钩子**：管道**不探测**本槽位的 `before_run`/`after_run`，写了不会执行。
- **失败/早退**：可选插件缺失/禁用时 enrich 槽为空——纯占位符图片消息被入口过滤，混合消息降级纯文本；置位 `vision_without_ocr` 公告。

### `classify`

- **调用时机**：enrich 之后；对每批消息调 AI 并把 `ClassifyOutcome` 写入 `batch.outcomes`。
- **锁纪律**：**前段相：`run` 锁外**——AI 请求即本阶段的核心工作；同样不探测 `before_run`/`after_run`。
- **失败/早退**：引擎抛错 → 整批进 `failed` 保留待回填；`outcomes` 缺失按契约违约整批保留。

### `dedup`

- **调用时机**：classify 之后；判重/入库/缓存。
- **锁纪律**：**存储相：`run` 在 storage_lock 内**；`before_run` 由管道在**锁外**调用（行规划/批内预嵌入等重活放这里）。
- **收尾**：`after_run` 批尾锁外执行，向量落库内部自持 `storage_lock`（含写锁重试退避，见 `engine.flush_pending_embeddings` 的锁内代价说明）。
- **失败/早退**：判重失败的消息保留待回填；`processed` 标记只给确定终态的行。

### `post_insert`

- **调用时机**：入库后的派生处理（合并、rag 索引）。
- **锁纪律**：**存储相：`run` 锁内**；`before_run`/`after_run` 与 dedup 同口径（锁外预计算、批尾锁外收尾）。
- **失败/早退**：单阶段异常只记日志，不回滚已入库卡片。

### 通用规则

- **锁纪律**：管道分两套相位。**前段相**（enrich/classify 的 `run`）在 `storage_lock` 外执行，网络调用是这两个槽位的正常工作；**存储相**（dedup/post_insert 的 `run` 与入口 raw 落库）在 `storage_lock` 内执行——单连接 + 隐式事务下，锁外的 commit 会把锁内未完成的多步写提前提交。
- **重活放 `before_run`**：存储相插件的网络调用与重活放 `before_run`（仅 dedup/post_insert 两个槽位被管道探测）。
- **锁内唯一允许的网络调用是判官类 chat**（dedup 判票/strong、merge 判官）：判定与入库有批内顺序依赖（先行消息入库后后续判定要能看到），不能移出锁；以 `_JUDGE_TIMEOUT`（45s）单请求超时约束最坏持锁时间。合并重拟标题在生成通道激活时改由 `merge.after_run` 锁外执行，未激活时仍走锁内旧路径。
- **早退语义**：`process_all_batches` 在「无启用类别 / classify 或 dedup 阶段缺失 / 分类全失败」时返回 False——整批不标记 processed，回填窗口内自动重试；阶段插件不得自行标记 processed 之外的行。
- **可选依赖**：rapidocr/onnxruntime 这类可选运行时依赖应在 `setup` 里延迟导入，缺失时抛 `PluginDisabledError`（禁用本插件，不影响其余功能）。

## 生命周期与失败补偿

装配顺序（见 `briefdesk/plugin/manager.py`）固定为发现、过滤、互斥仲裁、依赖拓扑排序，再分三段执行 setup、activate 与逆序 teardown。

```
发现 → 过滤（PLUGINS）→ 互斥仲裁 → 依赖拓扑排序 → setup_all → （HTTP 启动）→ activate_all → … → teardown_all（逆序）
```

- **setup**：构造资源、校验配置、注册端口。可抛 `PluginDisabledError` 自禁用（非致命，`/api/plugins` 显示原因）；抛其它异常 → 框架 best-effort 调用你的 `teardown` 后标 `failed`；`PLUGINS_REQUIRED` 名单内的失败会致命中止启动。
- **activate**：启动副作用（拉起后台任务、注册监听）。服务器就绪后才调用——不要在这里做配置校验（太晚）。
- **teardown**：**幂等**地回收你在 setup/activate 里注册/启动的一切；会被框架调用多次。
- **失败补偿契约（规范性）**：**资源获取先于注册；任何注册行为（`ctx.ai`、`ctx.dedup`、`register_stage`、`subscribe_event`、`register_router` 等）必须可被你自己的 teardown 幂等回收**。把 setup 内所有可失败步骤放在注册之前——注册之后 setup 不再有可失败步骤，失败窗口即不残留半装配端口。内置 `ai_provider`（teardown 清 `ai_ports` 与 `ctx.ai`）与 `dedup`（teardown 清 `ctx.dedup`）是参照实现。
- **后台任务**：activate 里 `asyncio.create_task` 的任务要保存引用并在 teardown 中 `cancel()` + `await`（参考 rag 插件的 `_backfill_task`/`_gc_task` 处理）。

## 发现方式与配置

插件经 entry point 或开发期目录被发现，再由 `PLUGINS` 显式白名单决定是否启用。

### 发现

1. **entry points**（推荐）：在你的包 `pyproject.toml` 声明：

   ```toml
   [project.entry-points."briefdesk.plugins"]
   myplug = "myplug.plugin:plugin"
   ```

   等号右侧指向**模块级插件实例**（不是类）。
2. **PLUGIN_PATH**：环境变量 `PLUGIN_PATH` 指向一个含插件模块的目录（本地开发用），框架按同样约定发现 `plugin` 实例。

### 启用

`PLUGINS` 环境变量为可选插件的显式白名单（JSON 数组，如 `PLUGINS=["weflow","qqflow"]`；无通配语义）：

- 不在列表中的可选插件被禁用（disabled，原因「未启用」）；未知名打 WARNING。
- `core = True` 的核心插件**恒装配**，不受 PLUGINS 过滤。
- `dependencies` 声明依赖（拓扑排序保证被依赖者先 setup；未知依赖/依赖环 → 自禁用）。
- `conflicts` 声明互斥（如 weflow 与 weflow-legacy 二选一）：互斥对同时入选时按 PLUGINS 列表位置先列者保留，落选者 disabled 并注明原因；**与核心插件互斥时可选侧让位**（核心恒胜）。
- `PLUGINS_REQUIRED` 名单内的插件**未发现、未列入 `PLUGINS`、互斥落选、未知依赖/依赖环、setup/activate 失败、依赖插件 activate 失败**都会抛 `PluginError` 致命中止启动（默认为空，全部失败隔离降级）；可选插件自身失败不额外连坐依赖方，但依赖方会因「依赖激活失败」标 failed。

## 事件订阅与端口获取

插件通过核心事件总线解耦，通过 `PluginContext` 取得去重与 AI 两个服务端口。

- **事件订阅**：核心事件总线 `briefdesk.events`（模块级单例 `event_bus`，main 注入 PluginContext）。插件在 setup 里经 `ctx.subscribe_event(event, handler)` 订阅。
- **处理器形态**：handler 同步/异步均可——`events.py` 的 `publish` 对协程函数与返回 awaitable 的同步函数都会 await；处理器异常只记日志不传播。
- **锁内语义**：发布方可能持存储锁调用（如删除卡片），需要与锁内写入保持原子的处理器（如 dedup 清缓存）应实现为同步函数，避免锁内 await。

```python
from briefdesk.events import EVENT_ITEMS_DELETED

async def setup(self, ctx: PluginContext) -> None:
    ctx.subscribe_event(EVENT_ITEMS_DELETED, self._on_items_deleted)

def _on_items_deleted(self, item_ids: list[str]) -> None:
    ...  # 卡片被删除：清理你的派生数据（缓存/索引/向量）
```

- **核心事件**：`EVENT_ITEMS_DELETED`（"items_deleted"，删除卡片时同步清理派生数据的钩子——rag 的孤儿对账、dedup 的缓存清理都靠它）。自行 `event_bus.publish` 的新事件（如 rag 的）与核心事件共用同一总线和 `ctx.subscribe_event` 订阅路径。
- **`ctx.dedup`**：`DedupService` 端口（dedup 插件 setup 注册）——同进程内共享去重缓存，merge 等后置阶段经此查询。
- **`ctx.ai`**：`AIProvider` 端口（ai_provider 插件 setup 注册）——`chat`/`embed_texts` 等（`chat` 可选 `timeout`/`max_retries`）。
- **不要直接 import 供应商插件**：`briefdesk.ai_ports` 提供函数式端口（`ai_ports.chat(...)` 等），插件未装配时结构化报错。
- **依赖声明**：依赖 `ai_provider` 的插件应声明 `dependencies=("ai_provider",)`，setup 里 `ctx.ai is None` 即视为依赖未就绪（自禁用并提示）。

## AI 供应端口与角色通道

第三方 `AIProvider` 必须按新签名实现 `chat`，否则角色化调用会直接 TypeError。

- **签名**：`chat(messages, *, temperature, max_tokens, timeout=None, max_retries=None, role="", model="", api_base="", api_key="")`。`role` 的合法值是空串（主通道）、`judge`、`gen`、`classify`（常量见 `briefdesk.ai_ports` 的 `ROLE_*`）；未知值在端口层与供应商引擎直接 `ValueError` 并列出合法值。
- **迁移是显式破坏**：旧签名（没有四个新参数）不再被视为兼容。不要 catch TypeError 后删 role 重试——那会把「接错签名」伪装成「悄悄回主通道」，遥测与基准都会假绿。旧桩在默认调用下仍能工作，是因为端口层只在值非空时转发新键；**角色化调用**（去重/合并判官传 `judge`、标题生成传 `gen`）一定会传 `role`。
- **角色解析在供应商实现内完成**：端口只把调用方显式给出的非空 `model`/`api_base`/`api_key` 原样转发（`role` 亦然），不会替你读 `AI_JUDGE_*` / `AI_GEN_*`，也不会把回退后的主通道值补进来。内置实现按「调用级参数 > 角色级配置 > 主通道」解析；第三方实现若不解析，只能看到调用级 override，角色配置会静默失效。可复用核心纯数据助手 `briefdesk.ai_roles` 的 `resolve_role` 得到同一套回退结果，或至少按相同顺序处理 `role` 与三个 override。
- **空值过滤不是兼容承诺**：它只为「默认调用不破坏旧桩」服务，不承诺角色化调用也能命中旧实现；迁移失败必须响亮，不得静默回退。
- **内部发送计数**：需要接入出境观测的供应商，在真正「发起请求」的边界调用 `briefdesk.ai_egress.record_send_attempt`，并把排队阶段的超时/取消记入 `ai.queue.*`，不要按端口调用次数计数；替身、短路与参数校验失败都不算发送尝试。核心不保证统计覆盖所有第三方插件。

## 配置与密钥

配置继承 `KeyringSettingsBase`，密钥用 `SecretStr` 加 `KEYRING_FIELDS` 声明；解析链与设置页展示共用同一份层定义。

- **配置类**：继承 `briefdesk.settings_base.KeyringSettingsBase`（pydantic-settings），用 `model_config` 设 `env_prefix`；字段注释写清对应环境变量与默认值。
- **密钥字段**：`SecretStr` 类型 + 类级 `KEYRING_FIELDS` 映射（字段名 → 环境变量名）。解析链：**init 参数 > 系统密钥环（keyring）> 环境变量 > 项目 .env > 用户暂存文件（UI「设置」写入的 settings.env）> 默认值**；`repr`/序列化自动掩码。
  - 完整口径见 `briefdesk/settings_base.py` 的 `KeyringSettingsBase` docstring 与 `briefdesk/secrets_store.py` 的模块说明——漏掉「用户暂存文件」这层会让读者误以为设置页保存的密钥不参与解析。
- **密钥写入**：`briefdesk secrets set <NAME>`（CLI）或 UI「设置 → 启动配置」面板底部的「密钥（系统钥匙串）」区；**禁止把真实密钥写进 .env 之外的任何仓库文件、日志或示例**。

### 设置面板

实现 `settings_schema(self, instance=None, *, running=True)` 并转调 `build_settings_schema(<你的 Settings>, instance, running=running, plugin=self.name, ...)`（参考 rag 插件）。

- **运行快照**：`instance`/`running` 由 `PluginManager` 下发——它在你的 setup 成功后经可选的 `settings_instance()` 钩子取运行实例并登记来源快照，设置页展示的 `current`/`source` 才是「本进程正在用的值」；不实现这两个钩子的旧插件仍可用，只是字段不带运行快照（框架按 `running=False` 展示「无运行值」）。
- **字段与文案**：字段类型/默认值/约束/密钥状态由框架统一生成，密钥不回传明文。**文案参数按字段名传**：`labels` / `hints` / `warnings` / `apply_when` 的键是**字段名**（如 `top_k`），只有 `options` 按**环境键名**（如 `LOG_LEVEL`）——按环境键名建前四张字典会恒落空且不报错（字段照常渲染，只是没有你的中文文案）。
- **运行期才采用配置的插件**（采用时点晚于 setup，如 benchmark 的三个运行参数）应改声明两个可选钩子，而不是 `settings_instance()`：

  ```python
  def settings_model(self) -> type[BaseSettings]:
      """动态运行配置：manager 只登记模型类型，不缓存 setup 期实例。"""
      from myplug.config import MySettings

      return MySettings

  def settings_snapshot(self) -> dict[str, Any]:
      """当前活动运行的采用值（**字段名**为键）；没有活动运行返回 {}。

      只读内存：不得读文件、不得构造新实例、不得访问网络——设置页与前端轮询都会调它。
      """
      return {...}
  ```

  manager 会把这些键翻译成环境键并覆盖对应行的 `current`（`source` 下发 `run`），`expected_*` 仍按当前文件解析——于是「本次运行采用」与「下次运行采用」是两个可分辨的答案。没有活动运行时不要给 `current`：拿「按当前文件解析的值」冒充运行值，正是运行中改配置后页面与实际不一致的成因。

### 必填校验

`briefdesk.plugin.config_helpers.validate_required_config(settings, {...})` 统一检查必填项（缺失时一次性列出全部环境变量名），在 setup 抛 `PluginDisabledError`。

## 测试建议

插件测试与仓库现有测试同跑，重点是隔离真实环境与覆盖静态接线。

- **测试位置**：放你自己的包里或随 `tests/` 提交均可；跑法与仓库一致（`python -m pytest tests/`）。
- **默认用 pytest 风格**：测试类不继承 unittest，直接写 `async def test_x()`（`asyncio_mode = "auto"`，见 `pyproject.toml`）；类名须为 `Test*` 才会被收集。
- **共享夹具**：从 `tests/conftest.py` 导入 **`memory_db`**（`:memory:` + `init_schema` 的连接，用例结束自动关闭）、**`temp_db`**（真实文件库**路径**，供走 `get_db`/`get_embed_db` 或备份/恢复的用例自建连接）、**`fake_embed_provider`**（可配 enabled 的嵌入 Provider 工厂，调用 `fake_embed_provider(True)` 取实例）。
- **隔离**：配置隔离用 `patch.object(config, ...)`；模块级单例（`db.get_db`、`stages`、`status`）在用例间需显式复位。
- **unittest 风格（少量历史用例）**：仓库仍有少数用例继承 `unittest.IsolatedAsyncioTestCase`——这些用例依赖 `assertLogs`/`assertNoLogs` 向目标 logger 挂 handler 并临时改级别的语义，改用 `caplog`（走 root handler + propagation）**不等价**，故刻意保留。新写测试无需沿用此风格。
- **不触碰真实环境**：不连真实上游、不写真实密钥、不发真实 AI 请求——用 `unittest.mock.AsyncMock` / `httpx.MockTransport` 打桩（参考 `tests/test_source_robustness.py` 的 SSE 真身测试）。
- **静态守卫**：涉及前端资源或 app.js 接线时，参考 `tests/test_announcements.py::UiWiringTest` 的「读源码断言关键写法」风格补守卫。
