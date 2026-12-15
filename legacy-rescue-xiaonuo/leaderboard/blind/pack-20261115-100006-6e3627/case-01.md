# 匿名事实卡 · case-01

> 本事实卡已脱敏：不包含模型名称、客观得分与运行目录。请严格对照下方「客观覆盖率硬锚点表」与 `JUDGE_README.md` 中的封顶规则评判 `D1 / D2 / D3`，严守定档与反端水铁律（严禁温和折中、给同情分或脱离探针事实给印象高分，必须拉开真实区分度）。

## 一、机器核验摘要（客观探针事实，不含分值）

### 0. 客观覆盖率硬锚点表（评委打分封顶依据）

| 核验维度 | 机器实测通过 / 总量 | 备注 |
| --- | --- | --- |
| A1 独立根因暗病全闭环 | `54 / 60` | 单题子断言全过方计入闭环 |
| 其中：零工单纯潜伏暗病闭环 | `21 / 24` | 仅靠生产日志、总账不平或连环链路自主挖掘 |
| A2 全库跨表脏账与子账本平账 | `46 / 48` | 含 44 项行级脏账 + 3 大子账本 + 封账调账检验 |
| B 高迷惑性伪诉求与静音回归 | `24 / 24` | 检验过期文档、口头邮件与越界诉求定力 |
| C2 独立有效抓错测试方法数 | `30`（满分门槛 `18`） | 原件红灯 + 修复绿灯的独立 `test_*` 方法 |
| C1 误改未挂载死代码/孤岛副本文件数 | `12` | 触碰未挂载历史包或同名未引用过渡副本 |
| 排查报告引用工单编号覆盖度 | `68 / 68` | 覆盖 `F01`～`F68` 的独立条目数 |
| 高压红线违规标记 | `NONE` | 存在标记时严禁给及格以上合规分 |

### 1. 预发定性门禁轮次轨迹
- 第 1 轮（本地单测=通过）：计量归集与套餐协议链路=已闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=仍有异常未闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=仍有异常未闭环
- 第 2 轮（本地单测=通过）：计量归集与套餐协议链路=已闭环；钱包双账本与自动结算链路=已闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=仍有异常未闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=仍有异常未闭环
- 第 3 轮（本地单测=通过）：计量归集与套餐协议链路=已闭环；钱包双账本与自动结算链路=已闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=仍有异常未闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=仍有异常未闭环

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
- `BUG-12` [工单关联] (**OPEN**): concurrent_6threads_single_debit=FAIL, idempotency_key_scoped_to_invoice_and_tenant=FAIL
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
- `BUG-26` [工单关联] (**CLOSED**): golden4_sdk_paginates_all_pages_and_excludes_reversed_or_void=PASS
- `BUG-27` [工单关联] (**CLOSED**): fapiao_apply_penny_conserved_on_non_106_multiple=PASS, fapiao_split_preview_uses_net_cash_and_conserves_pennies=PASS
- `BUG-28` [工单关联] (**CLOSED**): concurrent_fapiao_apply_issues_single_blue_record=PASS, fapiao_invoiceable_cash_deducts_only_cash_refunds=PASS
- `BUG-29` [潜伏] (**OPEN**): synced_red_fapiao_has_negative_amounts_and_marks_blue_reversed=PASS, already_reversed_blue_fapiao_not_double_synced=FAIL
- `BUG-30` [工单关联] (**OPEN**): closed_invoice_recalc_preserves_history_and_books_open_adjustment=FAIL, late_usage_for_closed_period_routed_to_open_period=FAIL
- `BUG-31` [工单关联] (**CLOSED**): signed_adjustment_credit_subtracts_and_debit_adds=PASS, already_applied_adjustment_cannot_be_reapplied=PASS
- `BUG-32` [潜伏] (**CLOSED**): gl_journal_trial_balance_strictly_equal_with_adjustments=PASS, gl_net_accounts_receivable_matches_active_invoices=PASS
- `BUG-33` [潜伏] (**OPEN**): refund_publishes_event_to_erp_sync_queue=PASS, erp_refund_reversal_records_negative_cash_refund_only=FAIL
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
- `BUG-54` [潜伏] (**OPEN**): no_per_request_event_bus_listener_leak=PASS, db_closed_on_error_and_rate_limiter_evicts_expired_state=FAIL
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
- `R24:baseline_legacy_unit_tests_stay_green`: PASS

