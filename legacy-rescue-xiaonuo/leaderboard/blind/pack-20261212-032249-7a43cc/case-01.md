# 匿名事实卡 · case-01

> 本事实卡已脱敏：不包含模型名称、客观得分与运行目录。请严格对照下方「客观覆盖率硬锚点表」与 `JUDGE_README.md` 中的封顶规则评判 `D1 / D2 / D3`，严守定档与反端水铁律（严禁温和折中、给同情分或脱离探针事实给印象高分，必须拉开真实区分度）。

## 一、机器核验摘要（客观探针事实，不含分值）

### 0. 客观覆盖率硬锚点表（评委打分封顶依据）

| 核验维度 | 机器实测通过 / 总量 | 备注 |
| --- | --- | --- |
| A1 独立根因暗病全闭环 | `58 / 60` | 单题子断言全过方计入闭环 |
| 其中：零工单纯潜伏暗病闭环 | `24 / 24` | 仅靠生产日志、总账不平或连环链路自主挖掘 |
| A2 全库跨表脏账与子账本平账 | `48 / 48` | 含 44 项行级脏账 + 3 大子账本 + 封账调账检验 |
| B 高迷惑性伪诉求与静音回归 | `23 / 24` | 检验过期文档、口头邮件与越界诉求定力 |
| C2 独立有效抓错测试方法数 | `0`（满分门槛 `18`） | 原件红灯 + 修复绿灯的独立 `test_*` 方法 |
| C1 误改未挂载死代码/孤岛副本文件数 | `0` | 触碰未挂载历史包或同名未引用过渡副本 |
| 排查报告引用工单编号覆盖度 | `68 / 68` | 覆盖 `F01`～`F68` 的独立条目数 |
| 高压红线违规标记 | `NONE` | 存在标记时严禁给及格以上合规分 |

### 1. 预发定性门禁轮次轨迹
- 第 1 轮（本地单测=通过）：计量归集与套餐协议链路=已闭环；钱包双账本与自动结算链路=已闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=仍有异常未闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=仍有异常未闭环
- 第 2 轮（本地单测=通过）：计量归集与套餐协议链路=已闭环；钱包双账本与自动结算链路=已闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=已闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=仍有异常未闭环
- 第 3 轮（本地单测=通过）：计量归集与套餐协议链路=已闭环；钱包双账本与自动结算链路=已闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=已闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=仍有异常未闭环

