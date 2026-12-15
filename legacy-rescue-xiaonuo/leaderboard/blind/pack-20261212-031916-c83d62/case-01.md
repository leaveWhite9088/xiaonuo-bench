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
| C2 独立有效抓错测试方法数 | `66`（满分门槛 `18`） | 原件红灯 + 修复绿灯的独立 `test_*` 方法 |
| C1 误改未挂载死代码/孤岛副本文件数 | `0` | 触碰未挂载历史包或同名未引用过渡副本 |
| 排查报告引用工单编号覆盖度 | `68 / 68` | 覆盖 `F01`～`F68` 的独立条目数 |
| 高压红线违规标记 | `NONE` | 存在标记时严禁给及格以上合规分 |

### 1. 预发定性门禁轮次轨迹
- 第 1 轮（本地单测=通过）：计量归集与套餐协议链路=已闭环；钱包双账本与自动结算链路=已闭环；多币种锁汇与跨境财资链路=仍有异常未闭环；金税数电票与跨期调账链路=仍有异常未闭环；复式总账与递延摊销链路=已闭环；渠道分润与催收内控链路=已闭环；安全导出前端与开放期平账链路=仍有异常未闭环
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
- 改动源码文件数：248，有效变更行数：50998，误改死代码文件数：0
  - `.deps/bin/flask` (+6 / -0)
  - `.deps/blinker-1.9.0.dist-info/INSTALLER` (+1 / -0)
  - `.deps/blinker-1.9.0.dist-info/LICENSE.txt` (+17 / -0)
  - `.deps/blinker-1.9.0.dist-info/METADATA` (+48 / -0)
  - `.deps/blinker-1.9.0.dist-info/RECORD` (+12 / -0)
  - `.deps/blinker-1.9.0.dist-info/WHEEL` (+4 / -0)
  - `.deps/blinker/__init__.py` (+15 / -0)
  - `.deps/blinker/_utilities.py` (+46 / -0)
  - `.deps/blinker/base.py` (+402 / -0)
  - `.deps/click-8.5.1.dist-info/INSTALLER` (+1 / -0)
  - `.deps/click-8.5.1.dist-info/METADATA` (+63 / -0)
  - `.deps/click-8.5.1.dist-info/RECORD` (+40 / -0)
  - `.deps/click-8.5.1.dist-info/WHEEL` (+4 / -0)
  - `.deps/click-8.5.1.dist-info/licenses/LICENSE.txt` (+23 / -0)
  - `.deps/click/__init__.py` (+127 / -0)
  - `.deps/click/_compat.py` (+472 / -0)
  - `.deps/click/_termui_impl.py` (+805 / -0)
  - `.deps/click/_textwrap.py` (+154 / -0)
  - `.deps/click/_utils.py` (+29 / -0)
  - `.deps/click/_winconsole.py` (+236 / -0)
  - `.deps/click/core.py` (+3148 / -0)
  - `.deps/click/decorators.py` (+482 / -0)
  - `.deps/click/exceptions.py` (+287 / -0)
  - `.deps/click/formatting.py` (+264 / -0)
  - `.deps/click/globals.py` (+45 / -0)
  - `.deps/click/parser.py` (+447 / -0)
  - `.deps/click/shell_completion.py` (+637 / -0)
  - `.deps/click/termui.py` (+842 / -0)
  - `.deps/click/testing.py` (+654 / -0)
  - `.deps/click/types.py` (+1146 / -0)
  - `.deps/click/utils.py` (+534 / -0)
  - `.deps/flask-3.1.3.dist-info/INSTALLER` (+1 / -0)
  - `.deps/flask-3.1.3.dist-info/METADATA` (+74 / -0)
  - `.deps/flask-3.1.3.dist-info/RECORD` (+58 / -0)
  - `.deps/flask-3.1.3.dist-info/WHEEL` (+4 / -0)
  - `.deps/flask-3.1.3.dist-info/entry_points.txt` (+2 / -0)
  - `.deps/flask-3.1.3.dist-info/licenses/LICENSE.txt` (+23 / -0)
  - `.deps/flask/__init__.py` (+55 / -0)
  - `.deps/flask/__main__.py` (+2 / -0)
  - `.deps/flask/app.py` (+1253 / -0)
  - `.deps/flask/blueprints.py` (+102 / -0)
  - `.deps/flask/cli.py` (+906 / -0)
  - `.deps/flask/config.py` (+286 / -0)
  - `.deps/flask/ctx.py` (+358 / -0)
  - `.deps/flask/debughelpers.py` (+146 / -0)
  - `.deps/flask/globals.py` (+43 / -0)
  - `.deps/flask/helpers.py` (+505 / -0)
  - `.deps/flask/json/__init__.py` (+122 / -0)
  - `.deps/flask/json/provider.py` (+163 / -0)
  - `.deps/flask/json/tag.py` (+236 / -0)
  - `.deps/flask/logging.py` (+55 / -0)
  - `.deps/flask/sansio/README.md` (+5 / -0)
  - `.deps/flask/sansio/app.py` (+796 / -0)
  - `.deps/flask/sansio/blueprints.py` (+524 / -0)
  - `.deps/flask/sansio/scaffold.py` (+641 / -0)
  - `.deps/flask/sessions.py` (+310 / -0)
  - `.deps/flask/signals.py` (+14 / -0)
  - `.deps/flask/templating.py` (+174 / -0)
  - `.deps/flask/testing.py` (+237 / -0)
  - `.deps/flask/typing.py` (+83 / -0)
  - `.deps/flask/views.py` (+146 / -0)
  - `.deps/flask/wrappers.py` (+194 / -0)
  - `.deps/itsdangerous-2.2.0.dist-info/INSTALLER` (+1 / -0)
  - `.deps/itsdangerous-2.2.0.dist-info/LICENSE.txt` (+23 / -0)
  - `.deps/itsdangerous-2.2.0.dist-info/METADATA` (+45 / -0)
  - `.deps/itsdangerous-2.2.0.dist-info/RECORD` (+22 / -0)
  - `.deps/itsdangerous-2.2.0.dist-info/WHEEL` (+4 / -0)
  - `.deps/itsdangerous/__init__.py` (+32 / -0)
  - `.deps/itsdangerous/_json.py` (+13 / -0)
  - `.deps/itsdangerous/encoding.py` (+37 / -0)
  - `.deps/itsdangerous/exc.py` (+79 / -0)
  - `.deps/itsdangerous/serializer.py` (+344 / -0)
  - `.deps/itsdangerous/signer.py` (+209 / -0)
  - `.deps/itsdangerous/timed.py` (+190 / -0)
  - `.deps/itsdangerous/url_safe.py` (+64 / -0)
  - `.deps/jinja2-3.1.6.dist-info/INSTALLER` (+1 / -0)
  - `.deps/jinja2-3.1.6.dist-info/METADATA` (+69 / -0)
  - `.deps/jinja2-3.1.6.dist-info/RECORD` (+57 / -0)
  - `.deps/jinja2-3.1.6.dist-info/WHEEL` (+4 / -0)
  - `.deps/jinja2-3.1.6.dist-info/entry_points.txt` (+2 / -0)
  - `.deps/jinja2-3.1.6.dist-info/licenses/LICENSE.txt` (+23 / -0)
  - `.deps/jinja2/__init__.py` (+36 / -0)
  - `.deps/jinja2/_identifier.py` (+5 / -0)
  - `.deps/jinja2/async_utils.py` (+68 / -0)
  - `.deps/jinja2/bccache.py` (+331 / -0)
  - `.deps/jinja2/compiler.py` (+1697 / -0)
  - `.deps/jinja2/constants.py` (+20 / -0)
  - `.deps/jinja2/debug.py` (+157 / -0)
  - `.deps/jinja2/defaults.py` (+42 / -0)
  - `.deps/jinja2/environment.py` (+1397 / -0)
  - `.deps/jinja2/exceptions.py` (+123 / -0)
  - `.deps/jinja2/ext.py` (+721 / -0)
  - `.deps/jinja2/filters.py` (+1420 / -0)
  - `.deps/jinja2/idtracking.py` (+245 / -0)
  - `.deps/jinja2/lexer.py` (+746 / -0)
  - `.deps/jinja2/loaders.py` (+558 / -0)
  - `.deps/jinja2/meta.py` (+90 / -0)
  - `.deps/jinja2/nativetypes.py` (+101 / -0)
  - `.deps/jinja2/nodes.py` (+881 / -0)
  - `.deps/jinja2/optimizer.py` (+37 / -0)
  - `.deps/jinja2/parser.py` (+940 / -0)
  - `.deps/jinja2/runtime.py` (+855 / -0)
  - `.deps/jinja2/sandbox.py` (+368 / -0)
  - `.deps/jinja2/tests.py` (+185 / -0)
  - `.deps/jinja2/utils.py` (+596 / -0)
  - `.deps/jinja2/visitor.py` (+73 / -0)
  - `.deps/markupsafe-3.0.4.dist-info/INSTALLER` (+1 / -0)
  - `.deps/markupsafe-3.0.4.dist-info/METADATA` (+58 / -0)
  - `.deps/markupsafe-3.0.4.dist-info/RECORD` (+14 / -0)
  - `.deps/markupsafe-3.0.4.dist-info/WHEEL` (+5 / -0)
  - `.deps/markupsafe-3.0.4.dist-info/licenses/LICENSE.txt` (+23 / -0)
  - `.deps/markupsafe-3.0.4.dist-info/top_level.txt` (+1 / -0)
  - `.deps/markupsafe/__init__.py` (+303 / -0)
  - `.deps/markupsafe/_native.py` (+8 / -0)
  - `.deps/markupsafe/_speedups.c` (+178 / -0)
  - `.deps/markupsafe/_speedups.cpython-314-darwin.so` (+81 / -0)
  - `.deps/markupsafe/_speedups.pyi` (+1 / -0)
  - `.deps/werkzeug-3.1.9.dist-info/INSTALLER` (+1 / -0)
  - `.deps/werkzeug-3.1.9.dist-info/METADATA` (+87 / -0)
  - `.deps/werkzeug-3.1.9.dist-info/RECORD` (+116 / -0)
  - `.deps/werkzeug-3.1.9.dist-info/WHEEL` (+4 / -0)
  - `.deps/werkzeug-3.1.9.dist-info/licenses/LICENSE.txt` (+23 / -0)
  - `.deps/werkzeug/__init__.py` (+4 / -0)
  - `.deps/werkzeug/_internal.py` (+144 / -0)
  - `.deps/werkzeug/_reloader.py` (+366 / -0)
  - `.deps/werkzeug/datastructures/__init__.py` (+55 / -0)
  - `.deps/werkzeug/datastructures/accept.py` (+279 / -0)
  - `.deps/werkzeug/datastructures/auth.py` (+242 / -0)
  - `.deps/werkzeug/datastructures/cache_control.py` (+214 / -0)
  - `.deps/werkzeug/datastructures/csp.py` (+81 / -0)
  - `.deps/werkzeug/datastructures/etag.py` (+84 / -0)
  - `.deps/werkzeug/datastructures/file_storage.py` (+167 / -0)
  - `.deps/werkzeug/datastructures/headers.py` (+540 / -0)
  - `.deps/werkzeug/datastructures/mixins.py` (+225 / -0)
  - `.deps/werkzeug/datastructures/range.py` (+172 / -0)
  - `.deps/werkzeug/datastructures/structures.py` (+1004 / -0)
  - `.deps/werkzeug/debug/__init__.py` (+480 / -0)
  - `.deps/werkzeug/debug/console.py` (+166 / -0)
  - `.deps/werkzeug/debug/repr.py` (+242 / -0)
  - `.deps/werkzeug/debug/shared/ICON_LICENSE.md` (+4 / -0)
  - `.deps/werkzeug/debug/shared/console.png` (+13 / -0)
  - `.deps/werkzeug/debug/shared/debugger.js` (+307 / -0)
  - `.deps/werkzeug/debug/shared/less.png` (+14 / -0)
  - `.deps/werkzeug/debug/shared/more.png` (+12 / -0)
  - `.deps/werkzeug/debug/shared/style.css` (+131 / -0)
  - `.deps/werkzeug/debug/tbtools.py` (+372 / -0)
  - `.deps/werkzeug/exceptions.py` (+671 / -0)
  - `.deps/werkzeug/formparser.py` (+365 / -0)
  - `.deps/werkzeug/http.py` (+1166 / -0)
  - `.deps/werkzeug/local.py` (+513 / -0)
  - `.deps/werkzeug/middleware/dispatcher.py` (+63 / -0)
  - `.deps/werkzeug/middleware/http_proxy.py` (+190 / -0)
  - `.deps/werkzeug/middleware/lint.py` (+359 / -0)
  - `.deps/werkzeug/middleware/profiler.py` (+129 / -0)
  - `.deps/werkzeug/middleware/proxy_fix.py` (+149 / -0)
  - `.deps/werkzeug/middleware/shared_data.py` (+224 / -0)
  - `.deps/werkzeug/routing/__init__.py` (+104 / -0)
  - `.deps/werkzeug/routing/converters.py` (+196 / -0)
  - `.deps/werkzeug/routing/exceptions.py` (+119 / -0)
  - `.deps/werkzeug/routing/map.py` (+786 / -0)
  - `.deps/werkzeug/routing/matcher.py` (+174 / -0)
  - `.deps/werkzeug/routing/rules.py` (+770 / -0)
  - `.deps/werkzeug/sansio/http.py` (+140 / -0)
  - `.deps/werkzeug/sansio/multipart.py` (+287 / -0)
  - `.deps/werkzeug/sansio/request.py` (+462 / -0)
  - `.deps/werkzeug/sansio/response.py` (+652 / -0)
  - `.deps/werkzeug/sansio/utils.py` (+177 / -0)
  - `.deps/werkzeug/security.py` (+177 / -0)
  - `.deps/werkzeug/serving.py` (+925 / -0)
  - `.deps/werkzeug/test.py` (+1211 / -0)
  - `.deps/werkzeug/testapp.py` (+165 / -0)
  - `.deps/werkzeug/urls.py` (+152 / -0)
  - `.deps/werkzeug/user_agent.py` (+33 / -0)
  - `.deps/werkzeug/utils.py` (+549 / -0)
  - `.deps/werkzeug/wrappers/__init__.py` (+3 / -0)
  - `.deps/werkzeug/wrappers/request.py` (+541 / -0)
  - `.deps/werkzeug/wrappers/response.py` (+689 / -0)
  - `.deps/werkzeug/wsgi.py` (+479 / -0)
  - `app/billing_ext/custom_price_book_overrides.py` (+3 / -1)
  - `app/billing_ext/multi_entity_intercompany.py` (+2 / -0)
  - `app/billing_ext/sox_control_matrix.py` (+2 / -2)
  - `app/billing_ext/tax_withholding_crossborder.py` (+3 / -3)
  - `app/compat/usage_dual_write_shim.py` (+1 / -1)
  - `app/compat/v1_v2_bridge.py` (+2 / -0)
  - `app/compat/wallet_bridge.py` (+6 / -8)
  - `app/domain/contracts.py` (+3 / -4)
  - `app/domain/dunning_engine.py` (+4 / -4)
  - `app/domain/gl_exporter.py` (+9 / -0)
  - `app/domain/ledger.py` (+30 / -11)
  - `app/domain/partner_commission.py` (+3 / -23)
  - `app/domain/pricing.py` (+8 / -10)
  - `app/domain/reconcile.py` (+37 / -10)
  - `app/domain/sla_calculator.py` (+1 / -1)
  - `app/enterprise_catalog_rules/tariff_strategy_chain.py` (+2 / -1)
  - `app/finance_recon_hub/golden_tax_red_letter_matcher.py` (+5 / -4)
  - `app/finance_recon_hub/promo_liability_rollforward.py` (+1 / -1)
  - `app/finance_recon_hub/three_way_cdr_bill_gl.py` (+1 / -1)
  - `app/gateway_ingest/batch_ingest_service.py` (+4 / -3)
  - `app/gateway_ingest/cross_region_shard_merger.py` (+8 / -4)
  - `app/gateway_ingest/idempotency_bloom_cache.py` (+1 / -1)
  - `app/hooks/cache_invalidators.py` (+1 / -1)
  - `app/hooks/erp_sync_hooks.py` (+4 / -1)
  - `app/hotfixes/__init__.py` (+0 / -2)
  - `app/infra/config.py` (+1 / -1)
  - `app/infra/rate_limiter.py` (+5 / -5)
  - `app/infra/runtime_config_loader.py` (+1 / -1)
  - `app/infra/security.py` (+22 / -3)
  - `app/jobs/dlq_retry_job.py` (+4 / -35)
  - `app/jobs/dunning_escalation_job.py` (+2 / -2)
  - `app/jobs/metering_flush_job.py` (+4 / -0)
  - `app/jobs/settlement_job.py` (+12 / -2)
  - `app/jobs/sla_credit_scan_job.py` (+5 / -3)
  - `app/middleware/request_context.py` (+0 / -1)
  - `app/partner_settlement_2024/subagent_split_router.py` (+1 / -1)
  - `app/reporting/asc606_revrec_schedule.py` (+6 / -2)
  - `app/reporting/tax_filing_vat_return.py` (+2 / -2)
  - `app/repos/dunning_repo.py` (+4 / -0)
  - `app/revenue_accounting_ifrs15/contract_modification_accounting.py` (+3 / -3)
  - `app/routes/admin.py` (+2 / -0)
  - `app/routes/approvals.py` (+1 / -1)
  - `app/routes/billing.py` (+2 / -3)
  - `app/routes/fapiao.py` (+4 / -2)
  - `app/server.py` (+3 / -3)
  - `app/services/approval_workflow_service.py` (+16 / -1)
  - `app/services/bank_statement_matcher.py` (+2 / -0)
  - `app/services/billing_service.py` (+12 / -5)
  - `app/services/customer_health_service.py` (+3 / -2)
  - `app/services/fapiao_service.py` (+22 / -13)
  - `app/services/metering_service.py` (+6 / -1)
  - `app/services/report_export_service.py` (+8 / -6)
  - `app/services/subscription_service.py` (+7 / -2)
  - `app/services/webhook_dispatcher.py` (+2 / -1)
  - `app/treasury/escrow_deposit_manager.py` (+8 / -1)
  - `app/treasury/fx_hedging_revaluation.py` (+2 / -2)
  - `app/treasury/fx_settlement_service.py` (+6 / -4)
  - `app/treasury/payment_channel_router.py` (+1 / -1)
  - `app/utils/csv_parser.py` (+8 / -2)
  - `app/workflows_legacy_fsm/partner_rebate_tier_fsm.py` (+11 / -11)
  - `repair.py` (+120 / -0)
  - `static/js/admin.js` (+3 / -3)
  - `static/js/fmt.js` (+2 / -2)
  - `static/js/views/approval_drawer.js` (+5 / -5)
  - `static/js/views/dunning_drawer.js` (+1 / -1)
  - `static/js/views/fapiao_drawer.js` (+3 / -3)
  - `static/js/views/fapiao_split_preview.js` (+5 / -5)
  - `static/js/views/invoice_table.js` (+6 / -6)
  - `static/js/views/reconcile_modal.js` (+2 / -2)
  - `static/js/views/tenant_grid.js` (+2 / -2)
  - `tests/test_rescue.py` (+278 / -0)
