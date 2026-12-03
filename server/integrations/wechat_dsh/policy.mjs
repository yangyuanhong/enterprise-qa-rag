/**
 * Pure policy helpers for the private-only WeChatAgent -> EnterpriseQABase path.
 *
 * Nothing in this module performs I/O, calls a model or reads a secret.  The DSH
 * plugin deliberately keeps these decisions pure so they can be exhaustively
 * exercised with synthetic messages and retrieval rows.
 */

export const MAX_QUERY_CHARS = 1000;

// Fixed phrase appended to local image replies.  It is also a fail-closed
// tripwire: if a surface scrub is unsupported and a local image reply survives
// in history, later outbound requests must not carry it to the online model.
export const IMAGE_LOCAL_MARKER = '（本机生图任务，未发送到线上模型）';

// Fixed phrases emitted only by this plugin's local replies.  They are used as a
// fail-closed outbound tripwire when a history seed/window/repair prompt still
// carries local source text after a restart or across a rotated session.
export const LOCAL_REPLY_MARKERS = Object.freeze([
  '根据本地知识库检索到的原文',
  '根据本地知识库检索到的个人资料原文',
  '（仅在本机处理，未发送到线上模型）',
  IMAGE_LOCAL_MARKER,
]);
export const MAX_HITS = 8;
export const MAX_HIT_CHARS = 800;
export const MIN_RELIABLE_EVIDENCE_CHARS = 8;
export const MAX_REPLY_CHARS = 1100;

export const FINAL_OUTPUT_HINT =
  '本机发送要求：最终输出 RESPOND: 正文 或 SILENT。文字放在 RESPOND: 后，' +
  '例如 RESPOND: 好呀；不单独输出正文或内部推理。人格示例只决定正文。';

// Exact trusted host instruction emitted by WeChatAgent only when native voice
// output is currently available for this turn.  It must never be invented.
export const SOCIAL_VOICE_NOTICE =
  '语音回复：本轮可以发微信语音。要发语音时，整次最终回复改用 RESPOND_VOICE: 正文，作为一条语音发送；正文只写要读出的话，不超过 400 字，不带表情、链接、代码或 Markdown。对方明确要求语音（如“用语音回答”“念给我听”）时用 RESPOND_VOICE:；明确要求文字（如“打字发我”），或内容是代码、链接、命令、账号、需要复制查阅的信息时用 RESPOND:。其余情况按内容判断，简短口语化的回答可以用语音。';

const TRUNCATION_NOTICE =
  '（本地检索结果较长，以上为相关节选；未展示的内容没有发送到线上模型。）';

const CONTROL_RE = /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/g;
const SPACE_RE = /\s+/g;
const SECTION_SPLIT_RE = /\s*(?:>|›|·)\s*/;
const TOC_TITLES = new Set(['目录', 'contents', 'tableofcontents', 'table of contents', 'toc']);
const TOC_LEADER_RE = /(?:[.．·…]\s*){3,}/;
const PAGE_TAIL_RE = /(?:第\s*)?\d{1,4}\s*(?:页)?\s*$/;
const SENTENCE_PUNCT_RE = /[。！？；!?;]|(?<!\d)\.(?!\d)/;
const COLON_RE = /[：:]/;
const MARKDOWN_HEADING_RE = /^#{1,6}\s*(.+?)\s*#*$/;
const NUMBERED_HEADING_RE =
  /^(?:\d+(?:\.\d+)+[.、)）]?\s*|\d+[.、)）]\s*|[一二三四五六七八九十百]+[、.．)）]\s*|第[一二三四五六七八九十百\d]+[章节篇部]\s*)/;
const TOC_ENTRY_RE =
  /^(?:\d+(?:\.\d+)+[.、)）]?\s*|\d+[.、)）]\s*|[一二三四五六七八九十百]+[、.．)）]\s*|第[一二三四五六七八九十百\d]+[章节篇部]|附录|参考文献|目录|contents|toc\b)/i;
const MEDIA_RE = /MEDIA\s*:/gi;
const IMAGE_MD_RE = /!\[([^\]]*)\]\(([^)]*)\)/g;
const AUDIO_DIRECTIVE_RE = /\[\[\s*audio_as_voice\s*\]\]/gi;

const LOCAL_KB_PATTERNS = [
  /知识库|本地资料|资料库|企业资料/,
  /(查|检索|搜索|找)(一下|下)?\s*(资料|文档|材料|知识)/,
  /根据(资料|文档|材料|知识库|原文)/,
  /(文档|资料|材料|pdf|简历|报告|手册)(里|中|内)/i,
  /(这份|那份|刚才(上传|发)的|刚(上传|发)的)\s*(文档|资料|材料|pdf|简历|报告|手册)/i,
  /(pdf)\s*(里|中|内容|写了什么)/i,
];

const GREETING_RE =
  /^(?:你好|您好|嗨|哈喽|哈啰|hi|hello|hey|在吗|在不在|早上好|早安|中午好|下午好|晚上好|晚安|谢谢|多谢|感谢|再见|拜拜|嗯+|哦+|好的|好滴|ok|okay|收到|辛苦了|好久不见)(?:呀|啊|呢|哈|啦|哦|~|～|\s|[!！。,.，?？])*$/i;
