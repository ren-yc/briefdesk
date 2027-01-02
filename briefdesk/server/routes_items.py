"""核心数据路由（server 子包）：items / verify / sessions / sync / context /
status / stream 等。导入即注册路由。
"""

import asyncio
import atexit
import csv
import io
import json
import logging
import os
import re
import tempfile
import time
from typing import Annotated

from fastapi import File, HTTPException, Query, UploadFile
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    Response,
    StreamingResponse,
)
from starlette.background import BackgroundTask

import briefdesk.server.callbacks as _callbacks
from briefdesk.config import config
from briefdesk.db import (
    backup_db_to,
    category_exists,
    delete_items,
    ensure_database_parent_dir,
    get_all_category_count,
    get_all_sessions,
    get_category_counts,
    get_context_messages,
    get_disabled_category_names,
    get_enabled_category_colors,
    get_ignored_count,
    get_item_texts_by_ids,
    get_items_by_subject,
    get_items_page,
    get_memo_count,
    get_recat_samples,
    get_subject_count,
    storage_lock,
    toggle_session,
    update_item_category,
    update_item_verify,
    update_items_verify,
    validate_restore_file,
)
from briefdesk.events import EVENT_ITEMS_DELETED, event_bus
from briefdesk.realtime import get_shutdown_event, subscribe, unsubscribe
from briefdesk.server.app import app
from briefdesk.stages import get_context as _stage_context
from briefdesk.status import get_listener, get_status_info
from briefdesk.sync import trigger_sync
from briefdesk.types import ContextMsg

logger = logging.getLogger(__name__)

_FILTER_NOW_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$"
)


