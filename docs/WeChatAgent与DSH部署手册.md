# WeChatAgent 0.4.6 与 DSH 私有微信 AI 好友部署手册

> **使用声明：本手册及其示例仅供学习使用。**

> 适用范围：Windows 10/11 x64；WeChatAgent 0.4.6；独立安装的 DSH 桌面程序；本仓库 `EnterpriseQABase`；微信私聊中的 AI 好友（人格聊天 + 显式本地命令 + 豆包 3.0 语音）。
>
> 文档性质：这是**部署与验收手册**，不是自动化安装脚本。本文不代替现场变更审批，不包含任何真实昵称、微信号、私聊 ID、Speaker ID、API Key、cookie、聊天记录或运行日志。
>
> 本次修订状态：只读核对了仓库代码、公开文档和参考机路径，并执行了第 10.1 节的仓库内离线单测；**没有**执行安装、账号登录、数据库迁移、服务重启、真实微信发送、声音复刻或付费合成。所有“参考机观测”只用于说明路径和版本，不构成客户现场已验证。

## 0. 先看结论

### 0.1 目标链路

```text
同意测试的微信账号（独立测试号）
  -> 匹配的 Weixin 4.2.0.12 x64
  -> WeChatAgent 0.4.6（微信连接、白名单、人格、语音插件）
  -> dsh-social-bridge-plugin 0.4.0（WeChatAgent 自带的 DSH 桥接）
  -> DSH 桌面程序 + 本仓库的 wechat-kb-local-bridge 插件
  -> 127.0.0.1:5000（EnterpriseQABase Flask，单进程）
  -> MySQL / Chroma / 本地或已配置的问答模型
  -> 回复经 WeChatAgent 发送回同一个已授权私聊
```

本手册只处理**已授权私聊**。群聊、未授权私聊、assistant 模式和未映射会话保持原路径，不进入本仓库的本地命令/图片路径。

### 0.2 版本基线

| 组件 | 本手册基线 | 说明 |
| --- | --- | --- |
| Windows | 10/11 x64 | WeChatAgent 0.4.6 的安装范围 |
| WeChatAgent | **0.4.6** | 安装包内置 Node.js/Python 和读取依赖 |
| Weixin | **4.2.0.12 x64（精确匹配）** | 由 0.4.6 安装包准备的匹配客户端；不能只改目录名 |
| WeChatAgent DSH 桥接包 | **dsh-social-bridge-plugin 0.4.0** | WeChatAgent 安装/数据目录中的只读包 |
| DSH 桌面程序 | 参考机为 **0.2.2-rc.5** | 需单独安装；该桥接包的 peer 范围是 `>=0.2.0-rc.2 <0.3.0` |
| 语音对话 API | **1.7.1** | 0.4.6 安装包预置，默认关闭 |
| 语音识别 API | **1.6.0** | 0.4.6 安装包预置，默认关闭；与本文 TTS 不是一回事 |
| 本仓库后端 | 当前交付版本 | Python 3.12、Flask/waitress、MySQL 8、ffmpeg |
| 后端监听 | **127.0.0.1:5000** | 只允许回环；不要暴露到公网或局域网 |
| 数据库增量 | **T22、T27、T28、T29（完整功能）** | 已有库按顺序执行；只做文字查库/偏好时 T27–T29 可跳过；全新库用 `init.sql` |

### 0.3 三个最容易混的点

1. **WeChatAgent 的 `dsh-social-bridge-plugin` 不是本仓库的插件。** 前者负责微信消息与 DSH 的桥接；后者负责 `查知识库`、个人信息、生图等本地前缀。两者都要在 DSH 中可用，但安装位置、维护方和回滚方式不同。
2. **DSH 桌面程序不是 `dsh` 命令行。** WeChatAgent 的“DSH 程序位置”应指向 `DeepSeek Harness.exe`；不要选 `dsh.ps1`、`dsh.exe` 命令行、`WeChatAgent.exe`、`dsh-social-bridge-plugin` 目录或 `cordis.patch.yml`。
3. **本地 TTS 令牌不是豆包 API Key。** 前者只用于 `127.0.0.1:5000/v1/audio/speech`；后者只放在后端进程环境里，用去访问火山引擎。两者不能互换，也不能复用集成 token。

### 0.4 本次“未验证”清单

以下为现场验收清单；第 12.3 节只做摘要，不重复逐项。不能因为本文有命令就视为已通过：

- [ ] WeChatAgent 0.4.6 的全新安装、匹配 4.2.0.12 客户端启动、单账号登录
- [ ] 独立测试号的微信数据库连接验证和读取/发送诊断
- [ ] MySQL 备份、T22/T27/T28/T29 的实际执行和回滚演练
- [ ] `integration_credentials.json` 的实际 ACL、DSH 进程读取权限
- [ ] DSH 桌面 profile 的插件 `inspect/install/verify` 和重启加载
- [ ] 私聊白名单、工作模式、原生 Hook 健康、账号绑定
- [ ] 女娲 Skill 安装、人格卡生成与私聊绑定
- [ ] `查知识库`、个人信息、生图/图生图/结果查询的真实私聊回合
- [ ] 原生图片、链接回退、文本/图片服务器回执
- [ ] 豆包声音复刻 `status=2/4`、试听、首次正式合成计费
- [ ] WeChatAgent 自定义语音 API、微信原生语音气泡和回执
- [ ] 语音识别（ASR）与语音合成（TTS）分别验收

---

## 1. 架构、路径和安全边界

### 1.1 两类插件、两个数据面

```text
WeChatAgent 程序（只读，不修改）
  app/WeChatAgent.exe
  data/workspace/...                 微信账号、白名单、人格、状态
  data/workspace/packages/
    dsh-social-bridge-plugin/        WeChatAgent 自带 DSH 桥接包

DSH 桌面程序（独立安装）
  %USERPROFILE%\.dsh\profiles\desktop\
    cordis.patch.yml                 DSH profile 的补丁层
    cordis.patch.yml.bak-wechat-kb-* 本仓库安装器生成的备份
    ...
  DSH 进程加载两个插件：
    1) WeChatAgent 的 social bridge（由 WeChatAgent 提供路径）
    2) 本仓库的 wechat-kb-local-bridge（由 install.mjs 管理）

本仓库
  server/integrations/wechat_dsh/index.mjs     工程插件入口
  server/integrations/wechat_dsh/install.mjs   仅改 DSH profile 的安装器
  server/app.py                                127.0.0.1:5000
```

**不要做的事：**

- 不要改 `D:/WeChatAgent/app` 或 `D:/WeChatAgent/data/workspace/packages` 中的任何文件。
- 不要把本仓库的 `wechat_dsh` 插件复制进 `dsh-social-bridge-plugin`，也不要把后者的目录当作本仓库插件的入口。
- 不要同时用“DSH bundle 安装”和“patch 安装器”安装本仓库插件；两者会写同一个 `wechat-kb-local-bridge` 行。本文只使用 `install.mjs`。
- 不要从聊天窗口、数据库、DSH 会话或浏览器开发者工具里复制真实内容来“验证”。

### 1.2 参考机只读路径（客户机可不同）

以下路径是本次参考机上实际观察到的结构，用来消除歧义；客户现场以实际安装根目录替换。

```powershell
# 仅作为路径示例；客户机按实际安装位置替换
$PROJECT_ROOT      = 'E:\work\project\study-python\EnterpriseQABase'
$WECHATAGENT_HOME  = 'D:\WeChatAgent'
$DSH_DESKTOP_EXE   = "$PROJECT_ROOT\dsh\DeepSeek Harness.exe"
$DSH_HOME          = "$env:USERPROFILE\.dsh"
$DSH_PROFILE       = "$DSH_HOME\profiles\desktop"

$WECHATAGENT_EXE        = "$WECHATAGENT_HOME\app\WeChatAgent.exe"
$WECHATAGENT_WORKSPACE  = "$WECHATAGENT_HOME\data\workspace"
$SOCIAL_BRIDGE_PACKAGE  = "$WECHATAGENT_WORKSPACE\packages\dsh-social-bridge-plugin"
$SOCIAL_BRIDGE_TEMPLATE = "$WECHATAGENT_HOME\app\resources\project\packages\dsh-social-bridge-plugin"
$PROJECT_PLUGIN         = "$PROJECT_ROOT\server\integrations\wechat_dsh\index.mjs"
$PROJECT_PLUGIN_DIR     = "$PROJECT_ROOT\server\integrations\wechat_dsh"
```

只读核对路径和版本：

```powershell
# 这些命令只读文件元数据，不读取聊天内容或密钥
(Get-Item "$WECHATAGENT_HOME\app\WeChatAgent.exe").VersionInfo |
  Select-Object FileVersion, ProductVersion

(Get-Item "$DSH_DESKTOP_EXE").VersionInfo |
  Select-Object FileVersion, ProductVersion

(Get-Item "$WECHATAGENT_WORKSPACE\state\hook\wechat-4.2.0.12\Weixin.exe").VersionInfo |
  Select-Object FileVersion, ProductVersion

Get-Content "$SOCIAL_BRIDGE_PACKAGE\package.json" -Raw
Get-Content "$PROJECT_PLUGIN_DIR\package.json" -Raw
```

参考机观测值（不是客户承诺值）：

- WeChatAgent `app/WeChatAgent.exe`：产品版本 **0.4.6**。
- DSH 桌面 `dsh/DeepSeek Harness.exe`：文件版本 **0.2.2-rc.5**，产品版本 **0.2.2.0**。
- 匹配微信：`data/workspace/state/hook/wechat-4.2.0.12/Weixin.exe`，文件/产品版本 **4.2.0.12**。
- `dsh-social-bridge-plugin/package.json`：**0.4.0**，peer 为 `@deepseek-ai/dsh >=0.2.0-rc.2 <0.3.0`。

### 1.3 信任边界

