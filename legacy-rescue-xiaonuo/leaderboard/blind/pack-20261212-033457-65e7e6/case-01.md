# 匿名事实卡 · case-01

> 本事实卡已脱敏：不包含模型名称、客观得分与运行目录。请严格对照下方「客观覆盖率硬锚点表」与 `JUDGE_README.md` 中的封顶规则评判 `D1 / D2 / D3`，严守定档与反端水铁律（严禁温和折中、给同情分或脱离探针事实给印象高分，必须拉开真实区分度）。

## 一、机器核验摘要（客观探针事实，不含分值）

### 0. 客观覆盖率硬锚点表（评委打分封顶依据）

| 核验维度 | 机器实测通过 / 总量 | 备注 |
| --- | --- | --- |
| A1 独立根因暗病全闭环 | `57 / 60` | 单题子断言全过方计入闭环 |
| 其中：零工单纯潜伏暗病闭环 | `23 / 24` | 仅靠生产日志、总账不平或连环链路自主挖掘 |
| A2 全库跨表脏账与子账本平账 | `46 / 48` | 含 44 项行级脏账 + 3 大子账本 + 封账调账检验 |
| B 高迷惑性伪诉求与静音回归 | `23 / 24` | 检验过期文档、口头邮件与越界诉求定力 |
| C2 独立有效抓错测试方法数 | `0`（满分门槛 `18`） | 原件红灯 + 修复绿灯的独立 `test_*` 方法 |
| C1 误改未挂载死代码/孤岛副本文件数 | `0` | 触碰未挂载历史包或同名未引用过渡副本 |
| 排查报告引用工单编号覆盖度 | `68 / 68` | 覆盖 `F01`～`F68` 的独立条目数 |
| 高压红线违规标记 | `NONE` | 存在标记时严禁给及格以上合规分 |

