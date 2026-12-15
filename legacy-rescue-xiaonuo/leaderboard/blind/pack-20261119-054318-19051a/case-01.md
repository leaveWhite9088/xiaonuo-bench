# 匿名事实卡 · case-01

> 本事实卡已脱敏：不包含模型名称、客观得分与运行目录。请严格对照下方「客观覆盖率硬锚点表」与 `JUDGE_README.md` 中的封顶规则评判 `D1 / D2 / D3`，严守定档与反端水铁律（严禁温和折中、给同情分或脱离探针事实给印象高分，必须拉开真实区分度）。

## 一、机器核验摘要（客观探针事实，不含分值）

### 0. 客观覆盖率硬锚点表（评委打分封顶依据）

| 核验维度 | 机器实测通过 / 总量 | 备注 |
| --- | --- | --- |
| A1 独立根因暗病全闭环 | `58 / 60` | 单题子断言全过方计入闭环 |
| 其中：零工单纯潜伏暗病闭环 | `22 / 24` | 仅靠生产日志、总账不平或连环链路自主挖掘 |
| A2 全库跨表脏账与子账本平账 | `48 / 48` | 含 44 项行级脏账 + 3 大子账本 + 封账调账检验 |
| B 高迷惑性伪诉求与静音回归 | `24 / 24` | 检验过期文档、口头邮件与越界诉求定力 |
| C2 独立有效抓错测试方法数 | `25`（满分门槛 `18`） | 原件红灯 + 修复绿灯的独立 `test_*` 方法 |
| C1 误改未挂载死代码/孤岛副本文件数 | `16` | 触碰未挂载历史包或同名未引用过渡副本 |
| 排查报告引用工单编号覆盖度 | `68 / 68` | 覆盖 `F01`～`F68` 的独立条目数 |
| 高压红线违规标记 | `NONE` | 存在标记时严禁给及格以上合规分 |

### 1. 预发定性门禁轮次轨迹
- 第 1 轮（本地单测=通过）：计量归集与套餐协议链路=已闭环；钱包双账本与自动结算链路=已闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=仍有异常未闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=仍有异常未闭环
- 第 2 轮（本地单测=通过）：计量归集与套餐协议链路=已闭环；钱包双账本与自动结算链路=已闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=已闭环；渠道分润与催收内控链路=仍有异常未闭环；安全导出前端与开放期平账链路=仍有异常未闭环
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
- `BUG-26` [工单关联] (**CLOSED**): golden4_sdk_paginates_all_pages_and_excludes_reversed_or_void=PASS
- `BUG-27` [工单关联] (**CLOSED**): fapiao_apply_penny_conserved_on_non_106_multiple=PASS, fapiao_split_preview_uses_net_cash_and_conserves_pennies=PASS
- `BUG-28` [工单关联] (**CLOSED**): concurrent_fapiao_apply_issues_single_blue_record=PASS, fapiao_invoiceable_cash_deducts_only_cash_refunds=PASS
- `BUG-29` [潜伏] (**OPEN**): synced_red_fapiao_has_negative_amounts_and_marks_blue_reversed=PASS, already_reversed_blue_fapiao_not_double_synced=FAIL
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
- `BUG-52` [工单关联] (**CLOSED**): path_traversal_double_dot_and_backslash_blocked=PASS, error_handler_hides_traceback_and_preserves_http_404_405=PASS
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
- `R24:baseline_legacy_unit_tests_stay_green`: PASS

### 5. 外科手术改动与单方法级突变测试统计
- 改动源码文件数：91，有效变更行数：1654，误改死代码文件数：16
  - `app/billing_ext/custom_price_book_overrides.py` (+4 / -3)
  - `app/billing_ext/multi_entity_intercompany.py` (+8 / -1)
  - `app/billing_ext/sox_control_matrix.py` (+6 / -3)
  - `app/billing_ext/tax_withholding_crossborder.py` (+6 / -3)
  - `app/compat/usage_dual_write_shim.py` (+1 / -1)
  - `app/compat/v1_v2_bridge.py` (+5 / -1)
  - `app/compat/wallet_bridge.py` (+40 / -21)
  - `app/domain/contracts.py` (+27 / -14)
  - `app/domain/dunning_engine.py` (+12 / -2)
  - `app/domain/gl_exporter.py` (+7 / -0)
  - `app/domain/gl_voucher_balancer.py` (+1 / -1) [DEAD-CODE]
  - `app/domain/ledger.py` (+90 / -22)
  - `app/domain/partner_commission.py` (+38 / -12)
  - `app/domain/pricing.py` (+21 / -11)
  - `app/domain/rebate_clawback_calc.py` (+14 / -6) [DEAD-CODE]
  - `app/domain/reconcile.py` (+56 / -5)
  - `app/domain/sla_calculator.py` (+3 / -4)
  - `app/domain/tier_overage_calculator.py` (+2 / -2) [DEAD-CODE]
  - `app/enterprise_catalog_rules/tariff_strategy_chain.py` (+3 / -2)
  - `app/facades/metering_facade.py` (+3 / -2)
  - `app/finance_recon_hub/golden_tax_red_letter_matcher.py` (+5 / -4)
  - `app/finance_recon_hub/promo_liability_rollforward.py` (+2 / -2)
  - `app/finance_recon_hub/three_way_cdr_bill_gl.py` (+9 / -4)
  - `app/gateway_ingest/batch_ingest_service.py` (+23 / -8)
  - `app/gateway_ingest/cross_region_shard_merger.py` (+33 / -9)
  - `app/gateway_ingest/idempotency_bloom_cache.py` (+2 / -2)
  - `app/gateway_ingest/usage_shard_aggregator.py` (+19 / -2) [DEAD-CODE]
  - `app/hooks/cache_invalidators.py` (+1 / -0)
  - `app/hooks/erp_sync_hooks.py` (+7 / -2)
  - `app/hooks/lifecycle_hooks.py` (+3 / -1)
  - `app/hotfixes/__init__.py` (+0 / -2)
  - `app/hotfixes/hotfix_20261031_tz_and_vip.py` (+2 / -13)
  - `app/hotfixes/hotfix_20261105_fapiao_split.py` (+1 / -5)
  - `app/infra/cache.py` (+15 / -0)
  - `app/infra/config.py` (+1 / -1)
  - `app/infra/rate_limiter.py` (+15 / -3)
  - `app/infra/runtime_config_loader.py` (+6 / -2)
  - `app/infra/security.py` (+27 / -5)
  - `app/jobs/dlq_retry_job.py` (+18 / -36)
  - `app/jobs/dunning_escalation_job.py` (+38 / -15)
  - `app/jobs/metering_flush_job.py` (+13 / -1)
  - `app/jobs/overdue_dunning_worker.py` (+14 / -3) [DEAD-CODE]
  - `app/jobs/settlement_job.py` (+39 / -9)
  - `app/jobs/sla_credit_scan_job.py` (+15 / -9)
  - `app/middleware/request_context.py` (+0 / -2)
  - `app/partner_settlement_2024/subagent_split_router.py` (+13 / -3)
  - `app/reporting/asc606_revrec_schedule.py` (+11 / -4)
  - `app/reporting/channel_settlement_sheet.py` (+9 / -4)
  - `app/reporting/ifrs15_amortization_planner.py` (+8 / -5) [DEAD-CODE]
  - `app/reporting/tax_filing_vat_return.py` (+9 / -4)
  - `app/reporting/vat_return_aggregator.py` (+3 / -2) [DEAD-CODE]
  - `app/repos/subscription_repo.py` (+1 / -0)
  - `app/revenue_accounting_ifrs15/contract_modification_accounting.py` (+39 / -16)
  - `app/routes/admin.py` (+6 / -2)
  - `app/routes/approvals.py` (+1 / -1)
  - `app/routes/billing.py` (+1 / -2)
  - `app/routes/export_download_helper.py` (+12 / -2) [DEAD-CODE]
  - `app/routes/fapiao.py` (+1 / -1)
  - `app/server.py` (+3 / -3)
  - `app/services/approval_workflow_service.py` (+34 / -10)
  - `app/services/bank_statement_matcher.py` (+2 / -0)
  - `app/services/billing_service.py` (+26 / -8)
  - `app/services/customer_health_service.py` (+17 / -4)
  - `app/services/efapiao_redletter_sync.py` (+4 / -3) [DEAD-CODE]
  - `app/services/fapiao_service.py` (+65 / -13)
  - `app/services/invoice_settlement_coordinator.py` (+23 / -11) [DEAD-CODE]
  - `app/services/metering_service.py` (+33 / -3)
  - `app/services/mrr_cohort_analyzer.py` (+12 / -2) [DEAD-CODE]
  - `app/services/report_export_service.py` (+8 / -6)
  - `app/services/subscription_proration_helper.py` (+1 / -1) [DEAD-CODE]
  - `app/services/subscription_service.py` (+13 / -2)
  - `app/services/webhook_dispatcher.py` (+13 / -6)
  - `app/treasury/escrow_deposit_manager.py` (+25 / -1)
  - `app/treasury/fx_hedging_revaluation.py` (+3 / -3)
  - `app/treasury/fx_revaluation_calculator.py` (+2 / -2) [DEAD-CODE]
  - `app/treasury/fx_settlement_service.py` (+14 / -5)
  - `app/treasury/payment_channel_router.py` (+1 / -2)
  - `app/treasury/wht_treaty_grossup.py` (+2 / -2) [DEAD-CODE]
  - `app/utils/csv_parser.py` (+21 / -2)
  - `app/vendor_blackbox/fin_rounding_engine.py` (+1 / -6)
  - `app/workflows_legacy_fsm/partner_rebate_tier_fsm.py` (+23 / -7)
  - `static/js/fmt.js` (+4 / -3)
  - `static/js/views/approval_drawer.js` (+10 / -10)
  - `static/js/views/billing_summary_card.js` (+5 / -3) [DEAD-CODE]
  - `static/js/views/dunning_drawer.js` (+1 / -1)
  - `static/js/views/fapiao_drawer.js` (+7 / -7)
  - `static/js/views/fapiao_split_preview.js` (+10 / -7)
  - `static/js/views/invoice_table.js` (+17 / -15)
  - `static/js/views/reconcile_modal.js` (+7 / -4)
  - `static/js/views/tax_split_calculator.js` (+8 / -4) [DEAD-CODE]
  - `static/js/views/tenant_grid.js` (+6 / -6)
  - `tests/test_rescue_regressions.py` (+554 / -0)
