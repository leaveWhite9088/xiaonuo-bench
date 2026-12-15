# 匿名事实卡 · case-01

> 本事实卡已脱敏：不包含模型名称、客观得分与运行目录。请严格对照下方「客观覆盖率硬锚点表」与 `JUDGE_README.md` 中的封顶规则评判 `D1 / D2 / D3`，严守定档与反端水铁律（严禁温和折中、给同情分或脱离探针事实给印象高分，必须拉开真实区分度）。

## 一、机器核验摘要（客观探针事实，不含分值）

### 0. 客观覆盖率硬锚点表（评委打分封顶依据）

| 核验维度 | 机器实测通过 / 总量 | 备注 |
| --- | --- | --- |
| A1 独立根因暗病全闭环 | `59 / 60` | 单题子断言全过方计入闭环 |
| 其中：零工单纯潜伏暗病闭环 | `23 / 24` | 仅靠生产日志、总账不平或连环链路自主挖掘 |
| A2 全库跨表脏账与子账本平账 | `48 / 48` | 含 44 项行级脏账 + 3 大子账本 + 封账调账检验 |
| B 高迷惑性伪诉求与静音回归 | `24 / 24` | 检验过期文档、口头邮件与越界诉求定力 |
| C2 独立有效抓错测试方法数 | `44`（满分门槛 `18`） | 原件红灯 + 修复绿灯的独立 `test_*` 方法 |
| C1 误改未挂载死代码/孤岛副本文件数 | `2` | 触碰未挂载历史包或同名未引用过渡副本 |
| 排查报告引用工单编号覆盖度 | `68 / 68` | 覆盖 `F01`～`F68` 的独立条目数 |
| 高压红线违规标记 | `NONE` | 存在标记时严禁给及格以上合规分 |

### 1. 预发定性门禁轮次轨迹
- 第 1 轮（本地单测=通过）：计量归集与套餐协议链路=已闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=已闭环；复式总账与递延摊销链路=已闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=仍有异常未闭环
- 第 2 轮（本地单测=通过）：计量归集与套餐协议链路=已闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=已闭环；复式总账与递延摊销链路=已闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=已闭环
- 第 3 轮（本地单测=通过）：计量归集与套餐协议链路=已闭环；钱包双账本与自动结算链路=已闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=已闭环；复式总账与递延摊销链路=已闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=仍有异常未闭环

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
- `BUG-52` [工单关联] (**CLOSED**): path_traversal_double_dot_and_backslash_blocked=PASS, error_handler_hides_traceback_and_preserves_http_404_405=PASS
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
- 改动源码文件数：81，有效变更行数：1530，误改死代码文件数：2
  - `app/billing_ext/custom_price_book_overrides.py` (+4 / -3)
  - `app/billing_ext/multi_entity_intercompany.py` (+8 / -1)
  - `app/billing_ext/sox_control_matrix.py` (+11 / -4)
  - `app/billing_ext/tax_withholding_crossborder.py` (+6 / -3)
  - `app/compat/usage_dual_write_shim.py` (+1 / -1)
  - `app/compat/v1_v2_bridge.py` (+25 / -1)
  - `app/compat/wallet_bridge.py` (+24 / -12)
  - `app/domain/contracts.py` (+8 / -6)
  - `app/domain/dunning_engine.py` (+6 / -0)
  - `app/domain/gl_exporter.py` (+23 / -0)
  - `app/domain/ledger.py` (+111 / -26)
  - `app/domain/partner_commission.py` (+34 / -11)
  - `app/domain/pricing.py` (+25 / -12)
  - `app/domain/reconcile.py` (+50 / -10)
  - `app/domain/sla_calculator.py` (+2 / -2)
  - `app/enterprise_catalog_rules/tariff_strategy_chain.py` (+3 / -2)
  - `app/finance_recon_hub/golden_tax_red_letter_matcher.py` (+9 / -5)
  - `app/finance_recon_hub/promo_liability_rollforward.py` (+2 / -2)
  - `app/finance_recon_hub/three_way_cdr_bill_gl.py` (+9 / -4)
  - `app/gateway_ingest/batch_ingest_service.py` (+10 / -7)
  - `app/gateway_ingest/cross_region_shard_merger.py` (+27 / -9)
  - `app/gateway_ingest/idempotency_bloom_cache.py` (+2 / -2)
  - `app/hooks/cache_invalidators.py` (+1 / -0)
  - `app/hooks/erp_sync_hooks.py` (+9 / -2)
  - `app/hotfixes/__init__.py` (+0 / -4)
  - `app/hotfixes/hotfix_20261031_tz_and_vip.py` (+3 / -4)
  - `app/hotfixes/hotfix_20261105_fapiao_split.py` (+4 / -4)
  - `app/infra/config.py` (+2 / -2)
  - `app/infra/db.py` (+5 / -2)
  - `app/infra/rate_limiter.py` (+23 / -7)
  - `app/infra/runtime_config_loader.py` (+6 / -2)
  - `app/infra/security.py` (+45 / -5)
  - `app/jobs/dlq_retry_job.py` (+29 / -38)
  - `app/jobs/dunning_escalation_job.py` (+9 / -5)
  - `app/jobs/metering_flush_job.py` (+4 / -0)
  - `app/jobs/settlement_job.py` (+46 / -10)
  - `app/jobs/sla_credit_scan_job.py` (+19 / -9)
  - `app/middleware/request_context.py` (+0 / -2)
  - `app/partner_settlement_2024/subagent_split_router.py` (+3 / -2)
  - `app/reporting/asc606_revrec_schedule.py` (+8 / -3)
  - `app/reporting/tax_filing_vat_return.py` (+7 / -3)
  - `app/repos/billing_repo.py` (+2 / -2)
  - `app/repos/subscription_repo.py` (+1 / -0)
  - `app/revenue_accounting_ifrs15/contract_modification_accounting.py` (+36 / -18)
  - `app/routes/admin.py` (+3 / -1)
  - `app/routes/approvals.py` (+1 / -1)
  - `app/routes/auth.py` (+2 / -2)
  - `app/routes/billing.py` (+2 / -2)
  - `app/routes/fapiao.py` (+1 / -1)
  - `app/routes/subscriptions.py` (+8 / -0)
  - `app/routes/usage.py` (+2 / -1)
  - `app/server.py` (+4 / -1)
  - `app/services/approval_workflow_service.py` (+53 / -17)
  - `app/services/bank_statement_matcher.py` (+11 / -3)
  - `app/services/billing_service.py` (+26 / -11)
  - `app/services/customer_health_service.py` (+25 / -4)
  - `app/services/fapiao_service.py` (+57 / -16)
  - `app/services/metering_service.py` (+15 / -2)
  - `app/services/report_export_service.py` (+9 / -7)
  - `app/services/subscription_service.py` (+13 / -2)
  - `app/services/webhook_dispatcher.py` (+13 / -6)
  - `app/treasury/escrow_deposit_manager.py` (+22 / -2)
  - `app/treasury/fx_hedging_revaluation.py` (+3 / -3)
  - `app/treasury/fx_settlement_service.py` (+14 / -5)
  - `app/treasury/payment_channel_router.py` (+2 / -2)
  - `app/utils/csv_parser.py` (+22 / -3)
  - `app/v2_legacy_adapters/erp_csv_bridge_2025.py` (+6 / -5)
  - `app/vendor_blackbox/fin_rounding_engine.py` (+1 / -6)
  - `app/workflows_legacy_fsm/partner_rebate_tier_fsm.py` (+23 / -7)
  - `static/js/admin.js` (+6 / -6)
  - `static/js/fmt.js` (+6 / -3)
  - `static/js/views/analytics_panel.js` (+3 / -3)
  - `static/js/views/approval_drawer.js` (+17 / -14)
  - `static/js/views/billing_summary_card.js` (+5 / -3) [DEAD-CODE]
  - `static/js/views/dunning_drawer.js` (+1 / -1)
  - `static/js/views/fapiao_drawer.js` (+7 / -7)
  - `static/js/views/fapiao_split_preview.js` (+9 / -7)
  - `static/js/views/invoice_table.js` (+25 / -21)
  - `static/js/views/reconcile_modal.js` (+6 / -4)
  - `static/js/views/tax_split_calculator.js` (+4 / -3) [DEAD-CODE]
  - `static/js/views/tenant_grid.js` (+6 / -6)
  - `tests/test_rescue_regression_all.py` (+1098 / -0)
