-- =============================================================
-- T08 专用密码哈希列宽扩展（MySQL 前向迁移）
--
-- 执行前提：
--   1. 已停止 Web/执行器写入，并备份 MySQL、Chroma 与原始上传文件；
--   2. 已在隔离库（如 db_enterprise_qa_t08）验证。
--
-- 本脚本只把 t_user.password 从 CHAR(32) 加宽到 VARCHAR(255)，不改写任何现有
-- 密码值。旧 32 位 MD5 值保持原样，用户下次登录时由服务透明迁移为 PBKDF2 哈希。
-- 没有任何数据会丢失，也没有需要回填的字段。
-- =============================================================

ALTER TABLE t_user
    MODIFY COLUMN password VARCHAR(255) NOT NULL
        COMMENT '密码哈希（PBKDF2 或旧 32 位 MD5，登录时透明迁移）';

-- 说明：
--   * 迁移不改数据、不强制改密；旧账户按原密码继续可登录。
--   * 新的 PBKDF2 哈希由 server/services/auth_service.py 生成，业务保存新密码时
--     必须使用 AuthService.hash_password，不要再写回 MD5。
--   * 该脚本可重复执行（幂等）：VARCHAR(255) 重复 MODIFY 无副作用。