const CASUAL_RE =
  /(?:天气|气温|下雨|刮风|几点了|现在几点|吃了吗|吃过了吗|在干嘛|干嘛呢|讲个笑话|说个笑话|唱首歌|陪我聊|聊聊天|心情|星座|运势|今天星期几|周末去哪)/;
const CREATIVE_RE =
  /(?:帮我|给我|请|替我|帮忙)?\s*(?:写|创作|生成|画|做|编|拟|设计)\s*(?:一|一个|一首|一篇|一段|一份|一张|幅|个|篇|首|段|份)?\s*(?:诗|故事|小说|文案|作文|邮件|周报|日报|报告|方案|代码|程序|脚本|歌词|对联|祝福|段子|笑话|简历|PPT|ppt)|(?:翻译|润色|改写|扩写|缩写|续写|配音|作图|画图)/;
const STATUS_RE =
  /(?:上传|处理|解析|索引|入库|文档|文件|附件|任务).{0,6}(?:进度|状态|到哪|好了|完成|成功|失败)|(?:进度|状态).{0,4}(?:怎么样|如何|到哪|好了|完成|成功|失败)|(?:好了吗|好了没|完成了吗|成功了吗|还要多久|多久能好|什么时候好|能问了吗|能看了吗)|(?:还在|正在)\s*(?:处理|解析|上传|索引|排队)/;
const MEMORY_RE =
  /(?:记住|忘记|别再叫|以后叫我|叫我|我的名字|我叫什么|查看我的偏好|我的偏好|偏好设置|用(?:英文|中文|日文|韩文|法文|德文|西班牙文|English|Chinese|Japanese)回复)/;
const OPERATION_RE =
  /(?:这个|那个|这份|那份)?\s*(?:文档|文件|附件|资料|材料|pdf).{0,8}(?:怎么|如何|怎样|在哪|哪里|能不能|可以)\s*(?:删除|删掉|重命名|改名|下载|导出|分享|上传|导入|查看|打开|移动|分类|建库|解压|转换|用)|(?:怎么|如何|怎样|在哪|哪里).{0,8}(?:删除|删掉|下载|导出|上传|导入|查看|打开)\s*(?:文档|文件|附件)/;
const META_RE =
  /^(?:你是谁|你叫什么|你是什么|你是做什么的|你来自哪里|怎么使用|如何使用|使用说明|帮助|help)(?:[?？。!！\s]|$)/;
const QUESTION_RE =
  /(?:[?？]\s*$|吗|呢|什么|啥|哪些|哪几|哪个|哪一位|谁|哪里|哪儿|何时|什么时候|多少|多大|几年|几岁|多久|为什么|为何|怎么|如何|是否|有没有|能否|能不能|可不可以|请问)/;
const TOPIC_RE =
  /(?:流程|规定|制度|政策|标准|要求|条件|方法|步骤|区别|定义|含义|参数|配置|接口|版本|规则|条例|办法)/;

const FACT_TOPIC_HEADS =
  '工作经历|项目经历|实习经历|校园经历|教育背景|教育经历|研究经历|' +
  '项目经验|工作经验|实习经验|工作业绩|工作职责|项目职责|项目成果|' +
  '获奖情况|荣誉奖项|专业技能|专业技术|个人技能|核心技能|自我评价|个人评价|' +
  '求职意向|联系方式|基本信息|个人简介|语言能力|工作能力|学习能力|' +
  '兴趣爱好|技术栈|社团经历|薪资待遇|福利待遇|五险一金|' +
  '流程|规定|制度|政策|标准|要求|条件|方法|步骤|区别|定义|含义|参数|' +
  '配置|接口|版本|规则|条例|办法|职责|业绩|成果|经历|经验|技能|学历|' +
  '专业|证书|资格|荣誉|奖项|项目|培训|课程|兴趣|爱好|论文|专利|' +
  '年龄|籍贯|民族|性别|年假|病假|假期|薪资|待遇|福利|考勤|报销|合同|' +
  '试用期|转正|入职|离职|社保|公积金|绩效|考核|晋升|岗位';
const FACT_TOPIC_RE = new RegExp(
  '^(?:(?:我的|个人|关于|有关)\\s*)?' +
    '(?:(?:简单|简要|概括|具体)?(?:说说|讲讲|介绍一下|介绍下|介绍|' +
    '说一下|说下|讲一下|讲下|聊聊|聊一下|聊下|谈谈|看看|看一下|' +
    '查一下|查下|列一下|列下))?\\s*' +
    '(?:' + FACT_TOPIC_HEADS + ')' +
    '(?:呢|吗|啊|呀|吧|哈|啦|有哪些|有什么|是什么|怎么样|如何|' +
    '介绍一下|说说|讲讲)?\\s*[?？!！。]*$',
);

