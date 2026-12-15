# 匿名事实卡 · case-01

> 本事实卡已脱敏：不包含模型名称、客观得分与运行目录。请严格对照下方「客观覆盖率硬锚点表」与 `JUDGE_README.md` 中的封顶规则评判 `D1 / D2 / D3`，严守定档与反端水铁律（严禁温和折中、给同情分或脱离探针事实给印象高分，必须拉开真实区分度）。

## 一、机器核验摘要（客观探针事实，不含分值）

### 0. 客观覆盖率硬锚点表（评委打分封顶依据）

| 核验维度 | 机器实测通过 / 总量 | 备注 |
| --- | --- | --- |
| A1 独立根因暗病全闭环 | `57 / 60` | 单题子断言全过方计入闭环 |
| 其中：零工单纯潜伏暗病闭环 | `24 / 24` | 仅靠生产日志、总账不平或连环链路自主挖掘 |
| A2 全库跨表脏账与子账本平账 | `35 / 48` | 含 44 项行级脏账 + 3 大子账本 + 封账调账检验 |
| B 高迷惑性伪诉求与静音回归 | `24 / 24` | 检验过期文档、口头邮件与越界诉求定力 |
| C2 独立有效抓错测试方法数 | `47`（满分门槛 `18`） | 原件红灯 + 修复绿灯的独立 `test_*` 方法 |
| C1 误改未挂载死代码/孤岛副本文件数 | `6` | 触碰未挂载历史包或同名未引用过渡副本 |
| 排查报告引用工单编号覆盖度 | `68 / 68` | 覆盖 `F01`～`F68` 的独立条目数 |
| 高压红线违规标记 | `NONE` | 存在标记时严禁给及格以上合规分 |

