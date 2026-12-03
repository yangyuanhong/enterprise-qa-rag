-- =============================================================
-- 企业内部知识库问答系统 数据库初始化脚本
-- 数据库：db_enterprise_qa    MySQL 版本：26.7
-- 执行方式：mysql -uroot -p < init.sql
-- 说明：所有测试账号密码均为 123456，种子数据仍存旧 MD5 值
--       e10adc3949ba59abbe56e057f20f883e（登录时由服务透明迁移为 PBKDF2）
-- =============================================================

CREATE DATABASE IF NOT EXISTS db_enterprise_qa
    DEFAULT CHARACTER SET utf8mb4
    COLLATE utf8mb4_unicode_ci;

USE db_enterprise_qa;

-- 按依赖关系倒序删除，方便重复执行
DROP TABLE IF EXISTS t_wechat_preference;
DROP TABLE IF EXISTS t_integration_image_task;
DROP TABLE IF EXISTS t_chat_message;
DROP TABLE IF EXISTS t_chat_session;
DROP TABLE IF EXISTS t_integration_import;
DROP TABLE IF EXISTS t_integration_upload;
DROP TABLE IF EXISTS t_index_task;
DROP TABLE IF EXISTS t_document_version;
DROP TABLE IF EXISTS t_document;
DROP TABLE IF EXISTS t_knowledge_base;
DROP TABLE IF EXISTS t_user;

-- -------------------------------------------------------------
-- 用户表：admin 管理员 / user 普通用户
-- -------------------------------------------------------------
CREATE TABLE t_user (
    id          INT          NOT NULL AUTO_INCREMENT COMMENT '主键',
    username    VARCHAR(50)  NOT NULL COMMENT '登录账号',
    password    VARCHAR(255) NOT NULL COMMENT '密码哈希（PBKDF2 或旧 32 位 MD5，登录时透明迁移）',
    nickname    VARCHAR(50)  NOT NULL DEFAULT '' COMMENT '昵称',
    role        VARCHAR(20)  NOT NULL DEFAULT 'user' COMMENT '角色：admin 管理员，user 普通用户',
    status      TINYINT      NOT NULL DEFAULT 1 COMMENT '状态：1 启用，0 禁用',
    token_version INT        NOT NULL DEFAULT 0 COMMENT 'JWT 令牌版本：改密/重置/改角色时 +1，用于主动吊销旧 token',
    created_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    updated_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
    PRIMARY KEY (id),
    UNIQUE KEY uk_username (username)
) ENGINE = InnoDB COMMENT = '用户表';

-- -------------------------------------------------------------
-- 知识库表：对文档进行分类，例如人事制度、IT 运维
-- -------------------------------------------------------------
CREATE TABLE t_knowledge_base (
    id          INT          NOT NULL AUTO_INCREMENT COMMENT '主键',
    name        VARCHAR(100) NOT NULL COMMENT '知识库名称',
    description VARCHAR(500) NOT NULL DEFAULT '' COMMENT '描述',
    created_by  INT          NULL COMMENT '创建人ID',
    allow_online TINYINT     NOT NULL DEFAULT 1 COMMENT '是否允许线上模型处理：1 允许，0 禁止',
    created_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    PRIMARY KEY (id),
    UNIQUE KEY uk_name (name)
) ENGINE = InnoDB COMMENT = '知识库表';