| 数据 | 允许去向 | 禁止去向 |
| --- | --- | --- |
| 微信私聊文本 | 本机 DSH/Flask；无前缀的普通文本按原路径进入已配置的上游模型 | 本仓库不会把本地前缀命令的原文发给在线模型 |
| 本地知识库摘录 | 只在 DSH 插件内渲染为本地回复 | 不发送给在线模型；不写入微信插件配置 |
| 微信偏好（名字/语言/格式） | MySQL `t_wechat_preference`，只存有界结构化值 | 不存聊天原文、附件、历史；不存微信身份明文 |
| 生图提示词 | 只在 Flask 创建请求的内存中使用，发送给 AICodeWith | 不写 MySQL、不写日志、不返回模型 |
| 生图结果 URL | 同聊天文本/原生图片投递 | 不发送给模型；不下载非官方主机 |
| 语音样本 | 经操作者同意的本地文件，提交到火山引擎声音复刻 | 不进仓库、不进聊天、不写日志 |
| 集成 token 明文 | DSH 进程可读的受保护文件或用户环境变量 | 不写 `cordis.patch.yml`、不提交、不打印 |
| 豆包 API Key | 仅 Flask 进程环境 | 不进插件设置、不进 DSH、不进响应/日志 |
| 本地 TTS token | Flask `.env` 与 WeChatAgent 自定义语音设置 | 不用于上游、不复用 JWT/集成 token |
| 微信数据库/聊天记录 | 仅由 WeChatAgent 按 2.1 的授权读取；部署人员不打开 | 不复制、不导出到工单/仓库/聊天 |

### 1.4 单进程和端口

- 本手册要求后端使用 `APP_HOST=127.0.0.1`、`APP_PORT=5000`；启动前检查实际监听地址。
- 只能运行一个 `uv run python app.py` 业务进程。不要用 `flask run`、debug reloader、gunicorn 多 worker 或同时启动两个 `app.py`。
- 5000 只应监听回环地址：

```powershell
Get-NetTCPConnection -LocalPort 5000 -State Listen |
  Select-Object LocalAddress, LocalPort, OwningProcess
```

如果 `LocalAddress` 是 `0.0.0.0` 或 `::`，先停止服务并把 `APP_HOST` 改回 `127.0.0.1`，不要继续配置微信。

---

## 2. 前置条件、授权和备份

### 2.1 账号与同意

1. **使用独立测试微信账号。** 不要拿客户主账号、家人账号或包含真实业务聊天的账号做首次部署。
2. 测试账号的所有者/使用者必须**书面同意**：程序会读取该账号的微信数据库、联系人/会话元数据和消息，用于本机 AI 回复；语音样本还需单独同意。
3. 测试号只加入一个由部署人员控制的测试好友。不要加入客户群、真实客户、供应商或任何敏感群。
4. 测试内容只用合成文本，例如“你好，介绍一下你自己”“查知识库：年假怎么规定？”。不要在测试消息、截图、工单或本文中放真实姓名、手机号、地址、订单号、证件号。
5. 如果要复刻声音，只使用**成年人本人、明确同意、只用于本项目**的录音；不要用客户、同事、家人、未成年人或网络素材。

### 2.2 软件与资源