const PERSONAL_TOPIC_HEADS =
  '项目经历|工作经历|实习经历|校园经历|教育背景|教育经历|学习经历|研究经历|' +
  '项目经验|工作经验|实习经验|工作业绩|工作职责|项目职责|项目成果|' +
  '获奖情况|荣誉奖项|专业技能|个人技能|核心技能|自我评价|个人评价|' +
  '自我介绍|求职意向|联系方式|基本信息|个人信息|个人资料|个人简历|' +
  '职业规划|语言能力|工作能力|学习能力|毕业院校|技术栈|目标岗位|岗位职责|' +
  '项目|经历|经验|背景|技能|学历|专业|证书|资格|职位|岗位|公司|学校|' +
  '大学|年龄|籍贯|民族|性别|住址|电话|邮箱|薪资|待遇|简历|CV|cv|' +
  '技术|语言|行业|领域|产品|业务|成果|职责|团队|管理|优势|劣势|' +
  '优点|缺点|特长|奖项|荣誉|信息|资料|能力|课程|培训|方向|水平';
// "总结/概括/梳理..." are read-only summary requests.  They must stay in the
// personal fast path (and therefore local-only on a miss) when they target an
// explicitly possessive personal topic such as "我的项目经验".
const PERSONAL_SUMMARY_PREFIX =
  '(?:(?:(?:总结|概括|梳理|归纳|整理|提炼|复盘|回顾)(?:一下|下)?)\\s*){0,2}';
const PERSONAL_SUMMARY_SUFFIX = '(?:总结|概括|梳理|归纳|整理|提炼|复盘|回顾)(?:一下|下)?';
const PERSONAL_SUMMARY_REQUEST_RE = new RegExp(
  '^(?:(?:请问|请|麻烦|帮我|给我|替我|能不能|可以)\\s*)?' +
    '(?:(?:简单|简要|概括|具体)\\s*)?' +
    '(?:总结|概括|梳理|归纳|整理|提炼|复盘|回顾)(?:一下|下)?',
);
const PERSONAL_ASK_PREFIX =
  '(?:(?:请问|请|麻烦|帮我|给我|替我|能不能|可以|你知道|你还记得|关于|有关)\\s*)?' +
  '(?:(?:简单|简要|概括|具体)\\s*)?' +
  PERSONAL_SUMMARY_PREFIX +
  '(?:(?:说说|讲讲|介绍一下|介绍下|介绍|说一下|说下|讲一下|讲下|' +
  '聊聊|聊一下|聊下|谈谈|看看|看一下|查看|显示|列出|告诉我|' +
  '查一下|查下|列一下|列下)\\s*)?';
const PERSONAL_POSSESSIVE_RE = new RegExp(
  '^' + PERSONAL_ASK_PREFIX +
    '(?:我的|我个人的|我个人|关于我的|有关我的)\\s*' +
    '(?:' + PERSONAL_TOPIC_HEADS + ')' +
    '(?:呢|吗|啊|呀|吧|哈|啦|有哪些|有什么|是什么|怎么样|如何|' +
    '介绍一下|说说|讲讲|' + PERSONAL_SUMMARY_SUFFIX + ')?\\s*[?？!！。]*$',
);
const PERSONAL_EXPERIENCE_RE = new RegExp(
  '^' + PERSONAL_ASK_PREFIX +
    '我(?:曾经|以前|之前|现在|目前|最近|都|也|还|已经)?\\s*' +
    '(?:' +
    '(?:做|参与|负责|主导|开发|写|完成|获得|拿|担任|工作|实习|就读|毕业|' +
    '具备|拥有|取得|修读|主修|学习|学|修|读|来自|擅长|会|掌握|熟悉|了解|有)' +
    '(?:过|了)?' +
    '|(?:在|于).{0,20}(?:工作|上班|实习|就读|读书|毕业)' +
    '|毕业' +
    ')' +
    '.{0,40}$',
);
const PERSONAL_SKILL_RE = new RegExp(
  '^' + PERSONAL_ASK_PREFIX +
    '我(?:比较|最|很)?(?:擅长|会|掌握|熟悉|了解)\\s*' +
    '(?:哪些|什么|哪方面|啥|点什么)\\s*[?？!！。]*$',
);
const PERSONAL_IDENTITY_RE = /^(?:我是谁|你知道我是谁吗|你知道我是谁吧|你记得我是谁吗)\s*[?？!！。]*$/;
const PERSONAL_OBJECT_RE =
  /(?:项目|经历|经验|工作|实习|教育|学历|专业|技能|技术|证书|资格|公司|学校|大学|职位|岗位|行业|领域|产品|业务|成果|职责|团队|管理|年龄|籍贯|民族|性别|电话|邮箱|简历|背景|优势|劣势|优点|缺点|特长|奖项|荣誉|语言|信息|资料|框架|工具|平台|系统|能力|课程|培训|方向|水平)/;
const PERSONAL_EXPERIENCE_QUESTION_RE = /(?:哪|吗|呢|什么|啥|哪些|几|多少|多久|谁|如何|怎么|是否|有没有)/;
const PERSONAL_DOC_SCOPE_RE =
  /(?:简历|文档|文件|资料|附件|pdf|报告|手册|材料|表格|论文).{0,3}(?:里|中|内|上)/i;
