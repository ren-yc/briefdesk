"""AI 供应商插件 — 把 OpenAI 兼容 chat + 嵌入能力注册到核心端口。

setup 构造 Provider 并注册：ctx.ai（服务端口）与 briefdesk.ai_ports（引擎
端口函数转发目标）；teardown 清除注册（幂等）。引擎模块（classify/dedup/
merge）经 ai_ports 端口函数调用，不直接依赖本插件。
"""

from briefdesk.plugin.base import AIProvider, Plugin, PluginContext


class AiProviderPlugin(Plugin, AIProvider):
    """AI 供应商插件（显式实现 Plugin + AIProvider；入口见模块底部 `plugin` 实例）。"""

    name = "ai_provider"
    version = "1.0.0"
    dependencies: tuple[str, ...] = ()
    conflicts: tuple[str, ...] = ()
    core = True  # 核心插件：始终装配，不受 PLUGINS 过滤

    def __init__(self) -> None:
        self._provider: AIProvider | None = None
        self._ctx: PluginContext | None = None

    async def setup(self, ctx: PluginContext) -> None:
        # 延迟导入：仅加载本插件依赖，且便于测试替换
        from briefdesk import ai_ports
        from briefdesk.ai_roles import validate_role_field_map
        from briefdesk.plugins.ai_provider import engine as ai_engine

        # 角色→配置字段映射在注册端口之前校验：映射写错时请求解析会静默回主
        # 通道（拼错的 role 查不到配置段），必须让装配直接失败、根因留在启动
        # 日志里，而不是等第一次判官调用才发现「专用通道没生效」。
        validate_role_field_map()
        provider = ai_engine.Provider()
        self._provider = provider
        self._ctx = ctx
        # 嵌入未启用属持续性条件：setup 时按配置置位/撤销公告（可达性由
        # 运行时 embed 调用失败/成功探测，见 engine.embed_texts）
        await ai_engine.announce_embedding_state()
        # 端口注册（ai_ports + ctx.ai）放在所有可失败步骤之后（契约：
        # 资源获取先于注册，注册之后 setup 不再有可失败步骤——失败窗口
        # 不残留半装配端口，teardown 仅作兜底回收）
        ai_ports.set_ai(provider)
        ctx.ai = provider

    async def activate(self, ctx: PluginContext) -> None: ...

    async def teardown(self) -> None:
        from briefdesk import ai_ports

        ai_ports.set_ai(None)
        # 关闭惰性缓存的 OpenAI 客户端（含备用通道），释放 http 连接池；
        # 幂等：close_clients 内部清空全部缓存并复位信号量
        from briefdesk.plugins.ai_provider import engine as ai_engine

        await ai_engine.close_clients()
        if self._ctx is not None:
            # 清掉自己注册的端口（teardown 幂等回收义务）
            self._ctx.ai = None
            self._ctx = None
        self._provider = None

    # AIProvider 端口（委托给内部 Provider 实例）。
    # 未装配检查用显式 RuntimeError：assert 在 python -O 下被
    # 剥离，届时端口会把 None 当 Provider 用，报错点远离根因。
    def _require_provider(self) -> AIProvider:
        if self._provider is None:
            raise RuntimeError("ai_provider 未完成 setup")
        return self._provider

    async def chat(
        self,
        messages,
        *,
        temperature,
        max_tokens,
        timeout=None,
        max_retries=None,
        role="",
        model="",
        api_base="",
        api_key="",
    ):
        provider = self._require_provider()
        # 只传非空新键：委托层是第三方替换点，空值转发会让旧签名实现 TypeError
        # ——「空值不传」是端口契约的一部分，委托层不能自行把三元组补成完整包。
        extras = {
            name: value
            for name, value in (
                ("role", role),
                ("model", model),
                ("api_base", api_base),
                ("api_key", api_key),
            )
            if value
        }
        return await provider.chat(
            messages,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout,
            max_retries=max_retries,
            **extras,
        )

    async def rag_chat(
        self, messages, *, temperature, max_tokens, model="", api_base="", api_key=""
    ):
        provider = self._require_provider()
        return await provider.rag_chat(
            messages,
            temperature=temperature,
            max_tokens=max_tokens,
            model=model,
            api_base=api_base,
            api_key=api_key,
        )

    async def embed_texts(self, texts):
        provider = self._require_provider()
        return await provider.embed_texts(texts)

    def is_embedding_enabled(self) -> bool:
        return self._provider is not None and self._provider.is_embedding_enabled()

    def embed_model_name(self) -> str:
        return self._require_provider().embed_model_name()


plugin = AiProviderPlugin()
