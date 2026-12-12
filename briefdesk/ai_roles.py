"""AI 角色通道的纯数据解析 — 配置 → 生效参数/预算/来源，不含客户端与许可。

为什么单独成模块：设置页的「启动快照」、基准父子进程的生效档案和供应商引擎的
请求解析必须对同一份配置给出同一个答案。三处各写一份回退顺序，改一处漏两处时
表现是「设置页显示 A、实际发到 B」这类静默漂移，而不是报错。本模块只做纯数据
计算：不构造 OpenAI 客户端、不申请并发许可、不 import 供应商实现——核心模块被
静态依赖插件实现会被依赖方向守卫拦下，且设置页 GET 不应有网络副作用。

解析顺序（逐字段，不把三元组当一个原子包）：调用级参数 > role 级配置 >
主通道。JSON/推理强度的顺序再插一层「判官条件默认」：只有判官角色的**原始**
模型或端点非空时才生效，且显式写出的 role 值（含 auto）优先于它。看回退后的
端点会令未配置 judge 的部署在继承主端点时莫名打开严格 JSON、改变主通道输入。

基准子进程的生效档案用同一套原始值：`build_profile`/`apply_profile` 只编码
五个非密钥字段的 `unset`/`inherit`/`explicit` 状态。空串无法表达「未设置」——
它会被读成继承主通道，把未激活角色的缺省预算（生成角色缺省 1）变成继承主
预算，父子进程因此跑出不同的并发峰值。
"""

from __future__ import annotations

import ipaddress
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from briefdesk import ai_ports
from briefdesk.config import Settings

# role → 逻辑字段 → Settings 字段名。供应商 setup 与请求解析共用这一份，避免
# 两处手抄后新增字段时只改一边。classify 是保留角色：没有独立配置段，生效参数
# 恒回主通道（导出/历史行为不变）。
ROLE_FIELDS: dict[str, dict[str, str]] = {
    ai_ports.ROLE_JUDGE: {
        "model": "ai_judge_model",
        "api_base": "ai_judge_api_base",
        "api_key": "ai_judge_api_key",
        "json_mode": "ai_judge_json_mode",
        "reasoning_effort": "ai_judge_reasoning_effort",
        "max_concurrency": "ai_judge_max_concurrency",
    },
    ai_ports.ROLE_GEN: {
        "model": "ai_gen_model",
        "api_base": "ai_gen_api_base",
        "api_key": "ai_gen_api_key",
        "json_mode": "ai_gen_json_mode",
        "reasoning_effort": "ai_gen_reasoning_effort",
        "max_concurrency": "ai_gen_max_concurrency",
    },
}

# 角色配置段的全部逻辑字段（校验映射用；api_key 不进生效档案——它不由父进程
# 解密注入，见 _PROFILE_FIELDS 的说明）。
_ROLE_LOGICAL_FIELDS: tuple[str, ...] = (
    "model",
    "api_base",
    "api_key",
    "json_mode",
    "reasoning_effort",
    "max_concurrency",
)

# 生效档案覆盖的非密钥字段（密钥不从父进程解密注入，父环境原有同名变量自然
# 继承；把 Key 编进档案等于把明文写进另一个进程的环境变量）。
_PROFILE_FIELDS: tuple[str, ...] = (
    "model",
    "api_base",
    "json_mode",
    "reasoning_effort",
    "max_concurrency",
)

_PROFILE_STATES = frozenset({"unset", "inherit", "explicit"})


def validate_role_field_map() -> None:
    """校验 role → 字段映射：未知角色或模型上不存在的字段一律响亮失败。

    为什么在供应商 setup 校验：映射写错时请求解析会静默落到主通道（拼错的
    role 名查不到配置段），而这类错误不该等到第一次判官调用才以「配置没生效」
    的形式被用户发现。启动期直接中止装配，根因暴露在日志里。
    """
    legal_roles = {ai_ports.ROLE_JUDGE, ai_ports.ROLE_GEN}
    for role, fields in ROLE_FIELDS.items():
        if role not in legal_roles:
            raise RuntimeError(f"AI 角色映射含未知角色: {role!r}")
        for logical, field_name in fields.items():
            if logical not in _ROLE_LOGICAL_FIELDS:
                raise RuntimeError(f"AI 角色 {role!r} 的字段映射含未知逻辑字段: {logical!r}")
            if field_name not in Settings.model_fields:
                raise RuntimeError(
                    f"AI 角色 {role!r} 的字段映射指向不存在的配置项: {field_name!r}"
                )