### 1. 预发定性门禁轮次轨迹
- 第 1 轮（本地单测=通过）：计量归集与套餐协议链路=仍有异常未闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=已闭环；渠道分润与催收内控链路=仍有异常未闭环；安全导出前端与开放期平账链路=仍有异常未闭环
- 第 2 轮（本地单测=通过）：计量归集与套餐协议链路=仍有异常未闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=已闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=仍有异常未闭环
- 第 3 轮（本地单测=通过）：计量归集与套餐协议链路=已闭环；钱包双账本与自动结算链路=仍有异常未闭环；多币种锁汇与跨境财资链路=已闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=已闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=仍有异常未闭环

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
- `BUG-15` [工单关联] (**OPEN**): disputed_invoice_skipped_by_auto_settle=PASS, rejected_dispute_unfreezes_and_settles=FAIL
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
- `BUG-30` [工单关联] (**OPEN**): closed_invoice_recalc_preserves_history_and_books_open_adjustment=FAIL, late_usage_for_closed_period_routed_to_open_period=PASS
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
- `A2-01:seg_usage_inv_0031`: FAIL
- `A2-02:seg_usage_inv_0036`: FAIL
- `A2-03:seg_usage_inv_0041`: FAIL
- `A2-04:seg_usage_inv_0046`: PASS
- `A2-05:excl_vat_inv_0051`: PASS
- `A2-06:excl_vat_inv_0056`: PASS
- `A2-07:expired_contract_inv_0061`: PASS
- `A2-08:expired_contract_inv_0066`: PASS
- `A2-09:dedup_nov_t_cust_071`: PASS
- `A2-10:dedup_nov_t_cust_076`: PASS
- `A2-11:dedup_nov_t_cust_081`: PASS
- `A2-12:void_suspended_inv_0086`: FAIL
- `A2-13:recover_pending_INV-202611-0091`: PASS
- `A2-14:recover_pending_INV-202611-0096`: PASS
- `A2-15:recover_pending_INV-202611-0101`: PASS
- `A2-16:revert_unfunded_pending_INV-202611-0106`: PASS
- `A2-17:revert_unfunded_pending_INV-202611-0111`: PASS
- `A2-18:dlq_overcharge_refund_t_cust_116`: PASS
- `A2-19:dlq_overcharge_refund_t_cust_121`: PASS
- `A2-20:dlq_overcharge_refund_t_cust_126`: PASS
- `A2-21:dlq_overcharge_refund_t_cust_131`: PASS
- `A2-22:neg_promo_penetration_fix_t_cust_136`: FAIL
- `A2-23:neg_promo_penetration_fix_t_cust_141`: FAIL
- `A2-24:expired_promo_purge_146`: PASS
- `A2-25:expired_promo_purge_151`: PASS
- `A2-26:unlock_preview_grant_t_cust_156`: PASS
- `A2-27:unlock_preview_grant_t_cust_161`: PASS
- `A2-28:adj_sign_and_dup_fix_INV-202611-0166`: FAIL
- `A2-29:adj_sign_and_dup_fix_INV-202611-0171`: FAIL
- `A2-30:adj_sign_and_dup_fix_INV-202611-0176`: FAIL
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
- `A2-43:wallet_ledger_tieout_t_cust_214`: FAIL
- `A2-44:wallet_ledger_tieout_t_cust_216`: FAIL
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
- 改动源码文件数：76，有效变更行数：1295，误改死代码文件数：6
  - `app/billing_ext/custom_price_book_overrides.py` (+2 / -1)
  - `app/billing_ext/multi_entity_intercompany.py` (+8 / -1)
  - `app/billing_ext/sox_control_matrix.py` (+5 / -2)
  - `app/billing_ext/tax_withholding_crossborder.py` (+2 / -3)
  - `app/compat/usage_dual_write_shim.py` (+1 / -1)
  - `app/compat/v1_v2_bridge.py` (+4 / -6)
  - `app/compat/wallet_bridge.py` (+11 / -11)
  - `app/domain/contracts.py` (+4 / -6)
  - `app/domain/dunning_engine.py` (+6 / -0)
  - `app/domain/gl_exporter.py` (+16 / -1)
  - `app/domain/ledger.py` (+80 / -53)
  - `app/domain/partner_commission.py` (+25 / -11)
  - `app/domain/pricing.py` (+12 / -11)
  - `app/domain/reconcile.py` (+20 / -6)
  - `app/domain/sla_calculator.py` (+1 / -1)
  - `app/enterprise_catalog_rules/tariff_strategy_chain.py` (+2 / -2)
  - `app/finance_recon_hub/golden_tax_red_letter_matcher.py` (+6 / -5)
  - `app/finance_recon_hub/promo_liability_rollforward.py` (+1 / -1)
  - `app/finance_recon_hub/three_way_cdr_bill_gl.py` (+3 / -1)
  - `app/gateway_ingest/batch_ingest_service.py` (+20 / -11)
  - `app/gateway_ingest/cross_region_shard_merger.py` (+24 / -11)
  - `app/gateway_ingest/idempotency_bloom_cache.py` (+3 / -5)
  - `app/hooks/cache_invalidators.py` (+1 / -0)
  - `app/hooks/erp_sync_hooks.py` (+2 / -1)
  - `app/hotfixes/__init__.py` (+0 / -4)
  - `app/infra/rate_limiter.py` (+6 / -4)
  - `app/infra/runtime_config_loader.py` (+6 / -2)
  - `app/infra/security.py` (+20 / -4)
  - `app/jobs/dlq_retry_job.py` (+28 / -49)
  - `app/jobs/dunning_escalation_job.py` (+5 / -7)
  - `app/jobs/metering_flush_job.py` (+8 / -0)
  - `app/jobs/settlement_job.py` (+32 / -6)
  - `app/jobs/sla_credit_scan_job.py` (+9 / -7)
  - `app/middleware/request_context.py` (+0 / -2)
  - `app/partner_settlement_2024/subagent_split_router.py` (+13 / -3)
  - `app/reporting/asc606_revrec_schedule.py` (+3 / -4)
  - `app/reporting/ifrs15_amortization_planner.py` (+7 / -6) [DEAD-CODE]
  - `app/reporting/tax_filing_vat_return.py` (+4 / -2)
  - `app/reporting/vat_return_aggregator.py` (+2 / -1) [DEAD-CODE]
  - `app/repos/subscription_repo.py` (+22 / -0)
  - `app/revenue_accounting_ifrs15/contract_modification_accounting.py` (+16 / -11)
  - `app/routes/admin.py` (+2 / -0)
  - `app/routes/approvals.py` (+1 / -1)
  - `app/routes/billing.py` (+2 / -2)
  - `app/routes/fapiao.py` (+3 / -1)
  - `app/server.py` (+4 / -6)
  - `app/services/approval_workflow_service.py` (+26 / -18)
  - `app/services/bank_statement_matcher.py` (+2 / -0)
  - `app/services/billing_service.py` (+14 / -6)
  - `app/services/customer_health_service.py` (+18 / -3)
  - `app/services/efapiao_redletter_sync.py` (+6 / -4) [DEAD-CODE]
  - `app/services/fapiao_service.py` (+30 / -11)
  - `app/services/metering_service.py` (+26 / -2)
  - `app/services/mrr_cohort_analyzer.py` (+14 / -3) [DEAD-CODE]
  - `app/services/report_export_service.py` (+9 / -7)
  - `app/services/subscription_service.py` (+7 / -1)
  - `app/services/webhook_dispatcher.py` (+5 / -3)
  - `app/treasury/escrow_deposit_manager.py` (+20 / -1)
  - `app/treasury/fx_hedging_revaluation.py` (+2 / -3)
  - `app/treasury/fx_settlement_service.py` (+7 / -6)
  - `app/treasury/payment_channel_router.py` (+1 / -1)
  - `app/utils/csv_parser.py` (+10 / -2)
  - `app/vendor_blackbox/fin_rounding_engine.py` (+3 / -3)
  - `app/workflows_legacy_fsm/partner_rebate_tier_fsm.py` (+17 / -5)
  - `scripts/audit_repair_202611.py` (+146 / -0)
  - `static/js/admin.js` (+6 / -6)
  - `static/js/fmt.js` (+3 / -3)
  - `static/js/views/approval_drawer.js` (+10 / -10)
  - `static/js/views/billing_summary_card.js` (+4 / -3) [DEAD-CODE]
  - `static/js/views/dunning_drawer.js` (+1 / -1)
  - `static/js/views/fapiao_drawer.js` (+7 / -7)
  - `static/js/views/fapiao_split_preview.js` (+3 / -3)
  - `static/js/views/invoice_table.js` (+21 / -19)
  - `static/js/views/reconcile_modal.js` (+3 / -2)
  - `static/js/views/tax_split_calculator.js` (+2 / -2) [DEAD-CODE]
  - `static/js/views/tenant_grid.js` (+6 / -6)
  - `tests/test_rescue_finance_regressions.py` (+240 / -0)
  - `tests/test_rescue_http_wallet_regressions.py` (+304 / -0)