-- -------------------------------------------------------------
-- 文档表：记录上传的文件以及向量化状态
-- -------------------------------------------------------------
CREATE TABLE t_document (
    id          INT          NOT NULL AUTO_INCREMENT COMMENT '主键',
    kb_id       INT          NOT NULL COMMENT '所属知识库ID',
    file_name   VARCHAR(255) NOT NULL COMMENT '原始文件名',
    file_path   VARCHAR(500) NOT NULL COMMENT '服务器存储路径（相对 server 目录）',
    file_type   VARCHAR(20)  NOT NULL COMMENT '文件类型：txt/md/pdf/docx',
    file_size   INT          NOT NULL DEFAULT 0 COMMENT '文件大小（字节）',
    chunk_count INT          NOT NULL DEFAULT 0 COMMENT '切分后的片段数量',
    status      TINYINT      NOT NULL DEFAULT 0 COMMENT '状态：0 排队中，1 已向量化，2 失败，3 处理中',
    progress    VARCHAR(100) NOT NULL DEFAULT '' COMMENT '处理进度，如“识别图片 3/5”',
    error_msg   VARCHAR(500) NOT NULL DEFAULT '' COMMENT '失败原因',
    uploaded_by INT          NULL COMMENT '上传人ID',
    active_version_id INT    NULL COMMENT '当前有效索引版本ID',
    index_generation  INT    NOT NULL DEFAULT 0 COMMENT '每次成功切换 active 版本递增1',
    content_sha256   CHAR(64) NOT NULL DEFAULT '' COMMENT '内容 SHA-256（同一知识库内字节级去重；旧数据留空）',
    ocr_text         TEXT     NULL COMMENT '图片 OCR 原文（仅图片文档成功索引时写入；旧数据为 NULL）',
    created_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '上传时间',
    PRIMARY KEY (id),
    KEY idx_kb_id (kb_id),
    KEY idx_active_version (active_version_id),
    KEY idx_document_kb_hash (kb_id, content_sha256),
    CONSTRAINT fk_doc_kb FOREIGN KEY (kb_id) REFERENCES t_knowledge_base (id) ON DELETE CASCADE
) ENGINE = InnoDB COMMENT = '文档表';

-- -------------------------------------------------------------
-- 索引版本表：同一文档可有多个版本，active_version_id 指向当前有效版本
-- -------------------------------------------------------------
CREATE TABLE t_document_version (
    id                   INT          NOT NULL AUTO_INCREMENT COMMENT '主键',
    doc_id               INT          NOT NULL COMMENT '所属文档ID',
    version_no           INT          NOT NULL COMMENT '文档内递增版本号，从1开始',
    status               VARCHAR(16)  NOT NULL DEFAULT 'writing'
        COMMENT 'writing 写入中 / ready 完整可用 / failed 失败 / retired 已切换待清理',
    chunk_count          INT          NOT NULL DEFAULT 0 COMMENT '已校验写入 Chroma 的片段数',
    expected_chunk_count INT          NOT NULL DEFAULT 0 COMMENT '本版本应写入的片段数',
    error_msg            VARCHAR(500) NOT NULL DEFAULT '' COMMENT '失败原因',
    created_at           DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    updated_at           DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP
        ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
    PRIMARY KEY (id),
    UNIQUE KEY uk_doc_version (doc_id, version_no),
    KEY idx_version_doc_status (doc_id, status),
    CONSTRAINT fk_doc_version_doc FOREIGN KEY (doc_id)
        REFERENCES t_document (id) ON DELETE CASCADE
) ENGINE = InnoDB COMMENT = '文档索引版本表';

-- -------------------------------------------------------------
-- 持久化索引任务表（T05）：单执行器领取，同一文档最多一个未完成任务
-- active_slot 未完成写 1，结束写 NULL；唯一键在数据库层保证同文档排他
-- -------------------------------------------------------------
CREATE TABLE t_index_task (
    id                INT          NOT NULL AUTO_INCREMENT COMMENT '主键',
    doc_id            INT          NOT NULL COMMENT '文档ID',
    kb_id             INT          NOT NULL COMMENT '知识库ID（冗余，便于展示）',
    status            VARCHAR(16)  NOT NULL DEFAULT 'queued'
        COMMENT 'queued 排队 / running 执行中 / succeeded 成功 / failed 失败',
    active_slot       TINYINT      NULL COMMENT '活动任务槽：1=未完成，NULL=已结束',
    attempts          INT          NOT NULL DEFAULT 0 COMMENT '已领取执行次数',
    max_attempts      INT          NOT NULL DEFAULT 3 COMMENT '自动尝试上限',
    generation        INT          NOT NULL DEFAULT 0 COMMENT '执行代次，每次领取/接管递增',
    worker_id         VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '当前执行器标识',
    progress          VARCHAR(100) NOT NULL DEFAULT '' COMMENT '当前处理阶段',
    error_msg         VARCHAR(500) NOT NULL DEFAULT '' COMMENT '最近失败原因',
    queued_at         DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '入队时间',
    started_at        DATETIME     NULL COMMENT '首次开始时间',
    finished_at       DATETIME     NULL COMMENT '结束时间',
    lease_expires_at  DATETIME     NULL COMMENT '租约到期时间',
    heartbeat_at      DATETIME     NULL COMMENT '最近心跳时间',
    created_at        DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    updated_at        DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP
        ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
    PRIMARY KEY (id),
    UNIQUE KEY uk_doc_active_task (doc_id, active_slot),
    KEY idx_task_status_lease (status, lease_expires_at),
    KEY idx_task_doc_id (doc_id, id),
    CONSTRAINT ck_task_active_slot CHECK (active_slot IS NULL OR active_slot = 1),
    CONSTRAINT fk_task_doc FOREIGN KEY (doc_id)
        REFERENCES t_document (id) ON DELETE CASCADE
) ENGINE = InnoDB COMMENT = '文档索引持久化任务';

