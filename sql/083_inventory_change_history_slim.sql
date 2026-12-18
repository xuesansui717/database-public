-- 库存变化历史窄化：把90天前历史行的前后JSON裁剪为余额字段口径（与081后的新写入口径一致）。
-- 本迁移只创建重写函数与前后对比视图，不执行重写；重写由维护窗口手动分批执行。
BEGIN;

-- 余额字段清单与 sync_lingxing_inventory.py 的 _balance_json_sql 保持一致。
CREATE OR REPLACE VIEW dwd.v_inventory_balance_change_slim_preview AS
SELECT inventory_change_id,
       inventory_domain,
       change_type,
       pg_size_pretty((length(previous_values::text) + length(current_values::text))::bigint) AS current_json_size,
       pg_size_pretty(
           (length(CASE WHEN inventory_domain = 'fba'
                 THEN jsonb_strip_nulls(jsonb_build_object(
                     'afn_fulfillable_quantity', (previous_values->>'afn_fulfillable_quantity')::bigint,
                     'reserved_fc_transfers', (previous_values->>'reserved_fc_transfers')::bigint,
                     'reserved_fc_processing', (previous_values->>'reserved_fc_processing')::bigint,
                     'reserved_customerorders', (previous_values->>'reserved_customerorders')::bigint,
                     'total_fulfillable_quantity', (previous_values->>'total_fulfillable_quantity')::bigint,
                     'afn_reserved_quantity', (previous_values->>'afn_reserved_quantity')::bigint,
                     'afn_unsellable_quantity', (previous_values->>'afn_unsellable_quantity')::bigint,
                     'afn_inbound_working_quantity', (previous_values->>'afn_inbound_working_quantity')::bigint,
                     'afn_inbound_shipped_quantity', (previous_values->>'afn_inbound_shipped_quantity')::bigint,
                     'afn_inbound_receiving_quantity', (previous_values->>'afn_inbound_receiving_quantity')::bigint,
                     'afn_erp_real_shipped_quantity', (previous_values->>'afn_erp_real_shipped_quantity')::bigint,
                     'afn_researching_quantity', (previous_values->>'afn_researching_quantity')::bigint,
                     'stock_cost_total', (previous_values->>'stock_cost_total')::numeric,
                     'cost', (previous_values->>'cost')::numeric))::text
                ELSE jsonb_strip_nulls(jsonb_build_object(
                     'product_total', (previous_values->>'product_total')::bigint,
                     'product_valid_num', (previous_values->>'product_valid_num')::bigint,
                     'expect_valid_num', (previous_values->>'expect_valid_num')::bigint,
                     'product_bad_num', (previous_values->>'product_bad_num')::bigint,
                     'product_qc_num', (previous_values->>'product_qc_num')::bigint,
                     'product_lock_num', (previous_values->>'product_lock_num')::bigint,
                     'good_lock_num', (previous_values->>'good_lock_num')::bigint,
                     'bad_lock_num', (previous_values->>'bad_lock_num')::bigint,
                     'quantity_receive', (previous_values->>'quantity_receive')::bigint,
                     'expect_pending_num', (previous_values->>'expect_pending_num')::bigint,
                     'product_onway', (previous_values->>'product_onway')::bigint,
                     'available_inventory_box_qty', (previous_values->>'available_inventory_box_qty')::bigint,
                     'stock_cost_total', (previous_values->>'stock_cost_total')::numeric))::text
           END)
           + length(CASE WHEN inventory_domain = 'fba'
                 THEN jsonb_strip_nulls(jsonb_build_object(
                     'afn_fulfillable_quantity', (current_values->>'afn_fulfillable_quantity')::bigint,
                     'reserved_fc_transfers', (current_values->>'reserved_fc_transfers')::bigint,
                     'reserved_fc_processing', (current_values->>'reserved_fc_processing')::bigint,
                     'reserved_customerorders', (current_values->>'reserved_customerorders')::bigint,
                     'total_fulfillable_quantity', (current_values->>'total_fulfillable_quantity')::bigint,
                     'afn_reserved_quantity', (current_values->>'afn_reserved_quantity')::bigint,
                     'afn_unsellable_quantity', (current_values->>'afn_unsellable_quantity')::bigint,
                     'afn_inbound_working_quantity', (current_values->>'afn_inbound_working_quantity')::bigint,
                     'afn_inbound_shipped_quantity', (current_values->>'afn_inbound_shipped_quantity')::bigint,
                     'afn_inbound_receiving_quantity', (current_values->>'afn_inbound_receiving_quantity')::bigint,
                     'afn_erp_real_shipped_quantity', (current_values->>'afn_erp_real_shipped_quantity')::bigint,
                     'afn_researching_quantity', (current_values->>'afn_researching_quantity')::bigint,
                     'stock_cost_total', (current_values->>'stock_cost_total')::numeric,
                     'cost', (current_values->>'cost')::numeric))::text
                ELSE jsonb_strip_nulls(jsonb_build_object(
                     'product_total', (current_values->>'product_total')::bigint,
                     'product_valid_num', (current_values->>'product_valid_num')::bigint,
                     'expect_valid_num', (current_values->>'expect_valid_num')::bigint,
                     'product_bad_num', (current_values->>'product_bad_num')::bigint,
                     'product_qc_num', (current_values->>'product_qc_num')::bigint,
                     'product_lock_num', (current_values->>'product_lock_num')::bigint,
                     'good_lock_num', (current_values->>'good_lock_num')::bigint,
                     'bad_lock_num', (current_values->>'bad_lock_num')::bigint,
                     'quantity_receive', (current_values->>'quantity_receive')::bigint,
                     'expect_pending_num', (current_values->>'expect_pending_num')::bigint,
                     'product_onway', (current_values->>'product_onway')::bigint,
                     'available_inventory_box_qty', (current_values->>'available_inventory_box_qty')::bigint,
                     'stock_cost_total', (current_values->>'stock_cost_total')::numeric))::text
           END))::bigint
       ) AS slim_json_size
