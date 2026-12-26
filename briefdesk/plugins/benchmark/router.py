"""基准测试 Web 路由（benchmark WebPlugin）— 文件导出 / 处理记录 / 运行 / 报告。

- 网页「导出当前列表为基准用例」把当前筛选的卡片构造成四类用例
  （classify/dedup/merge/title，推导口径见 store.CASE_BUILDERS）并逐功能
  导出到**用户用例目录**的 <feature>.fromweb.json（合并写，见 store.py，不触碰数据库）；
- 网页「记录处理过程」打开 benchmark 阶段插件的采集（默认关闭）：管道真实
  处理时点的 dedup/merge 判定累积内存（recorder.py），经
  POST /api/benchmark/export-recorded 导出到用户用例目录的 <feature>.fromweb.json
  （合并写，含判重/合并命中的正向用例——按卡片最终状态导出观察不到）；
- Web 运行把包内示例与用户用例快照进运行目录（同名以用户文件为准）；
- 运行生命周期交给 supervisor（见该模块）；本模块只做 HTTP 面：POST 启动、
  GET 轮询、DELETE 取消；
- /report(.json) 一律读盘——只认最近一次 **completed** 的 run_dir（运行天然落盘）；
- 运行期间经 pipeline.set_processing_paused 暂停生产处理管道——实时消息延后到
  下一轮回填窗口处理，不丢失；界面侧照常可用（运行在自己的子进程里，父子只经
  文件交换）。周期同步不是路由：它若在运行期间触发，处理会被暂停挡下，不会丢消息。
"""

from __future__ import annotations

import logging
import time
from typing import Any, cast

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from briefdesk.db import get_item_member_msg_ids, get_items_page, storage_lock
from briefdesk.plugins.benchmark import recorder as bench_recorder
from briefdesk.plugins.benchmark import store as bench_store
from briefdesk.plugins.benchmark import supervisor
from briefdesk.plugins.benchmark.schema import FEATURES

logger = logging.getLogger(__name__)

router = APIRouter()


# ── 请求模型 ──


class RunBody(BaseModel):
    features: list[str] | None = None  # 缺省 = 全部


class RecordBody(BaseModel):
    enabled: bool


# ── 用例（文件态：cases/*.fromweb.json）──


def _check_feature(feature: str | None) -> None:
    if feature is not None and feature not in FEATURES:
        raise HTTPException(400, f"未知功能: {feature}")


@router.get("/api/benchmark/cases")
async def list_cases(feature: str | None = None) -> dict[str, Any]:
    """列出网页导出的用例（?feature= 过滤）；每项含 feature 字段。"""
    _check_feature(feature)
    cases = await bench_store.list_fromweb(feature)
    return {"cases": cases}


@router.delete("/api/benchmark/cases")
async def remove_all_cases(feature: str | None = None) -> dict[str, Any]:
    """删除网页导出的用例文件（?feature= 可只删某功能）；返回删除文件数。"""
    _check_feature(feature)
    deleted = await bench_store.delete_all_fromweb(feature)
    return {"deleted": deleted}


