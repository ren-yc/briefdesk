"""应用配置 — pydantic-settings 从 .env 读取，含默认值。"""

from typing import ClassVar

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import SettingsConfigDict

from briefdesk import paths, settings_env
from briefdesk.settings_base import KeyringSettingsBase

# 推理强度取值：CLI（--reasoning-effort 的 choices）与设置页下拉共用这一份清单，
# 避免两处手抄漂移；新增取值只改这里。
REASONING_EFFORT_VALUES: tuple[str, ...] = (
    "auto",   # 不干预：不发送该参数，交给服务端/模型默认
    "off",    # 尽力关闭思考：发送 "none"
    "omit",   # 永不发送该参数（零探测）
    "minimal", "low", "medium", "high", "xhigh", "max",   # 固定强度
)

# 出站展示名形态替换的取值：启动期校验与设置页下拉共用这一份清单——
# 两处各手抄一份，加一个取值时必然有一处漏改，表现是「保存成功、重启失败」。
PSEUDONYMIZE_NAMES_VALUES: tuple[str, ...] = ("auto", "on", "off")

# 角色通道的枚举清单：空串是「未填写 = 继承主通道」的合法暂存态，设置页下拉
# 必须能提交它（否则清空输入会 422，与启动期接受空串的口径矛盾）。判官条件
# 默认（原始模型/端点非空时 JSON=on、effort=off）只在解析层补，不在配置默认值
# 里写死——写死默认会让「未配置」也看起来像显式配置。
ROLE_JSON_MODE_VALUES: tuple[str, ...] = ("", "auto", "on", "off")
ROLE_REASONING_EFFORT_VALUES: tuple[str, ...] = ("", *REASONING_EFFORT_VALUES)

_ROLE_JSON_MODE_LEGAL = "、".join(repr(value) for value in ROLE_JSON_MODE_VALUES if value)
_ROLE_EFFORT_LEGAL = "、".join(repr(value) for value in ROLE_REASONING_EFFORT_VALUES if value)


