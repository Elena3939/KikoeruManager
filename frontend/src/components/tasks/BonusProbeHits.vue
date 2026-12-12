<template>
  <div class="bonus-probe-results mt-4 border-t border-slate-200 pt-3">
    <div class="flex flex-wrap items-baseline gap-x-2 gap-y-1">
      <h4 class="m-0 text-sm font-semibold text-slate-900">命中特典</h4>
      <span class="text-xs tabular-nums text-slate-500">{{ hits.length }} 部</span>
    </div>
    <p v-if="!hits.length" class="bonus-probe-empty mb-0 mt-2 text-xs text-slate-500">
      {{ expectedCount > 0 ? '这次任务没有保存可展示的特典编号。' : '本次未命中特典。' }}
    </p>
    <ul v-else class="m-0 mt-2 list-none space-y-2 p-0">
      <li v-for="hit in visibleHits" :key="hit.rjcode" class="bonus-probe-hit flex min-w-0 items-center gap-3 rounded-lg border p-2">
        <div class="bonus-probe-cover relative grid h-16 w-16 shrink-0 place-items-center overflow-hidden rounded-md border text-slate-400">
          <ImageIcon :size="18" aria-hidden="true" />
          <img
            v-if="hit.cover_url && !missingCovers.has(hit.cover_url)"
            :src="hit.cover_url"
            class="absolute inset-0 h-full w-full object-cover"
            alt=""
            loading="lazy"
            decoding="async"
            @error="missingCovers.add(hit.cover_url)"
          />
        </div>
        <div class="min-w-0 flex-1">
          <p class="m-0 break-words text-sm font-medium leading-snug text-slate-900">{{ hit.title || hit.rjcode }}</p>
          <p v-if="hit.circle_name" class="m-0 mt-1 truncate text-xs text-slate-500">{{ hit.circle_name }}</p>
          <p v-if="hit.parent_title || hit.parent_rjcode" class="m-0 mt-1 truncate text-xs text-slate-600 dark:text-slate-300">
            属于本体作品：{{ hit.parent_title || hit.parent_rjcode }}<span v-if="hit.parent_title && hit.parent_rjcode">（{{ hit.parent_rjcode }}）</span>
          </p>
          <div class="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-slate-500">
            <a
              :href="`https://www.dlsite.com/maniax/work/=/product_id/${hit.rjcode}.html`"
              target="_blank"
              rel="noopener noreferrer"
              class="inline-flex items-center gap-1 font-medium tabular-nums text-sky-700 hover:underline dark:text-sky-300"
            >
              {{ hit.rjcode }} <ExternalLink :size="11" aria-hidden="true" />
            </a>
            <span v-if="hit.probe_date">探测发售日 {{ hit.probe_date }}</span>
          </div>
        </div>
      </li>
    </ul>
    <ElPagination
      v-if="hits.length > pageSize"
      v-model:current-page="page"
      :page-size="pageSize"
      :total="hits.length"
      small
      layout="prev, pager, next"
      class="mt-2"
    />
  </div>
</template>

<script setup>
import { computed, reactive, ref } from 'vue'
import { ElPagination } from 'element-plus'
import { ExternalLink, Image as ImageIcon } from 'lucide-vue-next'

const props = defineProps({
  hits: { type: Array, required: true },
  expectedCount: { type: Number, default: 0 },
})

const page = ref(1)
const pageSize = 12
const missingCovers = reactive(new Set())
const visibleHits = computed(() => props.hits.slice((page.value - 1) * pageSize, page.value * pageSize))
</script>

<style scoped>
.bonus-probe-cover {
  background-color: #f8fafc;
  border-color: #e2e8f0;
}
.bonus-probe-hit {
  background-color: #f8fafc;
  border-color: #e2e8f0;
}
:global(html.kikoerumanager-dark .bonus-probe-results) {
  background: transparent !important;
  background-color: transparent !important;
  background-image: none !important;
  border-color: var(--km-dark-border);
}
:global(html.kikoerumanager-dark .bonus-probe-empty) {
  background: transparent !important;
  background-color: transparent !important;
  background-image: none !important;
  color: var(--km-dark-muted) !important;
}
:global(html.kikoerumanager-dark .bonus-probe-hit) {
  background-color: var(--km-dark-surface-soft);
  border-color: var(--km-dark-border);
}
:global(html.kikoerumanager-dark .bonus-probe-cover) {
  background-color: var(--km-dark-surface-soft);
  border-color: var(--km-dark-border);
}
</style>
