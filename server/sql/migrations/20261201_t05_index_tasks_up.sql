-- =============================================================
-- T05 持久化索引任务表（MySQL 前向迁移）
--
-- 执行前提：
--   1. 已停止 Web/执行器写入，并备份 MySQL、Chroma 和原始上传文件；
--   2. 已在隔离库（如 db_enterprise_qa_t05）验证；
--   3. T04b 的 t_document / t_document_version 结构已存在。
--
-- 本脚本只新增 t_index_task，不改动文档、版本或 Chroma 数据。旧代码可忽略新表；
-- 部署新代码后由单个执行器领取任务。
-- =============================================================

CREATE TABLE t_index_task (
    id                INT          NOT NULL AUTO_INCREMENT COMMENT '主键',
    doc_id            INT          NOT NULL COMMENT '文档ID',
    kb_id             INT          NOT NULL COMMENT '知识库ID（冗余，便于展示）',
    status            VARCHAR(16)  NOT NULL DEFAULT 'queued'
        COMMENT 'queued 排队 / running 执行中 / succeeded 成功 / failed 失败',
    -- 未完成任务写 1，结束写 NULL；唯一键利用 MySQL 允许多个 NULL 保证同文档唯一活动任务。
    active_slot       TINYINT      NULL COMMENT '活动任务槽：1=未完成，NULL=已结束',
    attempts          INT          NOT NULL DEFAULT 0 COMMENT '已领取执行次数',
    max_attempts      INT          NOT NULL DEFAULT 3 COMMENT '自动尝试上限',
    generation        INT          NOT NULL DEFAULT 0 COMMENT '执行代次，每次领取/接管递增',
    worker_id         VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '当前执行器标识',
    progress          VARCHAR(100) NOT NULL DEFAULT '' COMMENT '当前处理阶段',
    error_msg         VARCHAR(500) NOT NULL DEFAULT '' COMMENT '最近失败原因',
    queued_at         DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '入队时间',
    started_at        DATETIME     NULL COMMENT '首次开始时间',
    finished_at       DATETIME     NULL COMMENT '结束时间',
    lease_expires_at  DATETIME     NULL COMMENT '租约到期时间',
    heartbeat_at      DATETIME     NULL COMMENT '最近心跳时间',
    created_at        DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    updated_at        DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP
        ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
    PRIMARY KEY (id),
    UNIQUE KEY uk_doc_active_task (doc_id, active_slot),
    KEY idx_task_status_lease (status, lease_expires_at),
    KEY idx_task_doc_id (doc_id, id),
    CONSTRAINT ck_task_active_slot CHECK (active_slot IS NULL OR active_slot = 1),
    CONSTRAINT fk_task_doc FOREIGN KEY (doc_id)
        REFERENCES t_document (id) ON DELETE CASCADE
) ENGINE = InnoDB COMMENT = '文档索引持久化任务';

-- 说明：
--   * 同一文档最多一个 queued/running 任务；任务成功后 active_slot 置 NULL，
--     才允许重建/重试创建新任务。
--   * generation 用于拒绝旧执行者：任务被接管后旧 worker 的进度/发布更新 rowcount=0。
--   * 不建议手工修改 status/generation/active_slot；排障和人工重试走 Web 任务接口。