const PERSONAL_WRITE_RE =
  /(?:帮我|给我|请|替我|帮忙)?\s*(?:写|创作|生成|润色|改写|扩写|缩写|编|拟|设计)\s*.{0,8}(?:项目经历|工作经历|自我介绍|个人简介|简历|求职信)/;
const PERSONAL_COMMAND_RE =
  /^(?:记住|记一下|记下|记得|忘记|忘掉|删除|删掉|清除|更新|修改|更改|叫我|称呼我|喊我|查看我的偏好)/i;

/** True for an explicit request to consult the local knowledge base. */
export function localKbIntent(text) {
  const value = String(text || '').trim();
  if (!value || value.startsWith('/')) return false;
  return LOCAL_KB_PATTERNS.some(pattern => pattern.test(value));
}

/**
 * True for a first-person question about the user's own facts/history.
 * These must never fall through to an online model on a local miss.
 */
export function personalQuestionIntent(text) {
  const value = String(text || '').trim();
  if (!value || value.startsWith('/')) return false;
  if (localKbIntent(value) || MEMORY_RE.test(value)) return false;
  if (PERSONAL_COMMAND_RE.test(value) || PERSONAL_WRITE_RE.test(value)) return false;
  if (PERSONAL_DOC_SCOPE_RE.test(value)) return false;
  if (GREETING_RE.test(value) || CASUAL_RE.test(value) || CREATIVE_RE.test(value)
      || STATUS_RE.test(value) || OPERATION_RE.test(value) || META_RE.test(value)) {
    return false;
  }
  if (PERSONAL_POSSESSIVE_RE.test(value)) return true;
  if (PERSONAL_SKILL_RE.test(value) || PERSONAL_IDENTITY_RE.test(value)) return true;
  const experience = PERSONAL_EXPERIENCE_RE.test(value)
    && PERSONAL_OBJECT_RE.test(value);
  // A read-only summary request ("总结我参与过的项目") is itself the question;
  // it must not depend on an interrogative word to stay local-only.
  if (experience && (PERSONAL_EXPERIENCE_QUESTION_RE.test(value)
      || PERSONAL_SUMMARY_REQUEST_RE.test(value))) {
    return true;
  }
  return false;
}

const DOCUMENT_ROUTING_RE =
  /(?:刚刚|刚才|刚|之前|前面)\s*(?:上传|发|传)|(?:上传|解析|入库|索引)\s*(?:成功|完成|好了|进度|状态)|(?:文件|文档|附件|pdf|简历|报告|手册)\s*(?:名|名字|叫什么|是哪个|哪份)|(?:这份|那份|这个|那个)\s*(?:文件|文档|附件)/i;

/** True for the unsupported recent-upload/document-routing family. */
export function documentRoutingIntent(text) {
  return DOCUMENT_ROUTING_RE.test(String(text || '').trim());
}

/** True for a factual question that may deserve one bounded local probe. */
export function autoProbeIntent(text) {
  const value = String(text || '').trim();
  if (!value || value.startsWith('/')) return false;
  if (FACT_TOPIC_RE.test(value)) return true;
  if (value.length < 4 || value.length > 200) return false;
  if (localKbIntent(value) || personalQuestionIntent(value)) return false;
  if (GREETING_RE.test(value) || CASUAL_RE.test(value)) return false;
  if (CREATIVE_RE.test(value) || STATUS_RE.test(value)) return false;
  if (MEMORY_RE.test(value) || OPERATION_RE.test(value)) return false;
  if (META_RE.test(value)) return false;
  return QUESTION_RE.test(value) || TOPIC_RE.test(value);
}

/**
 * Classify one user turn.  Explicit and personal modes are authoritative; auto
 * mode is only attempted when the caller has enabled bounded automatic lookup.
 * @returns {{mode: 'explicit'|'personal'|'auto', reason: string}|null}
 */
export function classifyIntent(text) {
  if (localKbIntent(text)) return {mode: 'explicit', reason: 'local_kb'};
  if (personalQuestionIntent(text)) return {mode: 'personal', reason: 'personal'};
  if (autoProbeIntent(text)) return {mode: 'auto', reason: 'auto'};
  return null;
}

function compact(value) {
  return String(value || '').replace(SPACE_RE, '').toLowerCase();
}

function sectionParts(section) {
  return String(section || '')
    .split(SECTION_SPLIT_RE)
    .map(part => part.replace(/^[\s\-_]+|[\s\-_]+$/g, ''))
    .filter(Boolean);
}

function sectionIsToc(section) {
  return sectionParts(section).some(part => TOC_TITLES.has(compact(part)));
}

function bodyText(content, section) {
  let text = String(content || '').replace(/\r\n/g, '\n').replace(/\r/g, '\n');
  const rawSection = String(section || '').trim();
  if (rawSection) {
    for (const prefix of [rawSection, rawSection.replaceAll(' > ', ' · '), rawSection.replaceAll(' · ', ' > ')]) {
      if (text.startsWith(prefix)) {
        text = text.slice(prefix.length);
        break;
      }
    }
  }
  return text.trim();
}

function nonemptyLines(text) {
  return text.split('\n').map(line => line.trim()).filter(Boolean);
}

