/**
 * 后端 HTTP / WebSocket 基地址规范化工具模块。
 *
 * 职责：
 * 1. 自动识别开发环境直连与生产环境 Nginx `/api` 相对路径代理；
 * 2. 正确将相对路径（如 `/api`）或完整 HTTP(S) URL 转换为合法 WebSocket URL（`ws://` / `wss://`）；
 * 3. 提供二进制查找辅助函数，加速播放进度对应的字幕/章节定位。
 */

/**
 * 获取默认的后端基地址：
 * - 生产构建（Docker/Nginx）默认走同源 `/api` 代理；
 * - 本地 Vite 开发模式默认走 `http://localhost:18000`。
 */
export function getDefaultBackendBaseUrl() {
  if (import.meta.env.VITE_BACKEND_BASE_URL) {
    return String(import.meta.env.VITE_BACKEND_BASE_URL).trim().replace(/\/+$/, '')
  }
  return import.meta.env.PROD ? '/api' : 'http://localhost:18000'
}

/**
 * 规范化后端 HTTP 基地址（去除尾部多余斜杠）。
 */
export function normalizeBackendBaseUrl(rawUrl) {
  const cleaned = String(rawUrl || '').trim().replace(/\/+$/, '')
  return cleaned || getDefaultBackendBaseUrl()
}

/**
 * 将后端 HTTP 基地址（支持相对路径如 `/api` 与绝对路径）转换为合法 WebSocket 基地址。
 */
export function toWebSocketBaseUrl(rawUrl) {
  const base = normalizeBackendBaseUrl(rawUrl)
  if (/^wss?:\/\//i.test(base)) {
    return base
  }
  if (/^https:\/\//i.test(base)) {
    return base.replace(/^https:/i, 'wss:')
  }
  if (/^http:\/\//i.test(base)) {
    return base.replace(/^http:/i, 'ws:')
  }
  // 相对路径（例如 /api）按当前浏览器协议与主机自动补全
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
  const normalizedPath = base.startsWith('/') ? base : `/${base}`
  return `${protocol}//${window.location.host}${normalizedPath}`
}

/**
 * 在按 timestamp 升序排列的数组中通过二分查找定位当前时间对应的最后一条记录。
 */
export function findLatestByTimestamp(list, currentTimeSec) {
  if (!Array.isArray(list) || list.length === 0) return null
  const target = Number(currentTimeSec)
  if (Number.isNaN(target)) return null

  let low = 0
  let high = list.length - 1
  let resultIndex = -1

  while (low <= high) {
    const mid = (low + high) >> 1
    const ts = Number(list[mid]?.timestamp ?? 0)
    if (ts <= target) {
      resultIndex = mid
      low = mid + 1
    } else {
      high = mid - 1
    }
  }
  return resultIndex >= 0 ? list[resultIndex] : null
}
