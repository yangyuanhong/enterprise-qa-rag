-- T29 回滚：移除原生图片投递列/索引，保留 T28 链接投递状态。
-- 只应在停止后台线程并确认没有待图片投递任务后执行。

ALTER TABLE t_integration_image_task
    DROP INDEX idx_integration_image_state,
    DROP COLUMN image_finished_at,
    DROP COLUMN image_attempted_at,
    DROP COLUMN image_size,
    DROP COLUMN image_md5,
    DROP COLUMN image_path,
    DROP COLUMN image_error,
    DROP COLUMN image_state;