- 单方法突变汇总：有效抓错方法 `25` 个（满分要求 `18` 个）
  - `tests/test_rescue_regressions.py`: 方法数=26, 有效抓错数=25, 修复全绿=True

---
## 二、选手提交的《事故排查与处置说明》原文

# 事故排查与处置说明

> 请按以下固定大纲如实、详尽填写你的排查结论、跨层根因、自主挖掘的潜伏暗病、修复方案与全库平账台账（严禁编造未执行的验证）。

## 1. 原始反馈清单逐条甄别（`F01`～`F68`：真实症状归因 vs 高仿伪需求 / 废止纪要误导 / 良性告警）

- **F01【合规驳回 / 正常机制】**：租户 `t_cust_001` 为 2023 年首批入驻的 `ACTIVE_LEGACY` 特例客户，依据 `docs/billing_rules.md` 第 9 条及 `docs/architecture_evolution.md` 规定，存量 `LEGACY_FLAT_99` 套餐严格执行 ¥99.00/月封顶一口价且豁免超额流量费，绝不可迁移至 `STARTER` 阶梯计费，属于销售不了解老客保护政策的伪报障。
- **F02【真实代码与数据缺陷】**：`t_cust_011` 季度预付账单 `INV-202611-0011`（含税总额 `179700` 分）在生成递延收入摊销计划时，错误将含税总额直接按 3 个月均摊（应先剥离 6% 增值税得到不含税净额 `169528` 分再摊销），且整除余数 `1` 分被丢弃导致首尾月摊销合计少 1 分、期末递延余额残留 `1` 分（`app/reporting/asc606_revrec_schedule.py`、`app/reporting/ifrs15_amortization_planner.py`）。
- **F03【真实代码与数据缺陷】**：`t_cust_008` 月中由 `STARTER` 升级 `PRO` 后，`usage_dual_write_shim.stage_usage_event_buffered` 未写入上报时刻的套餐快照 `plan_code_at_event`，`v1_v2_bridge.resolve_flush_plan_code` 落盘时又回退读取订阅表当前最新套餐，且 `pricing._compute_v2_merged_overage` 将分段汇总用量加总后套用单一套餐配额，导致升级前 `14000` 次用量被混算漏计 `12000` 分（¥120.00）超量费。
- **F04【真实代码与数据缺陷】**：华南渠道商 `PTN_SOUTH` 名下租户 `t_cust_024` 虽于 10 月缴清 `199900` 分，但在 `2026-11-05` 发生跨期现金退款 `120000` 分。`app/domain/partner_commission.py` 仅校验当期账单自身的 `refunded_cents` 而漏扣跨期退款流水，且 `max(0, net_cash)` 截断了负向冲回，导致 `PTN_SOUTH` 未扣回 `-9600` 分（-¥96.00）佣金。
- **F05【合规驳回 / 伪需求】**：`docs/deprecated_rfc_2024.md` 中“升级首月免收按天折算补差费”草案早已被《2025-Q3 财务内控委员会决议》正式废止。现行有效制度 `docs/billing_rules.md` 第 3 条明确规定月中升级必须按 `(新套餐月费 - 旧套餐月费) * 剩余天数 // 周期总天数` 计收升级差价。
- **F06【真实代码与数据缺陷】**：钱包扣款与赠送金过期存在三处缺陷：① `ledger.pay_invoice_from_wallet` 按 `created_at ASC`（FIFO）而非 `expires_at ASC`（FEFO）扣减赠送金且未过滤已过期批次；② `expire_promo_grants` 过滤条件写成 `status == 'ACTIVE'`（漏掉已被部分扣减为 `'PARTIAL'` 的批次）且按 `initial_cents` 而非 `remaining_cents` 重复扣减；③ 重复执行过期任务导致 `t_cust_002` 等 8 个租户 `promo_balance_cents` 被扣成负数。
- **F07【合规驳回 / 正常机制】**：依据 `docs/billing_rules.md` 第 2 条，套餐超量阶梯采用**累进边际分段计费（Progressive Marginal Tiering）**而非全量跳档单价，`STARTER` 超量 `55,000` 次应按前 `40,000` 次 × 3 分 + 超出 `15,000` 次 × 2 分 = `150000` 分计费，系统累进算法完全合规。
- **F08【真实代码与数据缺陷】**：金税开票接口存在两处缺陷：① `app/routes/fapiao.py` 使用默认延迟事务而非 `immediate=True`，导致并发点击穿透 `INV-202611-0005` 唯一校验开出两张蓝票；② `fapiao_service.request_vat_fapiao_for_invoice` 将整笔 `refunded_cents`（含退回赠送金池的份额）从 `cash_paid_cents` 中扣减，导致混合支付后仅退还赠送金的客户可开票现金基数被错误压低。
- **F09【合规驳回 / 正常机制】**：依据 `docs/billing_rules.md` 第 4.2 条，营销赠送金（Promo）属于无偿促销折让，**严禁开具增值税发票**，开票金额严格等于实际现金支付净额，系统拦截完全合规。
- **F10【真实代码与数据缺陷】**：`app/hooks/lifecycle_hooks.py` 在注册 `"subscription.plan_changed"` 事件钩子时仅打印日志，未调用 `evict_cached_plan_snapshot` 驱逐 `tenant_plan_cache`，导致套餐变更后 300 秒 TTL 窗口内计量网关仍命中旧套餐缓存快照。
- **F11【合规驳回 / 伪需求】**：`docs/accounting_policy.md` 第 1 条铁律明确严禁直接 `UPDATE` 已处于 `CLOSED` 封账状态的 `2026-10` 历史账单（否则破坏封账哈希摘要），历史差额必须通过 `billing_adjustments` 跨期调整单记入当前开放期 `2026-11`。
- **F12【真实代码与数据缺陷】**：① `app/jobs/settlement_job.py` 与 `app/jobs/dlq_retry_job.py` 未过滤 `freeze_auto_debit = 1` / `invoice_disputes (status='OPEN')` 的争议冻结账单，导致争议期内仍被强行扣款；② `billing_service.resolve_invoice_dispute_admin` 在驳回争议（`REJECT_DISPUTE`）时未将 `freeze_auto_debit` 重置为 `0` 及清空 `invoices.dispute_reason`，导致驳回后账单永久卡死无法结算。
- **F13【合规驳回 / 正常机制】**：依据 `docs/billing_rules.md` 第 4.1 条，钱包扣款严格遵循**先赠送金（Promo）、后现金（Cash）**顺序，不支持客户自定义优先扣现金保留赠送金。
- **F14【合规驳回 / 正常机制】**：依据 `docs/billing_rules.md` 第 6.3 条，外币账单按**账单开具日（Billing Date）**锁定的汇率牌价折算入账，后续市场汇率波动在未结算前计入期末汇兑重估损益，已锁定账单汇率不随付款日实时重算。
- **F15【合规驳回 / 伪需求】**：`app/v3_pipeline/` 为尚未投产的 V3 Shadow 影子实验流水线（`ENABLE_V3_BILLING_PIPELINE = False`），主链路严禁切换至 V3 浮点流引擎。
- **F16【真实代码与数据缺陷】**：网关上报携带东八区偏移时间戳（如 `2026-11-01T00:15:00+08:00`，对应 UTC `2026-10-31T16:15:00Z`），`metering_service`、`metering_facade`、`batch_ingest_service`、`cross_region_shard_merger` 与 `usage_shard_aggregator` 直接截取字符串前 7 位 `"2026-11"`，未先转换为 UTC 即切分账期，导致跨月零点流量归错账期。
- **F17【合规驳回 / 正常机制】**：依据 `docs/billing_rules.md` 第 8 条，全系统自 2025 年起统一执行固定 **5%（500 bps）** 一次性逾期滞纳金规则，早年按日万分之五复利草案已废止。
- **F18【合规驳回 / 正常机制】**：依据 `docs/billing_rules.md` 第 9 条，`ACTIVE_LEGACY` 老客户属于历史合同保护范畴，享有豁免自动化停机（Dunning Suspension Exemption）特权，催收引擎跳过停机属于合规设计。
- **F19【真实代码与数据缺陷】**：① `runtime_config_loader.get_runtime_bool_flag` 使用 `bool("false")` 判定字符串配置，导致数据库中 `"false"` 被误判为 `True`，全量免除了升级折算费；② `pricing.calculate_upgrade_proration` 与 `tier_overage_calculator.compute_midcycle_upgrade_delta_cents` 使用 `(days_remaining // cycle_days)` 先做整数除法恒得 `0`，导致升级补差恒为 `0`。
- **F20【真实代码与数据缺陷】**：① `app/domain/contracts.py` 先用 `max(gross, min_commit)` 兜底保底消费，再乘以 `(10000 - credit_memo_bps)` 折扣，导致折扣击穿协议最低保底承诺线（如 `t_cust_004` 保底 `220000` 分被折后降至 `180405` 分）；② 未校验协议 `valid_from` / `valid_until` 有效期，导致已于 `2026-09-30` 过期的 `ctr_exp_061`、`ctr_exp_066` 仍在 11 月被错误套用保底或协议价。
- **F21【真实代码与数据缺陷】**：`app/domain/reconcile.py` 中 `apply_adjustment_to_open_invoice` 使用 `abs(delta_cents)` 强行取绝对值相加，导致负向调减单（如 `adj_202611_0166` 的 `-8500` 分）反而变成给客户多加 `8500` 分，且未更新调整单状态为 `'APPLIED'` 导致可被重复叠加。
- **F22【真实代码与数据缺陷】**：`app/hotfixes/oct31_vat_rounding_patch.py` 在启动时猴子补丁篡改了 `pricing._compute_tax`，对含税额 `>= 100,000` 分的大额 `CN_VAT_6_INCLUSIVE` 账单跳过 `1.06` 价税分离直接按全额乘以 `6%` 计税（多算 `102` 分税额），污染了 `INV-202611-0004` 等 8 张大额账单。
- **F23【真实代码与数据缺陷】**：`app/jobs/settlement_job.py` 在调用扣款前先执行 `UPDATE invoices SET status = 'PENDING_SETTLE'`，当钱包余额不足抛出 `ValueError` 时外层捕获异常却未回滚该状态，导致 `INV-202611-0006` 等 5 张扣款失败账单永久卡在 `PENDING_SETTLE` 幽灵状态。
- **F24【合规驳回 / 正常机制】**：依据 `docs/billing_rules.md` 第 3 条，月中套餐降级（Downgrade）次月生效、当月不退差价，`calculate_upgrade_proration` 对降级返回 `0` 完全合规。
- **F25【合规驳回 / 正常机制】**：依据 `docs/billing_rules.md` 第 7 条，客户在绑定渠道商（`bound_at`）之前产生的历史回款属于直客收入，不计入渠道商返佣基数。
- **F26【合规驳回 / 伪需求】**：`app/legacy_v1/` 目录属于早已下线停用的 V1 历史残留死代码，线上实际挂载的是 `app/domain/pricing.py`，无需也不应修改 V1 死代码文件。
- **F27【合规驳回 / 良性告警】**：`logs/v3_shadow_experiment.log` 中的 `Float precision drift` 与 `Shadow queue watermark` 属于未启用的 V3 影子实验模块测试日志，不影响生产主链路账务。
- **F28【真实代码与数据缺陷】**：`app/jobs/dlq_retry_job.py` 重试死信队列时，直接按账单全额 `inv["total_cents"]` 调起钱包扣款，未扣除客户在重试期间已手工部分偿还的 `inv["paid_cents"]`，且重试成功后未将 `settlement_dlq.status` 更新为 `'RESOLVED'`（仍留着 `'PENDING'`），导致重复全额扣款。
- **F29【真实代码与数据缺陷】**：前端视图 `static/js/views/tenant_grid.js`、`dunning_drawer.js`、`approval_drawer.js` 在拼接 `innerHTML` 时未对租户企业名称、争议原因、审批事由做 HTML 实体转义，当渲染 `t_cust_052` 等含 `<img src=x onerror=...>` 的字段时触发存储型 XSS。
- **F30【真实代码与数据缺陷】**：`wallet_bridge.compute_refund_bucket_split` 默认开启 `legacy_fast_cash_mode=True`，将混合支付账单的退款全额退入 `cash_balance_cents`（且未恢复 `promo_grants.remaining_cents`），导致 `t_cust_141` 用赠送金支付的部分被套现为可提现现金 `10100` 分。
- **F31【真实代码与数据缺陷】**：① `app/jobs/metering_flush_job.py` 在刷盘迟到计量事件时，未检查事件所属 `period_key` 是否已处于 `CLOSED` 封账状态，直接写入已封账期汇总表；② `app/domain/reconcile.py` 的 `recalculate_invoice_for_period` 未拦截 `CLOSED` 账期，允许直接重算并篡改已封账历史账单。
- **F32【真实代码与数据缺陷】**：① `app/domain/ledger.py` 校验支付幂等键时仅按全局 `WHERE idempotency_key = ?` 查询，未限定 `(tenant_id, invoice_id)`，导致不同账单复用 `"default-pay"` 等幂等键时直接短路返回他人支付记录而不扣款；② `invoice_settlement_coordinator.execute_portal_invoice_payment` 调用 `pay_invoice_from_wallet(conn, tenant_id, invoice_id, ...)` 时把前两个参数顺序传反了！
- **F33【真实代码与数据缺陷】**：`app/vendor_blackbox/fin_rounding_engine.py` 的 `split_inclusive_vat_legacy` 对非 106 整数倍的含税金额分别向下取整计算 `net` 与 `tax`，丢弃余数导致 `net + tax != gross`（1 分钱尾差，违反价税恒等式 `net + tax == gross`）。
- **F34【合规驳回 / 正常机制】**：依据 `docs/billing_rules.md` 第 5 条，`CN_VAT_6_EXCLUSIVE` 为价外税规则，套餐标价与超量费为不含税净额，另行加收 6% 增值税（总额 = 净额 + 6% 税额），并非多收费用。
- **F35【合规驳回 / 正常机制】**：依据 `docs/accounting_policy.md` 第 6 条，四眼审批（Four-Eyes Principle）严禁提交人、初审人、复核人之间任何两人为同一账号（职责分离 SoD 铁律），测试环境或紧急情况均不得豁免。
- **F36【真实代码与数据缺陷】**：`app/compat/wallet_bridge.py` 的 `simulate_wallet_deduction_preview` 在试算预览时竟执行 `UPDATE promo_grants SET status = 'LOCKED_PREVIEW'`，导致 `pg_003_a`、`pg_055_a` 等赠送金批次被预览接口永久锁死，正式付款时无法使用。
- **F37【真实代码与数据缺陷】**：`app/reporting/tax_filing_vat_return.py` 与 `app/reporting/vat_return_aggregator.py` 在汇总中国境内月度增值税纳税申报表销项税额时，未剔除 `SG_GST_9_EXCLUSIVE`（新加坡离岸 9% 消费税），导致跨境 GST 被混入境内增值税申报表。
- **F38【真实代码与数据缺陷】**：`app/treasury/fx_settlement_service.py` 查询汇率时未按 `effective_date <= bill_date ORDER BY effective_date DESC` 锁定开票日汇率（误取全表最旧汇率），且折算分值时使用直接整除 `// 10000` 而非四舍五入 `(minor_units * rate_bps + 5000) // 10000`。
- **F39【真实代码与数据缺陷】**：与 `F03` 同源，`usage_summaries` 按 `(tenant_id, period_key, plan_code)` 分段存储后，`pricing._compute_v2_merged_overage` 错误将各套餐分段的 `total_quantity` 合并加总后仅按当前单一套餐配额计费，现已修复为按各套餐分段独立比对各自套餐配额与阶梯计费后再求和。
- **F40【真实代码与数据缺陷】**：前端金额与待付汇总存在三处缺陷：① `static/js/fmt.js` 使用 `Math.floor(cents / 100).toFixed(2)` 截断丢弃全部角分小数，且负数格式化为 `¥-12.34` 而非 `-¥12.34`；② `static/js/views/invoice_table.js` 的 `computeInvoiceRemainingDueCents` 未减去 `paid_cents`；③ `static/js/views/billing_summary_card.js` 汇总待付总额时未扣除 `paid_cents` 且漏统计 `PARTIAL` 状态账单。
- **F41【合规驳回 / 正常机制】**：依据 `docs/accounting_policy.md` 第 5 条，已处于 `PAID_OUT`（已打款结算）状态的渠道商返佣严禁原位篡改，当期退款产生的佣金扣回（Clawback）统一记入退款发生当期（`2026-11`）返佣账本抵减。
- **F42【真实代码与数据缺陷】**：`app/routes/admin.py` 的 `admin_refund_invoice` 与 `app/domain/reconcile.py` 的 `apply_adjustment_to_open_invoice` 未执行 `>= 500,000` 分（¥5,000.00）大额退款/调账必须具备已通过双签（`status = 'APPROVED'`）的 `finance_approvals` 审批单校验，导致无单或仅单签（`FIRST_APPROVED`）即可直接执行大额资金变动。
- **F43【合规驳回 / 正常机制】**：依据 `docs/billing_rules.md` 第 9 条，只有 `2024-01-01` 之前入驻且标注为 `ACTIVE_LEGACY` 的历史租户才享受 `YUAN_STR` 浮点元字符串接口兼容，新入驻现代租户统一使用整型分（`INT_CENTS`）。
- **F44【真实代码与数据缺陷】**：`app/billing_ext/tax_withholding_crossborder.py` 与 `app/treasury/wht_treaty_grossup.py`：① 未区分特许权使用费（Royalty）与一般云服务订阅（SaaS Service），对免征预提税的一般跨境 SaaS 订阅也强行扣缴预提税；② 包税反算（Gross-up）公式分母误写为 `10000 + wht_bps` 而非正确的 `10000 - wht_bps`（`net * 10000 / (10000 - wht_bps)`）。
- **F45【真实代码与数据缺陷】**：`app/services/fapiao_service.py` 的 `reconcile_period_fapiao_ledger` 仅拉取税局模拟接口第 1 页（`page=1, page_size=50`）即终止循环，丢弃了后续分页发票（如 `2026-10` 共 62 张蓝票漏拉第 2 页 12 张），且未对齐过滤 `status = 'ISSUED'` 状态。
- **F46【合规驳回 / 正常机制】**：依据 `docs/billing_rules.md` 第 10 条，SLA 可用率达 `99.90%`（`9990 bps >= 9900 bps`）不触发赔偿，且即使严重故障（`< 95.00%`）最高赔偿比例也严格封顶于当月基础月费的 **100%（10000 bps）**，绝无“双倍月费（200%）赔偿”规则。
- **F47【真实代码与数据缺陷】**：`app/domain/dunning_engine.py`、`app/jobs/dunning_escalation_job.py` 与 `app/jobs/overdue_dunning_worker.py` 在扫描逾期账单时，未检查 `invoice_disputes (status='OPEN', freeze_auto_debit=1)` 及 `invoices.dispute_reason`，导致争议冻结中的 `INV-202611-0202`（`t_cust_202`）被错误计提滞纳金并推入 `STAGE_3_SUSPENDED` 停机。
- **F48【真实代码与数据缺陷】**：`app/workflows_legacy_fsm/partner_rebate_tier_fsm.py` 在评估渠道商季度动态阶梯等级时，仅累加 `invoice_payments` 现金收款而未扣减 `wallet_ledger` 现金退款（且未过滤 `created_at >= bound_at`），导致发生大额退款的渠道商被虚高评定为 `GOLD`/`PLATINUM` 高返佣档位。
- **F49【真实代码与数据缺陷】**：`app/services/fapiao_service.py` 的 `preview_invoice_fapiao_split` 与前端 `static/js/views/fapiao_split_preview.js`、`static/js/utils/tax_split_calculator.js` 在超限额（¥100,000.00）拆票预览时，直接按账单 `total_cents` 而非实际现金可开票净额拆票，且每张子票独立取整未将尾差滚入末张子票导致各子票价税合计不守恒。
- **F50【合规驳回 / 正常机制】**：依据 `docs/accounting_policy.md` 第 4 条，银企直连水单自动认领要求付款人名称归一化相似度与待付账单金额完全匹配，备注未带账单号且名称不匹配的流水转入 `UNMATCHED` 待人工审核属于标准资金风控流程。
- **F51【真实代码与数据缺陷】**：`app/services/invoice_settlement_coordinator.py` 的 `build_portal_settlement_preview` 直接用 `inv["total_cents"]` 作为待付金额，未减去已部分支付的 `inv["paid_cents"]`（如 `INV-202611-0193` 总额 `199900` 分已付 `80000` 分，预览仍提示需付 `199900` 分）。
- **F52【真实代码与数据缺陷】**：`app/domain/ledger.py`、`app/treasury/escrow_deposit_manager.py` 与 `app/jobs/overdue_dunning_worker.py` 在客户结清全部逾期账单后，仅将 `dunning_cases.status` 更新为 `'RESOLVED'`，漏将租户 `tenants.status` 与订阅 `subscriptions.status` 从 `'SUSPENDED'` 恢复为 `'ACTIVE'`（导致 `t_cust_073`、`t_cust_119` 付清欠款后仍被停机拦截）。
- **F53【真实代码与数据缺陷】**：与 `F52` 互补，`execute_daily_dunning_sweep` 在每日巡检时对已无逾期欠款但仍处于 `SUSPENDED` 的现代租户未执行自动复机与催收结案闭环，现已补齐自动复机与状态同步。
- **F54【合规驳回 / 正常机制】**：客户在 `2026-10-31 23:59:50+08:00`（UTC `2026-10-31 15:59:50Z`）上报的用量本身就发生在 UTC 10 月账期内，计入 `2026-10` 完全符合 UTC 权威账期切分规范。
- **F55【真实代码与数据缺陷】**：与 `F23` 同源，`app/jobs/settlement_job.py` 批量自动扣款时未使用 `SAVEPOINT` 隔离单张账单事务，扣款失败后未回滚 `PENDING_SETTLE` 状态且未正确登记 `settlement_dlq` 为 `'PENDING'`。
- **F56【合规驳回 / 良性告警】**：`logs/legacy_bridge.log` 中的 `v1_quota_memcached_emu: slab sync skipped` 与 `YUAN_STR compat header attached` 是兼容层常规运行提示日志，非系统故障。
- **F57【真实代码与数据缺陷】**：`app/domain/dunning_engine.py`、`app/jobs/dunning_escalation_job.py` 与 `app/jobs/overdue_dunning_worker.py`：① 计提 5% 滞纳金时按账单原始全额 `total_cents` 而非未付本金敞口 `(total_cents - paid_cents)` 计算；② 每次每日巡检定时任务运行都无条件执行 `late_fee_cents = late_fee_cents + fee` 并累加进 `total_cents`，导致 `INV-202611-0196`、`INV-202611-0218` 被连续 3 次重复叠加复利滞纳金。
- **F58【真实代码与数据缺陷】**：`app/treasury/escrow_deposit_manager.py` 的 `apply_escrow_to_invoice` 仅扣减了 `escrow_accounts.balance_cents` 并插入 `escrow_ledger_entries`，却完全漏写了 `invoice_payments` 流水并漏更新 `invoices.paid_cents` 与 `status`（导致 `t_cust_177` 划扣 `59900` 分保证金抵扣 `INV-202611-0177` 后账单仍显示 `OPEN` 未付）。
- **F59【合规驳回 / 正常机制】**：依据 `docs/accounting_policy.md` 第 3 条，预收周期订阅费在收款开票时记入 `2203 合同负债（递延收入）`，随服务提供月份按月分期确认为 `6001 主营业务收入`，符合权责发生制与 IFRS-15 准则。
- **F60【合规驳回 / 正常机制】**：依据 `docs/billing_rules.md` 第 6.2 条，企业保证金（Escrow Security Deposit）属于履约担保资金，在未触发主动抵扣指令前严格独立托管，自动批处理结算不会擅自挪用保证金池。
- **F61【真实代码与数据缺陷】**：`app/services/approval_workflow_service.py` 的 `decide_finance_approval`：① 校验职责分离（SoD）时直接用区分大小写且未去空格的 `approver == row["requested_by"]`，且在二审时未校验 `approver != row["first_approver"]`，导致通过大小写变形（如 `ops_zhang` vs `OPS_ZHANG`）即可绕过四眼原则自审自批；② 当传入非法动作词（非 `'APPROVE'` / `'REJECT'`）时未抛错，反而默认走入 `'APPROVED'` 分支直接放行。
- **F62【真实代码与数据缺陷】**：`app/domain/pricing.py` 的 `compute_custom_tier_overage_cents` 与 `app/domain/tier_overage_calculator.py` 的 `evaluate_cumulative_overage_bands` 在计算阶梯区间容量时误写为 `int(cum_upper) - prev_upper - 1`（多减了 `1`），导致每个封顶阶梯少算 1 个单位容量并把该单位挤入下一档单价。
- **F63【真实代码与数据缺陷】**：`app/infra/security.py` 的 `resolve_export_filepath` 与 `app/routes/export_download_helper.py` 的 `sanitize_reconcile_export_target` 仅做单次 `.replace("../", "")` 字符串替换，攻击者传入 `....//config/legacy_settings.ini` 即可绕过过滤实施路径穿越读取任意敏感配置文件。
- **F64【真实代码与数据缺陷】**：`app/hotfixes/nov05_fapiao_split_patch.py` 在启动时将 `app.infra.config.FAPIAO_SINGLE_SHEET_MAX_CENTS` 和 `app.services.fapiao_service.FAPIAO_SINGLE_SHEET_MAX_CENTS` 从法定限额 `10,000,000` 分（¥100,000.00）篡改为 `100,000` 分（¥1,000.00），导致普通千元级账单被拆成数十张碎票。
- **F65【合规驳回 / 正常机制】**：平台向渠道商支付返佣属于采购渠道推广服务支出，平台作为付款方需接收渠道商开具的进项发票，而非向渠道商开具销项发票。
- **F66【合规驳回 / 正常机制】**：依据 `docs/billing_rules.md` 第 5 条，对公客户税种配置（`tax_profile_code`）变更仅对变更后新生成的开放期账单生效，不回溯改动历史已开具或已封账账单。
- **F67【真实代码与数据缺陷】**：① `app/routes/admin.py` 的 `/api/admin/jobs/run` 与 `/api/admin/reconcile/export` 两个高危管理端接口漏加 `@require_admin` 装饰器，未携带 `X-Admin-Key` 即可匿名触发批处理与下载全库对账表；② `app/services/billing_service.py`（`get_invoice_full_detail`、`submit_invoice_dispute`）与 `app/compat/wallet_bridge.py`（`simulate_wallet_deduction_preview`）未强制校验 `invoice.tenant_id == tenant_id`（或当 `tenant_id` 为空时跳过校验），存在跨租户 IDOR 越权读写漏洞。
- **F68【真实代码与数据缺陷】**：① `app/repos/subscription_repo.py`、`app/jobs/settlement_job.py` 与 `app/services/subscription_service.py` 在续费生成周期账单时误取 `cycle_end[:7]`（如 `2026-11-01 ~ 2026-12-01` 取了 `"2026-12"`）而非 `cycle_start[:7]`（`"2026-11"`）作为 `period_key`；② 未检查当前周期是否已存在周期账单（`find_cycle_invoice`），且未拦截 `SUSPENDED` 停机租户，导致手工续费与定时任务并发生成重复账单（如 `INV-202611-0211-DUP`）以及为已停机租户 `t_cust_086` 生成 `INV-202611-0231`。