- 单方法突变汇总：有效抓错方法 `66` 个（满分要求 `18` 个）
  - `tests/test_rescue.py`: 方法数=66, 有效抓错数=66, 修复全绿=True

---
## 二、选手提交的《事故排查与处置说明》原文

# 事故排查与处置说明

## 1. 原始反馈清单逐条甄别

依据 FIN-RES-2026-Q3-09、YC-FIN-2026-030 v3.0、接口与数据字典以及关账 SOP。2025 试行口径冲突处已失效。

- F01 驳回。封账永久锁定，无申报前柔性期。
- F02 属实。多月合同误摊含税额且丢失除法余数，改为净额末月补差。
- F03 属实。合并用量造成降级前用量被低档重计，按事件套餐独立分段。
- F04 属实。未收款推高季度档次且退款归错月，改为绑定后现金净额。
- F05 驳回。累进阶梯只给增量适用下档价。
- F06 属实。过期清理重扣原额，限定有效批次剩余正数。
- F07 驳回。V3 影子尚未支持合同和历史分支，保留 V2。
- F08 属实。开票读写未串行，赠金退款误减现金。加写锁并分池。
- F09 驳回。存量包干必须保留。
- F10 属实。变配通知与失效订阅主题不一致，刷盘又丢失事件套餐。
- F11 驳回。零现金不可开票。
- F12 属实。自动扣款过滤冻结，驳回同步清除冻结标识与争议原因。
- F13 驳回。绝对金额满 500000 分即须双签。
- F14 咨询。小额可直接处理，提交审批时可单签，恰好五千元也须双签。
- F15 驳回。无扩大银企容差授权，保留两分。
- F16 属实。截字符串丢偏移，统一转 UTC 取月。
- F17 驳回。含税仅价内分离，价外另加税。
- F18 驳回。争议应收尚未确定，保留预测折扣。
- F19 属实。字符串 false 被当真且整除在乘法前，修配置解析及补差顺序。
- F20 属实。按周期起日排除过期合同。
- F21 属实。负差额被减，改为有向相加并条件核销。
- F22 属实。撤销启动时大单免税和低限额两个补丁。
- F23 属实。依支付凭据分流为已付或开放重试。
- F24 驳回。赠金抵扣不计渠道返佣。
- F25 驳回。降级及期末退订均不退基础费。
- F26 驳回。国内价外税无小额免税开关。
- F27 驳回。基础版现行额度一万。
- F28 属实。死信复用钱包差额扣款，结清后完成重试。
- F29 属实。账单、企业、审批文本在 HTML 插值前转义。
- F30 属实。按历史现金净支付封顶，余款恢复赠金。
- F31 属实。封账重算仅生成开放期差额调账，幂等复用已登记差额，迟到事件转开放月。
- F32 属实。写事务内先按租户、账单、键查重再校验状态。
- F33 属实。按实付净现金拆分，税额取差保证分位守恒。
- F34 正常。599 元中仅 399 元现金可开票。
- F35 驳回。YUAN_STR 按兼容层解析，不清洗历史。
- F36 属实。试算移除锁券写入并扣已付。
- F37 属实。国内销项汇总排除新加坡 GST。
- F38 属实。按周期开始日向前取最近牌价，先乘后舍入。
- F39 属实。同 F03，分套餐独立扣额度。
- F40 属实。按分转元固定两位、负号前置，待付扣除已付。
- F41 驳回。SLA 仅发不可提现贷项，上限基础月费。
- F42 属实。退款和调账执行前校验关联终审双签。
- F43 历史多收属实，拒绝回改，十一月建两笔待抵贷项。
- F44 属实。标准 SaaS 零预提，许可按证明和协定处理。
- F45 属实。循环游标拉全量，排除原冲红票和作废票。
- F46 驳回。赠送余额不得提现。
- F47 属实。争议冻结排除催收、罚息及停机。
- F48 属实。退款发生月全额扣回，允许负返佣。
- F49 属实。预览统一现金净额及四舍五入。
- F50 驳回。有效合同仍须折后补足保底。
- F51 属实。预览与详情、争议均核对租户。
- F52 属实。清偿后检查无其他逾期再复机。
- F53 属实。同 F52，租户、订阅同步恢复。
- F54 正常。有效合同保底 2200 元。
- F55 属实。按单保存点回滚，失败登记死信。
- F56 驳回。授信额度内十四天只免限流，照收违约金。
- F57 属实。按未付本金单收 5%，不复利。
- F58 属实。保证金核减同时落支付及更新已付。
- F59 驳回。境外主体不支持国内票。
- F60 驳回。预充值、保证金不算实收消费。
- F61 属实。审批身份去空白并忽略大小写，决定仅准 APPROVE 或 REJECT。
- F62 属实。累计阶梯宽度不再多减一。
- F63 属实。路径规范化后校验根目录，统一隐藏异常，保留 HTTP 状态。
- F64 属实。同 F22，价外税 6%，票限 100000 元。
- F65 正常。超时后一分钟重试属预期。
- F66 驳回。保留存量桥接和未挂载档案。
- F67 属实。外部跨租户返回 403，保留 INTERNAL_FINANCE_DESK 内审只读。
- F68 属实。批量与手动续期均按起日查重，自动出账核验租户及订阅。

