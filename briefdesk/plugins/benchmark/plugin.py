"""基准测试插件（WebPlugin + StagePlugin 双能力）— 路由 + 前端 + 处理时点记录。

- Web 插件：/api/benchmark/* 路由 + 前端（ui/）+ CLI 入口；
- 阶段插件（slot=post_insert，priority=100，在合并阶段之后、锁内运行；另含锁外 after_run 采集 attach_checks）：
  管道处理期间经 recorder 采集 dedup/merge 阶段写入 BatchContext 的判定
  观察记录（真实处理时点的事实，含判重/合并命中的正向用例——网页按卡片
  最终状态导出观察不到命中），累积内存（记录开关默认关闭，经
  /api/benchmark/record 打开），导出为 cases/<feature>.fromweb.json；
- 用例：文件存储（不触碰数据库）——网页「导出当前列表为基准用例」把当前
  筛选的卡片逐功能合并写入 cases/*.fromweb.json（classify/dedup/merge/
  title 四类用例，期望=卡片当前状态；同 id 更新、其余保留），前端无需
  手动用例管理；
- 运行：与生产同引擎同 AI 供应商（真实调用，耗时数分钟），交给独立子进程；
  父进程只负责生命周期与读盘，界面侧不受影响。运行期间经
  pipeline.set_processing_paused 暂停生产处理管道——实时消息延后到下一轮
  回填窗口处理，不丢失；teardown 会取消并限时等待运行收尾，保证父进程侧的
  暂停标志与公告都复位。
- CLI：python -m briefdesk.plugins.benchmark.cli。
"""

import asyncio
import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter

from briefdesk.plugin.base import PluginContext, StagePlugin, WebPlugin
from briefdesk.settings_schema import build_settings_schema
from briefdesk.types import BatchContext

logger = logging.getLogger(__name__)

