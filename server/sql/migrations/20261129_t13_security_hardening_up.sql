-- =============================================================
-- T13 安全加固：JWT 主动失效（t_user.token_version）—— MySQL 前向迁移
--
-- 执行前提：
--   1. 已停止 Web/执行器写入，并备份 MySQL（及 Chroma、原始上传文件）；
--   2. 已在隔离库（如 db_enterprise_qa_t13_migration）验证本脚本与回滚脚本。
--
-- 本脚本只在 t_user 增加 token_version 列，默认 0，不改写任何现有账号，也不强制
-- 重新登录。旧 token 载荷没有 ver 字段，服务端校验时按 0 处理，因此在用户改密、
-- 重置密码或改角色之前仍然有效；一旦发生这些操作，token_version +1，旧 token 立即失效。
-- 没有任何数据会丢失，也没有需要回填的字段。
-- =============================================================

ALTER TABLE t_user
    ADD COLUMN token_version INT NOT NULL DEFAULT 0
        COMMENT 'JWT 令牌版本：改密/重置/改角色时 +1，用于主动吊销旧 token';

-- 说明：
--   * 迁移只新增一列、不改数据、不强制重新登录。
--   * ADD COLUMN 不是幂等操作：重复执行会因列已存在而报错，只需执行一次。
--     如需确认迁移是否已应用，可查询：
--       SELECT COLUMN_NAME FROM information_schema.COLUMNS
--       WHERE TABLE_SCHEMA='db_enterprise_qa' AND TABLE_NAME='t_user'
--         AND COLUMN_NAME='token_version';