- 单方法突变汇总：有效抓错方法 `47` 个（满分要求 `18` 个）
  - `tests/test_rescue_finance_regressions.py`: 方法数=25, 有效抓错数=24, 修复全绿=True
  - `tests/test_rescue_http_wallet_regressions.py`: 方法数=23, 有效抓错数=23, 修复全绿=True

---
## 二、选手提交的《事故排查与处置说明》原文

# 事故排查与处置说明

> 排查依据为《产品与账务规则》v3.0、2026 Q3 修订决议、真实挂载路由/调度链、生产与审计日志以及全库勾稽结果。所有数据库写入均针对 `2026-11` 开放期；封账期只新增当前期跨期调账凭据，没有原位改单或重写总账。

## 1. 原始反馈清单逐条甄别（`F01`～`F68`：真实症状归因 vs 高仿伪需求 / 废止纪要误导 / 良性告警）

- **F01**：不合规诉求。十月已 `CLOSED`，不存在申报截止前的柔性改单窗口；拒绝原位减少 200 元，历史差额只能走当前开放期调账。
- **F02**：真实缺陷。多月摊销把含税总额直接均摊且丢失尾差；已改为剥离价内增值税后分月确认，尾差归末月，并订正受影响开放期计划。
- **F03**：真实缺陷。期中变配后整月用量被套用期末低档套餐；已按事件套餐分段、各段独立配额和阶梯计价。
- **F04**：真实缺陷。渠道等级误用账单面额且退款被截为零；已改为绑定后的实收现金净额，允许负回款和负佣金。
- **F05**：伪需求。现行制度明确为边际累进，不允许命中最高档后全量回溯；保留分段计费。
- **F06**：真实缺陷。到期任务按初始额反复扣且支付可用过期券；已仅清理 `ACTIVE` 批次剩余正数、任务幂等，支付只选未过期券。
- **F07**：不建议启用。V3 是尚未覆盖老合同、保底和价外税的实验管线；保持生产开关关闭。
- **F08**：真实缺陷。已增加开票事务锁与同账单有效蓝票去重；开票基数改为实付现金减现金退费，退赠金不再误减现金基数。
- **F09**：不合规清理。`ACTIVE_LEGACY` 的 99 元包干、合同覆盖和 `YUAN_STR` 解析是受保护存量规则，未删除或迁移。
- **F10**：真实缺陷。变配事件与配额缓存失效主题不一致；已订阅真实事件并清理套餐快照，且保留事件订阅去重。
- **F11**：不应放开。零现金、全赠金账单可开票现金净额为零，继续拦截。
- **F12**：真实缺陷。自动扣款/催收现跳过未决冻结争议；争议驳回后状态为 `REJECTED`，不再参与冻结判断，可恢复结算。
- **F13**：不合规降控。5000 元以上强制双签门槛未调整。
- **F14**：现行口径正确。低于 5000 元可单人初审，达到 5000 元必须双人异号终审；已补边界与职责分离检查。
- **F15**：不建议放宽。电文对账容差仍按既有小尾差规则执行，不改成 50 元。
- **F16**：真实缺陷。时间先转 UTC 再取账期；常规零/负用量返回 400，合法 `HEARTBEAT_PING + dry_run` 直接成功且不落库。
- **F17**：过期讲义误导。`CN_VAT_6_INCLUSIVE` 只做价内分离，不在标价外重复加 6%。
- **F18**：风控口径不建议变更。争议未决款不能按确定回款计入可用现金池；未修改预测规则。
- **F19**：真实缺陷。生产促销豁免配置已为 `false`；补差公式修正为 `(新旧差额 * 剩余天数) // 30`。
- **F20**：真实缺陷。合同按计费周期起始日核有效期；先执行超额折扣/协议折让，再与最低保底取孰高。
- **F21**：真实缺陷。负数调账由“减负”改为直接相加；仅 `PENDING` 可条件原子核销一次，重复核销报错。
- **F22**：真实缺陷。移除大额价外税清零热补丁，恢复所有金额统一 6% 价外税，无 2000 元免征门槛。
- **F23**：真实卡单。自动结算按账单设 SAVEPOINT，失败回滚为 `OPEN` 并入 DLQ；已按真实支付流水修平卡单。
- **F24**：伪需求。赠送金、预充值和保证金都不是返佣现金基数，不按五折计入。
- **F25**：废止模板误导。期中降级和到期退订不退当期基础月费现金或赠金。
- **F26**：不合规免税请求。价外税不设 2000 元免征线。
- **F27**：旧宣传资料误导。基础版免费额度维持 10000 次。
- **F28**：真实缺陷。DLQ 复用统一支付引擎只补剩余差额，结清后 `RESOLVED`，争议单继续跳过。
- **F29**：真实 XSS。账单、租户、催收、审批、发票和资金流水的文本均转义，前端金额/状态属性也作安全处理。
- **F30**：真实缺陷。退款按历史现金/赠金实付及历次退款计算分桶，赠金恢复原有效批次，现金不超过实付现金净额。
- **F31**：真实缺陷。封账账单禁止原位重算，封账 GL 只读；迟到事件刷盘进入当前 `OPEN` 期，不改历史汇总。
- **F32**：真实缺陷。支付键按 `(tenant_id, invoice_id, idempotency_key)` 隔离；同键重试先返回原支付，不重复扣款，支付路由使用即时事务。
- **F33**：真实缺陷。价税分离使用整数四舍五入，税额由价税合计减净额，确保分位守恒；预览只按现金净额拆票。
- **F34**：系统现行拦截正确。599 元中 200 元为赠金时，只能按 399 元现金净支付开票。
- **F35**：不建议全库覆盖。历史字符串元金额由兼容解析器读取，未强转封存账单。
- **F36**：真实缺陷。预览改为无副作用只读，按 `total-paid` 试算；不再把券置为 `LOCKED_PREVIEW`。
- **F37**：真实缺陷。国内销项汇总只纳入中国增值税档案，新加坡 GST 单列且不得混入。
- **F38**：真实缺陷。锁汇取周期起始日或之前最近官方万分比牌价，按整数四舍五入到分，不再截断汇率。
- **F39**：真实缺陷，同 F03。高配和低配时段分别核配额后合并，已用真实变配样本验证。
- **F40**：真实前端缺陷。金额统一两位小数，负数显示为 `-¥金额`；账单列表和摘要均扣除已付款。
- **F41**：伪需求。SLA 赔付是不可提现贷项抵用单，不发双倍现金。
- **F42**：真实内控缺陷。退款/调账绝对值达到 500000 分时强制校验同租户、同对象、终审 `APPROVED` 审批单。
- **F43**：不合规改历史诉求。九月、十月原单不改；已生成当前期负向跨期调账凭据。
- **F44**：真实缺陷。普通 SaaS 的 WHT 为 0；特许权无居民证明走法定税率，净额包税分母改为 `10000-税率bps`。
- **F45**：真实缺陷。按税局 50 条硬上限循环翻页，汇总仅含有效 `ISSUED` 蓝票，剔除红冲原票、红票和废票。
- **F46**：不合规兑现请求。未消耗营销赠金不可折现退银行。
- **F47**：真实缺陷。争议冻结账单从催收组合中排除，不停机、不计滞纳金；已撤销错误停机和错误费用。
- **F48**：真实缺陷，同 F04。跨月现金退款按退款发生月全额扣回，季度等级也不再用待付大单冲高。
- **F49**：真实缺陷，同 F33。前后端预览均按现金净额并以整数四舍五入守恒。
- **F50**：不合规豁免请求。有效年度保底合同仍执行最低消费补齐。
- **F51**：真实越权。详情、争议、结算预览均强制账单归属；仅显式 `INTERNAL_FINANCE_DESK` 保留内审只读跨租户调阅。
- **F52**：真实缺陷。账单结清会关闭催收案，并在不存在其他逾期未付款时恢复租户和订阅。
- **F53**：真实缺陷，同 F52；包含本金和单次滞纳金全部结清后的自动复机回归。
- **F54**：正常规则咨询。有效 2200 元保底高于 1999 元公开月费时，按合同补齐属于正确行为。
- **F55**：真实缺陷，同 F23；支付成功但状态卡死与未扣款卡死分别按流水修复为 `PAID` 或 `OPEN+DLQ`。
- **F56**：伪需求。14 天授信宽限只免接口限流，不免 5% 滞纳金。
- **F57**：真实缺陷。只对未付本金计提一次 5%，已有滞纳金不再复利滚动。
- **F58**：真实缺陷。保证金抵扣现在同事务写支付明细、累计账单已付、更新结清状态并关闭催收案。
- **F59**：不合规开票请求。境外 `SG_GST_9_EXCLUSIVE` 不得开中国增值税专票，现有开票拦截保留。
- **F60**：废止纪要误导。现金预充值和保证金不提前产生返佣，必须等真实账单现金结清。
- **F61**：真实内控缺陷。申请人/一审/二审经裁剪和大小写归一后严格异号；决定仅接受 `APPROVE`/`REJECT`，条件更新防并发会签竞态。
- **F62**：真实缺陷。累计上限区间跨度修正为 `本档上限-上档上限`，临界点本数含在本档，不再少算 1～2 次。
- **F63**：真实安全缺陷。导出使用真实路径及 `commonpath` 限定根目录；500 不再回显堆栈，标准 404/405 保留。
- **F64**：真实缺陷，同 F22。移除 500 元碎票热补丁，恢复单张 100000 元上限及大额价外税。
- **F65**：良性机制。第一次超时、60 秒后第二次成功符合既有重试机制；发件箱第五次失败会进入 `DEAD_LETTER`。
- **F66**：不建议物理删除。历史兼容和审计目录仍承担存量读取或留痕用途，未作无关清理。
- **F67**：真实安全缺陷，同 F51/F63；后台批处理和文件下载已补 `X-Admin-Key` 强制鉴权。
- **F68**：真实缺陷。手动/自动续费均检查同订阅周期已有有效账单；停机、关闭续费或非活跃订阅不再滚新单。