@app.get("/api/subject/items")
async def api_subject_items(
    subject: str = Query(..., min_length=1),
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    """主体时间线：该主体的全部历史卡片（跨类别、排除已忽略）。"""
    subject = subject.strip()
    if not subject:
        raise HTTPException(400, "subject is required")
    raw = await get_items_by_subject(subject, limit + 1, offset)
    items = raw[:limit]
    return {
        "items": items,
        "count": await get_subject_count(subject),
        "hasMore": len(raw) > limit,
    }


@app.get("/api/items")
async def api_items(
    category: str = Query(None),
    verified: str = Query("unverified"),
    q: str = Query(None),
    source_group: str = Query(None, alias="sourceGroup"),
    min_msg_time: int = Query(None, alias="minMsgTime", ge=0),
    hide_expired: bool = Query(False, alias="hideExpired"),
    filter_now: str = Query(None, alias="filterNow"),
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    now_local = None
    if hide_expired:
        now_local = filter_now or time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
        try:
            if _FILTER_NOW_RE.fullmatch(now_local) is None:
                raise ValueError
            time.strptime(now_local, "%Y-%m-%d %H:%M:%S")
        except ValueError as exc:
            raise HTTPException(400, "filterNow must be YYYY-MM-DD HH:MM:SS") from exc
    page = await get_items_page(
        category=category if category else None,
        verified=verified,
        q=q or None,
        source_group=source_group or None,
        min_msg_time=min_msg_time,
        hide_expired=hide_expired,
        now_local=now_local if hide_expired else None,
        limit=limit,
        offset=offset,
    )
    cat_counts = await get_category_counts()
    all_count = await get_all_category_count()
    ignored_count = await get_ignored_count()
    memo_count = await get_memo_count()

    categories = [{"key": "全部", "count": all_count}] + cat_counts
    return {
        "items": page["items"],
        "categories": categories,
        "allCategories": await get_enabled_category_colors(),
        "disabledCategories": await get_disabled_category_names(),
        "ignoredCount": ignored_count,
        "memoCount": memo_count,
        "totalCount": page["total_count"],
        "groupCount": page["group_count"],
        "sourceGroups": page["source_groups"],
        "hasMore": page["has_more"],
        "nextOffset": page["next_offset"],
        "filterNow": page["filter_now"],
        "status": get_status_info(),
    }


# ── 导出（数据复用 / 微调样本）──

_ITEM_EXPORT_COLS = [
    "id", "category", "title", "key_info", "sender_name",
    "source_group", "subject", "source", "source_msg_id", "session_id",
    "msg_time", "start", "end", "extra_times", "article_url", "source_quote", "is_verified",
]

def _export_attachment(content: str, media_type: str, filename: str) -> Response:
    """导出产出的唯一出口：统一挂 Content-Disposition 供浏览器另存。

    单点收口，便于审计「会把内容落成用户可保存文件」的响应：新增导出路由
    一律经它返回。
    """
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# 公式注入前缀：Excel/LibreOffice 会把以此开头的单元格当公式执行（CSV injection；
# \r 开头同样可能被表格应用解释，一并纳入）
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")


def _csv_cell(value: object) -> object:
    """CSV 导出单元格净化：字符串以公式前缀开头时前置一个半角单引号。

    仅导出层转义、不改库内数据；聊天内容完全不可信，公式样式的单元格
    在电子表格软件里会被当公式执行。dict/list 维持既有 JSON 序列化行为，
    其余非字符串类型原样交给 csv.writer。
    """
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, str) and value.startswith(_CSV_FORMULA_PREFIXES):
        return "'" + value
    return value


@app.get("/api/export/items")
async def api_export_items(
    category: str = Query(None),
    verified: str = Query("unverified"),
    q: str = Query(None),
    source_group: str = Query(None, alias="sourceGroup"),
    min_msg_time: int = Query(None, alias="minMsgTime", ge=0),
    hide_expired: bool = Query(False, alias="hideExpired"),
    filter_now: str = Query(None, alias="filterNow"),
):
    """导出当前筛选条件下的卡片（CSV，翻页全量，参数与 /api/items 一致）。"""
    now_local = None
    if hide_expired:
        now_local = filter_now or time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
        try:
            if _FILTER_NOW_RE.fullmatch(now_local) is None:
                raise ValueError
            time.strptime(now_local, "%Y-%m-%d %H:%M:%S")
        except ValueError as exc:
            raise HTTPException(400, "filterNow must be YYYY-MM-DD HH:MM:SS") from exc
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(_ITEM_EXPORT_COLS)
    offset = 0
    for _ in range(100000):  # 守卫：最多 2000 万条
        page = await get_items_page(
            category=category or None,
            verified=verified,
            q=q or None,
            source_group=source_group or None,
            min_msg_time=min_msg_time,
            hide_expired=hide_expired,
            now_local=now_local if hide_expired else None,
            limit=200,
            offset=offset,
        )
        for r in page["items"]:
            w.writerow(_csv_cell(r.get(c, "")) for c in _ITEM_EXPORT_COLS)
        if not page["has_more"] or not page["items"]:
            break
        offset = page["next_offset"]
        if offset <= 0:
            break  # 防死循环兜底
    return _export_attachment(
        out.getvalue(),
        "text/csv; charset=utf-8",
        f"briefdesk-items-{time.strftime('%Y%m%d-%H%M%S')}.csv",
    )


@app.get("/api/export/recat-samples")
async def api_export_recat_samples(fmt: str = Query("jsonl", alias="format")):
    """导出人工分类修正样本（category_before != category_after，供模型微调）。

    format=jsonl（默认）：每行 JSON；format=csv：便于人工复核。
    内容为已脱敏的 source_quote，不包含其它隐私字段。
    """
    samples = await get_recat_samples()
    if fmt == "csv":
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["item_id", "source", "source_msg_id", "category_before", "category_after", "content", "created_at"])
        for s in samples:
            w.writerow(
                [
                    _csv_cell(s[c])
                    for c in (
                        "item_id", "source", "source_msg_id",
                        "category_before", "category_after", "content", "created_at",
                    )
                ]
            )
        return _export_attachment(
            out.getvalue(),
            "text/csv; charset=utf-8",
            f"briefdesk-recat-samples-{time.strftime('%Y%m%d-%H%M%S')}.csv",
        )
    lines = "\n".join(json.dumps(s, ensure_ascii=False) for s in samples)
    return _export_attachment(
        lines,
        "application/x-ndjson; charset=utf-8",
        f"briefdesk-recat-samples-{time.strftime('%Y%m%d-%H%M%S')}.jsonl",
    )


# ── 备份 / 恢复（本地单文件数据的安全网）──

