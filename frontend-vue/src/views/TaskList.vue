<template>
  <div class="task-list-page">
    <div class="page-header">
      <div class="header-left">
        <div class="title">任务列表</div>
        <div class="subtitle">查看正在运行和已完成的任务</div>
      </div>
      <div class="header-right">
        <input
          ref="fileInputRef"
          type="file"
          style="display: none"
          multiple
          @change="handleFilesSelected"
        />
        <a-space>
          <a-button type="primary" @click="triggerUpload('video')">
            <template #icon><icon-play-circle /></template>
            音视频批量总结
          </a-button>
          <a-button type="primary" @click="triggerUpload('document')">
            <template #icon><icon-file /></template>
            文档批量总结
          </a-button>
          <a-button type="primary" status="success" @click="fetchTasks">
            <template #icon><icon-refresh /></template>
            刷新列表
          </a-button>
        </a-space>
      </div>
    </div>

    <div class="task-content">
      <a-table 
        :data="tasks" 
        :pagination="pagination" 
        :bordered="false" 
        row-key="id"
        @page-change="handlePageChange"
        @page-size-change="handlePageSizeChange"
      >
        <template #columns>
          <a-table-column title="任务名称" data-index="url" ellipsis tooltip>
            <template #cell="{ record }">
              <div style="max-width: 400px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;">
                {{ record.url }}
              </div>
            </template>
          </a-table-column>
          <a-table-column title="类型" data-index="type">
            <template #cell="{ record }">
              <a-tag :color="record.type === 'video' ? 'arcoblue' : 'orange'">
                {{ record.type === 'video' ? '视频分析' : '文档分析' }}
              </a-tag>
            </template>
          </a-table-column>
          <a-table-column title="状态" data-index="status">
            <template #cell="{ record }">
              <a-badge
                :status="getStatusColor(record.status)"
                :text="getStatusText(record.status)"
              />
            </template>
          </a-table-column>
          <a-table-column title="进度" data-index="progress">
            <template #cell="{ record }">
              <div style="display: flex; align-items: center; gap: 8px;">
                <a-progress 
                  :percent="record.progress / 100" 
                  size="small" 
                  :status="record.status === 'failed' ? 'danger' : record.status === 'completed' ? 'success' : 'normal'" 
                  style="width: 100px"
                />
                <span style="font-size: 12px; color: var(--text-muted)">{{ getLastLog(record) }}</span>
              </div>
            </template>
          </a-table-column>
          <a-table-column title="创建时间" data-index="created_at">
            <template #cell="{ record }">
              {{ formatTime(record.created_at) }}
            </template>
          </a-table-column>
          <a-table-column title="操作">
            <template #cell="{ record }">
              <a-space>
                <a-button 
                  v-if="record.status === 'completed'" 
                  type="text" 
                  size="small" 
                  @click="viewResult(record)"
                >
                  查看
                </a-button>
                <a-button 
                  v-if="record.status === 'failed'" 
                  type="text" 
                  size="small" 
                  @click="retryTask(record)"
                >
                  重试
                </a-button>
                <a-button 
                  type="text" 
                  size="small" 
                  status="danger" 
                  @click="deleteTask(record)"
                >
                  {{ record.status === 'running' || record.status === 'pending' ? '取消' : '删除' }}
                </a-button>
              </a-space>
            </template>
          </a-table-column>
        </template>
      </a-table>
    </div>

    <a-modal v-model:visible="showTitleModal" title="开始批量总结" @ok="startBatchUpload" :ok-text="'开始'" :cancel-text="'取消'" @cancel="cancelBatchUpload">
      <div style="padding: 20px;">
        <p style="margin-bottom: 16px;">请选择分析结果的标题命名方式：</p>
        <a-radio-group v-model="titlePreference" direction="vertical">
          <a-radio value="ai">使用 AI 生成的标题 (推荐)</a-radio>
          <a-radio value="filename">使用原文件名</a-radio>
        </a-radio-group>
      </div>
    </a-modal>
  </div>
</template>

<script setup>
import { ref, onMounted, onUnmounted, computed, reactive } from 'vue'
import { useRouter } from 'vue-router'
import { Message, Modal } from '@arco-design/web-vue'
import { IconRefresh, IconPlayCircle, IconFile } from '@arco-design/web-vue/es/icon'
import { useConfigStore } from '../stores/config'
import { normalizeBackendBaseUrl } from '../utils/backendUrl'

