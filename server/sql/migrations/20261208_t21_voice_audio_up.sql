-- =============================================================
-- T21 语音消息（MySQL 前向迁移）
--
-- 执行前提：
--   1. 已停止 Web/业务进程写入，并备份 MySQL；
--   2. 已在隔离库（如 db_enterprise_qa_t21_migration）验证；
--   3. t_chat_message 结构已存在（含 T07c 的 status / error_msg）。
--
-- 本脚本只给 t_chat_message 增加三个语音列，不删除、不重写任何历史数据。
-- 旧行自动回填 audio_path=NULL、audio_mime=''、audio_duration_ms=0，旧代码忽略
-- 新列即可，纯文本消息不受影响。
-- =============================================================

ALTER TABLE t_chat_message
    ADD COLUMN audio_path VARCHAR(500) NULL
        COMMENT '语音文件相对 VOICE_DIR 的路径；NULL 表示非语音消息'
        AFTER error_msg,
    ADD COLUMN audio_mime VARCHAR(64) NOT NULL DEFAULT ''
        COMMENT '语音 MIME 类型，如 audio/wav、audio/mpeg'
        AFTER audio_path,
    ADD COLUMN audio_duration_ms INT NOT NULL DEFAULT 0
        COMMENT '语音时长（毫秒），0 表示未知'
        AFTER audio_mime;

-- 说明：
--   * 语音文件本体保存在 VOICE_DIR（默认 <UPLOAD_DIR>/voice），数据库只存相对文件名；
--   * 会话删除时由应用按 audio_path 清理磁盘文件，本迁移不处理已有文件（旧数据无语音）。
