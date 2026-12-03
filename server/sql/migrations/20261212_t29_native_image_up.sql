-- T29：在 T28 自动链接投递之上增加原生图片投递状态。
-- 适用于已经执行过 20261211_t28_image_delivery_up.sql 的数据库；
-- 全新初始化请直接使用 server/sql/init.sql。
-- 回滚：执行 20261212_t29_native_image_down.sql。
--
-- 安全边界：
-- * image_state 与 delivery_state 分离：图片不确定时绝不回退发送链接；
-- * image_path 只指向 WeChatAgent state/hook/outgoing-images 下的 PNG；
-- * image_md5 用于 type-3 出站回执识别，不保存图片字节或提示词；
-- * 已有 confirmed/accepted/unconfirmed 链接任务标记 disabled，避免重复发图。

ALTER TABLE t_integration_image_task
    ADD COLUMN image_state VARCHAR(20) NOT NULL DEFAULT 'pending'
        COMMENT 'pending/preparing/sending/confirmed/unconfirmed/failed/disabled/skipped'
        AFTER delivery_finished_at,
    ADD COLUMN image_error VARCHAR(64) NOT NULL DEFAULT ''
        COMMENT '稳定脱敏图片投递结果码' AFTER image_state,
    ADD COLUMN image_path VARCHAR(500) NOT NULL DEFAULT ''
        COMMENT 'outgoing-images 下的绝对 PNG 路径' AFTER image_error,
    ADD COLUMN image_md5 VARCHAR(32) NOT NULL DEFAULT ''
        COMMENT '本地 PNG MD5，用于 type-3 回执识别' AFTER image_path,
    ADD COLUMN image_size INT NOT NULL DEFAULT 0
        COMMENT '本地 PNG 字节数' AFTER image_md5,
    ADD COLUMN image_attempted_at DATETIME NULL
        COMMENT 'SendImgMsg 提交前时间' AFTER image_size,
    ADD COLUMN image_finished_at DATETIME NULL
        COMMENT '图片投递终态时间' AFTER image_attempted_at,
    ADD KEY idx_integration_image_state (image_state);

UPDATE t_integration_image_task
SET image_state = 'disabled'
WHERE delivery_state IN ('confirmed', 'accepted', 'unconfirmed');