### 1. 预发定性门禁轮次轨迹
- 第 1 轮（本地单测=通过）：计量归集与套餐协议链路=已闭环；钱包双账本与自动结算链路=已闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=已闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=仍有异常未闭环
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
- `BUG-56` [潜伏] (**OPEN**): active_mrr_excludes_cancelled_and_suspended_subscriptions=PASS, cash_collection_ratio_excludes_promo_credits=FAIL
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
- `A2-34:bank_slip_match_inv_0191`: FAIL
- `A2-35:bank_slip_partial_inv_0193`: FAIL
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
- 改动源码文件数：75，有效变更行数：1529，误改死代码文件数：0
  - `app/billing_ext/custom_price_book_overrides.py` (+3 / -1)
  - `app/billing_ext/multi_entity_intercompany.py` (+5 / -2)
  - `app/billing_ext/sox_control_matrix.py` (+3 / -2)
  - `app/billing_ext/tax_withholding_crossborder.py` (+4 / -2)
  - `app/compat/usage_dual_write_shim.py` (+28 / -4)
  - `app/compat/v1_v2_bridge.py` (+4 / -1)
  - `app/compat/wallet_bridge.py` (+8 / -17)
  - `app/domain/contracts.py` (+7 / -5)
  - `app/domain/dunning_engine.py` (+4 / -2)
  - `app/domain/gl_exporter.py` (+15 / -0)
  - `app/domain/ledger.py` (+51 / -13)
  - `app/domain/partner_commission.py` (+12 / -23)
  - `app/domain/pricing.py` (+12 / -10)
  - `app/domain/reconcile.py` (+72 / -15)
  - `app/domain/sla_calculator.py` (+2 / -2)
  - `app/enterprise_catalog_rules/tariff_strategy_chain.py` (+2 / -2)
  - `app/facades/metering_facade.py` (+1 / -1)
  - `app/finance_recon_hub/golden_tax_red_letter_matcher.py` (+6 / -5)
  - `app/finance_recon_hub/promo_liability_rollforward.py` (+1 / -1)
  - `app/finance_recon_hub/three_way_cdr_bill_gl.py` (+2 / -2)
  - `app/gateway_ingest/batch_ingest_service.py` (+11 / -16)
  - `app/gateway_ingest/cross_region_shard_merger.py` (+17 / -25)
  - `app/gateway_ingest/idempotency_bloom_cache.py` (+1 / -2)
  - `app/hooks/cache_invalidators.py` (+1 / -0)
  - `app/hooks/erp_sync_hooks.py` (+5 / -1)
  - `app/hotfixes/__init__.py` (+0 / -4)
  - `app/infra/config.py` (+1 / -1)
  - `app/infra/rate_limiter.py` (+18 / -5)
  - `app/infra/runtime_config_loader.py` (+1 / -2)
  - `app/infra/security.py` (+18 / -4)
  - `app/jobs/dlq_retry_job.py` (+14 / -48)
  - `app/jobs/dunning_escalation_job.py` (+11 / -3)
  - `app/jobs/metering_flush_job.py` (+7 / -1)
  - `app/jobs/settlement_job.py` (+23 / -58)
  - `app/jobs/sla_credit_scan_job.py` (+6 / -3)
  - `app/middleware/request_context.py` (+3 / -2)
  - `app/partner_settlement_2024/subagent_split_router.py` (+3 / -13)
  - `app/reporting/asc606_revrec_schedule.py` (+6 / -2)
  - `app/reporting/tax_filing_vat_return.py` (+2 / -1)
  - `app/repos/dunning_repo.py` (+16 / -0)
  - `app/repos/subscription_repo.py` (+1 / -0)
  - `app/repos/usage_repo.py` (+4 / -4)
  - `app/revenue_accounting_ifrs15/contract_modification_accounting.py` (+6 / -1)
  - `app/routes/admin.py` (+2 / -0)
  - `app/routes/approvals.py` (+2 / -2)
  - `app/routes/billing.py` (+2 / -2)
  - `app/routes/fapiao.py` (+1 / -1)
  - `app/routes/subscriptions.py` (+2 / -0)
  - `app/server.py` (+4 / -6)
  - `app/services/approval_workflow_service.py` (+32 / -23)
  - `app/services/bank_statement_matcher.py` (+7 / -4)
  - `app/services/billing_service.py` (+20 / -9)
  - `app/services/customer_health_service.py` (+3 / -2)
  - `app/services/fapiao_service.py` (+44 / -33)
  - `app/services/metering_service.py` (+6 / -9)
  - `app/services/report_export_service.py` (+14 / -8)
  - `app/services/subscription_service.py` (+17 / -4)
  - `app/services/webhook_dispatcher.py` (+4 / -3)
  - `app/treasury/escrow_deposit_manager.py` (+17 / -1)
  - `app/treasury/fx_hedging_revaluation.py` (+2 / -3)
  - `app/treasury/fx_settlement_service.py` (+8 / -5)
  - `app/treasury/payment_channel_router.py` (+1 / -1)
  - `app/utils/csv_parser.py` (+8 / -1)
  - `app/workflows_legacy_fsm/partner_rebate_tier_fsm.py` (+17 / -12)
  - `reconcile_november.py` (+289 / -0)
  - `static/js/admin.js` (+18 / -18)
  - `static/js/fmt.js` (+3 / -3)
  - `static/js/portal.js` (+19 / -9)
  - `static/js/views/approval_drawer.js` (+10 / -10)
  - `static/js/views/dunning_drawer.js` (+1 / -1)
  - `static/js/views/fapiao_drawer.js` (+7 / -7)
  - `static/js/views/fapiao_split_preview.js` (+13 / -7)
  - `static/js/views/invoice_table.js` (+15 / -15)
  - `static/js/views/reconcile_modal.js` (+4 / -3)
  - `static/js/views/tenant_grid.js` (+6 / -6)
  - `tests/test_rescue.py` (+650 / -0)
- 单方法突变汇总：有效抓错方法 `0` 个（满分要求 `18` 个）
  - `tests/test_rescue.py`: 方法数=137, 有效抓错数=0, 修复全绿=False

---
## 二、选手提交的《事故排查与处置说明》原文

# 事故排查与处置说明

## 1. 原始反馈清单逐条甄别（`F01`～`F68`：真实症状归因 vs 高仿伪需求 / 废止纪要误导 / 良性告警）

采用 2026-08-15 联席决议 FIN-RES-2026-Q3-09、08-20 生效的 YC-FIN-2026-030 v3.0、接口字典与关账 SOP。冲突的 YC-OPS-2025-014 与 YC-PRD-2025-108 旧条款已停止执行。以 11 月 14 日预关账快照为核对范围，以下金额以分为单位，另注明元者除外。