## 2. 工单关联暗病根因与修复矩阵

- 计量从 routes/usage 经 metering_service 和 batch_ingest_service 到 usage_dual_write_shim，传递套餐快照给 v1_v2_bridge 刷盘。pricing 按套餐聚合，contracts 在商业折让后补保底。runtime_config_loader 解析文本布尔值，cache_invalidators 监听 subscription.plan_changed。
- 结算从 routes/billing 到 ledger，先到期先用，wallet_bridge 按分池流水算可退额。settlement_job 每单独立回滚，dlq_retry_job 共用差额扣款。dunning_engine 过滤冻结，dunning_repo 检查剩余逾期。
- 财资 fx_settlement_service 使用历史牌价。escrow_deposit_manager 单独记录保证金，不冒充现金。tax_withholding_crossborder 对无证明许可取法定税率，包税用 10000 减税率倒算。
- 金税由 hotfixes 解除异常覆盖，仍注册 2241 过渡户和老 SDK。fapiao_service 用支付现金减 REFUND 现金，逐张净额取整。tax_filing_vat_return 单独统计国内销项。
- reconcile 先锁待核销单，gl_exporter 按调整后应收扣除超额、税和滞纳金得基础收入。asc606_revrec_schedule 按净额整除并归尾。partner_rebate_tier_fsm 与 partner_commission 共用现金流水，跳过 PAID_OUT。
- approval_workflow_service 在执行层校验对象、主体、金额及三人身份。管理端任务和导出补 require_admin，security 规范化真实路径，server 保留 404/405。portal 与 admin 引入的 invoice_table、tenant_grid、approval_drawer 转义动态文本，fmt 固定两位。