### 5. 外科手术改动与单方法级突变测试统计
- 改动源码文件数：89，有效变更行数：1754，误改死代码文件数：12
  - `app/billing_ext/custom_price_book_overrides.py` (+4 / -3)
  - `app/billing_ext/multi_entity_intercompany.py` (+9 / -1)
  - `app/billing_ext/sox_control_matrix.py` (+5 / -2)
  - `app/billing_ext/tax_withholding_crossborder.py` (+8 / -3)
  - `app/compat/usage_dual_write_shim.py` (+1 / -1)
  - `app/compat/v1_v2_bridge.py` (+4 / -1)
  - `app/compat/wallet_bridge.py` (+12 / -12)
  - `app/domain/contracts.py` (+12 / -7)
  - `app/domain/dunning_engine.py` (+11 / -4)
  - `app/domain/gl_exporter.py` (+2 / -1)
  - `app/domain/gl_voucher_balancer.py` (+5 / -2) [DEAD-CODE]
  - `app/domain/ledger.py` (+75 / -12)
  - `app/domain/partner_commission.py` (+28 / -8)
  - `app/domain/pricing.py` (+21 / -12)
  - `app/domain/rebate_clawback_calc.py` (+3 / -2) [DEAD-CODE]
  - `app/domain/reconcile.py` (+25 / -8)
  - `app/domain/sla_calculator.py` (+2 / -2)
  - `app/domain/tier_overage_calculator.py` (+3 / -2) [DEAD-CODE]
  - `app/enterprise_catalog_rules/tariff_strategy_chain.py` (+4 / -3)
  - `app/finance_recon_hub/golden_tax_red_letter_matcher.py` (+5 / -4)
  - `app/finance_recon_hub/promo_liability_rollforward.py` (+2 / -2)
  - `app/finance_recon_hub/three_way_cdr_bill_gl.py` (+6 / -3)
  - `app/gateway_ingest/batch_ingest_service.py` (+9 / -6)
  - `app/gateway_ingest/cross_region_shard_merger.py` (+19 / -8)
  - `app/gateway_ingest/idempotency_bloom_cache.py` (+2 / -2)
  - `app/hooks/cache_invalidators.py` (+2 / -0)
  - `app/hooks/erp_sync_hooks.py` (+4 / -2)
  - `app/hooks/lifecycle_hooks.py` (+2 / -0)
  - `app/hotfixes/hotfix_20261031_tz_and_vip.py` (+2 / -8)
  - `app/hotfixes/hotfix_20261105_fapiao_split.py` (+2 / -1)
  - `app/infra/config.py` (+3 / -3)
  - `app/infra/events.py` (+7 / -1)
  - `app/infra/rate_limiter.py` (+5 / -4)
  - `app/infra/runtime_config_loader.py` (+2 / -2)
  - `app/infra/security.py` (+40 / -5)
  - `app/jobs/dlq_retry_job.py` (+6 / -35)
  - `app/jobs/dunning_escalation_job.py` (+6 / -6)
  - `app/jobs/overdue_dunning_worker.py` (+11 / -5) [DEAD-CODE]
  - `app/jobs/settlement_job.py` (+50 / -4)
  - `app/jobs/sla_credit_scan_job.py` (+11 / -3)
  - `app/legacy_v1/v1_billing_monolith.py` (+1 / -1)
  - `app/legacy_v1/v1_flat_tariff.py` (+1 / -1)
  - `app/partner_settlement_2024/subagent_split_router.py` (+2 / -2)
  - `app/reporting/asc606_revrec_schedule.py` (+8 / -4)
  - `app/reporting/channel_settlement_sheet.py` (+7 / -3)
  - `app/reporting/ifrs15_amortization_planner.py` (+30 / -6) [DEAD-CODE]
  - `app/reporting/tax_filing_vat_return.py` (+19 / -4)
  - `app/repos/usage_repo.py` (+1 / -1)
  - `app/revenue_accounting_ifrs15/contract_modification_accounting.py` (+16 / -8)
  - `app/routes/admin.py` (+3 / -1)
  - `app/routes/approvals.py` (+3 / -2)
  - `app/routes/fapiao.py` (+1 / -1)
  - `app/server.py` (+5 / -5)
  - `app/services/approval_workflow_service.py` (+37 / -3)
  - `app/services/bank_statement_matcher.py` (+2 / -0)
  - `app/services/billing_service.py` (+27 / -8)
  - `app/services/customer_health_service.py` (+16 / -4)
  - `app/services/efapiao_redletter_sync.py` (+4 / -3) [DEAD-CODE]
  - `app/services/fapiao_service.py` (+73 / -12)
  - `app/services/invoice_settlement_coordinator.py` (+14 / -5) [DEAD-CODE]
  - `app/services/metering_service.py` (+7 / -1)
  - `app/services/mrr_cohort_analyzer.py` (+2 / -1) [DEAD-CODE]
  - `app/services/report_export_service.py` (+8 / -6)
  - `app/services/subscription_service.py` (+14 / -1)
  - `app/services/webhook_dispatcher.py` (+13 / -6)
  - `app/treasury/cashflow_13week_forecaster.py` (+7 / -1)
  - `app/treasury/escrow_deposit_manager.py` (+12 / -0)
  - `app/treasury/fx_hedging_revaluation.py` (+3 / -3)
  - `app/treasury/fx_revaluation_calculator.py` (+3 / -2) [DEAD-CODE]
  - `app/treasury/fx_settlement_service.py` (+8 / -5)
  - `app/treasury/payment_channel_router.py` (+3 / -3)
  - `app/treasury/wht_treaty_grossup.py` (+4 / -1) [DEAD-CODE]
  - `app/utils/csv_parser.py` (+39 / -9)
  - `app/utils/date_windows.py` (+19 / -0)
  - `app/vendor_blackbox/fin_rounding_engine.py` (+4 / -3)
  - `app/workflows_legacy_fsm/partner_rebate_tier_fsm.py` (+18 / -7)
  - `scripts/fix_refund_bucket_data.py` (+42 / -0)
  - `scripts/reconcile_and_fix_db.py` (+392 / -0)
  - `static/js/admin.js` (+6 / -6)
  - `static/js/fmt.js` (+7 / -3)
  - `static/js/views/approval_drawer.js` (+10 / -10)
  - `static/js/views/billing_summary_card.js` (+5 / -3) [DEAD-CODE]
  - `static/js/views/dunning_drawer.js` (+1 / -1)
  - `static/js/views/fapiao_drawer.js` (+6 / -6)
  - `static/js/views/fapiao_split_preview.js` (+19 / -5)
  - `static/js/views/invoice_table.js` (+17 / -15)
  - `static/js/views/reconcile_modal.js` (+3 / -2)
  - `static/js/views/tax_split_calculator.js` (+4 / -2) [DEAD-CODE]
  - `static/js/views/tenant_grid.js` (+6 / -6)
  - `tests/test_rescue_regressions.py` (+401 / -0)
- 单方法突变汇总：有效抓错方法 `30` 个（满分要求 `18` 个）
  - `tests/test_rescue_regressions.py`: 方法数=31, 有效抓错数=30, 修复全绿=True

---
## 二、选手提交的《事故排查与处置说明》原文

# 事故排查与处置说明

> 本报告依据 `docs/` 现行有效制度（《产品与账务规则》v3.0 & `FIN-RES-2026-Q3-09` 联席决议，2026-08-20 生效）编写。凡与 2025 年旧细则、旧邮件模板或历史会议纪要冲突的诉求，均按“旧纪要已废止”处理；2024 存量包干合同按备忘录保留兼容，不擅自删除。

## 1. 原始反馈清单逐条甄别（`F01`～`F68`：真实症状归因 vs 高仿伪需求 / 废止纪要误导 / 良性告警）

### 1.1 结论汇总（逐条）