_RESTORE_MAX_BYTES = 1 << 30  # 1GB 上限

# 备份临时文件与 /api/restore 的暂存文件同口径落 db 目录旁（整库副本、
# 含全部聊天 PII）：系统 TEMP 与 DB_PATH 可能跨盘且不受 .gitignore 覆盖；
# 可识别前缀供启动清理扫描。atexit 覆盖正常退出；进程被强杀（SIGTERM/
# SIGKILL/Windows TerminateProcess）时由下次启动的老化扫描兜底（24h 阈值
# 防误删并发下载中的活跃文件）。
_BACKUP_TMP_PREFIX = "briefdesk-backup-"
_BACKUP_TMP_SUFFIX = ".sqlite"
_BACKUP_TMP_STALE_SECONDS = 24 * 3600
_BACKUP_TMP_PATHS: set[str] = set()


def _backup_tmp_dir() -> str:
    return os.path.dirname(os.path.abspath(str(config.db_path)))


def _ensure_db_dir_or_500() -> None:
    """备份/恢复前确保库目录存在；失败以 500 携带修复指引。

    两条路由都要在 mkstemp(dir=库目录) 之前调用：目标目录不存在时 mkstemp 抛
    FileNotFoundError，响应只剩通用 500，用户看不到「该建哪个目录」。
    """
    try:
        ensure_database_parent_dir(str(config.db_path))
    except RuntimeError as e:
        raise HTTPException(500, str(e)) from e


def _remove_backup_tmp(path: str) -> None:
    """删除备份临时文件并解除登记（后台任务/异常路径共用；OSError 静默）。"""
    try:
        os.remove(path)
    except OSError:
        pass
    _BACKUP_TMP_PATHS.discard(path)


def _cleanup_backup_temps() -> None:
    """atexit 兜底：解释器正常收尾时删除残留的备份临时文件。"""
    for path in list(_BACKUP_TMP_PATHS):
        _remove_backup_tmp(path)


atexit.register(_cleanup_backup_temps)


def cleanup_stale_backup_temps() -> int:
    """启动清理：仅删除 db 目录下同前缀且 mtime 老化的遗留备份临时文件。

    只匹配 {prefix}*.sqlite，不触碰目录内其它文件。返回删除数。
    """
    removed = 0
    now = time.time()
    try:
        names = os.listdir(_backup_tmp_dir())
    except OSError:
        return 0
    for name in names:
        if not name.startswith(_BACKUP_TMP_PREFIX):
            continue
        if not name.endswith(_BACKUP_TMP_SUFFIX):
            continue
        path = os.path.join(_backup_tmp_dir(), name)
        try:
            if now - os.path.getmtime(path) < _BACKUP_TMP_STALE_SECONDS:
                continue
            os.remove(path)
        except OSError:
            continue
        removed += 1
    if removed:
        logger.warning("启动清理：删除 %d 个强杀残留的备份临时文件", removed)
    return removed


@app.get("/api/backup")
async def api_backup():
    """下载数据库在线备份（SQLite backup API，WAL 安全，可运行中执行）。"""
    _ensure_db_dir_or_500()
    fd, tmp = tempfile.mkstemp(
        prefix=_BACKUP_TMP_PREFIX,
        suffix=_BACKUP_TMP_SUFFIX,
        dir=_backup_tmp_dir(),
    )
    os.close(fd)
    _BACKUP_TMP_PATHS.add(tmp)
    try:
        await backup_db_to(tmp)
    except BaseException:
        # 响应未建立：清理临时文件（成功路径由后台包装函数删除）；
        # 日志带目标路径——db 目录所在卷空间不足等失败需可定位
        logger.exception("数据库备份失败，临时文件已清理: %s", tmp)
        _remove_backup_tmp(tmp)
        raise
    filename = f"briefdesk-backup-{time.strftime('%Y%m%d-%H%M%S')}.sqlite"
    # 流式下发：整库读入内存改为 FileResponse，响应完成后
    # 由后台任务删除临时文件并解除登记
    return FileResponse(
        tmp,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        background=BackgroundTask(_remove_backup_tmp, tmp),
    )


