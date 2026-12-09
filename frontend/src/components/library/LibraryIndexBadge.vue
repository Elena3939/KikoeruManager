<template>
  <div v-if="!isRemoteLibrary" class="lib-index-badge inline-flex items-center gap-1.5">
    <Badge
      variant="outline"
      class="lib-index-chip"
      :class="chipColorClass"
      :title="tooltip"
    >
      <svg
        v-if="['syncing', 'catching_up', 'rebuilding'].includes(statusName)"
        class="lib-index-spinner"
        viewBox="0 0 16 16"
        aria-hidden="true"
      >
        <circle class="lib-index-spinner-track" cx="8" cy="8" r="6" />
        <circle class="lib-index-spinner-arc" cx="8" cy="8" r="6" />
      </svg>
      <IconDatabase v-else :size="11" :stroke-width="2.4" />
      <span class="font-medium">{{ statusLabel }}</span>
      <span v-if="totalEntriesText" class="lib-index-chip-meta">{{ totalEntriesText }}</span>
    </Badge>
    <Badge
      as="button"
      type="button"
      variant="outline"
      class="lib-index-rebuild-btn"
      :class="{ 'is-busy': busy }"
      :disabled="busy || !libraryId"
      :title="rebuildTooltip"
      @click="onRebuild"
    >
      <IconRefreshCw
        :size="12"
        :stroke-width="2.4"
        :class="['lib-index-rebuild-icon', { 'animate-spin': busy }]"
      />
      <span>{{ busy ? '同步中' : '重建索引' }}</span>
    </Badge>
  </div>
</template>

<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { Database as IconDatabase, RefreshCw as IconRefreshCw } from 'lucide-vue-next'
import { Badge } from '@/components/ui/badge'
import { libraryApi } from '../../api'
import { showSystemAlert, showSystemConfirm } from '../../composables/useSystemPrompt'
import { useLibraryIndexStateStore } from '../../stores/libraryIndexState'

const props = defineProps({
  library: {
    type: Object,
    default: null,
  },
})

const emit = defineEmits(['status-change'])

const indexStateStore = useLibraryIndexStateStore()
const rebuildingForLibrary = ref('')
const fetching = ref(false)
let lastFetchedFor = null
let statusRequestEpoch = 0
let statusAbortController = null

const libraryId = computed(() => (props.library?.id ? String(props.library.id) : ''))
const libraryName = computed(() => props.library?.name || libraryId.value || '当前库存')
const isRemoteLibrary = computed(() => props.library?.type === 'synology_filestation')

const STATUS_LABELS = {
  idle: '索引未建',
  syncing: '正在同步',
  catching_up: '后台追赶',
  blocked: '追赶阻塞',
  rebuilding: '正在重建',
  ready: '索引就绪',
  error: '索引出错',
}

const STATUS_CLASSES = {
  idle: 'lib-index-chip-idle',
  syncing: 'lib-index-chip-syncing',
  catching_up: 'lib-index-chip-syncing',
  blocked: 'lib-index-chip-error',
  rebuilding: 'lib-index-chip-syncing',
  ready: 'lib-index-chip-ready',
  error: 'lib-index-chip-error',
}

const status = computed(() => indexStateStore.statusFor(libraryId.value))

const statusName = computed(() => {
  const snapshot = status.value || {}
  if (snapshot.blocked_seq != null) return 'blocked'
  const acceptedSeq = Number(snapshot.accepted_seq || 0)
  const materializedSeq = Number(snapshot.materialized_seq || 0)
  const raw = snapshot.building_generation
    ? 'rebuilding'
    : acceptedSeq > materializedSeq
      ? 'catching_up'
      : snapshot.status || 'idle'
  return STATUS_LABELS[raw] ? raw : 'idle'
})

const statusLabel = computed(() => STATUS_LABELS[statusName.value])
const chipColorClass = computed(() => STATUS_CLASSES[statusName.value])

const busy = computed(() => rebuildingForLibrary.value === libraryId.value || ['syncing', 'catching_up', 'rebuilding'].includes(statusName.value))

// syncing 期间 total_entries 表示已扫描数，ready 后表示总数
const totalEntriesText = computed(() => {
  const total = Number(status.value?.total_entries || 0)
  const name = statusName.value
  if (name === 'ready' && total > 0) {
    if (total >= 10000) return `· ${(total / 10000).toFixed(1)}w 项`
    return `· ${total.toLocaleString()} 项`
  }
  if (name === 'syncing' && total > 0) {
    if (total >= 10000) return `· ${(total / 10000).toFixed(1)}w 项`
    return `· ${total.toLocaleString()} 项`
  }
  if (name === 'catching_up') {
    const pendingEffects = Math.max(0, Number(status.value?.pending_effects || 0))
    const pendingBatches = Math.max(0, Number(status.value?.pending_batches || 0))
    if (pendingEffects > 0 && pendingBatches > 0) {
      return `· ${pendingEffects.toLocaleString()} 路径 / ${pendingBatches.toLocaleString()} 批`
    }
    return pendingBatches > 0 ? `· ${pendingBatches.toLocaleString()} 批` : ''
  }
  return ''
})