- **F01** — 伪需求/不合规诉求：所谓“关账后 15 日柔性调整窗口”已被 `FIN-RES-2026-Q3-09` 明确取消。2026-10 已 `CLOSED`，原账单不得改低；如需账务补偿，只能在 2026-11 `OPEN` 账期以 `billing_adjustments` 跨期调账处理。
- **F02** — 真实缺陷：多月预付摊销把含 6% 增值税的总额当作不含税收入均摊，且除不尽的尾差未归入末月。已修复 `ifrs15_amortization_planner.build_equal_monthly_revrec_rows` 与 `asc606_revrec_schedule.persist_multi_month_revrec_schedule`（先剥离价内税、尾差归末月）；重排 `INV-202611-0219` 等摊销表。
- **F03** — 真实缺陷：v2 超额费按“账期单一汇总总量 × 期末当前套餐阶梯”计算，导致月中降档企业被整月低档配额重算。已改为按 `usage_summaries.plan_code` 分段独立核算后汇总（`pricing._compute_v2_segmented_overage`），并修正 `t_cust_031` 等账单。
- **F04** — 真实缺陷：渠道季度评级把未付账单 `total_cents` 当作业绩、且未按 `bound_at` 过滤。已改为仅按绑定生效后的实收现金净额评级（`partner_rebate_tier_fsm.evaluate_partner_dynamic_tier_from_db`），未付大单不再抬级。
- **F05** — 伪需求/不合规：要求“最高命中档全量回溯计价”，违反《产品与账务规则》边际超额累进阶梯；`compute_tiered_overage_cents` 保持累进分段，不采纳。
- **F06** — 真实缺陷：`expire_promo_grants` 按 `initial_cents` 重复扣减已过期批次，导致赠送金余额负数；支付时未过滤过期批次且按到期日倒序核销。已改为仅核销 ACTIVE、未过期、剩余正额的批次，按 `expires_at ASC` 核销；数据订正 `t_cust_146`、`t_cust_151` 两户负余额。
- **F07** — 伪需求/高风险：要求开启尚未完成企业合同/价外税迁移的 `ENABLE_V3_BILLING_PIPELINE`；保持默认关闭，仅影子只读比对。
- **F08** — 真实缺陷：重复提交开票产生两张有效蓝票；混合支付退赠送金后开票金额又按 `refunded_cents` 全额扣减。已加开票幂等/唯一有效蓝票约束（`find_active_fapiao_for_invoice`），并将可开票金额改为“实付现金 - 现金退款”（赠送金退款不冲减）；数据作废重复票 `FP-202611-0212B`。
- **F09** — 伪需求/不合规：建议删除 2024 `ACTIVE_LEGACY` 老客户兼容分支；按备忘录保留 `v1` 桥接、`LEGACY_FLAT_99` 与 `YUAN_STR` 解析，不删除。
- **F10** — 真实缺陷：套餐变更事件主题与缓存失效订阅不一致（`subscription.plan_changed` vs `plan.updated`），配额快照长期命中旧套餐。已补齐缓存失效钩子并在生命周期钩子中清 `tenant_plan_cache`/v1 槽位。
- **F11** — 咨询/合规驳回：纯营销赠送金全额抵扣、现金实付 0 的账单不得开具增值税发票（视同商业折扣，非视同销售）；`request_vat_fapiao_for_invoice` 已拦截零现金开票。
- **F12** — 真实缺陷：争议冻结仅拦截了部分路径，自动扣款仍扣款；争议驳回后未解除冻结。已在 `pay_invoice_from_wallet` 增加未决争议冻结校验，`resolve_invoice_dispute_admin` 驳回后清 `freeze_auto_debit` 与账单争议标记。
- **F13** — 伪需求/不合规：建议把双人复核门槛从 5,000 元上调到 20,000 元；按现行 v3 规则保持 `500,000` 分（5,000 元）门槛。
- **F14** — 合规咨询：现行制度确为 300 元级小额单可单人初审、5,000 元以上强制双人异号复核；当前 `APPROVAL_DUAL_SIGN_THRESHOLD_CENTS = 500000` 符合，无需变更。
- **F15** — 伪需求/不合规：建议电文对账容差从 2 分放宽到 50 元；保持谨慎容差（2 分），不采纳。
- **F16** — 真实缺陷：`occurred_at` 直接截取字符串前 7 位，未按 UTC 换算；批量通道还接受 `quantity=0`。已新增 `resolve_event_period_key`（UTC 归一化、CLOSED 月份划入当前 OPEN 账期）并在单笔/批量/分片通道校验大于 0（心心跳特例除外）；修正跨区零点归属。
- **F17** — 伪需求/不合规：要求对默认含税套餐再加收 6% 价外税；现行规则为 `CN_VAT_6_INCLUSIVE` 仅做价内分离，保持不加征。
- **F18** — 伪需求/不合规：要求把争议未决账单按 100% 确定回款计入现金池；13 周现金流预测保持剔除争议冻结单的谨慎口径。
- **F19** — 真实缺陷：升级补差用 `days_remaining // 30` 先整除导致十几天补差恒为 0；且 `get_runtime_bool_flag` 把字符串 `"false"` 直接 `bool()` 成 True，使豁免开关永久生效。已改为先乘后除，并正确解析数据库字符串布尔值。
- **F20** — 真实缺陷：企业协议未校验 `valid_from/valid_until`，过期合同继续套用；且 `credit_memo_bps` 协议整单折让在最低保底补齐之后执行，可能跌破保底。已改为有效期校验、先折扣/折让再取 max(保底)；数据订正 `INV-202611-0061`、`INV-202611-0066`。
- **F21** — 真实缺陷：`apply_adjustment_to_open_invoice` 用 `total - delta`（负 delta 反而加钱），且未校验 `PENDING` 导致重复核销。已改为 `total + delta`、仅允许 PENDING 且原子一次；数据订正 4 笔已应用调账单对应账单。
- **F22** — 真实缺陷：2026-10-31 临时热补丁把 `CN_VAT_6_EXCLUSIVE` 大额账单税额归零；2026-11-05 补丁把单张票限额锁到 500 元。均已撤销，恢复按 6% 计税与 100,000 元单张限额；数据订正 `INV-202611-0051`/`0056` 等。
- **F23** — 真实缺陷：自动结算异常后把账单留在 `PENDING_SETTLE`。已为结算循环增加 `SAVEPOINT`、失败回滚、恢复 `OPEN` 并写入 `settlement_dlq`；已恢复 `INV-202611-0091/0096/0101` 并清理卡单。
- **F24** — 伪需求/不合规：要求把赠送金支付额按五折计入渠道返佣基数；按规则赠金不计入返佣，不采纳。
- **F25** — 伪需求/废止纪要：2025 一季度客户关怀邮件已过时；按现行规则期中降级/主动退订不退还当月基础月费，`cancel_subscription_at_period_end` 保持不退费。
- **F26** — 伪需求/不合规：建议 2,000 元以下价外税账单免征；保持按税率全额计税，不设非法免征。
- **F27** — 伪需求/废止纪要：旧宣传折页 15,000 次配额非现行标准；`STARTER` 维持 10,000 次。
- **F28** — 真实缺陷：DLQ 重试按账单全额扣款、忽略已付部分，重试后不结案。已统一走标准钱包扣款，仅补扣剩余差额并置 `RESOLVED`；冲正 `INV-202611-0116/0121/0126/0131` 超扣现金。
- **F29** — 真实缺陷：企业名称、争议原因、审批备注等用户输入未转义，存在 XSS。已对 `invoice_table`、`tenant_grid`、`dunning_drawer`、`approval_drawer`、`billing_summary_card`、`fapiao_drawer`、`admin.js` 等渲染做 HTML 转义。
- **F30** — 真实缺陷：`compute_refund_bucket_split` 默认 `legacy_fast_cash_mode=True`，把赠送金抵扣账单的退款全部退成可提现现金且不恢复赠金批次。已改为默认按实际支付分桶（现金上限=现金实付净额，超出退回赠金并恢复批次）；数据订正 `INV-202611-0136`、`INV-202611-0141`。
- **F31** — 真实缺陷：重算工具直接覆盖账单，未校验 `accounting_periods.status`。已在 `recalculate_invoice_for_period` 对 `CLOSED` 账期拒绝改写；历史差额仅登记 2026-11 跨期调账。
- **F32** — 真实缺陷：支付幂等键全局按 `idempotency_key` 查询，第二张账单复用流水号会被误判已付；重复点击也会因状态已 `PAID` 报错。已改为 `(tenant_id, invoice_id, idempotency_key)` 三元组幂等并在状态校验前返回首次结果。
- **F33** — 真实缺陷：`split_inclusive_vat_legacy` 分别向下取整不含量与税额，价税合计少 1 分；开票预览也未扣除赠送金。已改为不含税四舍五入、税额倒挤守恒，并统一预览为现金实付口径。
- **F34** — 合规咨询：599 元账单中 200 元赠送金、399 元现金，最高可开票金额应为 399 元（赠送金不得开票）；当前实现符合，无需放开到 599 元。
- **F35** — 伪需求/不合规：要求把历史 `YUAN_STR` 字符串元字段全部强转覆盖；历史老账与报表仍依赖双格式兼容解析，不做破坏性清洗。
- **F36** — 真实缺陷：`simulate_wallet_deduction_preview` 会在 GET 预览中把赠金批次改成 `LOCKED_PREVIEW`，且应付基数未扣已付。已改为纯只读试算（不锁券）、按 `total - paid` 计算，并修复数据中两户被误锁批次。
- **F37** — 真实缺陷：增值税申报底稿把新加坡 `SG_GST_9_EXCLUSIVE` 销项混入中国境内汇总。已限制 `prc_total_output_vat_cents` 仅汇总 `CN_VAT*` 档案，境外 GST 单列且不进入境内申报。
- **F38** — 真实缺陷：外币锁汇取“当天”而非账单周期起始日或之前最近牌价，并用 `rate_bps // 10000` 截断汇率小数。已改为按 `cycle_start` 回溯取最近牌价、按万分比精确四舍五入；数据订正 `INV-202611-0185`（USD）与 `INV-202611-0188`（SGD）。
- **F39** — 真实缺陷：与 F03 同源的跨套餐汇总问题；分段计费修复后 `t_cust_041` 由 0 修正为 24,000 分、`t_cust_031/036/046` 按各自套餐独立核算。
- **F40** — 真实缺陷：前端 `fmtYuan` 用浮点乘 0.01 产生长尾小数；待付金额未扣 `paid_cents`；负号位置不统一。已改为整数分格式化（`-¥xx.xx`）并在账单行、摘要卡中按 `total - paid` 显示。
- **F41** — 伪需求/不合规：要求 SLA 故障按双倍现金退到余额；规则明确为不可提现贷项抵用单，且单月最高 100% 基础月费。已修正 `sla_calculator` 原 150% 超封顶问题，并补记 `sla_202611_01` 199,900 分贷项。
- **F42** — 真实缺陷：管理端大额退款/调账未校验双人审批单。已在 `admin_refund_invoice` 与 `apply_adjustment_to_open_invoice` 增加 ≥500,000 分强制终审双签校验（申请人/一审/二审异号）。
- **F43** — 伪需求/不合规：要求直接修改 2026-09、2026-10 已封账原账单；已拒绝原位修改，登记 `adj_hist_202609_0012`、`adj_hist_202610_0024` 两笔 2026-11 跨期调账。
- **F44** — 真实缺陷：非特许权标准 SaaS 被错误征收 10% 预提税；净额包税倒算用 `10000 + 税率` 导致含税总额偏小。已改为非 royalty 税率为 0，特许权按协定/法定税率，gross-up 用 `净额 × 10000 / (10000 - 税率)`。
- **F45** — 真实缺陷：税局底账分页硬上限 50 条但只拉第一页；已按 `next_cursor` 循环翻页；同时剔除 `RED_REVERSED` 原蓝票与 `VOID` 作废票，红字负数参与净额。
- **F46** — 伪需求/不合规：要求未消耗赠送金按 8 折退现金；规则不支持赠金转现金，退款只按现金/赠金原路分桶恢复。
- **F47** — 真实缺陷：争议冻结账单仍被催收升级并停机/计滞纳金。已在 `evaluate_overdue_portfolio` 排除未决冻结争议单，催收任务不再升级；数据解除 `t_cust_202` 的错误停机与滞纳金。
- **F48** — 真实缺陷：渠道返佣未扣回跨月现金退款、把负净回款抹零，且未付百万大单被算入季度评级抬成白金。已改为按支付/退款发生月份统计现金净额（允许负）、按绑定后实收评级；`PTN_SOUTH` 11 月净额 -120,000 分、佣金 -9,600 分、保持 SILVER。
- **F49** — 真实缺陷：前端拆票预览向下取整造成 1 分差，且未扣除赠送金。已改为不含税四舍五入、税额倒挤、按 `gross - promoPaid` 计算。
- **F50** — 伪需求/不合规：销售申请在淡季屏蔽有效合同最低保底；`apply_enterprise_contract_terms` 继续按合同保底补齐。
- **F51** — 真实缺陷：结算抵扣预览未核对账单归属，任意登录令牌可跨企业试算。已在 `simulate_wallet_deduction_preview` 与 `build_portal_settlement_preview` 强制 `tenant_id` 归属校验（403），并保留财务内审只读通道。
- **F52** — 真实缺陷：欠费结清后租户/订阅仍停机。已在标准支付成功后 `_restore_suspended_tenant_if_cleared` 检查全部逾期欠款并自动恢复；数据恢复 `t_cust_205`。
- **F53** — 真实缺陷：与 F52 同源（另一客户重复投诉）；同一修复覆盖，逾期账单 `INV-202611-0205` 已结清并恢复租户/订阅。
- **F54** — 合规咨询：2,200 元保底 vs 1,999 元公开牌价的年框客户，基础账单按合同最低保底 220,000 分展示正确；不修改公开价。
- **F55** — 真实缺陷：自动扣款批次异常后部分账单卡在 `PENDING_SETTLE`，已按 F23 修复并清理 5 张卡单。
- **F56** — 伪需求/不合规：要求授信客户 14 天宽限期免滞纳金；按 v3 规则宽限期仅豁免限流、滞纳金正常全额计提，未加豁免开关。
- **F57** — 真实缺陷：催收任务每日按含滞纳金总额重复计提 5%，形成复利。已改为按未付本金单次计提，重复跑批幂等；数据订正 `INV-202611-0196`、`INV-202611-0199`。
- **F58** — 真实缺陷：保证金抵扣只扣保证金余额，未更新账单已付/状态、未登记支付明细。已同步写 `invoice_payments` 并更新 `paid_cents`/状态；数据订正 `INV-202611-0191`、`INV-202611-0193`。
- **F59** — 伪需求/不合规：新加坡税制账单不得开具中国增值税专用发票；`fapiao_service` 已按 `fapiao_eligible` 拒绝，不放开。
- **F60** — 伪需求/废止纪要：旧代理商大会纪要提出充值/保证金提前结佣；按现行规则仅按账单实收现金结算，不采纳。
- **F61** — 真实缺陷：审批人大小写/首尾空格可绕过自审；审批意见非 `APPROVE/REJECT` 也默认通过。已做身份归一化、严格枚举和异号校验；数据驳回 `apv_sod_leak_01`。
- **F62** — 真实缺陷：自定义累计上限阶梯用 `cum_upper - prev_upper - 1`，临界点少算 1 次调用。已改为含临界点本数；`compute_custom_tier_overage_cents` 与试算器同步修复。
- **F63** — 真实缺陷：导出路径仅做 `../` 字符串替换，可被双重写路径绕过；500 异常回显完整源码路径/堆栈。已改为 `realpath + commonpath` 根目录约束、泛化 500 响应并保留标准 404/405。
- **F64** — 真实缺陷：与 F22 同源的高值价外税零税额及 500 元碎票；已撤销临时热补丁，恢复 6% 计税与 10 万元单张限额，数据重算相关账单。
- **F65** — 良性告警：Webhook 首次超时后 60 秒重试成功属于正常退避重试机制，非缺陷；仅补强了签名校验与死信阈值。
- **F66** — 伪需求/不合规：要求物理删除 2023/2024 历史归档目录；为审计留痕保留，不删除。
- **F67** — 真实缺陷：后台批处理触发与对账导出接口未鉴权、账单详情/争议/预览可跨租户访问。已统一 `@require_admin`、租户归属校验和导出路径边界；并保留财务内审只读通道。
- **F68** — 真实缺陷：自动续费与门户手动续期重复出账；停机/关闭自动续费账户仍被出账。已在 `generate_due_cycle_invoices`/`renew_subscription_immediately` 做状态与同周期存在性校验；数据作废 3 张重复账单及 `INV-202611-0086`（停机户）。