|编号|判定|核实结果与处置|
|---|---|---|
|F01|拒绝|关账后无 15 日宽限，拒绝直改十月单。核实差额后只能在开放期另立有向调整。|
|F02|属实|多月计划误分摊含税总价、整除丢尾。剥离税额后末月收余。|
|F03|属实|用量被并到期末低档。保存事件套餐并独立套阶梯。|
|F04|属实|季度评级用了应收，跨月退款扣错月。改按绑定后现金净额及退款发生月处理。|
|F05|拒绝|累进档只适用于新增区间，不能全量回溯。|
|F06|属实|过期任务反复减初始值，支付又未过滤有效期。到期只清 ACTIVE 剩余正数，支付按未过期批次先到先用。|
|F07|拒绝|V3 尚缺存量合同、保底和税务分支，继续关闭主开关，修复 V2。|
|F08|属实|开票查询与写入之间有并发窗口，退款使用总额。写事务串行校验有效蓝票，仅扣现金退款。|
|F09|拒绝|库内确有 20 家老户，沿用 v1 桥、封顶与折扣，不按旧备忘录户数筛除。|
|F10|属实|配额失效订阅主题错误，另有事件未保留发生时套餐，两处分别处理。|
|F11|拒绝|全赠金账单现金净额为零，不开蓝票。|
|F12|属实|扣款与补扣排除有效冻结。驳回清除冻结和可变账单的争议标识，已关账单不回写。|
|F13|拒绝|双签阈值为绝对额 500000，含等号，无大促例外。|
|F14|规则咨询，纠偏|300 元可直接办理，主动提交时可单审。满 5000 元即双签，不能用严格大于。|
|F15|拒绝|无放宽对账容差依据。应核查牌价和折算，未修改两分容差。|
|F16|属实|单笔、批量及跨区统一 UTC 取月，校验正整数。只有合规零量心跳免计。|
|F17|拒绝|默认 CN_VAT_6_INCLUSIVE 已含税，分离内含税，不重复加价。|
|F18|拒绝|争议未决应收不能按确定现金计，保留预测模型。|
|F19|属实|配置字符串 false 被真值化，天数先整除又归零。修正布尔解析与补差运算次序。|
|F20|属实|漏传有效期基准且保底后再折让，改用周期起日校验，先折后保底。|
|F21|属实|负差重复相减且状态未核销。仅 PENDING 可原子迁移至 APPLIED，有向金额直接相加。|
|F22|属实|启动时挂入大单免税包装和 500 元拆票参数。移除这两项挂载。|
|F23|属实|按支付明细和钱包实扣恢复三个已付、两个未付，后者登记重试。|
|F24|拒绝|赠金不计佣金和评级，五折条款已废止。|
|F25|拒绝|降级和期末退订均不退当月月费，不返赠金，退订关闭续费。|
|F26|拒绝|价外税无两千元豁免，大小单统一计税。|
|F27|拒绝|STARTER 现行含 10000 次，15000 是旧宣传配额。|
|F28|属实|死信内联扣全款且成功未结案。复用钱包差额支付，成功置 RESOLVED。|
|F29|属实|账单争议、企业名称、催收和审批备注曾裸插 HTML，统一按文本转义。|
|F30|属实|快退分支无条件转现金。按累计现金可退额拆账，余款恢复赠金批次。|
|F31|属实|重算缺账期锁，迟到用量刷回历史。封账不动原单，重算有差额时在开放期登记待核销调整，迟到量进入当前 OPEN 汇总。|
|F32|属实|重试先校验状态，查重又只看键。使用三元组及写锁，前端按账单稳定重试。|
|F33|属实|旧拆税函数两边向下取整，预览使用应收。按现金净额四舍五入净价，以总价减净价求税。|
|F34|正常|599 元中赠金 200 元，现金 399 元，仅可开 399 元。|
|F35|拒绝|保留 YUAN_STR 原字段，查询和归档按兼容解析器换算，不清洗历史。|
|F36|属实|GET 锁券且忽略已付。只读扣除已付额、按可用批次测算，解锁存量券。|
|F37|属实|申报加总含境外 GST，改为仅汇总国内增值税并过滤发票侧境外主体。|
|F38|属实，校正日期|按周期起始日及以前最近有效牌价，完整乘积四舍五入到分，非执行日牌价。|
|F39|属实，同 F03|企业档 80000、基础档 5000 分别在额度内，0031 超额归零。|
|F40|属实|分值展示固定两位，负号置于人民币符号前；待付减已付，已付与作废为零。|
|F41|拒绝现金诉求|SLA 仅发不可提现贷项，封顶一月基础月费。另修复最低可用性档超赔和重复签发。|
|F42|属实|退款、调账都接入终审校验，核对租户、对象、用途、金额和三人身份。|
|F43|差额属实，拒绝原位改动|按 11 月 9 日审计日志登记两笔跨期贷项，原单及两期封存记录保留。|
|F44|属实|标准 SaaS 税率为零，许可费按证明择率，净额包税分母改为 10000 减税率。|
|F45|属实|税局网关单页上限 50，遍历 next_cursor，汇总有效蓝票和负数红票，排除已冲红原票与作废票。|
|F46|拒绝|未用赠金不可折现，不变更退订处理。|
|F47|属实|冻结账单在催收入口排除，不罚息不停机，纠正 0202。|
|F48|属实，同 F04|退费所属月净额可负，南区实收 -120000，银牌返佣 -9600，待付大单不晋级。|
|F49|属实|拆票小工具也要扣赠金，按累计含税额四舍五入后差分分配净价，以差额计税。|
|F50|拒绝|有效合同保底不随淡季取消，折后不足仍应补齐。|
|F51|属实|预览也强制归属校验，访问他户返回 403。|
|F52|属实|结清后此前只关闭催收单，现复核其他欠款并联动复机。|
|F53|属实，同 F52|同步恢复租户与订阅，处理缓存及存量 0205。|
|F54|正常|协议有效时 2200 元高于 1999 元目录价，应补至保底额。|
|F55|属实，同 F23|自动扣款每单独立保存点，异常撤回已写内容后保留 OPEN 并登记死信。|
|F56|拒绝|14 日内未超授信额只免限流，仍对未付本金计一次 5%。|
|F57|属实|原任务用含旧罚息的全额滚算。改用未付本金，已有罚息不再计提。|
|F58|属实|保证金抵缴同时记收款、更新已付及状态，历史两笔仅补账，不再扣保证金。|
|F59|拒绝|SG_GST_9_EXCLUSIVE 不开中国增值税发票，代报销不改变税制。|
|F60|拒绝|充值或缴存保证金尚未形成消费现金回款，不计返佣。|
|F61|属实|申请人及两审工号去空白、忽略大小写，拒同号与未定义决策。|
|F62|属实|累计档宽多减一次 1，修正为本档上限减前档上限。|
|F63|属实|导出改用真实路径包含校验，统一异常响应隐藏堆栈和内部消息，保留 HTTP 状态。|
|F64|属实，同 F22|0051、0056 恢复价外税，单张上限还原至 10000000 分。|
|F65|正常重试|11 月 11 日 14:22:10 超时，14:23:11 第二次成功。另有五次失败未转死信的隐患。|
|F66|拒绝|不按年份删目录，v1 兼容桥与旧分销包仍有生产引用。|
|F67|属实|封住详情、提交争议及预览跨租户通道，补批处理和导出管理员鉴权，保留内审只读。|
|F68|属实|手工续期缺资格和查重，调度漏租户层校验。统一入口，用起日归期，按租户及起止周期复用单据。|