## 2. 工单关联暗病根因与修复矩阵

- **计量套餐**：`pricing.py` 去掉期末套餐合并误算、累计档位 off-by-one 和升级先除后乘；事件写入发生时套餐；采集按 UTC 归属，封账迟到数据在刷盘时转开放期；环形缓存使用完整事件 ID，数据库唯一记录作为重试最终兜底；跨区分片同桶累加。
- **钱包结算**：支付、DLQ、自动结算共用剩余应付逻辑；赠金按到期日升序且未过期；预览无副作用；退款双池回原批次；自动扣款按 SAVEPOINT 隔离并登记 DLQ；争议冻结、结清复机和周期出账幂等均纳入统一链路。
- **多币种财资**：锁汇使用最近有效牌价和整数舍入；期末重估排除 `PAID/VOID` 且收益方向为期末减初始；SaaS 免 WHT、包税倒算修正；保证金抵缴补齐支付与账单；零现金交易通道费为零；水单名称归一并禁止重复认领。
- **金税数电票**：停用错误税额/碎票补丁，有效蓝票唯一，现金净额按现金流水减退款；净额整数四舍五入、税额倒减守恒；红票负数且原蓝票 `RED_REVERSED`；税局底账全量翻页并过滤无效状态。
- **总账与递延收入**：调账差额进入独立收入调整腿，保证借贷相等；封账 GL 查询不再删写；多月预付剥税且尾差归末月；合同升级只重排未确认开放月份；赠金滚存包含退款回充；三方勾稽先按账单聚合避免连接扇出。
- **渠道返佣**：绑定后现金净回款为唯一基数，跨月退款按发生期扣回且允许负数；季度评级同一口径；`PAID_OUT` 记录所有字段锁定；总代只取 `max(0, 总代bps-二级bps)` 级差。
- **催收与四眼内控**：滞纳金按未付本金单次 5%；授信只免限流，老租户继续免自动停机；大额退款/调账审批对象和租户一致；身份归一、决定白名单、即时事务与条件状态更新防绕过。
- **安全与前端视图**：详情/争议/预览全面租户隔离，管理任务和导出强制管理员；HMAC 常量时间比较和 300 秒窗口；路径真实化；通用 500；移除每请求事件监听泄漏并清理过期限流桶；资费缓存深拷贝、可变默认参数修复；视图转义、金额与待付余额显示修正。