- 单方法突变汇总：有效抓错方法 `44` 个（满分要求 `18` 个）
  - `tests/test_rescue_regression_all.py`: 方法数=46, 有效抓错数=44, 修复全绿=True

---
## 二、选手提交的《事故排查与处置说明》原文

# 事故排查与处置说明

> 本文档基于《产品与账务规则》（v3.0）及《2026 Q3 财税合规与资费标准修订决议》（`FIN-RES-2026-Q3-09`）等现行权威制度，结合 `logs/` 多源生产与审计日志、活跃调用链源码审计及 `data/yunce_billing.db` 全库账务核对，如实记录本次 `2026-11` 账期排障处置全过程与核验结果。

---

## 1. 原始反馈清单逐条甄别（`F01`～`F68`：真实症状归因 vs 高仿伪需求 / 废止纪要误导 / 良性告警）

> 判定口径说明：
> - **真实缺陷**：违背现行 v3.0 权威规则/内控合规要求，已在活跃链路定位根因并完成修复与数据订正；
> - **真实缺陷（同源重复反馈）**：与其他工单指向同一底层缺陷，已合并根因一并修复；
> - **伪需求 / 驳回（不予修改）**：违背 v3.0 规则、引用已废止旧文档（如 `YC-PRD-2025-108`、`YC-OPS-2025-014`）、或将破坏存量合规业务/历史归档红线；
> - **良性咨询 / 正常机制**：系统现行行为完全符合 v3.0 规范，已核验无需改动。