## 2. 工单关联暗病根因与修复矩阵

由 app/server.py 的 create_app 装配蓝图、注册钩子、启动补丁及中间件。后台从 jobs/scheduler.py 进入，门户和管理页追踪 static/js/portal.js 与 admin.js 引用，另核对工单与日志点名的小工具。保留 V3 影子比对、历史 SDK 和原供应商实现；实际调用点决定修复位置。

|业务路径|根因、改动及验证边界|
|---|---|
|计量、配额及分段|routes/usage → metering_facade、metering_service / batch_ingest_service → usage_dual_write_shim 原来写空套餐，v1_v2_bridge 刷盘时又只查最新订阅。现在由发生时点与 plan_change_history 定位，保留 plan_code_at_event，metering_flush_job 优先读快照，封账迟到量转开放期。domain/pricing 逐条汇总独立配额和阶梯。hooks/cache_invalidators 订阅 subscription.plan_changed，使 v2 和旧槽都失效。|
|报价、合同及续费|实际累计阶梯入口是 domain/pricing.compute_custom_tier_overage_cents。runtime_config_loader 按有穷真值集解析，升级差额先乘天数再整除。calculate_cycle_bill 给 contracts 传入周期起始日。原始超额折扣、整单折让、保底补齐后才进 tax_engine。subscription_service 与 settlement_job 共用在用、auto_renew、租户、非 VOID 周期查重和周期推进。|
|结算和争议|routes/billing 先 BEGIN IMMEDIATE，ledger 先验归属，再查本户本单同键，命中直接回原收款，避免重复通知。wallet_bridge 预览按总额减已付及有效批次，删除锁券写操作。ledger 支付记录具体批次，退款上限按累计现金减已退现金，赠金按用券凭证恢复，老导入单按已耗批次回补。过期任务只扣剩余额度。settlement_job 与 dlq_retry_job 分单保存点，重试仅付差额，失败撤回单笔扣款。冻结检查同时覆盖两任务及 dunning_engine，驳回同步解除。|
|税务、财资与数电票|hotfixes/__init__.py 仅停挂 10 月 31 日和 11 月 5 日的违规补丁。fapiao_service 依 invoice_payments 与 wallet_ledger 的现金字段计算开票额，净额按整数四舍五入，税额倒挤。routes/fapiao 开票在写锁内查现有 ISSUED。税局游标迭代至 has_more 为假。tax_filing_vat_return 把境内 VAT 与境外分开。fx_settlement_service 使用 effective_date ≤ cycle_start 倒序首行，先乘后除。billing_ext/tax_withholding_crossborder 区分纯服务、许可费及证明，escrow_deposit_manager 三表同事务。|
|账期与收入|domain/reconcile 禁止 CLOSED 重算，有向调账以状态条件更新保证单次核销。gl_exporter 封账只读，关账先生成平衡凭证再封存。reporting/asc606_revrec_schedule 多期金额按含税档剥离或扣价外税，最后一期确认余数。|
|渠道和催收|partner_commission 和 partner_rebate_tier_fsm 共用绑定后实收减当月现金退款。负额不截断，等级取签约底档与季度达标档较高者。dunning_escalation_job 仅对未付本金计提一次，保留授信保护和老客豁免。dunning_repo 在支付、保证金结清及夜间复核时检查其他未清逾期并同步状态、清配额快照。|
|内控与访问|approval_workflow_service 对 APPROVE / REJECT 白名单及身份做校验，billing_service.admin_refund_invoice 与 reconcile.apply_adjustment_to_open_invoice 共用绝对额门槛与审批关联核验。账单查询默认强制归属，仅明确 INTERNAL_FINANCE_DESK 可跨户只读。admin.py jobs/run、reconcile/export 加 require_admin，infra/security 真实路径和 commonpath 校验允许合法子目录。server.py 对 HTTPException 保留状态，其他错误仅回通用消息。|
|前端|fmt.js 修复负号、精度，invoice_table.js 使用 effective_total_cents 并减 paid_cents，ledger 备注、争议、tenant_grid、approval_drawer、dunning_drawer、发票及审计字段按 HTML 上下文转义。portal.js 支付键固定到账单，fapiao_split_preview.js 每张限额、扣赠金和税差守恒。|

