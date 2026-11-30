-- =============================================================
-- T14 线上外发限制：知识库增加 allow_online 开关 —— MySQL 前向迁移
--
-- 背景：切到 openai 提供方后，检索到的原文片段和对话历史会发给第三方中转站。
-- 本迁移给 t_knowledge_base 增加 allow_online 列，让管理员按知识库禁止线上处理。
--
-- 执行前提：
--   1. 已停止 Web/执行器写入，并备份 MySQL（及 Chroma、原始上传文件）；
--   2. 已在隔离库（如 db_enterprise_qa_t14_migration）验证本脚本与回滚脚本。
--
-- 本脚本只新增一列，默认 1（允许线上处理），不改写任何现有知识库，保持原有行为。
-- 没有任何数据会丢失，也没有需要回填的字段。
-- =============================================================

ALTER TABLE t_knowledge_base
    ADD COLUMN allow_online TINYINT NOT NULL DEFAULT 1
        COMMENT '是否允许线上模型处理：1 允许，0 禁止';

-- 说明：
--   * 迁移只新增一列、不改数据、不改变默认行为。
--   * ADD COLUMN 不是幂等操作：重复执行会因列已存在而报错，只需执行一次。
--     如需确认迁移是否已应用，可查询：
--       SELECT COLUMN_NAME FROM information_schema.COLUMNS
--       WHERE TABLE_SCHEMA='db_enterprise_qa' AND TABLE_NAME='t_knowledge_base'
--         AND COLUMN_NAME='allow_online';