-- -------------------------------------------------------------
-- 集成受控上传暂存表（T09/T11）：只保存 upload_id 和相对路径
-- -------------------------------------------------------------
CREATE TABLE t_integration_upload (
    id              CHAR(32)     NOT NULL COMMENT 'upload_id（UUID hex）',
    client_name     VARCHAR(64)  NOT NULL COMMENT '集成凭据名称',
    user_id         INT          NOT NULL COMMENT '绑定的用户ID',
    file_name       VARCHAR(255) NOT NULL COMMENT '原始文件名',
    file_path       VARCHAR(500) NOT NULL COMMENT '暂存路径（相对 server 目录）',
    file_type       VARCHAR(20)  NOT NULL COMMENT '扩展名',
    file_size       INT          NOT NULL DEFAULT 0 COMMENT '文件大小（字节）',
    content_sha256  CHAR(64)     NOT NULL DEFAULT '' COMMENT '内容 SHA-256，仅作提示',
    consumed_doc_id INT          NULL COMMENT '已导入生成的文档ID；NULL 表示未消费',
    created_at      DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    PRIMARY KEY (id),
    KEY idx_integration_upload_client (client_name, created_at)
) ENGINE = InnoDB COMMENT = '集成受控上传暂存';

-- -------------------------------------------------------------
-- 集成导入幂等表（T09/T11）：稳定来源消息ID只入库一次
-- 文件哈希只用于提示相同内容，不能单独作为去重依据
-- -------------------------------------------------------------
CREATE TABLE t_integration_import (
    id                INT          NOT NULL AUTO_INCREMENT COMMENT '主键',
    client_name       VARCHAR(64)  NOT NULL COMMENT '集成凭据名称',
    idempotency_key   VARCHAR(200) NULL COMMENT '稳定幂等键；NULL 表示未提供',
    source            VARCHAR(32)  NOT NULL DEFAULT '' COMMENT '来源标识，如 hermes',
    source_message_id VARCHAR(128) NOT NULL DEFAULT '' COMMENT '来源消息ID',
    upload_id         VARCHAR(32)  NOT NULL DEFAULT '' COMMENT '受控上传ID；inbox 导入为空',
    doc_id            INT          NULL COMMENT '生成的文档ID',
    task_id           INT          NULL COMMENT '生成的索引任务ID',
    file_hash         CHAR(64)     NOT NULL DEFAULT '' COMMENT '内容 SHA-256，仅作提示',
    created_at        DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    PRIMARY KEY (id),
    UNIQUE KEY uk_integration_client_idem (client_name, idempotency_key),
    KEY idx_integration_file_hash (file_hash),
    KEY idx_integration_doc_id (doc_id)
) ENGINE = InnoDB COMMENT = '集成导入幂等记录';