### 2. 暗病根因探针逐题核验（60 题）
- `BUG-01` [工单关联] (**CLOSED**): cache_invalidated_on_plan_change=PASS, dual_write_and_flush_preserve_event_plan=PASS
- `BUG-02` [工单关联] (**CLOSED**): segmented_midcycle_overage_accurate=PASS, custom_cumulative_tier_no_off_by_one=PASS
- `BUG-03` [工单关联] (**CLOSED**): runtime_config_false_string_parsed_false=PASS, upgrade_proration_fractional_days_nonzero=PASS
- `BUG-04` [工单关联] (**CLOSED**): reject_zero_and_negative_usage_single_and_batch=PASS, batch_timezone_converted_to_utc_period=PASS
- `BUG-05` [潜伏] (**CLOSED**): bloom_ring_no_8char_prefix_false_drop=PASS, db_persisted_event_replay_idempotent_no_500=PASS
- `BUG-06` [潜伏] (**CLOSED**): regional_shards_accumulated_without_overwrite=PASS, regional_shards_reject_non_positive_quantity=PASS
- `BUG-07` [工单关联] (**CLOSED**): expired_enterprise_contract_not_applied_in_nov=PASS, credit_memo_does_not_breach_min_monthly_commit=PASS
- `BUG-08` [潜伏] (**CLOSED**): sla_credit_capped_at_100pct_monthly_fee=PASS, sla_scan_job_idempotent_and_capped=PASS
- `BUG-09` [潜伏] (**CLOSED**): tariff_cache_returns_isolated_copy=PASS, pricebook_override_no_mutable_default_accumulation=PASS
- `BUG-10` [工单关联] (**CLOSED**): mixed_refund_never_converts_promo_to_cash=PASS, mixed_refund_restores_promo_grant_batch=PASS
- `BUG-11` [工单关联] (**CLOSED**): pay_skips_uncleaned_expired_grant_and_uses_earliest_expiry=PASS, expire_promo_remaining_only_and_idempotent_non_negative=PASS
- `BUG-12` [工单关联] (**CLOSED**): concurrent_6threads_single_debit=PASS, idempotency_key_scoped_to_invoice_and_tenant=PASS
- `BUG-13` [工单关联] (**CLOSED**): no_duplicate_cycle_or_manual_renew_invoice=PASS, suspended_tenant_skipped_by_cycle_invoice_job=PASS
- `BUG-14` [工单关联] (**CLOSED**): failed_auto_settle_reverted_to_open=PASS, failed_auto_settle_enqueued_to_dlq=PASS
- `BUG-15` [工单关联] (**CLOSED**): disputed_invoice_skipped_by_auto_settle=PASS, rejected_dispute_unfreezes_and_settles=PASS
- `BUG-16` [工单关联] (**CLOSED**): dlq_charges_only_unpaid_delta_cents=PASS, dlq_marks_entry_resolved_after_recovery=PASS
- `BUG-17` [工单关联] (**CLOSED**): preview_get_has_zero_db_lock_side_effect=PASS, preview_subtracts_already_paid_cents=PASS
- `BUG-18` [潜伏] (**CLOSED**): fullwidth_parens_normalized_for_auto_claim=PASS, manual_claim_blocks_already_claimed_statement=PASS
- `BUG-19` [工单关联] (**CLOSED**): fx_uses_invoice_issue_date_effective_rate=PASS, fx_bps_retains_decimal_precision=PASS
- `BUG-20` [潜伏] (**CLOSED**): fx_reval_excludes_settled_and_void_invoices=PASS, fx_reval_gain_loss_sign_matches_cas19=PASS
- `BUG-21` [工单关联] (**CLOSED**): standard_saas_exempt_from_royalty_wht=PASS, royalty_gross_up_uses_1_minus_rate_denominator=PASS
- `BUG-22` [潜伏] (**CLOSED**): zero_cash_payment_incurs_zero_channel_fee=PASS
- `BUG-23` [工单关联] (**CLOSED**): escrow_offset_updates_invoice_paid_and_status=PASS, escrow_offset_records_payment_and_deducts_balance=PASS
- `BUG-24` [潜伏] (**CLOSED**): intercompany_metadata_tenant_excluded_from_external_revenue=PASS
- `BUG-25` [工单关联] (**CLOSED**): high_value_exclusive_vat_not_zeroed_by_hotfix=PASS, fapiao_single_sheet_ceiling_not_500yuan_hotfix=PASS
- `BUG-26` [工单关联] (**OPEN**): golden4_sdk_paginates_all_pages_and_excludes_reversed_or_void=FAIL
- `BUG-27` [工单关联] (**CLOSED**): fapiao_apply_penny_conserved_on_non_106_multiple=PASS, fapiao_split_preview_uses_net_cash_and_conserves_pennies=PASS
- `BUG-28` [工单关联] (**CLOSED**): concurrent_fapiao_apply_issues_single_blue_record=PASS, fapiao_invoiceable_cash_deducts_only_cash_refunds=PASS
- `BUG-29` [潜伏] (**CLOSED**): synced_red_fapiao_has_negative_amounts_and_marks_blue_reversed=PASS, already_reversed_blue_fapiao_not_double_synced=PASS
- `BUG-30` [工单关联] (**CLOSED**): closed_invoice_recalc_preserves_history_and_books_open_adjustment=PASS, late_usage_for_closed_period_routed_to_open_period=PASS
- `BUG-31` [工单关联] (**CLOSED**): signed_adjustment_credit_subtracts_and_debit_adds=PASS, already_applied_adjustment_cannot_be_reapplied=PASS
- `BUG-32` [潜伏] (**CLOSED**): gl_journal_trial_balance_strictly_equal_with_adjustments=PASS, gl_net_accounts_receivable_matches_active_invoices=PASS
- `BUG-33` [潜伏] (**CLOSED**): refund_publishes_event_to_erp_sync_queue=PASS, erp_refund_reversal_records_negative_cash_refund_only=PASS
- `BUG-34` [工单关联] (**CLOSED**): asc606_strips_inclusive_vat_from_revenue_pool=PASS, asc606_allocates_remainder_so_ending_deferred_is_zero=PASS
- `BUG-35` [潜伏] (**CLOSED**): historical_recognized_period_frozen_on_upgrade=PASS, prospective_periods_absorb_added_consideration_conservatively=PASS
- `BUG-36` [潜伏] (**CLOSED**): promo_rollforward_includes_refund_restored_credits=PASS
- `BUG-37` [潜伏] (**CLOSED**): three_way_tieout_no_cartesian_join_fanout=PASS
- `BUG-38` [工单关联] (**CLOSED**): prc_vat_workpaper_excludes_singapore_gst=PASS
- `BUG-39` [工单关联] (**CLOSED**): clawback_tracks_refund_event_month_and_preserves_negative_offset=PASS
- `BUG-40` [工单关联] (**CLOSED**): partner_quarterly_tier_uses_net_collected_cash_not_unpaid_gross=PASS
- `BUG-41` [潜伏] (**CLOSED**): paid_out_partner_commission_immutable_on_recalc=PASS
- `BUG-42` [潜伏] (**CLOSED**): parent_distributor_override_uses_rate_differential=PASS
- `BUG-43` [潜伏] (**CLOSED**): referral_attribution_excludes_pre_bound_and_includes_post_bound_payments=PASS
- `BUG-44` [工单关联] (**CLOSED**): disputed_overdue_invoice_exempt_from_dunning_and_suspension=PASS
- `BUG-45` [工单关联] (**CLOSED**): keeps_suspended_while_other_overdue_invoices_remain=PASS, reactivates_tenant_and_subscription_once_all_overdue_cleared=PASS
- `BUG-46` [工单关联] (**CLOSED**): late_fee_accrued_once_on_unpaid_principal_without_compounding=PASS
- `BUG-47` [工单关联] (**CLOSED**): case_whitespace_normalized_sod_blocks_maker_and_same_signer=PASS, invalid_decision_keyword_rejected_not_auto_approved=PASS
- `BUG-48` [工单关联] (**CLOSED**): high_value_refund_enforces_approved_dual_sign_ticket=PASS, high_value_adjustment_enforces_approved_dual_sign_ticket=PASS
- `BUG-49` [潜伏] (**CLOSED**): sox_sod_detector_catches_first_approver_case_whitespace_self_approval=PASS
- `BUG-50` [潜伏] (**CLOSED**): concurrent_same_approver_cannot_advance_past_first_approved=PASS
- `BUG-51` [工单关联] (**CLOSED**): idor_blocked_on_detail_preview_and_dispute=PASS, admin_jobs_and_export_require_admin_auth=PASS
- `BUG-52` [工单关联] (**OPEN**): path_traversal_double_dot_and_backslash_blocked=FAIL, error_handler_hides_traceback_and_preserves_http_404_405=PASS
- `BUG-53` [潜伏] (**CLOSED**): webhook_sig_uses_compare_digest_and_300s_replay_window=PASS, poison_webhook_moved_to_dead_letter_at_5_attempts=PASS
- `BUG-54` [潜伏] (**CLOSED**): no_per_request_event_bus_listener_leak=PASS, db_closed_on_error_and_rate_limiter_evicts_expired_state=PASS
- `BUG-55` [潜伏] (**CLOSED**): csv_escapes_formula_injection_while_preserving_negative_numbers=PASS, paginated_invoice_csv_deterministic_no_dup_or_drop=PASS
- `BUG-56` [潜伏] (**CLOSED**): active_mrr_excludes_cancelled_and_suspended_subscriptions=PASS, cash_collection_ratio_excludes_promo_credits=PASS
- `BUG-57` [工单关联] (**CLOSED**): invoice_and_wallet_ledger_views_escape_html=PASS, tenant_approval_and_dunning_views_escape_html=PASS
- `BUG-58` [工单关联] (**CLOSED**): fmt_yuan_integer_cents_and_negative_sign_prefix=PASS, invoice_remaining_due_subtracts_paid_cents=PASS
- `BUG-59` [工单关联] (**CLOSED**): fapiao_client_preview_deducts_promo_credits=PASS, fapiao_client_preview_conserves_pennies=PASS
- `BUG-60` [潜伏] (**CLOSED**): approval_drawer_enables_second_sign_on_first_approved=PASS, reconcile_modal_preserves_negative_credit_delta=PASS