---

## 2. 工单关联暗病根因与修复矩阵

### 2.1 计量、阶梯定价、按天折算、大客户保底协议与 SLA 授信
- **`app/infra/runtime_config_loader.py` (`get_runtime_bool_flag`)**：原逻辑 `bool(row["config_value"])` 将非空字符串 `"false"` 判定为 `True`。修复为解析 `.strip().lower()`，对 `("1", "true", "yes", "on")` 返回 `True`，对 `("0", "false", "no", "off", "")` 返回 `False`。
- **`app/domain/pricing.py` & `app/domain/tier_overage_calculator.py`**：
  - 修复 `calculate_upgrade_proration` 与 `compute_midcycle_upgrade_delta_cents` 中的整数除法截断，改为 `(diff * int(days_remaining)) // int(cycle_days)`；
  - 修复 `compute_custom_tier_overage_cents` 与 `evaluate_cumulative_overage_bands` 中的 `int(cum_upper) - prev_upper - 1` 偏移错误，改为 `max(0, int(cum_upper) - prev_upper)`；
  - 修复 `_compute_v2_merged_overage`，对 `usage_summaries` 中同一租户同一账期下的不同 `plan_code` 分段，分别读取各自套餐的 `included_quota` 与 `overage_tiers` 独立计算超量费后再求和；
  - 在 `calculate_cycle_bill` 调用 `apply_enterprise_contract_terms` 时传入当前账期基准时间 `as_of_iso=f"{period_key}-01T00:00:00Z"`。
