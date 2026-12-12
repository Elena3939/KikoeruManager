<template>
  <div class="storage-stack">
    <!-- 1. 库存：默认库存、状态、容量、测试都在行上完成 -->
    <section class="storage-card" aria-labelledby="storage-inventory-title">
      <LibraryInventoryPanel
        :libraries="libraries"
        :selected-library-id="selectedLibraryId"
        :testing-library-id="testingLibraryId"
        :default-library-id="modelValue.storage.default_library_id"
        :default-extract-library-id="modelValue.storage.default_extract_library_id"
        :capacity-map="capacityMap"
        :capacity-loading="capacityLoading"
        :refresh-capacity="refreshCapacity"
        :has-profile-url="hasProfileUrl"
        :build-synology-web-url="buildSynologyWebUrl"
        :get-library-view-model="getLibraryViewModel"
        @select-library="$emit('select-library', $event)"
        @create-library="openCreateLibrary"
        @remove-library="$emit('remove-library', $event)"
        @test-library="$emit('test-library', $event)"
        @update-library-flag="$emit('update-library-flag', $event)"
        @sync-path="$emit('sync-path', $event)"
        @set-default-library="$emit('set-default-library', $event)"
        @goto-profile="gotoProfile"
      />
    </section>

    <!-- 2. 群晖连接：折叠，摘要常驻 -->
    <section ref="profileSectionRef" class="storage-card">
      <header class="storage-card-head storage-card-head--toggle" role="button" tabindex="0" :aria-expanded="profileOpen" @click="profileOpen = !profileOpen" @keydown.enter.prevent="profileOpen = !profileOpen" @keydown.space.prevent="profileOpen = !profileOpen">
        <div class="storage-head-text">
          <h3 class="storage-card-title">群晖连接</h3>
          <span v-if="profileHost" class="storage-profile-host">{{ profileHost }}</span>
          <span v-else class="storage-profile-status is-warn">未配置</span>
          <template v-if="profileHost">
            <span class="storage-profile-status">{{ primaryProfileSummary.linkedCount || 0 }} 个远程库存</span>
            <span v-if="primaryProfileSummary.hasDeviceToken" class="storage-profile-status">已记住设备</span>
          </template>
        </div>
        <ChevronDown :size="16" :stroke-width="2.4" class="storage-chevron" :class="{ 'is-open': profileOpen }" />
      </header>
      <SynologyProfileCenter
        v-show="profileOpen"
        :profile="resolvedPrimaryProfile"
        :testing-profile-id="testingProfileId"
        @test-profile="$emit('test-profile', $event)"
        @update-profile-flag="$emit('update-profile-flag', $event)"
      />
    </section>

    <!-- 3. 默认目录 -->
    <section class="storage-card">
      <header class="storage-card-head">
        <h3 class="storage-card-title">默认目录</h3>
        <StatefulButton
          type="button"
          class="storage-size-refresh"
          unstyled
          :minimum-loading-ms="600"
          :success-hold="650"
          aria-label="刷新目录占用统计"
          title="刷新目录占用统计"
          :disabled="directorySizeLoading"
          @click="refreshDirectorySizes()"
        >
          <template #prefix="{ state, loading }">
            <StorageRefreshIcon :state="state" :loading="loading || directorySizeLoading" />
          </template>
          刷新统计
        </StatefulButton>
      </header>
      <div class="storage-fields-grid">
        <SettingsFieldCard v-for="item in visiblePathCards" :key="item.key" :label="item.label" :hint="item.tip">
          <div class="storage-path-control">
            <SettingsInput v-model="modelValue.storage[item.key]" :placeholder="item.placeholder" />
            <button v-if="item.browserKey" type="button" class="storage-directory-open" :aria-label="`打开${item.label}`" @click="openStorageDirectory(item)">
              <FolderOpen :size="15" :stroke-width="2.2" />
              管理
            </button>
            <span v-if="item.browserKey" class="storage-directory-size">{{ getDirectorySizeLabel(item) }}</span>
          </div>
        </SettingsFieldCard>
      </div>
    </section>

    <!-- 4. 容量与缓存 -->
    <section class="storage-card">
      <header class="storage-card-head">
        <h3 class="storage-card-title">容量与缓存</h3>
      </header>
      <div class="storage-fields-grid">
        <SettingsFieldCard label="剩余空间预警（GB）">
          <SettingsNumberStepper v-model="modelValue.storage.health_warning_free_gb" :min="0" :step="10" />
        </SettingsFieldCard>
        <SettingsFieldCard label="统计缓存秒数">
          <SettingsNumberStepper v-model="modelValue.storage.stats_cache_ttl_seconds" :min="30" :step="30" />
        </SettingsFieldCard>
      </div>
    </section>
  </div>
  <FolderContentsDialog
    :model-value="directoryDialogOpen"
    :folder-name="activeDirectoryLabel"
    :storage-directory-key="activeDirectoryKey"
    @update:model-value="directoryDialogOpen = $event"
    @mutated="refreshDirectorySizes"
  />
  <LibraryCreateDialog
    v-model:open="createOpen"
    :source="createSource"
    :libraries="libraries"
    @create="$emit('create-library', $event)"
  />
