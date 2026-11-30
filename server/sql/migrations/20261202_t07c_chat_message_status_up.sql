-- =============================================================
-- T07c 消息状态与安全渲染（MySQL 前向迁移）
--
-- 执行前提：
--   1. 已停止 Web/业务进程写入，并备份 MySQL；
--   2. 已在隔离库（如 db_enterprise_qa_t07c_migration）验证；
--   3. t_chat_session / t_chat_message 结构已存在（T07a/T07b 未改表结构）。
--
-- 本脚本只给 t_chat_message 增加 status / error_msg 两列，不删除、不重写任何
-- 历史数据。旧行自动回填 status='completed'、error_msg=''，旧代码忽略新列即可，
-- 旧历史继续按完成消息展示。
-- =============================================================

ALTER TABLE t_chat_message
    ADD COLUMN status VARCHAR(16) NOT NULL DEFAULT 'completed'
        COMMENT '状态：generating 生成中 / completed 完成 / failed 失败 / cancelled 取消'
        AFTER sources,
    ADD COLUMN error_msg VARCHAR(500) NOT NULL DEFAULT ''
        COMMENT '失败或中断原因，仅 failed / cancelled 使用'
        AFTER status;

-- 说明：
--   * 旧消息没有 status，迁移后统一为 completed，不会把历史当成“生成中”或“失败”；
--   * 生成中消息在进程崩溃后可能残留 generating，读取历史时由应用归一化为 failed，
--     本迁移不主动改写数据。