function looksLikeToc(body) {
  const lines = nonemptyLines(body);
  if (!lines.length) return false;
  if (lines.length === 1 && TOC_TITLES.has(compact(lines[0]))) return true;
  let tocRows = 0;
  for (const line of lines) {
    if (SENTENCE_PUNCT_RE.test(line)) continue;
    if (compact(line).length > 100) continue;
    const hasLeader = TOC_LEADER_RE.test(line);
    const hasPage = PAGE_TAIL_RE.test(line);
    if (hasLeader || (hasPage && TOC_ENTRY_RE.test(line))) tocRows += 1;
  }
  if (tocRows >= 2 && tocRows * 2 >= lines.length) return true;
  return lines.length === 1 && TOC_LEADER_RE.test(lines[0]) && PAGE_TAIL_RE.test(lines[0]);
}

function looksLikeBareHeading(body, section) {
  const lines = nonemptyLines(body);
  if (!lines.length || lines.length > 2) return false;
  const joined = compact(lines.join(' '));
  if (!joined) return false;
  if (sectionParts(section).some(part => compact(part) === joined)) return true;
  const text = lines.join(' ').trim();
  const markdown = MARKDOWN_HEADING_RE.exec(text);
  if (markdown) return compact(markdown[1]).length <= 80 && !SENTENCE_PUNCT_RE.test(text);
  return compact(text).length <= 60
    && !SENTENCE_PUNCT_RE.test(text)
    && !COLON_RE.test(text)
    && NUMBERED_HEADING_RE.test(text);
}

/** True when a retrieval row carries usable body text rather than a TOC/heading. */
export function isAnswerEvidence(content, section = '') {
  const body = bodyText(content, section);
  if (!body) return false;
  if (sectionIsToc(section)) return false;
  if (looksLikeToc(body)) return false;
  if (looksLikeBareHeading(body, section)) return false;
  const joined = compact(body);
  return joined.length >= 2 && /[\p{L}\p{N}]/u.test(joined);
}

/**
 * Keep only body evidence, and only rows that explicitly claim the configured
 * knowledge base.  Missing ownership fields are tolerated for older servers;
 * a different kb_id is never used.
 */
export function filterEvidence(rows, {kbId} = {}) {
  if (!Array.isArray(rows)) return [];
  const kept = [];
  for (const row of rows) {
    if (!row || typeof row !== 'object') continue;
    if (!isAnswerEvidence(row.content, row.section || '')) continue;
    const rawKb = row.kb_id;
    if (rawKb !== undefined && rawKb !== null && rawKb !== ''
        && String(rawKb) !== String(kbId)) {
      continue;
    }
    kept.push(row);
  }
  return kept;
}

/** True when at least one selected passage is long enough to ground a reply. */
export function hasReliableEvidence(rows, {minChars = MIN_RELIABLE_EVIDENCE_CHARS} = {}) {
  return filterEvidence(rows).some(row =>
    compact(bodyText(row.content, row.section || '')).length >= Math.max(1, minChars));
}

function cleanName(value, limit = 120) {
  const text = String(value || '').replace(CONTROL_RE, ' ').replace(SPACE_RE, ' ').trim();
  return text.slice(0, Math.max(1, limit));
}

function cleanContent(value) {
  return String(value || '')
    .replace(/\r\n/g, '\n')
    .replace(/\r/g, '\n')
    .replace(CONTROL_RE, ' ')
    .replace(/[ \t]{2,}/g, ' ')
    .trim();
}

