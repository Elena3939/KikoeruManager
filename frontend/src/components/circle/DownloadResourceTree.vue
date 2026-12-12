<template>
  <div v-if="plans" class="download-resource-tree download-resource-forest">
    <div v-for="entry in plans" :key="`${entry.canonical_rjcode}:${entry.rjcode}`" class="resource-tree-entry">
      <DownloadResourceTree :plan="entry" :readonly="readonly"
        @toggle-root="emit('toggle-root', entry)" @toggle-all="emit('toggle-all', entry)"
        @toggle-expand="emit('toggle-expand', { plan: entry, row: $event })"
        @toggle-row="emit('toggle-row', { plan: entry, row: $event })">
        <template #root-action>
          <button v-if="entry.source_options?.length > 1" type="button" class="source-switch-link shrink-0" @click.stop="emit('change-source', entry)">点击更换来源</button>
        </template>
      </DownloadResourceTree>
    </div>
  </div>
  <template v-else>
  <div class="download-resource-tree">
    <div v-if="!isArchive && !hideRoot" class="tree-row plan-node-header flex items-center gap-2 px-2 py-2 rounded-md"
      :class="{ 'is-unavailable': unavailable, 'cursor-pointer': !unavailable }"
      @click.stop="!unavailable && !readonly && emit('toggle-all')">
      <button v-if="!unavailable" type="button" class="tree-expander text-blue-400"
        :aria-label="plan.rootExpanded === false ? '展开作品' : '收起作品'" :aria-expanded="plan.rootExpanded !== false"
        @click.stop="emit('toggle-root')">
        <ChevronRight v-if="plan.rootExpanded === false" :size="16" />
        <ChevronDown v-else :size="16" />
      </button>
      <slot name="root-select" />
      <button v-if="!readonly" type="button" class="tree-checkbox size-4 shrink-0 rounded border"
        :class="sourceSelected && allSelected ? 'tree-checkbox-on' : sourceSelected && plan.selected_resource_count ? 'tree-checkbox-partial' : 'tree-checkbox-off'"
        :aria-label="`选择 ${plan.rjcode} 的全部文件`" @click.stop="emit('toggle-all')">
        <Check v-if="sourceSelected && allSelected" :size="14" /><span v-else-if="sourceSelected && plan.selected_resource_count" class="checkbox-minus" />
      </button>
      <Folder :size="20" class="tree-icon shrink-0" :style="iconStyle(LIBRARY_ENTRY_KIND_META.dir)" />
      <span class="tree-name min-w-0 flex-1 truncate text-sm font-medium">{{ plan.rjcode }}</span>
      <span v-if="plan.language_label" class="version-tag" :data-language-tone="languageTone(plan.language_label)">{{ languageLabel(plan.language_label) }}</span>
      <slot name="root-language-action" />
      <slot name="root-action" />
      <span class="tree-size text-xs shrink-0">{{ formatSize(plan.total_size_bytes) }}</span>
    </div>
    <div v-for="row in !isArchive && plan.rootExpanded === false ? [] : plan.flatRows" :key="row.id" class="tree-node">
      <div class="tree-row resource-file-row flex items-center gap-2 px-2 py-2 rounded-md"
        :class="{ 'tree-row-selected': !readonly && sourceSelected && (row.checked || row.indeterminate), 'is-unavailable': row.resource?.complete === false }"
        :style="{ paddingLeft: `${(row.depth + (isArchive || hideRoot ? 0 : 1)) * 16 + 8}px` }"
        @click="!readonly && row.resource?.complete !== false && emit('toggle-row', row)">
        <button v-if="row.type === 'dir'" type="button" class="tree-expander"
          :aria-label="plan.expandedIds.has(row.id) ? '收起目录' : '展开目录'" :aria-expanded="plan.expandedIds.has(row.id)"
          @click.stop="emit('toggle-expand', row)"><ChevronDown v-if="plan.expandedIds.has(row.id)" :size="16" /><ChevronRight v-else :size="16" /></button>
        <slot v-if="isArchive && row.depth === 0" name="root-select" :row="row" />
        <button v-if="!readonly" type="button" class="tree-checkbox size-4 shrink-0 rounded border"
          :class="sourceSelected && row.checked ? 'tree-checkbox-on' : sourceSelected && row.indeterminate ? 'tree-checkbox-partial' : 'tree-checkbox-off'"
          :disabled="row.resource?.complete === false" :aria-label="`选择 ${row.name}`" :aria-pressed="sourceSelected && row.checked"
          @click.stop="emit('toggle-row', row)"><Check v-if="sourceSelected && row.checked" :size="14" /><span v-else-if="sourceSelected && row.indeterminate" class="checkbox-minus" /></button>
        <component :is="iconMeta(row).icon" :size="20" class="tree-icon shrink-0" :class="{ 'archive-package-icon': isArchive && row.type !== 'dir' }" :style="iconStyle(iconMeta(row))" />
        <div class="min-w-0 flex-1">
          <span class="tree-name block truncate text-sm font-medium" :title="row.name">{{ row.name }}</span>
          <span v-if="isArchive && plan.source_provider !== 'link_sheet'" class="resource-file-meta"><span class="version-tag" :data-language-tone="languageTone(archiveLanguage(row))">{{ archiveLanguage(row) }}</span> {{ row.resource.rjcode }} · {{ row.resource.files?.length || 0 }} 个文件{{ row.resource.complete ? '' : ' · 分卷不完整' }}</span>
          <div v-if="plan.source_provider === 'link_sheet' && candidateFiles(row).length" class="link-sheet-candidates" @click.stop>
            <label v-for="file in candidateFiles(row)" :key="file.candidate_ids[0]" class="link-sheet-file">
              <span :title="file.name">{{ file.name }}</span>
              <select v-model="file.selected_candidate_id"
                :disabled="readonly" :aria-label="`${file.name} 的候选链接`">
                <option v-for="(candidate, index) in file.candidate_ids" :key="candidate" :value="candidate">候选 {{ index + 1 }}</option>
              </select>
            </label>
          </div>
          <slot name="row-detail" :row="row" />
        </div>
        <slot name="row-action" :row="row"><span class="tree-size text-xs shrink-0">{{ formatSize(row.size_bytes) }}</span></slot>
        <slot v-if="isArchive && row.depth === 0" name="root-action" />
      </div>
    </div>
  </div>
  </template>
