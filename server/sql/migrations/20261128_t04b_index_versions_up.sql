-- =============================================================
-- T04b 索引版本表与文档 active 指针（MySQL 前向迁移）
--
-- 执行前提：
--   1. 已停止 Web/后台任务写入，并备份 MySQL、Chroma 与原始上传文件；
--   2. 已在隔离库（如 db_enterprise_qa_t04b）验证；
--   3. 先跑 T04b 的旧索引 metadata 回填工具，再让新代码接管读路径。
--
-- 本脚本只增加结构，不删除、不移动任何现有数据，也不清理 Chroma。
-- 不要把它当作一键迁移：现有片段的 ver_key/chunk_id/seq 回填由
-- server/scripts/migrate_t04b_legacy_index.py 完成。
-- =============================================================

ALTER TABLE t_document
    ADD COLUMN active_version_id INT NULL
        COMMENT '当前有效索引版本ID，指向 t_document_version.id' AFTER uploaded_by,
    ADD COLUMN index_generation INT NOT NULL DEFAULT 0
        COMMENT '每次成功切换 active 版本递增1，用于读路径 generation 复检' AFTER active_version_id,
    ADD KEY idx_active_version (active_version_id);

CREATE TABLE t_document_version (
    id                   INT          NOT NULL AUTO_INCREMENT COMMENT '主键',
    doc_id               INT          NOT NULL COMMENT '所属文档ID',
    version_no           INT          NOT NULL COMMENT '文档内递增版本号，从1开始',
    status               VARCHAR(16)  NOT NULL DEFAULT 'writing'
        COMMENT 'writing 写入中 / ready 完整可用 / failed 失败 / retired 已切换待清理',
    chunk_count          INT          NOT NULL DEFAULT 0 COMMENT '已校验写入 Chroma 的片段数',
    expected_chunk_count INT          NOT NULL DEFAULT 0 COMMENT '本版本应写入的片段数',
    error_msg            VARCHAR(500) NOT NULL DEFAULT '' COMMENT '失败原因',
    created_at           DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    updated_at           DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP
        ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
    PRIMARY KEY (id),
    UNIQUE KEY uk_doc_version (doc_id, version_no),
    KEY idx_version_doc_status (doc_id, status),
    CONSTRAINT fk_doc_version_doc FOREIGN KEY (doc_id)
        REFERENCES t_document (id) ON DELETE CASCADE
) ENGINE = InnoDB COMMENT = '文档索引版本表';

-- 新片段使用稳定 ID：
--   ver_key  = "{doc_id}:v{version_no}"，检索时在候选阶段用 ver_key 过滤
--   chunk_id = "{doc_id}:v{version_no}:c{seq}"，同一片段重试写入时覆盖同一行
-- 现有 Chroma 片段在迁移时保留原 opaque ID 作为 chunk_id，只回填 metadata。
