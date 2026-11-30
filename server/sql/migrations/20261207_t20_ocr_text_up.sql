-- =============================================================
-- T20 图片 OCR 原文回读：t_document 增加 ocr_text —— MySQL 前向迁移
--
-- 背景：Weixin 桥接收到"仅图片"消息时，把识别出的原文精确回读给用户。OCR 原文在
-- 图片文档成功索引时写入本列（有界截断），回读接口按文档授权范围直接返回该列，
-- 绝不通过检索结果拼凑原文；重复投递复用同一文档时也直接读本列，不触发第二次 OCR。
--
-- 执行前提：
--   1. 已停止 Web/执行器写入，并备份 MySQL（及 Chroma、原始上传文件）；
--   2. 已在隔离库验证本脚本与回滚脚本。
--
-- 本脚本只新增一列，不改写任何现有文档。旧图片文档的 ocr_text 为 NULL，回读接口
-- 返回 ocr_status=unavailable（旧数据未保存原文），不会误报"没有文字"。
-- =============================================================

ALTER TABLE t_document
    ADD COLUMN ocr_text TEXT NULL COMMENT '图片 OCR 原文（仅图片文档成功索引时写入；旧数据为 NULL）';

-- 说明：
--   * 迁移只新增一列、不改数据、不改变默认行为；非图片文档永远不写本列。
--   * ADD COLUMN 不是幂等操作：重复执行会因列已存在而报错，只需执行一次。
--     如需确认迁移是否已应用，可查询：
--       SELECT COLUMN_NAME FROM information_schema.COLUMNS
--       WHERE TABLE_SCHEMA='db_enterprise_qa' AND TABLE_NAME='t_document'
--         AND COLUMN_NAME='ocr_text';
