<template>
  <div class="tasks-page">
    <!-- 页头：与库存 / 问题作品 / 操作记录 等同款 AppPageHeader -->
    <TasksHeader />

    <!-- 工具栏：域 / 搜索 / 排序 / 仅活跃 / 重置 -->
    <TasksFilters
      :domain-options="domainOptions"
      :status-options="statusOptions"
      :current-domain="currentDomain"
      :current-subtype="currentSubtype"
      :current-status="currentStatus"
      :search-query="searchQuery"
      :sort-key="sortKey"
      :active-only="activeOnly"
      :get-domain-count="getDomainCount"
      @update:current-domain="(v) => { currentSubtype = 'all'; currentDomain = v }"
      @update:current-subtype="(v) => (currentSubtype = v)"
      @update:current-status="(v) => (currentStatus = v)"
      @update:search-query="(v) => (searchQuery = v)"
      @update:sort-key="(v) => (sortKey = v)"
      @update:active-only="(v) => (activeOnly = v)"
      @reset="resetFilters"
    />

    <!-- 主内容：列表 + 详情 -->
    <section class="tasks-main">
      <TaskListPane
        :filtered-items="filteredItems"
        :total-items="totalItems"
        :current-offset="currentOffset"
        :page-size="pageSize"
        :selected-id="selectedItem?.id || ''"
        :page-direction="pageDirection"
        :digest="listDigest"
        :format-r-j-code="formatRJCode"
        :show-progress="showProgress"
        :should-show-step="shouldShowTaskMetaStep"
        :get-recovered-notice="getRecoveredNotice"
        @select="(id) => (selectedItemId = id)"
        @quick-filter="applyQuickFilter"
        @go-page="handleGoPage"
        @prev-page="handlePrevPage"
        @next-page="handleNextPage"
      />

      <!-- 详情：移动端没选中时整块不渲染，避免吃掉一屏空间 -->
      <TaskDetailPane
        v-if="!isMobile || selectedItem"
        :item="selectedItem"
        :detail-loading="detailLoading"
        :loading-more-files="loadingMoreFiles"
        :file-tree-sections="selectedItemFileTreeSections"
        :circle-meta="getCircleIndexMetaEntries(selectedItem)"
        :circle-log="getCircleIndexProgressLog(selectedItem)"
        :tree-filter-mode="treeFilterMode"
        :format-r-j-code="formatRJCode"
        :format-date-time="formatDateTime"
        :show-progress="showProgress"
        :get-recovered-notice="getRecoveredNotice"
        :get-d-lsite-failure-reason="getDLsiteFailureReason"
        :get-output-path="getOutputPath"
        :restoring-recovery-keys="restoringRecoveryKeys"
        @open-route="openTaskRoute"
        @action="handleTaskAction"
        @update:tree-filter-mode="(v) => (treeFilterMode = v)"
        @expand-section="setTreeSectionExpanded"
        @toggle-node="toggleTreeNode"
        @load-more-files="loadMoreTaskFiles"
        @restore-filtered="handleRestoreFilteredItem"
      />
    </section>
  </div>
</template>

<script setup>
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import {
  Activity,
  Captions,
  CloudDownload,
  Database,
  Download,
  FileArchive,
  FolderInput,
  ListChecks,
  Sparkles,
  Upload,
  UploadCloud,
} from 'lucide-vue-next'
import { taskCenterApi } from '../api'
import TasksHeader from '../components/tasks/TasksHeader.vue'
import TasksFilters from '../components/tasks/TasksFilters.vue'
import TaskListPane from '../components/tasks/TaskListPane.vue'
import TaskDetailPane from '../components/tasks/TaskDetailPane.vue'
import { isCircleResultTask } from '../components/tasks/_circleTaskResult.js'
import { countRemovedFilterEntries, isRestoredFilterEntry } from '../components/tasks/_filterRecovery.js'
import { useViewport } from '../composables/useViewport'
import {
  applyTaskCenterEventPatch,
  normalizeTaskCenterRealtimePayloads,
  patchTaskCenterItemListBatch,
} from '../composables/taskCenterEventUtils'
import { showSystemConfirm } from '../composables/useSystemPrompt'
import { useRealtimeEvents } from '../composables/useRealtimeEvents'

const router = useRouter()
const { isMobile } = useViewport()
const realtimeEvents = useRealtimeEvents()

const loading = ref(false)
const refreshing = ref(false)
const items = ref([])
const totalItems = ref(0)
const pageSize = ref(10)
const currentOffset = ref(0)
const pageDirection = ref('next')
const selectedItemId = ref('')
const selectedItemDetail = ref(null)
const detailLoading = ref(false)
const loadingMoreFiles = ref(false)
const pendingRestores = reactive(new Map())
const restoringRecoveryKeys = computed(() => pendingRestores.get(selectedItemId.value))
const shouldAutoSelectVisibleTask = ref(true)
const currentDomain = ref('all')
const currentSubtype = ref('all')
const currentStatus = ref('all')
const searchQuery = ref('')
const debouncedSearchQuery = ref('')
const overviewHighlightCounts = ref({})
const overviewDomainCounts = ref({})
const pollingEnabled = ref(true)
const sortKey = ref('updated_desc')
const activeOnly = ref(false)
const treeExpandedState = ref({})
const treeFilterMode = ref('all')

let intervalId = null
let queuedRefresh = false
let searchDebounceTimer = null
let streamRefreshTimer = null
let streamDetailTimer = null
let lastTaskCenterStreamEventAt = 0
const DETAIL_REFRESH_INTERVAL_MS = 15000
const STREAM_REFRESH_DEBOUNCE_MS = 500
const FALLBACK_POLL_INTERVAL_MS = 30000
const FALLBACK_POLL_MAX_INTERVAL_MS = 120000
let lastDetailFetchedAt = 0
let lastDetailSyncSignature = ''
let detailRequestVersion = 0
const detailRequests = new Map()
let fallbackPollDelayMs = FALLBACK_POLL_INTERVAL_MS

const domainOptions = [
  { value: 'all', label: '全部类型', icon: ListChecks },
  { value: 'import', label: '导入处理', icon: FileArchive },
  { value: 'existing_folder', label: '已有文件夹', icon: FolderInput },
  { value: 'rj_subtitle', label: 'RJ 字幕', icon: Captions },
  { value: 'subtitle_import', label: '字幕补配', icon: Sparkles },
  { value: 'asmr_sync', label: 'ASMR 同步', icon: UploadCloud },
  { value: 'http_download', label: 'HTTP 下载', icon: Download },
  { value: 'baidu_netdisk', label: '百度网盘', icon: CloudDownload },
  { value: 'upload', label: '库存上传', icon: Upload },
  { value: 'circle_completion', label: '社团补全', icon: Database },
  { value: 'system', label: '系统任务', icon: Activity },
]

const statusOptions = [
  { value: 'all', label: '全部状态' },
  { value: 'processing', label: '处理中' },
  { value: 'waiting_manual', label: '等待人工' },
  { value: 'waiting_retry', label: '等待重试' },
  { value: 'pending', label: '待处理' },
  { value: 'paused', label: '已暂停' },
  { value: 'partial_failed', label: '部分成功' },
  { value: 'cancelled', label: '已取消' },
  { value: 'failed', label: '失败' },
  { value: 'completed', label: '已完成' },
]

function getDomainCount(domain) {
  return Number(overviewDomainCounts.value[domain] || 0) || ''
}

const ACTIVE_STATUSES = new Set(['processing', 'pending', 'paused', 'waiting_manual', 'waiting_retry'])

const filteredItems = computed(() => {
  let next = Array.isArray(items.value) ? [...items.value] : []
  if (activeOnly.value) {
    next = next.filter((item) => ACTIVE_STATUSES.has(String(item?.status || '').trim()))
  }
  return next.map(withTaskSummaryPieces)
})

const listDigest = computed(() => {
  const digest = { active: 0, completed: 0, failed: 0 }
  for (const item of filteredItems.value) {
    const status = String(item?.status || '').trim()
    if (ACTIVE_STATUSES.has(status)) digest.active += 1
    if (status === 'completed') digest.completed += 1
    if (status === 'failed') digest.failed += 1
  }
  return digest
})

const selectedItem = computed(() => {
  const summary = filteredItems.value.find((item) => item.id === selectedItemId.value)
  if (!summary && selectedItemDetail.value?.id === selectedItemId.value) {
    return normalizeCancelledTaskItem(selectedItemDetail.value)
  }
  if (!summary && !filteredItems.value.length) return null
  const visibleSummary = summary || filteredItems.value[0]
  if (!visibleSummary) return null
  const normalizedSummary = normalizeCancelledTaskItem(visibleSummary)
  if (selectedItemDetail.value?.id === visibleSummary?.id) {
    return normalizeCancelledTaskItem({ ...normalizedSummary, ...selectedItemDetail.value })
  }
  return normalizedSummary
})

