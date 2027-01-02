"""应用级公告 — 持续性条件的顶部横幅通知（如嵌入服务未启用/不可用）。

与 status.lastWarning（管道成功产出即清空的瞬态提示）互补：公告表达
"当前持续存在的条件"，由发现方置位、条件解除方撤销，撤销前常驻。
下发两条路径：/api/status 的 announcements 字段（前端轮询兜底）与
announcements_updated SSE 事件（增删时即时推送）；仅状态变化时发布，
失败重试不刷屏。单条公告可被前端关闭（仅当次会话，刷新后条件仍在则重现）。

并发模型与 status.py 同约定：单事件循环内同步读写注册表（无锁），
await 仅用于发布 SSE；模块级注册表即进程内唯一实例。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from briefdesk.realtime import publish_announcements_updated

logger = logging.getLogger(__name__)

# code → {code, level, message, since}（值均为 str，便于直接 JSON 下发）
_ANNOUNCEMENTS: dict[str, dict[str, str]] = {}
_AGGREGATED = {"embedding_dim_mismatch"}
_REASONS: dict[str, dict[object, tuple[str, str]]] = {}
_LEGACY_OWNER = object()
_SEVERITY = {"critical": 40, "error": 30, "warning": 20, "info": 10}


async def announce(code: str, level: str, message: str) -> bool:
    """置位/更新公告。新增或 message/level 变化时返回 True 并发布事件。"""
    if code in _AGGREGATED:
        return await announce_reason(code, _LEGACY_OWNER, level, message)
    old = _ANNOUNCEMENTS.get(code)
    if old is not None and old["message"] == message and old["level"] == level:
        return False
    _ANNOUNCEMENTS[code] = {
        "code": code,
        "level": level,
        "message": message,
        "since": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    logger.info("公告置位 [%s] %s", code, message)
    await publish_announcements_updated(get_announcements_payload())
    return True


async def revoke(code: str) -> bool:
    """撤销公告。实际存在时返回 True 并发布事件；不存在为幂等 no-op。"""
    if code in _AGGREGATED:
        return await revoke_reason(code, _LEGACY_OWNER)
    if code not in _ANNOUNCEMENTS:
        return False
    del _ANNOUNCEMENTS[code]
    logger.info("公告撤销 [%s]", code)
    await publish_announcements_updated(get_announcements_payload())
    return True


def _aggregate(code: str) -> bool:
    old = _ANNOUNCEMENTS.get(code)
    reasons = _REASONS.get(code, {})
    if not reasons:
        return _ANNOUNCEMENTS.pop(code, None) is not None
    level, message = max(reasons.values(), key=lambda r: _SEVERITY.get(r[0], 10))
    if old and (old["level"], old["message"]) == (level, message):
        return False
    _ANNOUNCEMENTS[code] = {
        "code": code, "level": level, "message": message,
        "since": old["since"] if old else datetime.now(UTC).isoformat(timespec="seconds"),
    }
    return True


def _normalize_level(level: str) -> str:
    normalized = level.lower()
    return normalized if normalized in _SEVERITY else "info"


async def announce_reason(code: str, owner: object, level: str, message: str) -> bool:
    """登记原因；仅展示变化才发事件，原因切换保留首次出现时间。"""
    if code not in _AGGREGATED:
        _AGGREGATED.add(code)
        old = _ANNOUNCEMENTS.get(code)
        if old:
            _REASONS.setdefault(code, {})[_LEGACY_OWNER] = (
                _normalize_level(old["level"]), old["message"])
    _REASONS.setdefault(code, {})[owner] = (_normalize_level(level), message)
    changed = _aggregate(code)
    if changed:
        await publish_announcements_updated(get_announcements_payload())
    return changed


async def revoke_reason(code: str, owner: object) -> bool:
    _REASONS.get(code, {}).pop(owner, None)
    changed = _aggregate(code) if code in _AGGREGATED else False
    if changed:
        await publish_announcements_updated(get_announcements_payload())
    return changed


async def cleanup_owner(owner: object) -> bool:
    changed = False
    for code in tuple(_REASONS):
        _REASONS[code].pop(owner, None)
        changed = _aggregate(code) or changed
    if changed:
        await publish_announcements_updated(get_announcements_payload())
    return changed


def get_announcements() -> list[dict[str, str]]:
    """公告快照列表（since 升序；同秒并列按 code 稳定排序）。"""
    return sorted(
        (dict(item) for item in _ANNOUNCEMENTS.values()),
        key=lambda item: (item["since"], item["code"]),
    )


def get_announcements_payload() -> dict:
    """SSE 事件负载：携带当前公告快照。"""
    return {"announcements": get_announcements()}


def reset_announcements() -> None:
    """清空注册表（测试隔离用；不发事件）。"""
    _ANNOUNCEMENTS.clear()
    _REASONS.clear()
    _AGGREGATED.clear()
    _AGGREGATED.add("embedding_dim_mismatch")