def _raw_str(value: object) -> str:
    """把配置值规范成去首尾空白的字符串；SecretStr 取明文后再判空。"""
    if value is None:
        return ""
    getter = getattr(value, "get_secret_value", None)
    if callable(getter):
        value = getter()
    return str(value).strip()


def _raw_concurrency(value: int | None) -> int | None:
    """通道预算原始值：空值（None）表示继承主预算，0 表示不限制。"""
    if value is None:
        return None
    return int(value)  # pydantic 已保证 int|None


def _field_default(settings: Settings, field_name: str) -> Any:
    """该配置项在模型声明里的默认值（档案未激活时恢复用）。"""
    return type(settings).model_fields[field_name].default


@dataclass(frozen=True)
class RoleConfig:
    """一个角色通道的原始配置与生效参数（不含调用级参数）。

    `api_key` 是明文，只供供应商引擎构造备用客户端；它绝不能进日志、错误
    消息或报告快照——对外展示请用 `role_report_snapshot` / `role_ui_snapshot`。
    """

    role: str
    active: bool
    """该角色是否被配置激活（决定是否建通道层与冻结生效档案）。
    单有调用级 `role=` 不算激活：标题生成等旧调用会带着角色名但不该凭空多出
    一层串行预算。"""
    model: str
    api_base: str
    api_key: str
    has_api_key: bool
    json_mode: str
    reasoning_effort: str
    max_concurrency: int | None
    concurrency_state: str
    judge_defaults: bool
    allow_local_json_auto: bool
    use_main_client: bool
    raw_model: str
    raw_api_base: str
    raw_json_mode: str
    raw_reasoning_effort: str
    raw_max_concurrency: int | None

    def channel_limit(self, main_limit: int) -> int | None:
        """通道层的并发上限；None 表示没有通道层（不限制）。

        - 未激活：不建通道层（旧行为零漂移）；
        - 继承主预算：主通道不限制时同样没有通道层；
        - 显式 0：只有全局层；
        - 显式正数：通道层上限。
        """
        if self.concurrency_state == "inherit":
            return main_limit if main_limit > 0 else None
        if self.max_concurrency is None or self.max_concurrency <= 0:
            return None
        return self.max_concurrency


def resolve_role(settings: Settings, role: str) -> RoleConfig:
    """解析一个配置角色（judge/gen）的原始值与生效参数。

    未知角色直接 ValueError（与端口层同一套合法值清单）：拼错的 role 静默回
    主通道会让「以为切了专用端点」的调用把数据发到主端点。
    """
    role = ai_ports.validate_role(role)
    fields = ROLE_FIELDS.get(role)
    if fields is None:
        raise ValueError(
            f"角色 {role!r} 没有独立配置段（可解析角色: "
            f"{'/'.join(sorted(ROLE_FIELDS))}）"
        )
    raw_model = _raw_str(getattr(settings, fields["model"]))
    raw_api_base = _raw_str(getattr(settings, fields["api_base"]))
    raw_api_key = _raw_str(getattr(settings, fields["api_key"]))
    raw_json_mode = _raw_str(getattr(settings, fields["json_mode"]))
    raw_effort = _raw_str(getattr(settings, fields["reasoning_effort"]))
    raw_concurrency = _raw_concurrency(getattr(settings, fields["max_concurrency"]))
    provided = set(settings.model_fields_set)

    main_model = settings.ai_model
    main_base = settings.ai_api_base
    main_key = settings.ai_api_key.get_secret_value()
    main_json_mode = settings.ai_json_mode
    main_effort = settings.ai_reasoning_effort

    judge_defaults = role == ai_ports.ROLE_JUDGE and bool(raw_api_base or raw_model)
    # 激活条件里的「显式非空并发」必须是**本进程显式提供**的值：模型声明的
    # 缺省 1 只描述「激活后用什么预算」，不能让一个什么都没配的部署因为读了
    # 默认值就把标题生成串行化。
    explicit_concurrency = (
        fields["max_concurrency"] in provided and raw_concurrency is not None
    )
    active = bool(
        raw_model
        or raw_api_base
        or raw_api_key
        or raw_json_mode
        or raw_effort
        or explicit_concurrency
    )

    # 预算来源与激活状态分开保存：显式空值（显式继承）在角色未激活时也必须保留，
    # 否则「只设了空并发 + 调用级参数触发激活」时父子进程会得到不同的通道层。
    # 未显式提供时，只有角色已激活才把模型缺省值（判官 0 / 生成 1）记成显式预算。
    concurrency_provided = fields["max_concurrency"] in provided
    if concurrency_provided:
        concurrency_state = "inherit" if raw_concurrency is None else "explicit"
    elif active:
        concurrency_state = "explicit"
    else:
        concurrency_state = "unset"

    model = raw_model or main_model
    api_base = raw_api_base or main_base
    api_key = raw_api_key or main_key
    if raw_json_mode:
        json_mode = raw_json_mode
    elif judge_defaults:
        json_mode = "on"
    else:
        json_mode = main_json_mode
    if raw_effort:
        effort = raw_effort
    elif judge_defaults:
        effort = "off"
    else:
        effort = main_effort
    use_main = api_base == main_base and api_key == main_key
    return RoleConfig(
        role=role,
        active=active,
        model=model,
        api_base=api_base,
        api_key=api_key,
        has_api_key=bool(api_key),
        json_mode=json_mode,
        reasoning_effort=effort,
        max_concurrency=raw_concurrency,
        concurrency_state=concurrency_state,
        judge_defaults=judge_defaults,
        allow_local_json_auto=bool(raw_model or raw_api_base),
        use_main_client=use_main,
        raw_model=raw_model,
        raw_api_base=raw_api_base,
        raw_json_mode=raw_json_mode,
        raw_reasoning_effort=raw_effort,
        raw_max_concurrency=raw_concurrency,
    )