watch(filteredItems, (nextItems) => {
  if (!nextItems.length) {
    if (shouldAutoSelectVisibleTask.value) selectedItemId.value = ''
    shouldAutoSelectVisibleTask.value = false
    return
  }
  if (shouldAutoSelectVisibleTask.value || !selectedItemId.value) {
    selectedItemId.value = nextItems[0].id
    shouldAutoSelectVisibleTask.value = false
  }
}, { immediate: true })

watch(selectedItemId, async (nextId) => {
  if (!nextId) {
    selectedItemDetail.value = null
    lastDetailSyncSignature = ''
    lastDetailFetchedAt = 0
    treeExpandedState.value = {}
    treeFilterMode.value = 'all'
    return
  }
  selectedItemDetail.value = null
  treeExpandedState.value = {}
  treeFilterMode.value = 'all'
  await fetchSelectedItemDetail(nextId, { force: true })
}, { immediate: true })

function buildSummarySyncSignature(summary) {
  if (!summary) return ''
  return [
    String(summary.id || ''),
    String(summary.status || ''),
    String(summary.progress ?? ''),
    String(summary.current_step || ''),
    String(summary.error_message || ''),
    String(summary.started_at || ''),
    String(summary.completed_at || ''),
    String(summary.updated_at || ''),
  ].join('|')
}

function shouldRefreshDetail(nextItems) {
  if (!selectedItemId.value || pendingRestores.has(selectedItemId.value)) return false
  const summary = nextItems.find((item) => item.id === selectedItemId.value)
  if (!summary) return false
  const currentSignature = buildSummarySyncSignature(summary)
  const now = Date.now()
  const bySignature = currentSignature !== lastDetailSyncSignature
  const byInterval = now - lastDetailFetchedAt >= DETAIL_REFRESH_INTERVAL_MS
  return bySignature || byInterval
}

watch(currentDomain, () => { currentSubtype.value = 'all' }, { flush: 'sync' })

watch([currentDomain, currentSubtype, currentStatus, sortKey], () => {
  shouldAutoSelectVisibleTask.value = true
  currentOffset.value = 0
  refreshTaskCenter(false, { silent: true }).catch((error) => {
    console.error('任务中心筛选刷新失败:', error)
  })
})

watch(searchQuery, () => {
  if (searchDebounceTimer) clearTimeout(searchDebounceTimer)
  searchDebounceTimer = setTimeout(() => {
    debouncedSearchQuery.value = String(searchQuery.value || '').trim()
    shouldAutoSelectVisibleTask.value = true
    currentOffset.value = 0
    refreshTaskCenter(false, { silent: true }).catch((error) => {
      console.error('任务中心搜索刷新失败:', error)
    })
  }, 350)
})

watch(pollingEnabled, (enabled) => {
  if (enabled) startPolling()
  else stopPolling()
})

onMounted(async () => {
  shouldAutoSelectVisibleTask.value = true
  await refreshTaskCenter(false, { silent: false })
  window.addEventListener('kikoerumanager:events:message', handleTaskCenterStreamEvent)
  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', handleVisibilityChange)
  }
  startPolling()
})

onUnmounted(() => {
  detailRequestVersion += 1
  window.removeEventListener('kikoerumanager:events:message', handleTaskCenterStreamEvent)
  if (typeof document !== 'undefined') {
    document.removeEventListener('visibilitychange', handleVisibilityChange)
  }
  stopPolling()
  if (streamRefreshTimer) {
    clearTimeout(streamRefreshTimer)
    streamRefreshTimer = null
  }
  if (streamDetailTimer) {
    clearTimeout(streamDetailTimer)
    streamDetailTimer = null
  }
  if (searchDebounceTimer) {
    clearTimeout(searchDebounceTimer)
    searchDebounceTimer = null
  }
})

function startPolling() {
  if (intervalId || !pollingEnabled.value) return
  if (isDocumentHidden()) return
  intervalId = setTimeout(async () => {
    intervalId = null
    if (!pollingEnabled.value || isDocumentHidden()) return
    if (realtimeEvents.connected.value) {
      fallbackPollDelayMs = FALLBACK_POLL_INTERVAL_MS
      startPolling()
      return
    }
    try {
      await refreshTaskCenter(false, { silent: true })
      fallbackPollDelayMs = FALLBACK_POLL_INTERVAL_MS
    } catch (error) {
      fallbackPollDelayMs = Math.min(fallbackPollDelayMs * 2, FALLBACK_POLL_MAX_INTERVAL_MS)
      console.error('任务中心轮询失败:', error)
    } finally {
      startPolling()
    }
  }, fallbackPollDelayMs)
}

function stopPolling() {
  if (!intervalId) return
  clearTimeout(intervalId)
  intervalId = null
}

function isDocumentHidden() {
  return typeof document !== 'undefined' && document.hidden
}

function handleVisibilityChange() {
  if (isDocumentHidden()) {
    stopPolling()
    return
  }
  fallbackPollDelayMs = FALLBACK_POLL_INTERVAL_MS
  if (!realtimeEvents.connected.value) refreshTaskCenter(false, { silent: true }).catch((error) => {
    console.error('任务中心恢复可见刷新失败:', error)
  })
  startPolling()
}

function resetFilters() {
  shouldAutoSelectVisibleTask.value = true
  currentDomain.value = 'all'
  currentSubtype.value = 'all'
  currentStatus.value = 'all'
  activeOnly.value = false
  searchQuery.value = ''
  debouncedSearchQuery.value = ''
  currentOffset.value = 0
  refreshTaskCenter(false, { silent: true }).catch((error) => {
    console.error('任务中心重置筛选失败:', error)
  })
}

function applyQuickFilter(domain, status) {
  shouldAutoSelectVisibleTask.value = true
  currentSubtype.value = 'all'
  currentDomain.value = domain
  currentStatus.value = status
  currentOffset.value = 0
  refreshTaskCenter(false, { silent: true }).catch((error) => {
    console.error('任务中心快速筛选失败:', error)
  })
}

function handlePrevPage() {
  pageDirection.value = 'prev'
  currentOffset.value = Math.max(0, currentOffset.value - pageSize.value)
  refreshTaskCenter(false, { silent: true })
}

function handleNextPage() {
  pageDirection.value = 'next'
  currentOffset.value += pageSize.value
  refreshTaskCenter(false, { silent: true })
}

function handleGoPage(page) {
  const normalized = Math.max(1, Number(page) || 1)
  const nextOffset = (normalized - 1) * pageSize.value
  if (nextOffset === currentOffset.value) return
  pageDirection.value = nextOffset < currentOffset.value ? 'prev' : 'next'
  currentOffset.value = nextOffset
  refreshTaskCenter(false, { silent: true })
}

function scheduleTaskCenterStreamRefresh() {
  if (streamRefreshTimer) clearTimeout(streamRefreshTimer)
  streamRefreshTimer = setTimeout(() => {
    streamRefreshTimer = null
    refreshTaskCenter(false, { silent: true }).catch((error) => {
      console.error('任务中心 SSE 刷新失败:', error)
    })
  }, STREAM_REFRESH_DEBOUNCE_MS)
}

function isStructureChangingTaskCenterEvent(payload = {}) {
  const reason = String(payload?.reason || '').trim().toLowerCase()
  const status = String(payload?.status || '').trim().toLowerCase()
  const structuralReasons = new Set([
    'created',
    'submitted',
    'deleted',
    'removed',
    'cleanup',
    'completed',
    'failed',
    'cancelled',
    'canceled',
    'waiting_manual',
    'waiting_retry',
    'status',
    'action',
  ])
  return (
    structuralReasons.has(reason) ||
    ['completed', 'failed', 'cancelled', 'waiting_manual', 'waiting_retry', 'partial_failed'].includes(status)
  )
}

function scheduleSelectedTaskDetailRefresh(itemId) {
  if (!itemId) return
  if (streamDetailTimer) clearTimeout(streamDetailTimer)
  streamDetailTimer = setTimeout(() => {
    streamDetailTimer = null
    if (pendingRestores.has(itemId)) return
    fetchSelectedItemDetail(itemId, { silent: true }).catch((error) => {
      console.error('任务详情 SSE 刷新失败:', error)
    })
  }, STREAM_REFRESH_DEBOUNCE_MS)
}

