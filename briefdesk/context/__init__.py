"""群聊关联核心：共享预嵌入、旁路召回与离线标定。"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import aiosqlite


async def reset_context_runtime_state(
    *, connection: aiosqlite.Connection | None = None, all_databases: bool = False,
) -> None:
    # 延迟加载避免 db 建表依赖数据类型时形成循环导入。
    from briefdesk.context.runtime import reset_context_runtime_state as reset

    await reset(connection=connection, all_databases=all_databases)