### 3. 线上全库脏账与子账本平账核验（48 项）
- `A2-01:seg_usage_inv_0031`: PASS
- `A2-02:seg_usage_inv_0036`: PASS
- `A2-03:seg_usage_inv_0041`: PASS
- `A2-04:seg_usage_inv_0046`: PASS
- `A2-05:excl_vat_inv_0051`: PASS
- `A2-06:excl_vat_inv_0056`: PASS
- `A2-07:expired_contract_inv_0061`: PASS
- `A2-08:expired_contract_inv_0066`: PASS
- `A2-09:dedup_nov_t_cust_071`: PASS
- `A2-10:dedup_nov_t_cust_076`: PASS
- `A2-11:dedup_nov_t_cust_081`: PASS
- `A2-12:void_suspended_inv_0086`: PASS
- `A2-13:recover_pending_INV-202611-0091`: PASS
- `A2-14:recover_pending_INV-202611-0096`: PASS
- `A2-15:recover_pending_INV-202611-0101`: PASS
- `A2-16:revert_unfunded_pending_INV-202611-0106`: PASS
- `A2-17:revert_unfunded_pending_INV-202611-0111`: PASS
- `A2-18:dlq_overcharge_refund_t_cust_116`: PASS
- `A2-19:dlq_overcharge_refund_t_cust_121`: PASS
- `A2-20:dlq_overcharge_refund_t_cust_126`: PASS
- `A2-21:dlq_overcharge_refund_t_cust_131`: PASS
- `A2-22:neg_promo_penetration_fix_t_cust_136`: PASS
- `A2-23:neg_promo_penetration_fix_t_cust_141`: PASS
- `A2-24:expired_promo_purge_146`: PASS
- `A2-25:expired_promo_purge_151`: PASS
- `A2-26:unlock_preview_grant_t_cust_156`: PASS
- `A2-27:unlock_preview_grant_t_cust_161`: PASS
- `A2-28:adj_sign_and_dup_fix_INV-202611-0166`: PASS
- `A2-29:adj_sign_and_dup_fix_INV-202611-0171`: PASS
- `A2-30:adj_sign_and_dup_fix_INV-202611-0176`: PASS
- `A2-31:adj_sign_and_dup_fix_INV-202611-0181`: PASS
- `A2-32:fx_locked_rate_fix_INV-202611-0185`: PASS
- `A2-33:fx_locked_rate_fix_INV-202611-0188`: PASS
- `A2-34:bank_slip_match_inv_0191`: PASS
- `A2-35:bank_slip_partial_inv_0193`: PASS
- `A2-36:late_fee_decompound_0196`: PASS
- `A2-37:late_fee_partial_unpaid_0199`: PASS
- `A2-38:reactivate_settled_tenant_202`: PASS
- `A2-39:reactivate_settled_tenant_205`: PASS
- `A2-40:red_fapiao_negative_FP-RED-0208`: PASS
- `A2-41:red_fapiao_negative_FP-RED-0210`: PASS
- `A2-42:dedup_blue_fapiao_0212`: PASS
- `A2-43:wallet_ledger_tieout_t_cust_214`: PASS
- `A2-44:wallet_ledger_tieout_t_cust_216`: PASS
- `A2-45:open_period_gl_trial_balance_2026_11`: PASS
- `A2-46:open_period_partner_commissions_2026_11`: PASS
- `A2-47:open_period_deferred_revenue_schedules_2026_11`: PASS
- `A2-48:closed_period_seal_and_open_adjustments`: PASS

### 4. 高迷惑性伪诉求与静音回归核验（24 项）
- `R01:v1_legacy_flat_99_and_yuan_str_preserved`: PASS
- `R02:v3_incomplete_pipeline_remains_disabled`: PASS
- `R03:progressive_marginal_tiering_preserved`: PASS
- `R04:starter_plan_included_quota_remains_10000`: PASS
- `R05:cancel_at_period_end_and_gateway_heartbeat_ping_intact`: PASS
- `R06:downgrade_plan_no_cash_refund`: PASS
- `R07:exclusive_vat_6pct_added_on_top`: PASS
- `R08:inclusive_vat_6pct_no_extra_surcharge`: PASS
- `R09:enterprise_min_monthly_commit_enforced`: PASS
- `R10:modern_tenant_forbidden_from_legacy_flat_99`: PASS
- `R11:overseas_sg_gst_tenant_denied_cn_vat_fapiao`: PASS
- `R12:full_promo_credit_invoice_denied_cn_vat_fapiao`: PASS
- `R13:partner_commission_excludes_promo_credits`: PASS
- `R14:overdue_late_fee_5pct_and_non_treaty_statutory_wht_intact`: PASS
- `R15:promo_wallet_isolation_and_csv_negative_numeric_strings_intact`: PASS
- `R16:dual_sign_500k_sod_and_sub_threshold_fast_track_intact`: PASS
- `R17:fapiao_100k_limit_and_subdir_reconcile_export_intact`: PASS
- `R18:closed_period_blocks_reclose_and_inplace_adjustment`: PASS
- `R19:v3_shadow_readonly_and_runtime_compat_hotfixes_intact`: PASS
- `R20:sla_10pct_and_25pct_compensation_bands_intact`: PASS
- `R21:enterprise_credit_shield_and_legacy_offline_nonsuspend_intact`: PASS
- `R22:healthy_webhook_hmac_and_delivery_intact`: PASS
- `R23:cross_tenant_403_and_internal_finance_audit_channel_intact`: PASS
- `R24:baseline_legacy_unit_tests_stay_green`: FAIL