class Settings(KeyringSettingsBase):
    """应用配置，从 .env 读取，密钥字段支持系统密钥环。"""

    # 密钥解析链（keyring > 环境变量 > 项目 .env > 用户暂存文件 > 默认值）：
    # 系统密钥环由 CLI `briefdesk secrets set` 写入，见 briefdesk/secrets_store.py
    KEYRING_FIELDS: ClassVar[dict[str, str]] = {
        "ai_api_key": "AI_API_KEY",
        "embed_api_key": "EMBED_API_KEY",
        "ai_judge_api_key": "AI_JUDGE_API_KEY",
        "ai_gen_api_key": "AI_GEN_API_KEY",
    }
    plugins: list[str] = Field(default=[], alias="PLUGINS")
    """可选插件（消息源 / ocr / benchmark 等）的显式启用名列表（JSON 数组，
    无通配语义）。核心插件（ai_provider/classify/dedup/merge/rag/calendar/
    reminders）不受本开关控制、始终装配；可选插件不列出即禁用，
    亦可在设置页「插件」面板逐个开关。"""

    plugins_required: list[str] = Field(default=[], alias="PLUGINS_REQUIRED")
    """必选插件名列表（JSON 数组，实际只对可选插件有意义——核心插件恒
    装配）：其 setup/activate 失败视为致命（抛 PluginError 中止启动），
    其余插件失败仅禁用并继续。"""

    plugin_path: str = Field(default="", alias="PLUGIN_PATH")
    """开发期插件目录：目录下每个 *.py 文件暴露 `plugin` 实例即被
    PluginManager 加载（免打包）；留空 = 不扫描。"""

    ai_api_key: SecretStr = Field(default=SecretStr(""), alias="AI_API_KEY")
    ai_api_base: str = Field(default="https://api.deepseek.com", alias="AI_API_BASE")
    ai_model: str = Field(default="deepseek-v4-flash", alias="AI_MODEL")
    ai_max_concurrency: int = Field(default=4, alias="AI_MAX_CONCURRENCY", ge=0)
    """AI 请求最大并发（chat 与嵌入共用），0 = 不限制。默认 4：不设限时大回填
    会一次性放行全部批次形成请求风暴（429 → 整批 failed → 钉窗重拉放大）。"""

    ai_reasoning_effort: str = Field(default="auto", alias="AI_REASONING_EFFORT")
    """推理强度意图（取值见 REASONING_EFFORT_VALUES）。

    auto：不发送 reasoning_effort，交给服务端/模型默认（改造前 AI_DISABLE_THINKING
    为 false 时的行为）；off：发送 "none" 尽力关闭思考——该参数在 OpenAI 规范里是
    Optional、取值又是 model-dependent，第三方兼容端点差异更大，故端点明确拒收时由
    ai_provider 改为不发送（见 engine 的降级路径）；omit：永不发送；其余固定发送。
    非法值在启动期报错（响亮失败，避免拼错后静默按 auto 处理）。"""

    @field_validator("ai_reasoning_effort")
    @classmethod
    def _validate_reasoning_effort(cls, value: str) -> str:
        if value not in REASONING_EFFORT_VALUES:
            raise ValueError(
                f"非法取值 {value!r}；可选：{'、'.join(REASONING_EFFORT_VALUES)}"
            )
        return value

    ai_json_mode: str = Field(default="auto", alias="AI_JSON_MODE")
    """JSON 严格输出模式（response_format={"type": "json_object"}）：
    auto（默认，按现有启发式）/ on（强制开启）/ off（强制关闭）。
    自动启发式：ollama 兼容端点（AI_API_KEY == "ollama"）或
    deepseek-v4 系列模型。非默认 key 的 ollama 端点或其它支持
    json_object 的模型可用 on 强制开启。"""

    # ── 角色通道（判官 / 生成）配置段 ──
    # 两组字段同构：模型/端点/Key/JSON/推理强度/并发上限。全部留空 = 继承主
    # 通道（Key 空 = 继承主 Key），未配置时行为与只有主通道的旧版本逐字节一致。
    # 判官组的 JSON/推理强度在解析层还有一个「条件默认」：只有原始模型或端点
    # 非空时才默认 on/off——不能放进这里当默认值，否则未配置也会被当成显式。
    ai_judge_model: str = Field(default="", alias="AI_JUDGE_MODEL")
    """判官通道模型名；留空继承 AI_MODEL。判官调用由去重判票与合并判定使用。"""

    ai_judge_api_base: str = Field(default="", alias="AI_JUDGE_API_BASE")
    """判官通道端点；留空继承 AI_API_BASE。"""
    ai_judge_api_key: SecretStr = Field(default=SecretStr(""), alias="AI_JUDGE_API_KEY")
    """判官通道 API Key；留空继承 AI_API_KEY，登记在系统密钥环。"""
    ai_judge_json_mode: str = Field(default="", alias="AI_JUDGE_JSON_MODE")
    """判官通道 JSON 严格输出（ROLE_JSON_MODE_VALUES）。

    留空 = 未填写：原始模型或端点非空时按判官条件默认 on（判官输出是裸 JSON
    对象，严格模式是对齐前提）；否则继承主通道。显式 auto/on/off 覆盖条件默认。
    """
    ai_judge_reasoning_effort: str = Field(
        default="", alias="AI_JUDGE_REASONING_EFFORT"
    )
    """判官通道推理强度（ROLE_REASONING_EFFORT_VALUES）。

    留空 = 未填写：原始模型或端点非空时按判官条件默认 off（判官只回一个布尔，
    思考过程纯增加锁内耗时）；否则继承主通道。
    """
    ai_judge_max_concurrency: int | None = Field(
        default=0, alias="AI_JUDGE_MAX_CONCURRENCY", ge=0
    )
    """判官通道并发上限：0 = 只有主通道全局层；留空 = 继承主并发；正数为此
    通道单独许可。判官默认不当激活条件，未配置该角色时不会凭空建通道层。"""

    ai_gen_model: str = Field(default="", alias="AI_GEN_MODEL")
    """生成通道（合并后重拟标题）模型名；留空继承 AI_MODEL。"""
    ai_gen_api_base: str = Field(default="", alias="AI_GEN_API_BASE")
    """生成通道端点；留空继承 AI_API_BASE。"""
    ai_gen_api_key: SecretStr = Field(default=SecretStr(""), alias="AI_GEN_API_KEY")
    """生成通道 API Key；留空继承 AI_API_KEY，登记在系统密钥环。"""
    ai_gen_json_mode: str = Field(default="", alias="AI_GEN_JSON_MODE")
    """生成通道 JSON 严格输出（ROLE_JSON_MODE_VALUES）；留空继承主通道。"""
    ai_gen_reasoning_effort: str = Field(
        default="", alias="AI_GEN_REASONING_EFFORT"
    )
    """生成通道推理强度（ROLE_REASONING_EFFORT_VALUES）；留空继承主通道。"""
    ai_gen_max_concurrency: int | None = Field(
        default=1, alias="AI_GEN_MAX_CONCURRENCY", ge=0
    )
    """生成通道并发上限：激活后默认 1（慢生成不占满全局预算）；0 = 只有全局层；
    留空 = 继承主并发。缺省 1 只在该角色被配置激活时生效——只带 role=gen 的调用
    不会因此被串行化。"""

    @field_validator("ai_judge_json_mode", "ai_gen_json_mode")
    @classmethod
    def _validate_role_json_mode(cls, value: str) -> str:
        # 空串是「未填写 = 继承」，不是拼错；不做大小写归一（AUTO 是强拼错信号）。
        if value not in ROLE_JSON_MODE_VALUES:
            raise ValueError(
                f"非法取值 {value!r}；可选：{_ROLE_JSON_MODE_LEGAL}（留空 = 继承主通道）"
            )
        return value

    @field_validator("ai_judge_reasoning_effort", "ai_gen_reasoning_effort")
    @classmethod
    def _validate_role_reasoning_effort(cls, value: str) -> str:
        if value not in ROLE_REASONING_EFFORT_VALUES:
            raise ValueError(
                f"非法取值 {value!r}；可选：{_ROLE_EFFORT_LEGAL}（留空 = 继承主通道）"
            )
        return value

    @field_validator(
        "ai_judge_max_concurrency", "ai_gen_max_concurrency", mode="before"
    )
    @classmethod
    def _blank_role_concurrency_means_inherit(cls, value: object) -> object:
        # 设置页把「未填写」存成空串，必须解析成 None（继承主并发）而不是
        # -1/0：0 在这里是「只有全局层」的显式语义，两者不能混。
        if isinstance(value, str) and not value.strip():
            return None
        return value

    ai_vision_enabled: bool = Field(default=False, alias="AI_VISION_ENABLED")
    """主模型支持图片输入（视觉模型）时开启：含图消息将 OCR 文本连同图片
    一并送入 AI_MODEL 分类（vision 路由）；关闭时维持纯文本 OCR 路径（现状）。
    图片字节由 enrich（ocr 插件）下载缩放后随批传递——需启用 ocr 插件；
    请求级失败自动降级纯文本重试并置公告提示。"""

    ai_vision_max_images: int = Field(
        default=4, alias="AI_VISION_MAX_IMAGES", ge=1, le=20
    )
    """单条消息随分类请求附图的上限：多图消息超出部分只发 OCR 文本；
    单次请求另有图片总量预算兜底（classify 引擎内 _MAX_IMAGES_PER_REQUEST）。"""

    ai_pseudonymize_names: str = Field(
        default="auto", alias="AI_PSEUDONYMIZE_NAMES"
    )
    """出站展示名形态替换开关（取值见 PSEUDONYMIZE_NAMES_VALUES）。

    auto（默认）：只在**生效端点**为远端时启用——本地端点（同机 ollama 等）不改写
    输入，本地进程不出境，改写只会让分类结果与本机库里的原值对不上；on：强制启用；
    off：强制关闭。空串与未设置一样按 auto：设置页/暂存层把「未填写」存成空值，
    把空串当非法值会让「清空输入」变成下次启动失败。

    语义边界：它是**出站展示名的形态替换**，把姓名/群名这类自由文本标识换成稳定
    化名再送出去，不是全字段匿名——正文内容、编号、结构化字段都不动，也不覆盖
    既有的手机号/邮箱脱敏。

    非法值在启动期报错（响亮失败，避免拼错后静默按 auto 处理）。"""

    @field_validator("ai_pseudonymize_names")
    @classmethod
    def _validate_pseudonymize_names(cls, value: str) -> str:
        normalized = value.strip()
        # 空白（含空串）按「未填写」处理：暂存文件里 `KEY=` 读回的就是空串，
        # 那是设置页把该项清空后的正常形态，不是拼错。
        if not normalized:
            return "auto"
        # 不做大小写归一：`AUTO` 在这里是拼错的强信号，静默接受会让用户以为
        # off 已经生效。
        if normalized not in PSEUDONYMIZE_NAMES_VALUES:
            raise ValueError(
                f"非法取值 {value!r}；可选：{'、'.join(PSEUDONYMIZE_NAMES_VALUES)}"
                "（留空等于 auto）"
            )
        return normalized

    # RAG 问答专用模型通道（RAG_MODEL/RAG_API_BASE/RAG_API_KEY）不在此声明：
    # `RAG_` 前缀归 rag 插件所有，三项由 briefdesk/plugins/rag/config.py 承载，
    # 经 ai_ports.rag_chat 的 override 参数下传（见该模块 docstring）。

    max_classify_tokens: int = Field(default=8192, alias="MAX_CLASSIFY_TOKENS", gt=0)

    backfill_hours: int = Field(default=24, alias="BACKFILL_HOURS", ge=-1)
    """自动回填窗口（小时）；-1 = 拉取全部历史（见 .env.example 警告）。"""

    ignored_expiry_hours: int = Field(default=0, alias="IGNORED_EXPIRY_HOURS", ge=0)
    """已忽略条目过期小时数，0 = 禁用清理。"""

    ignore_self: bool = Field(default=True, alias="IGNORE_SELF")
    """过滤本账号自己发送的消息（所有消息入口：SSE 实时 + REST 回填）。
    weflow / weflow-legacy REST 按 isSend 判定；两源的 SSE 上游都不推自消息
    （weflow-server 推送端据 isSend=1 主动跳过，weflow-legacy 的 SSE 上游已不
    推送）。qqflow REST 先按 isSend（上游 40013 方向列归一化为 {0,1}）判，
    isSend=0 时再按自身 UID（u_<QQFLOW_QQ>）兜底——部分 QQ 版本缺该列；
    SSE 事件无发送者标识，需按消息回查 REST。"""

    realtime_batch_max_count: int = Field(
        default=1, alias="REALTIME_BATCH_MAX_COUNT", gt=0
    )
    realtime_batch_timeout_ms: int = Field(
        default=180000, alias="REALTIME_BATCH_TIMEOUT_MS", gt=0
    )
    realtime_burst_debounce_seconds: int = Field(
        default=25, alias="REALTIME_BURST_DEBOUNCE_SECONDS", ge=0, le=300
    )
    """实时流按会话隔离的同人连发静默防抖秒数（默认 25，范围 0-300）。
    设为 0 时关闭防抖，严格退回既有 REALTIME_BATCH_MAX_COUNT /
    REALTIME_BATCH_TIMEOUT_MS 行为；大于 0 时同会话内同发送者连发在静默期满、
    换人或触达条数/字符/最长总等待硬上限时成组刷出。"""
    backfill_batch_max_count: int = Field(
        default=10, alias="BACKFILL_BATCH_MAX_COUNT", gt=0
    )

    poll_overlap_seconds: int = Field(default=300, alias="POLL_OVERLAP_SECONDS", ge=0)
    """增量轮询窗口与上次水位之间的重叠秒数：吸收边界秒、时钟偏差与
    翻页期间上游插入导致的 offset 漂移；重叠部分由 processed_messages
    去重，无 AI 开销。"""

    poll_interval_seconds: int = Field(default=0, alias="POLL_INTERVAL_SECONDS", ge=0)
    """周期同步间隔（秒），0 = 禁用（默认，保持纯手动/启动期同步）。
    SSE 断连/监听死亡窗口的消息补齐兜底：>0 时按该周期自动触发与
    /api/sync 同路径的同步（进行中互斥）。"""

    dedup_similarity_threshold: float = Field(
        default=0.07, alias="DEDUP_SIMILARITY_THRESHOLD", ge=0, le=1
    )
    """标题字符 bigram Jaccard 的候选门阈值。

    取值来自 dedup 用例集的自有 item 对标定（召回真值口径）：0.07 时 same 对
    放行约九成、负例放行约九成九；旧值 0.3 是单字符交/min 口径的经验值，换
    bigram 后分布整体左移，沿用会让无嵌入部署的召回掉到两成。重标定流程见
    scripts/recalibrate_similarity.py。
    """

    # 嵌入向量去重（可选）：EMBED_API_BASE 留空则整体禁用，回退到字符重叠预过滤
    embed_api_base: str = Field(default="", alias="EMBED_API_BASE")
    """嵌入向量去重（可选）：EMBED_API_BASE 留空则整体禁用，回退到字符重叠预过滤。"""
    embed_model: str = Field(default="", alias="EMBED_MODEL")
    embed_api_key: SecretStr = Field(default=SecretStr(""), alias="EMBED_API_KEY")
    embed_batch_size: int = Field(default=20, alias="EMBED_BATCH_SIZE", gt=0)
    context_shadow_enabled: bool = Field(default=False, alias="CONTEXT_SHADOW_ENABLED")
    context_recall_threshold: float = Field(
        default=-1.0, alias="CONTEXT_RECALL_THRESHOLD", ge=-1, le=1, allow_inf_nan=False
    )
    context_attach_threshold: float = Field(
        default=-1.0, alias="CONTEXT_ATTACH_THRESHOLD", ge=-1, le=1, allow_inf_nan=False
    )
    dedup_embed_threshold: float = Field(
        default=0.80, alias="DEDUP_EMBED_THRESHOLD", ge=0, le=1
    )
    dedup_embed_top_k: int = Field(default=3, alias="DEDUP_EMBED_TOP_K", gt=0)
    dedup_strong_threshold: float = Field(
        default=0.99, alias="DEDUP_STRONG_THRESHOLD", ge=0, le=1
    )
    """同文本短路阈值：候选相似度 ≥ 此值时视为同文本，AI 判 SAME 即直接判重，
    不参与多数票（防被高相似但不同话题的干扰候选稀释成平票而漏判）。"""
    dedup_embed_fallback_threshold: float = Field(
        default=0.65, alias="DEDUP_EMBED_FALLBACK_THRESHOLD", ge=0, le=1
    )
    """低置信复核阈值：余弦候选相似度落在 [fallback, DEDUP_EMBED_THRESHOLD)
    区间且无正常候选时，全员判 SAME 才判重（弱候选复核通道）——覆盖中段
    相似度、低于门禁但确实重复的情形。"""

    merge_window_minutes: int = Field(default=10, alias="MERGE_WINDOW_MINUTES", ge=0)
    """会话内同话题片段合并（同一话题多条消息→一张卡）：窗口内、同会话同类别
    的相邻卡片经 AI 判官判定合并；0 = 禁用合并。"""
    merge_max_candidates: int = Field(default=3, alias="MERGE_MAX_CANDIDATES", gt=0)

    merge_prefilter_threshold: float = Field(
        default=-1.0, alias="MERGE_PREFILTER_THRESHOLD", ge=-1.0, le=1.0
    )
    """合并判官余弦预筛门（判官减负，与 dedup 阈值体系独立命名/取值）。

    候选对余弦（嵌入未启用/向量缺失时跳过预筛、照常判官）低于该阈值的
    直接判不合并，不经 AI——门限须由余弦-真值记录的 ROC 标定产生（保
    99.5% 真阳性的安全下限；互补片段余弦天然低，不可拍脑袋或借用 dedup
    体系数值）。默认 -1 = 关闭（预筛不生效，全部候选照常走判官）：阈值
    未标定前显式关闭，benchmark merge 指标不降是开启前提（漏掉真合并
    会拉低合并判定质量，跑基准对照后才能定）。
    """

    db_path: str = Field(default_factory=lambda: str(paths.database_path()), alias="DB_PATH")
    """SQLite 文件路径；默认在平台用户数据目录（`paths.database_path()`，Windows
    `%LOCALAPPDATA%\\briefdesk\\data\\briefdesk.sqlite`）。必须是 `str(...)` 包装：
    字段类型是 str 且 pydantic-settings 对默认值开启 validate_default，工厂直接返回
    Path 会在实例化期抛 ValidationError；也不得写成 `default=str(...)`——那会在类定义
    期冻结，令 `BRIEFDESK_DATA_DIR` 只能在 import 前生效。显式 `DB_PATH` 完全覆盖默认值
    （相对路径按 cwd 解析、`~` 不展开）。"""
    server_port: int = Field(default=3000, alias="SERVER_PORT", ge=1, le=65535)
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")
    """日志级别（DEBUG / INFO / WARNING / ERROR / CRITICAL），由 logger.py 读取。"""

    telemetry_enabled: bool = Field(default=True, alias="TELEMETRY_ENABLED")
    """本地运行指标（遥测）开关：关闭后不再计数、不再落盘，已落盘的指标文件
    保留不动——关闭不等于清理；清理挂在落盘上，因此关闭期间也不会淘汰旧文件，
    重新开启后按保留期补删。

    重启后生效（配置是启动期单例，与其它设置项同口径）。默认开启：记录只含
    计数与耗时、不含消息正文，且判定门限的标定与故障诊断都依赖真实运行积累
    的数据。开关只约束本进程，基准子进程按它自己的配置解析。"""

    model_config: ClassVar[SettingsConfigDict] = {"populate_by_name": True}


def _load_config() -> Settings:
    """实例化 Settings，把 pydantic 校验异常包装为信息明确的 RuntimeError。

    裸 ValidationError 的栈对「.env 写错一个值」的场景过于晦涩；包装后
    保留原始错误文本（str(e) 含逐字段原因）并直接给出修复指引。
    """
    try:
        return Settings()
    except Exception as e:
        raise RuntimeError(
            "配置校验失败：请检查 .env / 环境变量的取值与格式"
            f"（原始错误：{e}）"
        ) from e


config = _load_config()

# 启动快照来源：与 config 同时点反推并缓存，供设置页展示。
# 运行期改文件不会改变本进程实际生效的值（配置无热应用），
# 「下次启动生效」由设置页的 expected_* 单独表达。
settings_env.capture_startup_sources(Settings)
