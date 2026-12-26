/**
 * 安全 Markdown 渲染与缓存工具模块。
 *
 * 职责：
 * 1. 使用 DOMPurify 对 marked 渲染输出进行严格 HTML 消毒，彻底阻断 XSS 注入；
 * 2. 放行视频时间戳协议 timestamp:HH:MM:SS，确保点击报告内时间戳可正常跳转；
 * 3. 提供有界 LRU 缓存避免聊天打字机 60fps 期间对所有历史消息重复解析 Markdown；
 * 4. 提供纯文本 HTML 转义，防止编辑器降级回退路径拼接未转义原文。
 */

import DOMPurify from 'dompurify'
import { marked } from 'marked'

const MAX_CACHE_SIZE = 300
const _markdownCache = new Map()

// 允许常规安全协议与视频时间跳转自定义协议
const SAFE_URI_REGEXP = /^(?:(?:https?|mailto|tel|blob|timestamp):|data:image\/(?:png|jpeg|jpg|gif|webp);base64,|\/|#|[^a-z]|[a-z+.-]+(?:[^a-z+.-:]|$))/i

/**
 * 对原始纯文本做基础 HTML 字符转义，防止降级渲染时被当作标签执行。
 */
export function escapeHtml(raw) {
  return String(raw ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}

/**
 * 校验外部 iframe / 预览链接协议是否安全（仅允许 http/https/blob 及站内相对路径）。
 */
export function isSafePreviewUrl(url) {
  const cleaned = String(url || '').trim()
  if (!cleaned) return false
  if (cleaned.startsWith('/') && !cleaned.startsWith('//')) return true
  return /^(https?:|blob:)/i.test(cleaned)
}

/**
 * 使用 DOMPurify 清理 HTML 字符串，禁止危险脚本、内联事件与非法协议。
 */
export function sanitizeHtml(dirtyHtml) {
  return DOMPurify.sanitize(String(dirtyHtml ?? ''), {
    ALLOWED_URI_REGEXP: SAFE_URI_REGEXP,
    FORBID_TAGS: ['script', 'style', 'iframe', 'object', 'embed', 'form'],
    FORBID_ATTR: ['onerror', 'onload', 'onclick', 'onmouseover', 'onfocus'],
  })
}

/**
 * 将 Markdown 文本安全渲染为消毒后的 HTML，并启用轻量缓存减少重复解析开销。
 */
export function renderSafeMarkdown(text, { useCache = true } = {}) {
  const source = String(text ?? '')
  if (!source) return ''

  if (useCache && _markdownCache.has(source)) {
    return _markdownCache.get(source)
  }

  let html = ''
  try {
    const parsed = marked.parse(source, { gfm: true, breaks: true })
    html = sanitizeHtml(typeof parsed === 'string' ? parsed : '')
  } catch (err) {
    console.error('Markdown rendering failed:', err)
    html = `<pre>${escapeHtml(source)}</pre>`
  }

  if (useCache) {
    if (_markdownCache.size >= MAX_CACHE_SIZE) {
      const oldestKey = _markdownCache.keys().next().value
      _markdownCache.delete(oldestKey)
    }
    _markdownCache.set(source, html)
  }

  return html
}

/**
 * 异步安全渲染 Markdown（供 AiEditor 初始化等异步场景使用）。
 */
export async function renderSafeMarkdownAsync(text) {
  const source = String(text ?? '')
  if (!source) return ''
  try {
    const parsed = marked.parse(source, { gfm: true, breaks: true })
    const rawHtml = parsed instanceof Promise ? await parsed : parsed
    return sanitizeHtml(rawHtml)
  } catch (err) {
    console.error('Async Markdown rendering failed:', err)
    return `<p style="color:red">Markdown render error: ${escapeHtml(err?.message || err)}</p><pre>${escapeHtml(source)}</pre>`
  }
}
