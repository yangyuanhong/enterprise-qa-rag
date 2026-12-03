-- T28 回滚：移除自动链接投递列和索引，保留 T27 任务表/历史状态。
-- 只应在停止 T28 后台线程并确认没有待投递任务后执行。

ALTER TABLE t_integration_image_task
    DROP INDEX idx_integration_image_delivery,
    DROP INDEX idx_integration_image_status_next,
    DROP COLUMN next_poll_at,
    DROP COLUMN delivery_finished_at,
    DROP COLUMN delivery_attempted_at,
    DROP COLUMN delivery_error,
    DROP COLUMN delivery_id,
    DROP COLUMN delivery_state,
    DROP COLUMN account_id,
    DROP COLUMN recipient_key;
