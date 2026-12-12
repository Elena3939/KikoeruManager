<template>
  <div class="lib-list">
    <header class="lib-toolbar">
      <div class="lib-title-line">
        <h3 id="storage-inventory-title" class="lib-heading">库存</h3>
        <span class="lib-count" :aria-label="`共 ${rows.length} 个库存`">{{ rows.length }}</span>
      </div>
      <div class="lib-toolbar-actions">
        <StatefulButton type="button" class="lib-ghost-btn" unstyled :minimum-loading-ms="600" :success-hold="650" :disabled="capacityLoading" @click="refreshCapacity()">
          <template #prefix="{ state, loading }">
            <StorageRefreshIcon :state="state" :loading="loading || capacityLoading" />
          </template>
          刷新容量
        </StatefulButton>
        <button type="button" class="lib-ghost-btn" @click="$emit('create-library', 'local')">
          <FolderPlus :size="14" :stroke-width="2.4" />
          添加本地库存
        </button>
        <button type="button" class="lib-ghost-btn" @click="$emit('create-library', 'synology_filestation')">
          <Server :size="14" :stroke-width="2.4" />
          添加群晖库存
        </button>
      </div>
    </header>

    <div v-if="notice" class="lib-notice" :class="notice.tone">
      <span>{{ notice.text }}</span>
      <button v-if="notice.action" type="button" class="lib-ghost-btn" @click="$emit('goto-profile')">{{ notice.action }}</button>
    </div>

    <div v-for="row in rows" :key="row.id" :ref="el => setRowRef(row.id, el)" class="lib-row" :class="{ 'is-open': row.open, 'is-disabled': !row.enabled }">
      <div class="lib-row-head" role="button" tabindex="0" :aria-expanded="row.open" @click="toggle(row.id)" @keydown.enter.prevent="toggle(row.id)" @keydown.space.prevent="toggle(row.id)">
        <span class="lib-type-icon" :class="row.isRemote ? 'is-remote' : 'is-local'">
          <component :is="row.isRemote ? Server : HardDrive" :size="16" :stroke-width="2.3" />
        </span>
        <div class="lib-main">
          <div class="lib-title-line">
            <span class="lib-name">{{ row.name || row.id }}</span>
            <span v-if="row.isDefaultBrowse" class="lib-badge is-info">默认浏览</span>
            <span v-if="row.isDefaultExtract" class="lib-badge is-info">默认解压</span>
            <span v-if="!row.enabled" class="lib-badge is-muted">已停用</span>
            <span v-if="!row.writable" class="lib-badge is-muted">只读</span>
            <span v-if="row.problem" class="lib-badge is-warn">{{ row.problem }}</span>
          </div>
          <div class="lib-path">{{ row.pathText }}</div>
          <div v-if="row.capacity" class="lib-capacity">
            <div class="lib-bar" :class="row.capacity.level"><span :style="{ width: row.capacity.percent + '%' }" /></div>
            <span class="lib-capacity-text">已用 {{ row.capacity.usedText }} / {{ row.capacity.totalText }}（{{ row.capacity.percentText }}）· 剩余 {{ row.capacity.freeText }}</span>
            <span class="lib-capacity-scope">{{ row.capacity.scope }}</span>
          </div>
          <div v-else class="lib-capacity-empty" :class="{ 'is-warn': row.capacityFailed }">{{ row.capacityHint }}</div>
        </div>
        <div class="lib-row-actions" @click.stop>
          <button
            type="button"
            class="lib-icon-btn"
            :title="row.missingProfile ? '请先配置群晖连接' : testingLibraryId === row.id ? '正在测试目录访问…' : '测试目录访问'"
            :aria-label="`测试目录访问：${row.name || row.id}`"
            :aria-busy="testingLibraryId === row.id"
            :disabled="testingLibraryId === row.id || row.missingProfile"
            @click="$emit('test-library', row.raw)"
          >
            <LoaderCircle v-if="testingLibraryId === row.id" :size="17" :stroke-width="2" class="lib-spin" />
            <FolderSearch v-else :size="17" :stroke-width="2" />
          </button>
          <SettingsSwitch :model-value="row.enabled" @update:model-value="emitFlag(row.id, 'enabled', $event)" />
        </div>
        <ChevronDown :size="16" :stroke-width="2.4" class="lib-chevron" />
      </div>

      <div v-if="row.open" class="lib-editor">
        <div class="lib-grid two">
          <SettingsFieldCard label="库存名称">
            <SettingsInput v-model="row.raw.name" placeholder="显示名称" />
          </SettingsFieldCard>
          <SettingsFieldCard label="库存 ID">
            <SettingsInput :model-value="row.id" readonly mono />
          </SettingsFieldCard>
        </div>

        <div class="lib-grid two">
          <SettingsFieldCard v-if="!row.isRemote" label="本地库存路径">
            <SettingsInput v-model="row.raw.path" placeholder="例如 D:\KikoeruManager\Library" />
          </SettingsFieldCard>
          <SettingsFieldCard v-else label="群晖共享目录">
            <SettingsInput v-model="row.raw.synology.root_path" placeholder="/ASMR" @input="$emit('sync-path', row.raw)" />
          </SettingsFieldCard>
          <SettingsFieldCard label="浏览起始路径">
            <SettingsInput v-model="row.raw.browse_path" placeholder="留空则从库存路径开始" />
          </SettingsFieldCard>
        </div>

        <SettingsFieldCard label="说明">
          <SettingsInput v-model="row.raw.description" placeholder="可选说明" />
        </SettingsFieldCard>

        <div v-if="row.isRemote" class="lib-remote-tip">
          {{ row.profileName || '群晖未配置' }}
          <a v-if="webUrl(row.raw)" class="lib-link" :href="webUrl(row.raw)" target="_blank" rel="noopener">打开群晖目录</a>
        </div>

        <SettingsToggleRow
          :model-value="row.writable"
          title="允许写入"
          @update:model-value="emitFlag(row.id, 'writable', $event)"
        />

        <div class="lib-editor-actions">
          <button type="button" class="lib-ghost-btn" :disabled="row.isDefaultBrowse || !row.enabled" @click="$emit('set-default-library', { kind: 'browse', libraryId: row.id })">
            <Star :size="14" :stroke-width="2.4" />
            设为默认浏览库存
          </button>
          <button type="button" class="lib-ghost-btn" :disabled="row.isDefaultExtract || !row.enabled || !row.writable" @click="$emit('set-default-library', { kind: 'extract', libraryId: row.id })">
            <PackageOpen :size="14" :stroke-width="2.4" />
            设为默认解压库存
          </button>
          <span class="lib-spacer" />
          <button type="button" class="lib-ghost-btn is-danger" @click="confirmRemove(row)">
            <Trash2 :size="14" :stroke-width="2.4" />
            删除库存
          </button>
        </div>
      </div>
    </div>

    <AppEmptyState v-if="!rows.length" description="还没有库存" size="default" />
  </div>
