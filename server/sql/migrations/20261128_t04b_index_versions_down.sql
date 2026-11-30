-- =============================================================
-- T04b 结构回滚（仅在明确放弃版本机制时使用）
--
-- 警告：
--   * 执行前必须停止业务进程并备份数据库；
--   * DROP 表会丢失所有版本审计和 active 指针；
--   * 必须先让旧代码接管，或先恢复迁移前备份；
--   * 不要用它“清理旧版本”，旧版本片段清理见 T04b 验证记录的维护流程。
-- =============================================================

-- 先确认没有新代码依赖（应用已停止）。按依赖顺序删除。
DROP TABLE IF EXISTS t_document_version;

ALTER TABLE t_document
    DROP KEY idx_active_version,
    DROP COLUMN index_generation,
    DROP COLUMN active_version_id;

-- Chroma 中已回填的 ver_key/chunk_id/seq metadata 不需要删除：
-- 旧检索代码不读取它们，额外 metadata 不影响向量和原文。
-- 如需彻底回到旧索引形态，从备份恢复 Chroma；不要在停机窗口外改写真实索引。