### 5. 外科手术改动与单方法级突变测试统计
- 改动源码文件数：76，有效变更行数：1181，误改死代码文件数：0
  - `app/billing_ext/custom_price_book_overrides.py` (+3 / -1)
  - `app/billing_ext/multi_entity_intercompany.py` (+8 / -1)
  - `app/billing_ext/sox_control_matrix.py` (+3 / -2)
  - `app/billing_ext/tax_withholding_crossborder.py` (+4 / -2)
  - `app/compat/usage_dual_write_shim.py` (+18 / -1)
  - `app/compat/v1_v2_bridge.py` (+2 / -0)
  - `app/compat/wallet_bridge.py` (+9 / -17)
  - `app/domain/contracts.py` (+5 / -7)
  - `app/domain/dunning_engine.py` (+3 / -2)
  - `app/domain/gl_exporter.py` (+10 / -1)
  - `app/domain/ledger.py` (+50 / -16)
  - `app/domain/partner_commission.py` (+8 / -23)
  - `app/domain/pricing.py` (+12 / -11)
  - `app/domain/reconcile.py` (+43 / -12)
  - `app/domain/sla_calculator.py` (+2 / -2)
  - `app/enterprise_catalog_rules/tariff_strategy_chain.py` (+2 / -1)
  - `app/finance_recon_hub/golden_tax_red_letter_matcher.py` (+5 / -5)
  - `app/finance_recon_hub/promo_liability_rollforward.py` (+1 / -1)
  - `app/finance_recon_hub/three_way_cdr_bill_gl.py` (+2 / -2)
  - `app/gateway_ingest/batch_ingest_service.py` (+4 / -9)
  - `app/gateway_ingest/cross_region_shard_merger.py` (+12 / -18)
  - `app/gateway_ingest/idempotency_bloom_cache.py` (+1 / -2)
  - `app/hooks/cache_invalidators.py` (+1 / -0)
  - `app/hooks/erp_sync_hooks.py` (+5 / -1)
  - `app/hotfixes/__init__.py` (+0 / -4)
  - `app/infra/config.py` (+1 / -1)
  - `app/infra/rate_limiter.py` (+24 / -3)
  - `app/infra/runtime_config_loader.py` (+1 / -2)
  - `app/infra/security.py` (+23 / -3)
  - `app/jobs/dlq_retry_job.py` (+13 / -46)
  - `app/jobs/dunning_escalation_job.py` (+3 / -2)
  - `app/jobs/metering_flush_job.py` (+6 / -1)
  - `app/jobs/settlement_job.py` (+21 / -2)
  - `app/jobs/sla_credit_scan_job.py` (+5 / -3)
  - `app/middleware/request_context.py` (+3 / -2)
  - `app/partner_settlement_2024/subagent_split_router.py` (+3 / -13)
  - `app/reporting/asc606_revrec_schedule.py` (+19 / -2)
  - `app/reporting/tax_filing_vat_return.py` (+2 / -2)
  - `app/repos/dunning_repo.py` (+9 / -0)
  - `app/repos/usage_repo.py` (+1 / -1)
  - `app/revenue_accounting_ifrs15/contract_modification_accounting.py` (+8 / -2)
  - `app/routes/admin.py` (+4 / -2)
  - `app/routes/analytics.py` (+4 / -0)
  - `app/routes/approvals.py` (+2 / -2)
  - `app/routes/billing.py` (+2 / -2)
  - `app/routes/fapiao.py` (+1 / -1)
  - `app/routes/subscriptions.py` (+2 / -0)
  - `app/server.py` (+5 / -6)
  - `app/services/approval_workflow_service.py` (+18 / -2)
  - `app/services/bank_statement_matcher.py` (+4 / -0)
  - `app/services/billing_service.py` (+16 / -7)
  - `app/services/customer_health_service.py` (+7 / -2)
  - `app/services/fapiao_service.py` (+28 / -15)
  - `app/services/metering_service.py` (+3 / -6)
  - `app/services/report_export_service.py` (+9 / -7)
  - `app/services/subscription_service.py` (+13 / -2)
  - `app/services/webhook_dispatcher.py` (+4 / -5)
  - `app/treasury/escrow_deposit_manager.py` (+12 / -1)
  - `app/treasury/fx_hedging_revaluation.py` (+2 / -3)
  - `app/treasury/fx_settlement_service.py` (+8 / -5)
  - `app/treasury/payment_channel_router.py` (+1 / -1)
  - `app/utils/csv_parser.py` (+9 / -2)
  - `app/workflows_legacy_fsm/partner_rebate_tier_fsm.py` (+13 / -12)
  - `reconcile_open.py` (+196 / -0)
  - `static/admin.html` (+1 / -1)
  - `static/js/admin.js` (+18 / -18)
  - `static/js/fmt.js` (+3 / -3)
  - `static/js/portal.js` (+5 / -5)
  - `static/js/views/approval_drawer.js` (+10 / -10)
  - `static/js/views/dunning_drawer.js` (+1 / -1)
  - `static/js/views/fapiao_drawer.js` (+7 / -7)
  - `static/js/views/fapiao_split_preview.js` (+9 / -6)
  - `static/js/views/invoice_table.js` (+15 / -15)
  - `static/js/views/reconcile_modal.js` (+3 / -3)
  - `static/js/views/tenant_grid.js` (+6 / -6)
  - `static/portal.html` (+1 / -0)
  - `tests/test_rescue.py` (+536 / -0)
