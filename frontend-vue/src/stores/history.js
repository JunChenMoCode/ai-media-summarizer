import { defineStore } from 'pinia'
import { ref, watch } from 'vue'

/**
 * 裁剪用于本地历史记录缓存的精简 content_json，剔除数万字 raw_transcript 避免撑爆 5MB localStorage。
 */
function compactContentJson(contentJson) {
  if (!contentJson || typeof contentJson !== 'object') return null
  const firstCoverSeg = Array.isArray(contentJson.segments)
    ? contentJson.segments.find((seg) => seg && (seg.image_url || seg.image_path))
    : null
  return {
    title: contentJson.title || '',
    summary: typeof contentJson.summary === 'string' ? contentJson.summary.slice(0, 300) : '',
    cover_url: contentJson.cover_url || '',
    mime_type: contentJson.mime_type || '',
    media_type: contentJson.media_type || '',
    tags: Array.isArray(contentJson.tags) ? contentJson.tags.slice(0, 8) : [],
    segments: firstCoverSeg ? [{ image_url: firstCoverSeg.image_url, image_path: firstCoverSeg.image_path }] : [],
  }
}

export const useHistoryStore = defineStore('history', () => {
  const history = ref([])
  const MAX_HISTORY = 50

  // 初始化时清理已有超大缓存字段，避免老数据触发配额异常
  const stored = localStorage.getItem('view_history')
  if (stored) {
    try {
      const parsed = JSON.parse(stored)
      if (Array.isArray(parsed)) {
        history.value = parsed.slice(0, MAX_HISTORY).map((entry) => ({
          ...entry,
          content_json: compactContentJson(entry?.content_json),
        }))
      }
    } catch (e) {
      console.error('Failed to parse history', e)
    }
  }

  // 安全写入 localStorage，发生 QuotaExceededError 时自动淘汰较早记录重试
  watch(
    history,
    (newVal) => {
      let list = Array.isArray(newVal) ? newVal : []
      while (list.length >= 0) {
        try {
          localStorage.setItem('view_history', JSON.stringify(list))
          return
        } catch (err) {
          if (list.length <= 1) {
            console.warn('localStorage 配额不足，已跳过历史记录持久化:', err)
            return
          }
          list = list.slice(0, Math.floor(list.length / 2))
        }
      }
    },
    { deep: true },
  )

  const addToHistory = (item) => {
    if (!item || !item.md5) return

    const index = history.value.findIndex((h) => h.md5 === item.md5)
    if (index > -1) {
      history.value.splice(index, 1)
    }

    const compact = compactContentJson(item.content_json)
    const historyItem = {
      md5: item.md5,
      title: item.title || compact?.title || item.display_name || item.md5,
      summary: (item.summary || compact?.summary || '').slice(0, 300),
      cover_url: compact?.cover_url || item.cover_url || '',
      asset_type: item.asset_type,
      mime_type: item.mime_type || compact?.mime_type,
      tags: compact?.tags || [],
      timestamp: Date.now(),
      content_json: compact,
      display_name: item.display_name,
      created_at: item.created_at,
    }

    history.value.unshift(historyItem)
    if (history.value.length > MAX_HISTORY) {
      history.value = history.value.slice(0, MAX_HISTORY)
    }
  }

  const clearHistory = () => {
    history.value = []
  }

  const removeFromHistory = (md5) => {
    const index = history.value.findIndex((h) => h.md5 === md5)
    if (index > -1) {
      history.value.splice(index, 1)
    }
  }

  return {
    history,
    addToHistory,
    clearHistory,
    removeFromHistory,
  }
})