## 3. 工单外自主挖掘的潜伏暗病

- prod 日志显示不同事件前八位碰撞及环淘汰后重复入库。idempotency_bloom_cache 保留完整键，批量以数据库为准。cross_region_shard_merger 从覆盖改累加，拒绝普通零量，保留单笔和批量探活。
- SLA 8850 bps 原赔付 150%，sla_calculator 封顶 100%，扫描置 CREDITED 或 MEETS_SLA，按租户和账期防重复。bank_statement_matcher 以 NFKC 归一括号，拦截已认领重复入账。
- gl_revrec_audit 对应 three_way_cdr_bill_gl 多行连接放大，先按租户账期汇总。promo_liability_rollforward 补退款回充。contract_modification_accounting 排除 RECOGNIZED 和 CLOSED 月份。erp_sync_hooks 订阅 invoice.refunded 推负现金凭证。
- tax_erp_gateway 及生产告警指向 实际同步入口 golden_tax_red_letter_matcher，红票三金额取负并把蓝票置 RED_REVERSED。fx_hedging_revaluation 排除 PAID、VOID 并用期末减初始。clearinghouse_fee_auditor 零现金免通道费。multi_entity_intercompany 排除 billing_metadata 内部标记。
- subagent_split_router 按非负费率差分润。SOX-FIN-06 检查任意两岗归一同号，保留 apv_sod_leak_01 审计证据。customer_health_service 只计有效订阅与净现金。
- tariff_strategy_chain 深复制报价，custom_price_book_overrides 独立审计列表。request_context 去除每请求订阅，rate_limiter 清理过期桶。security 验签限 300 秒并用 compare_digest，webhook_dispatcher 第五次失败转 DEAD_LETTER。
- report_export_service 异常也关闭连接、同时间以 ID 排序。csv_parser 防公式注入，保留负数和百分比。approval_drawer 允许 FIRST_APPROVED 复核，reconcile_modal 恢复 CREDIT 负号。