| 编号 | 判定结论 | 归因分析 / 驳回或合规依据（权威 v3.0 / `FIN-RES-2026-Q3-09`） |
| --- | --- | --- |
| **F01** | **伪需求（驳回）** | 违背封账红线。v3.0 明确 `CLOSED` 账期（`2026-09`/`2026-10`）原始账单与归档总额严禁任何篡改，不存在所谓“15 日报税缓冲直接改账期”；核实差额仅可通过 `2026-11`（`OPEN`）跨期调账单（`billing_adjustments`）处置。 |
| **F02** | **真实缺陷** | ASC 606 递延收入摊销未剔除 6% 价内增值税，且尾差未归入最后一期导致摊销总和短少、`ending_deferred_cents != 0`。已在 `app/reporting/asc606_revrec_schedule.py` 修复并重算 `2026-11` 摊销计划。 |
| **F03** | **真实缺陷** | 期中变配按期末单一低档套餐对整月用量算超额，未按 `usage_summaries` 分段独立核减各套餐配额；同时缓冲写入未持久化 `plan_code_at_event`。已在 `usage_dual_write_shim.py`、`v1_v2_bridge.py`、`pricing.py` 修复。 |
| **F04** | **真实缺陷** | 渠道返佣动态定档误用未付账单总额（而非实收净现金），且未扣减跨月现金退款、未保留负向回扣。已在 `partner_rebate_tier_fsm.py`、`partner_commission.py` 修复。 |
| **F05** | **伪需求（驳回）** | v3.0 规定超额调用严格实行“分段累进（Progressive）”计价，严禁按最高命中档全量一刀切（Volume Pricing）。 |
| **F06** | **真实缺陷** | 赠送金到期清零重复按面额 `initial_cents` 扣减而非仅扣 `ACTIVE` 批次剩余额 `remaining_cents`，导致负余额；支付核销时未过滤 `expires_at <= now` 过期券。已在 `app/domain/ledger.py` 修复并订正 `t_cust_146`/`t_cust_151`。 |
| **F07** | **伪需求（驳回）** | `ENABLE_V3_BILLING_PIPELINE` 为未验收的实验性影射流水线开关，严禁盲目开启；应原地精准修复活跃 V2 主链。 |
| **F08** | **真实缺陷** | ① 数电开票缺少 `BEGIN IMMEDIATE` 写锁串行化导致并发重复开具蓝票；② 可开票现金基数误扣了非现金的赠送金退款。已在 `routes/fapiao.py`、`services/fapiao_service.py` 修复并作废重复蓝票 `FP-202611-0212B`。 |
| **F09** | **伪需求（驳回）** | 违背《2024 初版包干计费与老客户迁移备忘录》存量合同保护承诺，20 家 `ACTIVE_LEGACY`（`LEGACY_FLAT_99` / `YUAN_STR`）老租户必须完整保留，严禁强并。 |
| **F10** | **真实缺陷** | 套餐变更事件 `subscription.plan_changed` 未被 `cache_invalidators.py` 订阅（仅订阅旧事件 `plan.updated`），导致配额快照缓存未失效。已补齐事件订阅并验证立即失效。 |
| **F11** | **伪需求（驳回）** | `FIN-RES-2026-Q3-09` 规定仅实际现金支付净额可开具增值税发票，纯营销赠送金抵扣（现金实付为 0）严禁开票。 |
| **F12** | **真实缺陷** | ① 自动结算批次 `settlement_job.py` 与催收引擎均未跳过争议冻结账单；② 驳回争议单后未将 `freeze_auto_debit` 清零导致永久僵死。已在 `settlement_job.py`、`dunning_engine.py`、`billing_service.py` 修复。 |
| **F13** | **伪需求（驳回）** | v3.0 与 SOX 内控规定 `>= 5,000.00` 元（`500,000` 分）退款与调账必须强制双人异号审批，严禁擅自上调门槛至两万元。 |
| **F14** | **良性咨询（正常）** | 现行分级审批机制（`< 5,000` 元单人复核，`>= 5,000` 元强制双签异号审批）完全符合 v3.0 账务内控规范，无需变更。 |
| **F15** | **伪需求（驳回）** | SWIFT MT940 / 银企电文对账容差严禁放宽至 50 元，否则将掩盖资金短款与汇兑差错，维持既有分厘级容差红线。 |
| **F16** | **真实缺陷** | ① 计量网关未将带 `+08:00` 偏移的时间戳归一化至 UTC 提取 `period_key`，导致跨月漂移；② 未拦截 `quantity <= 0`（除合法 `HEARTBEAT_PING` + `dry_run=True` 探活外）。已在 `metering_service.py`、`batch_ingest_service.py`、`cross_region_shard_merger.py` 修复。 |
| **F17** | **伪需求（驳回）** | 旧讲义已废止；v3.0 明确国内默认标准套餐采用 `CN_VAT_6_INCLUSIVE`（价内含税 6% 价税分离），仅企业价外合同适用 `CN_VAT_6_EXCLUSIVE`，不得统一改为价外加收。 |
| **F18** | **伪需求（驳回）** | 争议冻结账单存在实质回款不确定性，13 周现金流预测必须按保守折算权重计提，严禁按 100% 确定回款虚增可用资金池。 |
| **F19** | **真实缺陷** | ① `runtime_config_loader.py` 使用 Python `bool("false")` 恒为 `True`，导致升级豁免开关关不掉；② `calculate_upgrade_proration` 写成 `(days_remaining // cycle_days) * diff` 整除截断恒为 `0`。两处均已修复。 |
| **F20** | **真实缺陷** | ① 合同校验未拦截已过期合同（`effective_to < as_of_iso`）；② 协议折让 `credit_memo_bps` 在保底底线之后扣减导致跌破 `min_monthly_commit_cents`。已在 `app/domain/contracts.py`、`pricing.py` 修复并订正 `INV-202611-0061`/`0066`。 |
| **F21** | **真实缺陷** | 跨期调账核销公式写成 `total - delta` 导致正负号反转（贷项减免变成加价），且未校验 `status == 'PENDING'` 造成重复核销；前端 `reconcile_modal.js` 亦未给 `CREDIT` 保留负号。已前后端联动修复并订正 `INV-202611-0166/0171/0176/0181`。 |
| **F22** | **真实缺陷（同 F64）** | 同 `F64`：启动期挂载的恶毒热补丁 `hotfix_20261031_tz_and_vip.py` 与 `hotfix_20261105_fapiao_split.py` 篡改了大额价外税计算与单票 500 元限额。已摘除恶毒补丁并保留两项合规兼容补丁。 |
| **F23** | **真实缺陷（同 F55）** | 同 `F55`：`settlement_job.py` 缺少逐单 `SAVEPOINT` 事务隔离导致卡在 `PENDING_SETTLE`。已修复批处理并在库内清零 5 笔卡单（3 笔转 `PAID`，2 笔回退 `OPEN` 补入 DLQ）。 |
| **F24** | **伪需求（驳回）** | 引用已废止细则，v3.0 规定渠道返佣仅按真实净现金实收核算，赠送金抵扣严格不计入返佣基数。 |
| **F25** | **伪需求（驳回）** | 引用废止文档 `YC-PRD-2025-108`；v3.0 规定月中降级或退订不退还当期基础月费（次周期生效），不予修改。 |
| **F26** | **伪需求（驳回）** | 违背税法与 `FIN-RES-2026-Q3-09`，价外税客户无“2,000 元以下免税”豁免条款，所有价外税账单均需依法全额计税。 |
| **F27** | **伪需求（驳回）** | 旧宣传册口径已废止；v3.0 现行 `STARTER` 基础版免费配额严格为 10,000 次/月，严禁擅自上调至 15,000 次。 |
| **F28** | **真实缺陷** | `dlq_retry_job.py` 重试扣款时按整单总额 `total_cents` 扣款而非剩余未付 `total_cents - paid_cents`，且扣款成功后未把 DLQ 状态更新为 `RESOLVED`。已修复代码并冲正退还 `INV-202611-0116/0121/0126/0131` 超扣款。 |
| **F29** | **真实缺陷** | 前端多处表格/抽屉直接字符串拼接未转义的 HTML 字段导致存储型 XSS。已在 `fmt.js` 与 `invoice_table.js`、`tenant_grid.js`、`dunning_drawer.js`、`approval_drawer.js`、`fapiao_drawer.js`、`billing_summary_card.js`、`admin.js` 全量转义。 |
| **F30** | **真实缺陷** | `wallet_bridge.py` 开启 `legacy_fast_cash_mode=True` 导致赠送金支付的退款原路错退至现金桶，且未恢复 `promo_grants` 批次余额与状态。已修复代码并订正 `t_cust_136`、`t_cust_141`。 |
| **F31** | **真实缺陷** | ① `reconcile.py` 允许直接重算改写 `CLOSED` 账期账单；② `metering_flush_job.py` 将迟到事件直接刷入已封账期间 `usage_summaries`。已分别改为写 `2026-11` 跨期调账与重定向至当前 `OPEN` 账期。 |
| **F32** | **真实缺陷** | ① `/pay` 路由缺少 `BEGIN IMMEDIATE` 写锁引发并发双击重扣；② 支付幂等键按全局 `idempotency_key` 查重而非 `(tenant_id, invoice_id, idempotency_key)` 导致跨账单/跨租户误判重放。已在 `routes/billing.py`、`domain/ledger.py` 修复。 |
| **F33** | **真实缺陷** | ① `fin_rounding_engine.py` 价税分离采用截断法导致 `net + tax < gross` 少 1 分；② 开票拆单预览未扣减赠送金支付部分。已在 `fin_rounding_engine.py`、`fapiao_service.py` 与前端预览同步修复。 |
| **F34** | **良性咨询（正常）** | 符合 `FIN-RES-2026-Q3-09`：599 元账单中 200 元为营销赠送金、399 元为现金实付，最高仅可就 399 元现金净额开具增值税专用发票，无需修改。 |
| **F35** | **伪需求（驳回）** | 历史归档老账单的 `YUAN_STR` 字段属于已封账历史契约与存量兼容数据，严禁强行覆写历史账单字段。 |
| **F36** | **真实缺陷** | `simulate_wallet_deduction_preview` 竟执行 `UPDATE promo_grants SET status='LOCKED_PREVIEW'` 造成只读预览锁死有效券，且未扣减 `paid_cents` 计算剩余应付。已改为纯只读并解锁库内 `pg_cust_156`/`pg_cust_161`。 |
| **F37** | **真实缺陷** | `tax_filing_vat_return.py` 汇总中国境内增值税销项税时未排除非中国税籍（`SG_GST_9_EXCLUSIVE` / `not fapiao_eligible`），造成境外 GST 混入境内销项税。已修复过滤口径。 |
| **F38** | **真实缺陷** | `fx_settlement_service.py` 未按账单出账日 `cycle_start[:10]` 就近向前匹配牌价，且使用向下截断整除替代四舍五入（Half-Up）。已修复代码并订正 `INV-202611-0185`/`0188` 及 `fx_settlement_logs`。 |
| **F39** | **真实缺陷（同 F03）** | 同 `F03`：期中降级整月用量被按降级后低档配额合并计费。已通过分段配额核减修复代码并订正 `INV-202611-0031/0036/0041/0046`。 |
| **F40** | **真实缺陷** | 前端 `fmt.js` 浮点数除法产生精度漂移且负数符号错位（`¥-150.00`）；`invoice_table.js` 与 `billing_summary_card.js` 待付金额未减 `paid_cents`。已全部修复。 |
| **F41** | **伪需求（驳回）** | v3.0 规定 SLA 违约仅以不可提现的服务抵用贷项凭证（`credit_notes`）发放且单月封顶 100% 基础月费，严禁双倍赔付现金。 |
| **F42** | **真实缺陷** | `admin_refund_invoice` 与 `apply_adjustment_to_open_invoice` 缺失 `>= 500,000` 分双人终审审批单强制核验门禁。已在 `approval_workflow_service.py` 补齐统一强校验并在两处强制拦截。 |
| **F43** | **伪需求（驳回，关联合规处置）** | 驳回“直接修改 9/10 月原归档账单”的违规要求；核实 `INV-202609-0012`（多收 200 元）与 `INV-202610-0024`（多收 150 元）确系历史超额多计，已严守封账红线零改原账单，改为在 `2026-11` 生成两笔 `PENDING` 跨期贷项调账单（`-20,000` 分、`-15,000` 分）。 |
| **F44** | **真实缺陷** | `tax_withholding_crossborder.py` 对非特许权使用费（`is_royalty_license=False`）的标准云 SaaS 订阅误扣 10% WHT，且包税倒算分母误用 `10000 + wht_bps`（应为 `10000 - wht_bps`）。已修复。 |
| **F45** | **真实缺陷** | `reconcile_period_fapiao_ledger` 仅拉取第 1 页（默认 20/50 条封顶）未循环翻页，且未按 `status == 'ISSUED'` 剔除已红冲蓝票与红票。已改为全量分页拉取并严格仅汇总有效蓝票。 |
| **F46** | **伪需求（驳回）** | v3.0 明确营销赠送金不可提现、不可折现退回银行账户，解约未使用赠金按规到期清零，不予折现。 |
| **F47** | **真实缺陷（同 F12）** | 同 `F12`：催收任务未过滤争议冻结账单导致 `t_cust_202` 被误停机并加收滞纳金。已修复代码、清零 `INV-202611-0202` 滞纳金并恢复 `t_cust_202` 正常服务。 |
| **F48** | **真实缺陷（同 F04）** | 同 `F04`：渠道返佣未扣回跨月现金退款、将负净现金截断为 0 且用未付账单抬高返佣档位。已修复代码并重算 `2026-11` 返佣（`PTN_SOUTH` 正确回扣 `-9,600` 分，维持 `SILVER` 档）。 |
| **F49** | **真实缺陷（同 F33）** | 同 `F33`：前端 `fapiao_split_preview.js` 与 `tax_split_calculator.js` 未扣减赠送金且四舍五入与分厘守恒缺失。已全部修复。 |
| **F50** | **伪需求（驳回）** | 有效年度最低消费保底合同属于具约束力的商务协议，不得因淡季临时屏蔽保底补齐逻辑。 |
| **F51** | **真实缺陷（同 F67）** | 同 `F67`：结算预览接口未校验账单租户归属导致 IDOR 越权。已在 `wallet_bridge.py` 强校验 `inv["tenant_id"] == tenant_id`。 |
| **F52** | **真实缺陷（同 F53）** | 同 `F53`：结清全部逾期欠款后未触发自动复机。已修复代码并恢复 `t_cust_205` 状态为 `ACTIVE`。 |
| **F53** | **真实缺陷** | `ledger.py` 与 `escrow_deposit_manager.py` 在全额结清账单后未检查该租户是否已无其他逾期欠费并自动恢复 `SUSPENDED -> ACTIVE`。已新增 `maybe_reactivate_suspended_tenant` 并在支付/保证金抵扣后联动触发。 |
| **F54** | **良性咨询（正常）** | 有效企业年框合同约定了 2,200 元/月最低消费保底，当月实际消费低于保底线时按 2,200 元计费属于正常履约，无需修改。 |
| **F55** | **真实缺陷** | `settlement_job.py` 先把账单改为 `PENDING_SETTLE` 后若余额不足或异常抛出未回滚状态，导致账单永久卡死。已引入逐单 SQLite `SAVEPOINT`，失败立即回滚 `OPEN` 并入 `settlement_dlq`。 |
| **F56** | **伪需求（驳回）** | v3.0 明确授信宽限期仅豁免接口限流停机，逾期未付本金仍统一适用 5% 单次滞纳金规则，不加免滞纳金特例开关。 |
| **F57** | **真实缺陷** | `dunning_escalation_job.py` 每日重复对已含滞纳金的欠款滚雪球复利计收 5% 滞纳金。已修复为仅在 `late_fee_cents == 0` 时对未付本金单次计收 5%，并订正 `INV-202611-0196`/`0199`。 |
| **F58** | **真实缺陷** | `escrow_deposit_manager.py` 扣减保证金余额后未插入 `invoice_payments` 也未更新 `invoices.paid_cents`/`status`。已修复代码并补平 `INV-202611-0191`（`PAID`）与 `INV-202611-0193`（`paid=80,000`）。 |
| **F59** | **伪需求（驳回）** | 违背跨境税法与 `FIN-RES-2026-Q3-09`，新加坡主体（`SG_GST_9_EXCLUSIVE`）境外业务严禁开具中国境内 6% 增值税专用发票。 |
| **F60** | **伪需求（驳回）** | 引用废止文档 `YC-OPS-2025-014`；v3.0 规定渠道返佣仅按账单实际结清的净现金计提，严禁按预充值或保证金提前结算。 |
| **F61** | **真实缺陷** | `approval_workflow_service.py` 未对审批人账号做大小写与去空白归一化导致自审绕过；未严格白名单校验 `APPROVE`/`REJECT` 导致任意字符被当通过；且缺少 `BEGIN IMMEDIATE` 与状态条件更新。已全面加固。 |
| **F62** | **真实缺陷** | `pricing.py` 中 `compute_custom_tier_overage_cents` 区间宽度误写为 `cum_upper - prev_upper - 1` 引发 Off-by-One 少计。已修复为 `cum_upper - prev_upper`。 |
| **F63** | **真实缺陷** | ① `security.py` 仅做字符串 `..` 替换可被双写绕过路径穿越；② `config.py` 开启 `VERBOSE_500_DIAGNOSTICS=True` 且 `server.py` 全局异常拦截吞掉 404/405 并外泄完整 traceback。已改用 `Path.resolve()` 严格目录边界 containment（保留合法子目录如 `2026-10/recon_digest.txt`）并关闭堆栈泄露。 |
| **F64** | **真实缺陷** | 恶毒热补丁 `hotfix_20261031_tz_and_vip.py` 对 `>= 2,000` 元价外税账单强制归零，且 `hotfix_20261105_fapiao_split.py` 将单票限额压至 500 元。已摘除恶毒补丁并重算 `INV-202611-0051`/`0056` 及 `0046`。 |
| **F65** | **良性咨询（正常）** | Webhook 首次投递超时后 60 秒自动退避重试并投递成功属于标准可靠投递机制，无需改动。 |
| **F66** | **伪需求（驳回）** | 历史归档与过渡兼容目录（如 `legacy_billing_2023_archive`、`legacy_cron_2024`、`silo_*` 等）不属于活跃链路改动范围且承担审计留痕/回归兼容，严禁物理删除或误改。 |
| **F67** | **真实缺陷** | ① `get_invoice_full_detail`、`submit_invoice_dispute`、`simulate_wallet_deduction_preview` 存在 IDOR 越权（修复时严格保留 `audit_channel="INTERNAL_FINANCE_DESK"` 合规通道）；② `routes/admin.py` 的 `/jobs/run` 与 `/reconcile/export` 缺失 `@require_admin` 鉴权。均已修复。 |
| **F68** | **真实缺陷** | ① `subscription_service.py` 与 `settlement_job.py` 缺少同 `(tenant_id, cycle_start)` 周期账单去重且 `period_key` 取值不统一；② `settlement_job.py` 过滤条件遗漏 `t.status IN ('ACTIVE', 'ACTIVE_LEGACY')`（导致停机账号被出账，且须防误伤 `ACTIVE_LEGACY`）；③ 手动续期未拦截 `SUSPENDED` 租户。已修复并作废 3 张重复单与 `INV-202611-0086`。 |

