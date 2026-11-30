-- T09/T11 回滚：删除集成导入幂等记录和受控上传暂存表。
-- 回滚会丢失集成 upload_id/幂等映射；已导入的文档和索引不受影响。
-- 执行前应停掉 MCP 集成调用，并确认没有待消费的 upload_id。

DROP TABLE IF EXISTS t_integration_import;
DROP TABLE IF EXISTS t_integration_upload;