</template>

<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { ChevronDown, FolderOpen } from 'lucide-vue-next'
import StatefulButton from '../ui/stateful-button.vue'
import StorageRefreshIcon from './StorageRefreshIcon.vue'
import { storageDirectoryApi } from '../../api'
import LibraryInventoryPanel from './LibraryInventoryPanel.vue'
import LibraryCreateDialog from './LibraryCreateDialog.vue'
import FolderContentsDialog from '../library/FolderContentsDialog.vue'
import SynologyProfileCenter from './SynologyProfileCenter.vue'
import SettingsFieldCard from './SettingsFieldCard.vue'
import SettingsInput from './SettingsInput.vue'
import SettingsNumberStepper from './SettingsNumberStepper.vue'

const props = defineProps({
  modelValue: { type: Object, required: true },
  profiles: { type: Array, default: () => [] },
  libraries: { type: Array, default: () => [] },
  primaryProfile: { type: Object, default: null },
  getProfileSummary: { type: Function, required: true },
  getLibraryViewModel: { type: Function, required: true },
  selectedLibraryId: { type: String, default: '' },
  testingProfileId: { type: String, default: '' },
  testingLibraryId: { type: String, default: '' },
  capacityMap: { type: Object, default: () => ({}) },
  capacityLoading: { type: Boolean, default: false },
  refreshCapacity: { type: Function, required: true },
  buildSynologyWebUrl: { type: Function, required: true }
})

defineEmits([
  'select-library',
  'test-profile',
  'create-library',
  'remove-library',
  'test-library',
  'update-profile-flag',
  'update-library-flag',
  'sync-path',
  'set-default-library'
])

const pathCards = [
  { key: 'input_path', label: '待处理目录', placeholder: '例如 D:\\KikoeruManager\\Input', browserKey: 'input_path' },
  { key: 'temp_path', label: '临时目录', placeholder: '例如 D:\\KikoeruManager\\Temp', browserKey: 'temp_path' },
  { key: 'library_path', label: '主库存目录（旧版兼容）', placeholder: '例如 D:\\KikoeruManager\\Library', tip: '无本地库存时生效。', legacy: true },
  { key: 'processed_archives_path', label: '已处理压缩包目录', placeholder: '例如 D:\\KikoeruManager\\Processed', browserKey: 'processed_archives_path' },
  { key: 'existing_folders_path', label: '已有文件夹目录', placeholder: '例如 D:\\KikoeruManager\\Existing' },
  { key: 'asmr_subtitle_path', label: 'ASMR 字幕目录', placeholder: '例如 D:\\KikoeruManager\\Subtitles' }
]

const hasLocalLibrary = computed(() => props.libraries.some(item => item?.type !== 'synology_filestation'))
const visiblePathCards = computed(() => pathCards.filter(item => !item.legacy || !hasLocalLibrary.value))