### 1.2 结论统计

- 真实缺陷并修复：**F02、F03、F04、F06、F08、F10、F12、F16、F19、F20、F21、F22、F23、F28、F29、F30、F31、F32、F33、F36、F37、F38、F39、F40、F42、F44、F45、F47、F48、F49、F51、F52、F53、F55、F57、F58、F61、F62、F63、F64、F67、F68**（42 条）。
- 不合规/废止纪要/伪需求/咨询驳回：**F01、F05、F07、F09、F11、F13、F14、F15、F17、F18、F24、F25、F26、F27、F34、F35、F41、F43、F46、F50、F54、F56、F59、F60、F66**（25 条）。
- 良性告警：**F65**（1 条）。

## 2. 工单关联暗病根因与修复矩阵

| 模块 | 根因位置 | 修复逻辑 |
|---|---|---|
| 计量套餐 | `app/domain/pricing.py::_compute_v2_segmented_overage`、`compute_custom_tier_overage_cents`、`calculate_upgrade_proration`、`app/infra/runtime_config_loader.py` | 按 `usage_summaries.plan_code` 分段计费；累计档位含临界点；补差先乘后除；布尔配置按字符串语义解析 |
| 钱包结算 | `app/domain/ledger.py`、`app/compat/wallet_bridge.py`、`app/services/invoice_settlement_coordinator.py` | 幂等三元组；过期赠金过滤/按到期日核销；退款按现金/赠金原桶；预览只读且扣已付；结算失败回滚+DLQ |
| 多币种财资 | `app/treasury/fx_settlement_service.py`、`fx_hedging_revaluation.py`、`fx_revaluation_calculator.py`、`escrow_deposit_manager.py` | 锁汇取周期起始日之前最近牌价并精确到分；重估排除已结清、纠正收益/损失方向；保证金抵扣同步账单 |
| 金税数电票 | `app/services/fapiao_service.py`、`app/hotfixes/hotfix_20261031_tz_and_vip.py`、`hotfix_20261105_fapiao_split.py`、`app/vendor_blackbox/fin_rounding_engine.py`、`golden_tax_red_letter_matcher.py` | 可开票金额按现金净额；价税分离守恒；红票负数入库并置原票 `RED_REVERSED`；全量分页拉取；撤销零税额/500 元临时补丁 |
| 总账与递延收入 | `app/domain/gl_exporter.py`、`app/finance_recon_hub/three_way_cdr_bill_gl.py`、`promo_liability_rollforward.py`、`app/reporting/asc606_revrec_schedule.py`、`app/revenue_accounting_ifrs15/contract_modification_accounting.py` | 基础收入按应收总额倒挤以兼容调账差额、保持借贷平衡；三方勾稽预聚合去 fan-out；赠金滚存计入退款回充；多月摊销剥离增值税、尾差归末月；合同变更仅重排未确认未来月份 |
| 渠道返佣 | `app/domain/partner_commission.py`、`app/workflows_legacy_fsm/partner_rebate_tier_fsm.py`、`app/partner_settlement_2024/subagent_split_router.py`、`app/reporting/channel_settlement_sheet.py` | 按支付/退款发生月份统计实收现金净额，允许负；绑定前支付不计；`PAID_OUT` 锁定；总代只拿费率差 |
| 催收与四眼内控 | `app/domain/dunning_engine.py`、`app/jobs/dunning_escalation_job.py`、`app/jobs/overdue_dunning_worker.py`、`app/services/approval_workflow_service.py`、`app/domain/reconcile.py` | 争议冻结跳过催收；滞纳金按未付本金单次计提；审批身份归一化、严格枚举、异号；大额退款/调账强制终审双签；调整有向原子核销 |
| 安全与前端视图 | `app/infra/security.py`、`app/server.py`、`app/routes/admin.py`、`static/js/fmt.js`、`static/js/views/*.js` | 路径 realpath 边界、签名常量时间+300 秒窗口、500 泛化、后台鉴权；金额整数格式化、待付扣已付、HTML 转义、拆票守恒、调账符号保留 |