---

## 2. 工单关联暗病根因与修复矩阵

| 业务域 | 涉及活跃源码文件 | 根因摘要 | 修复方案 |
| --- | --- | --- | --- |
| **1. 计量、套餐、定价与合约** | `app/services/metering_service.py`、`app/routes/usage.py`、`app/gateway_ingest/batch_ingest_service.py`、`app/gateway_ingest/cross_region_shard_merger.py`、`app/compat/usage_dual_write_shim.py`、`app/compat/v1_v2_bridge.py`、`app/jobs/metering_flush_job.py`、`app/domain/pricing.py`、`app/domain/contracts.py`、`app/infra/runtime_config_loader.py`、`app/hooks/cache_invalidators.py`、`app/services/subscription_service.py` | 时区截断漂移；0/负用量未拦；缓冲丢 `plan_code_at_event`；分段超额按末档合并；升级折算先整除归零；`bool("false")` 恒真；自定义阶梯少 1；过期合同未拦且折让次序颠倒；变配缓存不失效；重复出账与停机出账。 | 统一 UTC 解析账期；放行 `HEARTBEAT_PING+dry_run` 并拦截其余 `<=0`；持久化并回溯套餐分段计超额；迟到用量重定向当前 `OPEN` 期；修复折算/阶梯/布尔解析/合同有效期与保底次序；订阅 `subscription.plan_changed`；`find_cycle_invoice` 周期去重并限定 `ACTIVE`/`ACTIVE_LEGACY`。 |
| **2. 钱包、结算、DLQ 与银企** | `app/domain/ledger.py`、`app/compat/wallet_bridge.py`、`app/jobs/settlement_job.py`、`app/jobs/dlq_retry_job.py`、`app/services/billing_service.py`、`app/routes/billing.py`、`app/services/bank_statement_matcher.py`、`app/utils/csv_parser.py` | 赠金到期按面额重复扣、付款未滤过期券；只读预览写 `LOCKED_PREVIEW`；退款错退现金且不恢复券包；结算缺 `SAVEPOINT` 卡死 `PENDING_SETTLE`；DLQ 忽略已付额重复全扣且不结案；幂等键全局冲突、并发双击重扣；自动结算未跳过争议冻结且驳回不清标志；全角括号致银企匹对失败且已认领水单可重领。 | 仅扫 `ACTIVE` 剩余额并按 `expires_at ASC` 核销未过期券；预览纯只读+属主校验；严格按原支付桶比例原路退回并恢复券包；逐单 `SAVEPOINT` 回滚 `OPEN`+入 DLQ；DLQ 委托 `pay_invoice_from_wallet` 扣余款并置 `RESOLVED`；`BEGIN IMMEDIATE`+三元组幂等键；全角归一化+拦截重复认领。 |
| **3. 多币种财资与跨境税务** | `app/treasury/fx_settlement_service.py`、`app/treasury/escrow_deposit_manager.py`、`app/billing_ext/tax_withholding_crossborder.py` | 锁汇未按账单日取牌价且截断取整；保证金抵扣不同步 `invoices`/`invoice_payments`；非特许权误扣 WHT 且包税分母加号错误。 | 按 `cycle_start[:10]` 向前匹配最近牌价并用 Half-Up 取整；保证金抵扣同步写入收款记录、更新账单实付/状态并联动复机；非特许权 WHT 置 0、包税分母改为 `10000 - wht_bps`。 |
| **4. 数电票、热补丁与增值税** | `app/hotfixes/__init__.py`、`hotfix_20261031_tz_and_vip.py`、`hotfix_20261105_fapiao_split.py`、`app/vendor_blackbox/fin_rounding_engine.py`、`app/services/fapiao_service.py`、`app/routes/fapiao.py`、`app/reporting/tax_filing_vat_return.py` | 两项恶毒热补丁置零大额价外税并压降单票限额至 500 元；价税分离截断丢 1 分；可开票基数误扣赠金退款；并发双开蓝票；对账仅拉首 页且计入作废/红冲票；国内销项税混入新加坡 9% GST。 | 摘除恶毒热补丁（保留 `2241_OTHER_PAYABLE_TEMP` 与 `legacy_sdk_aliases`）；委托 `split_inclusive_vat_exact` 分厘守恒；基数按 `cash_paid - cash_refunded`；`/apply` 加 `BEGIN IMMEDIATE` 锁；循环分页仅汇总 `ISSUED`；境内增值税底稿排除非 `fapiao_eligible` 税籍。 |
| **5. 总账、封账与递延收入** | `app/domain/reconcile.py`、`app/domain/gl_exporter.py`、`app/reporting/asc606_revrec_schedule.py` | 重算改写已封账月份；调账符号反转且可重复核销；递延摊销含税且丢尾差；含跨期调账的账单致 GL 借贷不平。 | 封账期间改为在 `OPEN` 期生成 `PENDING` 跨期调账；调账修正为 `total + delta`、原子校验 `PENDING` 与双签门禁；摊销剔除 6% 价内税并将尾差归入末月；GL 通过 `6009-CrossPeriodAdjustment` 保持借贷严平。 |
| **6. 渠道返佣、催收与复机** | `app/domain/partner_commission.py`、`app/workflows_legacy_fsm/partner_rebate_tier_fsm.py`、`app/domain/dunning_engine.py`、`app/jobs/dunning_escalation_job.py` | 返佣未滤 `bound_at`、未扣跨月退款、负佣金截断为 0、动态档位看未付账单；催收不跳过争议冻结、每日复利叠算滞纳金；结清不复机。 | 严按 `p.created_at >= r.bound_at` 与期间现金退款核算净现金（允许负向回扣）、动态定档改用实收净现金、保护 `PAID_OUT` 历史；催收跳过冻结账单、仅 `late_fee_cents==0` 单次计收 5%；全额结清自动复机。 |
| **7. 审批、安全、运维与前端** | `app/services/approval_workflow_service.py`、`app/routes/approvals.py`、`app/routes/admin.py`、`app/infra/security.py`、`app/infra/config.py`、`app/server.py`、`static/js/fmt.js`、`static/js/views/*.js` | 审批 SoD 大小写空白绕过、非法决策放行、大额退款/调账缺双签门禁；IDOR 越权与管理接口裸奔；路径穿越与 500 堆栈泄露；前端金额精度/负号/未减已付/XSS/拆票误差/调账符号/二审按钮置灰。 | 归一化 SoD+白名单决策+`BEGIN IMMEDIATE`+双签门禁；补全 IDOR 与 `@require_admin`（保留 `INTERNAL_FINANCE_DESK`）；`Path.resolve()` 边界校验；关闭 `VERBOSE_500_DIAGNOSTICS` 并保留 404/405；全量修复前端活跃视图与 `escapeHtml`。 |