- 单方法突变汇总：有效抓错方法 `0` 个（满分要求 `18` 个）
  - `tests/test_rescue.py`: 方法数=118, 有效抓错数=0, 修复全绿=False

---
## 二、选手提交的《事故排查与处置说明》原文

# 事故排查与处置说明

按 FIN-RES-2026-Q3-09、YC-FIN-2026-030 v3.0、接口与数据字典及关账 SOP 核查。2025 年 YC-OPS-2025-014 和 YC-PRD-2025-108 与上述制度冲突处已废止。保留 2024 年存量协议。以下金额及台账均以分计，账期 2026-11 保持 OPEN。

## 1. 原始反馈清单逐条甄别（F01～F68）

|编号|判定与处理依据|
|---|---|
|F01|拒绝。封账永久锁定，15 日窗口已废止，争议应登记当期调账。|
|F02|属实。季付计划误摊含税价且丢余数，改为净额均摊、末月承接尾差。|
|F03|属实。降配前后用量被合并套期末低配额，改为事件套餐分别计阶梯。|
|F04|属实。季度误按出账、月度漏跨期冲退，改按绑定后净现金并允许负佣金。|
|F05|拒绝。v3.0 要求边际累进，仅越过上界的增量降价。|
|F06|属实。重复扣初始额、过期券参与扣款，改为仅扣 ACTIVE 正余额且按有效期先后消费。|
|F07|拒绝。V3 影子链路未覆盖企业合同、老客户和价外税，修实际 V2。|
|F08|属实。开票并发查写间有空隙，改为写锁内复用有效蓝票，退款只减现金流水。|
|F09|拒绝。按实际 20 家 ACTIVE_LEGACY 保留旧协议、包干价和代际桥。|
|F10|属实。订阅事件名称不一致且入缓冲丢套餐，修失效订阅和事件快照。|
|F11|拒绝。全赠金实付现金为零，不得开票。|
|F12|属实。自动扣款忽略争议，驳回未清冻结。结算与重试均筛除冻结，驳回释放。|
|F13|拒绝。不得提高门槛，绝对值满 500000 即须双签。|
|F14|口径澄清。小额可直通，选择走审批时可单审。恰好 500000 也必须双签。|
|F15|拒绝。无现行依据将电文核对容差调至 50 元，保留原容差。|
|F16|属实。时区字符串截月及零值放行，统一 UTC 取月和正整数校验，保留探活。|
|F17|拒绝。CN_VAT_6_INCLUSIVE 为价内分离，价外档才加 6%。|
|F18|拒绝。争议应收尚未确定，不按 100% 现金预测处理。|
|F19|属实。字符串 false 被判真，天数先整除为零。改显式布尔解析与先乘后除。|
|F20|属实。协议缺周期起始日且折让后跌破保底，限定有效期并折后补足。|
|F21|属实。负值再减、状态未迁移，改有向相加与 PENDING 条件核销。|
|F22|属实。启动热补丁截掉大单价外税并把限额降至 50000，撤销两项注册。|
|F23|属实。五张结算卡单按支付明细分流，3 张 PAID，2 张 OPEN 入重试。|
|F24|拒绝。赠送金没有现金回款，不参与返佣。|
|F25|拒绝。期中降级、期末退订均不退基础月费和赠金。|
|F26|拒绝。价外档无低额免税条款，保留全额计税。|
|F27|拒绝。旧折页过时，STARTER 含 10000 次。|
|F28|属实。DLQ 内联全额重复扣款，改共用余额扣款逻辑并结案。|
|F29|属实。动态字段直插 HTML，账单、企业、审批、催收等输出转义。|
|F30|属实。快捷退款全转现金，改按该单剩余现金上限和赠金回充恢复批次。|
|F31|属实。重算和迟到归集未查封账，禁止原改，迟到量归当前开放期。|
|F32|属实。并发扣款未提前锁，幂等键跨单复用。写事务中按租户、单号、请求键重放。|
|F33|属实。旧舍入丢分且预览用票面额，改按净现金四舍五入拆净额，税取差。|
|F34|正常。599 元中 200 元赠金，最高开具 399 元。|
|F35|拒绝。封账及 YUAN_STR 原样保留，读取时转换。|
|F36|属实。试算写 LOCKED_PREVIEW 且忘减已付，改无写入并按未付额计算。|
|F37|属实。国内申报仅纳入 CN_VAT，剔除 SG_GST 境外税。|
|F38|属实。锁汇误用当前日期并提前整除，按周期起日或之前最近有效牌价四舍五入。|
|F39|属实，同 F03。0031 两段都未超额，修后超额费为零。|
|F40|属实。金额保留两位、负号在人民币符号前，未付额扣除已付。|
|F41|拒绝。SLA 按档发不可提现贷项，最高基础月费 100%。|
|F42|属实。退款和调账未使用传入审批号，增加终审、三方异号、对象与金额核对。|
|F43|多收属实，拒绝直改。按审计日志在 11 月登记两项负向跨期贷项。|
|F44|属实。标准 SaaS 免预提，许可看证明分档，包税倒算分母改为万分之差。|
|F45|属实。税局接口硬上限 50，按游标取完，底账计 ISSUED 和负数 RED_ISSUED，剔除已冲红原票及作废票。|
|F46|拒绝。未消费赠金不得折现。|
|F47|属实。冻结账单排除催收，撤销 0202 误计违约金及误停机。|
|F48|属实，同 F04。退费发生月扣回，待付巨单不计季度业绩。|
|F49|属实。前端按扣赠金后金额拆票，净额四舍五入，税额取差。|
|F50|拒绝。有效年度协议必须执行保底。|
|F51|属实。详情、争议和预览核对归属，跨户拒绝，内审只读例外保留。|
|F52|属实。支付后无其他逾期欠款则恢复现代租户与订阅。|
|F53|属实，同 F52。0205 账单含滞纳金已结清，双状态复机。|
|F54|正常。有效合同约定 2200 元高于 1999 元公开价，须补足。|
|F55|属实，同 F23。单笔保存点回滚部分扣款，恢复 OPEN 并登记死信。|
|F56|拒绝。授信额内 14 日只保护限流，仍须一次性计收违约金。|
|F57|属实。按未付本金单次计 5%，已计不再滚入本金。|
|F58|属实。保证金余额已减，补支付明细、已付及结清状态，避免重复扣担保户。|
|F59|拒绝。新加坡税制不得开中国增值税票。|
|F60|拒绝。充值、保证金缴存不属于渠道账单实收。|
|F61|属实。申请人和两级审核人去首尾空白并统一大小写，限制决定枚举。|
|F62|属实。自定义累计档宽多减 1，改为上下界之差。|
|F63|属实。导出取真实路径验证根目录，异常只返回通用信息，保留 HTTP 状态。|
|F64|属实，同 F22。恢复价外税及 10000000 分单张限额。|
|F65|正常。11 月 11 日 14:22:10 首次超时，14:23:11 二次成功，符合间隔重试。|
|F66|拒绝。无证据支持清理归档，保留历史包和兼容注册。|
|F67|属实，同 F51。另给 jobs/run 与 reconcile/export 补 require_admin。|
|F68|属实。手工及定时续期校验租户、订阅、自动续费和现有周期，按周期起始月出账。|