FROM dwd.fact_inventory_balance_change
WHERE change_type = 'changed';

COMMENT ON VIEW dwd.v_inventory_balance_change_slim_preview IS
    '历史窄化预览：对比changed行现有JSON与余额字段口径JSON的大小，重写前评估收益';

-- 分批重写90天前的changed行。逐行重建前后JSON为余额字段口径；
-- initial/removed行不动（initial本就只有current、removed只有previous）。
-- 只处理 changed_at < now()-grace_days 的行，最近窗口保持原样。
CREATE OR REPLACE PROCEDURE dwd.slim_inventory_balance_change_history(
    p_grace_days integer DEFAULT 90,
    p_batch_rows integer DEFAULT 10000,
    p_pause_seconds numeric DEFAULT 0.5
)
LANGUAGE plpgsql
AS $$
DECLARE
    v_cutoff timestamptz := now() - (p_grace_days || ' days')::interval;
    v_updated bigint := 0;
    v_batch_updated bigint;
BEGIN
    IF p_grace_days < 30 THEN
        RAISE EXCEPTION 'grace期过短（%天），拒绝执行', p_grace_days;
    END IF;
    LOOP
        WITH targets AS (
            SELECT inventory_change_id
            FROM dwd.fact_inventory_balance_change
            WHERE change_type = 'changed'
              AND changed_at < v_cutoff
              AND (previous_values ? 'average_age'
                   OR current_values ? 'average_age'
                   OR previous_values ? 'sell_through'
                   OR current_values ? 'sell_through'
                   OR previous_values ? 'recommended_action'
                   OR current_values ? 'recommended_action'
                   OR length(previous_values::text) + length(current_values::text) > 800)
            ORDER BY inventory_change_id
            LIMIT p_batch_rows
            FOR UPDATE SKIP LOCKED
        )
        UPDATE dwd.fact_inventory_balance_change h
           SET previous_values = CASE WHEN h.inventory_domain = 'fba'
                 THEN jsonb_strip_nulls(jsonb_build_object(
                     'afn_fulfillable_quantity', (h.previous_values->>'afn_fulfillable_quantity')::bigint,
                     'reserved_fc_transfers', (h.previous_values->>'reserved_fc_transfers')::bigint,
                     'reserved_fc_processing', (h.previous_values->>'reserved_fc_processing')::bigint,
                     'reserved_customerorders', (h.previous_values->>'reserved_customerorders')::bigint,
                     'total_fulfillable_quantity', (h.previous_values->>'total_fulfillable_quantity')::bigint,
                     'afn_reserved_quantity', (h.previous_values->>'afn_reserved_quantity')::bigint,
                     'afn_unsellable_quantity', (h.previous_values->>'afn_unsellable_quantity')::bigint,
                     'afn_inbound_working_quantity', (h.previous_values->>'afn_inbound_working_quantity')::bigint,
                     'afn_inbound_shipped_quantity', (h.previous_values->>'afn_inbound_shipped_quantity')::bigint,
                     'afn_inbound_receiving_quantity', (h.previous_values->>'afn_inbound_receiving_quantity')::bigint,
                     'afn_erp_real_shipped_quantity', (h.previous_values->>'afn_erp_real_shipped_quantity')::bigint,
                     'afn_researching_quantity', (h.previous_values->>'afn_researching_quantity')::bigint,
                     'stock_cost_total', (h.previous_values->>'stock_cost_total')::numeric,
                     'cost', (h.previous_values->>'cost')::numeric))
                 ELSE jsonb_strip_nulls(jsonb_build_object(
                     'product_total', (h.previous_values->>'product_total')::bigint,
                     'product_valid_num', (h.previous_values->>'product_valid_num')::bigint,
                     'expect_valid_num', (h.previous_values->>'expect_valid_num')::bigint,
                     'product_bad_num', (h.previous_values->>'product_bad_num')::bigint,
                     'product_qc_num', (h.previous_values->>'product_qc_num')::bigint,
                     'product_lock_num', (h.previous_values->>'product_lock_num')::bigint,
                     'good_lock_num', (h.previous_values->>'good_lock_num')::bigint,
                     'bad_lock_num', (h.previous_values->>'bad_lock_num')::bigint,
                     'quantity_receive', (h.previous_values->>'quantity_receive')::bigint,
                     'expect_pending_num', (h.previous_values->>'expect_pending_num')::bigint,
                     'product_onway', (h.previous_values->>'product_onway')::bigint,
                     'available_inventory_box_qty', (h.previous_values->>'available_inventory_box_qty')::bigint,
                     'stock_cost_total', (h.previous_values->>'stock_cost_total')::numeric))
               END,
               current_values = CASE WHEN h.inventory_domain = 'fba'
                 THEN jsonb_strip_nulls(jsonb_build_object(
                     'afn_fulfillable_quantity', (h.current_values->>'afn_fulfillable_quantity')::bigint,
                     'reserved_fc_transfers', (h.current_values->>'reserved_fc_transfers')::bigint,
                     'reserved_fc_processing', (h.current_values->>'reserved_fc_processing')::bigint,
                     'reserved_customerorders', (h.current_values->>'reserved_customerorders')::bigint,
                     'total_fulfillable_quantity', (h.current_values->>'total_fulfillable_quantity')::bigint,
                     'afn_reserved_quantity', (h.current_values->>'afn_reserved_quantity')::bigint,
                     'afn_unsellable_quantity', (h.current_values->>'afn_unsellable_quantity')::bigint,
                     'afn_inbound_working_quantity', (h.current_values->>'afn_inbound_working_quantity')::bigint,
                     'afn_inbound_shipped_quantity', (h.current_values->>'afn_inbound_shipped_quantity')::bigint,
                     'afn_inbound_receiving_quantity', (h.current_values->>'afn_inbound_receiving_quantity')::bigint,
                     'afn_erp_real_shipped_quantity', (h.current_values->>'afn_erp_real_shipped_quantity')::bigint,
                     'afn_researching_quantity', (h.current_values->>'afn_researching_quantity')::bigint,
                     'stock_cost_total', (h.current_values->>'stock_cost_total')::numeric,
                     'cost', (h.current_values->>'cost')::numeric))
                 ELSE jsonb_strip_nulls(jsonb_build_object(
                     'product_total', (h.current_values->>'product_total')::bigint,
                     'product_valid_num', (h.current_values->>'product_valid_num')::bigint,
                     'expect_valid_num', (h.current_values->>'expect_valid_num')::bigint,
                     'product_bad_num', (h.current_values->>'product_bad_num')::bigint,
                     'product_qc_num', (h.current_values->>'product_qc_num')::bigint,
                     'product_lock_num', (h.current_values->>'product_lock_num')::bigint,
                     'good_lock_num', (h.current_values->>'good_lock_num')::bigint,
                     'bad_lock_num', (h.current_values->>'bad_lock_num')::bigint,
                     'quantity_receive', (h.current_values->>'quantity_receive')::bigint,
                     'expect_pending_num', (h.current_values->>'expect_pending_num')::bigint,
                     'product_onway', (h.current_values->>'product_onway')::bigint,
                     'available_inventory_box_qty', (h.current_values->>'available_inventory_box_qty')::bigint,
                     'stock_cost_total', (h.current_values->>'stock_cost_total')::numeric))
               END
         FROM targets t
         WHERE h.inventory_change_id = t.inventory_change_id;
        GET DIAGNOSTICS v_batch_updated = ROW_COUNT;
        EXIT WHEN v_batch_updated = 0;
        v_updated := v_updated + v_batch_updated;
        COMMIT;
        PERFORM pg_sleep(p_pause_seconds);
    END LOOP;
    RAISE NOTICE 'slim 完成: % 行', v_updated;
END;
$$;

COMMENT ON PROCEDURE dwd.slim_inventory_balance_change_history(integer, integer, numeric) IS
    '把90天前changed行的前后JSON重写为余额字段口径；执行前先用预览视图评估收益；不可逆';

COMMIT;