const router = useRouter()
const configStore = useConfigStore()
const backendBaseUrl = computed(() => normalizeBackendBaseUrl(configStore.backend_base_url))

const tasks = ref([])
const fileInputRef = ref(null)
const uploadType = ref('video')
let pollTimer = null
let activeFetchController = null
let fetchSeq = 0

const showTitleModal = ref(false)
const titlePreference = ref('ai')
const pendingFiles = ref([])
const pendingUploadType = ref('video')

const pagination = reactive({
  current: 1,
  pageSize: 10,
  total: 0,
  showTotal: true,
  showJumper: true,
  showPageSize: true,
  pageSizeOptions: [10, 20, 50, 100]
})

const handlePageChange = (page) => {
  pagination.current = page
  fetchTasks()
}

const handlePageSizeChange = (pageSize) => {
  pagination.pageSize = pageSize
  pagination.current = 1
  fetchTasks()
}

const triggerUpload = (type) => {
  uploadType.value = type
  if (fileInputRef.value) {
    fileInputRef.value.accept = type === 'video' 
      ? 'video/*,audio/*' 
      : '.pdf,.docx,.pptx,.txt,.md'
    fileInputRef.value.click()
  }
}

const handleFilesSelected = async (e) => {
  const files = Array.from(e.target.files || [])
  if (!files.length) return
  
  // Clear input so same files can be selected again
  e.target.value = ''

  pendingFiles.value = files
  pendingUploadType.value = uploadType.value
  showTitleModal.value = true
}

const cancelBatchUpload = () => {
  showTitleModal.value = false
  pendingFiles.value = []
}

const startBatchUpload = async () => {
  showTitleModal.value = false
  const files = pendingFiles.value || []
  const type = pendingUploadType.value
  pendingFiles.value = []

  if (!files.length) return

  Message.info(`开始上传 ${files.length} 个文件...`)
  for (const file of files) {
    try {
      await uploadAndEnqueue(file, type)
    } catch (err) {
      console.error('Upload failed for', file.name, err)
      Message.error(`文件 ${file.name} 上传/添加任务失败: ${err.message}`)
    }
  }

  pagination.current = 1
  fetchTasks()
}

const uploadAndEnqueue = async (file, type) => {
  const cleanOpt = (val) => {
    if (val === null || val === undefined) return null
    const s = String(val).trim()
    return !s || s === 'null' || s === 'undefined' ? null : s
  }
  const offsetVal = configStore.capture_offset
  const taskConfig = {
    openai_api_key: configStore.openai_api_key || '',
    openai_base_url: configStore.openai_base_url || '',
    llm_model: configStore.llm_model || '',
    ocr_engine: configStore.ocr_engine || 'vl',
    vl_model: configStore.vl_model || '',
    vl_base_url: configStore.vl_base_url || '',
    vl_api_key: configStore.vl_api_key || '',
    model_size: cleanOpt(configStore.model_size),
    device: cleanOpt(configStore.device),
    compute_type: cleanOpt(configStore.compute_type),
    capture_offset: typeof offsetVal === 'number' && Number.isFinite(offsetVal) ? offsetVal : null,
    title_preference: titlePreference.value,
  }

  if (!taskConfig.openai_api_key) {
    Message.warning('未检测到前端 API Key，将使用后端环境变量配置')
  }

  // 1. 获取 MinIO 直传预签名地址
  const presignRes = await fetch(`${backendBaseUrl.value}/minio/presign_upload`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ filename: file.name }),
  })
  if (!presignRes.ok) throw new Error('Failed to get upload URL')
  const { upload_url, object_key, video_url } = await presignRes.json()

  // 2. 直传文件至对象存储
  const uploadRes = await fetch(upload_url, {
    method: 'PUT',
    body: file,
  })
  if (!uploadRes.ok) throw new Error('Failed to upload file to storage')

  // 3. 优先提交 MinIO object_key（兼容 Docker 内外网环境，且避免后端重复转存原视频）
  const enqueueRes = await fetch(`${backendBaseUrl.value}/tasks/enqueue`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      url: object_key || video_url,
      type: type === 'video' ? 'video' : 'file',
      config: taskConfig,
    }),
  })

  if (!enqueueRes.ok) throw new Error('Failed to create task')
  Message.success(`任务已添加: ${file.name}`)
}

/**
 * 分页拉取后台任务列表，使用 AbortController 与序号防重入，避免旧页慢响应覆盖当前页。
 */