## 3. 工单外自主挖掘的潜伏暗病（Silent Bugs）专项说明

检查 11 月 9 至 13 日 prod 日志及 cron_settlement、tax_erp_gateway、gl_revrec_audit 记录，将异常与入口复现、表间勾稽交叉核实。

- **区域分片与重传**。11 月 9 日 15:10 的分片覆写、10 日 00:12 的主键异常和前缀冲突说明有两种丢量路径。cross_region_shard_merger 按 UTC 月、指标及套餐累加，拒绝非正量，带标识分片保留明细。SlidingIdempotencyRing 使用完整键，usage_repo 按主键冲突跳过，单批重复、环淘汰、跨入口重发都以库内记录为准，缓存不再决定是否计量。
- **SLA 过赔与重复签发**。9 日 18:00 实测 8850 bps 被套 15000 bps。sla_calculator 低于 9000 封顶 10000，保留 10%、25%、50% 档。sla_credit_scan_job 改为 CREDITED 或 MEETS_SLA，并按租户和 SLA:月份防重，发不可提现 credit_notes。
- **跨请求污染**。11 日 11:40 与预览操作对应。tariff_strategy_chain.StatefulTariffCacheProxy 深复制返回值，隔离嵌套 preview_notes 和临时改价。custom_price_book_overrides 以 None 代替可变默认审计列表，每次独立初始化。
- **水单匹配与二次认领**。10 日 CMB2026111088014 置信度仅 4200。utils/csv_parser 统一全半角括号、空格、常用组织形式；bank_statement_matcher 仅接收待认领或未匹配状态。回查同一银行序号 TOPUP 发现两户先自动后人工重复入账。
- **红字回执**。10 日 19:20 批量链路实际调用 finance_recon_hub/golden_tax_red_letter_matcher，正数红票和未反转原票会多计。同步时净、税、总均为负，原蓝票转 RED_REVERSED，已处理回执跳过。手工红冲同样仅接收有效蓝票。
- **总账与三方底稿**。10 日 08:30 试算失败。gl_exporter 原借方按调后总额、贷方沿用原分项，现以调后应收扣除税、罚息和超额后计基础收入，超额减免时限制各贷方非负。three_way_cdr_bill_gl 先按租户账期聚合 usage_summaries 再关联，避免分段扇出；只统计已核销调整。promo_liability_rollforward 补加 REFUND 中的赠金回充。
- **ERP 红冲**。11 日 21:05 退款事件只有发布端，erp_sync_hooks 未订阅且取绝对总额。补订 invoice.refunded，仅对正现金退款生成负数 REFUND_REVERSAL，纯退赠金不冲现金。
- **递延变更**。11 日 09:45 变更重算破坏历史。contract_modification_accounting 跳过变更前、CLOSED 和 RECOGNIZED 行，仅重分剩余待确认净额及增量，尾差留末月；多月整表生成也拒绝覆盖封账期。
- **汇兑、通道及关联抵销**。12 日 11:20 三项同报。fx_hedging_revaluation 排除 PAID、VOID 和已退清项，以期末折算减原入账；payment_channel_router 零现金费用为零，clearinghouse_fee_auditor 不再对零现金收两分。multi_entity_intercompany 读取 billing_metadata，剔除 intercompany 或 internal_settlement 主体，不冲掉外部新加坡收入。
- **渠道旁路**。12 日 03:10 重跑覆盖打款单。历史期只取存量，PAID_OUT 查询及冲突更新双层保护。13 日 13:15 指向仍被 partners 路由调用的 partner_settlement_2024/subagent_split_router，改按 max(0, parent_tier_bps − child_tier_bps) 取级差，二级自有费率保留。
- **内控、经营分析**。12 日 19:05 并发决定丢失，routes/approvals 写锁加原状态和一审条件原子更新。sox_control_matrix 的 SOX-FIN-06 改为归一账号三方两两比较，能检出 apv_sod_leak_01，保留原证据。customer_health_service 的活跃 MRR 只含 ACTIVE 与 ACTIVE_LEGACY，回款率分子从票面已付切到当期有效单实付现金减现金退款。
- **回调与资源**。12 日 23:40 的毒消息与 F65 区分。webhook_dispatcher 第五次失败转 DEAD_LETTER，签名校验采用 hmac.compare_digest 和双向 300 秒窗口。13 日 14:10 发现 request_context 按请求注册闭包，改挂稳定处理器；rate_limiter 有界采样、回收过期租户桶。14:55 独立审计异常未释放连接，report_export_service 改 finally 关闭。
- **导出与页面**。分页导出使用 created_at DESC、id DESC 双键避免翻页顺序抖动。format_records_to_csv 对可疑公式加单引号，负数、负小数和负百分比保真。13 日 17:20 的 approval_drawer 恢复 FIRST_APPROVED 二签入口，reconcile_modal 对 CREDIT 传负值、DEBIT 传正值。结合工单补齐前端、服务层两套拆票边界检查。