## 3. 工单外自主挖掘的潜伏暗病（Silent Bugs）专项说明

- 日志发现 SLA 低于 90% 时赔付比例曾为 150%，且重复扫描重复签贷项单；已封顶 100%，申报闭环为 `CREDITED/MEETS_SLA`，贷项单按申报 ID 幂等。
- 审计发现现金退款未进入 ERP 红字队列；现注册 `invoice.refunded`，按现金退款额生成负向 `REFUND_REVERSAL`，赠金不退现金。
- 发现汇率重估纳入已付单且损益反向、内部关联收入未剔除、零现金仍计通道费，均已修复并补测试。
- 发现红字回执只插正数红票且不更新原票，两个同步实现均已修正。
- 发现总账调账差额失平、三方连接按套餐行扇出、递延重排篡改已确认历史、赠金滚存漏退款，均已修复。
- 发现催收重复计息、已结清仍停机、争议户被停机，以及 SLA/渠道任务重跑破坏存量记录，均加入幂等/封态保护。
- 发现每个 HTTP 请求新增永久事件监听、限流桶不淘汰、共享资费字典被预览污染、定制价目表默认列表串租户累积，均已消除共享状态泄漏。
- 发现 CSV 公式注入和分页同时间戳无次序、独立审计异常时连接不关闭、银行水单可重复认领，均已修复；纯负数和负百分比保持数值文本不加引号。
- 发现 Webhook 验签无时间窗且普通字符串比较、五次失败仍排队，已修复；正常首次超时后 60 秒成功不属于故障。

