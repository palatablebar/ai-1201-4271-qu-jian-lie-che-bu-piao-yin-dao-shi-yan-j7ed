# 规则和回归索引

## 功能模块

| 模块 | 使用者动作 | 入口 | 核心文件 | 回归测试 |
|---|---|---|---|---|
| M1 ticket_intents | 组合词条按业务域和有效期解析，再沿别名展开。 | `ticket_intents.service` | `src/railentry/ticket_intents/rewrite.py` `src/railentry/ticket_intents/contracts.py` | `tests/test_ticket_intents.py` |
| M2 entry_routes | 维护倒排索引，并把业务域的独立召回与词语召回做秩融合。 | `entry_routes.service` | `src/railentry/entry_routes/retrieval.py` `src/railentry/entry_routes/contracts.py` | `tests/test_entry_routes.py` |
| M3 journey_eligibility | 卧铺或改签渠道无权参与指定补票入口 | `journey_eligibility.service` | `src/railentry/journey_eligibility/decisions.py` `src/railentry/journey_eligibility/contracts.py` | `tests/test_journey_eligibility.py` |
| M4 rail_experiment | 按行程与操作者稳定分配补票实验组 | `rail_experiment.service` | `src/railentry/rail_experiment/decisions.py` `src/railentry/rail_experiment/contracts.py` | `tests/test_rail_experiment.py` |
| M5 ticket_namespace | 同一补票会话只能占一个互斥实验位 | `ticket_namespace.service` | `src/railentry/ticket_namespace/decisions.py` `src/railentry/ticket_namespace/contracts.py` | `tests/test_ticket_namespace.py` |
| M6 entry_reliability | 按真实补票回执滚动切回人工补票 | `entry_reliability.service` | `src/railentry/entry_reliability/decisions.py` `src/railentry/entry_reliability/contracts.py` | `tests/test_entry_reliability.py` |
| M7 ticket_entry | 按交付门槛生成业务动作，附参考数据和诊断。 | `ticket_entry.service` | `src/railentry/ticket_entry/publication.py` `src/railentry/ticket_entry/contracts.py` | `tests/test_ticket_entry.py` |

## 边界回归

| 编号 | 业务边界 | 处理位置 | 测试 |
|---|---|---|---|
| TRAP-54 | 更新词条后下一次检索使用新展开。 | `src/railentry/ticket_intents/rewrite.py` | `tests/test_ticket_intents.py::TestBusinessRules::test_replacement_drops_previous_expansion` |
| TRAP-50 | 两个召回通道用名次合并，重复候选未重复占位。 | `src/railentry/entry_routes/retrieval.py` | `tests/test_entry_routes.py::TestBusinessRules::test_reciprocal_ranking` |
| TRAP-42 | 未来版本及撤回记录被排除。 | `src/railentry/entry_routes/retrieval.py` | `tests/test_entry_routes.py::TestBusinessRules::test_visibility_clock` |
| TRAP-43 | 没有可交付候选时给出空动作和原因。 | `src/railentry/ticket_entry/publication.py` | `tests/test_ticket_entry.py::TestBusinessRules::test_empty_decision` |
| TRAP-53 | 同条业务记录重放时其他写请求不会改写结果；重排在预期版本中确定。 | `src/railentry/desk.py` | `tests/test_release_lifecycle.py::TestReleaseLifecycle::test_request_does_not_inherit_previous_candidates` |
| TRAP-26 | 两个调用方不能用同一旧版本各自推进发布。 | `src/railentry/desk.py` | `tests/test_release_lifecycle.py::TestReleaseLifecycle::test_stale_revision_does_not_publish` |
| TRAP-14 | 同一批内重复业务键被一并隔离。 | `src/railentry/ticket_intents/service.py` | `tests/test_ticket_intents.py::TestBusinessRules::test_reject_duplicate_references` |

## 互斥转人工分流回归

| 业务规则 | 处理位置 | 回归测试 |
|---|---|---|
| 命中互斥仍交付 `desk` 人工合规入口，并标出冲突域；曝光分类为 `mutex_manual` | `src/railentry/ticket_namespace/decisions.py` `evaluate_mutex`、`src/railentry/ticket_entry/publication.py` | `tests/test_mutex_handoff.py::TestMutexHandoffRouting::test_mutex_session_gets_compliant_desk_entry_and_marks_domain`、`tests/test_ticket_namespace.py::TestBusinessRules::test_namespace_forces_control` |
| 曝光记录区分互斥转人工（`mutex_manual`）与自然对照组（`control`） | `src/railentry/rail_experiment/decisions.py`、`src/railentry/entry_reliability/decisions.py`、`src/railentry/journal.py` `record_lookup` | `tests/test_mutex_handoff.py::TestMutexHandoffRouting::test_exposure_record_distinguishes_mutex_from_natural_control`、`tests/test_rail_experiment.py::TestBusinessRules::test_open_bucket_is_classified_variant` |
| `reserved=['*']` 全域保留时，规则域内所有操作者转人工并标出冲突域；lane 边界生效 | `src/railentry/ticket_namespace/decisions.py` `evaluate_mutex` | `tests/test_ticket_namespace.py::TestBusinessRules::test_wildcard_reservation_routes_every_actor_and_marks_domain`、`tests/test_mutex_handoff.py::TestMutexHandoffRouting::test_wildcard_reservation_hands_every_actor_to_manual`、`test_lane_scoped_wildcard_only_affects_its_domain` |
| 互斥解除（删除互斥策略）后，此前互斥曝光的有效回执仍可入账，重复回执重放 | `src/railentry/journal.py` `record_feedback`（按曝光不可变关联，不复查当前策略） | `tests/test_mutex_handoff.py::TestMutexReceiptLedger::test_valid_receipt_books_after_mutex_is_lifted` |
| 熔断失败率统计不计 `mutex_manual` 回执；真实变体回执仍触发熔断 | `src/railentry/journal.py` `measured`、`src/railentry/entry_reliability/decisions.py` | `tests/test_mutex_handoff.py::TestMutexReceiptLedger::test_mutex_receipts_excluded_from_circuit_breaker` |
| HTTP 分流/回执接口与并发分流沿用同一业务路径 | `src/railentry/gateway.py`、`src/railentry/desk.py` | `tests/test_mutex_handoff.py::TestMutexHandoffHttp::test_http_route_returns_compliant_entry_and_records_outcome`、`TestMutexReceiptLedger::test_concurrent_mutex_lookups_all_record_distinct_exposures` |
| 旧台账幂等补列 `allocation_kind`/`conflict_domains` | `src/railentry/journal.py` `ExposureLedger.migrate` | 手工迁移冒烟（旧 schema 建库后 `FareDesk` 打开即升级） |