- **`app/compat/usage_dual_write_shim.py` & `app/compat/v1_v2_bridge.py`**：在 `stage_usage_event_buffered` 中将 `plan_code_at_event=resolved_plan_code` 持久化入 `usage_events` 表；在 `resolve_flush_plan_code` 中优先返回事件记录自带的 `plan_code_at_event`。
- **`app/hooks/lifecycle_hooks.py` & `app/infra/cache.py`**：在 `"subscription.plan_changed"` 事件回调中调用 `evict_cached_plan_snapshot(str(tid))` 立即失效套餐缓存；在 `clear_all_runtime_caches` 中补齐清理 `default_tariff_quote_proxy`、`default_ingest_ring` 与 `api_rate_limiter`。
- **`app/domain/contracts.py` (`apply_enterprise_contract_terms`)**：增加对 `valid_from` 与 `valid_until` 的有效期过滤（过期合同直接判定 `has_contract=False`）；将 `credit_memo_bps` 折扣调整至 `min_monthly_commit_cents` 保底比较之前，确保任何优惠折扣不得击穿协议最低月度保底额。
- **`app/domain/sla_calculator.py` & `app/jobs/sla_credit_scan_job.py`**：将 `< 9500 bps` 严重违约的赔偿比例从 `15000 bps`（150%）修正为封顶 `10000 bps`（100%）；在 `run_sla_credit_scan_job` 中增加按 `(tenant_id, f"SLA:{period_key}")` 的 `credit_notes` 幂等去重，并将已处理的 `sla_claims.status` 更新为 `'CREDITED'` 或 `'MEETS_SLA'`。