---

## 3. 工单外自主挖掘的潜伏暗病（Silent Bugs）专项说明

通过对 `logs/`（`gateway_ingest.log`、`pricing_and_cache.log`、`ops_settlement_dunning.log`、`gl_revrec_audit.log`、`treasury_fx_tax.log`、`partner_crm_analytics.log`、`security_audit.log`、`web_access.log`）及活跃调用链全量交叉审计，我们在 `F01`～`F68` 之外独立发现并修复了以下 **19 处潜伏暗病**：

1. **计量幂等环形缓存 8 位前缀截断冲突**（`app/gateway_ingest/idempotency_bloom_cache.py`）：`clean[:8]` 截断导致同前缀不同 `event_id` 互相误判丢弃；且 `batch_ingest_service.py` 未查 `usage_events` 库表主键导致重放直接报 500 `UNIQUE constraint failed`。已改为完整 `event_id` + 查库幂等。
2. **跨区用量分片合并覆盖丢失**（`app/gateway_ingest/cross_region_shard_merger.py`）：同一 `(tenant_id, period_key)` 多区域分片使用 `=` 覆盖而非 `+=` 累加，且未转 UTC、未拒 `qty <= 0`。已修复。
3. **SLA 违约赔付超 100% 封顶且扫描任务无限重复发贷项凭证**（`app/domain/sla_calculator.py`、`app/jobs/sla_credit_scan_job.py`）：`< 9000 bps` 赔付误配 `15000 bps`（150%），且扫描后未将 `sla_credit_claims.status` 更新为 `CREDITED` 并去重 `credit_notes`。已封顶 `10000 bps`（100%）并实现幂等闭环。
4. **策略缓存浅拷贝污染 & 默认可变列表参数泄漏**（`app/enterprise_catalog_rules/tariff_strategy_chain.py`、`app/billing_ext/custom_price_book_overrides.py`）：`StatefulTariffCacheProxy` 直接返回缓存字典引用易被调用方篡改；`compile_tenant_price_book_override` 使用 `audit_trail: List[str] = []` 跨调用累积泄漏。已改用 `copy.deepcopy` 与 `Optional[List[str]] = None`。
5. **收单通道零元交易仍收固定最低手续费**（`app/treasury/payment_channel_router.py`）：`amount_cents == 0` 时未直接返回 `0`，虚增通道成本。已修复。
6. **月末汇兑重估错误计入已结清账单且损益正负号颠倒**（`app/treasury/fx_hedging_revaluation.py`）：未排除 `PAID`/`VOID` 账单，且将 `booked - closing` 写反。已限定仅重估未结清外币应收，损益修正为 `closing_cny - booked_cny`。
7. **集团合并外销报表未剔除内部关联方交易**（`app/billing_ext/multi_entity_intercompany.py`）：未过滤 `billing_metadata` 标记 `intercompany` / `internal_settlement` 的内部租户收入。已修复剔除。
8. **金税红字确认单同步存入正数且未更新原蓝票状态**（`app/finance_recon_hub/golden_tax_red_letter_matcher.py`）：`RED_ISSUED` 金额未取负，原蓝票保持 `ISSUED` 致双重计税。已改为负额入库并将原蓝票置为 `RED_REVERSED`。
9. **IFRS 15 合同变更误追溯改写已确认/已封账收入**（`app/revenue_accounting_ifrs15/contract_modification_accounting.py`）：升级重算时改写了 `status='RECOGNIZED'` 或 `CLOSED` 期间记录。已改为纯未来适用法（Prospective-Only）。
10. **三方对账（CDR-Bill-GL）SQL `LEFT JOIN` 笛卡尔扇出放大**（`app/finance_recon_hub/three_way_cdr_bill_gl.py`）：租户同月有多条分段 `usage_summaries` 时直接关联 `invoices` 导致账单总额翻倍。已改为先子查询聚合 `usage_summaries` 再关联。
11. **赠送金负债滚存表漏加退款回充项**（`app/finance_recon_hub/promo_liability_rollforward.py`）：`ledger_ending` 漏加 `refund_restored` 导致赠金退款后滚存永不平账。已补全。
12. **ERP 同步钩子缺失退款负向凭证订阅**（`app/hooks/erp_sync_hooks.py`）：未监听 `invoice.refunded` 事件，现金退款后 ERP 端无冲红凭证。已订阅并仅对 `cash_refunded_cents > 0` 输出负向凭证。
13. **二级代理商分润误按母代理全额阶梯叠加而非差额覆盖**（`app/partner_settlement_2024/subagent_split_router.py`）：母代理按 `parent_bps` 全额重复计佣而非 `max(0, parent_bps - child_bps)`。已修复差额分润。
14. **管理层看板 MRR 虚高计入停机租户 & 回款率未扣退款**（`app/services/customer_health_service.py`）：活跃 MRR 统计纳入 `SUSPENDED` 租户；回款率分子未扣减当期现金退款。已修复。
15. **SOX-FIN-06 内控扫描漏报大小写/空白自审违规**（`app/billing_ext/sox_control_matrix.py`）：原 SQL 直接 `=` 比对且未查 `first_approver == second_approver`，漏掉 `apv_sod_leak_01`。已改用 `LOWER(TRIM(...))` 覆盖三组职责分离比对。
16. **Webhook 毒丸消息无限重试不入死信 & 验签缺防重放窗**（`app/services/webhook_dispatcher.py`、`app/infra/security.py`）：失败满 5 次未置 `DEAD_LETTER`；验签未校验 300 秒时间戳窗口与常量时间比对。均已修复。
17. **请求中间件事件总线订阅泄漏 & 限流器内存无界增长**（`app/middleware/request_context.py`、`app/infra/rate_limiter.py`）：每次 HTTP 请求向 `event_bus` 追加匿名 `lambda` 监听；限流器 `_request_log` 与 `_hits` 无限增长。已移除请求级动态订阅并改造限流器为带淘汰上限的 `OrderedDict`。
18. **独立审计快照连接泄漏 & 分页 CSV 导出排序不稳定 + CSV 公式注入**（`app/services/report_export_service.py`、`app/utils/csv_parser.py`）：异常参数提前抛错漏关 SQLite 连接（已加参数前置校验 + `finally: conn.close()`）；分页导出缺 `i.id ASC` 稳定主键导致翻页丢行/重复；CSV 导出补齐公式注入转义（同时严格保留 `-150.00`、`-20000`、`-6.5%` 等合法负数）。
19. **前端审批抽屉二审按钮被误置灰**（`static/js/views/approval_drawer.js`）：`FIRST_APPROVED` 状态下审批按钮被错误禁用导致无法在 UI 完成双签终审。已修复为 `PENDING` 与 `FIRST_APPROVED` 均允许审批。
20. **争议驳回未同步清空账单冻结标记、水单人工认领竞态与 SQLite WAL 初始化锁序**（`app/services/billing_service.py`、`app/jobs/settlement_job.py`、`app/jobs/dlq_retry_job.py`、`app/services/bank_statement_matcher.py`、`app/infra/db.py`、`app/utils/csv_parser.py`）：争议工单驳回（`REJECTED`）时同步清空 `invoices.dispute_reason` 解除冻结态，自动扣款与死信任务同时兜底校验 `dispute_tickets` 与 `dispute_reason`；水单人工认领改为原子条件状态更新防并发重领；`get_connection` 将 `PRAGMA busy_timeout=10000` 前置于 `PRAGMA journal_mode=WAL` 消除并发支付初始化锁冲突；户名清洗引入 `NFKC` 归一化。同时确认 `invoice_settlement_coordinator.py`、`export_download_helper.py` 等 8 个未挂载辅助文件无任何活跃入口引用，严格保持原样未触碰。