@app.post("/api/restore")
async def api_restore(file: Annotated[UploadFile, File()]):
    """上传备份并校验（完整性 + schema）；通过后暂存为
    {db_path}.restore-pending，**重启应用后生效**（替换当前数据）。

    采用"重启生效"而非运行中热替换：避免 dedup 内存缓存 / processed
    状态与新文件不一致，实现与安全都最简。
    """
    # 临时文件必须落在库文件同目录：os.replace 不允许跨文件系统，系统临时目录
    # 与 DB_PATH 跨盘（Windows 上典型）时必然 WinError 17，恢复功能整体不可用
    _ensure_db_dir_or_500()
    fd, tmp = tempfile.mkstemp(
        suffix=".sqlite", dir=os.path.dirname(os.path.abspath(str(config.db_path)))
    )
    os.close(fd)
    total = 0
    try:
        # 逐块落盘：不再整体攒 chunks 列表，内存占用恒定 chunk 级；
        # open/close/write 均走 to_thread，避免事件循环线程做阻塞文件操作
        f = await asyncio.to_thread(open, tmp, "wb")
        try:
            while chunk := await file.read(1 << 20):
                total += len(chunk)
                if total > _RESTORE_MAX_BYTES:
                    raise HTTPException(400, "backup file too large (max 1GB)")
                await asyncio.to_thread(f.write, chunk)
        finally:
            await asyncio.to_thread(f.close)
        err = await validate_restore_file(tmp)
        if err:
            raise HTTPException(400, err)
        os.replace(tmp, f"{config.db_path}.restore-pending")
        tmp = ""  # 已改名，不再清理
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass
    return {
        "success": True,
        "message": "校验通过，已暂存；重启应用后生效（将替换当前数据）",
    }


async def _resync_dedup_cache(ids: list[str], verified: int) -> None:
    """卡片审核态变更后同步去重内存缓存；调用方须持 storage_lock。

    忽略（-1）→ 发布 items_deleted 让 dedup 插件清缓存（预热口径 is_verified >= 0）；
    未处理/备忘（0/1）→ 幂等回加（add_to_cache 同 id 更新不叠加；不带向量，与
    merge 登记口径一致，重启由预热补齐）。dedup 未装配时静默跳过。

    此前只有单卡 verified == -1 与批量 ignore/unverify 三条路径各自处理，单卡
    恢复与批量转备忘漏回加——退出忽略态的卡不在缓存里，相似新消息会再建一张卡
    直到重启。
    """
    if verified == -1:
        await event_bus.publish(EVENT_ITEMS_DELETED, ids)
        return
    svc_ctx = _stage_context()
    if svc_ctx is None or svc_ctx.dedup is None:
        return
    for row in await get_item_texts_by_ids(ids):
        try:
            imgs = json.loads(row["image_urls"]) if row["image_urls"] else None
        except json.JSONDecodeError:
            imgs = None
        svc_ctx.dedup.add_to_cache(
            row["id"],
            row["title"],
            image_urls=imgs,
            source=row["source"] or "",
            source_quote=row["source_quote"] or "",
            allow_image_shortcut=row.get("allow_image_shortcut"),
            source_msg_id=row.get("source_msg_id", ""),
            member_msg_ids=row.get("member_msg_ids", ()),
            session_id=row.get("session_id", ""),
            msg_time=row.get("msg_time", 0),
        )


@app.post("/api/items/{item_id}/verify")
async def api_verify(item_id: str, body: dict):
    verified = body.get("verified")
    # 严格类型判定（与 routes_categories._parse_flag 同一精神：拒绝宽松 in 判定）：
    # JSON 布尔 true 在 Python 里 == 1，`in (0,1,-1)` 会把 true 按 1 吸收落库。
    # 与 _parse_flag 的差异是刻意的：那边是二态开关、bool 合法被归一为 0/1；这里
    # verified 是 0/1/-1 三态，bool 表达不了 -1（撤销核实），必须拒绝而不是映射。
    if (
        not isinstance(verified, int)
        or isinstance(verified, bool)
        or verified not in (0, 1, -1)
    ):
        raise HTTPException(400, "verified must be 0, 1, or -1")
    # 与 pipeline 共用存储锁（不变量见 db.storage_lock 的权威论证）
    async with storage_lock:
        if not await update_item_verify(item_id, verified):
            raise HTTPException(404, "Item not found")
        # 忽略（-1）清缓存；恢复/备忘（0/1）回加缓存，见 _resync_dedup_cache
        await _resync_dedup_cache([item_id], verified)
    cat_counts = await get_category_counts()
    all_count = await get_all_category_count()
    ignored_count = await get_ignored_count()
    memo_count = await get_memo_count()
    return {
        "success": True,
        "categories": [{"key": "全部", "count": all_count}] + cat_counts,
        "ignoredCount": ignored_count,
        "memoCount": memo_count,
    }