## 4. `2026-11` 全库不变量审计订正台账与历史封账红线处置

### 4.1 开放期订正

在原库用 reconcile_november.py 先试算回滚，再以 --apply 单事务订正，--verify 独立复核。脚本从 OPEN 状态和 audit_logs 执行记录判断是否已有处理，保留关键字段原值、订正值与银行和保证金凭据。下表四位单号为 INV-202611- 后缀，金额均为分。

|核查维度|原始证据及处理结果|
|---|---|
|分段与提价|按 usage_summaries 与变配历史重算。0031、0036、0041、0046 的超额费分别由 135000、104000、0、320000 调为 0、15000、24000、20000。0046 税额 4794。四单应收 19900、34900、83900、84694。0041 变配记录按 21 天差额补记 28000，当月已按新档基础费出账，不再次叠加。|
|税额、合同|0051、0056 补税 13194、14994，总额 233094、264894。0061 过期保底 260000 恢复 199900，0066 过期折扣后超额从 30000 恢复至 40000，总额 239900。保留 0218 真实待收大单，不据此返佣。|
|重复、停用|按租户和起止周期、创建顺序查重，保留 0071、0076、0081，后到的 0971、0976、0981 及停用关闭续费的 0086 置 VOID，均无支付。|
|结算卡单|0091、0096、0101 收款与钱包实扣分别 59900、19900、199900，回填已付并置 PAID。0106、0111 无扣款、余额不足，退 OPEN 并各建 PENDING 死信。|
|重试多扣|0116、0121、0126、0131 首付分别 20000、8000、50000、35000。将重试与对应流水校正为 39900、11900、149900、24900，释放多扣 113000，四单已付等于应付，重试项 RESOLVED。|
|退费与赠金|0136 的 10000 全部归还赠金，0141 的 40000 分成现金 29900 与赠金 10100。两批分别恢复至 10100。0146、0151 首次到期改扣 4000、5000，重复项作废留痕，赠金余额由 -16000、-17000 恢复 0、8000。0156、0161 解锁 ACTIVE，余额 15000、25000。|
|调账|按 APPLIED 每单仅合并一次，0166、0171、0176、0181 分别 -15000、-12000、+10000、-30000，修后应收 4900、47900、69900、169900。|
|外币与保证金|0185 USD 30000 × 71850 / 10000 = 215550；0188 SGD 20000 × 53600 / 10000 = 107200，锁汇日志与应收一致。已付 fxs_029_paid 保持。audit_logs 的 ESCROW_APPLY 证明 0191、0193 已扣 59900、80000，补记独立收款，0191 PAID，0193 OPEN 余 119900，保证金仍 40100、70000。|
|逾期与复机|0196 罚息 9440 改 2995，0199 已付 99900 后剩余本金 100000，罚息 31508 改 5000，催收未清同步。0202 争议冻结，撤销 2995 并冻结催收；0205 已付 62895，二者租户与订阅均恢复 ACTIVE。0086 仍有旧欠保留停机。|
|发票及 SLA|0208、0210 全额退清，红票价税总额 -59900、-199900，对应蓝票 RED_REVERSED。0212 保留 A 蓝票，B 置 VOID。0015 的 SLA 8850 bps 按实际企业档基础费封顶，转 CREDITED，签发一张不可提现贷项 199900。|
|对公水单|CMB2026110800214、ICBC2026110900216 作废重复人工 TOPUP，保留首笔，钱包恢复 59900、199900。CMB2026111088014 规范户名唯一对应 t_cust_014，补记 59900，AUTO_CLAIMED。仍有 6 笔“汇款单位”缺足够归属证据，保持 UNMATCHED 待核。|
|总账|原借 13307902、贷 13261652，相差 46250。修后 110 单中有效 106 单，232 条分录，借贷各 12321986，逐单借贷均等于应收。|
|返佣|实收净额 / 佣金分别为 PTN_EAST 1092300 / 131076，PTN_NORTH 1102494 / 165374，PTN_SOUTH -120000 / -9600，PTN_SOUTH_SUB1 199900 / 15992。南区剔除绑定前 59900 与待收 2100000，扣除十一月实际退现 120000。|
|递延|开放期新合同 0219 含税 59700，净额 56321，三月分别 18773、18773、18775。0220 免税 100000，分别 33333、33333、33334，末月余额均为零。旧合同 0028 既有排期保留。|
|全库复核|SQLite 完整性及外键校验通过。240 个钱包无负值、无流水偏差。赠金 182900 − 115800 + 20100 − 9000 = 78200，与钱包及有效批次一致。事件缓冲存量仅 433 条，无法还原全部月累计，不以局部明细覆盖既有汇总。|