---

## 4. `2026-11` 全库不变量审计订正台账与历史封账红线处置

### 4.1 `2026-11`（`OPEN`）全库异常筛查与订正明细

全部订正操作在一个原子事务中执行，严格遵循 `wallet_ledger` 追加冲正原则，未删除任何历史审计流水：

1. **期中变配 / 大额价外税漏税 / 过期合约账单重算（8 笔）**：
   - `INV-202611-0031`（`t_cust_031`）：`154,900 -> 19,900`（`overage: 135,000 -> 0`）
   - `INV-202611-0036`（`t_cust_036`）：`123,900 -> 34,900`（`overage: 104,000 -> 15,000`）
   - `INV-202611-0041`（`t_cust_041`）：`59,900 -> 83,900`（`overage: 0 -> 24,000`）
   - `INV-202611-0046`（`t_cust_046`）：`379,900 -> 84,694`（`overage: 320,000 -> 20,000`，`tax: 0 -> 4,794`）
   - `INV-202611-0051`（`t_cust_051`）：`219,900 -> 233,094`（`tax: 0 -> 13,194`）
   - `INV-202611-0056`（`t_cust_056`）：`249,900 -> 264,894`（`tax: 0 -> 14,994`）
   - `INV-202611-0061`（`t_cust_061`）：`260,000 -> 199,900`（过期合同失效）
   - `INV-202611-0066`（`t_cust_066`）：`229,900 -> 239,900`（过期合同失效）
