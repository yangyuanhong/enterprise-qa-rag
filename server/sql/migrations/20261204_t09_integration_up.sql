-- T09/T11：集成受控上传暂存 + 导入幂等记录
-- 只新增两张表，不改动现有文档、版本、任务和会话数据。
-- 回滚：执行 20261204_t09_integration_down.sql。

CREATE TABLE IF NOT EXISTS t_integration_upload (
    id              CHAR(32)     NOT NULL COMMENT 'upload_id（UUID hex）',
    client_name     VARCHAR(64)  NOT NULL COMMENT '集成凭据名称',
    user_id         INT          NOT NULL COMMENT '绑定的用户ID',
    file_name       VARCHAR(255) NOT NULL COMMENT '原始文件名',
    file_path       VARCHAR(500) NOT NULL COMMENT '暂存路径（相对 server 目录）',
    file_type       VARCHAR(20)  NOT NULL COMMENT '扩展名',
    file_size       INT          NOT NULL DEFAULT 0 COMMENT '文件大小（字节）',
    content_sha256  CHAR(64)     NOT NULL DEFAULT '' COMMENT '内容 SHA-256，仅作提示',
    consumed_doc_id INT          NULL COMMENT '已导入生成的文档ID；NULL 表示未消费',
    created_at      DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    PRIMARY KEY (id),
    KEY idx_integration_upload_client (client_name, created_at)
) ENGINE = InnoDB COMMENT = '集成受控上传暂存';

CREATE TABLE IF NOT EXISTS t_integration_import (
    id                INT          NOT NULL AUTO_INCREMENT COMMENT '主键',
    client_name       VARCHAR(64)  NOT NULL COMMENT '集成凭据名称',
    idempotency_key   VARCHAR(200) NULL COMMENT '稳定幂等键；NULL 表示未提供',
    source            VARCHAR(32)  NOT NULL DEFAULT '' COMMENT '来源标识，如 hermes',
    source_message_id VARCHAR(128) NOT NULL DEFAULT '' COMMENT '来源消息ID',
    upload_id         VARCHAR(32)  NOT NULL DEFAULT '' COMMENT '受控上传ID；inbox 导入为空',
    doc_id            INT          NULL COMMENT '生成的文档ID',
    task_id           INT          NULL COMMENT '生成的索引任务ID',
    file_hash         CHAR(64)     NOT NULL DEFAULT '' COMMENT '内容 SHA-256，仅作提示',
    created_at        DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    PRIMARY KEY (id),
    UNIQUE KEY uk_integration_client_idem (client_name, idempotency_key),
    KEY idx_integration_file_hash (file_hash),
    KEY idx_integration_doc_id (doc_id)
) ENGINE = InnoDB COMMENT = '集成导入幂等记录';