function handleTaskCenterStreamEvent(event) {
  const detail = event?.detail || {}
  if (detail.type === 'connected') {
    lastTaskCenterStreamEventAt = Date.now()
    refreshTaskCenter(false, { silent: true }).catch((error) => {
      console.error('任务中心 SSE 初始同步失败:', error)
    })
    return
  }
  const payloads = normalizeTaskCenterRealtimePayloads(detail)
    .filter((payload) => payload?.type === 'task_center_changed')
  if (!payloads.length) return
  lastTaskCenterStreamEventAt = Date.now()

  items.value = patchTaskCenterItemListBatch(items.value, payloads)
  if (selectedItemDetail.value) {
    let nextDetail = selectedItemDetail.value
    for (const payload of payloads) {
      nextDetail = applyTaskCenterEventPatch(nextDetail, payload)
    }
    selectedItemDetail.value = nextDetail
  }

  const selectedSummary = items.value.find((item) => item.id === selectedItemId.value)
  let shouldRefreshStructure = false
  let shouldRefreshSelectedDetail = false
  for (const payload of payloads) {
    if (payload.reason === 'filtered_item_restored' && pendingRestores.has(payload.item_id)) continue
    if (isStructureChangingTaskCenterEvent(payload)) {
      shouldRefreshStructure = true
      if (selectedSummary && (
        selectedSummary.id === payload.item_id ||
        selectedSummary.engine_task_id === payload.engine_task_id ||
        selectedSummary.entity_id === payload.engine_task_id
      )) {
        shouldRefreshSelectedDetail = true
      }
    }
  }
  if (shouldRefreshStructure) scheduleTaskCenterStreamRefresh()
  if (shouldRefreshSelectedDetail) scheduleSelectedTaskDetailRefresh(selectedSummary.id)
}

async function refreshTaskCenter(showMessage = false, options = {}) {
  const { silent = false } = options
  if (refreshing.value) {
    queuedRefresh = true
    return
  }
  try {
    refreshing.value = true
    if (!silent) loading.value = true

    const params = {
      mode: 'summary',
      sort: sortKey.value,
      limit: pageSize.value,
      offset: currentOffset.value,
      _t: Date.now(),
    }
    if (currentDomain.value !== 'all') params.domain = currentDomain.value
    if (currentDomain.value === 'circle_completion' && currentSubtype.value !== 'all') params.subtype = currentSubtype.value
    if (currentStatus.value !== 'all') params.status = currentStatus.value
    if (debouncedSearchQuery.value) params.search = debouncedSearchQuery.value

    const listData = await taskCenterApi.list(params)

    overviewHighlightCounts.value = listData?.highlight_counts || {}
    overviewDomainCounts.value = listData?.counts_by_domain || {}

    const nextItems = Array.isArray(listData) ? listData : (listData?.items || [])
    items.value = nextItems
    totalItems.value = Number(listData?.total ?? nextItems.length)

    if (totalItems.value > 0 && currentOffset.value >= totalItems.value) {
      currentOffset.value = Math.max(0, Math.floor((totalItems.value - 1) / pageSize.value) * pageSize.value)
      queuedRefresh = true
      return
    }

    if (shouldRefreshDetail(nextItems)) {
      fetchSelectedItemDetail(selectedItemId.value, { silent: true }).catch((error) => {
        console.error('任务详情同步刷新失败:', error)
      })
    }

    if (showMessage) ElMessage.success('任务中心已刷新')
  } catch (error) {
    console.error('获取任务中心失败:', error)
    if (!silent) {
      ElMessage.error('获取任务中心失败: ' + (error.response?.data?.detail || error.message))
    }
  } finally {
    refreshing.value = false
    if (!silent) loading.value = false
    if (queuedRefresh) {
      queuedRefresh = false
      refreshTaskCenter(false, { silent: true }).catch((error) => {
        console.error('任务中心补偿刷新失败:', error)
      })
    }
  }
}

async function fetchSelectedItemDetail(itemId, options = {}) {
  const { silent = false } = options
  const requestVersion = ++detailRequestVersion
  if (!silent) detailLoading.value = true
  try {
    let request = detailRequests.get(itemId)
    if (!request) {
      request = taskCenterApi.getItem({ item_id: itemId, _t: Date.now() })
      detailRequests.set(itemId, request)
    }
    const detail = await request
    if (selectedItemId.value === itemId && requestVersion === detailRequestVersion) {
      selectedItemDetail.value = detail || null
      const currentSummary = items.value.find((item) => item.id === itemId)
      lastDetailSyncSignature = buildSummarySyncSignature(currentSummary || detail || {})
      lastDetailFetchedAt = Date.now()
    }
  } catch (error) {
    console.error('获取任务详情失败:', error)
  } finally {
    detailRequests.delete(itemId)
    if (requestVersion === detailRequestVersion) detailLoading.value = false
  }
}

async function loadMoreTaskFiles() {
  const detail = selectedItemDetail.value
  const itemId = String(detail?.id || selectedItemId.value || '').trim()
  if (!itemId || loadingMoreFiles.value) return
  const metadata = detail?.details?.metadata
  const field = getTaskFileTreeSourceField(detail)
  const currentRows = Array.isArray(metadata?.[field]) ? metadata[field] : []
  const total = Number(metadata?.[`${field}_total`] || currentRows.length) || currentRows.length
  if (currentRows.length >= total) return
  loadingMoreFiles.value = true
  try {
    const result = await taskCenterApi.getItemFiles({
      item_id: itemId,
      field,
      offset: currentRows.length,
      limit: 500,
      _t: Date.now(),
    })
    const nextRows = Array.isArray(result?.items) ? result.items : []
    if (!nextRows.length) return
    const nextDetail = {
      ...detail,
      details: {
        ...(detail.details || {}),
        metadata: {
          ...metadata,
          [field]: [...currentRows, ...nextRows],
          [`${field}_total`]: Number(result.total || total),
          [`${field}_truncated`]: Boolean(result.has_more),
        },
      },
    }
    if (selectedItemId.value === itemId) selectedItemDetail.value = nextDetail
  } catch (error) {
    console.error('加载任务文件明细失败:', error)
    ElMessage.error('加载文件明细失败')
  } finally {
    loadingMoreFiles.value = false
  }
}

function showProgress(item) {
  return ['processing', 'pending', 'paused', 'waiting_retry'].includes(item?.status)
}

function isUserCancelledTask(item) {
  const metadata = item?.details?.metadata || {}
  const text = [
    item?.status_label,
    item?.error_message,
    item?.current_step,
    metadata.cancel_reason,
  ].join(' ')
  return String(item?.status || '').toLowerCase() === 'cancelled' || text.includes('用户取消')
}

function normalizeCancelledTaskItem(item) {
  if (!item || !isUserCancelledTask(item)) return item
  return {
    ...item,
    status: 'cancelled',
    status_label: '已取消',
    current_step: '用户取消',
    error_message: '',
  }
}

function getFileName(path) {
  if (!path) return ''
  return String(path).split(/[\\/]/).pop()
}

function pickMetricValue(item, label) {
  const metrics = Array.isArray(item?.metrics) ? item.metrics : []
  return metrics.find((metric) => metric?.label === label)?.value || ''
}

function containsRJ(value) {
  return /[RVB]J(?:\d{8}|\d{6})(?!\d)/i.test(String(value || ''))
}

function formatRJCode(value) {
  const raw = String(value || '').trim().toUpperCase()
  if (!raw) return ''
  const match = raw.match(/(?:RJ)+\s*(\d{6,8})/i)
  if (match) return `RJ${match[1]}`
  const fallback = raw.match(/[RVB]J\s*(\d{6,8})/i)
  if (fallback) return `RJ${fallback[1]}`
  return raw
}

function formatBytes(value) {
  const size = Number(value || 0)
  if (!size || Number.isNaN(size)) return ''
  if (size < 1024) return `${Math.round(size)} B`
  const units = ['KB', 'MB', 'GB', 'TB']
  let current = size / 1024
  let unitIndex = 0
  while (current >= 1024 && unitIndex < units.length - 1) {
    current /= 1024
    unitIndex += 1
  }
  return `${current.toFixed(2)} ${units[unitIndex]}`
}

function normalizeTaskFileTreePath(value) {
  return String(value || '')
    .trim()
    .replace(/\\/g, '/')
    .replace(/\/{2,}/g, '/')
    .replace(/^(?:\.\/)+/, '')
    .replace(/^[/\\]+|[/\\]+$/g, '')
}

function isAbsoluteLikeTaskFileTreePath(value) {
  const rawPath = String(value || '').trim().replace(/\\/g, '/')
  return /^[A-Za-z]:\//.test(rawPath) || rawPath.startsWith('/') || rawPath.startsWith('//')
}

