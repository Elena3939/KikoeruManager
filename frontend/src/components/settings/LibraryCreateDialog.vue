<template>
  <el-dialog
    :model-value="open"
    :show-close="false"
    class="mobile-full-dialog library-create-dialog"
    width="min(640px, calc(100vw - 24px))"
    :close-on-click-modal="false"
    @update:model-value="emit('update:open', $event)"
  >
    <template #header>
      <div class="create-header">
        <div class="create-title-mark"><FolderPlus :size="17" /></div>
        <h2>{{ remote ? '添加群晖库存' : '添加本地库存' }}</h2>
        <button class="header-close" type="button" aria-label="关闭" @click="emit('update:open', false)">
          <X :size="17" />
        </button>
      </div>
    </template>
    <div class="create-library">
      <SettingsFieldCard label="库存名称">
        <SettingsInput v-model="name" aria-label="库存名称" :placeholder="suggestedName || '按所选目录命名'" />
      </SettingsFieldCard>
      <div class="directory-picker" :class="{ 'is-native-local': nativeLocal }">
        <div class="directory-label">
          <span>库存目录</span>
          <span v-if="platform" class="source-label">{{ platformLabel }}</span>
        </div>
        <div v-if="nativeLocal" class="directory-bar">
          <SettingsInput :model-value="address" mono readonly aria-label="所选目录" placeholder="选择本机文件夹" />
          <StatefulButton unstyled class="select-folder-button" :disabled="busy" :success-hold="0" :show-default-icons="false" @click="chooseNativeFolder">
            <FolderOpen :size="16" />
            选择文件夹
          </StatefulButton>
        </div>
        <div v-else class="directory-bar">
          <SettingsInput v-model="address" mono :readonly="busy" aria-label="目录路径" :placeholder="pathPlaceholder" @keydown.enter.prevent="goToAddress" />
          <button class="path-go-button" type="button" :disabled="busy || !address || (!pathEdited && !error)" @click="goToAddress">
            前往
          </button>
        </div>
        <div v-if="!nativeLocal" class="directory-list" :aria-busy="loading">
          <p v-if="loading && !folders.length" class="directory-message" role="status">正在读取目录…</p>
          <p v-else-if="platform === 'linux' && !location?.path && !folders.length" class="directory-message" role="status">未检测到持久化挂载，请先配置 Docker 卷</p>
          <div v-else-if="error && !location" class="directory-failure" role="alert">
            <TriangleAlert :size="18" />
            <span>{{ error }}</span>
            <StatefulButton unstyled class="directory-retry" :disabled="busy" :success-hold="0" @click="browse('')">
              <RefreshCw :size="14" />
              重试
            </StatefulButton>
          </div>
          <div v-else>
            <div v-if="platform === 'linux' && location?.path" class="directory-navigation">
              <button v-if="location.parent" class="directory-nav-row" type="button" :disabled="busy" @click="browse(location.parent)">
                <ArrowUp :size="16" />
                <span>上级目录</span>
              </button>
              <button v-else class="directory-nav-row" type="button" :disabled="busy" @click="browse('')">
                <HardDrive :size="16" />
                <span>目录起点</span>
              </button>
            </div>
            <p v-if="!folders.length && !error && location && !canLoadMore" class="directory-message">没有子目录</p>
            <button v-for="folder in folders" :key="folder.path" type="button" class="directory-row" :disabled="busy" @click="browse(folder.path)">
              <component :is="platform === 'windows' && !location.path ? HardDrive : Folder" :size="17" />
              <span :title="folder.path">{{ folder.name }}</span>
              <ChevronRight :size="15" />
            </button>
            <StatefulButton v-if="canLoadMore" unstyled class="directory-more" :disabled="busy" :success-hold="0" @click="browse(location.path, location.next_offset)">
              加载更多
            </StatefulButton>
          </div>
        </div>
        <p v-if="error && location" class="directory-error" role="alert">{{ error }}</p>
      </div>
    </div>
    <template #footer>
      <div class="create-footer">
        <button class="picker-cancel" type="button" @click="emit('update:open', false)">取消</button>
        <StatefulButton class="create-submit" :disabled="busy || pathEdited || !location?.selectable" size="sm" :success-hold="0" @click="confirm">
          <FolderPlus :size="16" />
          添加库存
        </StatefulButton>
      </div>
    </template>
  </el-dialog>