const fetchTasks = async () => {
  const seq = ++fetchSeq
  if (activeFetchController) {
    activeFetchController.abort()
  }
  const controller = new AbortController()
  activeFetchController = controller

  try {
    const params = new URLSearchParams({
      page: pagination.current,
      size: pagination.pageSize,
    })
    const res = await fetch(`${backendBaseUrl.value}/tasks?${params}`, {
      signal: controller.signal,
    })
    if (!res.ok || seq !== fetchSeq) return

    const data = await res.json()
    if (seq !== fetchSeq) return

    if (Array.isArray(data)) {
      tasks.value = data
      pagination.total = data.length
    } else if (data && Array.isArray(data.items)) {
      tasks.value = data.items
      pagination.total = data.total
    }
  } catch (e) {
    if (e?.name !== 'AbortError') {
      console.error('Failed to fetch tasks', e)
    }
  } finally {
    if (activeFetchController === controller) {
      activeFetchController = null
    }
  }
}

const startPolling = () => {
  stopPolling()
  fetchTasks()
  pollTimer = setInterval(() => {
    if (!document.hidden) {
      fetchTasks()
    }
  }, 2000)
}

const stopPolling = () => {
  if (pollTimer) {
    clearInterval(pollTimer)
    pollTimer = null
  }
  if (activeFetchController) {
    activeFetchController.abort()
    activeFetchController = null
  }
}

const handleVisibilityChange = () => {
  if (!document.hidden) {
    fetchTasks()
  }
}

onMounted(() => {
  startPolling()
  document.addEventListener('visibilitychange', handleVisibilityChange)
})

onUnmounted(() => {
  stopPolling()
  document.removeEventListener('visibilitychange', handleVisibilityChange)
})

const getStatusColor = (status) => {
  switch (status) {
    case 'running': return 'processing'
    case 'completed': return 'success'
    case 'failed': return 'danger'
    case 'cancelled': return 'warning'
    default: return 'normal'
  }
}

const getStatusText = (status) => {
  switch (status) {
    case 'running': return '进行中'
    case 'completed': return '已完成'
    case 'failed': return '失败'
    case 'cancelled': return '已取消'
    case 'pending': return '等待中'
    default: return status
  }
}

const getLastLog = (record) => {
  if (record.logs && record.logs.length) {
    return record.logs[record.logs.length - 1]
  }
  return ''
}

const formatTime = (ts) => {
  if (!ts) return ''
  return new Date(ts * 1000).toLocaleString()
}

const deleteTask = async (record) => {
  const isRunning = record.status === 'running' || record.status === 'pending'
  const actionText = isRunning ? '取消' : '删除'
  
  Modal.warning({
    title: `确认${actionText}`,
    content: `确定要${actionText}任务吗？`,
    onOk: async () => {
      try {
        const res = await fetch(`${backendBaseUrl.value}/tasks/${record.id}`, {
          method: 'DELETE'
        })
        if (res.ok) {
          Message.success(`${actionText}成功`)
          fetchTasks()
        } else {
          Message.error(`${actionText}失败`)
        }
      } catch (e) {
        Message.error('操作出错')
      }
    }
  })
}

const retryTask = async (record) => {
  try {
    const res = await fetch(`${backendBaseUrl.value}/tasks/${record.id}/retry`, {
      method: 'POST'
    })
    if (res.ok) {
      Message.success('已重新加入队列')
      fetchTasks()
    } else {
      const data = await res.json().catch(() => ({}))
      Message.error(data.detail || '重试失败')
    }
  } catch (e) {
    Message.error('重试失败')
  }
}

const viewResult = (record) => {
  if (record.result && record.result.md5) {
    const t = String(record.type || '').trim().toLowerCase()
    if (t === 'file' || t === 'document') {
      router.push({ name: 'AiFileSummary', query: { md5: record.result.md5 } })
    } else {
      router.push({ name: 'AiVideoSummary', query: { md5: record.result.md5 } })
    }
  } else {
    Message.warning('无法找到结果链接')
  }
}
</script>

<style scoped>
.task-list-page {
  padding: 24px 24px 0;
}

.page-header {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 16px;
  margin-bottom: 24px;
}

.header-left .title {
  font-size: 22px;
  font-weight: 700;
  color: var(--text-main);
  line-height: 1.2;
}

.header-left .subtitle {
  margin-top: 6px;
  font-size: 13px;
  color: var(--text-muted);
}

.task-content {
  background: var(--color-bg-2);
  border-radius: 8px;
  padding: 24px;
}

.empty-placeholder {
  padding: 40px 0;
  display: flex;
  justify-content: center;
}
</style>