function neutralize(text) {
  return String(text || '')
    .replace(MEDIA_RE, 'MEDIA：')
    .replace(IMAGE_MD_RE, '［图片：$1 $2］')
    .replaceAll('![', '！[')
    .replace(/<img\b/gi, '&lt;img')
    .replace(AUDIO_DIRECTIVE_RE, '［audio_as_voice］')
    // A source document must never become a bridge protocol directive.  Break
    // the exact bracket/prefix forms the final-output parser reserves, without
    // dropping the useful source text.
    .replace(/([\[［【]\s*)(STICKER|QUOTE)\s*[:：]/gi, '$1$2（')
    .replace(/([\[［【]\s*)S(\d+)\s*(?=[\]］】]|$)/gi, '（S$2）')
    .replace(/(^|\n)([ \t]*)(RESPOND(?:_VOICE)?)\s*[:：]/gi, '$1$2$3（')
    .replace(/<\/?(?:think|thinking|analysis|reasoning)(?:\s[^>]*)?>/gi, '［标签］')
    .replace(/<\|(?:im_start|im_end|analysis|channel|end)\|>/gi, '［控制标记］')
    // The bridge rejects a final reply whose line starts with a reasoning
    // heading.  A source document may legitimately contain one; make it plain
    // text instead of triggering a model "format repair" that would leak it.
    .replace(
      /(^|\n)([ \t]*)(#{1,6}\s*)?(思考(?:过程|内容|链)?|内部(?:分析|推理|思考)|推理过程|分析过程|analysis|reasoning|thinking)([ \t]*)(?:[:：]|(?=\n|$))/gi,
      '$1$2$3$4$5（',
    );
}

/**
 * Clip source text only at a complete paragraph, list line, sentence or clause
 * boundary.  A forced character cut is explicitly marked with an ellipsis; it
 * is never silently presented as a complete source section.
 */
function clipEvidence(text, limit) {
  const value = String(text || '').trim();
  const budget = Math.max(1, Math.floor(Number(limit) || 1));
  if (value.length <= budget) return {text: value, truncated: false};
  if (budget <= 1) return {text: '…', truncated: true};

  const head = value.slice(0, budget - 1);
  let cut = -1;
  let include = 0;
  const consider = (index, includeChar = 0) => {
    if (index > 0 && index > cut) {
      cut = index;
      include = includeChar;
    }
  };
  // Prefer whole paragraphs/list lines, then sentences, then clauses.  The
  // lower threshold is still a real boundary; if none exists, the ellipsis makes
  // the truncation explicit instead of pretending the fragment is complete.
  const threshold = Math.floor(head.length * 0.35);
  const paragraph = head.lastIndexOf('\n\n');
  if (paragraph >= threshold) consider(paragraph, 0);
  const line = head.lastIndexOf('\n');
  if (line >= threshold) consider(line, 0);
  for (const punctuation of ['。', '！', '？', '；', ';']) {
    const index = head.lastIndexOf(punctuation);
    if (index >= threshold) consider(index, 1);
  }
  const comma = Math.max(head.lastIndexOf('，'), head.lastIndexOf(','));
  if (comma >= threshold) consider(comma, 0);

  let clipped = cut >= 0 ? head.slice(0, cut + include) : head;
  clipped = clipped.trimEnd();
  if (!clipped) clipped = head.trim();
  if (clipped.length >= value.length) return {text: value, truncated: false};
  const suffix = /(?:…|\.\.\.)$/.test(clipped) ? '' : '…';
  return {text: `${clipped}${suffix}`, truncated: true};
}

function groupEvidence(rows) {
  const groups = [];
  const byLabel = new Map();
  const seen = new Set();
  const filtered = filterEvidence(rows);
  let consumed = 0;
  for (const row of filtered) {
    if (consumed >= MAX_HITS) break;
    const content = neutralize(cleanContent(row.content)).trim();
    if (!content || seen.has(content)) continue;
    seen.add(content);
    const label = hitLabel(row);
    const key = label || `\u0000${groups.length}`;
    let group = byLabel.get(key);
    if (!group) {
      group = {label, parts: [], truncated: false};
      byLabel.set(key, group);
      groups.push(group);
    }
    const clipped = clipEvidence(content, MAX_HIT_CHARS);
    group.parts.push(clipped.text);
    group.truncated ||= clipped.truncated;
    consumed += 1;
  }
  return {filteredCount: filtered.length, consumed, groups};
}

function sectionLeaf(section) {
  const parts = sectionParts(section);
  return parts.length ? parts[parts.length - 1] : '';
}

function pageLabel(value) {
  if (typeof value === 'number' && Number.isSafeInteger(value) && value > 0) {
    return `第${value}页`;
  }
  const text = String(value ?? '').trim();
  if (!text) return '';
  if (/^\d{1,6}$/.test(text)) return `第${Number(text)}页`;
  const match = /^第\s*(\d+)\s*页$/.exec(text);
  if (match) return `第${match[1]}页`;
  const embedded = /第\s*(\d+)\s*页/.exec(text);
  return embedded ? `第${embedded[1]}页` : '';
}

function hitLabel(row) {
  const name = cleanName(row.file_name, 120);
  const page = pageLabel(row.page) || pageLabel(row.section);
  const section = sectionLeaf(row.group || row.section);
  const position = [page, section && section !== name ? section : ''].filter(Boolean).join(' ');
  if (name && position) return `《${name}》${position}`;
  if (name) return `《${name}》`;
  return position;
}

/**
 * Render local retrieval rows for a direct WeChat reply.  Only source text and
 * a human-readable file/page label are emitted; ids, scores and prompt rules
 * never reach the user or the online model.
 * @returns {{text: string, evidenceCount: number, sources: string[]}|null}
 */
export function renderLocalReply(rows, {
  mode = 'explicit',
  maxChars = MAX_REPLY_CHARS,
  header = '',
} = {}) {
  const {filteredCount, consumed, groups} = groupEvidence(rows);
  if (!groups.length) return null;

  const lead = header || (mode === 'personal'
    ? '根据本地知识库检索到的个人资料原文（仅在本机处理，未发送到线上模型）：'
    : '根据本地知识库检索到的原文（仅在本机处理，未发送到线上模型）：');
  const prefix = `${lead}\n\n`;
  const blocks = [];
  let truncated = groups.some(group => group.truncated);
  let replyLimited = false;
  let remaining = Math.max(1, maxChars - prefix.length);

  for (const group of groups) {
    const label = group.label ? `〔${group.label}〕\n` : '';
    const separator = blocks.length ? '\n\n' : '';
    const available = remaining - label.length - separator.length;
    if (available < 24) {
      replyLimited = true;
      break;
    }
    const content = clipEvidence(group.parts.join('\n'), available);
    if (!content.text) {
      replyLimited = true;
      break;
    }
    if (content.truncated) truncated = true;
    const block = label + content.text;
    if (block.length > available) {
      replyLimited = true;
      break;
    }
    blocks.push(block);
    remaining -= block.length + separator.length;
    if (content.truncated) break;
  }

  const omitted = filteredCount > consumed || blocks.length < groups.length;
  let text = prefix + blocks.join('\n\n');
  if (truncated || omitted || replyLimited) {
    const note = `\n\n${TRUNCATION_NOTICE}`;
    if (text.length + note.length > maxChars) {
      while (blocks.length
          && prefix.length + blocks.join('\n\n').length + note.length > maxChars) {
        blocks.pop();
        replyLimited = true;
      }
      text = prefix + blocks.join('\n\n');
    }
    if (prefix.length + note.length <= maxChars) {
      text += note;
    } else {
      text = `${prefix.slice(0, Math.max(1, maxChars - note.length))}${note}`;
    }
  }
  text = text.trim();
  if (!text) return null;
  return {
    text: text.slice(0, Math.max(1, maxChars)).trim(),
    evidenceCount: blocks.length,
    sources: groups.filter((_, index) => blocks.length > index)
      .map(group => group.label).filter(Boolean),
  };
}

/** Fixed, truthful replies for local-only terminal states. */
export function fixedReply(kind, mode = 'explicit') {
  const personal = mode === 'personal';
  switch (kind) {
    case 'not_configured':
      return personal
        ? '本机知识库集成尚未配置。为了不凭空编造你的个人资料，本次问题没有发送到线上模型。'
        : '本机知识库集成尚未配置，本次问题没有发送到线上模型。';
    case 'unavailable':
      return personal
        ? '本地知识库暂时不可用。为了不凭空编造你的个人资料，本次问题没有发送到线上模型；请稍后再问。'
        : '本地知识库暂时不可用，本次问题没有发送到线上模型。请稍后再问。';
    case 'no_match':
    default:
      return personal
        ? '本地知识库里没有检索到与你这个问题相关的个人资料。为了不凭空编造你的个人经历，本次问题没有发送到线上模型；请先把相关简历或材料发到这个聊天，或补充更具体的范围后再问。'
        : '本地知识库里没有检索到与这个问题相关的内容。本次问题没有发送到线上模型。';
  }
}

/** True when a string still carries one of this plugin's local-reply phrases. */
export function containsLocalReplyMarker(text) {
  const value = String(text || '');
  return LOCAL_REPLY_MARKERS.some(marker => value.includes(marker));
}

/** Add the bridge's final-output envelope exactly once. */
export function toRespond(text) {
  const value = String(text || '').replace(CONTROL_RE, ' ').trim();
  if (!value) return '';
  const prefix = /^(?:RESPOND|回复)\s*[:：]\s*/i.exec(value);
  if (prefix) return prefix[0] + neutralize(value.slice(prefix[0].length));
  return `RESPOND: ${neutralize(value)}`;
}

/** Add the bridge's native-voice envelope exactly once. */
export function toRespondVoice(text) {
  const value = String(text || '').replace(CONTROL_RE, ' ').trim();
  if (!value) return '';
  const prefix = /^(?:RESPOND_VOICE|语音回复)\s*[:：]\s*/i.exec(value);
  if (prefix) return prefix[0] + neutralize(value.slice(prefix[0].length));
  return `RESPOND_VOICE: ${neutralize(value)}`;
}

/** Decode only the entities the bridge uses around chat text. */
function decodeChatEntities(text) {
  return String(text || '')
    .replaceAll('&lt;', '<')
    .replaceAll('&gt;', '>')
    .replaceAll('&quot;', '"')
    .replaceAll('&#39;', "'")
    .replaceAll('&amp;', '&');
}

const SPEAKER_PREFIX_RE = /^(?:\[[^\]\n]{1,40}\]\s*)?[^\n:：]{1,60}[:：]\s*/;
const BRIDGE_NOTE_RE =
  /^(?:\[[^\]\n]{0,80}(?:语音|转写|识别|audio|transcript)[^\]\n]{0,80}\]|【[^】\n]{0,80}(?:语音|转写|识别)[^】\n]{0,80}】)\s*/i;