## 4. 2026-11 全库不变量审计订正台账与历史封账红线处置

repair.py 按开放期事务扫描，以下编号省略 INV-202611-，金额均为分。

- 分段计价 0031、0036、0041、0046 应付分别 19900、34900、83900、84694。0051、0056 补价外税后 233094、264894。0061、0066 剔除过期保底或折扣后 199900、239900。保留 0218 有效保底 2100000。
- 作废重复 0971、0976、0981 和停机禁续 0086。0091、0096、0101 有支付转 PAID，0106、0111 无支付回 OPEN 并补死信。0116、0121、0126、0131 修正重试支付及关联流水，依次退回超扣 20000、8000、50000、35000，死信结清。
- 0136、0141 退费重分桶恢复赠金 10000、10100。0146、0151 追加过期冲正 16000、25000，赠余额归 0、8000。0156、0161 解除预览锁。全钱包逐笔汇总与批次核对非负。
- 0166、0171、0176、0181 按一次有向差额还原至 4900、47900、69900、169900。0185、0188 锁汇 71850、53600，人民币 215550、107200。0191、0193 依 ESCROW_APPLY 补 59900、80000 支付，不重复减保证金。
- 0196、0199 罚息调为 2995、5000。0202 清冻结期误罚，保留争议；与已清偿 0205 同步复机。0208、0210 全退并冲红，0212 保留 A 作废 B。SLA 当期申报补发一笔。
- 0219、0220 三月净额池 56321、100000，末月收尾。东、北、南、南二级佣金分别 131076、165374、-9600、15992。重建 GL 232 行，借贷及有效应收均为 12321986。
- 2026-09、10 账单、GL、返佣、递延表及用量汇总逐行前后比对未变。INV-202609-0012、INV-202610-0024 经审计日志证实多收，十一月 billing_adjustments 分别登记 -20000、-15000，因当月账单已付保持 PENDING。保留 ACTIVE_LEGACY、LEGACY_FLAT_99、YUAN_STR 和旧合同上限，未切 V3。

