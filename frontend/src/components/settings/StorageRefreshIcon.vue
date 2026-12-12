<template>
  <span class="storage-refresh-icon">
    <Transition name="storage-refresh-icon">
      <span :key="resultState" class="storage-refresh-icon__layer">
        <Check v-if="resultState === 'success'" :size="14" :stroke-width="2.4" />
        <X v-else-if="resultState === 'error'" :size="14" :stroke-width="2.4" />
        <RefreshCw v-else :size="14" :stroke-width="2.4" :class="{ 'animate-spin': loading }" />
      </span>
    </Transition>
  </span>
</template>

<script setup>
import { computed } from 'vue'
import { Check, RefreshCw, X } from 'lucide-vue-next'

const props = defineProps({
  state: { type: String, default: 'idle' },
  loading: { type: Boolean, default: false },
})

// 加载和空闲共用刷新图标，开始转圈时保持同一个 DOM 节点。
const resultState = computed(() => {
  if (props.loading) return 'refresh'
  return props.state === 'success' || props.state === 'error' ? props.state : 'refresh'
})
</script>

<style scoped>
.storage-refresh-icon {
  position: relative;
  display: inline-flex;
  width: 14px;
  height: 14px;
  flex: 0 0 14px;
}

.storage-refresh-icon__layer {
  position: absolute;
  inset: 0;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.storage-refresh-icon-enter-active,
.storage-refresh-icon-leave-active {
  transition: opacity 0.22s ease, transform 0.22s cubic-bezier(0.34, 1.56, 0.64, 1);
}

.storage-refresh-icon-enter-from,
.storage-refresh-icon-leave-to {
  opacity: 0;
  transform: scale(0.8);
}

@media (prefers-reduced-motion: reduce) {
  .storage-refresh-icon-enter-active,
  .storage-refresh-icon-leave-active {
    transition-duration: 0.01ms;
  }
}
</style>
