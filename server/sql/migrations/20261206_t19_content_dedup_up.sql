-- =============================================================
-- T19 同一知识库字节级 SHA-256 去重：t_document 增加 content_sha256 —— MySQL 前向迁移
--
-- 背景：Web 上传和集成/Hermes 导入在 OCR/索引前按原始文件字节的 SHA-256 去重，
-- 同一知识库内已有成功索引（或排队/处理中）的相同内容文档时直接复用，避免重复 OCR。
--
-- 执行前提：
--   1. 已停止 Web/执行器写入，并备份 MySQL（及 Chroma、原始上传文件）；
--   2. 已在隔离库（如 db_enterprise_qa_t19_migration）验证本脚本与回滚脚本。
--
-- 本脚本只新增一列和一个索引，不改写任何现有文档。旧数据 content_sha256 留空，
-- 不参与去重，因此旧文档、旧来源和示例资料都原样保留，无破坏性清理。
-- 没有任何数据会丢失，也没有需要回填的字段（旧文档不回填哈希，保持原状）。
-- =============================================================

ALTER TABLE t_document
    ADD COLUMN content_sha256 CHAR(64) NOT NULL DEFAULT ''
        COMMENT '内容 SHA-256（同一知识库内字节级去重；旧数据留空）',
    ADD KEY idx_document_kb_hash (kb_id, content_sha256);

-- 说明：
--   * 迁移只新增一列、不改数据、不改变默认行为；旧文档哈希为空，不会被去重命中。
--   * ADD COLUMN 不是幂等操作：重复执行会因列已存在而报错，只需执行一次。
--     如需确认迁移是否已应用，可查询：
--       SELECT COLUMN_NAME FROM information_schema.COLUMNS
--       WHERE TABLE_SCHEMA='db_enterprise_qa' AND TABLE_NAME='t_document'
--         AND COLUMN_NAME='content_sha256';