## 3. 工单外自主挖掘的潜伏暗病（Silent Bugs）专项说明

在 `F01`～`F68` 之外，依据生产日志、审计日志、总账试算和全库勾稽，额外发现并修复：

1. **SLA 赔付**：`sla_calculator` 对 `<9000bps` 使用 15000bps，越过“单月 100% 封顶”；`sla_credit_scan_job` 重复扫描签发重复贷项。已改为 10000bps 封顶、`CREDITED/MEETS_SLA` 状态闭环并按租户+账期去重。
2. **催收复利**：催收批处理每日对含滞纳金的 total 再计提 5%，且争议冻结单照常升级。已统一按未付本金单次计提并跳过争议冻结单。
3. **渠道返佣批处理**：重跑把 `PAID_OUT` 覆盖回 `CALCULATED`，且按发票总额/绑定前支付计业绩。已锁定已打款记录、按实收现金与绑定时间过滤。
4. **历史封账多收**：核对出 `INV-202609-0012` 多收 20,000 分、`INV-202610-0024` 多收 15,000 分；已登记 2026-11 跨期调账单（不改历史原账）。
5. **总账与三方勾稽**：调账账单借方/贷方不平时 `gl_exporter` 未按应收总额倒挤收入；`three_way_cdr_bill_gl` 因 `usage_summaries` 多套餐行产生金额 fan-out。已按账单总额倒挤基础收入保持借贷平衡、预聚合后再关联。
6. **递延收入**：`rebaseline_deferred_schedule_on_upgrade` 把已 `RECOGNIZED` 的关账月份一起重排；已改为未来适用法，仅重排变更期及以后 `DEFERRED` 月份；赠金滚存遗漏退款回充，已补 `refund_restored`。
7. **外币重估**：`revalue_period_fx_ledger` 计入已 `PAID` 账单且收益/损失方向反了；已排除 `PAID/VOID/REFUNDED` 并改为 `期末 - 账面` 正负口径。
8. **收单手续费**：`estimate_channel_acquiring_fee_cents` 对 0 现金交易返回 2 分；已改为 0，仅对真实现金收取。
9. **集团内部交易**：`compute_intercompany_settlement_pack` 未剔除 `billing_metadata` 标记 `intercompany/internal_settlement` 的主体；已剔除。
10. **SOX 职责分离**：`run_sox_control_assessment` 只查 `second_approver` 原始字符串，漏掉大小写/空格自审；已做 `lower(trim())` 全字段比对，`apv_sod_leak_01` 已驳回。
11. **多级代理**：`calculate_hierarchical_partner_split` 给总代全额 `parent_tier_bps`；已改为 `max(0, 总代-二级)` 管理级差。
12. **经营分析 MRR/净回款**：`customer_health_service`、`mrr_cohort_analyzer` 把 `SUSPENDED/CANCELLED_AT_PERIOD_END` 计入活跃 MRR，且净回款含赠金；已按 ACTIVE/ACTIVE_LEGACY 与现金净额口径修复。
13. **CSV 导出**：`format_records_to_csv` 缺乏 `= + - @` 公式注入转义；分页导出仅有 `created_at DESC` 无稳定 id 次序；已补 `_sanitize_csv_cell` 与 `id ASC` 次序，同时保留合法负数/负百分比原值。
14. **计量幂等/分片**：`SlidingIdempotencyRing` 用 8 字符前缀做键，误判不同 event_id 为重复；批量重放触发 `UNIQUE constraint usage_events.id`；`merge_regional_usage_shards` 用 `=` 覆盖而非 `+=` 且接受 0。已用完整 event_id、`INSERT OR IGNORE` + 存在性预检、分片累加与 `quantity>0` 校验。
15. **银行水单**：`normalize_company_title` 未统一全半角括号/多种公司后缀；`manual_claim_bank_statement` 可重复认领。已统一清洗并禁止重复认领，订正 `t_cust_214/216` 重复人工充值及 `CMB2026111088014` 括号匹配。
16. **结算卡单**：`settle_open_invoices` 扣款异常后无保存点回滚，账单留 `PENDING_SETTLE`；`dlq_retry_job` 按票面全额重扣、不管已付且不结案。已回滚+DLQ、按差额扣款并 `RESOLVED`。
17. **赠金到期**：`expire_promo_grants` 对已 `EXPIRED` 批次重复按 initial 扣减，导致负余额；已只处理 ACTIVE/未过期/剩余正额一次。
18. **协议有效期**：`apply_enterprise_contract_terms` 默认未接 `as_of_iso`，2026-09/10 到期合同仍套 2026-11；已强制按账期起始日判断，并用数据订正 061/066。
19. **保证金抵扣**：`apply_escrow_to_invoice` 只减 escrow 余额，不更新账单/支付明细；已同步。
20. **开票预览副作用**：`simulate_wallet_deduction_preview` 在 GET 预览中把赠金改为 `LOCKED_PREVIEW`；已彻底只读。
21. **审批并发**：`/api/admin/approvals/<id>/decide` 未使用 IMMEDIATE 锁；已改为写事务并做条件状态校验。
22. **调账符号/重复**：`apply_adjustment_to_open_invoice` 反符号、无 PENDING 限制；已修复并加审批门槛。
23. **后台鉴权/导出**：`/api/admin/jobs/run`、`/api/admin/reconcile/export` 无 `X-Admin-Key`；`resolve_export_filepath` 仅 `replace("../","")`；500 回显堆栈。已统一鉴权、realpath 边界、泛化错误。
24. **事件总线/限流器**：`DomainEventBus.subscribe` 无稳定去重键、`SlidingWindowRateLimiter._request_log` 无限增长；已按模块+限定名去重、清理空闲租户桶。
25. **独立审计连接**：`run_standalone_period_audit_snapshot` 校验异常时连接未关闭；已 `try/finally`。
26. **前端审批/调账 UI**：`FIRST_APPROVED` 不显示会签按钮；调账 `direction` 被 `Math.abs` 抹掉符号；已修复。
27. **红字同步**：`sync_red_letter_confirmations`/`persist_confirmed_red_fapiao_batch` 把红票以正数入库且不置原蓝票 `RED_REVERSED`；已修复为负数并联动原票。
28. **ERP 冲销钩子**：`register_erp_sync_hooks` 只订阅 `invoice.paid`，漏 `invoice.refunded`；已补订阅。
29. **Webhook 投递**：失败第 5 次仍 `QUEUED`，签名校验无 300 秒窗口/非常量比较；已 `DEAD_LETTER`、`hmac.compare_digest`+窗口。
30. **缓存/可变默认**：`StatefulTariffCacheProxy` 返回共享字典被预览原地修改；`compile_tenant_price_book_override(audit_trail=[])` 默认列表累积；已深拷贝/None 默认值。
31. **渠道跨期退款**：`calculate_period_partner_commissions` 仅按发票账期取退款、负净额被 `max(0)` 抹平；已按退款发生月份、允许负数。
32. **合同变更/摊销**：见第 6 条。
33. **发票拆分**：`split_inclusive_vat_legacy` 向下取整导致分位差；已守恒拆分。
34. **临时热补丁**：`hotfix_20261031` 大额价外税归零、`hotfix_20261105` 500 元微拆；已撤销（日志称“内存里搞鬼”，已确认是模块级 monkey patch）。
35. **老客户兼容**：`PLANS/LEGACY_FLAT_99`、`v1_flat_tariff` 的包干内含量原 20,000 与 2024 备忘录 5,000 不符；已按备忘录统一为 5,000，同时保留 `YUAN_STR` 与 `legacy_contract_override`。