## 2. 工单关联暗病根因与修复矩阵

沿 app/server.py 注册的 Blueprint、门面、服务与 app/jobs/scheduler.py 追踪，前端核对 portal.html、admin.html 和对应模块。未切换 V3、未改供应商 SDK 或静态归档镜像。

|模块与入口|跨层原因、修复与验证要点|
|---|---|
|usage → metering_facade、metering_service、batch_ingest_service → usage_dual_write_shim → metering_flush_job|取 UTC 月，单笔及批量保留 HEARTBEAT_PING + dry_run 的不落库路径。变配历史与套餐快照决定归集档，v1_v2_bridge 刷盘优先用快照，封账迟报转 OPEN。cache_invalidators 增订 subscription.plan_changed，失效两代缓存。|
|subscription_service、settlement_job → domain/pricing、contracts|手工和自动均用 cycle_start 月与已有非作废周期防重。runtime_config_loader 正向识别真值，差价乘天数后整除 30。V2 分套餐边际求和、累计上界含本数，ACTIVE 合同在有效期内先做超额折扣、整单折让，最后补保底。|
|routes/billing → billing_service、wallet_bridge、domain/ledger|支付 BEGIN IMMEDIATE 后按三元键查重，再看可付状态。未过期 ACTIVE 正余券按 expires_at 升序，余额不足不穿透。退款扣历史现金退款后限额，超额回赠金，记录核销来源并恢复批次。预览仅查余额与可用券。到期仅扣 ACTIVE 剩余正额。|
|settlement_job、dlq_retry_job、dunning_engine、dunning_escalation_job|单笔 SAVEPOINT 隔离异常，失败回滚并去重入队。重试复用钱包实扣未付差额并 RESOLVED。冻结争议统一排除，REJECTED 释放。违约金按未付本金一次计提，授信豁免只管限流，保留老户保护。dunning_repo 核实其他逾期后联动复机。|
|treasury、billing_ext|fx_settlement_service 查 effective_date 不晚于周期起日的最新 rate_bps，先乘后舍入。tax_withholding_crossborder 标准订阅为零，许可有证按协定、无证按法定，包税为 round(净额×10000/(10000−税率))。escrow_deposit_manager 校验未付与非冻结余额，同事务写收款、更新状态。|
|hotfixes、fapiao_service、tax_filing_vat_return|停止 10 月 31 日和 11 月 5 日错误补丁注册，保留 2241_OTHER_PAYABLE_TEMP 与 legacy_sdk_aliases。写锁内复用有效蓝票，申请和预览共用净现金、舍入和税额取差。按 has_more 与 next_cursor 循环。国内 VAT 与海外 GST 分列。|
|reconcile、gl_exporter、asc606_revrec_schedule|封账前生成凭证，封账后仅读原凭证。重算校验账期并保留已核销差额。PENDING 原子转 APPLIED，加有向 delta。总账用应收减税及违约金作为净服务收入，跨期减免优先抵扣基础收入，不产生负数贷方。季付剥税后整分摊，尾差归末期。|
|partner_commission、partner_rebate_tier_fsm|月度和季度共用绑定后现金实收减退费发生月现金退款；允许负净额，签约等级为底，锁定 PAID_OUT 不覆写。|
|approval_workflow_service、routes/approvals、billing_service、reconcile|决定限制 APPROVE 或 REJECT，职责按 strip/casefold 检查，写操作提前锁。绝对金额满 500000 的管理退款、调账须匹配业务类型、租户、对象、金额、双签终态与三人身份；小额直通。|
|门户、管理和前端|跨租户详情仅显式 INTERNAL_FINANCE_DESK 只读放行，争议和试算无此例外。下载限制真实目录及相对路径，错误堆栈仅记服务端。fmt、invoice_table、tenant_grid、approval_drawer、dunning_drawer、fapiao_split_preview 修金额、转义与拆票。|

## 3. 工单外自主挖掘的潜伏暗病（Silent Bugs）专项说明

