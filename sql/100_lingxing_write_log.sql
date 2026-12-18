-- 100_lingxing_write_log.sql
-- 领星回写审计日志：本项目第一条「写回领星」能力（采购单单据备注）的留痕表。
-- 设计约束（AGENTS §10.1 / §10.5）：
--   1) 回写必须单独审批、单独触发，不进夜间自动流水线；
--   2) 每次调用都要能回答「谁、什么时候、把哪个单号的备注从什么改成了什么」。
-- 只追加对象，不改任何既有表。

DO $$
BEGIN
    IF to_regclass('meta.lingxing_write_log') IS NULL THEN
        CREATE TABLE meta.lingxing_write_log (
            write_log_id  bigserial PRIMARY KEY,
            source_system text NOT NULL DEFAULT 'lingxing',
            api_path      text NOT NULL,
            order_sn      text,
            old_value     text,
            new_value     text,
            request_body  jsonb,
            response_body jsonb,
            request_id    text,
            success       boolean NOT NULL,
            error_message text,
            run_id        text,
            operator      text NOT NULL DEFAULT current_user,
            created_at    timestamptz NOT NULL DEFAULT now()
        );
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_lingxing_write_log_order_sn
    ON meta.lingxing_write_log (order_sn);
CREATE INDEX IF NOT EXISTS idx_lingxing_write_log_created_at
    ON meta.lingxing_write_log (created_at DESC);

COMMENT ON TABLE meta.lingxing_write_log IS
    '领星写回审计日志。当前唯一来源：scripts/push_purchase_order_remark.py（采购单单据备注）。';
COMMENT ON COLUMN meta.lingxing_write_log.old_value IS '写入前读取到的原备注（来自领星实时读取，非数据库缓存）';
COMMENT ON COLUMN meta.lingxing_write_log.new_value IS '本次写入的备注内容';
COMMENT ON COLUMN meta.lingxing_write_log.request_id IS '领星返回的 request_id，用于对齐接口日志';

-- 只读给 BI/AI 没有意义（备注属业务内部操作痕迹），不额外授权。
