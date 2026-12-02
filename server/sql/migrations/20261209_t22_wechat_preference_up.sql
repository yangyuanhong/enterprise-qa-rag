-- T22：微信持久偏好（仅名字/回复语言/回复格式，三行有界结构化数据）
-- 只新增一张表，不改动现有文档、版本、任务、会话和集成表。
-- 回滚：执行 20261209_t22_wechat_preference_down.sql。
--
-- 安全边界：
-- * subject_key 是服务端按“集成安装/绑定账号 + WeChat bot 账号 + 发送者 + 会话范围”
--   计算的 SHA-256；
-- * 不保存聊天原文、附件、文档片段、模型历史或微信身份明文；
-- * 同一集成安装内，同一发送者在同一会话范围内每个偏好键最多一行。

CREATE TABLE IF NOT EXISTS t_wechat_preference (
    id          INT          NOT NULL AUTO_INCREMENT COMMENT '主键',
    client_name VARCHAR(64)  NOT NULL COMMENT '集成凭据名称（安装隔离）',
    subject_key CHAR(64)     NOT NULL COMMENT '安装/绑定账号 + bot 账号 + 发送者 + 会话范围的 SHA-256',
    pref_key    VARCHAR(32)  NOT NULL COMMENT 'name / reply_language / reply_format',
    pref_value  VARCHAR(64)  NOT NULL COMMENT '已校验、有界的偏好值',
    created_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    updated_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP
        ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
    PRIMARY KEY (id),
    UNIQUE KEY uk_wechat_pref_subject_key (client_name, subject_key, pref_key),
    KEY idx_wechat_pref_subject (client_name, subject_key)
) ENGINE = InnoDB COMMENT = '微信显式持久偏好（不含聊天/附件内容）';