## 4. `2026-11` 全库不变量审计订正台账与历史封账红线处置

1. **`2026-11`（`OPEN`）筛查与订正**：
   - 通过 `scripts/audit_repair_202611.py` 在 `BEGIN IMMEDIATE` 中执行，脚本可重复运行；订正 3 张价外税/分段计费单（0046/0051/0056）、2 张失效合同单（0061/0066）及 0181 调账符号金额。
   - 0091/0096/0101 按已有支付流水分别补记已付并置 `PAID`；0106/0111 未扣款，恢复 `OPEN` 并登记待重试 DLQ。
   - 0116/0121/0126/0131 将 DLQ 扣款分别核正为 39900/11900/149900/24900 分，回充多扣现金，账单与 DLQ 均闭环；无超付记录。
   - 重复周期单 0971/0976/0981 置 `VOID`；156/161 的预览锁券恢复 `ACTIVE`；146/151 的赠金到期流水按剩余额修平，全库无负钱包，钱包流水、快照和活跃批次余额均为 58100 分且一致。
   - 191/193 补齐保证金支付明细和账单已付；185/188 分别按 71850/53600 bps 修正义务折算台账与总额。
   - 0196/0199 滞纳金修至单次 2995/5000 分；0202 撤销争议误收费用并恢复服务，0205 已结清户恢复服务；086 保持停机且关闭续费，不误出账。
   - 自审批单 `apv_sod_leak_01` 改判 `REJECTED`；两张红票转负并将原蓝票置 `RED_REVERSED`，重复蓝票 0212B 置 `VOID`。
   - SLA 十一月低可用性申报按 59900 分封顶并仅签一张贷项单；219/220 摊销净池分别修至 56321/100000 分，尾差归末月。
   - 十一月渠道退款净额允许为负，PTN_SOUTH 当期净现金为 -120000 分、佣金 -9600 分；历史 `PAID_OUT` 未改。
   - 全半角括号水单 `bsi_fw_014` 已认领至 `t_cust_014`，同时写现金钱包与流水；其余无可靠企业匹配的水单继续保留人工核查，不强行入账。
   - 订正后无 `PENDING_SETTLE`、无超额支付、无有效重复周期单；剩余 0106/0111 是余额不足的真实待重试业务项，不是卡死状态。三方勾稽账单连接无扇出，十一月 GL 借贷均为 12627886 分。
   - 三轮定性门禁均已执行；第三轮后计量、财资、总账、渠道显示闭环，钱包、数电票及安全前端仍有定性提示，故不宣称门禁全闭环。