</template>

<script setup>
import { computed, nextTick } from 'vue'
import { ChevronDown, FolderPlus, FolderSearch, HardDrive, LoaderCircle, PackageOpen, Server, Star, Trash2 } from 'lucide-vue-next'
import StatefulButton from '../ui/stateful-button.vue'
import StorageRefreshIcon from './StorageRefreshIcon.vue'
import AppEmptyState from '../common/AppEmptyState.vue'
import SettingsFieldCard from './SettingsFieldCard.vue'
import SettingsInput from './SettingsInput.vue'
import SettingsSwitch from './SettingsSwitch.vue'
import SettingsToggleRow from './SettingsToggleRow.vue'
import { showSystemConfirm } from '../../composables/useSystemPrompt'

const props = defineProps({
  libraries: { type: Array, default: () => [] },
  selectedLibraryId: { type: String, default: '' },
  testingLibraryId: { type: String, default: '' },
  defaultLibraryId: { type: String, default: '' },
  defaultExtractLibraryId: { type: String, default: '' },
  capacityMap: { type: Object, default: () => ({}) },
  capacityLoading: { type: Boolean, default: false },
  refreshCapacity: { type: Function, required: true },
  hasProfileUrl: { type: Boolean, default: true },
  buildSynologyWebUrl: { type: Function, required: true },
  getLibraryViewModel: { type: Function, required: true }
})