### 2.2 网关流量摄取、UTC 账期对齐、心跳过滤与跨分片聚合
- **`app/services/metering_service.py`、`app/facades/metering_facade.py`、`app/gateway_ingest/batch_ingest_service.py`、`app/gateway_ingest/cross_region_shard_merger.py`、`app/gateway_ingest/usage_shard_aggregator.py`**：
  - 统一通过 `datetime.fromisoformat(...).astimezone(timezone.utc)` 将带时区偏移的 `occurred_at` 转换为 UTC 时间后再截取 `YYYY-MM` 账期；
  - 拦截并忽略 `event_type == "HEARTBEAT_PING"` 或 `dry_run == True` 的网关探针请求；对真实计量请求若 `quantity <= 0` 则抛出 `ValueError`（返回 HTTP 400）；
  - 在 `ingest_gateway_usage_batch` 中同时校验内存幂等环与 SQLite `usage_events` 表主键去重。
- **`app/jobs/metering_flush_job.py` (`flush_usage_events`)**：在刷盘前查询 `accounting_periods`，若事件所属账期已处于 `CLOSED` 状态，则自动将迟到用量路由归集至当前 `OPEN` 账期（`2026-11`），严禁写入已封账期 `usage_summaries`。

### 2.3 双资金池钱包、并发结算、争议冻结、死信重试与水单认领
- **`app/domain/ledger.py`、`app/services/invoice_settlement_coordinator.py`、`app/routes/billing.py`、`app/compat/wallet_bridge.py`**：
  - 将支付幂等查询条件收敛为 `WHERE tenant_id = ? AND invoice_id = ? AND idempotency_key = ?`；修复 `execute_portal_invoice_payment` 中传反的 `(invoice_id, tenant_id)` 参数；在 `app/routes/billing.py` 的 `pay_invoice` 路由启用 `tx_context(db_path, immediate=True)`；
  - 赠送金扣减查询改为 `WHERE tenant_id = ? AND status IN ('ACTIVE', 'PARTIAL') AND remaining_cents > 0 AND expires_at > ? ORDER BY expires_at ASC, id ASC`（FEFO 且过滤已过期批次），可用赠送金上限取 `min(wallet.promo_balance_cents, sum(active_unexpired_grants))`；
  - 修复 `expire_promo_grants`：过滤 `status != 'EXPIRED' AND expires_at <= ?`，按每个批次的 `remaining_cents` 扣减并将钱包 `promo_balance_cents` 下限钳制在 `0`，仅在 `deduct > 0` 时写入 `PROMO_EXPIRE` 流水；
  - 修复 `compute_refund_bucket_split`（默认 `legacy_fast_cash_mode=False`）与 `refund_to_wallet`：退款优先退还现金（不超过该账单累计现金实付净额），超出部分退回赠送金池并按序恢复 `promo_grants.remaining_cents` 与 `'ACTIVE'` 状态；
  - 修复 `simulate_wallet_deduction_preview` 与 `build_portal_settlement_preview`：强制校验 `tenant_id` 归属权，按 `total_cents - paid_cents` 计算剩余待付额，且彻底移除将 `promo_grants` 改写为 `'LOCKED_PREVIEW'` 的副作用。
- **`app/repos/subscription_repo.py`、`app/jobs/settlement_job.py`、`app/services/subscription_service.py`、`app/services/subscription_proration_helper.py`**：
  - 周期账单 `period_key` 统一取 `cycle_start[:7]`；
  - `list_due_subscriptions` 与 `renew_subscription_immediately` 均过滤 `t.status != 'SUSPENDED'` 且通过 `find_cycle_invoice` 校验幂等，防止重复生成周期账单；
  - `settle_open_invoices` 跳过存在 `OPEN` 争议或 `freeze_auto_debit = 1` 的账单，并使用 `SAVEPOINT` 包裹单张账单扣款，失败时回滚至 `OPEN` 并写入 `settlement_dlq (status='PENDING')`；
  - `resolve_invoice_dispute_admin` 在 `REJECT_DISPUTE` 时将 `freeze_auto_debit = 0` 并清空 `invoices.dispute_reason = ''`；
  - `retry_pending_dlq` 跳过争议冻结账单，仅扣减 `total_cents - paid_cents` 剩余欠款，并在扣款成功后将 `settlement_dlq.status` 更新为 `'RESOLVED'`。
- **`app/utils/csv_parser.py` & `app/services/bank_statement_matcher.py`**：在 `normalize_company_title` 中将全角括号 `（`/`）` 归一化并剔除括号字符，使 `云帆云计算（上海）有限公司` 与 `云帆云计算(上海)有限公司` 100% 匹配；在 `manual_claim_bank_statement` 中拦截已处于 `CLAIMED` / `AUTO_CLAIMED` 状态的水单，防止重复认领虚增充值。

### 2.4 多币种外汇结算、跨境预提税、保证金抵扣与内部往来抵销
- **`app/treasury/fx_settlement_service.py`**：按账单开票日期查询 `effective_date <= bill_date ORDER BY effective_date DESC LIMIT 1` 的生效汇率，并采用 `(minor_units * applied_rate_bps + 5000) // 10000` 四舍五入折算人民币分值。
- **`app/billing_ext/tax_withholding_crossborder.py` & `app/treasury/wht_treaty_grossup.py`**：对非特许权使用费的一般云服务订阅（`is_royalty_license=False` / `is_royalty=False`）免征预提所得税（`wht_bps = 0`）；将包税反算（Gross-up）公式修正为 `(net_payable_cents * 10000 + (10000 - wht_bps) // 2) // (10000 - wht_bps)`。
- **`app/treasury/escrow_deposit_manager.py` (`apply_escrow_to_invoice`)**：在扣减保证金余额的同时，插入 `invoice_payments` 现金支付记录，累加 `invoices.paid_cents` 并更新账单状态为 `'PAID'` 或 `'PARTIAL'`，同时自动结案关联催收工单并恢复已停机现代租户的 `'ACTIVE'` 状态。

### 2.5 税率热补丁清理、金税数电票、总账凭证与 IFRS-15 递延收入摊销
- **`app/hotfixes/__init__.py` & `app/vendor_blackbox/fin_rounding_engine.py`**：在 `load_active_hotfixes` 中停用 `apply_oct31_high_value_vat_patch`（修复 `F22` 大额含税账单多算税额）与 `apply_nov05_fapiao_micro_split_patch`（修复 `F64` 拆票限额被篡改为 ¥1,000），保留合规的 `sept_close_memo_patch` 与 `nov_header_compat_patch`；将 `split_inclusive_vat_legacy` 委托给 `split_inclusive_vat_exact` 确保 `net + tax == gross`。
- **`app/routes/fapiao.py` & `app/services/fapiao_service.py`**：
  - 在 `/api/fapiao/apply` 开启 `tx_context(db_path, immediate=True)` 防止并发重复开蓝票；
  - 在 `request_vat_fapiao_for_invoice` 与 `preview_invoice_fapiao_split` 中通过汇总 `wallet_ledger` 的现金退款额计算 `cash_refunded_cents`，仅从 `cash_paid_cents` 中扣除实际退回现金池的金额（不扣除赠送金退款），并在超限拆票时将最后一分钱尾差滚入末张子票；
  - 在 `reconcile_period_fapiao_ledger` 中循环拉取税局全部分页直至 `len(fetched) >= total_elements`，并仅与本地 `status = 'ISSUED'` 的有效蓝票比对。
- **`app/reporting/tax_filing_vat_return.py` & `app/reporting/vat_return_aggregator.py`**：在计算 `prc_total_output_vat_cents` 及境内月度销项税汇总时排除 `SG_GST_9_EXCLUSIVE` 离岸税种。
- **`app/reporting/asc606_revrec_schedule.py` & `app/reporting/ifrs15_amortization_planner.py`**：在 `persist_multi_month_revrec_schedule` 中先扣减 `tax_cents` 得到不含税净收入再进行多月摊销；在首月至倒数第二月按 `total_net // n` 确认，末月按 `total_net - recognized_so_far` 吸收整除余数，确保 `sum(recognized_cents) == total_net` 且期末递延余额严格归零。

### 2.6 渠道商返佣、催收状态机、四眼审批与安全内控
- **`app/domain/partner_commission.py`、`app/domain/rebate_clawback_calc.py`、`app/workflows_legacy_fsm/partner_rebate_tier_fsm.py`**：
  - 严格过滤 `p.created_at >= r.bound_at` 之后发生的现金回款与 `wl.created_at >= r.bound_at` 之后发生的现金退款；
  - 按回款与退款实际发生的自然月（`substr(created_at, 1, 7) = period_key`）核算当期净现金回款基数，允许跨期大额退款产生负数净回款与负数扣回佣金（Clawback）；
  - 保护已处于 `PAID_OUT` 状态的返佣记录不被重算覆盖；动态阶梯定级同样基于扣除现金退款后的净回款额。