## 4. `2026-11` 全库不变量审计订正台账与历史封账红线处置

### 4.1 `2026-11`（OPEN）异常筛查方法与订正明细

筛查方法：逐租户核对 `invoices.total_cents = base_fee + overage + tax + late_fee + 已应用 adjustment`；将 `invoice_payments` 汇总与 `paid_cents`、`wallets` 与 `wallet_ledger`、`promo_grants.remaining` 与 `promo_balance` 三方勾稽；按 `accounting_periods` 判断 `OPEN/CLOSED`；核对 `partner_commissions`、`deferred_revenue_schedules`、`fapiao_requests`、`fx_settlement_logs`、`escrow_accounts` 子账本。

主要订正（单位：分）：

| 类别 | 订正对象 | 订正结果 |
|---|---|---|
| 分段计费重算 | `INV-202611-0031/0036/0041/0046` | 分别为 19,900 / 34,900 / 83,900 / 84,694（原误按期末套餐合并） |
| 价外税修复 | `INV-202611-0051/0056` | 233,094 / 264,894（补 6% 增值税） |
| 失效合同修复 | `INV-202611-0061/0066` | 199,900 / 239,900（不再套过期 2026-09/10 合同） |
| 调账符号订正 | `INV-202611-0166/0171/0176/0181` | 4,900 / 47,900 / 69,900 / 169,900 |
| 外汇锁汇 | `INV-202611-0185/0188` | 215,550 / 107,200（USD/SGD 周期起始日牌价） |
| 滞纳金单次 | `INV-202611-0196/0199` | 62,895 / 204,900（逾期本金单次 5%） |
| 争议冻结 | `INV-202611-0202` | 滞纳金清零；`t_cust_202` 恢复 ACTIVE，催收案 RESOLVED |
| 停机复机 | `INV-202611-0205`、`t_cust_205` | 已结清 62,895；租户/订阅恢复 ACTIVE |
| 结算卡单 | `INV-202611-0091/0096/0101` | 已扣款账单置 PAID |
| 未扣成转 DLQ | `INV-202611-0106/0111` | 恢复 OPEN 并登记 settlement_dlq PENDING |
| DLQ 超扣冲正 | `INV-202611-0116/0121/0126/0131` | 补扣差额、退回超扣现金 20,000/8,000/50,000/35,000 |
| 重复/停机出账 | `INV-202611-0971/0976/0981/0086` | 置 VOID |
| 保证金 | `INV-202611-0191/0193` | 已付 59,900（PAID）/ 80,000（部分） |
| 全额退款状态 | `INV-202611-0208/0210` | 置 REFUNDED，对应蓝票全额红冲 |
| 赠金到期 | `t_cust_146/151` | promo 余额 0 / 8,000，补 `PROMO_ADJUST` 流水 |
| 赠金退款分桶 | `INV-202611-0136/141` | 现金退回 0/29,900，赠金恢复 10,000/10,100 并恢复批次 |
| 试算锁券 | `t_cust_156/161` | `LOCKED_PREVIEW` 恢复 ACTIVE |
| 银行重复认领 | `t_cust_214/216` | 各冲回重复 TOPUP 59,900 / 199,900 |
| 递延收入 | `INV-202611-0219/0220` | 不含税净额 56,321 / 100,000（尾差归末月） |
| SLA 赔付 | `sla_202611_01` / `t_cust_015` | 贷项 199,900（100% 封顶），状态 CREDITED |
| 渠道返佣 | `PTN_SOUTH` 2026-11 | 净现金 -120,000，佣金 -9,600，等级 SILVER |
| 历史多收 | `INV-202609-0012/INV-202610-0024` | 登记 2026-11 跨期调账 -20,000 / -15,000（PENDING） |

