-- =============================================================
-- T19 同一知识库字节级去重回滚：移除 t_document.content_sha256 列与索引
--
-- 警告：
--   * 执行前必须停止业务进程并备份数据库；
--   * 回滚只丢弃 content_sha256 列和 idx_document_kb_hash 索引，不删除任何文档、
--     版本或 Chroma 片段；已按哈希去重复用的文档及其索引都原样保留；
--   * 回滚后需重新部署旧代码，旧代码不会读取 content_sha256。
-- =============================================================

ALTER TABLE t_document DROP KEY idx_document_kb_hash;
ALTER TABLE t_document DROP COLUMN content_sha256;

-- 说明：
--   * 移除该列后，去重行为回到“相同内容只作提示、不自动复用”的状态；
--   * DROP COLUMN / DROP KEY 不是幂等操作：重复执行会因列/索引不存在而报错，只需执行一次。