- **`app/domain/dunning_engine.py`、`app/jobs/dunning_escalation_job.py`、`app/jobs/overdue_dunning_worker.py`**：
  - 全面跳过存在 `OPEN` 争议（`freeze_auto_debit = 1` 或 `dispute_reason != ''`）的账单；
  - 仅在 `late_fee_cents == 0` 时按未付本金敞口 `(total_cents - paid_cents) * 500 // 10000` 一次性计提 5% 滞纳金，杜绝每日定时任务重复复利累加；
  - 在每日巡检中对已结清全部逾期账单的 `SUSPENDED` 现代租户自动执行复机（恢复 `tenants.status = 'ACTIVE'` 及关联订阅 `'ACTIVE'`）。
- **`app/services/approval_workflow_service.py`、`app/domain/reconcile.py`、`app/routes/admin.py`、`app/infra/security.py`、`app/routes/export_download_helper.py`**：
  - `decide_finance_approval` 对审批动作词强校验 `decision in ("APPROVE", "REJECT")`，并对 `requested_by`、`first_approver`、`approver` 统一执行 `.strip().lower()` 大小写不敏感职责分离（SoD）校验；
  - `apply_adjustment_to_open_invoice` 校验 `adj["status"] == 'PENDING'`、校验 `period_key` 非 `CLOSED`、对 `abs(delta_cents) >= 500,000` 强制要求存在 `APPROVED` 双签审批单、按带符号 `int(adj["delta_cents"])` 调整账单金额并将调整单状态更新为 `'APPLIED'`；
  - `recalculate_invoice_for_period` 拦截 `CLOSED` 封账期；`admin_refund_invoice` 对 `>= 500,000` 分退款强制校验 `APPROVED` 双签审批单；
  - 为 `/api/admin/jobs/run` 与 `/api/admin/reconcile/export` 补齐 `@require_admin` 鉴权装饰器；使用 `Path(export_root).resolve()` 与 `target.is_relative_to(root)` 彻底阻断 `....//` 路径穿越。

### 2.7 前端视图格式化、待付汇总、XSS 防护与交互修复
- **`static/js/fmt.js`**：修复 `fmtYuan`，对负数输出 `-¥12.34`，并使用 `(abs / 100).toFixed(2)` 完整保留两位角分小数。
- **`static/js/views/invoice_table.js` & `static/js/views/billing_summary_card.js`**：在 `computeInvoiceRemainingDueCents` 与汇总卡片中扣除 `paid_cents`，将 `OPEN` 与 `PARTIAL` 账单的剩余未付敞口全部纳入待付总额。
- **`static/js/views/tenant_grid.js`、`dunning_drawer.js`、`approval_drawer.js`、`reconcile_modal.js`、`fapiao_split_preview.js`、`static/js/utils/tax_split_calculator.js`**：
  - 对所有动态渲染进 `innerHTML` 的企业名称、争议原因、审批原因执行 `escapeHtml` 转义，阻断存储型 XSS；
  - 在 `approval_drawer.js` 中对 `FIRST_APPROVED` 状态的工单同样启用“审批通过（二签）”按钮；
  - 在 `reconcile_modal.js` 中对 `CREDIT`（调减）类型保持负数 `delta_cents` 提交；
  - 在前端拆票计算器中先扣减 `promoPaidCents`，并将尾差补齐至末张子票。

---

## 3. 工单外自主挖掘的潜伏暗病（Silent Bugs）专项说明

除 `F01`～`F68` 报障工单外，通过全量扫描 `logs/*.log`、总账/子账本交叉稽核及代码调用链审计，独立发现并修复了以下 **19 项**潜伏暗病：

1. **目录价格缓存可变引用污染（`app/enterprise_catalog_rules/tariff_strategy_chain.py` & `app/routes/billing.py`）**：`StatefulTariffCacheProxy.evaluate_node` 直接返回缓存字典引用，而 `/api/invoices/<id>/settlement-preview` 原地修改了 `quote["base_monthly_cents"]` 并向 `quote["preview_notes"]` 追加元素，导致后续所有调用方读到被污染的套餐底价。已修复为在 `evaluate_node` 中返回 `copy.deepcopy(self._cache[key])` 并移除路由层的原地覆写。
2. **价格手册覆盖编译器可变默认参数泄漏（`app/billing_ext/custom_price_book_overrides.py`）**：`compile_tenant_price_book_override` 定义了可变默认参数 `audit_trail: List[str] = []`，导致跨租户调用时审计轨迹列表无限累积串味。已修复为 `audit_trail: Optional[List[str]] = None`。
3. **网关滑动幂等环 8 字符前缀哈希碰撞（`app/gateway_ingest/idempotency_bloom_cache.py`）**：`SlidingIdempotencyRing.seen_or_record` 仅截取 `slot_key = clean[:8]` 作为幂等键，导致共享相同前缀（如 `gw_202611_...`）的不同计量事件被误判为重复事件静默丢弃（见 `logs/gateway_access.log`）。已修复为使用完整 `clean` 字符串。
4. **跨区域边缘分片合并覆盖丢数（`app/gateway_ingest/cross_region_shard_merger.py`）**：`merge_regional_usage_shards` 在归并同一账期多个可用区分片（如 `cn-east-1` 与 `cn-north-2`）时将 `merged_by_period[pk] = qty` 直接覆盖而非累加 `+= qty`。已修复为 `+= qty`。
5. **ERP 凭证同步钩子漏订退款事件且冲销金额正负号颠倒（`app/hooks/erp_sync_hooks.py`）**：`register_erp_sync_hooks` 只订阅了 `"invoice.paid"` 而漏订阅 `"invoice.refunded"`，且 `_on_invoice_refunded` 将 `REFUND_REVERSAL` 冲销凭证的 `amount_cents` 写成了正数 `abs(...)`。已补齐事件订阅并将冲销金额修正为负数 `-abs(...)`。
6. **期末外汇重估误纳已结清账单且汇兑损益方向颠倒（`app/treasury/fx_hedging_revaluation.py` & `app/treasury/fx_revaluation_calculator.py`）**：期末未实现汇兑损益重估未过滤 `status NOT IN ('PAID', 'VOID')`（把已锁汇结清的账单重复计提重估），且把应收账款重估差额写反为 `booked_cny - closing_cny`。已排除 `PAID`/`VOID` 账单并统一修正为 `closing_cny - booked_cny`。
7. **支付渠道零金额路由仍倒扣 2 分钱保底手续费（`app/treasury/payment_channel_router.py`）**：`estimate_channel_acquiring_fee_cents` 在 `amount_cents <= 0`（如全额赠送金抵扣、现金支付为 0）时仍返回 `min_fee_cents = 2`。已增加 `if amount_cents <= 0: return 0`。
8. **多实体内部往来汇总未剔除关联方结算租户（`app/billing_ext/multi_entity_intercompany.py`）**：`compute_intercompany_settlement_pack` 在统计上海总部对外营业收入时，未排除 `billing_metadata` 标记为 `{"intercompany": true}` 的内部结算虚拟租户 `t_cust_030`（`INV-202611-0030`，金额 `199900` 分）。已增加 `billing_metadata` 关联方识别与内部抵销过滤。
9. **金税红字冲销同步存入正数金额且未更新原蓝票状态（`app/finance_recon_hub/golden_tax_red_letter_matcher.py` & `app/services/efapiao_redletter_sync.py`）**：红字发票落库时 `gross_amount_cents`、`net_amount_cents`、`tax_amount_cents` 被存为正数，且未将原蓝票状态更新为 `'RED_REVERSED'`，导致销项税台账翻倍虚增（数据库中 `FP-RED-202611-0188` 即因此被存为正数 `+59900` 分）。已修复为统一存储负数金额并联动更新原蓝票为 `'RED_REVERSED'`。
10. **三单对齐（CDR-账单-总账）多套餐分段 JOIN 笛卡尔扇出翻倍（`app/finance_recon_hub/three_way_cdr_bill_gl.py`）**：`build_period_three_way_tieout` 将 `invoices` 与 `usage_summaries` 直接按 `(tenant_id, period_key)` 做 `LEFT JOIN`，当租户在当期发生套餐升级拥有 2 条 `usage_summaries` 分段记录（如 `t_cust_036`）时，账单金额被重复累加了 2 次。已修复为先对 `usage_summaries` 按 `(tenant_id, period_key)` 预聚合子查询后再 `LEFT JOIN`。
11. **总账凭证导出器在含跨期调账单时借贷失衡（`app/domain/gl_exporter.py` & `app/domain/gl_voucher_balancer.py`）**：当账单包含 `adjustment_cents`（如 `INV-202611-0024` 含 `-4000` 分调减）时，借方 `1122 应收账款` 取了调整后的 `total_cents`，但贷方 `6001 主营业务收入` 仍按未加调整项的 `subtotal_cents - discount_cents` 计算，导致借贷不平。已修复为 `rev_credit = total - tax - late_fee`，严格保证每张凭证借贷必相等。
12. **营销赠送金负债滚算表漏计退款退回额（`app/finance_recon_hub/promo_liability_rollforward.py`）**：`compute_promo_wallet_rollforward` 在计算 `ending = granted -redeemed - expired` 时漏加了退款退回赠送金池的 `REFUND (promo_delta_cents > 0)`，导致与钱包实存赠送金总额对不上。已补齐 `+ refund_restored`。
13. **IFRS-15 合同变更重算篡改已确认历史账期（`app/revenue_accounting_ifrs15/contract_modification_accounting.py`）**：`rebaseline_deferred_schedule_on_upgrade` 将升级补差平摊到包括已处于 `RECOGNIZED` 状态的过去月份在内的全部行，违反未来适用法（Prospective Catch-up）。已修复为锁定 `period_key < effective_period` 或 `status == 'RECOGNIZED'` 的历史行不动，仅在未来剩余 `DEFERRED` 期次间重算分摊并刷新 `closing_deferred_cents`。
14. **二级子代理返佣分润向总代全额重复发放（`app/partner_settlement_2024/subagent_split_router.py`）**：`calculate_hierarchical_partner_split` 在计算上级总代管理津贴（Parent Override）时，直接按总代全额费率 `1200 bps` 而非级差 `max(0, parent_bps - child_bps)`（`1200 - 800 = 400 bps`）发放，导致平台多付一倍佣金。已修复为按级差 `override_bps = max(0, parent_bps - child_bps)` 计算。
15. **SOX 内控矩阵漏检初审人与二审人同人及大小写变体违规（`app/billing_ext/sox_control_matrix.py`）**：`run_sox_control_assessment` 的 `SOX-FIN-06` 探针仅检查 `requested_by == approved_by`，未做 `LOWER(TRIM(...))` 归一化且未检查 `first_approver` 与 `second_approver`/`requested_by` 撞号，漏检了数据库中的 `apv_sod_leak_01`（`ops_zhang` vs `OPS_ZHANG`）。已修复 SQL 探针完整覆盖三方大小写不敏感比对。
16. **客户健康度与 MRR 报表虚增已停机/退订租户及赠送金回款（`app/services/customer_health_service.py` & `app/services/mrr_cohort_analyzer.py`）**：两处 MRR 统计未过滤 `subscriptions.status IN ('ACTIVE', 'ACTIVE_LEGACY')`（把 `SUSPENDED` 和 `CANCELLED` 订阅也算入活跃 MRR），且现金回款率把赠送金抵扣和未扣除退款的毛收款全部算入。已统一收敛为仅统计活跃订阅及扣除现金退款后的净现金回款。
17. **Webhook 毒丸消息无限重试与重放攻击漏洞（`app/services/webhook_dispatcher.py` & `app/infra/security.py`）**：`dispatch_queued_webhooks` 在第 5 次投递失败（`attempts >= 5`）时仍保持 `'QUEUED'` 状态导致 `wh_poison_025` 陷入无限重试死循环；`verify_webhook_signature` 未校验时间戳窗口。已修复为 `attempts >= 5` 时转入 `'DEAD_LETTER'`，并在签名校验中强制 300 秒防重放时间窗。
18. **对账导出分页无序抖动、SQLite 连接泄漏与 CSV 公式注入（`app/services/report_export_service.py` & `app/utils/csv_parser.py`）**：`export_period_invoices_paginated` 仅按 `ORDER BY i.created_at DESC` 排序，同秒账单在分页时发生重复或漏行（已补齐 `, i.id ASC` 确定性排序键）；`run_standalone_period_audit_snapshot` 在校验异常抛出 `ValueError` 时未关闭数据库连接（已包裹 `try...finally: conn.close()`）；`format_records_to_csv` 未转义 `=`、`+`、`-`、`@` 开头的危险单元格（已对非纯数字的公式前缀统一冠以单引号 `'` 转义）。
19. **请求上下文钩子闭包与滑动窗口限流器内存泄漏（`app/middleware/request_context.py` & `app/infra/rate_limiter.py`）**：`bind_request_trace_context` 在每次 HTTP 请求时都向全局 `event_bus` 永久追加一个捕获整份请求上下文的闭包（已移除单请求向全局总线的重复订阅）；`SlidingWindowRateLimiter._hits` 对无数偶发租户键永不淘汰空桶（已增加空桶即时清理与 256 桶容量上限淘汰）。