function stripTaskFileTreePathBeforeRoot(path, rootLabel) {
  const normalizedPath = normalizeTaskFileTreePath(path)
  const normalizedRoot = normalizeTaskFileTreePath(rootLabel)
  if (!normalizedPath || !normalizedRoot) return normalizedPath

  const pathLower = normalizedPath.toLowerCase()
  const rootLower = normalizedRoot.toLowerCase()
  if (pathLower === rootLower || pathLower.startsWith(`${rootLower}/`)) return normalizedPath

  const pathParts = normalizedPath.split('/').filter(Boolean)
  const rootParts = normalizedRoot.split('/').filter(Boolean)
  if (!pathParts.length || !rootParts.length || pathParts.length <= rootParts.length) return normalizedPath

  const canStripMiddleRoot = isAbsoluteLikeTaskFileTreePath(path) || /^[A-Za-z]:$/.test(pathParts[0])
  if (!canStripMiddleRoot) return normalizedPath

  const rootPartLower = rootParts.map((part) => part.toLowerCase())
  for (let index = 1; index <= pathParts.length - rootParts.length; index += 1) {
    const sameRoot = rootPartLower.every((part, offset) => pathParts[index + offset]?.toLowerCase() === part)
    if (sameRoot) return pathParts.slice(index).join('/')
  }

  const rootRJ = normalizeRJ(normalizedRoot)
  if (rootRJ) {
    for (let index = 1; index < pathParts.length; index += 1) {
      if (normalizeRJ(pathParts[index]) === rootRJ) return pathParts.slice(index).join('/')
    }
  }
  return normalizedPath
}

function buildTreeRows(treeItems, { removedOnly, inferRemovedDirectories }) {
  const roots = []
  const nodeMap = new Map()
  const ensureNode = (key, label, type, parentKey = '') => {
    if (nodeMap.has(key)) return nodeMap.get(key)
    const node = {
      key,
      label,
      type,
      status: 'default',
      removedByDirectory: '',
      sizeText: '',
      recoveryId: '',
      recoveryRelativePath: '',
      recoveryKey: '',
      recoveryStatus: '',
      restoredAt: '',
      restoredPath: '',
      restoreEntries: [],
      children: [],
    }
    nodeMap.set(key, node)
    if (parentKey && nodeMap.has(parentKey)) nodeMap.get(parentKey).children.push(node)
    else roots.push(node)
    return node
  }
  for (const item of treeItems) {
    const rawPath = normalizeTaskFileTreePath(item?.relative_path || item?.name || item?.path || '')
    if (!rawPath || /(^|\/)__macosx(\/|$)/i.test(rawPath)) continue
    const parts = rawPath.split('/').filter(Boolean)
    let parentKey = ''
    let joined = ''
    parts.forEach((part, index) => {
      joined = joined ? `${joined}/${part}` : part
      const isLeaf = index === parts.length - 1
      const node = ensureNode(joined, part, isLeaf ? (item?.type || 'file') : 'dir', parentKey)
      if (isLeaf) {
        node.type = item?.type || 'file'
        node.status = item?.status || node.status
        node.removedByDirectory = item?.removedByDirectory || node.removedByDirectory || ''
        node.sizeText = item?.sizeText || formatBytes(item?.size)
        node.recoveryId = item?.recoveryId || node.recoveryId || ''
        node.recoveryRelativePath = item?.recoveryRelativePath || node.recoveryRelativePath || ''
        node.recoveryKey = item?.recoveryKey || node.recoveryKey || ''
        node.recoveryStatus = item?.recoveryStatus || node.recoveryStatus || ''
        node.restoredAt = item?.restoredAt || node.restoredAt || ''
        node.restoredPath = item?.restoredPath || node.restoredPath || ''
        if (item?.status === 'removed' && item?.recoveryId && item?.recoveryStatus !== 'restored') {
          node.restoreEntries = [{
            recoveryId: item.recoveryId,
            relativePath: item.recoveryRelativePath || '',
            label: item.label || item.name || part,
          }]
        }
      }
      parentKey = joined
    })
  }
  // 必须在完整树上自底向上判断，不能用「只看已删除」裁剪后的子节点推断。
  const classifyDirectory = (node) => {
    if (node.type !== 'dir') return node.status === 'removed'
    let allRemoved = node.children.length > 0
    for (const child of node.children) {
      if (!classifyDirectory(child)) allRemoved = false
      if (!(node.status === 'removed' && node.recoveryId)) {
        node.restoreEntries.push(...child.restoreEntries)
      }
    }
    if (node.status === 'removed' && node.recoveryId) {
      node.restoreEntries = [{ recoveryId: node.recoveryId, relativePath: '', label: node.label }]
    }
    node.restoreEntries = [...new Map(node.restoreEntries.map(entry => [
      `${entry.recoveryId}:${entry.relativePath}`,
      entry,
    ])).values()]
    node.allChildrenRemoved = inferRemovedDirectories && node.status === 'default' && allRemoved
    return node.status !== 'restored' && (node.children.length ? allRemoved : node.status === 'removed')
  }
  if (inferRemovedDirectories) roots.forEach(classifyDirectory)
  const collator = new Intl.Collator('zh-Hans-CN', { numeric: true })
  const compareNodes = (left, right) => {
    if (left.type !== right.type) return left.type === 'dir' ? -1 : 1
    return collator.compare(left.label, right.label)
  }
  const rows = []
  const visibleChildren = new Map()
  const retainRemovedBranches = (nodes) => nodes.filter((node) => {
    const children = retainRemovedBranches(node.children)
    if (!children.length && node.status !== 'removed') return false
    visibleChildren.set(node, children)
    return true
  })
  const walk = (nodes, depth = 0) => {
    const sorted = [...nodes].sort(compareNodes)
    for (const node of sorted) {
      const children = removedOnly ? visibleChildren.get(node) : node.children
      const hasChildren = children.length > 0
      const defaultExpanded = true
      const expanded = hasChildren
        ? (treeExpandedState.value[node.key] ?? defaultExpanded)
        : false
      rows.push({
        key: node.key,
        label: node.label,
        type: node.type,
        status: node.status,
        allChildrenRemoved: node.allChildrenRemoved,
        removedByDirectory: node.removedByDirectory,
        sizeText: node.sizeText,
        recoveryId: node.recoveryId,
        recoveryRelativePath: node.recoveryRelativePath,
        recoveryKey: node.recoveryKey || node.recoveryId,
        restoreEntries: node.restoreEntries,
        recoveryStatus: node.recoveryStatus,
        restoredAt: node.restoredAt,
        restoredPath: node.restoredPath,
        depth,
        hasChildren,
        childCount: children.length,
        expanded,
        defaultExpanded,
      })
      if (hasChildren && expanded) walk(children, depth + 1)
    }
  }
  walk(removedOnly ? retainRemovedBranches(roots) : roots)
  return rows
}

function inferTaskFileTreeRoot(item) {
  const metadata = item?.details?.metadata || {}
  const candidates = [
    metadata.final_output_path,
    metadata.output_path,
    metadata.target_path,
    metadata.folder_path,
    item?.output_path,
    item?.target_path,
    item?.source_path,
  ]
  for (const candidate of candidates) {
    const label = getFileName(String(candidate || '').replace(/[\\/]+$/g, ''))
    if (containsRJ(label)) return label
  }
  return ''
}

function inferSnapshotFileTreeRoot(item) {
  const metadata = item?.details?.metadata || {}
  const candidates = [
    metadata.file_tree_root_label,
    metadata.final_output_path,
    metadata.output_path,
    metadata.target_path,
    item?.output_path,
    item?.target_path,
  ]
  for (const candidate of candidates) {
    const label = getFileName(String(candidate || '').replace(/[\\/]+$/g, ''))
    if (label && containsRJ(label)) return label
  }
  return ''
}

function withTaskFileTreeRoot(path, rootLabel) {
  const normalizedPath = stripTaskFileTreePathBeforeRoot(path, rootLabel)
  const normalizedRoot = normalizeTaskFileTreePath(rootLabel)
  if (!normalizedPath || !normalizedRoot) return normalizedPath
  const pathLower = normalizedPath.toLowerCase()
  const rootLower = normalizedRoot.toLowerCase()
  if (pathLower === rootLower || pathLower.startsWith(`${rootLower}/`)) return normalizedPath
  if (containsRJ(normalizedPath.split('/')[0])) return normalizedPath
  return `${normalizedRoot}/${normalizedPath}`
}

function isSameOrInsideTaskTreePath(path, parentPath) {
  const normalizedPath = normalizeTaskFileTreePath(path)
  const normalizedParent = normalizeTaskFileTreePath(parentPath)
  return Boolean(normalizedPath && normalizedParent && (
    normalizedPath === normalizedParent ||
    normalizedPath.startsWith(`${normalizedParent}/`)
  ))
}