</template>

<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ArrowUp, ChevronRight, Folder, FolderOpen, FolderPlus, HardDrive, RefreshCw, TriangleAlert, X } from 'lucide-vue-next'
import { libraryApi } from '../../api'
import StatefulButton from '../ui/stateful-button.vue'
import SettingsFieldCard from './SettingsFieldCard.vue'
import SettingsInput from './SettingsInput.vue'

const props = defineProps({
  open: Boolean,
  source: { type: String, required: true },
  libraries: { type: Array, default: () => [] },
})
const emit = defineEmits(['update:open', 'create'])

const location = ref(null)
const folders = ref([])
const address = ref('')
const name = ref('')
const error = ref('')
const loading = ref(false)
const validating = ref(false)
let activeRequest

const remote = computed(() => props.source === 'synology_filestation')
const platform = computed(() => location.value?.platform)
const nativeLocal = computed(() => !remote.value && platform.value === 'windows')
const platformLabel = computed(() => ({ windows: 'Windows 本机', linux: 'Linux · Docker 卷', synology: '群晖共享' })[platform.value])
const pathPlaceholder = computed(() => remote.value ? '/ASMR' : platform.value === 'windows' ? 'D:\\Library' : platform.value === 'linux' ? '/library' : '输入绝对路径')
const pathEdited = computed(() => address.value !== (location.value?.path || ''))
const busy = computed(() => loading.value || validating.value)
const canLoadMore = computed(() => location.value?.next_offset != null)
const suggestedName = computed(() => {
  if (!location.value?.selectable) return ''
  const parts = location.value.path.split(platform.value === 'windows' ? /[\\/]/ : '/').filter(Boolean)
  return parts.at(-1)?.replace(/:$/, '') || ''
})

function cancelRequest() {
  activeRequest?.abort()
  activeRequest = undefined
  loading.value = false
  validating.value = false
}

function errorMessage(cause) {
  const detail = cause.response?.data?.detail
  if (cause.response?.status === 404 && !detail) return '目录接口未就绪，请重启后端'
  return typeof detail === 'string' ? detail : (cause.message || '无法读取目录')
}

async function browse(path, offset = 0) {
  if (busy.value) return false
  const controller = new AbortController()
  activeRequest = controller
  loading.value = true
  error.value = ''
  try {
    const result = await libraryApi.setupFolders({ source: props.source, path, offset }, { signal: controller.signal })
    if (activeRequest !== controller) return false
    location.value = result
    folders.value = offset ? [...folders.value, ...result.folders] : result.folders
    address.value = result.path
    return true
  } catch (cause) {
    if (activeRequest === controller) error.value = errorMessage(cause)
    return false
  } finally {
    if (activeRequest === controller) {
      activeRequest = undefined
      loading.value = false
    }
  }
}

function goToAddress() {
  if (!address.value || (!pathEdited.value && !error.value)) return false
  return browse(address.value)
}

async function chooseNativeFolder() {
  if (busy.value) return false
  const controller = new AbortController()
  activeRequest = controller
  validating.value = true
  error.value = ''
  try {
    const result = await libraryApi.pickSetupFolder({ signal: controller.signal })
    if (activeRequest !== controller) return false
    if (result.cancelled) return true
    location.value = result
    address.value = result.path
    return true
  } catch (cause) {
    if (activeRequest === controller) error.value = errorMessage(cause)
    return false
  } finally {
    if (activeRequest === controller) {
      activeRequest = undefined
      validating.value = false
    }
  }
}

function pathKey(path, targetPlatform) {
  if (targetPlatform === 'windows') {
    return path.replaceAll('/', '\\').replace(/\\+$/, '').toLowerCase()
  }
  return path.replace(/\/+$/, '')
}

async function confirm() {
  if (busy.value || pathEdited.value || !location.value?.selectable) return false
  const controller = new AbortController()
  activeRequest = controller
  validating.value = true
  error.value = ''
  try {
    const { path, platform: targetPlatform } = await libraryApi.setupFolders({
      source: props.source, path: location.value.path, select: true,
    }, { signal: controller.signal })
    if (activeRequest !== controller) return false
    const isDuplicate = props.libraries.some((library) => {
      if (library.type !== props.source) return false
      const existingPath = (remote.value ? library.synology?.root_path || library.path : library.path) || ''
      return pathKey(existingPath, targetPlatform) === pathKey(path, targetPlatform)
    })
    if (isDuplicate) {
      error.value = '这个目录已经添加为库存'
      return false
    }
    emit('create', { type: props.source, path, name: name.value.trim() || suggestedName.value })
    emit('update:open', false)
    return true
  } catch (cause) {
    if (activeRequest === controller) error.value = errorMessage(cause)
    return false
  } finally {
    if (activeRequest === controller) {
      activeRequest = undefined
      validating.value = false
    }
  }
}

