-- T28：为已完成私聊生图任务增加同聊天自动链接投递的持久状态。
-- 适用于已经执行过 20261210_t27_image_task_up.sql 的数据库；
-- 全新初始化请直接使用 server/sql/init.sql（已包含这些列）。
-- 回滚：执行 20261211_t28_image_delivery_down.sql。
--
-- 安全边界：
-- * recipient_key 只保存原始 wechat:private:<id>，仅供同聊天投递；
-- * account_id 是 64-hex readerAccountId（完整 reader 账号目录路径的 SHA-256）；
-- * delivery_id 是持久操作ID；没有原生服务器回执，结果不明只记 unconfirmed；
-- * 不保存提示词、结果图片字节或明文 token。

ALTER TABLE t_integration_image_task
    ADD COLUMN recipient_key VARCHAR(160) NOT NULL DEFAULT ''
        COMMENT '原始授权私聊 key；只用于同聊天自动投递' AFTER chat_scope,
    ADD COLUMN account_id VARCHAR(64) NOT NULL DEFAULT ''
        COMMENT 'readerAccountId：完整 reader 账号目录路径的 SHA-256' AFTER recipient_key,
    ADD COLUMN delivery_state VARCHAR(20) NOT NULL DEFAULT 'pending'
        COMMENT 'pending/checking/sending/accepted/unconfirmed/rejected/skipped'
        AFTER error_code,
    ADD COLUMN delivery_id VARCHAR(80) NOT NULL DEFAULT ''
        COMMENT '持久投递操作ID' AFTER delivery_state,
    ADD COLUMN delivery_error VARCHAR(64) NOT NULL DEFAULT ''
        COMMENT '稳定脱敏投递结果码' AFTER delivery_id,
    ADD COLUMN delivery_attempted_at DATETIME NULL
        COMMENT '提交原生发送前的时间' AFTER delivery_error,
    ADD COLUMN delivery_finished_at DATETIME NULL
        COMMENT '投递终态时间' AFTER delivery_attempted_at,
    ADD COLUMN next_poll_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        COMMENT '后台下一次轮询时间' AFTER last_poll_at,
    ADD KEY idx_integration_image_status_next (status, next_poll_at),
    ADD KEY idx_integration_image_delivery (delivery_state);