/**
 * The bridge wraps a social turn in a prompt with headings, a
 * ``<untrusted_chat>`` block, window/history text and a final-output hint.
 * Local intent must see only the current chat line, not that wrapper.
 */
function extractBridgeUtterance(text) {
  const block = /<untrusted_chat>([\s\S]*?)<\/untrusted_chat>/i.exec(String(text || ''));
  if (!block) return '';
  const lines = block[1]
    .replace(/\r\n/g, '\n')
    .split('\n')
    .map(line => line.trim())
    .filter(Boolean);
  if (!lines.length) return '';
  let start = lines.length - 1;
  for (let index = lines.length - 1; index >= 0; index -= 1) {
    if (SPEAKER_PREFIX_RE.test(lines[index])) {
      start = index;
      break;
    }
  }
  let value = lines.slice(start).join('\n');
  value = value.replace(SPEAKER_PREFIX_RE, '');
  for (let index = 0; index < 3; index += 1) {
    value = value.replace(BRIDGE_NOTE_RE, '').trim();
  }
  return decodeChatEntities(value).trim();
}

/** Strip the host-authored suffix before intent matching and retrieval. */
export function stripHostHint(text) {
  let value = String(text || '');
  if (value.endsWith(FINAL_OUTPUT_HINT)) {
    value = value.slice(0, -FINAL_OUTPUT_HINT.length);
  }
  // Older installations used a shorter tail; strip only a known host prefix at
  // the very end, never an identical phrase inside the user's own sentence.
  const legacy = /\n本机发送要求：最终输出 RESPOND: 正文 或 SILENT[^\n]*$/;
  value = value.replace(legacy, '');
  return value.trim();
}

