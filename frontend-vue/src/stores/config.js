import { defineStore } from 'pinia'
import { getDefaultBackendBaseUrl, normalizeBackendBaseUrl } from '../utils/backendUrl'

// 识别历史脏写入的字符串占位符，防止 "null"/"undefined" 污染后端推理参数
const DIRTY_NULL_VALUES = new Set(['', 'null', 'undefined', 'NaN'])

/**
 * 安全读取可选字符串配置项，自动过滤 "null"/"undefined" 等脏字符串。
 */
function readOptionalString(key, fallback = null) {
  const raw = localStorage.getItem(key)
  if (raw === null || DIRTY_NULL_VALUES.has(raw.trim())) {
    return fallback
  }
  return raw
}

/**
 * 安全读取可选数字配置项，无法解析时返回 null。
 */
function readOptionalNumber(key) {
  const raw = readOptionalString(key, null)
  if (raw === null) return null
  const num = Number.parseFloat(raw)
  return Number.isFinite(num) ? num : null
}

/**
 * 将单个配置项安全写入 localStorage（遇到 null/undefined/NaN 时移除键，避免写出 "null"）。
 */
function persistConfigEntry(key, value) {
  if (value === null || value === undefined || (typeof value === 'number' && Number.isNaN(value))) {
    localStorage.removeItem(key)
    return
  }
  const strVal = String(value)
  if (key !== 'openai_api_key' && key !== 'vl_api_key' && DIRTY_NULL_VALUES.has(strVal.trim()) && strVal.trim() !== '') {
    localStorage.removeItem(key)
    return
  }
  localStorage.setItem(key, strVal)
}

export const useConfigStore = defineStore('config', {
  state: () => ({
    backend_base_url: normalizeBackendBaseUrl(readOptionalString('backend_base_url', getDefaultBackendBaseUrl())),
    openai_api_key: readOptionalString('openai_api_key', ''),
    openai_base_url: readOptionalString('openai_base_url', 'https://api.siliconflow.cn/v1'),
    llm_model: readOptionalString('llm_model', 'deepseek-ai/DeepSeek-V2.5'),
    ocr_engine: readOptionalString('ocr_engine', 'vl'),
    vl_model: readOptionalString('vl_model', 'Pro/Qwen/Qwen2-VL-7B-Instruct'),
    vl_base_url: readOptionalString('vl_base_url', 'https://api.siliconflow.cn/v1'),
    vl_api_key: readOptionalString('vl_api_key', ''),
    model_size: readOptionalString('model_size', null),
    device: readOptionalString('device', null),
    compute_type: readOptionalString('compute_type', null),
    capture_offset: readOptionalNumber('capture_offset'),
    theme: readOptionalString('theme', 'light'),
  }),
  actions: {
    /**
     * 启动时拉取服务端持久化配置并合并至本地 store。
     */
    async fetchConfig() {
      try {
        const base = normalizeBackendBaseUrl(this.backend_base_url)
        const res = await fetch(`${base}/tasks/config`)
        if (res.ok) {
          const data = await res.json()
          if (data && typeof data === 'object' && Object.keys(data).length > 0) {
            this.updateConfig(data)
          }
        }
      } catch (e) {
        console.warn('Failed to fetch remote config:', e)
      }
    },

    /**
     * 批量更新配置并安全持久化到 localStorage（不写入 "null" 字符串）。
     */
    updateConfig(newConfig) {
      if (!newConfig || typeof newConfig !== 'object') return
      const sanitized = {}
      for (const [key, rawVal] of Object.entries(newConfig)) {
        if (key === 'capture_offset') {
          const parsed = rawVal === null || rawVal === undefined || rawVal === '' ? null : Number.parseFloat(rawVal)
          sanitized[key] = Number.isFinite(parsed) ? parsed : null
        } else if (key === 'model_size' || key === 'device' || key === 'compute_type') {
          const str = rawVal === null || rawVal === undefined ? '' : String(rawVal).trim()
          sanitized[key] = DIRTY_NULL_VALUES.has(str) ? null : str
        } else if (key === 'backend_base_url') {
          sanitized[key] = normalizeBackendBaseUrl(rawVal)
        } else {
          sanitized[key] = rawVal ?? ''
        }
      }
      Object.assign(this, sanitized)
      for (const [key, value] of Object.entries(sanitized)) {
        persistConfigEntry(key, value)
      }
    },

    /**
     * 切换亮/暗主题并持久化。
     */
    toggleTheme() {
      this.theme = this.theme === 'dark' ? 'light' : 'dark'
      localStorage.setItem('theme', this.theme)
    },
  },
})