def resolve_roles(settings: Settings) -> dict[str, RoleConfig]:
    """全部配置角色的解析结果（设置页与报告快照共用一份遍历口径）。"""
    return {role: resolve_role(settings, role) for role in ROLE_FIELDS}


# ── 基准父子进程的生效档案 ──


def build_profile(settings: Settings) -> dict[str, dict[str, dict[str, Any]]]:
    """把当前生效的角色配置冻结成可下传的 JSON 档案（不含 Key）。

    每个角色五项非密钥字段各带一个状态：

    - `unset`：该角色未被激活，子进程必须保持「未设置」——否则子进程会从
      env 里看到被显式写出的键而把角色当成已激活；
    - `inherit`：显式留空，子进程按继承主通道解析；
    - `explicit`：子进程直接采用随状态给出的值（含模型缺省预算，如生成角色
      缺省 1：它的含义是「激活后峰值 1」，不是「继承主预算」）。
    """
    profile: dict[str, dict[str, dict[str, Any]]] = {}
    for role in ROLE_FIELDS:
        resolved = resolve_role(settings, role)
        entry: dict[str, dict[str, Any]] = {}
        if not resolved.active:
            entry = {field: {"state": "unset"} for field in _PROFILE_FIELDS}
            # 显式空并发 = 继承主预算，这条来源在未激活角色上也要保留：若写成
            # unset，子进程会恢复模型缺省值（生成角色为 1），调用级参数触发
            # 激活后两边建出不同的通道层。字符串字段的「空」与「未设置」在
            # 生效值上等价，只有处理方式不同，仍按 unset 记录。
            if resolved.concurrency_state == "inherit":
                entry["max_concurrency"] = {"state": "inherit"}
            profile[role] = entry
            continue
        raw_by_field = {
            "model": resolved.raw_model,
            "api_base": resolved.raw_api_base,
            "json_mode": resolved.raw_json_mode,
            "reasoning_effort": resolved.raw_reasoning_effort,
        }
        for field, value in raw_by_field.items():
            entry[field] = (
                {"state": "explicit", "value": value}
                if value
                else {"state": "inherit"}
            )
        entry["max_concurrency"] = (
            {"state": "explicit", "value": resolved.raw_max_concurrency}
            if resolved.raw_max_concurrency is not None
            else {"state": "inherit"}
        )
        profile[role] = entry
    return profile


def apply_profile(settings: Settings, profile: Mapping[str, Any]) -> None:
    """把父进程冻结的生效档案应用到子进程已加载的 Settings。

    「先应用档案再解析请求」：子进程自己的 Settings 只是从 env 读出的值，空串
    与缺省的差别（显式继承 vs 未设置）在 env 里表达不出来。档案应用后，逐字段
    的显式来源标记（`model_fields_set`）与父进程一致，请求解析才对同一份实验
    配置给出相同的通道预算与峰值。

    档案缺项（旧父进程/CLI 直跑）保持子进程环境解析结果不变，不假装某种状态。
    """
    if not isinstance(profile, Mapping):
        raise TypeError("BRIEFDESK_BENCH_AI_PROFILE 须为 JSON 对象")
    fields_set = set(settings.model_fields_set)
    for role, fields in ROLE_FIELDS.items():
        raw_entry = profile.get(role)
        if not isinstance(raw_entry, Mapping):
            continue
        for logical, field_name in fields.items():
            raw_state = raw_entry.get(logical)
            if not isinstance(raw_state, Mapping):
                continue
            state = raw_state.get("state")
            if state not in _PROFILE_STATES:
                raise ValueError(f"AI 生效档案状态非法: {role}.{logical}={state!r}")
            if state == "unset":
                setattr(settings, field_name, _field_default(settings, field_name))
                fields_set.discard(field_name)
            elif state == "inherit":
                setattr(settings, field_name, None if logical == "max_concurrency" else "")
                fields_set.add(field_name)
            else:
                setattr(settings, field_name, raw_state.get("value"))
                fields_set.add(field_name)
    settings.__pydantic_fields_set__ = fields_set