const emit = defineEmits([
  'select-library',
  'create-library',
  'remove-library',
  'test-library',
  'update-library-flag',
  'sync-path',
  'set-default-library',
  'goto-profile'
])

const rowRefs = new Map()
function setRowRef(id, el) {
  if (el) rowRefs.set(id, el)
  else rowRefs.delete(id)
}

// 容量单位自适应：B / KB / MB / GB / TB / PB
function formatBytes(value) {
  const size = Number(value)
  if (!Number.isFinite(size) || size < 0) return '-'
  const units = ['B', 'KB', 'MB', 'GB', 'TB', 'PB']
  let n = size
  let i = 0
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i += 1 }
  return `${n >= 100 || i === 0 ? n.toFixed(0) : n.toFixed(2)} ${units[i]}`
}

function buildCapacity(info, isRemote) {
  const total = Number(info?.total_size_bytes || 0)
  if (!(total > 0)) return null
  const free = Math.min(Math.max(Number(info.free_size_bytes || 0), 0), total)
  const used = Number.isFinite(Number(info.used_size_bytes)) && info.used_size_bytes !== undefined
    ? Math.min(Math.max(Number(info.used_size_bytes), 0), total)
    : total - free
  const percent = Math.min(100, Math.round((used / total) * 1000) / 10)
  const mount = String(info.mount_point || '').trim()
  const scope = isRemote
    ? `群晖卷 · 共享 /${String(info.share_name || '').replace(/^\/+/, '')}`
    : (mount ? (/^[A-Za-z]:/.test(mount) ? `磁盘 ${mount}` : `挂载卷 ${mount}`) : '所在磁盘')
  return {
    usedText: formatBytes(used),
    totalText: formatBytes(total),
    freeText: formatBytes(free),
    percent,
    percentText: `${percent}%`,
    level: percent >= 90 ? 'is-danger' : percent >= 75 ? 'is-warn' : 'is-ok',
    scope
  }
}

const rows = computed(() => props.libraries.map((library, index) => {
  const view = props.getLibraryViewModel(library, index + 1)
  const info = props.capacityMap[library.id]
  const capacityFailed = Boolean(info?.error)
  const isRemote = view.isRemote
  const pathText = isRemote ? (view.effectiveSynology?.root_path || '/') : (library.path || '')
  let problem = ''
  if (isRemote && view.missingProfile) problem = '未连接'
  else if (!pathText) problem = '未填路径'
  let capacityHint = '容量未获取'
  if (capacityFailed) capacityHint = `容量获取失败：${info.error}`
  else if (props.capacityLoading) capacityHint = '正在读取容量…'
  else if (problem) capacityHint = '配置完成后显示容量'
  return {
    id: library.id,
    raw: library,
    name: library.name,
    enabled: library.enabled !== false,
    writable: library.writable !== false,
    isRemote,
    pathText: pathText || '未设置路径',
    profileName: view.profileName,
    missingProfile: Boolean(isRemote && view.missingProfile),
    problem,
    open: props.selectedLibraryId === library.id,
    isDefaultBrowse: props.defaultLibraryId === library.id,
    isDefaultExtract: props.defaultExtractLibraryId === library.id,
    capacity: info && !capacityFailed ? buildCapacity(info, isRemote) : null,
    capacityFailed,
    capacityHint
  }
}))

const notice = computed(() => {
  if (!rows.value.length) return null
  if (!rows.value.some(row => row.enabled)) return { tone: 'is-warn', text: '当前没有启用的库存，库存页将无法浏览。' }
  if (rows.value.some(row => row.isRemote) && !props.hasProfileUrl) {
    return { tone: 'is-warn', text: '存在群晖库存，但还没填写群晖连接地址。', action: '去配置连接' }
  }
  return null
})

function webUrl(library) {
  return props.buildSynologyWebUrl(library)
}

function toggle(id) {
  emit('select-library', props.selectedLibraryId === id ? '' : id)
  nextTick(() => {
    if (props.selectedLibraryId === id) rowRefs.get(id)?.scrollIntoView?.({ block: 'nearest', behavior: 'smooth' })
  })
}