class BenchmarkPlugin(WebPlugin, StagePlugin):
    """基准测试插件（显式实现 WebPlugin + StagePlugin；入口见模块底部 `plugin` 实例）。

    依赖 ai_provider：基准必须真实调用 AI，AI 供应商不可用时随依赖降级禁用。
    """

    name = "benchmark"
    version = "1.0.2"
    dependencies: tuple[str, ...] = ("ai_provider",)
    conflicts: tuple[str, ...] = ()
    core = False  # 可选插件（实验性基准工具）：默认禁用，经 PLUGINS / 设置页开关启用
    slot = "post_insert"  # 阶段槽位：合并判定之后（batch.merge_checks 已填充）
    # 同槽 priority 升序：排在 merge(0)、未来锁外附着与 rag(10) 之后，保证 run 与 after_run
    # 均能观察到同批全部业务阶段产出的判定记录。
    priority = 100

    def __init__(self) -> None:
        # 在飞节律导出任务引用集（防 create_task 产物被 GC；见 run）
        self._export_tasks: set[asyncio.Task[Any]] = set()
        # 启动期 setup() 采纳的 auto_record 值；None 表示尚未 setup 或已 teardown
        self._auto_record_adopted: bool | None = None


    def settings_model(self) -> type[Any]:
        """动态运行配置：manager 只登记模型，不再缓存 setup 期实例。

        基准的三个运行参数在**每次 start** 由 supervisor 现场解析（采用时点=运行
        开始），setup 期捕获的实例到运行时早已过期——设置页若拿它当「运行值」
        就会与真实运行各说各话。运行值经 settings_snapshot() 从 supervisor 内存
        读取，不触发文件重读。
        """
        from briefdesk.plugins.benchmark.config import BenchmarkSettings

        return BenchmarkSettings

    def settings_snapshot(self) -> dict[str, Any]:
        """合并活动运行采用值与启动期采纳的 auto_record；未装配且无活动运行返回 {}。

        只读 supervisor 内存（_Run 的字段副本），不调 _settings()、不读文件、
        不导入新的 supervisor——热路径（前端 3s 轮询）与设置页共用这一份。
        """
        from briefdesk.plugins.benchmark import supervisor

        snapshot = supervisor.runtime_settings_snapshot()
        out: dict[str, Any] = {k: v for k, v in snapshot.items()}
        if self._auto_record_adopted is not None:
            out["auto_record"] = self._auto_record_adopted
        return out

    def settings_schema(
        self, instance: Any = None, *, running: bool = True
    ) -> list[dict[str, Any]]:
        """字段描述；instance/running 由 PluginManager 下发（时点语义见 settings_schema.py）。"""
        from briefdesk.plugins.benchmark.config import BenchmarkSettings

        return build_settings_schema(
            BenchmarkSettings,
            instance,
            running=running,
            plugin=self.name,
            labels={
                "pause_pipeline": "运行期间暂停消息处理",
                "keep_runs": "保留的运行目录数",
                "run_timeout_seconds": "总时长上限（秒，0 = 不限）",
                "run_stall_seconds": "无进展阈值（秒）",
                "auto_record": "启动时自动开启判定记录",
            },
            hints={
                "keep_runs": (
                    "超出后按启动时间从旧到新删除运行目录，"
                    "但**最新一个已完成**的运行永不删除（报告页依赖它）"
                ),
                "run_stall_seconds": (
                    "子进程运行期以 progress.jsonl 的行数增长判进展（用例粒度），"
                    "并要求 ≥ 单个用例最坏耗时（分类 120s × 3 次重试 = 360s）；"
                    "父进程还会按 --progress-every 线性放大本值"
                ),
                "auto_record": (
                    "开启后进程启动装配 benchmark 插件时自动打开处理时点判定记录"
                    "（避免重启后静默关闭）；运行期仍可通过界面按钮手动切换"
                ),
            },
            # 采用时点契约（config.py 的 BenchmarkSettings docstring 是字面依据）：
            # 三个运行参数在每次基准运行开始解析并冻结 → next_run；
            # keep_runs 在每次运行目录清理时重读 → next_cleanup。
            apply_when={
                "pause_pipeline": "next_run",
                "run_timeout_seconds": "next_run",
                "run_stall_seconds": "next_run",
                "keep_runs": "next_cleanup",
            },
        )

    def router(self) -> APIRouter:
        from briefdesk.plugins.benchmark import router as benchmark_router

        return benchmark_router.router

    def asset_dir(self) -> Path | None:
        # 插件前端资源目录：核心挂载到 /plugin-assets/benchmark/（浏览器直连）
        return Path(__file__).parent / "ui"

    async def setup(self, ctx: PluginContext) -> None:
        from briefdesk.plugins.benchmark import recorder as bench_recorder
        from briefdesk.plugins.benchmark.config import BenchmarkSettings

        settings = BenchmarkSettings()
        self._auto_record_adopted = settings.auto_record
        # 无论 True/False 均按启动配置显式初始化录制开关（不清空内存缓冲），
        # 避免重启或二次装配残留旧全局开关态。
        bench_recorder.set_enabled(settings.auto_record)
        ctx.register_router(self.router())
        asset_dir = self.asset_dir()
        if asset_dir is not None:
            ctx.register_plugin_assets(self.name, str(asset_dir))
        ctx.register_stage(self)  # 阶段插件：处理时点采集判定观察记录

    def _schedule_export(self) -> None:
        import asyncio

        from briefdesk.plugins.benchmark import recorder as bench_recorder

        try:
            # 任务必须持引用：事件循环对 create_task 产物只持弱引用，
            # 无外部引用时可能在完成前被 GC（节律导出静默丢失）。集合
            # 在任务结束时自行移除。
            task = asyncio.get_running_loop().create_task(
                bench_recorder.scheduled_export()
            )
            self._export_tasks.add(task)
            task.add_done_callback(self._export_tasks.discard)
        except RuntimeError:
            pass  # 无运行中循环（测试/关闭序列）：跳过节律检查

    async def run(self, batch: BatchContext, ctx: PluginContext) -> None:
        """锁内（骨架持有 _storage_lock）：记录开关开启时采集本批判定记录。

        采集只做内存追加（无 AI/DB/文件 IO）；节律导出是 pydantic 校验 +
        同步 JSON 落盘，量大时（4×5000 条）会以秒计——冻结存储管道不可
        接受，经 create_task 转锁外执行（fire-and-forget，失败已静默）。
        """
        from briefdesk.plugins.benchmark import recorder as bench_recorder

        if bench_recorder.is_enabled():
            bench_recorder.record_batch(batch)
            self._schedule_export()

    async def after_run(self, batch: BatchContext, ctx: PluginContext) -> None:
        """锁外收尾钩子：采集锁外阶段产出的 attach 判定观察（不重复记锁内记录）。"""
        from briefdesk.plugins.benchmark import recorder as bench_recorder

        if bench_recorder.is_enabled() and batch.attach_checks:
            bench_recorder.record_after_run(batch)
            self._schedule_export()

    async def activate(self, ctx: PluginContext) -> None:
        """启动兜底：清掉上次异常退出留下的残目录，并做一次轮转。

        轮转的主路径是「回收子进程后触发一次」——只挂在这里的话，长驻进程里
        运行目录会无限增长；这里的调用只保证重启后能收一次尾。
        """
        from briefdesk.plugins.benchmark import supervisor

        await supervisor.gc_orphans()

    async def teardown(self) -> None:
        """取消并限时等待运行中的基准。

        关闭序列是 teardown_all → close_db。运行活过 close_db 时，它的收尾会去动
        已经关闭的连接（父进程侧还有暂停标志与公告要复位）；子进程也一样，收干净
        之后它才不会再往 run_dir 里写。
        """
        from briefdesk.plugins.benchmark import recorder as bench_recorder
        from briefdesk.plugins.benchmark import supervisor

        self._auto_record_adopted = None
        # 关闭录制开关但保留已累积内存缓冲（与 set_enabled / clear 独立契约一致）
        bench_recorder.set_enabled(False)
        await supervisor.stop_all()



plugin = BenchmarkPlugin()