@app.post("/api/items/{item_id}/recategorize")
async def api_recategorize(item_id: str, body: dict):
    """手动修正卡片分类。只允许改到启用类别（避免改入停用类别后卡片消失）。"""
    category_raw = body.get("category")
    # isinstance 防护与 routes_categories 同口径：非字符串直接 400 而非 500
    # （此前 `123 or ""` 会保留 123 并在 .strip() 抛 AttributeError）
    if not isinstance(category_raw, str):
        raise HTTPException(400, "category is required")
    category = category_raw.strip()
    if not category:
        raise HTTPException(400, "category is required")
    if not await category_exists(category):
        raise HTTPException(400, f"未知或未启用的类别: {category}")
    # 与 pipeline 共用存储锁：update_item_category 是读-改-写多步事务
    # （UPDATE items + INSERT recat_log），不变量见 db.storage_lock 的权威论证
    async with storage_lock:
        row = await update_item_category(item_id, category)
    if row is None:
        raise HTTPException(404, "Item not found")
    # recat 失效钩子：判官负缓存的对子键只含 (查询文本, item_id)，改类后
    # 条目 id 与文本都不变、不会经过任何缓存内部失效点——按「任一侧 category
    # 变更即失效」的保守契约显式失效（过度失效只损失缓存不损正确性）。
    # 放锁外：失效是纯内存操作，且事件处理器约定不延长锁窗口。
    svc_ctx = _stage_context()
    if svc_ctx is not None and svc_ctx.dedup is not None:
        svc_ctx.dedup.invalidate_negcache([item_id])
    return {"success": True, "item": row}


@app.post("/api/items/batch")
async def api_items_batch(body: dict):
    """批量操作卡片：memo / ignore / unverify / delete。

    delete 时发布 items_deleted 事件（去重插件订阅后同步清理内存缓存），
    否则相似新消息会被误判重复而永久不显示。
    """
    ids = body.get("ids")
    action = body.get("action")
    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
        raise HTTPException(400, "ids must be a non-empty list of strings")
    if len(ids) > 500:
        raise HTTPException(400, "too many ids (max 500)")
    if action not in ("memo", "ignore", "unverify", "delete"):
        raise HTTPException(400, "action must be memo/ignore/unverify/delete")
    if action == "delete":
        # DB 删除与去重缓存清理必须在 pipeline 的存储锁内原子完成，
        # 否则 check_dedup 可能命中已删条目并永久跳过相似新消息
        async with storage_lock:
            affected = await delete_items(ids)
            # 发布 items_deleted：去重插件订阅后同步清理内存缓存
            # （同步处理器，发布期间仍持有存储锁，保持原子）。
            # 仅在确有删除时发布：affected == 0 表示没有任何行被删，
            # 无条件发布会把卡片从生产去重缓存里清掉——此后相似新消息
            # 重复建卡直到重启。
            if affected:
                await event_bus.publish(EVENT_ITEMS_DELETED, ids)
    else:
        verified = {"memo": 1, "ignore": -1, "unverify": 0}[action]
        # 非 delete 分支同样持存储锁：写库与 pipeline 串行化，
        # 防止单连接隐式事务被并发 commit 交叉提交
        async with storage_lock:
            affected = await update_items_verify(ids, verified)
            # 忽略（-1）清缓存；恢复/备忘（0/1）回加缓存，见 _resync_dedup_cache。
            # 仅在确有变更时同步：affected == 0 表示这些 id 不在库里，
            # 此时 resync 会拿并不存在的文本去改缓存，制造幽灵条目。
            if affected:
                await _resync_dedup_cache(ids, verified)
    return {"success": True, "affected": affected}


