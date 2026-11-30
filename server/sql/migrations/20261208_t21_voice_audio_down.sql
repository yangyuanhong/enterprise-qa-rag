-- =============================================================
-- T21 语音消息（回滚）
--
-- 警告：
--   * 执行前必须停止唯一业务进程，确认没有正在进行的语音问答在写入；
--   * 备份 MySQL；回滚会丢弃 audio_path / audio_mime / audio_duration_ms 三列，
--     语音轮次会退化为纯文本消息（转写文本仍在 content 中），磁盘语音文件不会被
--     本脚本删除，需由运维按需清理 VOICE_DIR；
--   * 不会改动 content / sources / status / 会话 / 文档 / Chroma 数据。
-- =============================================================

ALTER TABLE t_chat_message
    DROP COLUMN audio_duration_ms,
    DROP COLUMN audio_mime,
    DROP COLUMN audio_path;

-- 回滚到 T21 之前后：旧代码（无语音列）可正常读取历史，语音轮次仍显示转写文本。