const resolvedPrimaryProfile = computed(() => props.primaryProfile || props.profiles[0] || {
  id: 'synology-main',
  name: '主群晖连接',
  base_url: '',
  username: '',
  password: '',
  otp_code: '',
  device_name: '',
  device_id: '',
  enable_device_token: true,
  session_name: 'FileStation',
  timeout: 30,
  verify_ssl: true
})
const primaryProfileSummary = computed(() => props.getProfileSummary(resolvedPrimaryProfile.value, 1))
const hasProfileUrl = computed(() => Boolean(String(resolvedPrimaryProfile.value.base_url || '').trim()))
const hasRemoteLibrary = computed(() => props.libraries.some(item => item?.type === 'synology_filestation'))

const profileHost = computed(() => {
  const url = String(resolvedPrimaryProfile.value.base_url || '').trim()
  if (!url) return ''
  try { return new URL(url).host || url } catch { return url }
})

// 有群晖库存但没填地址时，自动展开连接卡
const profileOpen = ref(hasRemoteLibrary.value && !hasProfileUrl.value)
const profileSectionRef = ref(null)
const createOpen = ref(false)
const createSource = ref('local')
const directoryDialogOpen = ref(false)
const activeDirectoryKey = ref('')
const activeDirectoryLabel = ref('')
const directorySizeLoading = ref(false)
const directorySizeResults = ref({})
let directorySizeRequestId = 0
let directorySizeAbortController = null

onMounted(() => { void refreshDirectorySizes() })
onBeforeUnmount(() => {
  directorySizeRequestId += 1
  directorySizeAbortController?.abort()
})

async function refreshDirectorySizes(payload = null) {
  const requestId = ++directorySizeRequestId
  directorySizeAbortController?.abort()
  const controller = new AbortController()
  directorySizeAbortController = controller
  directorySizeLoading.value = true
  const next = { ...directorySizeResults.value }
  let success = true

  try {
    const requestedKey = payload?.storageDirectoryKey || ''
    for (const item of pathCards.filter(path => path.browserKey && (!requestedKey || path.browserKey === requestedKey))) {
      if (requestId !== directorySizeRequestId || controller.signal.aborted) return false
      const configuredPath = String(props.modelValue.storage?.[item.key] || '').trim()
      if (!configuredPath) {
        next[item.key] = { status: 'unconfigured' }
        continue
      }

      try {
        const data = await storageDirectoryApi.list(item.browserKey, '', { signal: controller.signal })
        if (requestId !== directorySizeRequestId || controller.signal.aborted) return false
        next[item.key] = {
          status: 'ready',
          size: data.directory_size,
          complete: data.directory_size_complete !== false,
          configuredPath: data.configured_path || '',
        }
      } catch (error) {
        if (controller.signal.aborted || error?.code === 'ERR_CANCELED') return false
        success = false
        next[item.key] = { status: 'error' }
      }
    }
    directorySizeResults.value = next
    return success
  } finally {
    if (requestId === directorySizeRequestId) {
      directorySizeAbortController = null
      directorySizeLoading.value = false
    }
  }
}

function getDirectorySizeLabel(item) {
  const currentPath = String(props.modelValue.storage?.[item.key] || '').trim()
  if (!currentPath) return '未配置'
  const result = directorySizeResults.value[item.key]
  if (!result || result.status === 'loading') return '统计中'
  if (result.status === 'unconfigured') return '未配置'
  if (result.status === 'error') return '无法统计'
  if (normalizePath(result.configuredPath) !== normalizePath(currentPath)) return '保存后刷新'
  if (!result.complete || result.size == null) return '统计不完整'
  return `占用 ${formatDirectorySize(result.size)}`
}

function normalizePath(value) {
  return String(value || '').trim().replace(/[\\/]+/g, '/').replace(/\/$/, '')
}

function formatDirectorySize(value) {
  let size = Math.max(0, Number(value) || 0)
  const units = ['B', 'KB', 'MB', 'GB', 'TB', 'PB']
  let unit = 0
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024
    unit += 1
  }
  return `${size.toLocaleString('zh-CN', { maximumFractionDigits: unit ? 2 : 0 })} ${units[unit]}`
}