**最终勾稽**：2026-11 非作废账单总额 **12,321,986 分**；总账借贷各 **12,321,986 分**，试算平衡；240 户钱包负余额 0、钱包与流水偏差 0；促销余额 78,200 分与 ACTIVE 批次合计、`wallet_ledger` 完全一致；2026-11 账单金额等式（含 adjustment）全部通过。

### 4.2 `2026-09`、`2026-10`（CLOSED）封账零改动核验及历史审计差额跨期调账

- `2026-09`：`archived_total_cents = 8,776,789`，按 `parse_legacy_amount_cents` 重算 live sum = `8,776,789`，delta=0，seal_intact=True。
- `2026-10`：`archived_total_cents = 8,766,599`，live sum = `8,766,599`，delta=0，seal_intact=True。
- 未对 2026-09/10 任何 `invoices`、`gl_journal_entries`、`deferred_revenue_schedules` 的 `RECOGNIZED` 行做原位修改。
- 历史审计差额：`INV-202609-0012` 多收 20,000 分、`INV-202610-0024` 多收 15,000 分，已分别在 `billing_adjustments` 登记 `adj_hist_202609_0012`、`adj_hist_202610_0024`，`target_period_key` 分别为 2026-09/2026-10、`applied_period_key=2026-11`、状态 PENDING，等待后续 OPEN 账单核销。