const tooltip = computed(() => {
  const raw = status.value
  if (!raw) return '索引尚未建立，建议手动触发重建以获得 ms 级 RJ 搜索'
  const parts = []
  parts.push(`状态：${STATUS_LABELS[statusName.value]}`)
  if (raw.blocked_seq != null) parts.push(`阻塞批次：#${raw.blocked_seq}`)
  if (raw.total_entries) parts.push(`已索引 ${raw.total_entries} 项`)
  if (raw.last_full_scan_at) {
    const scanned = new Date(Number(raw.last_full_scan_at))
    if (!Number.isNaN(scanned.getTime())) {
      parts.push(`上次重建：${scanned.toLocaleString()}`)
    }
  }
  if (raw.error) parts.push(`错误：${raw.error}`)
  return parts.join('\n')
})

const rebuildTooltip = computed(() => {
  if (!libraryId.value) return '请选择库存后再触发重建'
  if (busy.value) return `${libraryName.value} 正在同步中，请稍候`
  return `重建 ${libraryName.value} 的搜索索引（远程库可能耗时数分钟）`
})

watch([libraryId, isRemoteLibrary], ([id, remote]) => {
  const previousId = lastFetchedFor
  invalidateStatusRequest()
  if (remote) {
    lastFetchedFor = null
    return
  }
  if (!id) return
  if (id === previousId && indexStateStore.statusFor(id)) return
  lastFetchedFor = id
  fetchStatus()
}, { immediate: true })

onMounted(() => {
  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', handleVisibilityChange)
  }
  if (typeof window !== 'undefined') {
    window.addEventListener('kikoerumanager:task-center:changed', handleStreamEvent)
  }
})

onBeforeUnmount(() => {
  invalidateStatusRequest()
  if (typeof document !== 'undefined') {
    document.removeEventListener('visibilitychange', handleVisibilityChange)
  }
  if (typeof window !== 'undefined') {
    window.removeEventListener('kikoerumanager:task-center:changed', handleStreamEvent)
  }
})

async function fetchStatus() {
  const id = libraryId.value
  if (!id) return
  if (isRemoteLibrary.value) return
  if (typeof document !== 'undefined' && document.hidden) {
    return
  }
  const requestEpoch = ++statusRequestEpoch
  statusAbortController?.abort()
  const controller = new AbortController()
  statusAbortController = controller
  fetching.value = true
  try {
    const data = await libraryApi.getIndexStatus(id, { signal: controller.signal })
    if (requestEpoch !== statusRequestEpoch || controller.signal.aborted) return
    if (libraryId.value !== id || isRemoteLibrary.value) return
    if (indexStateStore.applyStatusSnapshot(data, 'http')) {
      emit('status-change', indexStateStore.statusFor(id))
    }
  } catch (error) {
    if (controller.signal.aborted || error?.code === 'ERR_CANCELED') return
    // 静默：状态查询失败不应该影响页面其他功能
    if (!indexStateStore.statusFor(id)) {
      indexStateStore.applyStatusSnapshot({ library_id: id, status: 'idle', error: error?.message || String(error) }, 'http')
    }
  } finally {
    if (requestEpoch === statusRequestEpoch) {
      statusAbortController = null
      fetching.value = false
    }
  }
}

function invalidateStatusRequest() {
  statusRequestEpoch += 1
  statusAbortController?.abort()
  statusAbortController = null
  fetching.value = false
}

function handleVisibilityChange() {
  if (typeof document === 'undefined') return
  if (document.hidden) return
  if (isRemoteLibrary.value) return
  if (libraryId.value) {
    fetchStatus()
  }
}

function handleStreamEvent(event) {
  const payload = event?.detail || {}
  if (payload.type !== 'library_index_status_changed') return
  if (!libraryId.value || String(payload.library_id || '') !== libraryId.value) return
  if (indexStateStore.applyStatusSnapshot(payload, 'sse')) {
    emit('status-change', indexStateStore.statusFor(libraryId.value))
  }
}

