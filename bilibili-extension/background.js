/**
 * Bilibili 扩展 MV3 后台 Service Worker。
 *
 * 职责：
 * 1. 接收内容脚本发来的视频入队请求，绕开 HTTPS 页面直连 HTTP localhost 的 Mixed Content / PNA 拦截；
 * 2. 严格校验目标 URL 必须为合法的 B 站视频地址；
 * 3. 支持通过 chrome.storage.sync 自定义后端地址（backendBaseUrl）及可选鉴权令牌（apiAuthToken）。
 */

const DEFAULT_BACKEND_URL = 'http://localhost:18000'

/**
 * 校验待提交 URL 是否为合法的 Bilibili 视频页链接。
 */
function isValidBilibiliVideoUrl(rawUrl) {
  try {
    const parsed = new URL(String(rawUrl || '').trim())
    if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') return false
    const host = parsed.hostname.toLowerCase()
    const isBiliHost = host === 'bilibili.com' || host.endsWith('.bilibili.com') || host === 'b23.tv'
    if (!isBiliHost) return false
    return /\/video\/BV[0-9A-Za-z]+/i.test(parsed.pathname)
  } catch {
    return false
  }
}

/**
 * 读取扩展中保存的后端地址与可选 API Token。
 */
function loadExtensionConfig() {
  return new Promise((resolve) => {
    if (!chrome?.storage?.sync) {
      resolve({ backendBaseUrl: DEFAULT_BACKEND_URL, apiAuthToken: '' })
      return
    }
    chrome.storage.sync.get(
      { backendBaseUrl: DEFAULT_BACKEND_URL, apiAuthToken: '' },
      (items) => {
        const base = String(items?.backendBaseUrl || DEFAULT_BACKEND_URL).trim().replace(/\/+$/, '')
        const token = String(items?.apiAuthToken || '').trim()
        resolve({ backendBaseUrl: base || DEFAULT_BACKEND_URL, apiAuthToken: token })
      },
    )
  })
}

/**
 * 向 Summary Studio 后端发起异步任务入队请求。
 */
async function enqueueBilibiliVideo(url, sourceTitle) {
  if (!isValidBilibiliVideoUrl(url)) {
    throw new Error('无效的 Bilibili 视频链接')
  }

  const { backendBaseUrl, apiAuthToken } = await loadExtensionConfig()
  const headers = { 'Content-Type': 'application/json' }
  if (apiAuthToken) {
    headers.Authorization = `Bearer ${apiAuthToken}`
  }

  const res = await fetch(`${backendBaseUrl}/tasks/enqueue`, {
    method: 'POST',
    headers,
    body: JSON.stringify({
      url,
      type: 'video',
      config: {
        title_preference: 'ai',
        source_title: String(sourceTitle || '').trim(),
      },
    }),
  })

  if (!res.ok) {
    const text = await res.text().catch(() => '')
    throw new Error(text || `HTTP ${res.status}`)
  }
  return res.json()
}

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  if (!message || message.type !== 'ENQUEUE_BILIBILI_VIDEO') {
    return false
  }
  enqueueBilibiliVideo(message.url, message.sourceTitle)
    .then((data) => sendResponse({ ok: true, data }))
    .catch((err) => sendResponse({ ok: false, error: err?.message || String(err) }))
  // 返回 true 以保持异步响应通道打开
  return true
})