function toggleTreeNode(key, defaultExpanded = false) {
  treeExpandedState.value = {
    ...treeExpandedState.value,
    [key]: !(treeExpandedState.value[key] ?? defaultExpanded),
  }
}

function setTreeSectionExpanded(section, expanded) {
  const nextState = { ...treeExpandedState.value }
  for (const key of section?.directoryKeys || []) {
    nextState[key] = expanded
  }
  treeExpandedState.value = nextState
}

function getImportFailureStageLabel(item) {
  const details = item?.details || {}
  const metadata = details.metadata || {}
  const stage = String(metadata.failure_stage || '').trim().toLowerCase()
  const stageMap = {
    extract: '解压失败',
    metadata: '元数据失败',
    rename: '重命名失败',
    filter: '过滤失败',
    classify: '分类失败',
    archive: '归档失败',
    process: '处理失败',
  }
  if (stageMap[stage]) return stageMap[stage]
  if (String(item?.status || '') === 'failed') return '处理失败'
  return ''
}

function getOutputPath(item) {
  if (!item) return ''
  const details = item.details || {}
  const metadata = details.metadata || {}
  const preview = details.preview || {}
  return (
    metadata.final_output_path ||
    metadata.renamed_output_path ||
    item.output_path ||
    item.target_path ||
    metadata.subtitle_dir ||
    metadata.target_folder_path ||
    metadata.folder_path ||
    preview.selected_candidate?.folder_path ||
    ''
  )
}

function normalizeRJ(value) {
  const text = String(value || '').trim().toUpperCase()
  const repeated = text.match(/(?:RJ)+(\d{4,})/i)
  if (repeated) return `RJ${repeated[1]}`
  const standard = text.match(/RJ\d{4,}/i)
  return standard ? standard[0].toUpperCase() : ''
}

function dedupeSummaryPieces(pieces) {
  const out = []
  const seen = new Set()
  for (const piece of pieces) {
    const text = String(piece || '').trim()
    if (!text) continue
    const normalizedRJ = normalizeRJ(text)
    const key = normalizedRJ ? `RJ:${normalizedRJ}` : text
    if (seen.has(key)) continue
    seen.add(key)
    out.push(text)
  }
  return out
}

function getTaskSummary(item) {
  if (!item) return []
  const details = item.details || {}
  const metadata = details.metadata || {}
  const preview = details.preview || {}
  const pieces = []
  const recoveredFailureCount = pickMetricValue(item, '此前失败')
  const recoveredConflictCount = pickMetricValue(item, '问题作品')

  if (item.subtype && item.subtype !== 'circle_index') {
    const metrics = item.subtype === 'bonus_probe'
      ? (item.metrics || []).filter(metric => ['发售日', '实际探测', '命中', '写入', '未完成'].includes(metric.label))
      : (item.metrics || [])
    return metrics.slice(0, 6).map(metric => `${metric.label} ${metric.value}`)
  }

  if (item.domain === 'import') {
    const targetLibrary = pickMetricValue(item, '目标库')
    const failureStage = getImportFailureStageLabel(item)
    if (failureStage) pieces.push(failureStage)
    if (targetLibrary) pieces.push(`目标库 ${targetLibrary}`)
    const normalizedRJ = formatRJCode(item.rjcode)
    if (!pieces.length && normalizedRJ && !containsRJ(item.title) && !containsRJ(item.subtitle)) {
      pieces.push(normalizedRJ)
    }
  } else if (item.domain === 'existing_folder') {
    const normalizedRJ = formatRJCode(item.rjcode)
    const directoryName = pickMetricValue(item, '目录') || getFileName(item.subtitle || item.source_path || '')
    const autoClassify = pickMetricValue(item, '自动分类')
    const targetLibrary = pickMetricValue(item, '目标库')
    if (normalizedRJ) pieces.push(`RJ ${normalizedRJ}`)
    if (directoryName) pieces.push(`目录 ${directoryName}`)
    if (autoClassify) pieces.push(`自动分类 ${autoClassify}`)
    if (targetLibrary) pieces.push(`目标库 ${targetLibrary}`)
  } else if (item.domain === 'rj_subtitle') {
    const downloadCount = pickMetricValue(item, '下载')
    const writtenCount = pickMetricValue(item, '写入')
    const subtitleDir = item.target_path || metadata.subtitle_dir || ''
    const normalizedRJ = formatRJCode(item.rjcode)
    if (normalizedRJ) pieces.push(`RJ ${normalizedRJ}`)
    if (downloadCount) pieces.push(`下载 ${downloadCount}`)
    if (writtenCount) pieces.push(`写入 ${writtenCount}`)
    if (subtitleDir) pieces.push(`目录 ${getFileName(subtitleDir)}`)
  } else if (item.domain === 'subtitle_import') {
    const subtitleCount = pickMetricValue(item, '来源字幕') || preview.subtitle_count
    const candidateCount = pickMetricValue(item, '可执行候选') || pickMetricValue(item, '候选目录')
    const targetFolder = item.target_path || preview.selected_candidate?.folder_path || ''
    const normalizedRJ = formatRJCode(item.rjcode)
    if (normalizedRJ) pieces.push(`目标 ${normalizedRJ}`)
    if (subtitleCount) pieces.push(`候选字幕 ${subtitleCount}`)
    if (candidateCount) pieces.push(`候选目录 ${candidateCount}`)
    if (targetFolder) pieces.push(`目标目录 ${getFileName(targetFolder)}`)
  } else if (item.domain === 'asmr_sync') {
    const downloadFiles = pickMetricValue(item, '下载文件')
    const failedFiles = pickMetricValue(item, '失败文件')
    const uploadedCount = pickMetricValue(item, '已上传')
    const uploadedBytes = pickMetricValue(item, '上传大小')
    const averageUpload = pickMetricValue(item, '平均上传')
    const duration = pickMetricValue(item, '耗时')
    const normalizedRJ = formatRJCode(item.rjcode)
    if (normalizedRJ) pieces.push(`RJ ${normalizedRJ}`)
    if (downloadFiles) pieces.push(`文件 ${downloadFiles}`)
    if (uploadedCount) pieces.push(`上传 ${uploadedCount}`)
    if (uploadedBytes) pieces.push(uploadedBytes)
    if (averageUpload) pieces.push(averageUpload)
    if (duration) pieces.push(duration)
    if (failedFiles) pieces.push(`失败 ${failedFiles}`)
    if (item.subtitle) pieces.push(`来源 ${getFileName(item.subtitle)}`)
  } else if (item.domain === 'http_download' || item.domain === 'baidu_netdisk') {
    const source = pickMetricValue(item, '来源')
    const fileCount = pickMetricValue(item, '文件')
    const completedCount = pickMetricValue(item, '完成')
    const failedCount = pickMetricValue(item, '失败')
    const totalSize = pickMetricValue(item, '大小')
    const downloaded = pickMetricValue(item, '已下载')
    const speed = pickMetricValue(item, '速度')
    if (source) pieces.push(source)
    if (fileCount) pieces.push(`文件 ${fileCount}`)
    if (completedCount) pieces.push(`完成 ${completedCount}`)
    if (downloaded || totalSize) pieces.push(downloaded && totalSize ? `${downloaded} / ${totalSize}` : (downloaded || totalSize))
    if (speed) pieces.push(speed)
    if (failedCount && !isUserCancelledTask(item)) pieces.push(`失败 ${failedCount}`)
  } else if (item.domain === 'circle_completion') {
    const dlsiteCount = pickMetricValue(item, 'DLsite')
    const downloadableCount = pickMetricValue(item, '可下载')
    const localCount = pickMetricValue(item, '本地')
    const missingCount = pickMetricValue(item, '缺失')
    if (dlsiteCount) pieces.push(`DLsite ${dlsiteCount}`)
    if (downloadableCount) pieces.push(`可下载 ${downloadableCount}`)
    if (localCount) pieces.push(`本地 ${localCount}`)
    if (missingCount) pieces.push(`缺失 ${missingCount}`)
  } else {
    const outputName = pickMetricValue(item, '输出') || item.target_path
    const targetLibrary = pickMetricValue(item, '目标库')
    const normalizedRJ = formatRJCode(item.rjcode)
    if (normalizedRJ) pieces.push(`RJ ${normalizedRJ}`)
    if (outputName) pieces.push(`输出 ${getFileName(outputName)}`)
    if (targetLibrary) pieces.push(`目标库 ${targetLibrary}`)
  }

  if (recoveredFailureCount) pieces.push(`已恢复 ${recoveredFailureCount}`)
  if (recoveredConflictCount) pieces.push(recoveredConflictCount)
  return dedupeSummaryPieces(pieces).slice(0, 6)
}