</template>

<script setup>
import { computed } from 'vue'
import { Check, ChevronDown, ChevronRight, Folder } from 'lucide-vue-next'
import { LIBRARY_ENTRY_KIND_META, libraryEntryMetaFor } from '../library/_libraryFileKind'

const props = defineProps({
  plan: { type: Object, default: null },
  plans: { type: Array, default: null },
  readonly: Boolean,
  hideRoot: Boolean,
  sourceSelected: { type: Boolean, default: true },
  unavailable: Boolean,
})
const emit = defineEmits(['toggle-root', 'toggle-all', 'toggle-expand', 'toggle-row', 'change-source'])
const isArchive = computed(() => ['imoutoheaven', 'link_sheet'].includes(props.plan?.source_provider))
function candidateFiles(row) {
  return (row.resource?.files || []).filter(file => file.candidate_ids?.length > 1)
}
const allSelected = computed(() => props.plan?.selectable_resources?.length > 0
  && props.plan.selected_resource_count === props.plan.selectable_resources.length)
function archiveLanguage(row) {
  const label = row.resource.rjcode === props.plan.rjcode
    ? [props.plan.language_label, props.plan.language_tag, props.plan.language,
        row.resource.language_tag, row.resource.language, row.resource.lang].find(isKnownLanguage)
    : [row.resource.language_tag, row.resource.language, row.resource.lang].find(isKnownLanguage)
  return languageLabel(label || '未知语言')
}
function isKnownLanguage(value) {
  const label = String(value || '').trim()
  return label && !/^(未知语言|unknown|undefined|null|n\/a)$/i.test(label)
}
function languageLabel(label) {
  const key = String(label || '').trim().toUpperCase().replaceAll('-', '_')
  return ({
    CHI_HANS: '简体中文', CHI_SIMP: '简体中文', CHS: '简体中文',
    ZH: '中文', ZH_CN: '简体中文', ZH_SG: '简体中文', ZH_HANS: '简体中文', ZH_HANS_CN: '简体中文',
    CHI_HANT: '繁体中文', CHI_TRAD: '繁体中文', CHT: '繁体中文',
    ZH_TW: '繁体中文', ZH_HK: '繁体中文', ZH_MO: '繁体中文', ZH_HANT: '繁体中文', ZH_HANT_TW: '繁体中文',
    JA: '日语', JP: '日语', JPN: '日语', JAP: '日语', JA_JP: '日语', JAPANESE: '日语',
    KO: '韩语', KO_KR: '韩语', KOR: '韩语', KOREAN: '韩语',
    EN: '英语', ENG: '英语', EN_US: '英语', EN_GB: '英语', ENGLISH: '英语',
  })[key] || label
}
function languageTone(label) {
  const value = String(languageLabel(label) || '').trim()
  if (/简体|简中/.test(value)) return 'simplified'
  if (/繁体|繁體|繁中/.test(value)) return 'traditional'
  if (/原作|原版|日语|日語|日文|日本語|^(ja|jp|japanese|original)$/i.test(value)) return 'original'
  return 'other'
}
function iconMeta(row) {
  if (isArchive.value && row.type !== 'dir') return LIBRARY_ENTRY_KIND_META.archive
  return libraryEntryMetaFor(row)
}
function iconStyle(meta) {
  return { color: meta.color, fill: meta.fillIcon ? `${meta.color}26` : 'none' }
}
function formatSize(bytes) {
  const size = Number(bytes || 0)
  if (!size) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  const index = Math.min(Math.floor(Math.log(size) / Math.log(1024)), 4)
  return `${(size / 1024 ** index).toFixed(index ? 2 : 0)} ${units[index]}`
}
</script>