watch(() => [props.open, props.source], ([open]) => {
  cancelRequest()
  if (!open) return
  location.value = null
  folders.value = []
  address.value = ''
  name.value = ''
  error.value = ''
  void browse('')
}, { immediate: true })
onBeforeUnmount(cancelRequest)
</script>

<style scoped>
.library-create-dialog {
  --set-surface: #fff;
  --set-surface-soft: #f8fafc;
  --set-text-strong: #111827;
  --set-text-muted: #64748b;
  --set-border: rgba(15, 23, 42, 0.12);
  --set-primary-bg: #1f2937;
  --set-primary-bg-hover: #111827;
  --set-primary-text: #fff;
  --set-accent-soft: rgba(15, 23, 42, 0.06);
  --set-warning-text: #b45309;
}
:global(html.kikoerumanager-dark .library-create-dialog) {
  --set-surface: #151515;
  --set-surface-soft: #1b1b1d;
  --set-text-strong: #f5f5f5;
  --set-text-muted: #a1a1aa;
  --set-border: rgba(255, 255, 255, 0.11);
  --set-primary-bg: #2b2c30;
  --set-primary-bg-hover: #333438;
  --set-primary-text: #f5f5f5;
  --set-accent-soft: rgba(255, 255, 255, 0.08);
  --set-warning-text: #fbbf24;
}
.create-library { display: flex; flex-direction: column; gap: 16px; }
.create-header { display: flex; align-items: center; gap: 10px; }
.create-header h2 { flex: 1; min-width: 0; margin: 0; color: var(--set-text-strong); font-size: 16px; font-weight: 700; }
.create-title-mark { display: grid; place-items: center; width: 30px; height: 30px; border: 1px solid var(--set-border); border-radius: 8px; color: var(--set-text-strong); background: var(--set-surface-soft); }
.header-close { display: grid; place-items: center; width: 30px; height: 30px; border: 0; border-radius: 7px; color: var(--set-text-muted); background: transparent; cursor: pointer; transition: color 0.16s ease, background-color 0.16s ease; }
.header-close:hover { color: var(--set-text-strong); background: var(--set-surface-soft); }
.header-close:active { background: var(--set-accent-soft); }
.create-library, .directory-picker { width: 100%; min-width: 0; }
.directory-picker { display: grid; gap: 8px; }
.directory-label, .directory-bar, .create-footer { display: flex; align-items: center; gap: 8px; }
.directory-label { justify-content: space-between; font-size: 12px; font-weight: 600; color: var(--set-text-strong); }
.source-label { color: var(--set-text-muted); font-size: 11px; font-weight: 500; }
.directory-bar > input { flex: 1 1 auto; min-width: 0; }
.select-folder-button, .path-go-button {
  display: inline-flex; align-items: center; justify-content: center; gap: 7px; flex: 0 0 auto;
  min-height: 34px; padding: 0 12px; border: 1px solid var(--set-border);
  border-radius: 8px; color: var(--set-text-strong); white-space: nowrap;
}
.select-folder-button { min-width: 128px; }
.path-go-button { background: transparent; }
.directory-list {
  box-sizing: border-box; width: 100%; min-width: 0;
  height: min(280px, 38dvh); min-height: 110px; overflow-y: auto; overflow-x: hidden;
  border: 1px solid var(--set-border); border-radius: 8px; padding: 4px;
  background: var(--set-surface-soft);
  scrollbar-width: thin;
}
.directory-row {
  box-sizing: border-box; min-width: 0; max-width: 100%;
  display: grid; grid-template-columns: 18px minmax(0, 1fr) 16px; align-items: center;
  gap: 8px; width: 100%; min-height: 36px; padding: 4px 10px; border-radius: 6px;
  text-align: left; color: var(--set-text-strong);
}
.directory-row > span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.directory-row > svg { color: var(--set-text-muted); }
.directory-navigation { margin-bottom: 4px; padding-bottom: 4px; border-bottom: 1px solid var(--set-border); }
.directory-nav-row {
  box-sizing: border-box; display: flex; align-items: center; gap: 8px; width: 100%; min-height: 34px;
  padding: 4px 10px; border: 0; border-radius: 6px; color: var(--set-text-muted); background: transparent;
  text-align: left; font-size: 12px; font-weight: 600;
  transition: background-color 0.16s ease, color 0.16s ease;
}
.directory-nav-row:hover:not(:disabled), .directory-row:hover:not(:disabled) {
  color: var(--set-text-strong); background: var(--set-accent-soft);
}
.directory-row { transition: background-color 0.16s ease, color 0.16s ease; }
.directory-row:active:not(:disabled), .directory-nav-row:active:not(:disabled) { background: var(--set-border); }
.directory-row:hover:not(:disabled) { transform: none; }
.directory-row:hover:not(:disabled) > svg:first-child { transform: none; }
.picker-cancel, .directory-more {
  display: inline-flex; align-items: center; justify-content: center; flex: 0 0 auto;
  min-height: 34px; padding: 0 10px; border: 1px solid var(--set-border);
  border-radius: 8px; color: var(--set-text-strong);
}
.directory-more { margin: 4px; }
.directory-message { margin: 12px 8px; color: var(--set-text-muted); }
.directory-failure { display: flex; align-items: center; justify-content: center; flex-wrap: wrap; gap: 10px; min-height: 100%; padding: 18px; color: var(--set-warning-text); text-align: center; }
.directory-failure > span { max-width: 100%; overflow-wrap: anywhere; font-size: 12px; line-height: 1.5; }
.directory-retry { display: inline-flex; align-items: center; justify-content: center; gap: 6px; min-height: 32px; padding: 0 10px; border: 1px solid var(--set-border); border-radius: 7px; color: var(--set-text-strong); background: var(--set-surface); font-size: 12px; }
.directory-error { margin: 0; overflow-wrap: anywhere; color: var(--set-warning-text); }
.create-footer { justify-content: flex-end; }
.create-footer :deep(.create-submit), .create-footer :deep(.stateful-button) {
  min-width: 104px; min-height: 34px; height: 34px; padding: 0 12px; border: 1px solid var(--set-border);
  border-radius: 8px; background: var(--set-primary-bg); color: var(--set-primary-text); box-shadow: none;
  font-size: 12px; font-weight: 650;
}
.create-footer :deep(.create-submit:hover:not(:disabled)) { background: var(--set-primary-bg-hover); }
.create-footer :deep(.create-submit:disabled) {
  background: var(--set-surface-soft); color: var(--set-text-muted);
  cursor: not-allowed; pointer-events: auto; transform: none; translate: none; scale: none;
}
.create-library button, .create-footer button {
  cursor: pointer;
}
.create-library button:not(.directory-row):not(.directory-nav-row), .create-footer button {
  transition: all 0.3s cubic-bezier(0.34, 1.56, 0.64, 1);
}
.create-library button:not(.directory-row):not(.directory-nav-row):not(:disabled):hover, .picker-cancel:hover {
  background: var(--set-accent-soft); transform: translateY(-2px) scale(1.02);
}
.create-library button:not(.directory-row):not(.directory-nav-row):not(:disabled):active, .picker-cancel:active { transform: scale(0.96); }
.create-library button:disabled { opacity: 0.5; cursor: not-allowed; }
.create-library button:not(.directory-row):not(.directory-nav-row) svg { transition: transform 0.3s cubic-bezier(0.34, 1.56, 0.64, 1); }
.create-library button:not(.directory-row):not(.directory-nav-row):not(:disabled):hover svg:first-child { transform: rotate(-6deg); }
:deep(.el-dialog__body) { box-sizing: border-box; min-width: 0; overflow-x: hidden; }
:deep(.el-dialog__header) { padding: 18px 20px 12px; margin-right: 0; }
:deep(.el-dialog__footer) { padding: 12px 20px 18px; }
:deep(.el-dialog) { border-radius: 12px; overflow: hidden; }
:deep(.directory-list::-webkit-scrollbar:horizontal) { height: 0; display: none; }
</style>
