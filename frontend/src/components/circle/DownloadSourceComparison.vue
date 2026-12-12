<template>
  <section class="site-source-comparison">
    <div class="site-comparison-heading">
      <strong>选择下载来源</strong>
      <span class="site-heading-hint">按站点查看文件，可整批选择或为作品单独选择</span>
      <AppDropdown class="site-picker" :model-value="activeSite?.id || modelValue"
        :options="sites.map(site => ({ value: site.id, label: site.label }))" :width="136" :menu-min-width="136"
        @update:model-value="emit('update:modelValue', $event)" />
    </div>
    <div class="site-comparison-columns">
      <Transition name="source-panel" mode="out-in">
      <section v-if="activeSite" :key="activeSite.id" class="site-comparison-column">
        <template v-for="site in [activeSite]" :key="site.id">
        <header class="site-comparison-header">
          <div class="site-heading-copy">
            <strong>{{ site.label }}</strong>
            <span>已选 {{ site.selectedWorks }}/{{ site.groups.length }} 部作品 · {{ site.selectedCount }}/{{ site.count }} {{ site.selection === 'file' ? '个文件' : '个资源组' }} · {{ formatSize(site.selectedBytes) }}/{{ formatSize(site.bytes) }}<template v-if="site.id === 'asmr.one' && missingAsmrRows.length"> · {{ missingAsmrRows.length }} 部无文件</template></span>
          </div>
          <button v-if="site.entries.length" type="button" class="site-select-button" :aria-pressed="isSiteSelected(site)" @click="chooseSite(site)">{{ isSiteSelected(site) ? '取消全选' : '全选' }}</button>
        </header>
        <slot name="toolbar" />
        <div class="site-comparison-files">
          <section v-for="group in site.groups" :key="group.id" class="work-language-group"
            :class="{ 'is-linked': group.entries.length > 1, 'has-selection': group.selectedVersions > 0 }">
            <header v-if="group.entries.length > 1" class="work-language-heading">
              <Link2 :size="14" class="shrink-0" />
              <strong>{{ group.id }}</strong>
              <span class="work-language-count">{{ group.entries.length }} 个语言版本 · 已选 {{ group.selectedVersions }}</span>
            </header>
            <div class="work-language-versions">
              <div v-for="entry in group.entries" :key="`${entry.plan.canonical_rjcode}:${entry.plan.rjcode}`"
                class="source-plan-entry" :data-source-work="`${entry.plan.canonical_rjcode}:${entry.plan.rjcode}`">
              <DownloadResourceTree :plan="entry.option"
                :readonly="!entry.selected && site.id === 'imoutoheaven'" :source-selected="entry.selected"
                @toggle-root="emit('toggle-root', entry.option)" @toggle-expand="emit('toggle-expand', entry.option, $event)"
                @toggle-all="entry.selected ? emit('toggle-all', entry.plan) : emit('choose-source', entry.plan, entry.option)" @toggle-row="emit('choose-row', entry.plan, entry.option, $event)">
                <template #root-select="{ row }">
                  <button v-if="!entry.selected && site.id === 'imoutoheaven'" type="button" class="tree-checkbox tree-checkbox-off size-4 shrink-0 rounded border"
                    :disabled="row?.resource?.complete === false"
                    :aria-label="`为 ${entry.plan.rjcode} 选择 ${site.label}`" title="选择此来源"
                    @click.stop="emit('choose-source', entry.plan, entry.option, row?.resource)" />
                </template>
                <template #root-action>
                  <span v-if="showSourceHints && site.id !== 'asmr.one' && asmrSelections.has(entry.plan.rjcode)"
                    class="source-hint-tag is-selected-source">已选 ASMR.one</span>
                </template>
              </DownloadResourceTree>
              </div>
            </div>
          </section>
          <template v-if="site.id === 'asmr.one'">
            <div v-for="row in missingAsmrRows" :key="row.rjcode"
              class="source-plan-entry missing-source-entry" :data-source-work="`${row.canonical_rjcode}:${row.rjcode}`">
              <DownloadResourceTree :plan="row.treePlan" :readonly="true" :unavailable="true">
                <template #root-language-action>
                  <el-popover placement="bottom-end" trigger="click" :width="330" :teleported="true"
                    popper-class="circle-download-source-picker">
                    <template #reference>
                      <button type="button" class="source-hint-tag source-picker-trigger"
                        :aria-label="`为 ${row.rjcode} 选择其他下载源`" @click.stop>
                        {{ row.sources.length === 1 ? row.sources[0].label : `${row.sources.length} 个可用下载源` }}
                      </button>
                    </template>
                    <div class="source-picker-menu">
                      <div class="source-picker-heading">
                        <strong>{{ row.rjcode }}</strong>
                        <span>选择此作品的下载来源</span>
                      </div>
                      <button v-for="source in row.sources" :key="source.id" type="button"
                        class="source-picker-option" @click="chooseAlternativeSource(row, source)">
                        <span class="source-picker-option-heading">
                          <strong>{{ source.label }}</strong>
                          <span>{{ source.rjcode }}</span>
                        </span>
                        <span class="source-picker-title">{{ source.title || row.title || '作品标题未知' }}</span>
                        <span class="source-picker-meta">
                          <span>{{ languageLabel(source.language_label) || '语言未知' }}</span>
                          <span>{{ source.resource_count }} 项资源</span>
                          <span>{{ formatSize(source.total_size_bytes) }}</span>
                        </span>
                      </button>
                    </div>
                  </el-popover>
                </template>
              </DownloadResourceTree>
            </div>
          </template>
        </div>
        </template>
      </section>
      </Transition>
    </div>
  </section>