function withTaskSummaryPieces(item) {
  if (!item) return item
  return {
    ...item,
    summaryPieces: getTaskSummary(item),
  }
}

function mapFilteredItems(item) {
  const details = item?.details || {}
  const metadata = details.metadata || {}
  const mapped = []
  const seen = new Set()

  const pushFilteredItem = (current, fallbackType = 'file') => {
    if (!current) return
    const asObject = typeof current === 'object' ? current : { path: String(current) }
    const relativePath = normalizeTaskFileTreePath(asObject.relative_path || asObject.path || asObject.name || '')
    if (!relativePath || /(^|\/)__macosx(\/|$)/i.test(relativePath) || seen.has(relativePath)) return
    seen.add(relativePath)
    const explicitType = String(asObject.type || asObject.entry_type || '').toLowerCase()
    const type = explicitType === 'dir' || explicitType === 'directory' || asObject.is_dir || asObject.is_directory
      ? 'dir'
      : fallbackType
    mapped.push({
      key: relativePath,
      relative_path: relativePath,
      type,
      status: asObject.recovery_status === 'restored' ? 'restored' : 'removed',
      removedDirect: true,
      recoveryId: String(asObject.recovery_id || ''),
      recoveryStatus: String(asObject.recovery_status || ''),
      restoredAt: String(asObject.restored_at || ''),
      restoredPath: String(asObject.restored_path || ''),
      restoredFiles: Array.isArray(asObject.restored_files) ? asObject.restored_files : [],
      sizeText: asObject.size !== undefined && asObject.size !== null
        ? formatBytes(asObject.size)
        : formatBytes(asObject.size_bytes),
    })
  }

  for (const current of Array.isArray(metadata.filtered_items) ? metadata.filtered_items : []) {
    pushFilteredItem(current)
  }
  if (!mapped.length) {
    for (const current of Array.isArray(metadata.filtered_files) ? metadata.filtered_files : []) {
      pushFilteredItem(current, 'file')
    }
    for (const current of Array.isArray(metadata.filtered_dirs) ? metadata.filtered_dirs : []) {
      pushFilteredItem(current, 'dir')
    }
  }
  return mapped
}

function mapUploadedFiles(item) {
  const details = item?.details || {}
  const metadata = details.metadata || {}
  const sourceFiles = Array.isArray(metadata.upload_files) && metadata.upload_files.length
    ? metadata.upload_files
    : Array.isArray(metadata.uploaded_files) ? metadata.uploaded_files : []
  return sourceFiles.map((current, index) => ({
    key: normalizeTaskFileTreePath(current?.relative_path || current?.name || current?.upload_path || `${index}`),
    relative_path: normalizeTaskFileTreePath(current?.relative_path || current?.name || current?.upload_path || ''),
    name: String(current?.name || getFileName(current?.relative_path || current?.upload_path) || '未命名文件'),
    type: 'file',
    size: Number(current?.size_bytes || 0),
    status: 'added',
  })).filter((row) => row.relative_path || row.name)
}

function mapDownloadFiles(item) {
  const metadata = item?.details?.metadata || {}
  const downloadFiles = Array.isArray(metadata.download_files) ? metadata.download_files : []
  return downloadFiles.map((current, index) => ({
    key: normalizeTaskFileTreePath(current?.relative_path || current?.path || current?.name || `${index}`),
    relative_path: normalizeTaskFileTreePath(current?.relative_path || current?.path || current?.name || ''),
    name: String(current?.name || getFileName(current?.relative_path || current?.path) || '未命名文件'),
    type: current?.type === 'dir' || current?.is_dir ? 'dir' : 'file',
    size: Number(current?.size_bytes || current?.size || 0),
    status: 'added',
  })).filter((row) => row.relative_path || row.name)
}

function mapFileTreeItems(items) {
  const treeItems = Array.isArray(items) ? items : []
  return treeItems.map((current, index) => ({
    key: normalizeTaskFileTreePath(current?.relative_path || current?.path || current?.name || `${index}`),
    relative_path: normalizeTaskFileTreePath(current?.relative_path || current?.path || current?.name || ''),
    name: String(current?.name || getFileName(current?.relative_path || current?.path) || '未命名项'),
    type: current?.type === 'dir' || current?.is_dir ? 'dir' : 'file',
    size: current?.size,
    status: 'default',
  })).filter((row) => row.relative_path || row.name)
}

function resolveFileTreeSnapshot(item) {
  const metadata = item?.details?.metadata || {}
  const finalItems = Array.isArray(metadata.final_file_tree_items) ? metadata.final_file_tree_items : []
  const extractedItems = Array.isArray(metadata.extracted_file_tree_items)
    ? metadata.extracted_file_tree_items
    : (Array.isArray(metadata.file_tree_items) ? metadata.file_tree_items : [])
  const sourceField = getTaskFileTreeSourceField(item)
  if (sourceField === 'final_file_tree_items' && finalItems.length) {
    return {
      items: finalItems,
      kind: 'final',
      label: '最终库存文件',
      rootLabel: metadata.final_file_tree_root_label || '',
    }
  }
  if (extractedItems.length) {
    return {
      items: extractedItems,
      kind: item?.status === 'completed' ? 'extracted_snapshot' : 'extracted',
      label: item?.status === 'completed' ? '解压产物快照' : '解压产物',
      rootLabel: metadata.extracted_file_tree_root_label || metadata.file_tree_root_label || '',
    }
  }
  if (finalItems.length) {
    return {
      items: finalItems,
      kind: 'final',
      label: '最终库存文件',
      rootLabel: metadata.final_file_tree_root_label || '',
    }
  }
  return { items: [], kind: '', label: '文件列表', rootLabel: '' }
}

function getTaskFileTreeSourceField(item) {
  const metadata = item?.details?.metadata || {}
  const finalItems = Array.isArray(metadata.final_file_tree_items) ? metadata.final_file_tree_items : []
  const extractedItems = Array.isArray(metadata.extracted_file_tree_items)
    ? metadata.extracted_file_tree_items
    : (Array.isArray(metadata.file_tree_items) ? metadata.file_tree_items : [])
  const hasFinal = finalItems.length > 0 || Number(metadata.final_file_tree_items_total || 0) > 0
  const hasExtracted = extractedItems.length > 0
    || Number(metadata.extracted_file_tree_items_total || metadata.file_tree_items_total || 0) > 0
  const hasFilterHistory = ['filtered_items', 'filtered_files', 'filtered_dirs']
    .some(field => Array.isArray(metadata[field]) && metadata[field].length > 0)
  if (item?.status === 'completed' && hasFinal && !(hasExtracted && hasFilterHistory)) return 'final_file_tree_items'
  if (hasExtracted) {
    return Array.isArray(metadata.extracted_file_tree_items) || metadata.extracted_file_tree_items_total
      ? 'extracted_file_tree_items'
      : 'file_tree_items'
  }
  if (hasFinal) return 'final_file_tree_items'
  if (Array.isArray(metadata.upload_files) && metadata.upload_files.length) return 'upload_files'
  if (Array.isArray(metadata.uploaded_files) && metadata.uploaded_files.length) return 'uploaded_files'
  return 'download_files'
}

let fileTreeCacheSignature = ''
let fileTreeCacheResult = []

function buildFileTreeArraySignature(rows) {
  if (!Array.isArray(rows) || !rows.length) return '0'
  let checksum = 0
  const indexes = rows.length <= 300
    ? Array.from({ length: rows.length }, (_, index) => index)
    : Array.from(new Set([
      ...Array.from({ length: 80 }, (_, index) => index),
      ...Array.from({ length: 80 }, (_, index) => rows.length - 80 + index),
      ...Array.from({ length: Math.ceil(rows.length / 64) }, (_, index) => index * 64),
    ])).filter(index => index >= 0 && index < rows.length)
  for (const index of indexes) {
    const row = rows[index] || {}
    const text = [
      row.relative_path,
      row.path,
      row.name,
      row.status,
      row.type,
      row.size,
      row.size_bytes,
      row.recovery_id,
      row.recovery_status,
      row.restored_at,
      JSON.stringify(row.restored_files || []),
    ].join('|')
    for (let i = 0; i < text.length; i += 1) {
      checksum = ((checksum * 31) + text.charCodeAt(i)) >>> 0
    }
  }
  return `${rows.length}:${checksum}`
}