<style scoped>
.link-sheet-candidates { color: #71717a; font-size: 11px; margin-top: 4px; }
.link-sheet-file { display: flex; align-items: center; gap: 8px; margin-top: 4px; }
.link-sheet-file > span { min-width: 0; overflow-wrap: anywhere; flex: 1; }
.link-sheet-file select { flex-shrink: 0; max-width: 110px; border: 1px solid #a1a1aa66; border-radius: 4px; padding: 3px; color: inherit; background: transparent; }
:global(html.kikoerumanager-dark .link-sheet-candidates) { color: var(--km-dark-text-muted); }
.version-tag[data-language-tone="simplified"] { --language-tag-text: #2563eb; --language-tag-bg: #3b82f614; --language-tag-border: #3b82f659; }
.version-tag[data-language-tone="traditional"] { --language-tag-text: #15803d; --language-tag-bg: #22c55e14; --language-tag-border: #22c55e59; }
.version-tag[data-language-tone="other"] { --language-tag-text: #a16207; --language-tag-bg: #eab30814; --language-tag-border: #eab30866; }
:global(html.kikoerumanager-dark .version-tag[data-language-tone="simplified"]) { --language-tag-text: #93c5fd; --language-tag-bg: #60a5fa1f; --language-tag-border: #93c5fd66; }
:global(html.kikoerumanager-dark .version-tag[data-language-tone="traditional"]) { --language-tag-text: #86efac; --language-tag-bg: #4ade801f; --language-tag-border: #86efac66; }
:global(html.kikoerumanager-dark .version-tag[data-language-tone="other"]) { --language-tag-text: #fde047; --language-tag-bg: #facc151f; --language-tag-border: #fde04766; }
</style>