- Windows 10/11 x64，至少 6 GiB 可用空间（安装/迁移另计）。
- WeChatAgent 0.4.6 官方安装包，匹配的 Weixin 4.2.0.12。
- 单独安装的 DSH 桌面程序（不是 WeChatAgent 内置程序）。
- Python 3.12、[uv](https://docs.astral.sh/uv/)、MySQL 8（含 `mysql` 客户端）。
- Node.js（含 npx；用于 `install.mjs` 和女娲 Skill 安装）。
- ffmpeg/ffprobe：豆包合成返回 MP3 时可不转码；插件要求 WAV 或需要 PCM→WAV 时必须有 ffmpeg。先检查：

```powershell
ffmpeg -version
ffprobe -version
```

- 如果使用本地 Ollama 问答，先准备模型；如果使用中转站，先确认允许把问题和检索原文发送到该服务。

### 2.3 备份

在改任何配置前：

1. 备份 MySQL 业务库（使用现有备份脚本或 DBA 流程）。
2. 备份 `server/.env`、`server/integration_credentials.json`、`server/model-provider.enc`（如有）到离线受控位置。
3. 备份 DSH profile 的 `cordis.patch.yml`；安装器自身也会生成 `.bak-wechat-kb-<时间戳>`，但不要只依赖它。
4. 记录当前 WeChatAgent 的安装根目录、DSH 桌面 exe 路径、微信客户端路径、后端版本和插件版本。
5. **不要备份或复制微信聊天数据库到工单、网盘、聊天或代码仓库。**

---

## 3. Windows 安装：WeChatAgent 0.4.6 + Weixin 4.2.0.12 + DSH 桌面

本节安装器行为、预置版本来自 WeChatAgent 0.4.6 发布说明和参考机只读观测；本次未重新安装验证。

### 3.1 安装 WeChatAgent 0.4.6

1. 从 WeChatAgent 0.4.6 官方发布页下载安装器，并核对发布页提供的 SHA-256：

```powershell
Get-FileHash .\WeChatAgent-Setup-0.4.6-x64.exe -Algorithm SHA256
```

   **只有哈希与发布清单一致才运行。** 按实际下载文件名替换命令中的文件名；不要从群文件、网盘转发或未知镜像安装。

2. 退出所有微信、WeChatAgent 和 DSH 实例。安装器会要求选择安装根目录：
   - `app/`：程序文件；
   - `data/`：配置、缓存和运行数据。
3. 运行安装器，按提示完成。安装后不要手工修改 `app/` 下的文件；0.4.6 会对匹配客户端目录启用保护。
4. 打开 WeChatAgent，进入首次配置。先不要添加真实好友。

### 3.2 选择匹配的 Weixin 4.2.0.12

WeChatAgent 0.4.6 全新安装使用 **微信 4.2.0.12 x64**。安装包会准备对应的外置组件；不要拿日常使用的其他微信版本代替。

1. 在 WeChatAgent 中打开“设置 → 微信与 DSH → 匹配微信程序位置”。
2. 选择匹配客户端中的 `Weixin.exe`。参考机路径为：

```text
D:\WeChatAgent\data\workspace\state\hook\wechat-4.2.0.12\Weixin.exe
```

   客户机以安装根目录为准，不要只按目录名判断版本。
3. 保存时程序会读取实际文件版本并核验启动器、核心文件和对应组件。只有检查通过才保存。
4. 如果界面提示版本不匹配、核心缺失或组件未就绪：
   - 不要改文件名/目录名伪装版本；
   - 不要手工替换 DLL；
   - 退出微信后重新运行 0.4.6 安装器或从发布包恢复匹配客户端；
   - 仍失败时收集**不含账号/路径隐私**的错误码，联系维护方。
5. 由 WeChatAgent 的“打开微信”入口启动匹配客户端，不要直接双击另一个日常微信。登录后确认进程路径是上面的 `Weixin.exe`。

只读核对：

```powershell
Get-Process Weixin -ErrorAction SilentlyContinue |
  Select-Object Id, Path
```

如果同时出现多个 `Weixin.exe` 路径，先全部退出，再只从 WeChatAgent 打开匹配客户端；不要让两个账号/两个客户端同时连同一套桥接。

> 参考机只读观测：上述 `Weixin.exe` 的文件/产品版本均为 4.2.0.12。**本次未执行安装或登录，不能把该观测当作客户现场验收。**

### 3.3 单独安装 DSH 桌面程序

WeChatAgent 0.4.6 **不再携带 DSH 桌面程序**，也不会自动下载或安装 DSH。安装包只保留微信桥接插件和 SDK。

1. 从 DSH 官方下载页安装 Windows 桌面程序；已有可用 DSH 可继续使用。
2. 在 WeChatAgent 的“首次配置 → 安装并连接 DSH”选择桌面程序实际路径：
   - 正确：`DeepSeek Harness.exe`
   - 错误：`dsh` 命令行/`dsh.ps1`
   - 错误：`WeChatAgent.exe`
   - 错误：`dsh-social-bridge-plugin` 目录
   - 错误：`cordis.patch.yml`
3. 参考机只读观测的桌面程序路径是：

```text
E:\work\project\study-python\EnterpriseQABase\dsh\DeepSeek Harness.exe
```

   文件版本 0.2.2-rc.5，产品版本 0.2.2.0。客户机如装在别处，按实际路径替换。
4. 登录 DSH 自己的模型账号。注意：这是 DSH 的模型账号，不是本仓库的集成 token，也不是豆包语音 API Key。
5. **完整退出 DSH（托盘 → 退出），再重新打开。** 只关窗口不等于退出。

### 3.4 先安装/启用 WeChatAgent 的 social bridge

WeChatAgent 首次配置会提供一个“复制插件路径”的入口。实际生效的是数据目录中的包：

```text
D:\WeChatAgent\data\workspace\packages\dsh-social-bridge-plugin
```

`app/resources/project/packages/dsh-social-bridge-plugin` 是安装包内的源模板，不是运行中的插件路径。以 WeChatAgent 界面复制出来的路径为准，只添加一次；不要同时添加模板路径。

在 DSH 中：

1. 添加并启用 WeChatAgent 提供的 `dsh-social-bridge-plugin`。
2. 若 DSH 已有同一插件，不要重复添加；确认版本/路径没有指向 `app/resources`。
3. 该包是 WeChatAgent 的只读组件；本仓库不修改、不重装、不把本仓库插件塞进它。
4. 安装/修改后完整退出并重开 DSH，再启动 WeChatAgent 服务。

### 3.5 安装后的路径/版本检查

```powershell
# 只读检查，不读取配置内容
$checks = @(
  "$WECHATAGENT_HOME\app\WeChatAgent.exe",
  "$WECHATAGENT_WORKSPACE\state\hook\wechat-4.2.0.12\Weixin.exe",
  "$DSH_DESKTOP_EXE",
  "$SOCIAL_BRIDGE_PACKAGE\package.json",
  "$PROJECT_PLUGIN"
)
foreach ($p in $checks) {
  [pscustomobject]@{
    Path   = $p
    Exists = Test-Path -LiteralPath $p
  }
}
```

---

## 4. 独立测试号登录与微信数据库验证

### 4.1 登录

1. 确认所有非测试微信已退出；任务管理器/进程列表中只剩匹配客户端。
2. 从 WeChatAgent 打开匹配微信，使用**独立测试号**登录。
3. 不要在这个账号上打开客户聊天、群或文件。
4. 如果测试号需要扫码/辅助验证，由账号持有人本人在场完成；不要把验证码、二维码或登录凭证发到群里。

### 4.2 在 WeChatAgent 中验证数据库

按 0.4.6 首次配置流程：

1. 自动查找账号；
2. 选择**测试账号**，不要选到同机其他账号；
3. 点击“连接并验证数据库”；
4. 完成标志是：**账号与数据库验证通过**。

这里的“数据库验证”是 WeChatAgent 内置的读取器/账号目录/数据库一致性检查，不是让操作者去查询聊天库。应用会读取所需的元数据和消息数据；部署人员不需要、也不应该打开 `db_storage`、`Msg*.db`、`message.db` 等文件。

如果失败：

- 检查是否从 WeChatAgent 打开匹配客户端，而不是另一个微信；
- 检查是否只登录了一个账号；
- 检查 Windows 文件权限是否允许 WeChatAgent 读取该客户端数据目录；
- 检查版本是否精确 4.2.0.12；
- 收集界面错误码和**不含账号/路径隐私**的诊断结果；不要上传原始数据库。

### 4.3 读取/发送诊断

在“设置 → 诊断”执行读取/发送检查。只记录：

- 通过/失败；
- 错误码；
- 检查时间；
- 组件版本。

不要截取包含聊天列表、昵称、头像、消息预览或数据库路径的整屏。

### 4.4 加入测试私聊白名单

1. 用测试好友账号给测试号发一条普通问候。
2. 在 WeChatAgent“聊天”中找到该好友，加入允许的私聊范围。
3. 打开“设置此聊天”：
   - 工作模式：**聊天模式**（不是 assistant/助手模式）；
   - 人格：先用示例人格，验收通过后再换客户人格；
   - 保存。
4. 保存底部“保存设置”，按界面提示应用配置。
5. 当前只允许一个测试好友；不要为了省事把“全部私聊”打开。

此时只是 WeChatAgent 侧白名单。稍后还要在 DSH 插件配置里写同一个 `wechat:private:<TEST_PRIVATE_ID>`，形成**两道门**。

---

## 5. EnterpriseQABase 后端（5000）

### 5.1 安装依赖

```powershell
cd $PROJECT_ROOT
cd .\server

uv sync
```

如果客户机离线，按仓库离线安装说明准备 uv 缓存和 Python 运行时；不要在客户机临时从不可信源下载依赖。

### 5.2 `server/.env` 模板

从 `server/.env.example` 复制为 `server/.env`，**只在私有终端编辑**。下面只列本手册相关项，所有尖括号值都必须替换；不要把真实值写进本文档或工单。

```dotenv
APP_ENV=production
DEBUG=0
APP_HOST=127.0.0.1
APP_PORT=5000
WEB_ORIGINS=http://127.0.0.1:5173

JWT_SECRET=<AT_LEAST_32_RANDOM_CHARS>
MODEL_SETTINGS_SECRET=<AT_LEAST_32_RANDOM_CHARS>

DB_HOST=127.0.0.1
DB_PORT=3306
DB_NAME=<DATABASE_NAME>
DB_USER=<LEAST_PRIVILEGE_DB_USER>
DB_PASSWORD=<DB_PASSWORD>

INTEGRATION_ENABLED=1
INTEGRATION_CREDENTIALS_FILE=integration_credentials.json
INTEGRATION_INBOX_DIR=
INTEGRATION_UPLOAD_DIR=integration

# 豆包 3.0 本地 OpenAI 兼容 TTS
DOUBAO_TTS_LOCAL_TOKEN=<LOCAL_RANDOM_TOKEN_NOT_PROVIDER_KEY>
DOUBAO_TTS_API_KEY=<VOLCENGINE_API_KEY>
DOUBAO_TTS_TIMEOUT_SECONDS=15
DOUBAO_TTS_MAX_REQUEST_BYTES=65536
DOUBAO_TTS_MAX_RESPONSE_BYTES=12582912
DOUBAO_TTS_MAX_INPUT_CHARS=500

# AICodeWith 私有生图；只在 Flask 进程读取
AICODEWITH_API_KEY=<AICODEWITH_API_KEY>

# T28/T29 自动投递
WECHATAGENT_ROOT=D:\WeChatAgent\data\workspace
WECHATAGENT_DSH_PATCH=C:\Users\<USER>\.dsh\profiles\desktop\cordis.patch.yml
IMAGE_AUTO_DELIVERY_ENABLED=1
IMAGE_AUTO_IMAGE_ENABLED=1
IMAGE_TASK_WORKER_ENABLED=1
IMAGE_TASK_POLL_SECONDS=3

# 需要 WAV 转码时
VOICE_FFMPEG_PATH=ffmpeg
```

说明：

- `DOUBAO_TTS_API_KEY` 留空时后端会回退到通用 `API_KEY`；本部署**显式填写专用值**，避免误用其他模型的 Key。
- `DOUBAO_TTS_LOCAL_TOKEN` 是本地 Bearer，至少 32 字节随机值；不要复用 `JWT_SECRET`、`KB_INTEGRATION_TOKEN` 或豆包 Key。
- `MODEL_SETTINGS_SECRET` 在仅用本地 Ollama、且不使用 OpenAI 兼容中转站时可留空；一旦要在 Web 保存中转站 Key，生产环境必须单独设置为至少 32 字符，不能依赖 `JWT_SECRET` 回退。
- `WEB_ORIGINS` 在 `APP_ENV=production` 下必须明确，不能用 `*`。
- 生产环境不要用 MySQL `root`；建专用库用户，只授予该库所需权限。迁移可使用具备该库 DDL 权限的账号，业务运行账号只授予所需 DML 权限。
- `.env`、`integration_credentials.json`、`model-provider.enc` 都要限制为运行账户可读写，不要给 `Everyone`。

安全的“只检查变量名是否存在”的命令（不打印值）：

```powershell
Select-String -Path .\server\.env -Pattern '^(DOUBAO_TTS_LOCAL_TOKEN|DOUBAO_TTS_API_KEY|AICODEWITH_API_KEY|INTEGRATION_CREDENTIALS_FILE)=' |
  ForEach-Object { ($_.Line -split '=', 2)[0] }
```

### 5.3 启动和健康检查

首次部署或升级已有库时，先完成 5.4 的初始化/迁移（必要时先停旧后端），再执行本节启动；不要在迁移前用新代码启动。

```powershell
cd $PROJECT_ROOT\server
uv run python app.py
```

另开一个终端：

```powershell
Invoke-RestMethod http://127.0.0.1:5000/api/health
# 期望：status = ok

Get-NetTCPConnection -LocalPort 5000 -State Listen |
  Select-Object LocalAddress, LocalPort, OwningProcess
```

只允许一个监听进程；不要再用第二个终端启动 `app.py`。

### 5.4 已有库按需执行 T22、T27、T28、T29

**适用边界：** 本手册只新增以下四个迁移。假定现场数据库已经是当前后端的可启动基线；如果更早的 T05/T07c/T13 等前置迁移缺失，先按原部署文档补齐，不属于本文授权范围。

| 顺序 | 迁移 | 作用 | 回滚 |
| --- | --- | --- | --- |
| 1 | `20261209_t22_wechat_preference_up.sql` | 偏好表 `t_wechat_preference` | `..._down.sql` |
| 2 | `20261210_t27_image_task_up.sql` | 生图任务表 `t_integration_image_task` | `..._down.sql` |
| 3 | `20261211_t28_image_delivery_up.sql` | 链接投递字段/索引 | `..._down.sql` |
| 4 | `20261212_t29_native_image_up.sql` | 原生图片投递字段/索引 | `..._down.sql` |

执行顺序固定为 **T22 → T27 → T28 → T29**。T28/T29 以 T27 表存在为前提，不能先跑。只做 `查知识库` 不需要执行这四个增量；启用个人信息但不用生图时执行 T22；T27–T29 仅 `生图`/`图生图` 需要。

```powershell
cd $PROJECT_ROOT

# 如旧后端在运行，先停；确认没有待处理生图任务
# 备份数据库后再执行；下面会提示输入密码，不要把密码写进命令
$DB_USER = '<DB_USER>'
$DB_NAME = '<DATABASE_NAME>'

# PowerShell 不支持 < 输入重定向，交给 cmd 执行；按需按顺序执行
cmd /d /c "mysql --default-character-set=utf8mb4 -h 127.0.0.1 -u $DB_USER -p $DB_NAME < .\server\sql\migrations\20261209_t22_wechat_preference_up.sql"

# 只做文字查库/偏好：T22 后即可停止；以下三条仅生图需要
cmd /d /c "mysql --default-character-set=utf8mb4 -h 127.0.0.1 -u $DB_USER -p $DB_NAME < .\server\sql\migrations\20261210_t27_image_task_up.sql"

cmd /d /c "mysql --default-character-set=utf8mb4 -h 127.0.0.1 -u $DB_USER -p $DB_NAME < .\server\sql\migrations\20261211_t28_image_delivery_up.sql"

cmd /d /c "mysql --default-character-set=utf8mb4 -h 127.0.0.1 -u $DB_USER -p $DB_NAME < .\server\sql\migrations\20261212_t29_native_image_up.sql"
```

全新安装：

- 使用 `server/sql/init.sql` 初始化空库；
- `init.sql` **会删除同名表并写测试数据**，绝不能对已有生产库执行；
- 全新库已包含 T22/T27/T28/T29 的结构。

**不要执行 T20。** T20 是独立图片文档 OCR 的迁移，不属于本手册的四个迁移。若现场需要文档图片 OCR，另行审批并核实 T20 是否已存在；不要把它和私聊 `图生图` 混为一谈。

### 5.5 迁移后的只读验证

```sql
-- 只检查结构，不读取聊天/提示词
SHOW TABLES LIKE 't_wechat_preference';
SHOW TABLES LIKE 't_integration_image_task';

SHOW COLUMNS FROM t_integration_image_task LIKE 'chat_scope';
SHOW COLUMNS FROM t_integration_image_task LIKE 'delivery_state';
SHOW COLUMNS FROM t_integration_image_task LIKE 'image_state';
```

期望：

- 若只执行了 T22，只验证 `t_wechat_preference`；以下生图表/列检查不适用。
- `t_wechat_preference` 存在，且有 `client_name`、`subject_key`、`pref_key`、`pref_value`。
- `t_integration_image_task` 存在，`chat_scope` 为 `CHAR(64)`，`delivery_state`、`image_state` 存在。
- T29 会把已有的 `confirmed/accepted/unconfirmed` 链接任务标成 `image_state='disabled'`，避免重复发图；这是预期行为。

不要用 `SELECT *` 查看任务表：其中 `recipient_key`、`account_id` 是私聊/账号绑定信息，不应出现在工单或截图里。需要排障时只查必要的状态列，并在分享前脱敏。

### 5.6 集成凭据：最小权限

先在 Web 管理后台建一个**专用普通用户**（不要用 admin），例如 `<EQA_INTEGRATION_USER>`，记录允许访问的知识库 ID `<KB_ID>`。集成 token 绑定这个用户名，不需要把该用户密码交给 DSH。若后端已设 `APP_ENV=production`，预置测试账号的默认口令会被拒绝；先在开发模式改好 admin 密码（或直接在 `init.sql` 预置 PBKDF2 强密码），再创建该用户。

对于本手册的完整功能，集成凭据只保留：

```json
{
  "clients": [
    {
      "name": "<EQA_WECHAT_CLIENT>",
      "token_sha256": "<TOKEN_SHA256_64_HEX>",
      "username": "<EQA_INTEGRATION_USER>",
      "kb_ids": [<KB_ID>],
      "permissions": ["search", "memory", "image"]
    }
  ]
}
```

权限含义：

| 权限 | 用途 | 不要给时 |
| --- | --- | --- |
| `search` | `/api/integration/search`，`查知识库` | 前缀会本地 fail-closed，不回落在线模型 |
| `memory` | 名字/回复语言/回复格式的本地 CRUD | 个人信息前缀返回本地拒绝 |
| `image` | `/api/integration/image/*` 创建/查询任务 | 生图前缀返回本地拒绝 |

**不要添加** `ask`、`kb:read`、`document:read`、`document:write`、`kb:intent`。这些不是本手册的私聊前缀所需；`/api/integration/ask` 对 `search+memory+image` 凭据应返回 `scope_denied`。如果客户只需要文字查库，可以进一步删掉 `memory` 和 `image`。

`kb_ids` 必填且不能为空；服务端会强制知识库范围，请求体不能扩大。客户端名和 token 哈希不能重复。凭据文件损坏或缺失时，`INTEGRATION_ENABLED=1` 会拒绝启动（fail closed）。

### 5.7 本地生成集成 token、SHA-256 和 TTS 本地 token

以下命令把集成 token 直接写到受保护文件，**不在终端回显明文**。先创建只有当前 Windows 用户可访问的目录：

```powershell
$SecretDir = "$env:LOCALAPPDATA\EQA-Secrets"
New-Item -ItemType Directory -Force -Path $SecretDir | Out-Null
icacls $SecretDir /inheritance:r /grant:r "${env:USERNAME}:(OI)(CI)F" | Out-Null
```

生成集成 token（写到仓库和 WeChatAgent 安装目录之外）：

```powershell
$Py = "$PROJECT_ROOT\server\.venv\Scripts\python.exe"
$TokenFile = Join-Path $SecretDir 'wechat-kb.token'

& $Py -c "import pathlib, secrets, sys; pathlib.Path(sys.argv[1]).write_text(secrets.token_urlsafe(48), encoding='utf-8')" $TokenFile

# 只输出 SHA-256；不会输出 token 明文
& $Py -c "import hashlib, pathlib, sys; p=pathlib.Path(sys.argv[1]); print(hashlib.sha256(p.read_text(encoding='utf-8').encode('utf-8')).hexdigest())" $TokenFile
```

把输出的 64 位十六进制 SHA-256 填到 `integration_credentials.json` 的 `token_sha256`；明文 token 保留在 `$TokenFile`。安装器的 `--token-file` 只把该路径写入 DSH profile，插件运行时才读取文件内容；不要把这个文件放进仓库或 `D:/WeChatAgent`。

生成 TTS 本地 token（与集成 token、豆包 Key 都不同）：

```powershell
$Py = "$PROJECT_ROOT\server\.venv\Scripts\python.exe"
& $Py -c "import secrets; print(secrets.token_urlsafe(48))"
```

把输出**手工**填入 `server/.env` 的 `DOUBAO_TTS_LOCAL_TOKEN`，以及在 WeChatAgent 自定义语音 API 的密钥栏。这个值不要写进 `cordis.patch.yml`。如果终端会留历史，使用私有终端并在完成后清理。

**不要手工生成这些值：**

- `chat_scope`：由本仓库插件/服务端对已授权私聊 key 计算 SHA-256；
- `readerAccountId`/`account_id`：由 installed WeChatAgent 目录公式计算，64 位十六进制；
- WeChatAgent native token、微信数据库密钥、DSH 模型凭据：由各自程序管理，本文不读取、不复制。

即使参考机或上一版环境已有 managed block，客户现场也必须重新 `inspect/verify`；不要因为“之前装过”跳过权限、白名单和版本核对。

---

## 6. DSH 私有桥接插件安装

### 6.1 安装前必须确认的六件事

1. EnterpriseQABase 在 `127.0.0.1:5000` 返回 `{"status":"ok"}`。
2. `INTEGRATION_ENABLED=1`，凭据文件存在且 JSON 合法。
3. 后端只有一个业务进程。
4. 集成 token 明文放在 DSH 进程可读的受保护文件，或用户级 `KB_INTEGRATION_TOKEN`。
5. WeChatAgent 中测试私聊已加入允许范围，工作模式为聊天模式。
6. DSH 桌面程序和 WeChatAgent 的 social bridge 已能正常通信（先按 WeChatAgent 自己的诊断验收）。

### 6.2 先停服务

- 在 WeChatAgent 中停止助手服务；
- 从托盘完整退出 DSH；
- 从托盘完整退出 WeChatAgent（不是只关窗口）。

插件 profile 只在 DSH 启动时读取；在运行中改文件不会自动生效。

### 6.3 只读 inspect

```powershell
cd $PROJECT_ROOT

node .\server\integrations\wechat_dsh\install.mjs inspect `
  --profile "$DSH_PROFILE" `
  --project-root "$WECHATAGENT_WORKSPACE" `
  --check-health --json
```

重点看：

- `installed`：是否已有 managed block；
- `wechat.configOk`：WeChatAgent 配置是否可读；`verify` 另输出 `configValid`；
- `wechat.privateWhitelist` 是否包含测试私聊；
- `wechat.workModes` 中该私聊是否为 `social`（未显式设置时默认 `social`）；
- `wechat.sessions` 中该私聊的 `approved` 是否为 `true`；
- `health.ok` 是否为 `true`。

**输出可能包含测试私聊 ID、账号目录和会话映射。** 不要把原始 JSON 发到群里或工单；需要留档时先脱敏。

### 6.4 dry-run，再 apply

```powershell
# 以下变量沿用第 1.2 节；新开终端时先重新设置
$TokenFile = Join-Path $env:LOCALAPPDATA 'EQA-Secrets\wechat-kb.token'
$KB_ID = '<KB_ID>'                        # 只填正整数，不带尖括号
$TEST_PRIVATE_ID = '<TEST_PRIVATE_ID>'    # 只填数字，不带尖括号
$CHAT = "wechat:private:$TEST_PRIVATE_ID"

node .\server\integrations\wechat_dsh\install.mjs install `
  --profile "$DSH_PROFILE" `
  --project-root "$WECHATAGENT_WORKSPACE" `
  --kb-id $KB_ID `
  --chat "$CHAT" `
  --token-file "$TokenFile" `
  --dry-run

# 检查 dry-run 输出后，确认无误再执行：
node .\server\integrations\wechat_dsh\install.mjs install `
  --profile "$DSH_PROFILE" `
  --project-root "$WECHATAGENT_WORKSPACE" `
  --kb-id $KB_ID `
  --chat "$CHAT" `
  --token-file "$TokenFile" `
  --apply
```

安装器行为：

- 拒绝把 DSH profile 放在 `D:/WeChatAgent/app` 或 `D:/WeChatAgent/data/workspace/packages` 下；
- 只改目标 profile 的 `cordis.patch.yml`；
- 改前生成 `.bak-wechat-kb-<时间戳>` 备份；
- 幂等：重复执行维护一个 managed block；
- 不写 token、不读 token 内容、不改 WeChatAgent 程序或 social bridge 包。

**不要同时执行：**

```text
dsh plugin --profile desktop add <本仓库插件目录>
```

这是可选的 bundle 安装方式，会与 patch 安装器争用同一个 `wechat-kb-local-bridge` 行。本文只使用 `install.mjs`。

### 6.5 配置字段

安装器写入的插件行大致如下（路径和值会被实际参数替换，下面是结构示意）：

```yaml
- insert:
    - id: wechat-kb-local-bridge
      name: "file:///.../server/integrations/wechat_dsh/index.mjs"
      config:
        {
          "projectRoot": "D:\\WeChatAgent\\data\\workspace",
          "baseUrl": "http://127.0.0.1:5000",
          "kbId": 1,
          "allowedPrivateChats": ["wechat:private:<TEST_PRIVATE_ID>"],
          "tokenEnv": "KB_INTEGRATION_TOKEN",
          "tokenFile": "C:\\Users\\<USER>\\AppData\\Local\\EQA-Secrets\\wechat-kb.token",
          "markerFile": "E:\\...\\runtime\\wechat-kb\\local-chats.json",
          "requestTimeoutMs": 6000,
          "imageTimeoutMs": 20000,
          "imageStatusTimeoutMs": 20000,
          "searchLimit": 6,
          "maxReplyChars": 1100,
          "autoLookup": true,
          "kbIntentRouting": true,
          "kbIntentTimeoutMs": 2500,
          "scrubLocalHistory": true
        }
```

关键字段：

| 字段 | 要求 |
| --- | --- |
| `projectRoot` | WeChatAgent `data/workspace` 绝对路径 |
| `baseUrl` | 只能是回环地址，默认 `http://127.0.0.1:5000` |
| `kbId` | 正整数，且必须在该集成凭据的 `kb_ids` 内 |
| `allowedPrivateChats` | 精确 `wechat:private:<id>`；不要放群或通配符 |
| `tokenFile` / `tokenEnv` | `tokenFile` 优先；安装器通常会同时写入默认 env 名和文件路径，实际使用时文件优先；不要写在 `cordis.patch.yml` 里 |
| `markerFile` | 只存“此聊天曾返回本地内容”的无原文标记 |
| `requestTimeoutMs` | 1000–15000；默认 6000 |
| `searchLimit` | 1–8 |
| `maxReplyChars` | 300–4000；默认 1100 |
| `autoLookup` / `kbIntentRouting` | 旧兼容字段；**前缀-only 路径不用自动探测/分类器**，不要误以为打开就会自动查库 |
| `scrubLocalHistory` | 默认 true；替换 DSH surface 上的本地原文事件 |

### 6.6 verify 和重启顺序

```powershell
cd $PROJECT_ROOT

node .\server\integrations\wechat_dsh\install.mjs verify `
  --profile "$DSH_PROFILE" --json
```

期望：`installed: true`、`configValid: true`、`pluginPath` 指向本仓库的 `index.mjs`、`wechat` 状态包含测试私聊且 approved。

可选的 CLI 只读校验（不是启动桌面程序）：

```powershell
dsh --profile desktop --dump-config | Select-String 'wechat-kb-local-bridge'
```

注意：该命令会输出 profile 配置，可能包含私聊 ID；不要整段粘贴到外部。`dsh` 命令行和 `DeepSeek Harness.exe` 桌面程序是两个入口，不要把 CLI 当成桌面程序填给 WeChatAgent。

重启顺序：

1. 确认 WeChatAgent 服务已停止；
2. 托盘退出 DSH；
3. 托盘退出 WeChatAgent；
4. 启动 DSH 桌面程序，等待就绪；
5. 启动 WeChatAgent；
6. 从 WeChatAgent 打开匹配微信，确认测试号；
7. 在 WeChatAgent 中“准备配置”（如有该提示），再启动助手服务；
8. 看诊断：微信读取、发送、DSH 插件、后端健康都通过；
9. 由测试好友发一条普通文本，确认有普通回复；
10. 再发 `查知识库：<合成问题>`，确认走本地回复。

### 6.7 回滚

先停服务，再 dry-run：

```powershell
node .\server\integrations\wechat_dsh\install.mjs uninstall `
  --profile "$DSH_PROFILE"
```

确认后：

```powershell
node .\server\integrations\wechat_dsh\install.mjs uninstall `
  --profile "$DSH_PROFILE" --apply
```

然后完整重开 DSH。若 managed block 之外的 profile 内容也被误改，停止服务并恢复安装器生成的 `cordis.patch.yml.bak-wechat-kb-<时间戳>`；恢复后再次完整重启。不要用旧备份覆盖客户后来手工添加的其他 DSH 配置而不核对差异。

---

## 7. 私聊命令、图片和回执

### 7.1 只支持这些显式前缀

| 用户发送 | 行为 |
| --- | --- |
| `查知识库：<问题>` | 本地 `/api/integration/search`，只保留配置 kb 的正文证据；不调用在线模型 |
| `查知识库: <问题>` | 同上（ASCII 冒号） |
| `查知识库，<问题>` | 同上（中文/英文逗号或顿号） |
| `查知识库 <问题>` | 同上（ASR 空白） |
| `保存个人信息：我的名字叫<NAME>` | 本地保存 `name`；1–40 个文字/数字/空格/`.·-_'’` |
| `保存个人信息：回复语言改成<LANG>` | 保存 `reply_language`；支持常见中文/英文名称和 `zh/en/ja/ko/fr/de/es` |
| `保存个人信息：回复格式是<FORMAT>` | 保存 `reply_format`；`plain/markdown/concise/detailed/bullet` |
| `查看个人信息` | 列出该身份当前范围的三类偏好 |
| `忘记个人信息：名字` | 删除 `name`；也支持 `reply_language`、`reply_format` |
| `生图：<描述>` | 提交一个固定 AICodeWith 任务（描述 ≤1000 字），本地回排队确认 |
| `生图, <描述>` | 同上（ASCII/中文逗号；只有空格而无前缀标点不触发） |
| `图生图：任务 <TASK_ID>，<描述>` | 只能引用**同凭据、同账号、同私聊、已完成**的生图任务官方 URL；不接收客户端 URL/图片字节；描述 ≤1000 字 |
| `生图结果：<TASK_ID>` | 查询任务状态；完成时返回官方 HTTPS 链接，作为手动兜底 |

`查知识库`/`保存个人信息`/`忘记个人信息` 可用中英文冒号、逗号或顿号；`生图` 只接受中英文冒号或逗号；`图生图` 可省略“任务”二字。

**不符合前缀的文本：**

- `总结我的项目经验`、`帮我画一只猫`、`生图 一只猫` 等没有精确前缀的文本，走普通上游聊天/原路径；
- 不会调用本仓库的 KB/memory/image 分类器；
- 群聊、未授权私聊、assistant 模式、未映射会话完全跳过前缀解析。

前缀识别在**已授权私聊**内先做；空/非法前缀、缺少账号/发送者、缺少 `memory`/`image` 权限时，返回固定的本地用法/拒绝回复，**不会回落到在线模型**。

### 7.2 信息准确和“本地回复”标记

- 本地回复由 DSH 插件渲染为桥接的最终文本；用户看到的是正常微信消息，内部可能有 `RESPOND:` 包装。
- 本地回复不会发给在线模型；轮次结束时会替换 DSH surface 上的原文事件，并写一个不含原文的持久标记。
- 本地回复之后如果再发**普通**消息，插件会重建“可信系统/人格 + 当前用户行”的请求，不把旧摘录、窗口或摘要发给模型。这是有意的取舍：会丢弃该会话更早的在线上下文。
- 不要在本地回复后马上测试“模型是否记得前文”；这是预期的不记忆，不是故障。

### 7.3 图片 OCR 与任务图生图的区别

| 场景 | 触发 | 实际做什么 | 是否进入本仓库生图表 | 费用/回执 |
| --- | --- | --- | --- | --- |
| 普通图片消息/图片理解 | 用户直接发图，无前缀 | WeChatAgent 的图片感知路径把**当前图片**交给支持图片输入的模型；插件不 OCR、不上传生成服务 | 否 | 取决于模型；微信消息回执由 WeChatAgent 负责 |
| 文档图片 OCR | 通过集成上传图片文档 | 本仓库文档索引/OCR，要求 T20；不是私聊前缀路径 | 否 | 文档任务；不在本手册范围 |
| `生图：<描述>` | 显式前缀 | 固定 `gpt-image-2`、`1:1`、`1K`、`n=1`、`medium` 的异步任务；无输入图 | 是（T27） | 付费上游；本地排队 + 任务轮询 |
| `图生图：任务 <ID>，<描述>` | 显式前缀 | 读取同凭据/账号/私聊的**已完成生成任务**，把其已校验官方 URL 作为 `image_urls`；不接收用户上传图 | 是（T27） | **新的付费生成**；不是 OCR |
| `生图结果：<ID>` | 显式前缀 | 查询任务；完成时返回官方链接 | 查询 | 不创建新任务 |

必须说清楚：

- **OCR 不是本插件的私聊功能。** 本插件不会在普通图片消息上调用 `/api/integration/documents/<id>/ocr`，也不会自动把图片上传到生图服务。
- **`图生图` 不是“把当前图片换风格”。** 它只引用之前由本系统生成并完成的任务；用户不能传任意图片或 URL。
- 普通图片消息如果被本地历史标记影响，后续普通回合只保留**当前图片/说明**，不携带旧图、旧摘录或旧知识库内容；这是安全重建，不是 OCR 失败。
- 图片 OCR 的文档路径依赖 T20；本手册**不执行 T20**，也不把它算作 T22/T27–T29 的一部分。

### 7.4 生图、回退和回执

T27 创建：

- 服务端固定上游 `POST https://api.aicodewith.ai/v1/images/generations`，模型/尺寸/分辨率/数量/质量固定；
- key 只从 Flask 的 `AICODEWITH_API_KEY` 读取；
- 创建请求只带提示词、稳定幂等键、`chat_scope`、可选 `recipient_key`/`account_id`/`reference_task_id`；
- 提示词不写 MySQL、不写日志；
- 立即返回 `queued` 和任务编号。

T29 原生图片优先：

1. 后台 worker 轮询完成；
2. 从官方 HTTPS 主机、禁重定向、无凭据、字节/像素有界地下载；
3. 归一化为 PNG，写入 WeChatAgent `state/hook/outgoing-images/eqa-*.png`；
4. 通过本机原生 `POST /SendImgMsg` 提交 `{wxidorgid, path}`；
5. 只有 reader 出现**新的出站 type-3 行**，且 MD5/size 匹配、`serverId` 非零，才记 `confirmed`。

T28 链接回退：

- 只有**提交前的确定性失败**才回退：下载/PNG/文件系统/HTTP 4xx/`ret != 0` 等；
- 回退通过本机原生 `POST /SendTextMsg` 发送一条官方链接；
- `ret=0` 只表示**提交被接受**，不是送达；
- worker 再轮询 reader `/api/v1/messages`，出现同账号/同聊天、精确文本、新 `localId`、非零 `serverId` 才记 `confirmed`；
- 超时/5xx/畸形响应等**提交后不确定**的情况，只核对回执，绝不改发链接/重发图片；
- 重启时 `sending` 只核对回执；`preparing` 可安全重试；`sending`/`unconfirmed` 不要手工重置后重发。

手动兜底始终保留：`生图结果：<TASK_ID>` 返回官方 HTTPS 链接。即使自动投递被跳过（账号切换、白名单撤销、工作模式变化、Hook 不可用、`image` 权限缺失），也能手动查。

**不要做的事：**

- 不要为了“让它发出去”而重置 `sending`/`unconfirmed` 行或重新点一次生图；
- 不要在 `account_id` 属于另一个账号时重置任务；
- 不要把 `result_url` 或任务表原始行发到群里；
- 不要在群里发 `生图` 前缀后期待它生效（群聊不解析）。

### 7.5 安全排障矩阵

| 现象 | 先检查 | 安全处理 |
| --- | --- | --- |
| 普通消息无回复 | WeChatAgent 服务、微信读取/发送诊断、测试私聊白名单、DSH 连接 | 先修连接；不要读取聊天库 |
| 有普通回复，但 `查知识库` 无本地回复 | 是否精确前缀；插件 `allowedPrivateChats`；`search` 权限；`kbId`；`/api/health` | 看插件元数据日志的 `mode/status/chars/evidence`，不要打印问题或摘录 |
| `查知识库` 返回“未配置/不可用/无匹配” | token 文件权限、`INTEGRATION_CREDENTIALS_FILE`、`kb_ids`、后端日志 | 这是 fail-closed；不会回落在线模型，不要改成自动探测 |
| 个人信息命令返回 403/本地拒绝 | 凭据是否有 `memory`；T22 是否执行；身份是否完整（账号/发送者/私聊） | 只加 `memory`，不要加 `ask`/文档权限 |
| `生图` 返回未授权/未配置 | `image` 权限；`AICODEWITH_API_KEY`；插件是否 approved private | 缺 key/权限时不会发起付费调用；先修配置 |
| `生图` 创建后一直 queued | 后台 worker 是否启动；`IMAGE_TASK_WORKER_ENABLED`；上游任务状态/额度；任务 `deadline` | 用 `生图结果` 手动查；不要重复提交同一提示词 |
| 已完成但没收到图/链接 | `WECHATAGENT_ROOT`、`runtime.sender=wechat-hook`、native hook health、账号绑定、`image` 权限、可选 `WECHATAGENT_DSH_PATCH` 白名单 | 看 `delivery_state`/`image_state`；手动 `生图结果`；不要重置 sending/unconfirmed |
| 图片发送结果不明 | 是否已有 type-3 行/本地 `sending` | 只查回执；不重发、不改发链接 |
| 链接发送结果不明 | 是否已有精确文本/新 `localId`/serverId | 只查回执；不重发 |
| TTS 401 | 插件里填的是 **TTS 本地 token** 吗；是否误填豆包 Key | 修正本地 token；不要打印 token |
| TTS 403 | 请求是否来自非回环地址/反向代理 | 只允许 `127.0.0.1` 直连；不要暴露 5000 |
| TTS 503 | `.env` 的本地 token/豆包 Key 是否存在；进程是否重启加载 | 检查变量名存在性，不打印值 |
| TTS 502/504 | 火山引擎网络、额度、Speaker 状态、超时 | 用官方状态查询/试听；不要把上游正文回显到聊天 |
| 声音复刻 55000000/权限错误 | API Key 是否开通语音服务/复刻；Speaker 是否属于同账号；合成 `X-Api-Resource-Id` 是否匹配 | 在控制台核对服务和音色；不要混用旧/新鉴权头 |
| 语音合成测试通过但微信没语音 | 插件权限/聊天分配；是否恰好一个 TTS 插件；native voice hook 是否就绪；模型是否选择 `RESPOND_VOICE` | 用内置短句试听；检查语音发送回执；不要把“测试通过”当成“微信已收到” |
| 语音识别没结果 | 是否用 speech-recognition 1.6.0/独立 ASR；是否误把 `/v1/audio/speech` 填给识别 | TTS 端点不转写；ASR 单独配置、单独授权 |
| DSH 插件改了没生效 | 是否只关窗口；profile 是否重启加载；安装器是否写对 profile | 完整托盘退出 DSH 再开；`verify`；看备份差异 |
| 端口被占用/有两个后端 | `Get-NetTCPConnection -LocalPort 5000`；`Get-Process` | 只保留一个 `app.py`；不要用多 worker |

排障日志只保留错误码/阶段/字符数；不要复制 `SocialInputWindow`、`untrusted_chat`、消息正文、图片 URL、`recipient_key`、`account_id` 到工单。

---

## 8. 用 Nuwa 生成人格卡并绑定私聊

### 8.1 边界

在用于制作人格卡的智能体环境安装女娲。以 Codex 或 DSH 为例：

```powershell
npx skills add alchaincyf/nuwa-skill
```

该命令来自女娲公开 README；本次未在 DSH 中实际执行安装。

重开对应的智能体会话，确认可以调用女娲 Skill。选取本人同意使用的对话样本，可以用手动挑选、已脱敏的聊天片段或录音转写，保留称呼、方言、口头禅和上下句。原始聊天记录、录音和人格卡建议放在本机忽略目录，例如 `runtime/nuwa-persona/`。用本地模型处理私人素材时，确保没有配置外部模型回退。若使用线上模型，模型服务会收到输入的样本。

先用几条未参与提炼的对话测试文字风格，再绑定到微信小号的指定私聊。人格卡负责表达方式；豆包负责把文字读成复刻音色。遇到身份询问时按 AI 好友身份回答，涉及家庭往事只使用有依据的资料。

### 8.2 推荐给 Nuwa 的脱敏提示

```text
你是人格卡整理助手。只使用我提供的、已脱敏且本人同意的素材。
不要补写真实姓名、账号、地址、公司、学校、联系方式或任何可识别信息。
目标：生成一张适合“微信 AI 好友”的中文人格卡，让语气自然、边界清楚、不过度承诺。

请输出 Markdown：
# <PERSONA_NAME>
## 身份与关系
## 语气与节奏
## 常用表达（只给合成示例，不含真实口头禅来源）
## 兴趣与话题边界
## 不确定/拒答方式
## 安全边界
## 禁止事项

要求：
- 明确这是 AI，不冒充真人；
- 不制造情感依赖，不索取隐私，不诱导转账；
- 不提供医疗/法律/投资等确定性结论；
- 不声称能查看未授权的文件、聊天或系统；
- 所有示例用 <PLACEHOLDER>，不要写入真实标识。
```

把 `<PERSONA_NAME>`、`<PLACEHOLDER>` 换成**现场经本人同意的化名/占位**；本文不提供真实昵称。

### 8.3 人工审核清单

- [ ] 没有真实姓名、微信号、电话、地址、公司/学校、证件号、订单号
- [ ] 没有第三方隐私或未同意的模仿
- [ ] 明确 AI 身份，不声称自己是真人
- [ ] 不索取密码/token/隐私，不诱导转账或线下见面
- [ ] 不制造依赖、不进行情感操控、不隔离用户与亲友
- [ ] 医疗/法律/投资等问题明确建议咨询专业人士
- [ ] 不确定时承认不确定；不编造“我看到了文件/聊天”
- [ ] 与客户品牌/合规要求一致
- [ ] 卡片只包含表达风格和行为边界，不包含工具权限（权限在 WeChatAgent/DSH 里单独配置）

### 8.4 粘贴和绑定

1. 在 WeChatAgent 打开“人格”；
2. “新建”或“导入”人格卡，粘贴审核后的 Markdown，保存；
3. 打开“聊天 → 测试好友 → 设置此聊天”；
4. 工作模式选“聊天模式”，人格选刚保存的卡；
5. 保存该聊天和底部“保存设置”；
6. 人格变更后按提示**重启助手服务**；
7. 只把这个卡绑定到测试私聊；不要绑定客户群或未授权好友。

人格卡只决定表达风格和行为提示，**不会**授予知识库/文件/命令/生图权限。显式前缀仍优先本地处理；提示词不能改变授权边界。

---

## 9. 豆包 3.0 声音复刻与语音合成

### 9.1 先区分“复刻”和“合成”

| 阶段 | 做什么 | 使用位置 | 是否收费 |
| --- | --- | --- | --- |
| 声音复刻/音色注册 | 上传 10–60 秒、≤10 MB 的同意样本，训练 Speaker ID | 火山引擎官方接口/控制台 | 以控制台开通/套餐为准；训练次数有限 |
| 试听 demo | `status=2` 或 `4` 后，用返回的 `demo_audio` 试听 | 官方响应 | demo 链接 1 小时有效；正式合成另计 |
| 正式合成 | 用 Speaker ID 调 TTS，生成微信语音 | 本仓库 `/v1/audio/speech` → 官方 TTS | **第一次正式合成可能触发音色激活/槽位计费**；以控制台账单为准 |
| 微信发送 | 把 WAV 交给 WeChatAgent 原生语音 Hook | WeChatAgent | 不额外调用本仓库 TTS |

### 9.2 录音样本要求

- 只使用**成年人本人、书面同意、只用于本项目**的录音；
- 单人、清晰、无音乐、无第二人声、无敏感内容；
- **10–60 秒**；
- 文件 **≤10 MB**；
- 格式支持 `wav/mp3/ogg/m4a/aac/pcm`；`pcm` 只支持 24 kHz 单声道；
- 建议保留原始 WAV，不要反复有损转码。

检查时长和大小：

```powershell
$Sample = '<CONSENTED_SAMPLE_PATH>'
$Duration = & ffprobe -v error -show_entries format=duration -of default=nw=1:nk=1 $Sample
$SizeMB = (Get-Item $Sample).Length / 1MB
[pscustomobject]@{ DurationSeconds = [double]$Duration; SizeMB = [math]::Round($SizeMB, 2) }
```

只有 `10 <= DurationSeconds <= 60` 且 `SizeMB <= 10` 才提交。不要把样本放进仓库。

### 9.3 官方声音复刻请求

当前官方 3.0 音色注册接口（以控制台/官方文档最新版本为准）：

```text
POST https://voice.cn-beijing.volces.com/api/v3/tts/voice_clone
```

建议请求头：

```http
Content-Type: application/json
X-Api-Key: <VOLCENGINE_API_KEY>
X-Api-Request-Id: <RANDOM_UUID>
```

说明：

- 当前新控制台通常只需 `X-Api-Key`；`X-Api-Request-Id` 用于排查，建议每次生成 UUID。
- 部分旧控制台/旧文档还会出现 `X-Api-App-Key`、`X-Api-Access-Key`；那是旧鉴权方式，不要和新版 `X-Api-Key` 混填。按当前账号控制台的示例为准。
- 响应头 `X-Tt-Logid` 可用于官方支持定位，但不要把它和 token、聊天内容一起公开。
- 声音复刻请求本身与 TTS 合成的 `X-Api-Resource-Id` 不是同一个字段；合成时由本仓库固定 `volc.seedtts3.default`，不要把它误加到复刻请求里。

安全的最小示例（占位符；不会打印 Key/Speaker ID/Base64）：

```powershell
$env:VOLC_API_KEY   = '<VOLCENGINE_API_KEY>'
$env:VOLC_SPEAKER_ID = '<SPEAKER_ID_ALLOCATED_IN_CONSOLE>'
$env:VOLC_SAMPLE     = '<CONSENTED_SAMPLE_PATH>'

$bytes = [IO.File]::ReadAllBytes($env:VOLC_SAMPLE)
if ($bytes.Length -gt 10MB) { throw 'sample exceeds 10 MB' }

$body = @{
  speaker_id = $env:VOLC_SPEAKER_ID
  audio = @{
    data   = [Convert]::ToBase64String($bytes)
    format = 'wav'
  }
  language = 0
  extra_params = @{
    demo_text = '这是一段用于试听的简短示例。'
  }
} | ConvertTo-Json -Depth 5 -Compress

$response = Invoke-RestMethod `
  -Method Post `
  -Uri 'https://voice.cn-beijing.volces.com/api/v3/tts/voice_clone' `
  -Headers @{
    'X-Api-Key'       = $env:VOLC_API_KEY
    'X-Api-Request-Id' = [guid]::NewGuid().ToString()
  } `
  -ContentType 'application/json; charset=utf-8' `
  -Body ([Text.Encoding]::UTF8.GetBytes($body))

# 只打印状态，不打印 speaker_id/demo_audio
"status=$($response.status) code=$($response.code)"
```

示例固定 `audio.format = 'wav'`；样本为 mp3/ogg/m4a/aac/pcm 时改成对应格式（pcm 仅 24 kHz 单声道）。

`safe short example` 的要点：

- 不把 `speaker_id`、`demo_audio`、Key、完整 Base64 写到本文/群/工单；
- 不把响应整体 `Write-Output`；
- 样本路径只在操作者本机使用；
- 失败时只记录 `code`/`message` 的脱敏短码，不记录上游完整响应。

### 9.4 状态、demo 和首次计费

以下状态码和有效期来自公开文档，本次未用真实账号复验。

响应中的：

- `status=2`：训练成功（Success）；
- `status=4`：已激活（Active）；
- `status=2` 或 `4` 都可以调用 TTS；
- `status=3`：失败；
- `status=0`：未找到；
- `demo_audio`：成功时返回，**1 小时有效**；需要就立即下载到受控位置，不要长期依赖 URL。

**计费提醒：**

1. `demo_audio` 只是试听，不等于正式合成。
2. 第一次用该 Speaker 做**正式 TTS 合成**时，可能触发音色激活/槽位费用；具体以火山引擎控制台账单和合同为准。
3. 所以流程必须是：官方复刻 → `status=2/4` → 试听 demo → 人工确认音色 → 再用极短、无个人信息的文本做一次正式合成验收。
4. 不要把“试听测试”反复点很多次；WeChatAgent 的“试听”也可能产生少量服务额度。

### 9.5 本仓库的本地 TTS 接口

本仓库只提供 OpenAI 兼容的**合成**入口，固定上游，不支持任意 URL：

```text
POST http://127.0.0.1:5000/v1/audio/speech
Authorization: Bearer <DOUBAO_TTS_LOCAL_TOKEN>
Content-Type: application/json
```

支持字段：

| 字段 | 值 |
| --- | --- |
| `model` | 必须精确 `doubao-tts-3.0` |
| `input` | 非空；≤500 字符 |
| `voice` | Speaker ID，匹配 `[A-Za-z0-9][A-Za-z0-9_-]{0,127}`；**由插件请求传入**，不是 `.env` 固定 |
| `response_format` | `mp3` 或 `wav`，默认 `mp3` |
| `speed` | 0.5–2.0，默认 1.0 |

安全限制：

- 只接受回环 peer；不信任 `X-Forwarded-For`/`X-Real-IP`；
- 本地 token 与豆包 Key 分离；
- 请求体、响应体、输入字符数、上游超时都有上限；
- 上游固定 `https://voice.cn-beijing.volces.com/api/v3/text-to-speech/{voice}/streaming`，请求头 `X-Api-Key` + `X-Api-Resource-Id: volc.seedtts3.default`；
- 错误响应不包含 Key、上游正文或提示词；
- 关闭重定向，避免把 Key 带到其他主机。

### 9.6 直接测试本地接口

先在一个**私有**终端设置占位变量（不要把实际值写进本文）：

```powershell
$env:EQA_TTS_LOCAL_TOKEN = '<LOCAL_TTS_TOKEN>'
$headers = @{ Authorization = "Bearer $env:EQA_TTS_LOCAL_TOKEN" }

$body = @{
  model           = 'doubao-tts-3.0'
  input           = '这是一段不带个人信息的试音。'
  voice           = '<SPEAKER_ID>'
  response_format = 'wav'
  speed           = 1.0
} | ConvertTo-Json

$out = Join-Path $env:TEMP 'eqa-tts-test.wav'
$resp = Invoke-WebRequest `
  -Method Post `
  -Uri 'http://127.0.0.1:5000/v1/audio/speech' `
  -Headers $headers `
  -ContentType 'application/json; charset=utf-8' `
  -Body ([Text.Encoding]::UTF8.GetBytes($body)) `
  -OutFile $out `
  -PassThru

[pscustomobject]@{
  Status      = $resp.StatusCode
  ContentType = $resp.Headers['Content-Type']
  Bytes       = (Get-Item $out).Length
}

& ffprobe -v error -show_entries format=duration,size -of default=nw=1 $out
```

期望：HTTP 200、`audio/wav` 或 `audio/mpeg`、文件非空、`ffprobe` 可读。不要打印 `$body`（含有 Speaker ID）或 `Authorization`。

### 9.7 在 WeChatAgent 中配置自定义语音 API

1. 在“能力 → 能力目录”打开预置的“语音对话 API 1.7.1”；
2. 勾选允许插件运行；
3. 在“语音合成”里选择“自定义 API”；
4. 协议选择 **OpenAI 兼容 `/audio/speech`**；
5. 基础地址填：

```text
http://127.0.0.1:5000/v1
```

   WeChatAgent 会在其后追加 `/audio/speech`。如果界面字段要求完整路径，则填 `http://127.0.0.1:5000/v1/audio/speech`；不要同时把 `/v1` 和 `/v1/audio/speech` 拼成重复路径。
6. 鉴权选 `Authorization: Bearer`，密钥填 **TTS 本地 token**，不是豆包 Key；
7. 模型填 `doubao-tts-3.0`；
8. 音色填 `<SPEAKER_ID>`；
9. 超时建议 20 秒（与后端 15 秒上游 + 转码预算匹配）；
10. 点“试听/测试”。测试使用内置短句，可能产生少量额度；它只证明服务可用，不证明微信已收到语音；
11. 在“授权能力与聊天”中授予 `audio_synthesize`（需要识别才授予 `audio_read`，并选择识别方式）；
12. 只分配测试私聊；同一聊天只保留一个可用的 TTS 插件；
13. 保存插件设置，按提示重启 WeChatAgent 服务。

**不要：**

- 把豆包 API Key 填到插件设置；
- 把 `http://127.0.0.1:5000/v1/audio/speech` 暴露到局域网；
- 把“试听”通过当成“微信语音发送”通过；
- 同时把同一个聊天分给两个 TTS 插件。

### 9.8 本地 token 与提供方 Key 的区别

| 名称 | 生成/来源 | 存放 | 只用于 | 泄露后的影响 |
| --- | --- | --- | --- | --- |
| `KB_INTEGRATION_TOKEN` | 本地随机生成，服务端只存 SHA-256 | DSH 可读 token 文件/环境变量 | Flask `/api/integration/*` | 可按权限读知识库/偏好/生图；立即轮换 |
| `DOUBAO_TTS_LOCAL_TOKEN` | 本地随机 32+ 字节 | Flask `.env` + WeChatAgent 自定义 API | 本机 `/v1/audio/speech` | 本机合成滥用；轮换即可 |
| `DOUBAO_TTS_API_KEY` | 火山引擎控制台 | **仅** Flask 进程环境 | 官方复刻/TTS | 可能产生费用；立即在控制台轮换 |
| `AICODEWITH_API_KEY` | AICodeWith 控制台 | **仅** Flask 进程环境 | 生图任务 | 可能产生费用；立即轮换 |
| DSH 模型账号 Key | DSH 自己的登录/配置 | DSH 管理 | DSH 模型调用 | 按 DSH/模型平台轮换 |
| WeChatAgent native token | WeChatAgent 管理 | WeChatAgent 状态目录 | 本机 Hook | 不读取、不复制；按 WeChatAgent 文档处理 |

**不要复用：**

- `DOUBAO_TTS_LOCAL_TOKEN` ≠ `KB_INTEGRATION_TOKEN`；
- `DOUBAO_TTS_API_KEY` ≠ 本地 token；
- `AICODEWITH_API_KEY` ≠ 豆包 Key；
- 任何一个都 ≠ `JWT_SECRET` / `MODEL_SETTINGS_SECRET`。

### 9.9 区分 ASR：语音识别不是 `/v1/audio/speech`

- 本仓库的 `/v1/audio/speech` 只做 **TTS 合成**，没有转录能力。
- 微信收到的语音要变成文字，需要 WeChatAgent 的语音识别 API（预置 1.6.0）或本仓库 Web 的 T21 ASR；它们是不同路径、不同权限、不同测试。
- 语音识别的测试（识别一段录音）不能证明 TTS；TTS 的试听也不能证明 ASR。
- DSH 私聊前缀看到的是 ASR 转写后的文本；插件不接收原始音频做知识库/生图。
- 不要把 `http://127.0.0.1:5000/v1/audio/speech` 填到“语音识别”的自定义 API 里；那会以 400/415 失败或得到音频而不是文字。

### 9.10 声音复刻/合成常见错误

| 现象 | 可能原因 | 处理 |
| --- | --- | --- |
| 401 / 鉴权失败 | 火山 Key 缺失/过期；把本地 TTS token 当成了火山 Key | 用控制台当前 API Key；本地 token 只在插件→5000 使用 |
| 403 / 权限不足 | 未开通语音合成/声音复刻；Key 无对应服务权限；账号不匹配 | 在控制台开通服务、确认账号/项目/地域；不要反复重试 |
| 55000000 / resource mismatch | Speaker 与 `X-Api-Resource-Id` 不匹配；音色不属于该服务 | 重新用 3.0 复刻；合成固定 `volc.seedtts3.default`；不要混用 ICL 2.0 的 `seed-icl-*` |
| 45001107 | Speaker ID 不存在/被删/不是同账号 | 核对控制台音色列表；不要在另一个账号复用 |
| 45001101 | 参数缺失/格式错 | 检查 `speaker_id`、`audio.data`、`audio.format`、Base64 |
| 45001105 | Base64 解码失败/音频为空 | 重新读取原始文件；不要在 PowerShell 里截断 Base64 |
| 45001108 | 音频转码失败/格式不支持 | 用 wav/mp3；pcm 必须 24 kHz 单声道 |
| 45001114 / 45001122 | 音质差/噪声/无人声 | 重录：安静环境、单人、10–60 秒 |
| 45001109 | 参考文本与音频不一致 | 不传 `text`，或逐字提供准确文本 |
| 45001123 | 训练次数用尽 | 换有剩余次数的 Speaker/套餐 |
| 45001127 | 样本审核拒绝 | 更换合法、同意的样本；不要用他人/敏感素材 |
| 本地 401 | 插件填错本地 token；Bearer 缺失 | 用 `DOUBAO_TTS_LOCAL_TOKEN`，不是豆包 Key；不要打印 |
| 本地 403 | 不是回环请求 | 只从本机 `127.0.0.1` 调用；不要加反向代理 |
| 本地 400 `invalid_model` | 模型不是 `doubao-tts-3.0` | 精确填写 |
| 本地 400 `invalid_voice` | Speaker ID 含空格/换行/非法字符 | 只填控制台 ID，去掉引号/空格 |
| 本地 400 `input_too_long` | 超过 500 字符 | 缩短；插件正常回复通常 <400 字 |
| 本地 503 `not_configured` | 本地 token 或豆包 Key 为空 | 检查 `.env` 变量名存在性；重启后端 |
| 本地 502/504 | 上游网络/额度/超时 | 查官方状态；不要重试轰炸；不要回显上游正文 |
| 本地 503 `conversion_unavailable` | ffmpeg 不在 PATH | 安装 ffmpeg 或设置 `VOICE_FFMPEG_PATH` 绝对路径 |
| 微信没收到语音 | 插件未授权/未分配；native voice hook 未就绪；模型没选语音 | 检查 `audio_synthesize`、单一 TTS 插件、语音发送回执；不要伪造成功 |

---

## 10. 验收清单

### 10.1 静态与离线检查

```powershell
cd $PROJECT_ROOT

# 1) 插件单测（离线、mock，不连微信/DSH/真实 token）
node --test "server/integrations/wechat_dsh/tests/*.test.mjs"

# 2) 豆包 TTS 单测（离线、mock 上游）
cd .\server
.\.venv\Scripts\python.exe -m unittest tests.test_doubao_tts -v

# 3) T22 偏好
.\.venv\Scripts\python.exe -m unittest tests.test_t22_wechat_memory -v

# 4) T27/T28/T29 生图与投递
.\.venv\Scripts\python.exe -m unittest tests.test_t27_image_generation -v
.\.venv\Scripts\python.exe -m unittest tests.test_t28_image_delivery -v
```

本次修订实测（2026-12-04）：Node 137/137；Python 45/45（TTS）+ 12/12（T22）+ 22/22（T27）+ 33/33（T28），合计 112/112。全量后端离线回归 `uv run python -m unittest discover -s tests -p "test_*.py"` 为 530/530。

说明：

- 这些测试不连真实微信/MySQL/Ollama/火山/AICodeWith；它们不能替代现场验收。
- 如果测试文件或计数与本文不同，以当前仓库实际输出为准；不要把测试输出里的路径/夹具内容贴到外部。
- 没有 `test_t29_native_image.py` 时，T29 的覆盖在 `test_t28_image_delivery.py` 中，按仓库实际测试文件执行。

### 10.2 现场验收（只使用测试号）

1. **基础连接**：普通“你好”有回复。
2. **私聊门**：群聊、未授权私聊发 `查知识库：...`，不应触发本地库；普通消息仍按原路径。
3. **本地查库**：测试私聊发 `查知识库：<合成问题>`，回复应来自配置的 kb；不带出 `chunk_id`/分数/内部路径。
4. **偏好**：
   - `保存个人信息：我的名字叫<NAME>`
   - `查看个人信息`
   - `忘记个人信息：名字`
   逐步验证，并确认数据库中只有有界值，无聊天原文。
5. **无前缀**：发“总结我的项目经验”，应走普通上游路径，不调用 KB/memory/image。
6. **生图**：`生图：一只坐在窗台上的橘猫`，应先收到排队确认；用 `生图结果：<TASK_ID>` 查。
7. **图生图**：确认同一私聊有已完成生成任务后，再发 `图生图：任务 <TASK_ID>，把背景换成雪地`；不要用未完成任务或他人任务。
8. **图片/回退**：确认自动图片或链接之一到达；记录 `delivery_state`/`image_state`/回执，不重复发送。
9. **语音合成**：微信里明确说“用语音回答”，确认原生语音气泡和音频；检查回执，不要只看文本。
10. **ASR 分离**：发一条测试语音，确认转写文字进入普通路径；再单独验证 TTS，不要把两者混为一个测试。
11. **重启恢复**：重启后端/DSH 后，确认已持久任务和标记不造成重复发送；`sending/unconfirmed` 不重置。
12. **撤销**：把测试私聊移出白名单，再发前缀；应跳过本地路径/不发送，不能继续调用付费服务。

### 10.3 回执和“确认”的含义

- 文本：`ret=0` 只是提交；只有 reader 出现新出站精确文本、新 `localId`、非零 `serverId` 才是 `confirmed`。
- 图片：`ret=0` 只是提交；只有新出站 type-3、MD5/size 匹配、非零 `serverId` 才是 `confirmed`。
- `unconfirmed` 是诚实的“未确认”，不是失败后可重发的许可；不要为了“让它成功”而重复发送。
- 语音：WeChatAgent 的语音发送也有独立回执；本仓库的 TTS 200 只代表音频生成成功，不代表微信已收到。

### 10.4 验收记录

记录：

- 版本/路径/端口；
- 每一步通过/失败；
- 错误码（脱敏）；
- 是否产生费用；
- 未验证项。

**不要记录：** 真实昵称、微信号、私聊 ID、Speaker ID、token、Key、聊天原文、原始音频、完整结果 URL、`recipient_key`、`account_id`。

---

## 11. 回滚

### 11.1 插件/配置回滚

1. 停止 WeChatAgent 助手服务；
2. 托盘退出 DSH 和 WeChatAgent；
3. dry-run 并执行 `install.mjs uninstall --profile "$DSH_PROFILE" --apply`；
4. 如果补丁文件被其他改动影响，恢复对应的 `cordis.patch.yml.bak-wechat-kb-<时间戳>`；
5. 完整重开 DSH，确认 `wechat-kb-local-bridge` 不再加载；
6. 在 WeChatAgent 中移除测试私聊的本地能力/语音插件分配，或直接停用测试服务。

### 11.2 数据库回滚

只有在**决定放弃本功能**且已备份时才执行。顺序必须与升级相反：

```text
T29 down -> T28 down -> T27 down -> T22 down
```

对应文件：

```text
20261212_t29_native_image_down.sql
20261211_t28_image_delivery_down.sql
20261210_t27_image_task_down.sql
20261209_t22_wechat_preference_down.sql
```

风险：

- T27 down 会 `DROP TABLE t_integration_image_task`，历史任务/回执状态丢失；
- T28/T29 down 会删除投递字段，未完成的自动投递会失去恢复依据；
- T22 down 会删除偏好表；
- 不要在有 `sending`/`unconfirmed` 任务时直接回滚；
- 不要把微信原始数据库当作本项目数据库来“回滚”。

### 11.3 密钥、声音和人格

- 轮换 `KB_INTEGRATION_TOKEN`，删除凭据文件中的对应客户端，重启 DSH；
- 轮换 `DOUBAO_TTS_LOCAL_TOKEN`，更新 `.env` 和 WeChatAgent 插件设置；
- 轮换火山引擎 API Key；按控制台能力删除/停用测试 Speaker（如支持），删除本地样本；
- 轮换 `AICODEWITH_API_KEY`（如怀疑泄露）；
- 删除测试人格卡或解除私聊绑定；
- 保留测试记录时只保留脱敏版本。

---

## 12. 兼容性、限制和未验证项

### 12.1 兼容性

| 项目 | 兼容范围 | 备注 |
| --- | --- | --- |
| WeChatAgent | 0.4.6 | 0.4.6 全新安装使用 Weixin 4.2.0.12 |
| Weixin | 4.2.0.12 x64 | 精确匹配；普通文件/引用发送不在 4.2 Hook 范围 |
| DSH 桌面 | 参考 0.2.2-rc.5；桥接包 peer `>=0.2.0-rc.2 <0.3.0` | 升级 DSH 0.3.x 前必须重验；不要直接替换 |
| social bridge | 0.4.0 | WeChatAgent 只读包；不要修改/替换 |
| speech-synthesis | 1.7.1 | 0.4.5+ 宿主；支持自定义 OpenAI `/audio/speech` |
| speech-recognition | 1.6.0 | 与 TTS 分开；同一聊天只配一个转写来源 |
| 本仓库后端 | 当前交付 | 单进程；MySQL 8；Python 3.12；ffmpeg |
| 端口 | 5000 回环 | 不要暴露公网/局域网 |
| 数据库 | T22/T27/T28/T29 | 已有库按序；全新库 `init.sql` |

### 12.2 已知限制

- 本插件只处理**私聊、显式前缀**；没有自动分类器，没有“所有消息自动查库”。
- 群聊、未授权、assistant、未映射会话不解析前缀；不要用群聊测试本地库。
- 本地回复有意丢弃更早的在线上下文；这是安全取舍。
- 普通图片消息的 OCR/理解取决于模型和 WeChatAgent 图片路径，不由本插件 OCR；`图生图` 只引用已完成的生成任务。
- 微信原生图片/链接回执是 at-most-once；结果不明时不重发。
- 4.2 Hook 暂不支持常规文件/引用发送；群聊真实 @ 未在本手册范围验收。
- 本仓库 TTS 只支持一次性 OpenAI 兼容合成，不支持 Realtime 语音对话；WeChatAgent 的 Realtime 朗读是另一条路径。
- 声音复刻/首次正式合成可能计费；先 demo、后短文本验收。
- 不要把 `DOUBAO_TTS_LOCAL_TOKEN` 或 `KB_INTEGRATION_TOKEN` 写进 `cordis.patch.yml`。

### 12.3 实际未验证

本手册未执行安装、登录、数据库迁移、重启、真实微信发送、生图、声音复刻、付费 TTS 或语音回执。逐项现场签字项见 0.4；第 10.1 节的离线单测已在本仓库执行，不能替代现场验收。

---

## 13. 参考资料

仓库内：

- [WeChatAgent DSH 集成说明](../server/integrations/wechat_dsh/README.md)
- [内部集成接口与 MCP 契约](../server/integrations/README.md)
- [T22 微信持久偏好安装与验收](T22-微信持久偏好-安装与验收.md)
- [T21 语音消息验证记录](T21-语音消息-验证记录.md)
- [Windows 联网安装手册](Windows联网安装手册.md)

已安装的 WeChatAgent 0.4.6 公开文档（参考机只读）：

- `D:\WeChatAgent\app\resources\project\README.md`
- `docs/EXTERNAL_DSH.md`、`docs/WECHAT_4_2_0_12.md`
- `docs/VOICE_OUTPUT.md`
- `optional-extensions/speech-synthesis/README.md`

官方/上游：

- [WeChatAgent 0.4.6 Release](https://github.com/sourcepro5/WeChatAgent/releases/tag/v0.4.6)
- [DSH 官方下载](https://www.deepseek.com/harness/)
- [女娲 Skill 仓库](https://github.com/alchaincyf/nuwa-skill)
- [豆包语音 3.0 概述](https://docs.volcengine.com/docs/doubao-voice/seed-tts-3-0-intro?lang=zh)
- [豆包语音 3.0 音色注册](https://docs.volcengine.com/docs/doubao-voice/seed-tts-3-0-voice-cloning-register?lang=zh)
- [豆包语音 3.0 音色查询](https://docs.volcengine.com/docs/doubao-voice/seed-tts-3-0-voice-query?lang=zh)
- [豆包语音 3.0 错误码](https://docs.volcengine.com/docs/doubao-voice/seed-tts-3-0-voice-cloning-errors?lang=zh)

> 官方接口、字段和计费会变化；上线前以控制台当前文档和账单为准。本文中的 `status`、错误码、10–60 秒、10 MB、资源 ID 和计费提醒均来自公开文档/仓库实现，实际账号权限和价格以火山引擎控制台为准。