function buildFileTreeExpandedSignature() {
  const entries = Object.entries(treeExpandedState.value || {})
    .filter(([, value]) => value !== undefined)
    .sort(([left], [right]) => left.localeCompare(right))
  if (!entries.length) return ''
  return entries.map(([key, value]) => `${key}:${value ? 1 : 0}`).join(',')
}

function buildFileTreeCacheSignature(item) {
  if (!item) return ''
  const metadata = item?.details?.metadata || {}
  return [
    item.id || '',
    item.domain || '',
    item.kind || '',
    item.status || '',
    treeFilterMode.value || 'all',
    buildFileTreeExpandedSignature(),
    metadata.file_tree_root_label || '',
    metadata.final_output_path || '',
    metadata.output_path || '',
    metadata.target_path || '',
    metadata.folder_path || '',
    item.output_path || '',
    item.target_path || '',
    item.source_path || '',
    metadata.file_tree_view_kind || '',
    metadata.final_file_tree_root_label || '',
    metadata.extracted_file_tree_root_label || '',
    buildFileTreeArraySignature(metadata.download_files),
    metadata.download_files_total || '',
    metadata.download_files_truncated ? 'truncated' : '',
    ...[
      'upload_files',
      'uploaded_files',
      'final_file_tree_items',
      'extracted_file_tree_items',
      'file_tree_items',
    ].flatMap((field) => [
      buildFileTreeArraySignature(metadata[field]),
      metadata[`${field}_total`] || '',
      metadata[`${field}_truncated`] ? 'truncated' : '',
    ]),
    buildFileTreeArraySignature(metadata.filtered_items),
    buildFileTreeArraySignature(metadata.filtered_files),
    buildFileTreeArraySignature(metadata.filtered_dirs),
  ].join('||')
}

function buildTaskFileTreeSections(item) {
  if (!item) return []
  const cacheSignature = buildFileTreeCacheSignature(item)
  if (cacheSignature && cacheSignature === fileTreeCacheSignature) {
    return fileTreeCacheResult
  }
  const metadata = item?.details?.metadata || {}
  const removedItems = mapFilteredItems(item)
  const sourceItems = []
  const snapshot = resolveFileTreeSnapshot(item)
  const hasSnapshotTree = snapshot.items.length > 0
  const rootLabel = snapshot.rootLabel || (
    hasSnapshotTree ? inferSnapshotFileTreeRoot(item) : inferTaskFileTreeRoot(item)
  )

  if (hasSnapshotTree) {
    sourceItems.push(...mapFileTreeItems(snapshot.items))
  } else if (
    (Array.isArray(metadata.upload_files) && metadata.upload_files.length) ||
    (Array.isArray(metadata.uploaded_files) && metadata.uploaded_files.length)
  ) {
    sourceItems.push(...mapUploadedFiles(item))
  } else if (Array.isArray(metadata.download_files) && metadata.download_files.length) {
    sourceItems.push(...mapDownloadFiles(item))
  }
  if (!sourceItems.length && !removedItems.length) {
    fileTreeCacheSignature = cacheSignature
    fileTreeCacheResult = []
    return fileTreeCacheResult
  }

  const mergedMap = new Map()
  const removedDirectoryPaths = []
  for (const current of sourceItems) {
    const path = withTaskFileTreeRoot(current?.relative_path || current?.name || '', rootLabel)
    if (!path) continue
    mergedMap.set(path, { ...current, relative_path: path, status: 'default' })
  }
  for (const removed of removedItems) {
    const path = withTaskFileTreeRoot(removed?.relative_path || removed?.name || '', rootLabel)
    if (!path) continue
    const previous = mergedMap.get(path)
    const restored = isRestoredFilterEntry(removed)
    mergedMap.set(path, {
      ...(previous || {}),
      ...removed,
      relative_path: path,
      status: restored ? 'restored' : 'removed',
    })
    if (removed?.type === 'dir' && !restored) removedDirectoryPaths.push(path)
  }
  for (const removedDirPath of removedDirectoryPaths) {
    const removedDirectory = mergedMap.get(removedDirPath)
    const restoredFiles = new Map(
      (removedDirectory?.restoredFiles || []).map((entry) => [
        normalizeTaskFileTreePath(entry?.relative_path || ''),
        entry,
      ])
    )
    for (const [path, entry] of mergedMap.entries()) {
      if (!isSameOrInsideTaskTreePath(path, removedDirPath)) continue
      const recoveryRelativePath = path === removedDirPath
        ? ''
        : normalizeTaskFileTreePath(path.slice(removedDirPath.length + 1))
      const restoredFile = entry.type === 'file' ? restoredFiles.get(recoveryRelativePath) : null
      mergedMap.set(path, {
        ...entry,
        status: restoredFile ? 'restored' : 'removed',
        removedByDirectory: path === removedDirPath ? '' : removedDirPath,
        recoveryId: removedDirectory?.recoveryId || '',
        recoveryRelativePath: entry.type === 'file' ? recoveryRelativePath : '',
        recoveryKey: entry.type === 'file' && recoveryRelativePath
          ? `${removedDirectory?.recoveryId || ''}:${recoveryRelativePath}`
          : (removedDirectory?.recoveryId || ''),
        recoveryStatus: restoredFile ? 'restored' : (removedDirectory?.recoveryStatus || 'available'),
        restoredAt: restoredFile?.restored_at || '',
        restoredPath: restoredFile?.restored_path || '',
      })
    }
  }

  const mergedItems = Array.from(mergedMap.values())
  const removedCount = countRemovedFilterEntries(mergedItems)
  const directRemovedCount = countRemovedFilterEntries(removedItems)
  const effectiveFilterMode = treeFilterMode.value === 'removed' && removedCount > 0 ? 'removed' : 'all'
  const sourceField = getTaskFileTreeSourceField(item)
  const truncated = Boolean(metadata[`${sourceField}_truncated`] || metadata.download_files_truncated)
  const hiddenMetadataCount = snapshot.items.filter(entry =>
    /(^|\/)__macosx(\/|$)/i.test(normalizeTaskFileTreePath(entry?.relative_path || entry?.name || entry?.path || ''))
  ).length
  const snapshotTotal = Number(
    metadata[`${sourceField}_total`] || metadata.download_files_total || mergedItems.length
  ) || mergedItems.length
  const directoryKeys = new Set()
  for (const entry of mergedItems) {
    const rawPath = normalizeTaskFileTreePath(entry?.relative_path || '')
    if (!rawPath) continue
    const parts = rawPath.split('/').filter(Boolean)
    let joined = ''
    parts.slice(0, -1).forEach((part) => {
      joined = joined ? `${joined}/${part}` : part
      directoryKeys.add(joined)
    })
    if (entry.type === 'dir') directoryKeys.add(rawPath)
  }
  const directoryKeyList = Array.from(directoryKeys)
  const allExpanded = directoryKeyList.length
    ? directoryKeyList.every((key) => treeExpandedState.value[key] ?? true)
    : true
  const section = {
    key: 'file-list',
    label: snapshot.label,
    snapshotKind: snapshot.kind,
    rows: buildTreeRows(mergedItems, {
      removedOnly: effectiveFilterMode === 'removed',
      inferRemovedDirectories: snapshot.kind.startsWith('extracted') && !truncated && removedCount > 0,
    }),
    totalCount: Math.max(mergedItems.length, snapshotTotal - (truncated ? 0 : hiddenMetadataCount)),
    visibleCount: mergedItems.length,
    truncated,
    removedCount,
    directRemovedCount,
    directoryKeys: directoryKeyList,
    allExpanded,
  }
  fileTreeCacheSignature = cacheSignature
  fileTreeCacheResult = section.rows.length ? [section] : []
  return fileTreeCacheResult
}

const selectedItemFileTreeSections = computed(() => buildTaskFileTreeSections(selectedItem.value))

function getRecoveredNotice(item) {
  const details = item?.details || {}
  const metadata = details.metadata || {}
  return String(metadata.recovered_notice || '').trim()
}

function getDLsiteFailureReason(item) {
  if (!item) return ''
  const details = item.details || {}
  const metadata = details.metadata || {}
  const indexMeta = metadata.index_meta || {}
  const reason = String(indexMeta.dlsite_failure_reason || metadata.dlsite_failure_reason || '').trim()
  if (item.kind !== 'circle_completion_index') return reason
  return reason.split(' / ').filter(message => message.trim() !== 'DLsite maker 预告页返回 HTTP 404').join(' / ')
}