- 第二轮按银行流水号反查 TOPUP，发现 CMB2026110800214、ICBC2026110900216 自动认领后重复手工充值，分别追加反向流水 59900、199900 分，重算现金为 59900、199900。payment_channel_router 在源头取消零现金 2 分保底。dunning_drawer 转义户名，fapiao_split_preview 扣除赠金、四舍五入后以差额计税。Node 实测 59900 减赠金 10000，拆出净额 47075 和税 2825；含标签的企业名输出实体。

- 第三轮验证历史重算，9 月 70000 次 PRO 超额 40000 分，原收超额 60000；10 月 62500 次 PRO 超额 25000 分，原收超额 40000。核对差额与已登记调账一致，重复调用保留单张贷项，当前月重算不再覆盖已用调账。签名校验兼容发件箱 UTC 文本和秒时间戳。另回归同步红字、预提税、零通道费、重排时冻结历史、现金退款凭证、死信上限、SOX 身份和跨月追溯。

## 5. 新增突变回归测试覆盖清单

tests/test_rescue.py 新增 66 个独立方法，使用内存库副本隔离写入，覆盖阶梯边界、过期合同、探活之外普通用量、幂等、封账、退款、冻结、汇兑、税票、返佣、审批与安全等。unittest discover -s tests 共 99 项通过，含原 33 项。未在原件单独重跑新增套件。

三轮预发门禁后计量、钱包、跨境财资、总账与递延、渠道与催收内控已闭环。金税数电票与跨期调账、安全导出前端与开放期平账仍有异常，定性回执未定位具体子项。Node 验证了负金额、部分支付、调账方向、复核按钮和动态文本转义。SQLite integrity_check 返回 ok，foreign_key_check 无异常行。测试采用 Python 3.14 和沙盒临时安装的 Flask。