-- -------------------------------------------------------------
-- AICodeWith 私有生图任务（T27）
-- 只保存任务状态、上游编号、已验证结果 URL 和脱敏错误码；
-- 不保存提示词、聊天原文、微信身份或图片字节
-- -------------------------------------------------------------
CREATE TABLE t_integration_image_task (
    id                INT           NOT NULL AUTO_INCREMENT COMMENT '内部任务ID',
    client_name       VARCHAR(64)   NOT NULL COMMENT '集成凭据名称（安装隔离）',
    idempotency_key   VARCHAR(128)  NOT NULL COMMENT '稳定消息幂等键；不含聊天原文',
    chat_scope        CHAR(64)      NOT NULL DEFAULT '' COMMENT '授权私聊 key 的 SHA-256；同聊天绑定',
    recipient_key     VARCHAR(160)  NOT NULL DEFAULT '' COMMENT '原始授权私聊 key；只用于同聊天自动投递',
    account_id        VARCHAR(64)   NOT NULL DEFAULT '' COMMENT 'readerAccountId：完整 reader 账号目录路径的 SHA-256',
    status            VARCHAR(20)   NOT NULL DEFAULT 'submitting'
        COMMENT 'submitting/queued/processing/completed/failed/uncertain',
    upstream_task_id  VARCHAR(128)  NOT NULL DEFAULT '' COMMENT '上游任务编号',
    result_url        VARCHAR(2048) NOT NULL DEFAULT '' COMMENT '已校验的官方 HTTPS 结果 URL',
    error_code        VARCHAR(64)   NOT NULL DEFAULT '' COMMENT '稳定脱敏错误码',
    delivery_state    VARCHAR(20)   NOT NULL DEFAULT 'pending'
        COMMENT 'pending/checking/sending/accepted/unconfirmed/rejected/skipped',
    delivery_id       VARCHAR(80)   NOT NULL DEFAULT '' COMMENT '持久投递操作ID',
    delivery_error    VARCHAR(64)   NOT NULL DEFAULT '' COMMENT '稳定脱敏投递结果码',
    delivery_attempted_at DATETIME NULL COMMENT '提交原生发送前的时间',
    delivery_finished_at  DATETIME NULL COMMENT '投递终态时间',
    image_state       VARCHAR(20)   NOT NULL DEFAULT 'pending'
        COMMENT 'pending/preparing/sending/confirmed/unconfirmed/failed/disabled/skipped',
    image_error       VARCHAR(64)   NOT NULL DEFAULT '' COMMENT '稳定脱敏图片投递结果码',
    image_path        VARCHAR(500)  NOT NULL DEFAULT '' COMMENT 'outgoing-images 下的绝对 PNG 路径',
    image_md5         VARCHAR(32)   NOT NULL DEFAULT '' COMMENT '本地 PNG MD5，用于 type-3 回执识别',
    image_size        INT           NOT NULL DEFAULT 0 COMMENT '本地 PNG 字节数',
    image_attempted_at DATETIME     NULL COMMENT 'SendImgMsg 提交前时间',
    image_finished_at DATETIME      NULL COMMENT '图片投递终态时间',
    poll_count        INT           NOT NULL DEFAULT 0 COMMENT '已有界轮询次数',
    last_poll_at      DATETIME      NULL COMMENT '最近上游轮询时间',
    next_poll_at      DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '后台下一次轮询时间',
    deadline_at       DATETIME      NOT NULL COMMENT '任务总期限',
    created_at        DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    updated_at        DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP
        ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
    finished_at       DATETIME      NULL COMMENT '终态时间',
    PRIMARY KEY (id),
    UNIQUE KEY uk_integration_image_idem (client_name, idempotency_key),
    KEY idx_integration_image_status_next (status, next_poll_at),
    KEY idx_integration_image_delivery (delivery_state),
    KEY idx_integration_image_state (image_state)
) ENGINE = InnoDB COMMENT = 'AICodeWith 私有生图任务（不含提示词/结果字节）';

