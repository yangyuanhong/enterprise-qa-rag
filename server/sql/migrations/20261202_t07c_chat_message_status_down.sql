-- =============================================================
-- T07c 消息状态与安全渲染（回滚）
--
-- 警告：
--   * 执行前必须停止唯一业务进程，确认没有生成中的回答在写入；
--   * 备份 MySQL；回滚会丢弃 status / error_msg 两列，任何残留的
--     generating/failed/cancelled 状态信息都会丢失，旧代码按普通消息处理；
--   * 不会改动 content / sources / 会话 / 文档 / Chroma 数据。
-- =============================================================

ALTER TABLE t_chat_message
    DROP COLUMN error_msg,
    DROP COLUMN status;

-- 回滚到 T07c 之前后：
--   1. 旧代码（无状态字段）可正常读取历史；
--   2. 生成中/失败/取消的状态信息不再保留，刷新只显示已持久化的 content/sources。