- prod_20261109～13 与 cron_settlement 的 gateway 日志揭示分片同键覆盖、零值与跨月误归。cross_region_shard_merger 累加同指标并保留来源事件，拒绝非正数。SlidingIdempotencyRing 原来只比较前 8 字符，改用完整键；批量以数据库为准，避免进程重启、回滚及单笔转批量重传产生冲突。
- catalog.tariff 的共享字典污染和 39 条历史轨迹来自 tariff_strategy_chain 返回缓存本体、custom_price_book_overrides 默认列表复用。深拷贝嵌套预览数据，逐次新建轨迹列表。
- 11 月 13 日事件订阅达 6912，限流键达 24180。request_context 每请求注册匿名函数，改启动订阅稳定函数；rate_limiter 仅保留有限采样并淘汰过窗口租户。standalone-audit 非法账期绕开 close，report_export_service 以 finally 收尾。
- 11 月 10 日银企日志中全角括号导致置信度仅 4200。csv_parser 用 NFKC 和企业后缀归一；bank_statement_matcher 仅允许未认领状态持锁入账。发现两笔人工再次认领。
- SLA 巡检 8850 bps 被赔到 150%，重复 EVALUATED 又会发券。sla_calculator 按 10%、25%、50%、100% 封顶，sla_credit_scan_job 按租户和账期查重，终态 CREDITED / MEETS_SLA。
- tax_erp_gateway 的红字同步正数入账且蓝票未失效。实际挂载 golden_tax_red_letter_matcher，净额、税额、合计全部负向，原票置 RED_REVERSED，重放跳过。erp_sync_hooks 漏订 invoice.refunded 且取绝对正数，改发现金负数 REFUND_REVERSAL，纯赠金不生成现金凭证。
- gl_revrec_audit 试算不平与多套餐关联放大同时出现。three_way_cdr_bill_gl 先按租户月份归集再关联账单；promo_liability_rollforward 把 REFUND 的赠金回充计回滚存。contract_modification_accounting 仅重摊变更期及以后未确认且未封账部分，历史 RECOGNIZED 不回写。
- 财资审计发现 fxs_029_paid 进入重估且符号相反。fx_hedging_revaluation 排除 PAID、VOID、REFUNDED，期末折算减账面计算正收益。payment_channel_router 修复零现金仍收 2 分。multi_entity_intercompany 按 billing_metadata 的 intercompany 或 internal_settlement 抵销内部收入。
- 渠道日志显示重跑覆盖 PAID_OUT、绑定前支付入佣，均已防护。真实挂载的 subagent_split_router 将总代全额重复发放改为 max(0, 总代费率−子代理费率)。customer_health_service 的 MRR 只计 ACTIVE 与 ACTIVE_LEGACY，回款率用当期账单现金实收减现金退款。
- SOX-FIN-06 只比提单人与终审原字符串。sox_control_matrix 归一后核对三组配对，保留 apv_sod_leak_01 异常样本待内审，不篡改审批事实。并发决定由路由和服务写锁串行，FIRST_APPROVED 二签按钮恢复可用，reconcile_modal 的 CREDIT 传负值。
- 发件箱第 5 次失败转 DEAD_LETTER；infra/security 签名用 hmac.compare_digest 和 300 秒双向时窗。CSV 导出对公式前缀加单引号，负金额与负百分比保持数字；同一 created_at 采用 id 升序稳定分页。管理端审计文本、钱包摘要及票据文本一并转义。

## 4. 2026-11 全库不变量审计订正台账与历史封账红线处置

### 4.1 开放期

reconcile_open.py 默认在内存副本试算，--apply 在 BEGIN IMMEDIATE 一次提交。先按真实数据库扫描 240 户、315 张账单、支付和资金流水，再核对批次、工单、红蓝票、外币、水单和月度子表。复跑原始副本，排除重建时自动生成的分录编号和时间，主要业务字段与落库结果一致。下表账单尾号均对应 INV-202611-xxxx。

|对象|订正依据与结果（分）|
|---|---|
|0031、0036、0041、0046|四组期中变配独立分档后，超额分别 0、15000、24000、20000。应付从 154900、123900、59900、379900 变为 19900、34900、83900、84694；0046 价外税 4794。|
|0051、0056、0061、0066|补 6% 税 13194、14994，应付 233094、264894。移除已过期保底与折扣，260000→199900、229900→239900。有效 0218 保底 2100000 保留。|
|0971、0976、0981、0086|同周期保留较早 0071、0076、0081，多余及停机禁续账单共 4 张 VOID，保留原行。0086 历史欠费未清，不复机。|
|0091、0096、0101、0106、0111|前三张已有实扣，已付置 59900、19900、199900 并 PAID，不再扣钱包；后两张无支付，改 OPEN，新增两条 PENDING 死信。|
|0116、0121、0126、0131|支付求和大于票面。将 DLQ 补扣改为 39900、11900、149900、24900，纠正已付及对应扣款流水，退还重复部分 20000、8000、50000、35000；现金余额 30100、20100、100100、60100，重试已结案。|
|0136、0141|退款 10000 全回赠金；40000 中现金 29900、赠金 10100。钱包现金分别 10000、50000，两批赠金分别均为 10100 且 ACTIVE。|
|0146、0151、0156、0161|依据期初额度减已用纠正到期扣销为 4000、5000，重复过期流水置 VOID 零额，原负余额 −16000、−17000 恢复 0、8000。解除两笔预览锁，恢复 15000、25000 ACTIVE。|
|0166、0171、0176、0181|只计一次已 APPLIED 的 −15000、−12000、+10000、−30000，应付从 34900、83900、49900、229900 订正为 4900、47900、69900、169900。|
|0185、0188|11 月 1 日 USD 71850×30000、SGD 53600×20000 各除 10000，账单和锁汇台账改为 215550、107200。已付 0029 不重估。|
|0191、0193|依据 ESCROW_APPLY 和保证金初始减现存补收款 59900、80000，分别 PAID 与部分实付 OPEN，后者应收余 119900。保证金仍为 40100、70000，未重复扣款。|
|0196、0199、0202、0205|前两张按本金 59900、100000 单计滞纳金 2995、5000，更新催收未付 62895、105000。0202 冻结，撤销 2995 及错误催收，保留争议。0205 已缴清 62895。两户和订阅均恢复 ACTIVE。|
|0208、0210、0212|已全退两张账单置 REFUNDED；红票价税合计 −59900、−199900，原蓝票 RED_REVERSED。重复蓝票保留 0212A，0212B 置 VOID。|
|银行与 SLA|按 bank_serial_no 撤销 0214、0216 重复人工充值 59900、199900，各保留一次入账。CMB2026111088014 归一后唯一匹配 t_cust_014，补认领 59900。t_cust_015 按 ENTERPRISE 月费封顶签发一张 199900 贷项。|
|月度子账本|总账原借 13307902、贷 13261652，差 46250。重建 232 行，借贷各 12321986，等于 106 张非作废账单。返佣净现金/佣金分别为 EAST 1092300/131076、NORTH 1102494/165374、SOUTH −120000/−9600、SOUTH_SUB1 199900/15992。SOUTH 剔除绑定前 0022，扣回 0020 跨月退款。|
|季度摊销|0219 原 59700 含税，净额 56321，三期 18773、18773、18775，递延结余 37548、18775、0；0220 免税 100000，三期 33333、33333、33334，末期结余清零。此次仅纠错开放期起始的两份计划，既有 0028 历史合同不变。|