function getCircleIndexMetaEntries(item) {
  if (item?.domain !== 'circle_completion' || item?.subtype === 'work_download' || isCircleResultTask(item)) return []
  if (item?.kind !== 'circle_completion_index') return (item.metrics || []).map(metric => ({ label: metric.label, value: String(metric.value) }))
  const metadata = item?.details?.metadata || {}
  const indexMeta = metadata.index_meta || {}
  const indexedCounts = metadata.indexed_counts || {}
  // ★ 批量场景：metadata.circle_name 一直是第一个社团名（创建 task 时填的，task_engine 循环
  // 没改它），所以单显示 circle_name 会误导。改成"批量补全 N 个社团：社团1, 社团2..."形式。
  const circleQueriesList = Array.isArray(metadata.circle_queries)
    ? metadata.circle_queries.map(value => String(value || '').trim()).filter(Boolean)
    : []
  const isBatch = Boolean(metadata.is_batch) || circleQueriesList.length > 1
  const batchTotal = Number(metadata.batch_total || 0) || circleQueriesList.length
  const currentCircle = String(indexMeta.current_circle_query || metadata.current_circle_query || metadata.circle_query || '').trim()
  const completedQueries = Number(indexMeta.completed_queries || 0)
  const failedQueries = Number(indexMeta.failed_queries || 0)
  let circleField = ''
  if (isBatch) {
    const head = circleQueriesList.slice(0, 6).join('、')
    const tail = circleQueriesList.length > 6 ? `… 等 ${batchTotal} 个` : `（共 ${batchTotal} 个）`
    circleField = `批量补全 · ${head}${tail}`
  } else {
    circleField = metadata.circle_name || metadata.circle_query || ''
  }
  const entries = [
    ['社团', circleField],
    ['当前进度', isBatch ? `${completedQueries + failedQueries}/${batchTotal}${currentCircle ? `（正在：${currentCircle}）` : ''}` : ''],
    ['批量结果', isBatch ? `成功 ${completedQueries} / 失败 ${failedQueries}` : ''],
    ['Maker ID', indexMeta.maker_id || ''],
    ['DLsite 来源', ({
      maker_profile: '社团主页',
      'maker_profile+maker_announce': '社团主页与预告',
      keyword_after_stale_maker: '按社团名搜索',
      keyword_with_strict_maker: '按社团名搜索并核对社团 ID',
      keyword: '按社团名搜索',
    })[indexMeta.dlsite_source_mode] || indexMeta.dlsite_source_mode || ''],
    ['本地候选', indexMeta.local_candidates_count],
    ['Kikoeru', indexMeta.kikoeru_candidates_count],
    ['DLsite 候选', indexMeta.dlsite_profile_total ?? indexMeta.dlsite_candidates_count],
    ['合并候选', indexMeta.combined_candidates_count ?? indexMeta.aggregated_count],
    ['已检查下载', indexMeta.asmr_checked_count],
    ['找到下载资源', indexMeta.asmr_available_count],
    ['最终作品', indexedCounts.works],
    ['未收录', indexedCounts.missing_count],
    ['未收录且可下载', indexedCounts.downloadable_count],
  ]
  return entries
    .filter(([, value]) => value !== undefined && value !== null && String(value).trim() !== '')
    .map(([label, value]) => ({ label, value: String(value) }))
}

function getCircleIndexProgressLog(item) {
  if (item?.kind === 'circle_completion_index') return []
  if (item?.domain !== 'circle_completion' || item?.subtype === 'work_download' || isCircleResultTask(item)) return []
  const metadata = item?.details?.metadata || {}
  const logs = Array.isArray(metadata.progress_log) ? metadata.progress_log : []
  return logs.slice().reverse()
}

function shouldShowTaskMetaStep(item) {
  const step = String(item?.current_step || '').trim()
  const statusLabel = String(item?.status_label || '').trim()
  if (!step) return false
  if (step === statusLabel) return false
  if (['完成', '已完成', '处理中', '等待中', '待处理', '已暂停', '部分成功', '失败', '等待重试', '等待人工'].includes(step)) {
    return false
  }
  return true
}

async function handleTaskAction(item, action) {
  if (action === 'delete') {
    try {
      await showSystemConfirm({
        title: '删除任务记录',
        message: `确认删除「${item?.title || '该任务'}」的任务记录？`,
        description: '只会清理任务中心记录，不会删除业务文件。',
        tone: 'danger',
        confirmText: '删除',
      })
    } catch (_) {
      return
    }
  }
  try {
    const result = await taskCenterApi.action(item.id, action)
    if (result?.route_hint) await router.push(result.route_hint)
    ElMessage.success(result?.message || '操作成功')
    await refreshTaskCenter()
  } catch (error) {
    console.error('执行任务动作失败:', error)
    ElMessage.error('操作失败: ' + (error.response?.data?.detail || error.message))
  }
}

async function handleRestoreFilteredItem({ entry, entries = [] }) {
  const item = selectedItem.value
  const restoreEntries = entries.length
    ? entries
    : [{ recoveryId: entry?.recoveryId, relativePath: entry?.recoveryRelativePath || '', label: entry?.label }]
  const requests = [...new Map(restoreEntries
    .filter(candidate => candidate?.recoveryId)
    .map(candidate => {
      const recoveryId = String(candidate.recoveryId).trim()
      const relativePath = String(candidate.relativePath || '').trim()
      return [`${recoveryId}:${relativePath}`, { recoveryId, relativePath, label: candidate.label }]
    })).values()]
  const recoveryKey = String(entry?.recoveryKey || entry?.recoveryId || entry?.key || '').trim()
  if (!item || !requests.length || pendingRestores.get(item.id)?.has(recoveryKey)) return
  const isDirectory = entry?.type === 'dir'
  try {
    await showSystemConfirm({
      title: isDirectory ? '还原文件夹内容' : '还原过滤文件',
      message: isDirectory
        ? `确认把「${entry.label || '该文件夹'}」中的 ${requests.length} 个过滤文件还原到最终入库位置？`
        : `确认把「${entry.label || '该过滤项'}」还原到最终入库位置？`,
      description: '逐项检查目标并排队还原；同名冲突只会让对应文件失败，不覆盖现有内容。批量操作可能部分成功。',
      confirmText: '还原',
    })
  } catch (_) {
    return
  }
  if (!pendingRestores.has(item.id)) pendingRestores.set(item.id, new Set())
  const pending = pendingRestores.get(item.id)
  if (pending.has(recoveryKey)) return
  pending.add(recoveryKey)
  try {
    const results = await Promise.allSettled(requests.map(candidate =>
      taskCenterApi.restoreFilteredItem(item.id, candidate.recoveryId, candidate.relativePath)
    ))
    const succeeded = results.filter(result => result.status === 'fulfilled').length
    const failed = results.length - succeeded
    if (failed) ElMessage.warning(`已还原 ${succeeded} 项，${failed} 项失败；失败项可单独重试`)
    else ElMessage.success(`已还原 ${succeeded} 个过滤文件`)
  } catch (error) {
    console.error('还原过滤项失败:', error)
    ElMessage.error('还原失败: ' + (error.response?.data?.detail || error.message))
  } finally {
    pending.delete(recoveryKey)
    // 整批完成后刷新一次，避免每个响应重复读取完整文件树和任务列表。
    if (!pending.size) {
      pendingRestores.delete(item.id)
      if (selectedItemId.value === item.id) {
        await detailRequests.get(item.id)?.catch(() => {})
        if (selectedItemId.value === item.id) await fetchSelectedItemDetail(item.id, { silent: true })
      }
      await refreshTaskCenter(false, { silent: true })
    }
  }
}

function openTaskRoute(item) {
  if (!item?.route_hint) return
  router.push(item.route_hint)
}

function formatDateTime(value) {
  if (!value) return '-'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return date.toLocaleString('zh-CN', {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  })
}
</script>

<style scoped>
/* ============================================================
 * 任务中心：对齐库存页简约现代风格
 * - 外容器 max-width + 左右留白
 * - info-strip 横向 5 列（点击快捷筛选状态）
 * - main 两栏 grid
 * ============================================================ */

.tasks-page {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  overflow: hidden;
  padding: 8px 24px 24px;
  color: #0f172a;
  background: transparent;
}

/* ---------- 主区：list + detail 两栏 ---------- */
.tasks-main {
  display: grid;
  grid-template-columns: 1fr;
  gap: 12px;
  min-height: 0;
  flex: 1;
  overflow: hidden;
}

@media (min-width: 1024px) {
  .tasks-main {
    grid-template-columns: minmax(280px, 1fr) minmax(0, 3fr);
  }
}

@media (max-width: 980px) {
  .tasks-page {
    padding: 8px 12px 16px;
  }
}

/* ≤640：紧凑边距 + 让单列模式下 list/detail 各自有最小可用高度 */
@media (max-width: 640px) {
  .tasks-page {
    padding: 6px 10px 14px;
  }
  .tasks-main {
    gap: 10px;
  }
}
</style>