# ── 脱敏快照 ──


def provider_label(api_base: str) -> str:
    """端点的脱敏归类：只输出 `ollama` / `deepseek` / `custom`，空配置输出空串。

    为什么报告与快照需要这一位：同一个模型名打到本机 ollama 与云端 API 的结果
    不可互比，而只看模型名会让两轮看起来同配置、实为不同供应商；直接记完整
    URL 又含主机名与端口（内网自建服务时就是内网拓扑），属隐私面。枚举是这两
    者之间唯一站得住的取舍。

    解析用 `urlsplit`：无 scheme 的写法（`localhost:11434`）会被当成
    scheme='localhost'、hostname 为 None → 归 `custom`。不猜、不补 scheme——
    补出来的归类会让读者误信「这就是本机 ollama」。
    """
    if not api_base:
        return ""
    try:
        parsed = urlsplit(api_base)
        port = parsed.port
    except ValueError:
        # 端口越界等畸形 URL：降级 custom，绝不让快照因为一行配置而失败
        return "custom"
    host = (parsed.hostname or "").lower()
    if port == 11434 or "ollama" in host:
        return "ollama"
    if "deepseek" in host:
        return "deepseek"
    return "custom"


def redacted_endpoint(api_base: str) -> str:
    """可展示的端点：去掉凭据段与 query/fragment，保留 scheme/host/port/path。

    设置页展示 role 生效端点时使用。判定与展示必须同源：这里只剥掉可能携带
    秘密或追踪参数的部分，不重写主机名，读者仍能判断请求打到哪个服务。
    畸形 URL 与无 scheme 写法不原样回显（避免把可疑串当承诺），统一给占位。
    """
    if not api_base:
        return ""
    try:
        parsed = urlsplit(api_base)
        port = parsed.port
    except ValueError:
        return "（无法解析）"
    if parsed.scheme not in ("http", "https"):
        return "（自定义端点）"
    host = parsed.hostname or ""
    if not host:
        return "（自定义端点）"
    try:
        # IPv6 字面量回拼需要方括号，否则展示串有歧义
        ipaddress.ip_address(host)
        host_text = f"[{host}]" if ":" in host else host
    except ValueError:
        host_text = host
    netloc = f"{host_text}:{port}" if port is not None else host_text
    return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))


def role_report_snapshot(settings: Settings) -> dict[str, dict[str, Any]]:
    """报告用角色快照：只含供应商枚举、模型、JSON/effort、预算与激活状态。

    禁 Key/URL/host/port：报告 JSON 会长期留在用户目录、也可能被贴进 issue。
    """
    snapshot: dict[str, dict[str, Any]] = {}
    for role, resolved in resolve_roles(settings).items():
        snapshot[role] = {
            "active": resolved.active,
            "provider": provider_label(resolved.api_base),
            "model": resolved.model,
            "json_mode": resolved.json_mode,
            "reasoning_effort": resolved.reasoning_effort,
            "max_concurrency": resolved.max_concurrency,
            "concurrency_state": resolved.concurrency_state,
        }
    return snapshot


def role_ui_snapshot(settings: Settings) -> dict[str, dict[str, Any]]:
    """设置页「启动快照」用角色摘要：带脱敏端点与继承状态，不含 Key。

    与报告快照分开：这里允许展示端点（方便核对「判官到底发到哪」），报告不允许
    （会外带主机拓扑）。复用同一份请求 payload 会让两处口径互相绑架。
    """
    snapshot: dict[str, dict[str, Any]] = {}
    for role, resolved in resolve_roles(settings).items():
        snapshot[role] = {
            "active": resolved.active,
            "model": resolved.model,
            "api_endpoint": redacted_endpoint(resolved.api_base),
            "model_inherited": not resolved.raw_model,
            "api_base_inherited": not resolved.raw_api_base,
            "json_mode": resolved.json_mode,
            "reasoning_effort": resolved.reasoning_effort,
            "max_concurrency": resolved.max_concurrency,
            "concurrency_state": resolved.concurrency_state,
            "has_api_key": resolved.has_api_key,
        }
    return snapshot