</template>

<script setup>
import { computed, nextTick } from 'vue'
import { Link2 } from 'lucide-vue-next'
import DownloadResourceTree from './DownloadResourceTree.vue'
import AppDropdown from '../common/AppDropdown.vue'
import { downloadSources } from './downloadSources'
const props = defineProps({
  plans: { type: Array, required: true },
  modelValue: { type: String, default: 'asmr.one' },
  showSourceHints: Boolean,
})
const emit = defineEmits(['update:modelValue', 'select-site', 'choose-row', 'choose-source', 'toggle-root', 'toggle-expand', 'toggle-all', 'toggle-row'])
const asmrSelections = computed(() => new Set(props.plans.filter(plan => {
  const selectedState = !plan.source_selection_required && (plan.source_provider || 'asmr.one') === 'asmr.one'
    ? plan
    : plan.sourceStates?.['asmr.one']
  return selectedState && !selectedState.source_selection_required && selectedState.selected_resource_count > 0
}).map(plan => plan.rjcode)))
const missingAsmrRows = computed(() => {
  if (!props.showSourceHints) return []
  const alternatives = new Map()
  for (const plan of props.plans) {
    const options = plan.sourcePreviews?.length ? plan.sourcePreviews : [plan]
    for (const option of options) {
      const provider = option.source_provider || 'asmr.one'
      if (provider === 'asmr.one' || !option.selectable_resources?.some(resource => resource.complete !== false)) continue
      const site = downloadSources.find(item => item.id === provider)
      if (!site) continue
      const row = alternatives.get(plan.rjcode) || {
        rjcode: plan.rjcode,
        canonical_rjcode: plan.canonical_rjcode || plan.rjcode,
        title: plan.title,
        language_label: plan.language_label,
        sources: new Map(),
      }
      row.sources.set(provider, {
        id: provider,
        label: site.label,
        rjcode: option.rjcode || plan.rjcode,
        title: option.title || plan.title,
        language_label: resolveLanguageLabel(option, plan),
        resource_count: option.selectable_resources.length,
        total_size_bytes: option.total_size_bytes || 0,
        plan,
        option,
      })
      alternatives.set(plan.rjcode, row)
    }
  }
  return [...alternatives.values()]
    .filter(row => !props.plans.some(plan => plan.rjcode === row.rjcode
      && (plan.sourcePreviews?.length ? plan.sourcePreviews : [plan])
        .some(option => (option.source_provider || 'asmr.one') === 'asmr.one')))
    .map(row => ({
      ...row,
      sources: [...row.sources.values()],
      treePlan: {
        rjcode: row.rjcode,
        canonical_rjcode: row.canonical_rjcode,
        title: row.title,
        language_label: row.language_label || '未知语言',
        source_provider: 'asmr.one',
        total_size_bytes: 0,
        selectable_resources: [],
        selected_resource_count: 0,
        flatRows: [],
        expandedIds: new Set(),
      },
    }))
})
const sites = computed(() => downloadSources.map(site => {
  const entries = props.plans.flatMap(plan => (plan.sourcePreviews?.length ? plan.sourcePreviews : [plan])
    .filter(option => (option.source_provider || 'asmr.one') === site.id)
    .map(option => {
      const selected = !plan.source_selection_required
        && (plan.source_provider || 'asmr.one') === (option.source_provider || 'asmr.one')
      return { plan, option: selected ? plan : option, selected }
    }))
  const selectedEntries = entries.filter(({ selected }) => selected)
  const grouped = new Map()
  for (const entry of entries) {
    const id = String(entry.plan.canonical_rjcode || entry.plan.rjcode).trim().toUpperCase()
    if (!grouped.has(id)) grouped.set(id, { id, entries: [], selectedVersions: 0 })
    const group = grouped.get(id)
    group.entries.push(entry)
    if (entry.selected && entry.option.selected_resource_count > 0) group.selectedVersions++
  }
  const groups = [...grouped.values()]
  return { ...site, entries, groups,
    selectedWorks: groups.filter(group => group.selectedVersions > 0).length,
    selectedCount: selectedEntries.reduce((sum, { option }) => sum + Number(option.selected_resource_count || 0), 0),
    selectedBytes: selectedEntries.reduce((sum, { option }) => sum + Number(option.selected_size_bytes || 0), 0),
    count: entries.reduce((sum, { option }) => sum + option.selectable_resources.length, 0),
    bytes: entries.reduce((sum, { option }) => sum + Number(option.total_size_bytes || 0), 0) }
}).filter(site => site.entries.length))
const activeSite = computed(() => sites.value.find(site => site.id === props.modelValue) || sites.value[0])
function isSiteSelected(site) {
  return site.entries.length > 0 && site.entries.every(({ plan, selected }) => selected && (
    site.id === 'imoutoheaven' ? plan.selected_resource_count > 0
      : plan.selectable_resources.filter(item => item.complete !== false).every(item => item.selected)))
}
function chooseSite(site) {
  emit('select-site', site.entries, !isSiteSelected(site))
}
async function chooseAlternativeSource(row, source) {
  const resource = source.id === 'link_sheet'
    ? source.option.selectable_resources.find(item => item.complete !== false)
    : null
  emit('choose-source', source.plan, source.option, resource)
  emit('update:modelValue', source.id)
  await new Promise(resolve => window.setTimeout(resolve, 160))
  await nextTick()
  const target = [...document.querySelectorAll('[data-source-work]')]
    .find(element => element.dataset.sourceWork === `${row.canonical_rjcode}:${source.rjcode}`)
  target?.scrollIntoView?.({ block: 'nearest', behavior: 'smooth' })
}
function formatSize(bytes) {
  const size = Number(bytes || 0)
  if (!size) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  const index = Math.min(Math.floor(Math.log(size) / Math.log(1024)), 4)
  return `${(size / 1024 ** index).toFixed(index ? 2 : 0)} ${units[index]}`
}
function resolveLanguageLabel(option, plan) {
  const resource = option.selectable_resources?.find(item => [
    item.language_label, item.language_tag, item.language, item.lang,
  ].some(isKnownLanguage))
  return [
    option.language_label, option.language_tag, option.language,
    plan.language_label, plan.language_tag, plan.language,
    resource?.language_label, resource?.language_tag, resource?.language, resource?.lang,
  ].find(isKnownLanguage) || ''
}
function languageLabel(value) {
  const key = String(value || '').trim().toUpperCase().replaceAll('-', '_')
  return ({
    CHI_HANS: '简体中文', CHI_SIMP: '简体中文', CHS: '简体中文',
    ZH: '中文', ZH_CN: '简体中文', ZH_SG: '简体中文', ZH_HANS: '简体中文', ZH_HANS_CN: '简体中文',
    CHI_HANT: '繁体中文', CHI_TRAD: '繁体中文', CHT: '繁体中文',
    ZH_TW: '繁体中文', ZH_HK: '繁体中文', ZH_MO: '繁体中文', ZH_HANT: '繁体中文', ZH_HANT_TW: '繁体中文',
    JA: '日语', JP: '日语', JPN: '日语', JAP: '日语', JA_JP: '日语', JAPANESE: '日语',
    KO: '韩语', KO_KR: '韩语', KOR: '韩语', KOREAN: '韩语',
    EN: '英语', ENG: '英语', EN_US: '英语', EN_GB: '英语', ENGLISH: '英语',
  })[key] || value
}
function isKnownLanguage(value) {
  const label = String(value || '').trim()
  return label && !/^(未知语言|unknown|undefined|null|n\/a)$/i.test(label)
}
</script>

