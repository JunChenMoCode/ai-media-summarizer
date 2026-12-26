/**
 * Bilibili 页面内容脚本：在视频卡片封面注入「AI Analysis」快捷入队按钮。
 *
 * 优化要点：
 * 1. 通过 background Service Worker 转发后端请求，避免 HTTPS -> HTTP 本地接口拦截；
 * 2. 校验严格 B 站视频域名与 BV 号路径，过滤非视频链接；
 * 3. 在封面容器上做按钮去重，修复父子选择器重叠导致注入两个按钮的问题；
 * 4. 当 SPA 复用卡片 DOM 切换视频时自动同步最新链接与标题，避免提交旧视频；
 * 5. 对 MutationObserver 防抖并忽略自身按钮变更，消除滚动/弹幕期间的频繁重排卡顿。
 */

const CARD_SELECTORS = [
  '.bili-video-card',
  '.video-card',
  '.feed-card',
  '.rank-item',
]

const COVER_SELECTORS = [
  '.bili-video-card__image--wrap',
  '.pic-box',
  '.cover',
]

let scanDebounceTimer = null

/**
 * 清洗页面标题，去除 B 站站点后缀与多余空白。
 */
function normalizeSourceTitle(title) {
  const t = String(title || '').trim()
  if (!t) return ''
  return t
    .replace(/\s+/g, ' ')
    .replace(/\s*-\s*bilibili\s*$/i, '')
    .replace(/\s*-\s*哔哩哔哩\s*$/i, '')
    .trim()
}

/**
 * 规范并校验 B 站 BV 视频链接，去除无关追踪参数。
 */
function normalizeBilibiliVideoUrl(rawHref) {
  let href = String(rawHref || '').trim()
  if (!href) return ''
  if (href.startsWith('//')) {
    href = `https:${href}`
  }
  try {
    const parsed = new URL(href, window.location.origin)
    if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') return ''
    const host = parsed.hostname.toLowerCase()
    if (host !== 'bilibili.com' && !host.endsWith('.bilibili.com')) return ''
    const match = parsed.pathname.match(/\/video\/(BV[0-9A-Za-z]+)/i)
    if (!match) return ''
    return `https://www.bilibili.com/video/${match[1]}/`
  } catch {
    return ''
  }
}

/**
 * 从视频卡片 DOM 提取人类可读的视频标题。
 */
function extractCardTitle(card, link) {
  const candidates = [
    link?.getAttribute?.('title'),
    card?.querySelector?.('.bili-video-card__info--tit')?.innerText,
    card?.querySelector?.('.title')?.innerText,
    card?.querySelector?.('h3')?.innerText,
    card?.querySelector?.('a[title]')?.getAttribute?.('title'),
  ]
  for (const c of candidates) {
    const t = normalizeSourceTitle(c)
    if (t) return t
  }
  return ''
}

/**
 * 创建并绑定「AI Analysis」按钮，点击后从自身 dataset 读取最新视频链接并委托后台入队。
 */
function createAnalyzeButton(url, sourceTitle) {
  const btn = document.createElement('button')
  btn.type = 'button'
  btn.className = 'ai-analysis-btn'
  btn.innerText = 'AI Analysis'
  btn.dataset.videoUrl = url
  btn.dataset.sourceTitle = sourceTitle || ''

  btn.addEventListener('click', (e) => {
    e.preventDefault()
    e.stopPropagation()

    if (btn.classList.contains('loading') || btn.classList.contains('success')) return

    const targetUrl = btn.dataset.videoUrl || ''
    const targetTitle = btn.dataset.sourceTitle || ''
    if (!targetUrl) return

    btn.innerText = 'Queuing...'
    btn.classList.add('loading')

    chrome.runtime.sendMessage(
      {
        type: 'ENQUEUE_BILIBILI_VIDEO',
        url: targetUrl,
        sourceTitle: targetTitle,
      },
      (resp) => {
        const runtimeErr = chrome.runtime.lastError
        if (!runtimeErr && resp && resp.ok) {
          btn.innerText = 'Queued'
          btn.classList.remove('loading')
          btn.classList.add('success')
          return
        }

        console.error('Failed to enqueue Bilibili video:', runtimeErr?.message || resp?.error)
        btn.innerText = 'Error'
        btn.classList.remove('loading')
        setTimeout(() => {
          if (!btn.classList.contains('success')) {
            btn.innerText = 'AI Analysis'
          }
        }, 2000)
      },
    )
  })

  return btn
}

/**
 * 查找卡片内适合挂载按钮的封面容器。
 */
function findCoverContainer(card) {
  for (const selector of COVER_SELECTORS) {
    const found = card.querySelector(selector)
    if (found) return found
  }
  return card
}

/**
 * 扫描并更新当前页面所有 B 站视频卡片的注入按钮。
 */
function processCards() {
  const cards = document.querySelectorAll(CARD_SELECTORS.join(','))
  cards.forEach((card) => {
    const link = card.querySelector('a[href*="/video/BV"]')
    if (!link) return

    const normalizedUrl = normalizeBilibiliVideoUrl(link.getAttribute('href') || link.href)
    if (!normalizedUrl) return

    const cover = findCoverContainer(card)
    if (!cover) return

    const sourceTitle = extractCardTitle(card, link) || normalizeSourceTitle(document.title)

    // 同一封面容器仅允许存在一个按钮；若 SPA 复用了卡片 DOM 且视频 URL 变化，则刷新按钮状态
    const existingBtn = cover.querySelector(':scope > .ai-analysis-btn')
    if (existingBtn) {
      if (existingBtn.dataset.videoUrl !== normalizedUrl) {
        existingBtn.dataset.videoUrl = normalizedUrl
        existingBtn.dataset.sourceTitle = sourceTitle
        existingBtn.classList.remove('loading', 'success')
        existingBtn.innerText = 'AI Analysis'
      }
      return
    }

    if (getComputedStyle(cover).position === 'static') {
      cover.style.position = 'relative'
    }

    const btn = createAnalyzeButton(normalizedUrl, sourceTitle)
    cover.appendChild(btn)
  })
}

/**
 * 防抖调度卡片扫描，避免无限滚动与弹幕渲染引发连续全量查询。
 */
function scheduleProcessCards() {
  if (scanDebounceTimer) clearTimeout(scanDebounceTimer)
  scanDebounceTimer = setTimeout(() => {
    scanDebounceTimer = null
    processCards()
  }, 150)
}

/**
 * 判断 DOM 变更是否仅由本扩展注入按钮触发，避免自我递归触发扫描。
 */
function isRelevantMutation(mutations) {
  for (const m of mutations) {
    for (const node of m.addedNodes) {
      if (node.nodeType !== Node.ELEMENT_NODE) continue
      if (node.classList?.contains('ai-analysis-btn')) continue
      return true
    }
  }
  return false
}

processCards()

const observer = new MutationObserver((mutations) => {
  if (isRelevantMutation(mutations)) {
    scheduleProcessCards()
  }
})

if (document.body) {
  observer.observe(document.body, { childList: true, subtree: true })
}