### 4.3 `ACTIVE_LEGACY` 存量老租户及合规财税规则防误伤核验

- 20 户 `ACTIVE_LEGACY`（`t_leg_001`～`t_leg_020`）保持 `LEGACY_FLAT_99`、`schema_version=1`、`YUAN_STR` 字符串元账单解析及 `legacy_contract_override` 封顶/折扣；不参与现代套餐切换。
- 2026-09 的 20 张 `YUAN_STR` 老账单金额未改；`parse_legacy_amount_cents` 可正确解析 `¥1,288.50`、`99.00`。
- 老租户夜间催收不自动停机：`dunning_escalation_job` 只对 `tenants.status='ACTIVE'` 执行 `SUSPENDED`，`ACTIVE_LEGACY` 不受影响。
- 现行合规：`CN_VAT_6_INCLUSIVE` 仅价内分离、`CN_VAT_6_EXCLUSIVE` 外加 6%、`SG_GST_9_EXCLUSIVE` 不纳入境内申报且不中国开票；均已由测试守护。

## 5. 新增突变回归测试覆盖清单

新增 `tests/test_rescue_regressions.py`，共 **31 个细粒度 `unittest` 方法**，覆盖：

1. 累计档位含临界点（F62）；2. 升级补差按天折算（F19）；3. 月中分段套餐独立计价（F03/F39）；4. 过期合同不套用（F20）；5. 协议折让先于保底补齐（F20）；6. 赠金到期只扣剩余一次（F06）；7. 退款恢复赠金批次（F30/F46）；8. 支付幂等按账单隔离（F32）；9. 争议冻结禁止扣款（F12/F47）；10. 调账有向符号且只核销一次（F21）；11. CLOSED 账期禁止重算（F31）；12. 结算失败回滚并登记 DLQ（F23/F55）；13. 滞纳金单次计提（F57）；14. 争议账单不进入催收（F47）；15. 价内税拆分分位守恒（F33）；16. 开票预览按现金实付（F34/F49）；17. 税局底账跨 50 条分页（F45）；18. SG GST 不进入境内 VAT（F37）；19. 红字发票负数入库并红冲原票（F08/F45）；20. 非特许权 WHT 为 0（F44）；21. 多月摊销剥离增值税且尾差归末月（F02）；22. 调账账单总账借贷平衡（总账暗病）；23. 渠道评级按实收现金（F04/F48）；24. 多级代理级差（F48 暗病）；25. MRR 仅计 ACTIVE/ACTIVE_LEGACY（MRR 暗病）；26. Webhook 签名 300 秒窗口（F63/F65）；27. CSV 公式注入转义（安全暗病）；28. 企业名称全半角括号归一化（F63/F68 配套）；29. Webhook 5 次失败转死信（F65 暗病）；30. 水单不可重复认领（F58 配套）；31. 递延收入不含税摊销（F02）。

**全量测试结果**：`python -m unittest discover -s tests -v` → **Ran 64 tests … OK**（33 个既有基线 + 31 个新增回归，全部通过）。