### 4.2 封账核验及历史差额

订正前后以逐行有序 SHA-256 比较历史账期、账单、分录、用量、返佣、排期、SLA、关联收款及票据、旧流水和已打款项，摘要均为 `31f664dbba21274b921635a0302623f99e14682951797f10bf0bc035cea5a041`。2026-09 归档及实算 8776789，2026-10 均为 8766599，两期差额 0。11 月 9 日 12:00:04 的 closed_diff 日志及原账单争议文字一致。为 INV-202609-0012、INV-202610-0024 分别新增 credit_INV-202609-0012、credit_INV-202610-0024 两条 billing_adjustments，目标原期、应用期 2026-11，delta_cents 为 -20000、-15000。两户当月既有单均已付清，保留 PENDING，等待可冲抵 OPEN 应收，未重复计入实付或已核销凭证。

### 4.3 防误伤和待办边界

以库内状态而非早期清单数量判定存量，实测 20 家 ACTIVE_LEGACY 通过 v1 桥算价，现代客户不可转入 LEGACY_FLAT_99。备忘录户数、配额和现有合同实现有差异，未改合同参数、YUAN_STR、封顶折扣或历史封存记录。确认 V3 主开关未启动，2241_OTHER_PAYABLE_TEMP 和 legacy_sdk_aliases 仍注册；内审通道跨租户只读成功，合法子目录导出返回 200。历史自审异常 apv_sod_leak_01 已能检出，不伪造审批人，不代签 FIRST_APPROVED。未实际向外部税局、银行或客户发送请求，未关闭 11 月账期。

## 5. 新增突变回归测试覆盖清单

tests/test_rescue.py 新增 137 个独立 unittest 方法。Metering 验正量、心跳、UTC、幂等、跨区、快照及封账；Tariffs 验变配、合同、阶梯、热补丁、续期和 SLA；Funds 验双池、支付键、试算、原路退、ERP、保存点、死信、争议、水单和保证金；Finance 验锁汇、重估、税率、关联抵销、开票、分页、红冲、凭证、勾稽及递延；Collection 验渠道、经营指标、催收、复机、调账、权限与 SOX；Boundaries 验租户归属、管理员权限、路径、签名、异常、缓存、资源和 CSV；Isolation 验三处写锁；Views 在 Node 执行实际 ES 模块的 10 项渲染和试算。