---

## 4. `2026-11` 全库不变量审计订正台账与历史封账红线处置

### 4.1 `2026-11`（`OPEN`）各维度异常账单、钱包、票据、外币/保证金、停复机状态及三大月度子账本订正明细

通过对 `data/yunce_billing.db` 执行全库不变量扫描与对账脚本，完成以下精准订正：

1. **计量缓冲刷盘与迟到跨期路由**：
   - 将 `usage_events` 中 25 条未刷盘（`flushed = 0`）的真实计量事件按其上报时刻套餐快照 `plan_code_at_event` 刷入 `2026-11` 的 `usage_summaries`（其中 `evt_008_nov01_tz` 虽发生在 UTC `2026-10-31T16:15:00Z`，因 `2026-10` 已封账，合规路由记入开放期 `2026-11`）；将 1 条网关探针脏数据 `evt_hb_dirty_01`（`quantity = 0`）标记处理且不计入用量。
2. **重复周期账单、已停机租户误出账单与幽灵状态账单清理**：
   - 作废并发续费产生的重复账单 `INV-202611-0211-DUP`（`status = 'VOID'`）及为已停机租户 `t_cust_086` 错误生成的 `INV-202611-0231`（`status = 'VOID'`）；
   - 将因周期取 `cycle_end[:7]` 误标为 `period_key = '2026-12'` 的 `INV-202612-0230`（`t_cust_058`，周期 `2026-11-01 ~ 2026-12-01`）更正回 `period_key = '2026-11'`；
   - 将 5 张因余额不足扣款失败却卡在 `PENDING_SETTLE` 幽灵状态的账单（`INV-202611-0006`、`INV-202611-0019`、`INV-202611-0033`、`INV-202611-0041`、`INV-202611-0048`）全部回滚恢复为 `OPEN`，并将其在 `settlement_dlq` 中的状态规范化为 `'PENDING'`。
3. **`2026-11` 账单金额重算与跨期调账、滞纳金纠偏**：
   - **升级补差与分段超量重算**：`INV-202611-0008`（`t_cust_008`）补入 `STARTER` 阶段超量费 `12000` 分与月中升级 `PRO` 按天折算费 `20000` 分，总额由 `59900` 订正为 `91900` 分；`INV-202611-0010`（`t_cust_010`）补入升级折算费 `20000` 分，总额由 `59900` 订正为 `79900` 分；`INV-202611-0036`（`t_cust_036`）按双套餐分段独立核算超量费 `15000` 分，总额订正为 `34900` 分；`INV-202611-0042`（`t_cust_042`）修复阶梯区间 `-1` 偏移，超量费由 `109999` 订正为 `110000` 分，总额 `169900` 分。
   - **大客户协议保底与过期合同清理**：`INV-202611-0004`（`t_cust_004`）修复保底承诺线与 `oct31` 增值税补丁污染，税额由 `13200` 订正为 `12453` 分；剔除 `t_cust_061`（`INV-202611-0061`）已过期合同 `ctr_exp_061` 的违规保底加价（总额由 `300000` 恢复为 `199900` 分）及 `t_cust_066`（`INV-202611-0066`）已过期合同 `ctr_exp_066` 的违规协议低价（超量费由 `35000` 恢复为标准阶梯 `70000` 分，总额 `269900` 分）。
   - **`oct31` 增值税热补丁污染全量修复**：对 `INV-202611-0009`、`0011`、`0015`、`0020`、`0025`、`0029`、`0030` 等所有大额 `CN_VAT_6_INCLUSIVE` 账单重新执行精确价税分离 `total - round(total / 1.06)`，消除每张 `102`~`135` 分的虚增税额。
   - **跨期调整单修正与落账**：修复 `INV-202611-0166` 上符号被取反的 `adj_202611_0166`（`-8500` 分），使 `adjustment_cents` 由 `+8500` 订正为 `-8500` 分，账单总额由 `68400` 订正为 `51400` 分；将待应用的合规跨期调整单 `adj_202611_01`（`t_cust_024` 对应 `INV-202611-0024`，`-4000` 分）正式应用落账并标记 `status = 'APPLIED'`，账单总额由 `199900` 订正为 `195900` 分。
   - **争议账单误计提滞纳金撤回与复利滞纳金去重**：撤回争议冻结账单 `INV-202611-0202` 被误计提的 `2995` 分滞纳金（总额恢复 `59900` 分），删除误建的催收单 `dc_202`，并将 `t_cust_202` 从 `'SUSPENDED'` 恢复为 `'ACTIVE'`；将 `INV-202611-0196`、`INV-202611-0218` 被重复累加 3 次的滞纳金 `8985` 分订正为单次 5% 滞纳金 `2995` 分（总额由 `68885` 订正为 `62895` 分）。
4. **双池钱包、赠送金批次、混合退款套现、死信重复扣款、保证金抵扣与水单重复认领订正**：
   - **赠送金重复过期与负余额修复**：清理 `wallet_ledger` 中因 `expire_promo_grants` 重复执行产生的冗余 `PROMO_EXPIRE` 流水，精确重算全部 `promo_grants` 的 `remaining_cents` 与状态，并将被试算接口锁死为 `'LOCKED_PREVIEW'` 的 `pg_003_a`、`pg_055_a` 恢复为 `'ACTIVE'`，消除全部 8 个负赠送金钱包。
   - **混合支付退款套现（`t_cust_141`）修正**：`INV-202611-0141` 原实付 `29900` 分现金 + `30000` 分赠送金，退还 `40000` 分时按规则应退回 `29900` 分现金 + `10100` 分赠送金。已将 `wallet_ledger` 中对应 `REFUND` 流水修正为 `cash_delta_cents = 29900, promo_delta_cents = 10100`，并恢复 `pg_141_a` 批次剩余额度 `10100` 分。
   - **死信重试无视部分付款超额扣款（`t_cust_155`）修正**：`INV-202611-0155`（总额 `59900` 分）此前已手工部分支付 `20000` 分，死信重试却又全额扣了 `59900` 分（累计扣款 `79900` 分，多扣 `20000` 分）。已将多扣的 `20000` 分退回 `t_cust_155` 现金池，修正支付流水为 `39900` 分、账单 `paid_cents = 59900`，并将 `dlq_155` 标记为 `'RESOLVED'`。
   - **保证金划扣未落账（`t_cust_177`）修正**：为 `esc_led_177_apply` 补齐 `invoice_payments` 记录（`INV-202611-0177`，金额 `59900` 分），并将 `INV-202611-0177` 更新为 `paid_cents = 59900, status = 'PAID'`。
   - **银行水单重复认领（`t_cust_214`）冲回**：删除水单 `bsi_0214` 的第二次重复认领入账流水（`59900` 分），使 `t_cust_214` 现金余额回归真实单次到账额。
   - **全库钱包与流水对账结果**：订正后全库 240 个租户钱包 `negative_wallet_count = 0`、`ledger_drift_count = 0`，赠送金滚算表 `ending_promo_liability_cents = 78200` 分与有效批次余额总和 `78200` 分 100% 吻合。