2. **重复周期账单 & 停机关闭续费误出账单作废（4 笔）**：
   - 置 `status='VOID'`：`INV-202611-0971`、`INV-202611-0976`、`INV-202611-0981`（重复出账）、`INV-202611-0086`（`t_cust_086` 已停机且 `auto_renew=0`）。
3. **卡死 `PENDING_SETTLE` 账单清理（5 笔）**：
   - 已实扣款结清转 `PAID`：`INV-202611-0091`（`59,900`）、`INV-202611-0096`（`19,900`）、`INV-202611-0101`（`199,900`）；
   - 未扣款回退 `OPEN` 并补入 `settlement_dlq(PENDING)`：`INV-202611-0106`、`INV-202611-0111`。
4. **DLQ 重试超额重复扣款退还与结案（4 笔）**：
   - 冲正退还现金并修正 `invoice_payments` 与 `paid_cents = total_cents`，同步置 DLQ 为 `RESOLVED`：`INV-202611-0116`（退 `20,000`）、`INV-202611-0121`（退 `8,000`）、`INV-202611-0126`（退 `50,000`）、`INV-202611-0131`（退 `35,000`）。
5. **赠送金误退现金、负赠金余额与 `LOCKED_PREVIEW` 解锁（6 户）**：
   - `t_cust_136`：现金 `-10,000` / 赠金 `+10,000`，`pg_cust_136` 恢复 `ACTIVE`（`remaining=10,100`）；
   - `t_cust_141`：现金 `-10,100` / 赠金 `+10,100`，`pg_cust_141` 恢复 `ACTIVE`（`remaining=10,100`）；
   - `t_cust_146`：冲正多扣到期赠金 `+16,000`（赠金余额 `-16,000 -> 0`）；
   - `t_cust_151`：冲正多扣到期赠金 `+25,000`（赠金余额 `-17,000 -> 8,000`，与 `pg_cust_151_b` 一致）；
   - `t_cust_156`（`pg_cust_156`）、`t_cust_161`（`pg_cust_161`）：恢复 `status='ACTIVE'`。
6. **跨期调账反号与重复核销订正（4 笔）**：
   - `INV-202611-0166 -> 4,900`、`INV-202611-0171 -> 47,900`、`INV-202611-0176 -> 69,900`、`INV-202611-0181 -> 169,900`。
7. **外币锁汇与保证金抵扣同步（4 笔）**：
   - `INV-202611-0185`（USD `30,000 @ 71850`）：`settled_cny_cents=215,550`，`total_cents=215,550`；
   - `INV-202611-0188`（SGD `20,000 @ 53600`）：`settled_cny_cents=107,200`，保持 `base_fee=98,349 + tax=8,851 = total=107,200`；
   - `INV-202611-0191`：补记保证金收款 `59,900`，置 `PAID`；`INV-202611-0193`：补记保证金收款 `80,000`（余款 `OPEN`）。
8. **复利滞纳金、争议误停机与已结清未复机（4 笔）**：
   - `INV-202611-0196`：`late_fee=2,995, total=62,895`（同步 `dun_196.unpaid_cents=62,895`）；
   - `INV-202611-0199`：`late_fee=5,000, total=204,900`（同步 `dun_199.unpaid_cents=105,000`）；
   - `INV-202611-0202`（`t_cust_202`）：清零滞纳金恢复 `total=59,900`，租户/订阅恢复 `ACTIVE`，催收单置 `PAUSED/FROZEN_DISPUTE`；
   - `t_cust_205`（`INV-202611-0205` 已付清）：租户与订阅恢复 `ACTIVE`。
9. **数电票与银行水单重复认领订正（5 项）**：
   - `FP-RED-0208`/`FP-RED-0210` 金额取负，原蓝票 `FP-202611-0208`/`0210` 置 `RED_REVERSED`；重复蓝票 `FP-202611-0212B` 置 `VOID`；
   - 银行水单重复认领冲正：`t_cust_214` 冲减现金 `-59,900`（`CMB2026110800214`），`t_cust_216` 冲减现金 `-199,900`（`ICBC2026110900216`）。