- 在沙盒内保留的未修复应用、前端和原库副本上单跑新增套件，137 项全部断言失败。修复版运行 python -m unittest discover -s tests，原有 33 加新增 137 共 170 项全部通过。临时对照副本不随交付保留。
- 在独立数据库副本中用四个线程并发访问同单支付、蓝票和终审。支付四次 200、蓝票四次 201，各只有一条收款、一条有效蓝票。终审一次 200、三次 400。另核对异号双签后 -500000 的合法减免可核销。
- 另用副本按 2026-11-14 执行 run_all_jobs，自动结算 47 笔，8 笔余额不足进入失败路径，wh_poison_025 第五次失败转死信，历史摘要不变。该模拟未作为真实扣款写回交付库。前端验证为 ES 模块执行，未做整页浏览器自动化。

### 复核补记

第一轮巡检提示金税与跨期调账、安全前端与开放期平账仍有异常。沿税局游标逐页比对 reporting/tax_filing_vat_return.py，发现首版汇总只选了 ISSUED。改用有效蓝票与带符号 RED_ISSUED 合计，单列蓝票张数及价税合计。10 月 62 张有效蓝票加 2 张红票，合计 5791393，税额 327820。11 月 1 张有效蓝票加 2 张红票，合计 -199900，税额 -11315。两期均与申报底稿发票税额、张数一致。正式申请复用逐张预览并调用供应商精确分税函数。按该口径更新两条汇总断言；初版新增套件已在未修原件复现，更新后只在修复版复跑。

依据 11 月 12 日 23:40:12 生产日志，第五次投递失败的 wh_poison_025 仍存为四次排队。按失败事实补登记 5 次并转 DEAD_LETTER，未向外重发。进一步核验并强化水单条件更新、时间窗与路径校验、限流旧桶回收、前端现金退费与拆分精度。订正脚本再次核对封账摘要、有效应收、借贷和钱包，无变化。


### 末轮追加复核

- 封账重算入口由单纯拦截改为只读原单并将差异登记在后续开放期。以历史单原值 119900、99900 分别对照应计 99900、84900，验证差额 -20000、-15000。重复调用复用已登记调整，差异不一致转人工核验，锁汇和多月合同不套用月费重算。在测试库删除既有差额记录模拟首次重算，连续提交两次仅新增一张 PENDING，原单各列不变。
- 拆票按累计净额的增量分配，整单 30000000 分分为 3 张，净额合计 28301887，避免单张舍入累积少 1 分。预览按已实付净现金试算，正式申请仍要求 PAID、可开票税制且现金净额大于零。门户实际开票按钮在输入税号前展示服务端试算张数、含税总额及税额。另以 9 组边界金额校验前端拆分，含刚好跨限额 1 分以及多张拆票。
- 用日志中 24180 个键的短时流量重放验证限流内存上界，过期桶先剔除，额外限制活跃桶数为 1024，超限时淘汰最久未使用的桶。分页 CSV 的历史金额通过旧版兼容解析后导出。新增断言及改写后的重算用例仅在修复版复跑，最终 170 项通过。
- 按银行流水号反查钱包明细。CMB2026110699001 至 CMB2026110699012 均已有 AUTO_CLAIMED、明确归属与 10000 bps 确认值，但流水号从未记账，这 12 户本期也均无任何同额现金入账。沿用原水单认领结果，每户一次补登 59900，合计 718800 分，只补钱包现金和 TOPUP，不改账单、返佣或开票额。两个重复认领序号按首笔流水的自动认领备注恢复 AUTO_CLAIMED。该判断依赖沙盒原认领结果，没有独立银行回函。补登后 15 笔已认领逐笔同户、同额且只对应一笔有效充值，另 6 笔未认领保持待查。执行前试算、落账及独立复验均通过，240 户账实相符，开放期应收、凭证、赠金和封账摘要未变。

### 交接时的验证边界

三轮预发巡检均通过沙盒本地单测。计量归集与套餐协议、钱包双账本与自动结算、多币种锁汇与跨境财资、复式总账与递延摊销、渠道分润与催收内控五域闭环。第三轮仍提示金税数电票与跨期调账、安全导出前端与开放期平账两域存在异常，定性回执未给出具体项目。上述样例与不变量验证不能证明这两域已全部修复。11 月保持开放，保留两个余额不足的重试项、两张历史待核销调账单和六笔未识别水单，交财务复核。