<style scoped>
.site-source-comparison { display: flex; flex-direction: column; flex: 1; min-height: 0; gap: 16px; }
.site-comparison-heading { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; padding: 2px 8px; }
.site-comparison-heading strong { font-size: 14px; }
.site-comparison-heading span { font-size: 12px; color: #64748b; }
.site-comparison-columns { display: flex; gap: 16px; flex: 1; min-height: 0; overflow: hidden; }
.site-comparison-column { display: flex; flex-direction: column; flex: 1; min-width: 0; min-height: 0; }
.site-comparison-header { display: flex; align-items: center; gap: 12px; padding: 10px 8px; }
.site-heading-copy { display: flex; flex-direction: column; gap: 6px; flex: 1; min-width: 0; }
.site-heading-copy strong { font-size: 16px; }
.site-heading-copy > span { font-size: 11px; color: #64748b; }
.site-comparison-files { flex: 1; min-height: 0; overflow-y: auto; overflow-x: hidden; scrollbar-width: none; overscroll-behavior: contain; padding: 0 0 8px; }
.site-comparison-files::-webkit-scrollbar { display: none; }
.site-comparison-files :deep(.resource-file-row .tree-name) { white-space: normal; overflow-wrap: anywhere; }
.source-plan-entry { min-width: 0; }
:deep(.missing-source-entry .plan-node-header.is-unavailable) { cursor: default; }
:deep(.missing-source-entry .plan-node-header.is-unavailable .tree-icon) { filter: grayscale(1); opacity: .55; }
:deep(.missing-source-entry .plan-node-header.is-unavailable .tree-name),
:deep(.missing-source-entry .plan-node-header.is-unavailable .tree-size) { color: #71717a; opacity: .62; }
:deep(.missing-source-entry .plan-node-header.is-unavailable .version-tag) { filter: grayscale(1); opacity: .55; }
.source-hint-tag {
  display: inline-flex;
  align-items: center;
  flex-shrink: 0;
  padding: 2px 6px;
  border: 1px solid #a1a1aa55;
  border-radius: 6px;
  font-size: 11px;
  white-space: nowrap;
}
.source-hint-tag.is-selected-source { color: #0369a1; background: #0ea5e914; }
:global(html.kikoerumanager-dark .source-hint-tag.is-selected-source) { color: #7dd3fc; }
.source-picker-trigger { color: #0369a1; background: #0ea5e914; }
:global(.circle-download-source-picker) { max-width: calc(100vw - 32px); }
:global(.circle-download-source-picker .el-popper__arrow) { display: block; }
.source-picker-menu { display: flex; flex-direction: column; min-width: 0; }
.source-picker-heading { display: flex; flex-wrap: wrap; align-items: baseline; gap: 8px; padding: 2px 4px 6px; font-size: 12px; }
.source-picker-heading strong { overflow-wrap: anywhere; }
.source-picker-heading span, .source-picker-meta { color: #71717a; font-size: 11px; }
.source-picker-option { display: flex; flex-direction: column; align-items: stretch; gap: 3px; width: 100%; min-width: 0; padding: 6px 4px; border: 0; border-top: 1px solid #a1a1aa44; border-radius: 0; color: inherit; text-align: left; background: transparent; font-size: 12px; }
.source-picker-option-heading, .source-picker-meta { display: flex; flex-wrap: wrap; align-items: baseline; gap: 6px; min-width: 0; font-size: 10px; }
.source-picker-option-heading { justify-content: space-between; }
.source-picker-title { min-width: 0; overflow-wrap: anywhere; white-space: normal; font-size: 11px; line-height: 1.35; }
.source-picker-meta span { overflow-wrap: anywhere; }
.source-picker-option:hover { background: #0d948410; }
:global(html.kikoerumanager-dark .circle-download-source-picker .source-picker-heading span),
:global(html.kikoerumanager-dark .circle-download-source-picker .source-picker-meta) { color: var(--km-dark-text-muted); }
:global(html.kikoerumanager-dark .circle-download-source-picker .source-picker-option) { border-color: #ffffff2a; color: var(--km-dark-text-strong); }
:global(.circle-download-source-picker .el-popover__content) {
  min-width: 0;
  max-height: min(420px, 65vh);
  overflow-x: hidden;
  overflow-y: auto;
  scrollbar-width: none;
}
:global(.circle-download-source-picker .el-popover__content::-webkit-scrollbar) { display: none; }
:global(.circle-download-source-picker button:focus),
:global(.circle-download-source-picker button:focus-visible) { outline: none; box-shadow: none; }
.work-language-group + .work-language-group { margin-top: 10px; }
.work-language-heading { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; padding: 8px; color: #64748b; font-size: 12px; }
.work-language-heading strong { color: #3f3f46; font-size: 12px; }
.work-language-count { margin-left: auto; font-size: 11px; }
.is-linked .work-language-versions { margin-left: 14px; padding-left: 8px; border-left: 2px solid #a1a1aa55; transition: border-color .3s ease, background-color .3s ease; }
.is-linked.has-selection .work-language-versions { border-left-color: #10b981; background: #10b98108; }
.has-selection .work-language-heading > svg { color: #059669; }
:global(html.kikoerumanager-dark .work-language-heading) { color: var(--km-dark-text-muted); }
:global(html.kikoerumanager-dark .work-language-heading strong) { color: var(--km-dark-text-strong); }
@media (prefers-reduced-motion: reduce) { .is-linked .work-language-versions { transition: none; } }

.site-comparison-header { flex-shrink: 0; }
.site-select-button { border: 1px solid #a1a1aa66; background: #71717a12; color: inherit; border-radius: 8px; padding: 8px 10px; font-size: 12px; white-space: nowrap; }
button { cursor: pointer; transition: all .3s cubic-bezier(.34, 1.56, .64, 1); }
button:hover { transform: translateY(-2px) scale(1.02); }
button:active { transform: scale(.96); }
button:focus, button:focus-visible { outline: none; box-shadow: none; }
:global(html.kikoerumanager-dark .site-comparison-heading span),
:global(html.kikoerumanager-dark .site-heading-copy > span) { color: var(--km-dark-text-muted); }
:global(html.kikoerumanager-dark .site-select-button) { background: #ffffff0d; border-color: #ffffff33; color: #e4e4e7; }
.site-picker { margin-left: auto; flex-shrink: 0; }
.site-picker :deep(.app-dd-trigger) { height: 32px; min-height: 32px; padding: 0 10px; color: inherit; background: #71717a12; border-color: #a1a1aa66; box-shadow: none; }
.source-panel-enter-active, .source-panel-leave-active { transition: opacity 140ms ease, transform 140ms ease; }
.source-panel-enter-from { opacity: 0; transform: translateY(5px); }
.source-panel-leave-to { opacity: 0; transform: translateY(-3px); }
@media (prefers-reduced-motion: reduce) { .source-panel-enter-active, .source-panel-leave-active { transition: none; } }
@media (max-width: 640px) {
  .site-comparison-header { padding: 10px 12px; }
  .site-comparison-heading { gap: 8px; }
  .site-heading-hint { display: none; }
  .site-comparison-files :deep(.plan-node-header) { display: grid; grid-template-columns: 16px 16px 20px minmax(0, 1fr); }
  .site-comparison-files :deep(.plan-node-header .tree-name) { white-space: normal; overflow-wrap: anywhere; }
  .site-comparison-files :deep(.plan-node-header .version-tag) { grid-column: 1 / 4; justify-self: start; white-space: nowrap; }
  .site-comparison-files :deep(.plan-node-header .tree-size) { grid-column: 4; justify-self: end; }
}
</style>