# 本路由是插件内唯一的 get_items_page 调用点，并**合并写** cases/*.fromweb.json：
# 它读的是生产库当前列表，用例期望数据集就来自这里（同 id 用例被本次导出
# 更新为新状态）。改这里要格外小心——
# 一旦改成读别处（例如基准自己的 scratch 库），导出出来的会变成合成数据。
@router.post("/api/benchmark/import-current")
async def import_current_list(
    category: str = Query(None),
    verified: str = Query("unverified"),
    q: str = Query(None),
    source_group: str = Query(None, alias="sourceGroup"),
    min_msg_time: int = Query(None, alias="minMsgTime", ge=0),
    hide_expired: bool = Query(False, alias="hideExpired"),
    filter_now: str = Query(None, alias="filterNow"),
) -> dict[str, Any]:
    """把当前筛选条件下的卡片导出为四类基准用例（参数与 /api/items 一致）。

    期望 = 卡片当前状态（人工修正过即 ground truth；推导口径见
    store.CASE_BUILDERS 各构造器）：classify 按批上限拆分；title 每卡一例
    （期望=卡片关键词）；dedup 含同 content_hash 共存对（same=true）与相邻
    不同类别对（same=false）；merge 为同会话时间窗内的主体/发送者配对。
    **已忽略卡片（is_verified=-1）** 恒被纳入 classify 用例作为噪声样本
    （消息进入 messages、不写期望——AI 误分类上来的闲聊，模型不应输出
    分类结果），并在 title/dedup/merge 中排除。
    每功能合并写入 cases/<feature>.fromweb.json（同 id 更新、其余保留）；
    某功能无可导出用例时保留其原文件（不触碰数据库）。
    """
    now_local = None
    if hide_expired:
        now_local = filter_now or time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())

    async def _fetch_rows(verified_filter: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        offset = 0
        for _ in range(100000):  # 守卫：最多 2000 万条
            page = await get_items_page(
                category=category or None,
                verified=verified_filter,
                q=q or None,
                source_group=source_group or None,
                min_msg_time=min_msg_time,
                hide_expired=hide_expired,
                now_local=now_local if hide_expired else None,
                limit=200,
                offset=offset,
            )
            rows.extend(cast("list[dict[str, Any]]", page["items"]))
            if not page["has_more"] or not page["items"]:
                break
            offset = page["next_offset"]
            if offset <= 0:
                break  # 防死循环兜底
        return rows

    # 单页查询不能阻止合并在翻页或补齐成员前转移归属。与生产写入共用锁，
    # 只在锁内组装两个视图的快照，用例构造和文件写入均在锁外。
    async with storage_lock:
        view_rows = await _fetch_rows(verified)
        kept_rows = [r for r in view_rows if not bench_store._is_noise(r)]
        noise_rows = await _fetch_rows("ignored")
        seen_ids = {r.get("id") for r in kept_rows}
        noise_rows = [r for r in noise_rows if r.get("id") not in seen_ids]
        classify_rows = kept_rows + noise_rows

        member_map = await get_item_member_msg_ids([str(r["id"]) for r in classify_rows])
        for r in classify_rows:
            members = member_map.get(str(r["id"]))
            if not members:  # 单条卡也应有头消息，空集合不能当作单条卡导出。
                raise HTTPException(409, "卡片成员信息缺失，未导出，请刷新列表后重试")
            r["member_msg_ids"] = list(members)

    exported: dict[str, int] = {}
    paths: dict[str, str] = {}
    classify_messages = 0
    for feature, builder in bench_store.CASE_BUILDERS.items():
        # classify 含噪声样本（已忽略卡片）；title/dedup/merge 只用有效卡片
        source_rows = classify_rows if feature == "classify" else kept_rows
        cases = builder(source_rows)
        if feature == "classify":
            classify_messages = sum(len(c["messages"]) for c in cases)
        if not cases:
            continue  # 该功能无可导出用例：保留已有文件
        try:
            path = await bench_store.export_fromweb(
                feature, cases, source_kind="real"
            )
        except Exception as e:
            raise HTTPException(400, f"{feature}: {e}") from e
        exported[feature] = len(cases)
        paths[feature] = str(path)
    n_categorized = sum(1 for r in kept_rows if (r.get("category") or "").strip())
    return {
        "counts": {f: exported.get(f, 0) for f in bench_store.CASE_BUILDERS},
        "total": sum(exported.values()),
        "cards": len(kept_rows),
        "messages": classify_messages,
        "noise": len(noise_rows),  # 已忽略卡片数（classify 噪声样本）
        "skipped_no_category": len(kept_rows) - n_categorized,
        "paths": paths,
    }


# ── 处理记录（benchmark 阶段插件采集）──


@router.get("/api/benchmark/record")
async def record_status() -> dict[str, Any]:
    """记录状态：开关 + 各功能已累积用例数。"""
    return bench_recorder.stats()


@router.post("/api/benchmark/record")
async def set_record(body: RecordBody) -> dict[str, Any]:
    """打开/关闭处理过程记录（累积内容不随开关丢失）。"""
    bench_recorder.set_enabled(body.enabled)
    return bench_recorder.stats()


@router.delete("/api/benchmark/record")
async def clear_record() -> dict[str, Any]:
    """丢弃已累积的处理记录（不导出、不触碰 cases 文件）。"""
    cleared = bench_recorder.clear()
    return {"cleared": cleared}


@router.post("/api/benchmark/export-recorded")
async def export_recorded() -> dict[str, Any]:
    """把处理记录合并写入 cases/<feature>.fromweb.json（origin=recorder），随后清空。

    与「导出当前列表」互补：记录捕获管道处理时点的真实判定（判重命中/
    合并命中的正向用例、判官判定的负向用例、合并后重拟标题事件）；
    某功能无记录时保留其原文件。
    """
    try:
        return await bench_recorder.export_recorded()
    except Exception as e:
        raise HTTPException(400, f"导出处理记录失败: {e}") from e


# ── 运行与报告 ──


@router.get("/api/benchmark/run")
async def run_status() -> dict[str, Any]:
    """运行状态（running / 上次结果摘要 / 当前进度），供前端轮询。"""
    return supervisor.state()


@router.post("/api/benchmark/run")
async def start_run(body: RunBody | None = None) -> dict[str, Any]:
    features = list(body.features) if body and body.features else list(FEATURES)
    invalid = [f for f in features if f not in FEATURES]
    if invalid:
        raise HTTPException(400, f"未知功能: {invalid}")
    try:
        return await supervisor.start(features)
    except RuntimeError as e:
        # 已有运行未结束：沿用既有的 409 与文案（前端 ui.js 按该分支处理，
        # 不要改成 200——那会让「重复点击」看起来像启动成功）
        raise HTTPException(409, str(e)) from e


@router.delete("/api/benchmark/run")
async def cancel_run() -> dict[str, Any]:
    """取消当前运行（幂等）。

    没有它，卡死或超时的运行只能靠重启应用才能解除 409 与管道暂停——而重启会把
    子进程变成没人管的孤儿。
    """
    return await supervisor.cancel()


@router.get("/api/benchmark/report")
async def latest_html_report() -> HTMLResponse:
    """最近一次**已完成**运行的 HTML 图表报告（自包含，浏览器直接打开/另存）。"""
    html = supervisor.report_html()
    if not html:
        raise HTTPException(404, "尚无运行结果")
    return HTMLResponse(html)


@router.get("/api/benchmark/report.json")
async def latest_json_report() -> JSONResponse:
    """最近一次**已完成**运行的完整结果 payload（指标 + 逐用例明细）。"""
    payload = supervisor.report_payload()
    if not payload:
        raise HTTPException(404, "尚无运行结果")
    return JSONResponse(payload)