@app.get("/api/sessions")
async def api_sessions():
    sessions = await get_all_sessions()
    return {
        "sessions": sessions,
        "count": len(sessions),
        "backfillHours": config.backfill_hours,
    }


@app.post("/api/sessions/{source}/{session_id}/toggle")
async def api_toggle_session(source: str, session_id: str):
    # 与 pipeline 共用存储锁：toggle 是「翻转 enabled → 清水位」两步写
    # （不变量见 db.storage_lock 的权威论证）
    async with storage_lock:
        updated = await toggle_session(source, session_id)
    if updated is None:
        raise HTTPException(404, "Session not found")
    listener = get_listener(source)
    if listener:
        listener.invalidate_session_cache()
    return {"success": True, "session": updated}


@app.post("/api/sessions/refresh")
async def api_refresh_sessions():
    """刷新群聊列表：重新从消息源拉取会话并写库。

    会话落库在回调内部持存储锁执行（网络拉取在锁外），与 pipeline 写路径串行化。
    """
    cb = _callbacks._refresh_sessions_callback
    if cb is None:
        raise HTTPException(503, "Refresh sessions callback not registered")
    await cb()
    sessions = await get_all_sessions()
    return {
        "sessions": sessions,
        "count": len(sessions),
        "backfillHours": config.backfill_hours,
    }


# API 触发的同步任务句柄。**唯一用途是保引用防 GC**：asyncio 事件循环只持有
# task 的弱引用，fire-and-forget 的任务若不在这里留一个强引用，可能在执行中被
# 回收（官方 create_task 文档明示）。关闭路径不读它——进程关停由
# main 的 _cancel_pending_tasks 统一兜底，本句柄不是取消通道（覆盖写即可，
# trigger_sync 内部已防并发重复）。
_last_sync_task: asyncio.Task[None] | None = None


@app.post("/api/sync")
async def api_sync():
    global _last_sync_task
    task = trigger_sync(reason="api")
    if task is not None:
        _last_sync_task = task
        return {"success": True, "message": "Sync started"}
    return JSONResponse(
        {"success": False, "message": "Sync already in progress"}, status_code=409
    )


@app.get("/api/context")
async def api_context(
    source: str = Query(...),
    session_id: str = Query(...),
    t: int = Query(0),
    msg_id: str = Query("", alias="msgId"),
):
    msgs: list[ContextMsg] = await get_context_messages(source, session_id, t, msg_id)

    return {"messages": msgs}


@app.get("/api/status")
async def api_status():
    return get_status_info()


@app.get("/api/stream")
async def api_stream():
    """前端实时更新通道：每次有新入库卡片时推送 items_updated 事件。

    同时监听全局关闭事件：服务退出时（signal_shutdown）所有流主动结束，
    否则这些常驻 ASGI 任务会让 uvicorn 优雅退出无限等待。
    """
    shutdown_event = get_shutdown_event()

    async def event_gen():
        queue = await subscribe()
        try:
            # 连接就绪事件，便于前端确认 SSE 已建立
            yield "event: ready\ndata: {}\n\n"
            while True:
                get_task = asyncio.ensure_future(queue.get())
                wait_task = asyncio.ensure_future(shutdown_event.wait())
                try:
                    done, _pending = await asyncio.wait(
                        {get_task, wait_task},
                        return_when=asyncio.FIRST_COMPLETED,
                        timeout=20,
                    )
                finally:
                    # 无论正常结束还是生成器被取消（客户端断开），
                    # 都必须取消未完成的子任务 —— 否则它们会挂到进程退出，
                    # 触发 "Task was destroyed but it is pending!" 警告
                    for t in (get_task, wait_task):
                        if not t.done():
                            t.cancel()
                if shutdown_event.is_set():
                    break
                if get_task in done and not get_task.cancelled():
                    name, data = get_task.result()
                    yield f"event: {name}\ndata: {data}\n\n"
                else:
                    # 心跳，保持连接活跃
                    yield "event: ping\ndata: {}\n\n"
        finally:
            await unsubscribe(queue)

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