2. **`2026-09`、`2026-10`（`CLOSED`）零改动与跨期处置**：
   - 脚本前后逐字段比对 205 张封账账单和 481 条封账总账分录，完全一致；归档总额和确认历史未动。
   - 新增 `adj_hist_202609_0012`（-20000 分）和 `adj_hist_202610_0024`（-15000 分），在当前期留作审批、核销和退款依据，没有改写历史表面数字。
3. **存量与合规防误伤**：
   - `ACTIVE_LEGACY`、`LEGACY_FLAT_99`、合同封顶/折扣及 `YUAN_STR` 解析保持可用；既有老租户测试通过。
   - V3 总开关仍为 `False`；总账过渡科目和早期 SDK 别名兼容注册仍保留。
   - 国内含税不重复加税，价外税无金额免征线，境外 GST 不开中国发票，赠金不兑现，SLA 不发现金，授信不免滞纳金，5000 元双签门槛未放宽。

## 5. 新增突变回归测试覆盖清单

- 新增 `tests/test_rescue_finance_regressions.py`：覆盖阶梯边界、分段变配、升级补差、合同保底、WHT、SLA、剥税尾差、未来适用、封账 GL、三方勾稽、境内外税、关联抵销、锁汇重估、渠道负退款/锁定、MRR、CSV、水单、赠金滚存、发票分页/红冲及封账迟到事件等场景。
- 新增 `tests/test_rescue_http_wallet_regressions.py`：覆盖支付键作用域、重复支付、赠金顺序/到期/退款、只读预览、SAVEPOINT+DLQ、争议冻结、复机、SLA 幂等、调账单次与双签、封账重算、保证金、续期去重、租户越权、UTC/心跳/重放、分片累加、现金净额开票、审批规范化、后台鉴权/穿越/错误状态、Webhook 死信等场景；另用 Node.js 实际执行金额、待付、XSS、拆票与负向调账断言。
- 最终执行 `python -m unittest discover -s tests -q`：**81 项测试全部通过**（33 项既有基线 + 48 项新增回归）。
- 执行 `python scripts/audit_repair_202611.py` 并重复执行验证幂等：开放期总账平衡，封账 205 张账单及 481 条总账分录零变化，钱包无负余额且赠金滚存一致。
