-- T27 回滚：删除私有生图任务表。
-- 该表不保存提示词/结果字节；删除前请确认没有待处理任务。

DROP TABLE IF EXISTS t_integration_image_task;
