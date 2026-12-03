-- T27：AICodeWith 私有生图任务
-- 只新增一张表；不保存提示词、聊天原文、微信身份或图片字节。
-- 回滚：执行 20261210_t27_image_task_down.sql。
--
-- 安全边界：
-- * (client_name, idempotency_key) 唯一：同一条稳定消息只创建一次付费上游任务；
-- * upstream_task_id 仅用于重启后继续轮询，不返回给模型；
-- * result_url 只保存服务端已校验/重写的官方 HTTPS 结果 URL；
-- * error_code 只保存脱敏短码，不保存上游响应正文。

CREATE TABLE IF NOT EXISTS t_integration_image_task (
    id                INT           NOT NULL AUTO_INCREMENT COMMENT '内部任务ID',
    client_name       VARCHAR(64)   NOT NULL COMMENT '集成凭据名称（安装隔离）',
    idempotency_key   VARCHAR(128)  NOT NULL COMMENT '稳定消息幂等键；不含聊天原文',
    chat_scope        CHAR(64)      NOT NULL DEFAULT '' COMMENT '授权私聊 key 的 SHA-256；同聊天绑定',
    status            VARCHAR(20)   NOT NULL DEFAULT 'submitting'
        COMMENT 'submitting/queued/processing/completed/failed/uncertain',
    upstream_task_id  VARCHAR(128)  NOT NULL DEFAULT '' COMMENT '上游任务编号',
    result_url        VARCHAR(2048) NOT NULL DEFAULT '' COMMENT '已校验的官方 HTTPS 结果 URL',
    error_code        VARCHAR(64)   NOT NULL DEFAULT '' COMMENT '稳定脱敏错误码',
    poll_count        INT           NOT NULL DEFAULT 0 COMMENT '已有界轮询次数',
    last_poll_at      DATETIME      NULL COMMENT '最近上游轮询时间',
    deadline_at       DATETIME      NOT NULL COMMENT '任务总期限',
    created_at        DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    updated_at        DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP
        ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
    finished_at       DATETIME      NULL COMMENT '终态时间',
    PRIMARY KEY (id),
    UNIQUE KEY uk_integration_image_idem (client_name, idempotency_key),
    KEY idx_integration_image_status (status, deadline_at)
) ENGINE = InnoDB COMMENT = 'AICodeWith 私有生图任务（不含提示词/结果字节）';
