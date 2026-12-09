<template>
  <div class="mt-4 border-t border-slate-200 pt-3">
    <div class="flex flex-wrap items-baseline gap-x-2 gap-y-1">
      <h4 class="m-0 text-sm font-semibold text-slate-900">命中特典</h4>
      <span class="text-xs tabular-nums text-slate-500">{{ hits.length }} 部</span>
    </div>
    <p v-if="!hits.length" class="mb-0 mt-2 text-xs text-slate-500">
      {{ expectedCount > 0 ? '这次任务没有保存可展示的特典编号。' : '本次未命中特典。' }}
    </p>
    <ul v-else class="m-0 mt-2 list-none divide-y divide-slate-200/60 p-0">
      <li v-for="hit in visibleHits" :key="hit.rjcode" class="flex min-w-0 items-center gap-3 py-2">
        <div class="bonus-probe-cover relative grid h-14 w-20 shrink-0 place-items-center overflow-hidden rounded-md border text-slate-400">
          <ImageIcon :size="18" aria-hidden="true" />
          <img
            v-if="hit.cover_url && !missingCovers.has(hit.cover_url)"
            :src="hit.cover_url"
            class="bonus-probe-cover absolute inset-0 h-full w-full object-contain"
            alt=""
            loading="lazy"
            decoding="async"
            @error="missingCovers.add(hit.cover_url)"
          />
        </div>
        <div class="min-w-0 flex-1">
          <p class="m-0 break-words text-sm font-medium leading-snug text-slate-900">{{ hit.title || hit.rjcode }}</p>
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
  background-color: #f1f5f9;
  border-color: #e2e8f0;
}
:global(html.kikoerumanager-dark .bonus-probe-cover) {
  background-color: var(--km-dark-surface-soft);
  border-color: var(--km-dark-border);
}
</style>