function openCreateLibrary(type) {
  createSource.value = type
  createOpen.value = true
}

function openStorageDirectory(item) {
  activeDirectoryKey.value = item.browserKey
  activeDirectoryLabel.value = item.label
  directoryDialogOpen.value = true
}

watch([hasRemoteLibrary, hasProfileUrl], ([remote, url]) => {
  if (remote && !url) profileOpen.value = true
})

function gotoProfile() {
  profileOpen.value = true
  nextTick(() => profileSectionRef.value?.scrollIntoView?.({ block: 'nearest', behavior: 'smooth' }))
}
</script>

<style scoped>
.storage-stack {
  display: flex;
  flex-direction: column;
  gap: 18px;
}

.storage-card + .storage-card {
  padding-top: 16px;
  border-top: 1px solid var(--set-border-soft);
}

.storage-card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 14px;
}

.storage-card-head--toggle {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  cursor: pointer;
  outline: none;
}

.storage-card-head--toggle:focus,
.storage-card-head--toggle:focus-visible { outline: none; box-shadow: none; }
.storage-card-head--toggle[aria-expanded='false'] { margin-bottom: 0; }

.storage-chevron {
  flex: 0 0 auto;
  color: var(--set-text-muted, #64748b);
  transition: transform 0.3s cubic-bezier(0.34, 1.56, 0.64, 1);
}

.storage-chevron.is-open { transform: rotate(180deg); }

.storage-card-title {
  margin: 0;
  color: var(--set-text-strong, #1d1d1f);
  font-size: 14px;
  font-weight: 600;
}

.storage-head-text {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 10px;
  min-width: 0;
}

.storage-profile-host {
  color: var(--set-text-muted);
  font-size: 12px;
  overflow-wrap: anywhere;
}

.storage-profile-status {
  padding: 1px 7px;
  border: 1px solid var(--set-border);
  border-radius: 999px;
  color: var(--set-text-muted);
  font-size: 11px;
  white-space: nowrap;
}

.storage-profile-status.is-warn {
  border-color: var(--set-warning-border);
  color: var(--set-warning-text);
}

.storage-fields-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px 18px;
  align-items: start;
}

.storage-path-control { display: flex; align-items: center; gap: 8px; min-width: 0; }
.storage-path-control > :first-child { flex: 1 1 auto; min-width: 0; }
.storage-directory-size { flex: 0 0 auto; color: var(--set-text-muted); font-size: 11px; white-space: nowrap; font-variant-numeric: tabular-nums; }
.storage-size-refresh {
  display: inline-flex; align-items: center; gap: 6px; flex: 0 0 auto; padding: 5px 8px;
  border: 1px solid var(--set-border); border-radius: 7px; color: var(--set-text-muted);
  background: transparent; font-size: 11px; cursor: pointer;
  transition: all 0.3s cubic-bezier(0.34, 1.56, 0.64, 1);
}
.storage-size-refresh:hover:not(:disabled) { color: var(--set-text-strong); background: var(--set-surface-hover); transform: translateY(-2px) scale(1.02); }
.storage-size-refresh:active:not(:disabled) { transform: scale(0.96); }
.storage-size-refresh:disabled { cursor: wait; opacity: 0.65; }
.storage-directory-open {
  display: inline-flex; align-items: center; justify-content: center; gap: 6px; flex: 0 0 auto;
  min-height: 34px; padding: 0 10px; border: 1px solid var(--set-border); border-radius: 8px;
  color: var(--set-text-strong); background: var(--set-surface); font-size: 12px; font-weight: 600;
  cursor: pointer; transition: all 0.3s cubic-bezier(0.34, 1.56, 0.64, 1);
}
.storage-directory-open:hover { background: var(--set-surface-hover); transform: translateY(-2px) scale(1.02); }
.storage-directory-open:active { transform: scale(0.96); }

@media (max-width: 960px) {
  .storage-fields-grid { grid-template-columns: 1fr; }
}
</style>