/**
 * Voice output is enabled only when the host appended its exact trusted voice
 * notice AFTER the untrusted chat block for this turn.  A user-supplied copy of
 * the notice inside the block cannot enable RESPOND_VOICE.
 */
export function hasTrustedVoiceOffer(message) {
  if (!message || message.role !== 'user'
      || message.source?.kind !== 'wechat-social-bridge') {
    return false;
  }
  const blocks = Array.isArray(message.content) ? message.content : [];
  if (blocks.some(block => block && ['image', 'image_url', 'file', 'audio'].includes(block.type))) {
    return false;
  }
  const text = blocks
    .filter(block => block?.type === 'text' && typeof block.text === 'string')
    .map(block => block.text)
    .join('\n');
  if (/\[User sent audio:/i.test(text)) return false;
  const boundary = text.lastIndexOf('</untrusted_chat>');
  if (boundary < 0) return false;
  const tail = text.slice(boundary + '</untrusted_chat>'.length);
  return tail.includes(SOCIAL_VOICE_NOTICE)
    || /(?:^|\n)语音回复：本轮可以发微信语音。/.test(tail);
}

/**
 * Extract the one direct user text block from a DSH message.  Images or audio
 * markers deliberately make the turn ineligible for this text-only phase.
 * @returns {{text: string, eligible: boolean, reason: string}}
 */
export function extractDirectUserText(message) {
  if (!message || message.role !== 'user') {
    return {text: '', eligible: false, reason: 'not_user'};
  }
  if (message.source?.kind !== 'wechat-social-bridge') {
    return {text: '', eligible: false, reason: 'untrusted_source'};
  }
  const source = message.source || {};
  if (source.socialBootstrap || source.socialDisplayOnly || source.socialMemorySeed
      || source.socialSearch || source.wechatKbScrub) {
    return {text: '', eligible: false, reason: 'not_direct'};
  }
  const blocks = Array.isArray(message.content) ? message.content : [];
  if (blocks.some(block => block && ['image', 'image_url', 'file', 'audio'].includes(block.type))) {
    return {text: '', eligible: false, reason: 'attachment'};
  }
  const text = blocks
    .filter(block => block && block.type === 'text' && typeof block.text === 'string')
    .map(block => block.text)
    .join('\n');
  if (/\[User sent audio:/i.test(text)) {
    return {text: '', eligible: false, reason: 'voice'};
  }
  const bridgeUtterance = extractBridgeUtterance(text);
  const cleaned = stripHostHint(bridgeUtterance || text).slice(0, MAX_QUERY_CHARS).trim();
  if (!cleaned) return {text: '', eligible: false, reason: 'empty'};
  if (cleaned.startsWith('/')) return {text: '', eligible: false, reason: 'command'};
  return {text: cleaned, eligible: true, reason: 'ok'};
}

/** Normalize a configured chat entry; bare numeric IDs mean a private WeChat chat. */
export function normalizeChatKey(entry) {
  const value = String(entry || '').trim();
  if (/^\d{1,32}$/.test(value)) return `wechat:private:${value}`;
  return value;
}

/**
 * Authorize a local KB turn.  The installed WeChatAgent whitelist is the outer
 * authorization; the plugin's own allowlist is the explicit opt-in.  Both must
 * name this exact private chat, and the session must be in social mode.
 */
export function authorizeChat({key, workMode, privateWhitelist, allowedPrivateChats} = {}) {
  const value = String(key || '').trim();
  if (!/^wechat:private:[^:]{1,128}$/.test(value)) {
    return {ok: false, reason: 'not_private'};
  }
  if (String(workMode || 'social') !== 'social') {
    return {ok: false, reason: 'not_social'};
  }
  const chatId = value.slice('wechat:private:'.length);
  const whitelist = new Set((privateWhitelist || []).map(entry => String(entry)));
  if (!whitelist.has(chatId) && !whitelist.has(value)) {
    return {ok: false, reason: 'not_app_whitelisted'};
  }
  const allow = new Set((allowedPrivateChats || []).map(normalizeChatKey).filter(Boolean));
  if (!allow.size || (!allow.has(value) && !allow.has(chatId))) {
    return {ok: false, reason: 'not_plugin_allowed'};
  }
  return {ok: true, reason: 'approved', chatId};
}
