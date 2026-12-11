# 更新日志

本文件记录 briefdesk 的版本变更，自 0.2.0 起维护。格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循[语义化版本](https://semver.org/lang/zh-CN/)。

## [Unreleased]

本节收录尚未发布的行为变化，发布时归入对应版本号并注明日期。

### 新增

- RAG 索引写入意图持久化到隔离用户数据目录，全部 chunk 键在写入前记录，成功写向量的键才确认；启动与维护循环每轮按清单补齐 chunks、FTS 与向量，仍在索引范围内的待办键均重新嵌入，纯 FTS 缺口也通过重嵌修复，避免新正文配上无法证明同版本的旧向量。空清单不短暂关闭闸门，运行期遗留意图恢复成功即重新就绪；待嵌键在嵌入不可用时保留，恢复未就绪时问答与重建索引返回 503，状态接口保留 200 并报告恢复状态。旧库无清单、损坏或超限不触发全量重建。回归：`test_atomic_write_and_roundtrip`、`test_journal_recovers_missing_vectors_after_restart`、`test_journal_recovers_deleted_raw_content`、`test_journal_drops_keys_without_host`、`test_journal_retired_write_keeps_intent`、`test_recovery_reembeds_pending_key_with_matching_chunk`、`test_recovery_repairs_fts_via_reembed`、`test_persist_records_intent_without_vectors`、`test_maintenance_rechecks_journal_after_ready`、`test_journal_acks_only_vectorized_keys`、`test_recovery_gate_blocks_ask_and_reindex`、`test_status_reports_recovery_state`、`test_journal_write_failure_skips_index_write`、`test_rag_journal_sidecar_uses_injected_data_root`。
- 出站展示名替换开关 `AI_PSEUDONYMIZE_NAMES`（`auto` / `on` / `off`，默认 `auto`，留空等同 `auto`）：`auto` 只在生效端点为远端时替换群名与发送者名，本地端点不改写输入；非法值启动期报错。回归：`test_remote_auto_replaces_names_and_keeps_pii_out`、`test_evidence_names_kept_for_local_endpoint`。
- 安装级别名注册表 `briefdesk/pseudonym.py`：盐与「完整哈希 → 别名」同文件原子提交，文件里只有盐与哈希；需要读写注册表时，损坏、缺盐、加锁超时或写盘失败会拒绝出站，不自动换盐也不退回真名；还原只替换完整 token，失败保留原值并按字段计数。回归：`test_corrupt_salt_never_auto_rotates`、`test_replace_failure_keeps_old_map_and_prevents_send`、`test_restore_requires_whole_token`。
- 出境与排队计数 `briefdesk/ai_egress.py`：按端口与角色分桶记录远端/本地发送尝试、排队超时与取消、SDK 内部重试（读 `x-stainless-retry-count`）。回归：`test_queue_failures_never_count_remote_attempt`、`test_sdk_retry_separate_from_logical_attempt`、`test_disabled_telemetry_writes_no_zero_keys`。
- RAG 历史丢弃计数 `rag.history_dropped`：记录假名化生效时丢弃非空客户端历史的问答请求。回归：`test_restored_history_round_trip_respects_pseudonymization`。
- rag 派生索引新增 `rag_chunks.sender_id` 并从 `raw_messages` 回填：迁移先查表结构、缺列才 `ALTER`，回填只填空串，缺行或缺 ID 保持空串。回归：`test_sender_id_migration_is_idempotent`、`test_missing_raw_id_stays_empty`。

### 变更

- RAG 向量缓存改为整包快照安装：条目、矩阵、键、会话、维度、模型与水位一起构造后单次替换。普通解析、读取与构造失败（含取消）只丢弃本次结果、已安装缓存不动；换模型、行数回退与增量维度漂移会先发布空快照再整表重读，漂移目标维度随重读保留、全表旧维度占多数时不会反删新向量，空表成功安装后该依据一并清除；刷新自身改读整表时同步登记全量重试，重读失败后下一次刷新仍按整表口径并清理遗留目标维度；安装基线只继承与决策维度一致的条目，删除阶段失败后重试不会把旧维度缓存混进新维度快照；结算按已确认删除的版本重建快照，重建失败保持原快照并由连接隔离兜底。检索在作用域读取后复查存储可用性。回归：`test_parse_failure_and_cancel_keep_previous_snapshot`、`test_model_switch_failure_clears_old_vectors`、`test_dimension_drift_reads_full_table_once_and_publishes_final`、`test_drift_to_new_dimension_survives_old_majority`、`test_full_refresh_drift_drops_incompatible_cached_entries`、`test_empty_full_snapshot_clears_drift_target`、`test_drift_retry_after_failed_full_read_keeps_full_obligation`、`test_drift_retry_does_not_inherit_incompatible_cached_entries`、`test_settlement_rebuild_failure_keeps_previous_snapshot`、`test_retrieve_refuses_quarantined_storage_before_snapshot`。
- 检索命中改为按 key 回读当前已提交行：向量缓存只用于打分与作用域裁剪，证据正文、身份与排序时间来自 `rag_chunks` 当前行；缺行或载荷已清空的命中直接剔除；所有命中（含关键词腿）都按当前行复核作用域白名单，缓存路由与已提交会话不一致时丢弃该向量腿并整表重读缓存重试，三轮仍不一致则本轮拒答而不猜归属。路由世代只在真正改了会话的写入提交后推进，刷新据此改走整表重读、检索在打分前再比一次，迁入新会话的消息不必等旧会话查询或维护预热才被答出；只改身份的写入不推进世代。回归：`test_hit_identity_and_order_come_from_current_row`、`test_deleted_row_cannot_be_answered_from_cached_vector`、`test_route_move_stops_answering_from_old_scope`、`test_fts_hit_moving_out_of_scope_mid_retry_is_not_answered`、`test_persistent_route_mismatch_refuses_after_bounded_readback`、`test_route_move_heals_new_scope_without_old_scope_query`、`test_route_move_after_refresh_is_caught_before_scoring`、`test_engine_route_write_advances_route_epoch`、`test_identity_only_write_keeps_route_epoch`。
- 向量缓存不再因索引写入而作废，身份失效链与缓存确认围栏一并移除：写入路径不再维护失效世代、未收尾写入计数与「刷新确认世代」的收尾规则。新增与替换的向量由 `created_at` 水位增量拾取，删除由行数回退与命中回读缺行兜底，路由迁移由路由世代触发整表重读，整表重读失败由全量重试标记兜住；身份更新因此不再让检索整表重读并全量解析。结算与隔离路径不变：坏向量版本匹配删除、按已确认版本逐出、事务终态不明时隔离整条索引并保留恢复意图。回归：`test_identity_update_reaches_retrieval_without_full_refresh`、`test_identity_update_after_snapshot_still_reaches_retrieval`、`test_cancelled_commit_wait_uses_committed_rows_only`、`test_cancelled_commit_that_published_reaches_retrieval`、`test_failed_chunk_batch_cannot_publish_via_later_meta_commit`、`test_unknown_outcome_keeps_recovery_intent`、`test_unit_cleanup_failure_with_open_transaction_is_unknown`、`test_identity_failed_full_refresh_keeps_cache_and_matrix_coherent`。
- RAG 五表与 FTS 影子表改用独立索引文件，库层不查询核心表、不自行提交；chunks、FTS、跳过账本与向量由一个索引单元发布，失败整批回滚。空清单不触发恢复写入，索引目录可以由准备阶段创建；退出失败也回收索引连接和插件任务。事务体正常返回后立即撤销写视图，再排空队列、校验表白名单与提交，拒绝旧视图在提交窗口追加写入。回归：`test_prepare_creates_only_index_tables_without_committing_core`、`test_unit_publishes_all_legs_once_without_library_commits`、`test_failed_unit_rolls_back_every_leg_and_retains_intent`、`test_empty_journal_does_not_rebuild_legacy_database`、`test_failed_plugin_task_still_closes_index_and_reaps_other_task`、`test_successful_transaction_revokes_view_before_publication`。

- RAG 索引归属改为以已提交 chunk 的路由为准：核心 `sessions` 决定权限，`rag_chunks.session_id` 决定归属，只有首次建索引才回退 `raw_messages` 的首次路由。后台回填与恢复在索引单元内重读已提交路由后再写，避免把已迁移的消息拉回旧会话；出域清理改为清空正文、发送者与卡片关联并删除 FTS、向量与账本，保留键、会话与群名作为路由事实。回归：`test_realtime_write_migrates_route`、`test_backfill_follows_committed_route_not_raw_first_route`、`test_background_write_preserves_route_changed_after_snapshot`、`test_out_of_scope_cleanup_keeps_route_drops_payload`、`test_recovery_scope_follows_route_not_raw`。
- `platformdirs` 依赖下限从 `>=4` 提升到 `>=4.11.0`，确保隔离探针依赖的平台默认目录覆盖变量在 macOS 与 Windows 可用。回归：`test_rag_journal_sidecar_uses_injected_data_root`、`test_journal_probe_verifies_subprocess_default_root`。
- 远端端点的分类与问答请求默认替换展示名，模型输出里的别名在落库前还原为真名；本地端点输入保持不变。回归：`test_same_sender_id_uses_same_alias_in_sysb_and_sysc`、`test_quote_and_key_alias_restored_at_parse`。
- RAG 证据行的群名与发送者名改按「实际派发端点」判定是否替换：供应商没有专用问答通道、override 被丢弃并回退主端点时，按主端点判定。回归：`test_rag_fallback_pseudonymizes_for_actual_main_endpoint`。
- 分类批的展示名准备改为请求级一次并发准备，sysb / sysc / 摘要三次请求共用同一份请求内逆映射；准备失败整批进 failed 回填，不发明文。回归：`test_prepare_failure_fails_batch_without_sending`。
- `quote` 在字面漂移守卫之前还原：守卫按原文（真名）比对，带别名的引文不再被判成索引漂移；语义对齐裁判改用模型原始摘录，还原值只留在展示与本地字面比对。回归：`test_quote_and_key_alias_restored_at_parse`、`test_semantic_judge_embeds_raw_alias_quote`。

### 破坏性变更

- macOS 上从较旧版本的 `platformdirs` 升级、已设置 `XDG_DATA_HOME` 且未设置 `BRIEFDESK_DATA_DIR`、`DB_PATH` 的安装，默认数据根改为 `$XDG_DATA_HOME/briefdesk`，可能打开空数据库；原 `~/Library/Application Support/briefdesk` 中的数据不受影响，将进程环境变量 `BRIEFDESK_DATA_DIR` 设为该旧根目录的绝对路径即可恢复访问。回归：`test_rag_journal_sidecar_uses_injected_data_root`、`test_journal_probe_verifies_subprocess_default_root`。
- `build_answer_prompt` 的 `names` 改为必填：不再回退 chunk 上的显示名，调用方必须为每条证据准备展示名，长度与命中条数不符直接报错。回归：`test_evidence_pseudonymized_for_remote_endpoint`、`test_evidence_names_kept_for_local_endpoint`。
- rag 表新增 `rag_chunks.sender_id`：回滚必须保留字段投影读取器与新增列，直接退到旧代码会因 `SELECT c.*` 多出一列而 `TypeError`，FTS 关键词腿在读取时抛错并中止整次检索，向量腿虽不经过该读取器、实际也取不到结果。回归：`test_rollback_reader_ignores_unknown_columns`。

### 修复

- 跳过账本与 GC 的「已有 chunk」判定改为只看带正文的 chunk：出域留下的路由占位行因此能登记一次、维护循环得以排空，不会每轮重新占满回填预算；档案补齐正文后复核仍会清账并让回填按保留路由重建索引。回归：`test_route_only_row_without_indexable_body_does_not_churn`、`test_route_only_row_reindexes_after_archive_becomes_indexable`。
- 历史不可索引 chunk 改为清空正文与载荷、保留路由，不再整行删除；重启准备补种发送者身份时跳过无正文的占位行，避免把已清空的 ID 写回；整批键都出域而全部被裁掉时索引单元仍报告完成，恢复不再误判为写入失败。状态汇总的 `rag_chunks` 只计带正文的行。回归：`test_backfill_clears_unindexable_chunk_and_drains`、`test_clear_unindexable_chunks_rechecks_current_content`、`test_cleared_payload_identity_stays_empty_after_reseed`、`test_fully_dropped_batch_reports_unit_completed`、`test_count_status_shape`。
- 测试夹具的异步清理与取消确认使用真实期限，超时先向看门狗诊断路径写入未完成任务的协程栈，再取消并报错；文件与 stderr 两种诊断出口均有守卫，去掉清理上限的变异仍能留下协程证据。回归：`test_fixture_cleanup_bounds_unreleased_event_and_dumps_coroutine`、`test_cleanup_cancel_confirmation_is_also_bounded`、`test_fixture_cleanup_without_limit_mutation_is_rejected`、`test_watchdog_without_dump_path_falls_back_to_stderr`。
- RAG 锁竞争用例在握手失败时仍释放门闩、取消 GC 任务并关闭内存连接，避免夹具收尾再次等待未释放的 Event。回归：`test_rag_gate_handshake_failure_releases_waiter_and_closes_workers`、`test_rag_unreleased_gate_dumps_actual_teardown_and_waiter_stack`。

- 用例看门狗覆盖夹具清理，失败交互取消定时器后按原预算重新武装，结束时撤销定时器并清除截止时间；连续正常用例与失败后挂起的 teardown 均有子进程守卫，禁用重武装或撤销的变异被拒绝。索引受控时钟的等待增加真实兜底，索引 worker 的限时回收失败明确报错并隔离连接。回归：`test_watchdog_covers_entire_test_protocol`、`test_watchdog_always_disarms_and_clears_deadline`、`test_watchdog_survives_failure_before_hanging_teardown`、`test_watchdog_normal_protocols_do_not_accumulate_or_leak`、`test_watchdog_without_exception_rearm_mutation_is_rejected`、`test_watchdog_without_disarm_mutation_is_rejected`、`test_clock_without_advance_fails_on_real_fallback`、`test_clock_virtual_deadline_keeps_original_timeout_semantics`、`test_close_unresponsive_worker_is_bounded_and_quarantined`。
- 基准监管测试在异步清理超时后仍撤销 patch、复位运行与报告缓存、删除临时目录，并如实报告超时；夹具清理守卫不再把 pytest 启动与收集时间当作清理耗时。回归：`test_supervisor_cleanup_timeout_still_restores_state`、`test_fixture_cleanup_bounds_unreleased_event_and_dumps_coroutine`、`test_fixture_cleanup_does_not_count_pytest_startup`。
- RAG 批次索引异常不再中断核心入库或取消其余并发分类；隔离连接仍先记录候选键，错误保留日志与恢复状态。清单满时新键不进清单、整批索引写入被拒绝；未记录的新键只能靠重启后的回填或差异发现兜底，超出回填窗口的旧消息不保证自动补齐。此处仅澄清已有边界，不改变代码行为。回归：`test_quarantined_index_keeps_pipeline_and_classify_running`、`test_index_plugin_does_not_swallow_cancellation`、`test_journal_limit_skips_entire_index_write`。
- RAG 回填正文改用 VALUES 候选键表驱动核心消息主键查询，保留档案与卡片的 LEFT JOIN、候选顺序及逐候选 chunk 正文。回归：`test_backfill_bodies_only_candidates_in_candidate_order`、`test_backfill_bodies_candidate_cte_drives_primary_key_lookup`。
- RAG 启动先恢复待办再预热；恢复失败跳过预热并由维护循环重试，避免旧维度多数误删已确认向量。回归：`test_activate_recovers_dimensions_before_warming`。
- 关键词检索在核心存储锁内读取会话权限并等待索引锁，停用提交后的请求不再召回该会话。回归：`test_keyword_scope_remains_locked_while_waiting_for_index`。
- 历史回填从核心卡片恢复消息关联，新索引的证据保留 `item_id`，无关联消息仍为空。回归：`test_backfill_restores_core_card_links_on_empty_index`。
- 向量与关键词查询共用单个 JSON 会话绑定，避免大集合超过 SQLite 变量上限，过滤保持在 `LIMIT` 前。回归：`test_large_session_scope_uses_one_binding_before_limit`。
- 补强初始化锁序、复核游标回滚、FTS 旧正文保留、状态只读与核心连接隔离守卫；目录同步失败用例明确只覆盖同进程接管，不覆盖跨进程待办持久化。回归：`test_core_facts_are_never_read_under_index_lock`、`test_skipped_recheck_cursor_stays_on_rolled_back_page`、`test_recovery_reembeds_pending_key_with_matching_chunk`、`test_status_does_not_take_storage_lock_when_ready`、`test_index_quarantine_during_core_lock_wait_does_not_block_write`、`test_directory_chain_failure_retries_after_same_process_takeover`。

- 测试夹具在成功与异常路径均关闭核心双连接，避免 pytest 汇总后被工作线程阻塞退出，并收尾自消息回查用例的批缓冲定时任务；租约与索引结算回归改用受控时钟和显式握手，保留原超时预算。回归：`test_core_connection_fixture_reaps_workers`、`test_lookback_miss_fails_open`、`test_same_rawid_looks_up_once`、`test_lease_competition_and_stale_takeover`、`test_bad_vector_cleanup_settlement_timeout_retires_engine`。
- RAG 回填按稳定键分页对账，仅读取候选正文与批次索引状态，过滤完成后才计算预算；GC 先分页选择待复核登记，空账本不读取档案，并在写入前再次复核。回归：`test_backfill_pages_keys_before_budget_and_reads_only_candidate_bodies`、`test_gc_reads_only_pending_archive_pages`、`test_gc_rechecks_pending_key_after_content_read`。
- RAG 索引视图在 SQLite 语句层拒绝事务控制，目录同步移到工作线程并复核终态，首次连接取消后等待初始化完成再关闭和回收 worker。回归：`test_view_rejects_sqlite_transaction_statements`、`test_directory_sync_runs_off_loop_and_rechecks_terminal_state`、`test_cancelled_initial_connect_is_drained_with_legacy_cancel_semantics`。
- RAG 索引测试夹具在 FTS 装配失败时也关闭连接，避免非 daemon worker 阻止测试进程退出。回归：`test_index_fixture_setup_failure_closes_connection`。

- 目录同步已完成且无消费者引用时回收路径状态，未完成链在消费者释放与 GC 后仍强保留，接管者继续重试整链；共享锁守卫在持锁期间启动真实清单写入，确认写入受阻且清单尚未生成，释放后才完成。回归：`test_completed_directory_states_are_collected`、`test_pending_directory_state_survives_collection`、`test_directory_sync_holds_shared_lock_until_chain_finishes`。
- RAG 租约守卫退出失败后，补偿非阻塞重取互斥锁并在锁内核对设备号、inode 与租约时间戳后清理；锁忙时告警保留文件及其身份，同一实例下次获取租约时先重试补偿，各代身份按路径、设备号、inode 与时间戳整体去重并存，超过八条按时间戳淘汰最旧一代；租约创建失败后的清理也把删不掉的文件登记为待重试；重试成功时不必再为自己的残留文件等待过期抢占，队列淘汰或清理持续失败仍退回过期抢占；清理后守卫退出失败时按实际状态另行告警，避免挂起后误删竞争者租约、因残留自己的锁而死锁，也不让补偿异常盖掉最初的失败。回归：`test_lease_cleanup_when_guard_exit_fails`、`test_lease_cleanup_unlinks_under_guard`、`test_lease_cleanup_keeps_file_when_guard_busy`、`test_pending_discard_retried_on_next_acquire`、`test_pending_discard_survives_cleanup_failure`、`test_pending_discard_distinguishes_same_stamp`、`test_pending_discard_overflow_keeps_newest`、`test_pending_discard_keeps_distinct_generations`、`test_resolved_discard_is_not_requeued`、`test_failed_creation_retains_identity_when_unlink_fails`、`test_lease_cleanup_keeps_lease_with_reused_inode`、`test_lease_cleanup_keeps_original_error`、`test_lease_cleanup_warns_when_compensation_exit_fails`、`test_lease_guard_nonblocking_busy`、`test_lease_guard_platform_protocol`。
- RAG 侧车冒烟的泄漏扫描改用 `os.scandir` 与 `DirEntry`，避免 Python 3.13+ 的 `Path.rglob` 与 3.14+ 的 `Path.is_file` 吞掉 `OSError`；仅根 `rag` 目录不存在时判为无泄漏，在条目类型检查时消失的条目按不存在处理，排队后消失的子目录仍按检查失败处理。遍历失败时，探针已失败则给原异常附加说明，探针成功则抛出带检查异常链的 `SmokeFailure`，避免收尾检查覆盖原始失败。回归：`test_journal_probe_handles_leak_check_failure`、`test_journal_probe_inspection_failure_reaches_main_output`、`test_journal_probe_missing_rag_directory_has_no_leak`。
- RAG 清单与索引首次建目录前同步 `rag/<库键>`、`rag` 与数据根三层，并对 `mkdir(parents=True)` 在数据根之上新建的目录逐层同步父目录项；同步范围到第一个既有祖先为止，更上层的既有祖先不参与，因此数据根已存在时只可穿越而不可读的上层目录不再阻塞索引。待同步清单在首次建目录前确定，建目录途中失败也不丢，同一路径的索引与清单消费者共享待同步链及互斥，同进程旧实例释放后接管仍重试整条链，未完成前拒绝成功；已完成时新实例重做三层。相对数据根在构造时锚定为绝对路径，进程 `chdir` 后清单不落到别处，符号链接数据根经别名同步。租约创建时 `fstat` 失败也按年龄清理本次未过期的文件，保留过期文件并告警。回归：`test_directory_chain_syncs_created_ancestors_only`、`test_directory_chain_syncs_for_new_instance`、`test_directory_chain_failure_retries_after_same_process_takeover`、`test_directory_sync_failure_survives_consumer_handoff`、`test_directory_sync_holds_shared_lock_until_chain_finishes`、`test_journal_skips_unreadable_ancestor_above_data_root`、`test_mkdir_failure_keeps_chain_for_retry`、`test_relative_data_root_anchors_to_absolute_path`、`test_symlinked_data_root_syncs_through_alias`、`test_failed_lease_creation_cleans_up_when_fstat_fails`、`test_failed_lease_creation_preserves_stale_when_fstat_fails`。
- 去重新增卡片、处理标记与富化正文档案同事务提交，档案失败或取消不再留下无法进入缓存的卡片，其它卡片写入口保持原提交行为。回归：`test_new_card_archive_failure_rolls_back_and_retries`、`test_insert_item_with_marker_commits_once_and_keeps_real_id`。
- RAG 恢复在嵌入前与写回前复核启用会话及群聊范围，范围外的键清理派生索引后确认，不再因恢复发送正文；历史脏 chunk 按键块复核，避免超过 SQLite 变量上限。回归：`test_recovery_drops_out_of_scope_without_embedding`、`test_recovery_rechecks_scope_after_embedding`、`test_clear_unindexable_chunks_respects_sqlite_variable_limit`。
- 索引清单在 POSIX 原子替换及创建目录链后同步目录，目录链同步失败后重试祖先，成功后不增加常态写入的同步次数；超限丢弃新键时拒绝本批索引写入；租约协议通过独立锁文件跨进程互斥，串行化过期抢占、创建及失败清理，避免检查后长时间挂起导致误删竞争者租约；租约写入失败仍同时核对文件年龄、设备号与 inode 后清理，保留可能已过期或被接管的文件并 WARNING。回归：`test_posix_directory_fsync_orders_and_errors`、`test_directory_sync_retries_ancestors_after_failure`、`test_journal_limit_skips_entire_index_write`、`test_failed_lease_creation_removes_owned_file`、`test_failed_lease_creation_preserves_replacement`、`test_failed_lease_creation_preserves_stale_replacement`、`test_lease_guard_serializes_takeover`、`test_lease_guard_released_on_error`、`test_lease_guard_platform_protocol`、`test_lease_guard_failure_closes_descriptor`。
- RAG 侧车隔离探针使用 Windows `WIN_PD_OVERRIDE_LOCAL_APPDATA` 或 POSIX `XDG_DATA_HOME` 注入独占默认根，并断言真子进程打印的默认根位于该目录内，避免真实应用的并发写入误报；恢复清理测试预置真实孤立 FTS 行，回填关键词断言直接核对 FTS，纯向量用例阻止初始化重新启用 FTS。回归：`test_rag_journal_sidecar_uses_injected_data_root`、`test_journal_probe_checks_writes_and_leaks`、`test_journal_probe_verifies_subprocess_default_root`、`test_journal_drops_keys_without_host`、`test_recovery_drops_archive_only_key`、`test_backfill_syncs_fts_not_only_chunks`、`test_backfill_without_fts_still_indexes_chunks`。

- RAG 回填删除不可索引的历史脏 chunk 与可选 FTS 行，再登记跳过账本，让维护循环排空并推进到更早的真实消息；档案复核按稳定键轮转，避免不可索引的档案永久占满窗口、饿死后续可恢复行。脏 chunk 的删除判据在持锁后按当前正文复核，锁外快照只用于挑候选，避免误删实时管道已恢复的 chunk 与 FTS、再被跳过账本阻断。回归：`test_backfill_clears_unindexable_chunk_and_drains`、`test_skipped_recheck_rotates_through_stuck_window`、`test_backfill_keeps_chunk_recovered_during_embed_wait`、`test_clear_unindexable_chunks_rechecks_current_content`。
- 富化正文档案与 processed 标记同事务保存，RAG 回填按可索引性从档案 → chunk → raw 择优，不让 OCR 失败的占位符档案遮蔽已有富化正文；可用档案在 chunk 丢失时仍能恢复 OCR 正文，保留 raw 写入语义，删除 raw 时同步清理档案。回归：`test_archive_write_rolls_back_with_marker`、`test_backfill_prefers_archived_content_over_raw`、`test_backfill_prefers_indexable_chunk_over_placeholder_archive`、`test_backfill_falls_back_to_chunk_then_raw`、`test_dedup_marking_archives_enriched_content`、`test_archive_rows_removed_with_raw`。
- RAG 跳过账本只登记尚无 chunk 的占位符，chunk 落库时在同一索引单元事务内清除同名账本；GC 周期复核清除已有 chunk 的旧登记，以及无 chunk 但档案已恢复可索引正文的登记，修复实时写入失败或重启后账本永久阻断回填、模型切换重嵌的问题。仍不可索引的占位符继续只占一次预算窗口。回归：`test_mark_skipped_keeps_keys_with_existing_chunks`、`test_skip_ledger_cleared_when_realtime_indexes`、`test_upsert_chunks_skip_cleanup_rolls_back`、`test_backfill_skips_placeholder_without_archive`、`test_gc_prunes_skipped_when_chunk_exists`、`test_gc_recovers_skipped_when_archive_is_indexable`、`test_gc_keeps_skipped_for_placeholder_archive`。
- 源侧透传的异常时间戳不再进入前端属性插值：`InternalMessage` 构造即把非 int（含 bool）时间戳归 0，堵住字符串时间戳经 SQLite 宽类型落库、再被分组模板插进 `data-msgtime` 属性的路径；三处分组模板的时间戳属性与单卡口径统一走 `escAttr`。回归：`InternalMessageTimestampCoercionTest`。
- 别名还原不再把一个人换成另一个人：本请求已写回过的显示名整体受保护，落在其中的片段不再被当成别名二次替换。回归：`test_produced_display_name_is_never_reinterpreted`、`test_protected_display_name_survives_inside_sentence`。
- 注册表读取失败不再被当成「文件不存在」而静默重建：需要读写注册表时，损坏、缺盐与版本不支持会拒绝出站，避免一次重盐让历史化名永久失效。回归：`test_read_registry_rejects_non_alias_values`、`test_version_error_does_not_echo_value`。
- 注册表拒绝重复 JSON 键、顶层多余或缺失字段、非整数及布尔版本，异常时整批拒绝出站。回归：`test_read_registry_rejects_duplicate_keys`、`test_read_registry_requires_exact_fields`、`test_read_registry_requires_integer_version`。
- POSIX 在注册表原子替换后同步父目录，目录同步失败仍拒绝出站；失败后同一实例上的重试会强制重写并重新同步，确认持久后才放行；Windows 跳过目录同步，只承诺原子可见性。回归：`test_atomic_write_directory_fsync_failure_is_write_error`、`test_atomic_write_windows_skips_directory_fsync`、`test_directory_fsync_failure_retry_rewrites_before_publishing`。
- 本地端点判定的绕过路径收口：带凭据段或空 userinfo、控制字符、非法端口与近似域名一律按远端处理，畸形 URL 不再被判成本地。回归：`test_local_endpoint_matrix_fail_closed`、`test_remote_endpoint_matrix_fail_closed`。
- RAG 的 `sender_id` 空输入不再擦掉已知身份；历史回填仅补空值，避免锁外嵌入期间的旧快照覆盖实时重索引得到的身份，保留非空既有 ID 时同时保留对应姓名，避免化名与还原姓名分别来自不同的人；既有 ID 为空时始终使用传入姓名，包括两侧 ID 都空的改名，实时写入仍允许非空新 ID 与姓名一起覆盖。回归：`test_backfill_only_fills_identity_after_realtime_reindex`、`test_upsert_identity_rules`。
- RAG 的 FTS 同步保持调用契约，但仅使用去重后的消息键，删除与插入各执行一次批量操作；`INSERT ... SELECT` 从 `rag_chunks` 的已落库值取姓名、群名与内容，不再让回填快照中的旧姓名污染关键词索引，也不增加逐行回读。回归：`test_fts_matches_persisted_identity`。
- 本地 HTTPS 模型端点继续读取 `SSL_CERT_FILE` / `SSL_CERT_DIR` 的自定义 CA，同时仍忽略环境代理、不跟随重定向；远端客户端保持原有行为。回归：`test_http_clients_local_https_uses_env_ca_without_proxy`、`test_http_clients_preserve_remote_sdk_defaults`、`test_http_clients_never_follow_local_to_remote_redirects`。
- RAG 证据名的身份键、出站映射与还原目标统一走 pseudonym 模块的身份键单源：缺 ID 的发送者不再被错并成同一个人（同会话异名者各得化名、还原各还原到本人），跨会话缺 ID 的发送者不再因映射查不到而把真名送进远端证据行。回归：`test_idless_sender_identity_keys`、`test_group_without_session_id_uses_name_key`。
- 假名化生效时，缺会话 ID 的不同群名不再共用群头与别名；本地 `auto` 或 `off` 保留旧会话分组。回归：`test_idless_groups_split_only_when_pseudonymizing`。
- 本地 `auto` 或 `off` 逐条保留原显示名，不再把同身份的旧名或空名覆盖成后续名字，保持 prompt 字节一致。回归：`test_disabled_sender_renames_keep_each_original_prompt_bytes`。
- 假名化的「远端/本地」判定改为询问供应商的目的地声明：内置实现按 URL 判定，第三方供应商未声明或声明失败时一律按远端处理，配置写 `localhost` 不再让第三方路由把真名带出去。回归：`test_unregistered_declaration_treats_local_url_as_remote`、`test_declared_local_destination_is_honoured`、`test_declaration_failure_falls_back_to_remote`、`test_instance_only_declaration_is_not_trusted`、`test_builtin_provider_declares_url_based_destination`、`test_undeclared_provider_does_not_trust_local_endpoint`、`test_undeclared_provider_pseudonymizes_local_dispatch`。
- 分类摘录的假值（`False`、`0`、空对象/列表）先归为空串再转字符串：此前会被转成 `"False"` 一类文本，字面对齐判不过就让该条目反复重试、卡片出不来。回归：`test_quote_empty_skips_guard`。
- 时间标签先还原再套最终长度上限：先截断会让跨边界的别名永远换不回来，还会白记一次还原失败。回归：`test_time_label_restored_before_length_cap`。
- RAG 历史中的已还原真名不再随假名化请求外发，客户端历史仅用于页面展示；本地 `auto` 或 `off` 仍沿用原有的裁剪规则传递历史。回归：`test_restored_history_round_trip_respects_pseudonymization`。
- 本地 AI 端点默认不走环境代理、不跟随重定向，防止本地请求被转发至远端；远端端点保留 SDK 默认的代理、自定义 CA 与重定向行为。回归：`test_http_clients_ignore_proxy_env`、`test_http_clients_never_follow_local_to_remote_redirects`、`test_http_clients_preserve_remote_sdk_defaults`。
- 基准报告的 `egress_summary` 相对运行起点基线取逐键差量，不继承同进程历史计数，也不清空共享遥测。回归：`test_empty_run_excludes_historical_egress`、`test_consecutive_runs_report_per_key_egress_deltas`。
- RAG 向量缓存刷新只由四条信号驱动：新增或替换的向量按 `created_at` 水位增量拾取（`>=` 比较，同秒写入也能看到）；索引单元实际清空载荷后登记整表重读——删除不产生新行，水位与行数都看不出它，缓存留着已删向量的候选会占满召回窗口；写入时间早于水位时同样整表重读（系统校时回退）；路由迁移由路由世代触发整表重读。身份更新不作废缓存，证据一律按命中键回读当前行。强制全量刷新在未切换模型时保留原水位，以原增量子批决定维度、全批安装。坏向量清理只删除来源、消息 ID、模型、时间戳与向量原文均匹配的判坏快照完整版本，正常路径在独立索引单元内提交，异常时队列排空、完整版本回读与缓存收尾由同一结算任务保护，共用原截止时间与取消预算，缓存逐出依据完整版本条件回读的已提交状态，事务结束或 DELETE 的 rowcount 不再被当作提交凭据，逐出后同步重组矩阵，不再递归重读已读全表。结算无法完成时退役当前引擎、记录异常日志并重抛原始异常，后续刷新明确报错而不继续复用未决事务，清缓存与 teardown 不解除退役。chunk 批次提交尚未发布时，失败或取消回滚整个独立索引事务，不影响核心未提交事务，避免后续元数据提交发布半批身份；提交已经发布时按已提交状态收尾，队列或事务终态无法确认则隔离整个索引并保留恢复意图。全量刷新失败后即使没有新写入也必须全量重试，空表成功同步更新缓存、矩阵、水位与计数。进行中的刷新仍可服务提交前快照，坏向量结算的终态未决连接须重启应用。回归：`test_identity_update_reaches_retrieval_without_full_refresh`、`test_identity_failed_full_refresh_keeps_cache_and_matrix_coherent`、`test_identity_full_refresh_uses_pre_full_batch_dimension`、`test_dimension_delete_failure_preserves_retry_basis`、`test_failed_chunk_batch_cannot_publish_via_later_meta_commit`、`test_cancelled_commit_wait_uses_committed_rows_only`、`test_cancelled_commit_that_published_reaches_retrieval`、`test_cancelled_route_migration_still_heals_new_scope`、`test_unknown_outcome_keeps_recovery_intent`、`test_failed_full_refresh_retries_without_chunk_write`、`test_failed_full_refresh_retries_with_unchanged_total`、`test_removed_vector_does_not_starve_other_candidates`、`test_embedding_stamped_before_watermark_forces_full_refresh`、`test_replaced_bad_vector_survives_cleanup`、`test_bad_vector_cleanup_evicts_only_deleted_keys`、`test_delete_bad_embeddings_matches_snapshot_version`、`test_bad_vector_cleanup_cancelled_after_delete_finalizes_transaction`、`test_bad_vector_cleanup_normal_path_commits_and_evicts`、`test_bad_vector_cleanup_survives_settlement_cancelled`、`test_bad_vector_cleanup_retires_connection_when_settlement_fails`、`test_bad_vector_cleanup_does_not_evict_after_automatic_rollback`、`test_bad_vector_cleanup_evicts_only_committed_versions`。
- RAG 索引单元统一结算取消与异常，调用方和排空任务共用重试预算与截止时间；无法确认队列、事务或坏向量已提交版本时隔离整个索引，保留恢复意图并继续回收工作线程，不连坐核心去重。回归：`test_bad_vector_cleanup_survives_settlement_cancelled`、`test_settlement_cancellation_budget_shared_between_tasks`、`test_bad_vector_readback_parent_cancel_shares_settlement_budget`、`test_bad_vector_readback_never_reacquires_contended_index_lock`、`test_bad_vector_cleanup_settlement_timeout_retires_engine`、`test_bad_vector_cleanup_retires_connection_when_settlement_fails`、`test_index_quarantine_does_not_poison_dedup_connection`。
- RAG 并发首次初始化只迁移一次，避免迁移及提交交错。回归：`test_concurrent_ensure_db_ready_migrates_once`。
- 证据行与分类批的「最后非空显示名」口径内建于收集阶段：先空后真名、真名后空名、群名先空后真与先真后空都不再出现空名覆盖有效别名或锁定首个空串。回归：`test_alias_converges_to_last_non_empty_name`、`test_trailing_empty_name_does_not_wipe_earlier_real_name`、`test_multiple_real_names_take_the_last_one`。
- RAG 证据名中的人与群身份共享一次并发准备，新身份只需一次注册表落盘，避免分开准备或逐条等待导致重复提交。回归：`test_new_identities_share_exactly_one_commit_increment`。
- 启用假名化时证据名的出站映射查不到即按准备失败处理，不再静默回退真名。回归：`test_prepare_failure_skips_answer_request`。
- `rag_chunks.sender_id` 迁移的回填失败或被取消时整体回滚：不再留下「列已加、值全空、下次启动不再回填」的死状态。回归：`test_sender_id_backfill_failure_rolls_back_whole_migration`。
- SDK 重试观测仅在本次 create 读到重试序号头且重试计数从未失败时记为可用，计数失败会锁存，计数入口自身吞掉的写失败同样算失败；基准报告的 `sdk_retry_observed` 仅表示本轮至少一次 create 的重试观测完整可用，不用遥测开关替代观测状态；其他 create 观测失败时该标志仍可能为 `true`，不保证整轮重试总数完整。回归：`test_retry_observed_true_with_zero_retries`、`test_egress_summary_uses_header_observation_not_telemetry_switch`、`test_retry_record_failure_latches_observation_unavailable`、`TestSendBoundary::test_hook_failure_never_breaks_the_request`、`TestSendBoundary::test_swallowed_counter_write_failure_never_claims_retry_observed`。

## [0.2.0] - 2026-11-14

本版让遥测可关可留、口径自洽，并把判定质量与隐私边界收口：合并预筛门与判重阈值换轨、安全审查修复落地、文档按结论先行重写。

### 新增

- 本地运行指标开关 `TELEMETRY_ENABLED`（默认开、重启生效）：关闭后不计数也不落盘，已生成的文件保留；落盘快照保留 14 天、余弦-真值明细 180 天，随同步顺带清理。回归：`test_disabled_switch_skips_recording_and_disk`、`test_flush_prunes_only_expired_dated_files`。
- 遥测口径补齐：RAG 问答增加 `rag.retrieve_error`、`rag.answer_error`、`rag.cancelled` 三个终态桶与 `rag.chat_fallback`、`rag.citation_fallback` 两种回退桶，恒等式 `ask = refused + answered + retrieve_error + answer_error + cancelled` 在所有出口成立；判官与分类调用按消息源分维度，基准流量恒记 `bench`。回归：`test_telemetry_identity_across_terminal_buckets`、`TestTelemetrySourceIsBenchOnly`。
- 合并判官余弦预筛门 `MERGE_PREFILTER_THRESHOLD`（默认 `-1` 关闭）：候选对余弦低于门限直接判不合并、不经 AI；门限须由余弦-真值数据标定产生，未标定前保持关闭。回归：`test_prefilter_skips_low_cosine_candidate`、`test_prefilter_closed_by_default_calls_judge`。
- 去重判官负向缓存：完全相同的判官输入命中后直接复用 DIFFERENT 结论，省掉一次 AI 调用；缓存实例随引擎生命周期，基准每用例新建即天然隔离。回归：`tests/test_negcache.py`、`test_remove_items_invalidates_negcache`。
- 时间解析器骨架与影子采集（`TEMPORAL_SHADOW=on`）：只记录解析器产出与时间提取的逐字段差异，不影响判定，为切换规则包积累对照数据。回归：`test_summarize_shadow_file`、`test_record_diff_sysc_failed_marked`。
- 分类数据采集、筛选计数表与类别分配器（影子打分，不接入判定主链路）。回归：`tests/test_classify_observations.py`。
- benchmark 工具链：用例数据集裁剪脚本、用例来源标注与合并导出、双口径分母工具。回归：`test_summarize_groups_by_feature_origin_fingerprint`、`tests/test_benchmark.py`。
- 设置页 schema 下发 `applyWhen` 采用时点；插件面板增加「清除本机插件启用与必选」的恢复按钮。回归：`test_schema_carries_apply_when_per_field`、`test_app_js_references_plugin_toggle_flow`。

### 变更

- 去重标题重叠度量换轨为字符 bigram Jaccard，`DEDUP_SIMILARITY_THRESHOLD` 默认值按新口径重标定为 `0.07`。回归：`tests/test_benchmark_runner_contract.py`（标题对按 bigram 口径断言）。
- 轮询周期的遥测汇总行由 INFO 降为 DEBUG：默认 INFO 下每轮一行会把同步与分类的业务行冲散，验收读数以落盘的 `latest.json` 为准。回归：`test_summary_logs_at_debug_only`。
- 两个消息源插件改为运行期消费随包分发的 `weflow_sdk` / `qqflow_sdk`（git subtree 挂载）。回归：`scripts/wheel_smoke.py`（vendor 消费者断言）。
- 运行时依赖抬到 `Pillow>=13.0` 与 `certifi>=2026.10.19`，脱离已撤销信任根与已知安全公告。回归：`scripts/sdist_check.py`（产物成员与元数据断言）。
- 文档重写：README / USAGE / 架构文档按结论先行重排，补齐配置项逐字清单、隐私边界与数据位置。回归：`tests/test_doc_style.py`。

### 破坏性变更

- `DEDUP_SIMILARITY_THRESHOLD` 默认值由 `0.3` 改为 `0.07`：显式写过 `0.3` 的部署建议删掉该行改用默认值，或按 `scripts/recalibrate_similarity.py` 重标定；沿用旧值会让无嵌入部署的召回明显下降。回归：`tests/test_benchmark_runner_contract.py`。
- 空遥测轮次不再覆盖 `latest.json`：依赖「每轮都有新快照」的读数脚本需按快照里的 `ts` 判断新鲜度。回归：`test_empty_snapshot_keeps_previous_latest`。
- 暂存配置层为字面量层：值里写 `${VAR}` 不再被插值，保存时直接拒绝并提示改写到项目 `.env` 或环境变量层。回归：`test_staged_layer_literal_and_project_layer_interpolated`。

### 修复

- 昵称与群名按正文同一套 PII 规则构造即脱敏：此前可绕过掩码进入 AI 请求、落库并随导出携带。回归：`test_email_in_sender_and_group_masked`、`test_phone_in_sender_masked`。
- 密钥「已配置」改为按当前解析链活判定，删除后不再谎报已配置。回归：`test_keyring_empty_string_not_configured`、`test_env_empty_string_is_not_configured`。
- 暂存配置提交的目录创建与残留清理失败纳入结构化错误，不再以异常栈形式冒泡。回归：`tests/test_settings_env.py`。
- 消息源连接级重试穿透 SDK 的错误包装；两个插件客户端接入共享就绪门控。回归：`tests/test_client_retry.py`。
- benchmark：图表与历史报告把缺失指标显示为占位符而不是零；导出批次指纹改内容派生，同路径重导互斥可咬住；判重基准镜像生产取向量并隔离用例。回归：`test_html_chart_skips_missing_metric_instead_of_zero_bar`、`tests/test_benchmark.py`。
- 界面：批量取消全选后的绿框残留、问一问输入框清空、日历备忘空态提示。回归：`tests/test_ui_onboarding_select_all.py`。