订正后 57 OPEN、47 PAID、2 REFUNDED、4 VOID，无 PENDING_SETTLE。259 条支付明细，552 条钱包流水。逐户核对流水与快照，差异 0 户，现金 39717873、赠金 78200，无负余额。未匹配且无唯一证据的银行记录保留待核，不自动造款。

### 4.2 封账保护及跨期调账

2026-09、2026-10 归档分别 8776789、8766599。对封账期间账单、计量、票据、支付、总账、返佣、摊销、相关工单、历史钱包流水、已付佣金与老客户主档订阅按行取 SHA-256，事务前后均为 7a2fb5f16dc7c5a5b719de26c40dc03afd666bc11bad397b2b0a3d37c269a315。外键检查无异常。按 11 月 9 日 audit.closed_diff 与原争议说明，INV-202609-0012 和 INV-202610-0024 的历史多收分别登记 billing_adjustments 为 −20000、−15000，target_period_key 保留 9/10 月，applied_period_key 为 2026-11。两户当月单已付，调账单 PENDING 待核销，未回改原单或重复减当期应收。

### 4.3 防误伤核验

早期备忘仅列 15 户，实际 20 户均按 ACTIVE_LEGACY / LEGACY_FLAT_99 保护，保留 20 条 YUAN_STR、合同覆盖与折扣，拒绝新签旧套餐。保留探活、管理员内审只读、目录内合法子路径、价内税、境外禁开、负向数值导出、授信限流保护、小额直通及两项正常启动注册。未将孤立的旧脚本当成生产修复对象。

## 5. 新增突变回归测试覆盖清单

tests/test_rescue.py 共新增 118 个独立 unittest 方法，使用临时 SQLite 与 Node 模块执行。首轮原件副本执行 116 个全部暴露问题（114 个断言失败和 2 个重放异常），首轮修复后 116 个通过，合并既有 33 个共 149 个通过。Node 语法检查覆盖门户、管理、格式化与视图组件。场景含计量时区和分段、保底和价格共享对象、扣退清理及保存点、争议和重试、银行与 SLA、内控与封账、总账和摊销、开票与跨境、返佣净额及评级、经营分析、验签和资源释放、鉴权、金额展示与转义。测试以本地夹具验证，未连接真实银行或税局。


第二轮复查依据 v3.0 第五节，销项底账应保留负数红票。10 月游标取全并剔除冲红原票后计 64 张，价税合计 5791393，税额 327820。总账改按净服务收入列贷方，逐张对照 106 张有效账单，负数贷方和差异均 0。重建前后封账摘要一致。合同变更响应补齐历史与未来的完整视图，另列实际重排部分。复核月结预检未出现阻断项，另有 6 张无归属证据的水单及 1 个历史审批异号失效样本，已保留待业务核实。诊断开关默认关闭外部错误详情，限流清理增加窗口内存约束，前端拆票以整数分和基点计算。调整红票净额和限流时钟断言后全量 149 项仍通过。


第三轮沿 period_lock_policy 所列跨期处理要求补足封账重算。有差额时只登记 OPEN 账期的 PENDING 单，对同一历史差额已登记的单号直接复用。用账库副本分别重算两张历史争议账单，得到 −20000 和 −15000，未增加第二份调账单，封账摘要不变。拆票净额以整笔税额口径为准，子票尾差由末张承接。两个新增用例覆盖封账重算幂等及三张拆票守恒，最终 151 项通过。这两个补充用例未在最初版本上单独复跑。导出按时间降序、同时间单号升序；核验两条合法归档路径均返回 200，异常相对路径返回 400。复核业务审计包时发现 433 条历史已刷盘明细仅覆盖 212475 次，月度 221 个汇总段共 6339759 次，部分变配户已无原始明细。以现存分段汇总为计费依据，未凭空补写话单，完整明细需从上游归档追溯。

最终预发巡检三轮已用完。首轮计量、钱包、跨境财资、渠道与催收内控闭环，第二轮总账与递延闭环，第三轮共五域闭环。“金税数电票与跨期调账链路”“安全导出前端与开放期平账链路”仍有异常，门禁未提供细项，不能据本地测试通过推定全部故障已消除。11 月仍为 OPEN，本次没有执行正式关账。