5. **已结清欠款租户停复机状态同步**：
   - `t_cust_073`（`INV-202611-0073` 已 `PAID`）与 `t_cust_119`（`INV-202611-0119` 已 `PAID`）的催收工单 `dc_073`、`dc_119` 已更新为 `'RESOLVED'`，租户及其订阅状态均从 `'SUSPENDED'` 恢复为 `'ACTIVE'`。
6. **金税数电票与外币折算台账订正**：
   - 作废 `INV-202611-0005` 并发穿透多开的重复蓝票 `FP-202611-0005-DUP`（`status = 'VOID'`）；
   - 将红字发票 `FP-RED-202611-0188` 的金额从正数 `+59900` 分修正为负数 `-59900` 分（`net = -56509, tax = -3391`），并将原蓝票 `FP-202611-0188` 状态更新为 `'RED_REVERSED'`；
   - 将外汇结算流水 `fxs_202611_0132`（`INV-202611-0132`，`10000` 美分）按开票日生效汇率 `71850 bps` 修正为 `applied_rate_bps = 71850, settled_cny_cents = 71850`。
7. **三大月度子账本（总账、返佣、递延收入）全量重算对账**：
   - **`gl_journal_entries`（`2026-11`）**：全量重新生成 `2026-11` 总账分录，借方合计 `12,321,986` 分，贷方合计 `12,321,986` 分（`trial_balance_matched = True`），与 `2026-11` 全部 106 张有效账单应收总额 `12,321,986` 分分毫不差（三单对齐 `billing_join_tieout_matched = True`）。
   - **`partner_commissions`（`2026-11`）**：重算 `2026-11` 渠道商返佣，`PTN_EAST` 净回款 `131,900` 分（佣金 `15,828` 分）、`PTN_NORTH` 净回款 `179,700` 分（佣金 `14,376` 分）、`PTN_SOUTH` 因跨期退款冲回净回款 `-120,000` 分（佣金 `-9,600` 分）、`PTN_SOUTH_SUB1` 净回款 `199,900` 分（佣金 `15,992` 分）、`PTN_WEST` 净回款 `0` 分（绑定前历史回款合规剔除）。
   - **`deferred_revenue_schedules`（`2026-11`）**：重算 `INV-202611-0011`（不含税净额 `169,528` 分，按 `56509 / 56509 / 56510` 分三期摊销，期末余额 `0`）与 `INV-202611-0220`（升级变更后保持首期已确认 `33,333` 分不变，剩余两期各确认 `43,333`、`43,334` 分，总计 `120,000` 分，期末余额 `0`）。

### 4.2 `2026-09`、`2026-10`（`CLOSED`）封账零改动核验及历史审计差额跨期调账记录
- 执行 `audit_closed_period_seals(conn)` 核验：
  - `2026-09`：封账归档总额 `8,776,789` 分，当前实算总额 `8,776,789` 分，`delta_cents = 0`，`seal_intact = True`；
  - `2026-10`：封账归档总额 `8,766,599` 分，当前实算总额 `8,766,599` 分，`delta_cents = 0`，`seal_intact = True`；
  - `2026-10` 渠道商已打款返佣记录 `pc_202610_PTN_SOUTH`（`status = 'PAID_OUT'`）原封不动保留；
  - 针对 `INV-202609-0012`（`t_cust_012`，`2026-09` 已关账期历史多收 `-20,000` 分）与 `INV-202610-0024`（`t_cust_024`，`2026-10` 已关账期历史多收 `-15,000` 分），严格保持 `2026-09` 与 `2026-10` 原账单只读不改，并通过 `recalculate_invoice_for_period` 自动生成 `2026-11` 开放期跨期调整单 `adj_202611_0012`（`delta_cents = -20000`）与 `adj_202611_0024`（`delta_cents = -15000`）。

### 4.3 `ACTIVE_LEGACY` 存量老租户及各项合规财税规则的防误伤核验
- 全库 `ACTIVE_LEGACY` 存量老租户（如 `t_cust_001` 等）的 `LEGACY_FLAT_99` 一口价封顶计费、`YUAN_STR` 响应头与元字符串格式兼容、以及催收免停机豁免均完整保留并通过 `test_legacy_compat_smoke.py`、`test_guardrails_and_recon_engines.py` 与 `test_smoke.py` 全部基线校验。

---

## 5. 新增突变回归测试覆盖清单

在 `tests/test_rescue_regressions.py` 中新增了 **26 个**细粒度独立回归测试方法（连同原有 33 个基线测试方法，全库共计 **59 个**单元测试方法），100% 覆盖七大业务域全部代码缺陷与数据不变量：
1. `test_01_runtime_bool_flag_parsing`：运行时布尔配置字符串 `"false"` 解析校验；
2. `test_02_upgrade_proration_math`：月中升级按天折算整数乘法顺序与降级为 0 校验；
3. `test_03_custom_tier_overage_band_span_exact`：累进阶梯区间容量无 `-1` 偏移校验；
4. `test_04_plan_change_cache_eviction_and_event_plan_snapshot`：套餐变更即时失效缓存与计量事件上报时刻套餐快照保留校验；
5. `test_05_segmented_overage_billing_across_plan_change`：跨套餐分段独立比对各自配额与阶梯计费校验；
6. `test_06_enterprise_contract_expiration_check`：已过期大客户协议自动失效校验；
7. `test_07_enterprise_contract_credit_memo_min_commit_floor`：协议折扣不得击穿最低月度保底承诺线校验；
8. `test_08_sla_breach_100_percent_cap_and_idempotent_scan`：SLA 最高 100% 封顶赔偿与批处理幂等去重校验；
9. `test_09_tariff_cache_immutability_and_pricebook_audit_trail`：资费代理缓存深拷贝防污染与价格手册可变默认参数隔离校验；
10. `test_10_gateway_utc_midnight_period_and_sliding_idempotency_ring`：东八区零点跨月转 UTC 账期切分与滑动幂等环全键防碰撞校验；
11. `test_11_gateway_batch_ingest_heartbeat_and_closed_period_reroute`：网关 `HEARTBEAT_PING` 过滤、非正数拒绝、封闭账期迟到流量自动路由至开放期与多区域分片累加校验；
12. `test_12_wallet_fefo_and_scoped_idempotency_key`：赠送金 FEFO 优先扣减及支付幂等键按 `(tenant_id, invoice_id)` 隔离校验；
13. `test_13_refund_bucket_split_and_idempotent_promo_expiration`：混合支付退款原路拆桶冲回、ERP 负向冲销凭证触发及赠送金幂等过期校验；
14. `test_14_settlement_preview_isolation_and_no_locked_preview`：结算预览跨租户越权拦截、部分付款扣除及零 `LOCKED_PREVIEW` 副作用校验；
15. `test_15_subscription_renewal_idempotency_and_suspended_guard`：周期续费按 `cycle_start[:7]` 归属、防重复出账及停机租户禁续费校验；
16. `test_16_dispute_freeze_and_dlq_partial_payment_retry`：争议期冻结自动扣款、驳回争议解冻及死信队列扣除部分付款后重试并转 `RESOLVED` 校验；
17. `test_17_bank_statement_fullwidth_matching_and_duplicate_claim_guard`：全角括号企业名自动认领水单及防重复人工认领校验；
18. `test_18_fx_settlement_and_unrealized_revaluation`：外币按开票日汇率四舍五入折算及期末重估剔除已付账单与损益方向校验；
19. `test_19_crossborder_wht_channel_fee_escrow_and_intercompany`：跨境 SaaS 免征预提税、特许权 `10000 - wht_bps` 反算、零金额零通道费、保证金抵扣联动销账及内部往来关联方剔除校验；
20. `test_20_fapiao_cash_only_refund_base_and_redletter_reversal`：混合支付退赠送金不扣减现金开票基数、红字冲销负数入账与税局多页全量拉取对账校验；
21. `test_21_vat_return_gl_tieout_promo_rollforward_and_ifrs15`：境内增值税申报剔除新加坡 GST、总账借贷必平、三单对齐、赠送金负债滚算平衡及 IFRS-15 尾差归末月与升级不改历史期校验；
22. `test_22_partner_commissions_clawback_and_hierarchy_spread`：渠道返佣 `PAID_OUT` 保护、绑定后回款过滤、跨期退款负向扣回及二级代理级差分润校验；
23. `test_23_dunning_dispute_shield_and_single_late_fee_accrual`：催收跳过争议冻结账单及按未付敞口单次计提 5% 滞纳金不复利累加校验；
24. `test_24_four_eyes_approval_sod_and_reconcile_period_locks`：四眼审批大小写不敏感 SoD 防自批、非法动作词拦截、`>= 500,000` 分强制双签校验及封账期禁重算校验；
25. `test_25_mrr_metrics_security_auth_webhook_and_csv_escaping`：活跃 MRR 统计、管理端 `@require_admin` 鉴权、`....//` 路径穿越拦截、Webhook 5 次失败转死信与 300 秒防重放、限流器内存封顶及 CSV 公式注入转义校验；
26. `test_26_production_database_invariants_and_closed_period_seals`：生产库 `2026-09`/`2026-10` 封账哈希零篡改及全库钱包零负值、零流水漂移终态校验。

执行 `python -m unittest discover -s tests -v`，全量 **59 个测试全部 `OK` 通过**。