async function onRebuild() {
  const id = libraryId.value
  if (!id) return
  if (isRemoteLibrary.value) return
  if (busy.value) return

  try {
    await showSystemConfirm({
      title: '重建搜索索引',
      message: `即将对本地库存「${libraryName.value}」做一次全量扫描，几秒到几分钟。\n本地 thread 跑，扫描期间页面可正常使用。`,
      confirmText: '开始重建',
      cancelText: '取消',
    })
  } catch {
    return // 用户取消
  }

  rebuildingForLibrary.value = id
  try {
    const data = await libraryApi.rebuildIndex(id)
    if (indexStateStore.applyStatusSnapshot(data, 'http')) {
      emit('status-change', indexStateStore.statusFor(id))
    }
  } catch (error) {
    const detail = error?.response?.data?.detail || error?.message || String(error)
    showSystemAlert({
      title: '触发重建失败',
      message: detail,
    })
  } finally {
    if (rebuildingForLibrary.value === id) rebuildingForLibrary.value = ''
  }
}

defineExpose({ refresh: fetchStatus })
</script>

<style scoped>
.lib-index-chip {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  min-height: 22px;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 500;
  line-height: 16px;
  letter-spacing: 0;
  white-space: nowrap;
  border: 1px solid transparent;
  box-shadow: none;
  transition: all 0.3s cubic-bezier(0.34, 1.56, 0.64, 1);
}

.lib-index-chip-meta {
  opacity: 0.72;
  font-weight: 400;
  font-variant-numeric: tabular-nums;
}

.lib-index-chip-idle {
  background: #f8fafc;
  color: #475569;
  border-color: rgba(148, 163, 184, 0.45);
  box-shadow: none;
}

.lib-index-chip-syncing {
  background: #eff6ff;
  color: #1d4ed8;
  border-color: rgba(96, 165, 250, 0.5);
  box-shadow: 0 0 0 0 rgba(59, 130, 246, 0.24);
  animation: lib-index-pulse 1.8s ease-in-out infinite;
}

.lib-index-chip-ready {
  background: #ecfdf5;
  color: #047857;
  border-color: rgba(110, 231, 183, 0.6);
  box-shadow: none;
}

.lib-index-chip-error {
  background: #fef2f2;
  color: #b91c1c;
  border-color: rgba(248, 113, 113, 0.55);
  box-shadow: none;
}

@keyframes lib-index-pulse {
  0%, 100% {
    box-shadow: 0 0 0 0 rgba(59, 130, 246, 0.24);
  }
  50% {
    box-shadow: 0 0 0 4px rgba(59, 130, 246, 0);
  }
}

/* 圆环 spinner：双层 SVG（背景轨道 + 旋转弧） */
.lib-index-spinner {
  width: 11px;
  height: 11px;
  flex-shrink: 0;
  animation: lib-index-spinner-rotate 1.4s linear infinite;
}

.lib-index-spinner-track {
  fill: none;
  stroke: currentColor;
  stroke-width: 1.5;
  opacity: 0.22;
}

.lib-index-spinner-arc {
  fill: none;
  stroke: currentColor;
  stroke-width: 2;
  stroke-linecap: round;
  stroke-dasharray: 14 28;
  stroke-dashoffset: 0;
  animation: lib-index-spinner-dash 1.4s ease-in-out infinite;
}

@keyframes lib-index-spinner-rotate {
  to { transform: rotate(360deg); }
}

@keyframes lib-index-spinner-dash {
  0% {
    stroke-dasharray: 4 36;
    stroke-dashoffset: 0;
  }
  50% {
    stroke-dasharray: 24 16;
    stroke-dashoffset: -8;
  }
  100% {
    stroke-dasharray: 4 36;
    stroke-dashoffset: -36;
  }
}

.lib-index-rebuild-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  min-height: 22px;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 500;
  line-height: 16px;
  background: #eff6ff;
  color: #1d4ed8;
  border: 1px solid rgba(96, 165, 250, 0.5);
  box-shadow: none;
  cursor: pointer;
  transition: all 0.3s cubic-bezier(0.34, 1.56, 0.64, 1);
  user-select: none;
}

.lib-index-rebuild-btn:hover:not(:disabled) {
  transform: translateY(-2px) scale(1.02);
  border-color: rgba(59, 130, 246, 0.7);
  background: #dbeafe;
  box-shadow: none;
}

.lib-index-rebuild-btn:active:not(:disabled) {
  transform: scale(0.96);
}

.lib-index-rebuild-btn:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}

.lib-index-rebuild-btn.is-busy {
  border-color: rgba(96, 165, 250, 0.5);
  background: #eff6ff;
  color: #1d4ed8;
}

.lib-index-rebuild-icon {
  transition: transform 0.3s cubic-bezier(0.34, 1.56, 0.64, 1);
}

.lib-index-rebuild-btn:hover:not(:disabled) .lib-index-rebuild-icon {
  transform: rotate(90deg);
}
</style>
