/**
 * T07c Markdown 防御性清洗与链接协议白名单。
 *
 * 只做防御性约束，不引入 XSS 载荷或复现攻击：
 * - 原始 HTML 一律转义为纯文本，不执行标签/事件属性；
 * - 链接只放行 http: / https: / mailto: 和内部锚点（#cite-... 等），
 *   javascript:/data:/vbscript:/file: 等协议被剥掉 href，只保留文字；
 * - 外部链接补 rel="noopener noreferrer"，避免新窗口反向操作原页面。
 */
import { Marked } from 'marked'

/** 允许的链接协议白名单 */
const ALLOWED_LINK_PROTOCOLS = ['http:', 'https:', 'mailto:']

/** 转义 HTML 特殊字符 */
export function escapeHtml(text: string): string {
  return text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}

/**
 * 校验链接目标；返回可安全写入 href 的值，非法返回 null（调用方只渲染文字）。
 * 内部锚点（以 # 开头）始终放行，保证 T07a 的 #cite-片段ID 引用可用。
 */
export function sanitizeLinkHref(href: string | null | undefined): string | null {
  const raw = (href ?? '').trim()
  if (!raw) return null
  // 去掉控制字符，防止协议被换行/制表符混淆（如 "java\tscript:"）。
  const value = raw.replace(/[\u0000-\u001F\u007F]+/g, '')
  if (!value) return null

  if (value.startsWith('#')) return value

  let parsed: URL
  try {
    parsed = new URL(value, 'https://kb.invalid')
  } catch {
    return null
  }
  if (!ALLOWED_LINK_PROTOCOLS.includes(parsed.protocol.toLowerCase())) {
    return null
  }
  return value
}

/**
 * 把围栏代码块（```lang ... ``` 或 ~~~lang ... ~~~）转成 4 空格缩进代码块。
 *
 * 当前依赖的 marked 18 会把行首 ``` 围栏解析成行内 codespan 并把换行压成空格，
 * 导致代码块格式丢失；缩进代码块能被正确解析为 <pre><code>，因此这里先做一次
 * 等价转换，保留代码块里的换行与缩进。
 */
export function normalizeFencedCode(markdown: string): string {
  const lines = markdown.split('\n')
  const out: string[] = []
  let i = 0
  while (i < lines.length) {
    const match = lines[i].match(/^\s{0,3}(`{3,}|~{3,})(.*)$/)
    if (match) {
      const marker = match[1][0]
      const minLen = match[1].length
      i += 1
      const block: string[] = []
      while (i < lines.length) {
        if (new RegExp(`^\\s{0,3}${marker}{${minLen},}\\s*$`).test(lines[i])) {
          i += 1
          break
        }
        block.push(lines[i])
        i += 1
      }
      if (block.length && out.length && out[out.length - 1].trim() !== '') {
        out.push('')
      }
      for (const line of block) out.push(`    ${line}`)
      continue
    }
    out.push(lines[i])
    i += 1
  }
  return out.join('\n')
}

/**
 * 渲染助手回答的 Markdown 为 HTML（已做防御性清洗）。
 * 引用链接 [n](#cite-片段ID) 由后端改写，这里放行；其它链接受协议白名单约束。
 */
export function renderMarkdown(content: string): string {
  const marked = new Marked({
    breaks: true,
    renderer: {
      // 原始 HTML 当普通文本显示，防 XSS。
      html: ({ text }) => escapeHtml(text),
      link({ href, title, tokens }) {
        const safe = sanitizeLinkHref(href)
        const text = this.parser.parseInline(tokens)
        if (safe === null) return text
        const titleAttr = title ? ` title="${escapeHtml(title)}"` : ''
        const rel = safe.startsWith('#') ? '' : ' rel="noopener noreferrer"'
        return `<a href="${escapeHtml(safe)}"${titleAttr}${rel}>${text}</a>`
      },
    },
  })
  const html = marked.parse(normalizeFencedCode(content), { async: false }) as string
  // 表格单独放进横向滚动容器：窄屏下保持列宽可读，而不是把三列挤成细条。
  return html
    .replace(/<table>/g, '<div class="table-scroll"><table>')
    .replace(/<\/table>/g, '</table></div>')
}