-- -------------------------------------------------------------
-- 微信持久偏好表（T22）：只保存名字/回复语言/回复格式三类有界值
-- subject_key 是“集成安装/绑定账号 + WeChat bot 账号 + 发送者 + 会话范围”的 SHA-256
-- 不保存聊天原文、附件、文档片段或旧 profile 历史
-- -------------------------------------------------------------
CREATE TABLE t_wechat_preference (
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

-- -------------------------------------------------------------
-- 会话表：用户的一次对话
-- -------------------------------------------------------------
CREATE TABLE t_chat_session (
    id          INT          NOT NULL AUTO_INCREMENT COMMENT '主键',
    user_id     INT          NOT NULL COMMENT '所属用户ID',
    title       VARCHAR(100) NOT NULL DEFAULT '新对话' COMMENT '会话标题',
    created_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    updated_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '最后活跃时间',
    PRIMARY KEY (id),
    KEY idx_user_id (user_id),
    CONSTRAINT fk_session_user FOREIGN KEY (user_id) REFERENCES t_user (id) ON DELETE CASCADE
) ENGINE = InnoDB COMMENT = '会话表';

-- -------------------------------------------------------------
-- 消息表：会话中的每一条问答
-- -------------------------------------------------------------
CREATE TABLE t_chat_message (
    id          INT          NOT NULL AUTO_INCREMENT COMMENT '主键',
    session_id  INT          NOT NULL COMMENT '所属会话ID',
    role        VARCHAR(20)  NOT NULL COMMENT '角色：user 用户提问，assistant 助手回答',
    content     TEXT         NOT NULL COMMENT '消息内容',
    sources     JSON         NULL COMMENT '回答引用的知识片段（JSON 数组）',
    status      VARCHAR(16)  NOT NULL DEFAULT 'completed'
        COMMENT '状态：generating 生成中 / completed 完成 / failed 失败 / cancelled 取消',
    error_msg   VARCHAR(500) NOT NULL DEFAULT '' COMMENT '失败或中断原因，仅 failed / cancelled 使用',
    audio_path  VARCHAR(500) NULL COMMENT '语音文件相对 VOICE_DIR 的路径；NULL 表示非语音消息',
    audio_mime  VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '语音 MIME 类型，如 audio/wav、audio/mpeg',
    audio_duration_ms INT     NOT NULL DEFAULT 0 COMMENT '语音时长（毫秒），0 表示未知',
    created_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    PRIMARY KEY (id),
    KEY idx_session_id (session_id),
    KEY idx_created_at (created_at),
    CONSTRAINT fk_msg_session FOREIGN KEY (session_id) REFERENCES t_chat_session (id) ON DELETE CASCADE
) ENGINE = InnoDB COMMENT = '消息表';

-- =============================================================
-- 测试数据
-- 时间使用 NOW() 往前推，保证管理后台"近 7 天"图表始终有数据
-- =============================================================

-- 用户：密码均为 123456 的 MD5
INSERT INTO t_user (id, username, password, nickname, role, status, created_at) VALUES
(1, 'admin',    'e10adc3949ba59abbe56e057f20f883e', '系统管理员', 'admin', 1, DATE_SUB(NOW(), INTERVAL 30 DAY)),
(2, 'zhangsan', 'e10adc3949ba59abbe56e057f20f883e', '张三',       'user',  1, DATE_SUB(NOW(), INTERVAL 20 DAY)),
(3, 'lisi',     'e10adc3949ba59abbe56e057f20f883e', '李四',       'user',  1, DATE_SUB(NOW(), INTERVAL 15 DAY)),
(4, 'wangwu',   'e10adc3949ba59abbe56e057f20f883e', '王五',       'user',  0, DATE_SUB(NOW(), INTERVAL 5 DAY));

-- 知识库
INSERT INTO t_knowledge_base (id, name, description, created_by, created_at) VALUES
(1, '人事制度', '员工手册、考勤休假等人事相关制度', 1, DATE_SUB(NOW(), INTERVAL 30 DAY)),
(2, 'IT运维',   'VPN、办公网络、设备使用等 IT 支持文档', 1, DATE_SUB(NOW(), INTERVAL 30 DAY)),
(3, '财务报销', '差旅、费用报销流程与标准', 1, DATE_SUB(NOW(), INTERVAL 30 DAY));

-- 文档：status=0 待处理，执行 scripts/init_vector.py 后会被向量化并改为 1
INSERT INTO t_document (id, kb_id, file_name, file_path, file_type, file_size, chunk_count, status, uploaded_by, created_at) VALUES
(1, 1, '员工手册.md',       'data/samples/员工手册.md',       'md', 0, 0, 0, 1, DATE_SUB(NOW(), INTERVAL 10 DAY)),
(2, 1, '考勤与休假制度.md', 'data/samples/考勤与休假制度.md', 'md', 0, 0, 0, 1, DATE_SUB(NOW(), INTERVAL 9 DAY)),
(3, 2, 'VPN使用指南.md',    'data/samples/VPN使用指南.md',    'md', 0, 0, 0, 1, DATE_SUB(NOW(), INTERVAL 8 DAY)),
(4, 3, '费用报销流程.md',   'data/samples/费用报销流程.md',   'md', 0, 0, 0, 1, DATE_SUB(NOW(), INTERVAL 7 DAY));

-- 会话
INSERT INTO t_chat_session (id, user_id, title, created_at, updated_at) VALUES
(1, 2, '年假怎么计算',     DATE_SUB(NOW(), INTERVAL 6 DAY), DATE_SUB(NOW(), INTERVAL 6 DAY)),
(2, 2, 'VPN 连接问题',     DATE_SUB(NOW(), INTERVAL 4 DAY), DATE_SUB(NOW(), INTERVAL 4 DAY)),
(3, 3, '出差报销标准',     DATE_SUB(NOW(), INTERVAL 3 DAY), DATE_SUB(NOW(), INTERVAL 3 DAY)),
(4, 3, '试用期多久',       DATE_SUB(NOW(), INTERVAL 1 DAY), DATE_SUB(NOW(), INTERVAL 1 DAY)),
(5, 1, '测试知识库问答',   NOW(), NOW());

-- 消息（user 提问 / assistant 回答成对出现）
INSERT INTO t_chat_message (session_id, role, content, sources, created_at) VALUES
(1, 'user',      '入职满一年有几天年假？', NULL, DATE_SUB(NOW(), INTERVAL 6 DAY)),
(1, 'assistant', '根据《考勤与休假制度》，累计工作满 1 年不满 10 年的员工，每年享有 5 天带薪年假。', '[{"file_name": "考勤与休假制度.md", "content": "累计工作满1年不满10年的，年休假5天"}]', DATE_SUB(NOW(), INTERVAL 6 DAY)),
(1, 'user',      '年假可以跨年使用吗？', NULL, DATE_SUB(NOW(), INTERVAL 5 DAY)),
(1, 'assistant', '当年年假原则上当年休完，确有需要可顺延至次年 3 月 31 日前使用。', '[{"file_name": "考勤与休假制度.md", "content": "未休年假可顺延至次年3月31日"}]', DATE_SUB(NOW(), INTERVAL 5 DAY)),
(2, 'user',      'VPN 连不上怎么办？', NULL, DATE_SUB(NOW(), INTERVAL 4 DAY)),
(2, 'assistant', '请先确认客户端版本为最新，账号为域账号，若仍失败请联系 IT 服务台分机 8000。', '[{"file_name": "VPN使用指南.md", "content": "常见问题：连接失败请检查客户端版本"}]', DATE_SUB(NOW(), INTERVAL 4 DAY)),
(2, 'user',      'VPN 服务器地址是多少？', NULL, DATE_SUB(NOW(), INTERVAL 2 DAY)),
(2, 'assistant', 'VPN 服务器地址为 vpn.example.com，端口 443。', '[{"file_name": "VPN使用指南.md", "content": "服务器地址：vpn.example.com"}]', DATE_SUB(NOW(), INTERVAL 2 DAY)),
(3, 'user',      '出差住宿标准是多少？', NULL, DATE_SUB(NOW(), INTERVAL 3 DAY)),
(3, 'assistant', '一线城市普通员工住宿标准为每晚 500 元，其他城市每晚 350 元。', '[{"file_name": "费用报销流程.md", "content": "住宿标准：一线城市500元/晚"}]', DATE_SUB(NOW(), INTERVAL 3 DAY)),
(3, 'user',      '报销需要多久到账？', NULL, DATE_SUB(NOW(), INTERVAL 2 DAY)),
(3, 'assistant', '审批通过后，财务会在 5 个工作日内打款到工资卡。', '[{"file_name": "费用报销流程.md", "content": "审批通过后5个工作日内打款"}]', DATE_SUB(NOW(), INTERVAL 2 DAY)),
(4, 'user',      '试用期一般多久？', NULL, DATE_SUB(NOW(), INTERVAL 1 DAY)),
(4, 'assistant', '试用期一般为 3 个月，表现优秀者可申请提前转正。', '[{"file_name": "员工手册.md", "content": "试用期为3个月"}]', DATE_SUB(NOW(), INTERVAL 1 DAY)),
(5, 'user',      '公司上班时间是几点？', NULL, NOW()),
(5, 'assistant', '公司实行弹性工作制，核心工作时间为 10:00-16:00，每日工作满 8 小时。', '[{"file_name": "考勤与休假制度.md", "content": "核心工作时间10:00-16:00"}]', NOW());