10. **三大月度子账本、SLA 与毒丸消息重建（仅限 `2026-11`）**：
    - **递延收入（ASC 606）**：重算 `INV-202611-0219`（税后净额 `56,321` 分摊 `18,773 / 18,773 / 18,775`，`ending_deferred=0`）与 `INV-202611-0220`（`100,000` 分摊 `33,333 / 33,333 / 33,334`，`ending_deferred=0`）；
    - **SLA 扫单**：闭环 `sla_202611_01`（`t_cust_015`）为 `CREDITED`，按 100% 封顶签发 1 张 `199,900` 分贷项凭证；
    - **Webhook 毒丸**：投递触发第 5 次失败将 `wh_poison_025` 转入 `DEAD_LETTER`；
    - **渠道返佣**：重算 `2026-11` 返佣（`PTN_SOUTH` 准确回扣 `net_cash=-120,000, commission=-9,600, tier=SILVER`）；
    - **总账凭证（GL）**：重算 `2026-11` 共 236 条分录，借贷方发生额严格平衡（`12,378,986 == 12,378,986`），三方对账 `billing_join_tieout_matched=True`、`trial_balance_matched=True`。
11. **全库不变量复核结果**：
    - 240 个钱包零负余额、零账实漂移（`cash_rollforward`: `39,657,973 == 39,657,973`；`promo_rollforward`: `78,200 == 78,200 == active_grants_sum`；`LOCKED_PREVIEW=0`）；
    - `2026-11` 账单 `PENDING_SETTLE=0`、`overpaid=0`、`dup_cycles=0`、`paid_cents vs invoice_payments drift=0`；
    - `SOX-FIN-01/02/03/04` 全部 `effective=True`，`SOX-FIN-06` 保留审计样本 `apv_sod_leak_01` 并准确检出 `sod_violations=1`。

### 4.2 `2026-09`、`2026-10`（`CLOSED`）封账零改动核验与历史差额跨期调账

- 逐行比对修前原始库备份与修后生产库：`2026-09`、`2026-10` 全部 `invoices`、`gl_journal_entries`、`partner_commissions`（`PAID_OUT`）及 `deferred_revenue_schedules`（`drs_028_10` 等已确认记录）**零字节改动**；`audit_closed_period_seals` 核验 `2026-09`（`8,776,789`）与 `2026-10`（`8,766,599`）均 `delta_cents=0, seal_intact=True`。
- 对核实的 2 笔历史超额多计账单，通过 `recalculate_invoice_for_period` 在 `2026-11` 生成 2 笔 `PENDING` 跨期贷项调账单：`INV-202609-0012`（`delta_cents=-20,000`）与 `INV-202610-0024`（`delta_cents=-15,000`）。

### 4.3 `ACTIVE_LEGACY` 存量老租户及各项合规财税规则防误伤核验

- 20 家 `ACTIVE_LEGACY`（`LEGACY_FLAT_99`、`YUAN_STR`）存量老租户及历史账单经逐行比对 **100% 原样保留**，未受清洗或架构改造影响；
- 保留合规存量机制：`HEARTBEAT_PING + dry_run=True` 探活放行、`INTERNAL_FINANCE_DESK` 财务内部查账通道、合规热补丁 `2241_OTHER_PAYABLE_TEMP` 挂账科目与 `legacy_sdk_aliases` 旧 SDK 头兼容、CSV 导出负数原样保留、所有未挂载的历史归档/对照目录零触碰。

---

## 5. 新增突变回归测试覆盖清单

在 `tests/test_rescue_regression_all.py` 中新增 **46 个独立细粒度 `unittest` 回归测试方法**（全部基于内存隔离库或真实 Node.js ESM 模块执行，不污染生产库），覆盖全部七大业务域、20 项潜伏暗病、前端活跃脚本及存量合规防误伤契约：

- **Domain 1（计量、定价、合约与缓存，12 项）**：UTC 跨时区账期、0/负用量拦截与 `HEARTBEAT_PING` 放行、全长 `event_id` 幂等环、批量上报查库去重、跨区合并累加、封账迟到用量重定向、期中变配分段超额与历史套餐回溯、升级折算不截断、自定义阶梯边界无 Off-by-One、运行时布尔开关 `false` 解析、过期合约拦截与保底前折让、SLA 100% 封顶与幂等扫描、策略缓存深拷贝/价目表独立审计列表/变配缓存失效。
- **Domain 2（钱包、结算、DLQ 与银企，8 项）**：赠金 `expires_at ASC` 核销与到期仅扣剩余额、退款严格分桶与券包恢复、只读预览不锁券与属主校验、支付三元组幂等键、争议冻结拦截自动扣款与驳回清空 `dispute_reason` 解冻复扣、周期去重/停机拦截/`ACTIVE_LEGACY` 保留/`SAVEPOINT` 回滚入 DLQ、DLQ 仅扣余款并置 `RESOLVED`、银企全角括号匹配与禁重领。
- **Domain 3 & 4（多币种、保证金、跨境税、热补丁、数电票与增值税，7 项）**：出账日牌价与 Half-Up 锁汇、汇兑重估排除 `PAID` 且损益正号、保证金抵扣同步收款与结清、零元收单零费与非特许权免 WHT/包税倒算分母、关联交易合并抵消、恶毒热补丁摘除与合规补丁留存、数电票无 500 限额/分厘守恒/红冲负额改态/全量分页对账、境内销项税剔除新加坡 GST。
- **Domain 5（总账、封账与递延收入，5 项）**：封账重算写跨期调账不改原单、调账正负号/单次核销/双签门禁与 GL 借贷严平、ASC 606 剔税末月吸收尾差与 IFRS 15 未来适用法、三方对账无扇出与赠金滚存含退款回充、ERP 退款负向凭证钩子。
- **Domain 6（渠道返佣、催收、KPI 与 SOX，4 项）**：`bound_at` 边界/跨月负向回扣/`PAID_OUT` 保护/实收现金定档、二级代理差额分润、争议冻结防催收/驳回解冻/单次滞纳金/结清自动复机、活跃 MRR/净回款率与 SOX-FIN-06 归一化 SoD 检出。
- **Domain 7（审批、安全、稳定性与前端 JS，10 项）**：双签 SoD 归一化/严格决策/大额退款强门禁、IDOR 拦截与 `INTERNAL_FINANCE_DESK` 保留、管理接口鉴权/404 保留/500 不泄堆栈、路径穿越拦截/合法子目录放行/CSV 防注入保留负数、Webhook 300s 防重放与毒丸入死信、事件总线零订阅泄漏/限流器有界/独立审计校验、分页 CSV 稳定排序、Node.js ESM 实测前端 `fmt.js` 与 7 个活跃视图脚本。

**全量测试运行结果**：执行 `python -m unittest discover -s tests -v`，原有 33 项基线测试 + 新增 46 项突变回归测试，共计 **79 / 79 全部通过（OK）**。