function emitFlag(libraryId, key, value) {
  emit('update-library-flag', { libraryId, key, value })
}

async function confirmRemove(row) {
  try {
    await showSystemConfirm({
      title: '删除库存',
      message: `确定删除「${row.name || row.id}」吗？只会移除这条配置，不会删除磁盘上的文件。`,
      confirmText: '删除',
      cancelText: '取消',
      tone: 'danger'
    })
  } catch {
    return
  }
  const index = props.libraries.findIndex(item => item.id === row.id)
  if (index !== -1) emit('remove-library', index)
}

defineExpose({ rowRefs })
</script>

<style scoped>
.lib-list { display: flex; flex-direction: column; gap: 10px; }

.lib-toolbar { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
.lib-toolbar-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.lib-heading { margin: 0; color: var(--set-text-strong); font-size: 14px; font-weight: 600; }
.lib-count {
  display: inline-grid; place-items: center; min-width: 22px; padding: 1px 6px;
  border: 1px solid var(--set-border); border-radius: 999px; color: var(--set-text-muted);
  font-size: 11px; font-variant-numeric: tabular-nums;
}

.lib-notice {
  display: flex; align-items: center; justify-content: space-between; gap: 12px;
  padding: 9px 12px; border-radius: 10px; font-size: 12px; line-height: 1.5;
  border: 1px solid var(--set-warning-border); background: var(--set-warning-bg); color: var(--set-warning-text);
}

.lib-row {
  border: 1px solid var(--set-border); border-radius: 12px; background: var(--set-surface);
  transition: border-color 0.2s ease, background 0.2s ease;
}
.lib-row:hover { border-color: var(--set-border-strong); }
.lib-row.is-open { border-color: var(--set-border-strong); background: var(--set-surface-soft); }
.lib-row.is-disabled .lib-main { opacity: 0.6; }

.lib-row-head {
  display: flex; align-items: center; gap: 12px; padding: 12px 14px; cursor: pointer; outline: none; border-radius: 12px;
}
.lib-row-head:hover { background: var(--set-surface-hover); }
.lib-row-head:focus, .lib-row-head:focus-visible { outline: none; box-shadow: none; }

.lib-type-icon {
  flex: 0 0 auto; display: inline-flex; align-items: center; justify-content: center;
  width: 32px; height: 32px; border-radius: 9px; border: 1px solid var(--set-tag-info-border);
  background: var(--set-tag-info-bg); color: var(--set-tag-info-text);
}
.lib-type-icon.is-local { border-color: var(--set-tag-local-border); background: var(--set-tag-local-bg); color: var(--set-tag-local-text); }
.lib-type-icon.is-remote { border-color: var(--set-tag-remote-border); background: var(--set-tag-remote-bg); color: var(--set-tag-remote-text); }

.lib-main { flex: 1 1 auto; min-width: 0; display: flex; flex-direction: column; gap: 4px; }
.lib-title-line { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.lib-name { color: var(--set-text-strong); font-size: 13.5px; font-weight: 600; }
.lib-path { color: var(--set-text-muted); font-size: 11.5px; word-break: break-all; }

.lib-badge {
  display: inline-flex; align-items: center; height: 20px; padding: 0 8px; border-radius: 999px;
  font-size: 11px; font-weight: 600; border: 1px solid var(--set-tag-info-border);
  background: var(--set-tag-info-bg); color: var(--set-tag-info-text);
}
.lib-badge.is-muted { border-color: var(--set-border); background: var(--set-surface-muted); color: var(--set-text-muted); }
.lib-badge.is-warn { border-color: var(--set-warning-border); background: var(--set-warning-bg); color: var(--set-warning-text); }

.lib-capacity { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin-top: 2px; }
.lib-bar { flex: 0 0 160px; height: 6px; border-radius: 999px; background: var(--set-surface-muted); border: 1px solid var(--set-border-soft); overflow: hidden; }
.lib-bar > span { display: block; height: 100%; border-radius: 999px; background: var(--set-success-text); transition: width 0.4s ease; }
.lib-bar.is-warn > span { background: var(--set-warning-text); }
.lib-bar.is-danger > span { background: var(--set-danger-text); }
.lib-capacity-text { color: var(--set-text); font-size: 11.5px; font-variant-numeric: tabular-nums; }
.lib-capacity-scope { color: var(--set-text-subtle); font-size: 11px; }
.lib-capacity-empty { color: var(--set-text-subtle); font-size: 11px; }
.lib-capacity-empty.is-warn { color: var(--set-warning-text); }

.lib-row-actions { flex: 0 0 auto; display: flex; align-items: center; gap: 8px; }
.lib-chevron { flex: 0 0 auto; color: var(--set-text-muted); transition: transform 0.3s cubic-bezier(0.34, 1.56, 0.64, 1); }
.lib-row.is-open .lib-chevron { transform: rotate(180deg); }

.lib-icon-btn, .lib-ghost-btn {
  display: inline-flex; align-items: center; justify-content: center; gap: 6px; cursor: pointer;
  transition: all 0.3s cubic-bezier(0.34, 1.56, 0.64, 1); outline: none;
}
.lib-ghost-btn {
  height: 32px; padding: 0 12px; border-radius: 9px; font-size: 12.5px; font-weight: 500; white-space: nowrap;
  border: 1px solid var(--set-border); background: var(--set-surface); color: var(--set-text);
}
.lib-ghost-btn:not(:disabled):hover {
  transform: translateY(-2px) scale(1.02); border-color: var(--set-border-strong); background: var(--set-surface-hover); color: var(--set-text-strong);
}
.lib-icon-btn {
  width: 32px; height: 32px; border-radius: 9px; padding: 0;
  border: 1px solid var(--set-border); background: transparent; color: var(--set-text-muted);
}
.lib-icon-btn:not(:disabled):is(:hover, :focus-visible), .lib-icon-btn[aria-busy='true'] {
  border-color: var(--set-border-strong); background: var(--set-accent-soft); color: var(--set-text-strong);
}
.lib-icon-btn svg { transition: transform 0.3s cubic-bezier(0.34, 1.56, 0.64, 1); }
.lib-icon-btn:not(:disabled):hover { transform: translateY(-2px) scale(1.02); }
.lib-icon-btn:not(:disabled):hover svg { transform: rotate(-8deg); }
.lib-icon-btn:not(:disabled):active, .lib-ghost-btn:not(:disabled):active { transform: scale(0.96); }
.lib-icon-btn:disabled:not([aria-busy='true']), .lib-ghost-btn:disabled { opacity: 0.5; cursor: not-allowed; }
.lib-icon-btn[aria-busy='true'] { cursor: progress; }
.lib-icon-btn:focus, .lib-ghost-btn:focus, .lib-icon-btn:focus-visible, .lib-ghost-btn:focus-visible { outline: none; box-shadow: none; }
.lib-ghost-btn.is-danger { color: var(--set-danger-text); border-color: var(--set-danger-border); }
.lib-ghost-btn.is-danger:not(:disabled):hover { background: var(--set-danger-bg); }

.lib-editor { display: flex; flex-direction: column; gap: 14px; padding: 4px 14px 14px; border-top: 1px solid var(--set-border-soft); padding-top: 14px; }
.lib-grid { display: grid; gap: 14px 18px; align-items: start; }
.lib-grid.two { grid-template-columns: repeat(2, minmax(0, 1fr)); }
.lib-remote-tip { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; color: var(--set-text-muted); font-size: 12px; }
.lib-link { color: var(--set-tag-remote-text); text-decoration: none; font-weight: 600; }
.lib-link:hover { text-decoration: underline; }
.lib-editor-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.lib-spacer { flex: 1 1 auto; }

.lib-spin { animation: lib-spin 1s linear infinite; }
@keyframes lib-spin { to { transform: rotate(360deg); } }

@media (max-width: 768px) {
  .lib-row-head { flex-wrap: wrap; }
  .lib-row-actions { order: 3; margin-left: 44px; }
  .lib-grid.two { grid-template-columns: 1fr; }
  .lib-bar { flex-basis: 100%; }
  .lib-editor-actions .lib-spacer { display: none; }
}
</style>
