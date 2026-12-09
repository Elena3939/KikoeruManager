<template>
  <section class="circle-task-result border-b border-slate-200 px-4 py-4">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <h3 class="m-0 flex items-center gap-2 text-sm font-semibold text-slate-900">
        <Activity :size="16" class="result-icon" />
        {{ active ? '执行进度' : '执行结果' }}
      </h3>
      <span v-if="result.mode" class="text-xs text-slate-500">{{ result.mode }}</span>
    </div>

    <div v-if="active" class="mt-3">
      <div class="flex items-baseline justify-between gap-3 text-xs text-slate-700">
        <span class="min-w-0 break-words">{{ item.current_step || item.status_label }}</span>
        <span class="font-semibold tabular-nums">{{ progress }}%</span>
      </div>
      <progress class="result-progress mt-2 block h-1.5 w-full" :value="progress" max="100" aria-label="任务进度" />
      <p v-if="result.context" class="mb-0 mt-1.5 text-xs text-slate-500">{{ result.context }}</p>
    </div>

    <dl v-if="cards.length" class="mb-0 mt-3 grid grid-cols-2 gap-2 md:grid-cols-4">
      <div v-for="[label, value] in cards" :key="label" class="result-metric min-w-0 rounded-[10px] border px-3 py-2.5">
        <dt class="text-xs text-slate-500">{{ label }}</dt>
        <dd class="m-0 mt-1 text-xl font-semibold tabular-nums text-slate-900">{{ formatter.format(value) }}</dd>
      </div>
    </dl>
    <p v-else-if="!active" class="mb-0 mt-3 text-xs text-slate-500">{{ item.status_label }} · 无统计数据</p>

    <dl v-if="facts.length" class="mb-0 mt-3 flex flex-wrap gap-x-5 gap-y-1.5 text-xs">
      <div v-for="[label, value] in facts" :key="label" class="flex items-baseline gap-1.5">
        <dt class="text-slate-500">{{ label }}</dt>
        <dd class="m-0 font-semibold tabular-nums text-slate-700">{{ formatter.format(value) }}</dd>
      </div>
    </dl>
    <p v-if="result.notice" class="result-notice mb-0 mt-3 flex items-start gap-2 rounded-[8px] border px-3 py-2 text-xs">
      <AlertTriangle :size="14" class="shrink-0" />
      <span>{{ result.notice }}</span>
    </p>
    <BonusProbeHits
      v-if="result.hits"
      :key="item.id"
      :hits="result.hits"
      :expected-count="result.hitCount"
    />
  </section>
</template>

<script setup>
import { computed } from 'vue'
import { Activity, AlertTriangle } from 'lucide-vue-next'
import BonusProbeHits from './BonusProbeHits.vue'
import { getCircleTaskResult } from './_circleTaskResult.js'

const props = defineProps({
  item: { type: Object, required: true },
  status: { type: String, required: true },
})

const formatter = new Intl.NumberFormat('zh-CN')
const active = computed(() => ['pending', 'processing', 'paused', 'waiting_retry'].includes(props.status))
const progress = computed(() => Math.min(100, Math.max(0, Number(props.item.progress) || 0)))
const result = computed(() => getCircleTaskResult(props.item))
const cards = computed(() => result.value.cards.filter(([, value]) => value != null))
const facts = computed(() => result.value.facts.filter(([, value]) => value != null))
</script>

<style scoped>
.result-icon { color: #0f766e; }
.result-metric { background: #f8fafc; border-color: #e2e8f0; }
.result-progress { accent-color: #0d9488; }
.result-notice { background: #fffbeb; border-color: #fde68a; color: #92400e; }

:global(html.kikoerumanager-dark .circle-task-result .result-icon) { color: #5eead4; }
:global(html.kikoerumanager-dark .circle-task-result .result-metric) {
  background: var(--km-dark-surface-soft);
  border-color: var(--km-dark-border);
}
:global(html.kikoerumanager-dark .circle-task-result .result-notice) {
  background: rgba(245, 158, 11, 0.1);
  border-color: rgba(245, 158, 11, 0.28);
  color: #fcd34d;
}
</style>
