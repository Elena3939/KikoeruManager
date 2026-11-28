<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ArrowRight, Check, Link2, List, MinusCircle, X } from 'lucide-vue-next'
import StatefulButton from '../ui/stateful-button.vue'

const visible = defineModel({ type: Boolean, default: false })
const props = defineProps({
  selectedCodes: { type: Array, default: () => [] },
  selectedWorks: { type: Array, default: () => [] },
  save: { type: Function, required: true },
})

const selectedId = ref(null)
const decisions = ref({})
const activeCandidateCode = ref('')
const activeAnchorCode = ref('')
const draggingCode = ref('')
const dropTargetCode = ref('')
const saving = ref(false)
const resizedWidth = ref(null)
const resizeOffsetX = ref(0)
let resizeState = null

const normalizedSelectedCodes = computed(() => new Set(
  props.selectedCodes.map(code => String(code || '').trim().toUpperCase()).filter(Boolean),
))
const selectedMode = computed(() => normalizedSelectedCodes.value.size > 0)
function workCode(work) {
  return String(work?.canonical_rjcode || work?.display_rjcode || work?.rjcode || '').trim().toUpperCase()
}

function isBonusWork(work) {
  return work?.is_bonus_work === true || work?.is_bonus_work === 1 || String(work?.is_bonus_work || '').toLowerCase() === 'true'
}

function workImage(work, code) {
  return String(
    work?.thumb_image_url || work?.image_url || work?.remote_image_url ||
    `/api/circle-completion/cover/${code}_sam.jpg`,
  ).trim()
}

const manualReview = computed(() => {
  if (!selectedMode.value || !props.selectedWorks.length) return null
  const selected = props.selectedWorks.filter(work => normalizedSelectedCodes.value.has(workCode(work)))
  const anchorCodes = new Set(selected.filter(work => !isBonusWork(work)).map(workCode).filter(Boolean))
  const anchors = {}
  for (const work of selected) {
    if (isBonusWork(work)) continue
    const code = workCode(work)
    if (!code) continue
    anchors[code] = {
      code,
      canonical: String(work.canonical_rjcode || code).trim().toUpperCase(),
      title: work.title || work.work_name || code,
      label: work.edition_label || work.variant_label || '',
      lang: work.lang || work.language || '',
      kind: work.work_type || work.kind || '',
      already_assigned: Boolean(work.has_bonus),
      work,
    }
  }
  const candidates = selected.filter(isBonusWork).map(work => {
    const code = workCode(work)
    const possibleParent = [
      work.bonus_parent_rjcode,
      work.bonus_parent?.canonical_rjcode,
      ...(Array.isArray(work.linked_rjcodes) ? work.linked_rjcodes : []),
    ].map(value => String(value || '').trim().toUpperCase()).find(value => anchorCodes.has(value)) || null
    return {
      rjcode: code,
      title: work.title || work.work_name || code,
      parent: possibleParent,
      skipped: false,
      work,
    }
  }).filter(item => item.rjcode)
  return {
    id: 'manual-selection',
    manual: true,
    date: '手动选择',
    revision: '',
    anchors,
    candidates,
    selected_count: selected.length,
  }
})
const visibleReviews = computed(() => {
  return manualReview.value ? [manualReview.value] : []
})
const current = computed(() => visibleReviews.value.find(review => review.id === selectedId.value) || visibleReviews.value[0])
const candidates = computed(() => current.value?.candidates || [])
const anchors = computed(() => Object.entries(current.value?.anchors || {})
  .map(([code, anchor]) => ({ code, ...anchor }))
  .sort((a, b) => Number(a.already_assigned) - Number(b.already_assigned) || a.code.localeCompare(b.code)))
const activeCandidate = computed(() => candidates.value.find(item => item.rjcode === activeCandidateCode.value) || null)
const hasChanges = computed(() => Object.keys(decisions.value).length > 0)
const changedCount = computed(() => Object.keys(decisions.value).length)
const dialogStyle = computed(() => {
  if (!resizedWidth.value) return {}
  return {
    width: `${resizedWidth.value}px`,
    transform: `translateX(${resizeOffsetX.value}px)`,
  }
})

const kinds = { asmr: 'ASMR', animation: '动画', bundle: '整合' }

function initial(candidate) {
  return candidate.parent || (candidate.skipped ? 'skip' : null)
}

function assignmentOf(candidate) {
  return Object.prototype.hasOwnProperty.call(decisions.value, candidate.rjcode)
    ? decisions.value[candidate.rjcode]
    : initial(candidate)
}

function anchorByCode(code) {
  return anchors.value.find(anchor => anchor.code === code) || null
}

function anchorLabel(code) {
  if (code === 'skip') return '标记为不分配'
  const anchor = anchorByCode(code)
  if (!anchor) return code || '等待选择本体作品'
  return [anchor.code, anchor.title || anchor.label || kinds[anchor.kind]].filter(Boolean).join(' · ')
}

function assign(candidate, value) {
  if (!candidate) return
  if (value === initial(candidate)) {
    const next = { ...decisions.value }
    delete next[candidate.rjcode]
    decisions.value = next
  } else {
    decisions.value = { ...decisions.value, [candidate.rjcode]: value }
  }
  activeCandidateCode.value = ''
  activeAnchorCode.value = ''
  dropTargetCode.value = ''
}

function clearAssignment(candidate) {
  assign(candidate, null)
}

function selectCandidate(candidate) {
  if (activeAnchorCode.value) {
    assign(candidate, activeAnchorCode.value)
    return
  }
  activeCandidateCode.value = candidate.rjcode
}

function selectAnchor(anchor) {
  if (activeCandidate.value) {
    assign(activeCandidate.value, anchor.code)
    return
  }
  activeAnchorCode.value = activeAnchorCode.value === anchor.code ? '' : anchor.code
}

function assignedCount(code) {
  return candidates.value.reduce((count, candidate) => count + (assignmentOf(candidate) === code ? 1 : 0), 0)
}

function assignedCandidates(code) {
  return candidates.value.filter(candidate => assignmentOf(candidate) === code)
}

function startDrag(candidate) {
  draggingCode.value = candidate.rjcode
  activeCandidateCode.value = candidate.rjcode
}

function stopDrag() {
  draggingCode.value = ''
  dropTargetCode.value = ''
}

function dragOver(anchor) {
  dropTargetCode.value = anchor.code
}

function dropOnAnchor(anchor) {
  const candidate = candidates.value.find(item => item.rjcode === draggingCode.value) || activeCandidate.value
  assign(candidate, anchor.code)
  stopDrag()
}

function clampDialogWidth(value) {
  const max = Math.max(760, window.innerWidth - 48)
  return Math.min(max, Math.max(760, Math.round(value)))
}

function startResize(event, side) {
  if (event.button !== 0 || saving.value) return
  const dialog = event.currentTarget?.closest('.el-dialog')
  if (!dialog) return
  const rect = dialog.getBoundingClientRect()
  resizeState = {
    side,
    startX: event.clientX,
    startWidth: rect.width,
    startOffsetX: resizeOffsetX.value,
  }
  resizedWidth.value = rect.width
  document.body.style.userSelect = 'none'
  window.addEventListener('pointermove', handleResize)
  window.addEventListener('pointerup', stopResize, { once: true })
}

function handleResize(event) {
  if (!resizeState) return
  const delta = resizeState.side === 'left'
    ? resizeState.startX - event.clientX
    : event.clientX - resizeState.startX
  const nextWidth = clampDialogWidth(resizeState.startWidth + delta)
  const effectiveDelta = nextWidth - resizeState.startWidth
  resizedWidth.value = nextWidth
  const offsetDelta = resizeState.side === 'right' ? effectiveDelta / 2 : -effectiveDelta / 2
  resizeOffsetX.value = resizeState.startOffsetX + offsetDelta
}

function stopResize() {
  resizeState = null
  document.body.style.userSelect = ''
  window.removeEventListener('pointermove', handleResize)
  window.removeEventListener('pointerup', stopResize)
}

onBeforeUnmount(stopResize)

async function submit() {
  if (!hasChanges.value || saving.value || !current.value) return
  const assignments = Object.fromEntries(Object.entries(decisions.value).map(([code, value]) => [code, value === 'skip' ? null : value]))
  saving.value = true
  try {
    await props.save(assignments)
  } finally {
    saving.value = false
  }
}

watch([visible, () => props.selectedCodes, () => props.selectedWorks], () => {
  if (visible.value && visibleReviews.value.length && !visibleReviews.value.some(review => review.id === selectedId.value)) {
    selectedId.value = visibleReviews.value[0].id
  }
}, { immediate: true })

watch(visible, isOpen => {
  if (!isOpen) {
    stopResize()
    resizeOffsetX.value = 0
  }
})

watch(() => [current.value?.id, current.value?.revision], () => {
  decisions.value = {}
  activeCandidateCode.value = ''
  activeAnchorCode.value = ''
  draggingCode.value = ''
  dropTargetCode.value = ''
})
</script>

<template>
  <el-dialog
    v-model="visible"
    title="分配特典"
    width="1180px"
    align-center
    append-to-body
    modal-class="bonus-assignment-overlay"
    :style="dialogStyle"
    class="mobile-full-dialog bonus-assignment-dialog"
    :close-on-click-modal="false"
    :close-on-press-escape="!saving"
    :show-close="!saving"
  >
    <div class="assignment-resize-handle is-left" aria-hidden="true" @pointerdown.prevent="startResize($event, 'left')" />
    <div class="assignment-resize-handle is-right" aria-hidden="true" @pointerdown.prevent="startResize($event, 'right')" />
    <template v-if="current">
      <div class="assignment-shell">
        <div class="assignment-toolbar">
          <div class="assignment-toolbar-heading">
            <span class="assignment-eyebrow">手动挂载</span>
            <strong><List :size="16" />{{ current.date }}</strong>
          </div>
          <div class="assignment-flow-summary" aria-label="挂载关系">
            <span class="flow-count"><List :size="13" />{{ candidates.length }} 个特典</span>
            <ArrowRight :size="15" class="flow-arrow" />
            <span class="flow-count is-anchor"><List :size="13" />{{ anchors.length }} 个本体</span>
          </div>
        </div>

        <div class="assignment-workspace">
          <section class="assignment-panel assignment-candidate-panel">
            <div class="assignment-panel-heading">
              <div>
                <span class="assignment-panel-kicker"><List :size="12" />特典</span>
                <strong>待挂载</strong>
              </div>
              <span class="assignment-count">{{ candidates.length }} 项</span>
            </div>
            <div class="assignment-list">
              <button
                v-for="candidate in candidates"
                :key="candidate.rjcode"
                type="button"
                class="assignment-candidate"
                :class="{ 'is-active': activeCandidateCode === candidate.rjcode, 'is-dragging': draggingCode === candidate.rjcode, 'is-assigned': assignmentOf(candidate) && assignmentOf(candidate) !== 'skip' }"
                draggable="true"
                :disabled="saving"
                @click="selectCandidate(candidate)"
                @dragstart="startDrag(candidate)"
                @dragend="stopDrag"
              >
                <img :src="workImage(candidate.work, candidate.rjcode)" :alt="candidate.rjcode" width="48" height="48" />
                <span class="candidate-main">
                  <strong>{{ candidate.rjcode }}</strong>
                  <span class="candidate-title">{{ candidate.title || '未命名特典' }}</span>
                  <span class="candidate-status" :class="{ 'is-assigned': assignmentOf(candidate) && assignmentOf(candidate) !== 'skip' }">
                    <Link2 v-if="assignmentOf(candidate) && assignmentOf(candidate) !== 'skip'" :size="12" />
                    {{ assignmentOf(candidate) && assignmentOf(candidate) !== 'skip' ? anchorLabel(assignmentOf(candidate)) : '未挂载' }}
                  </span>
                </span>
                <Check v-if="assignmentOf(candidate) && assignmentOf(candidate) !== 'skip'" class="candidate-check" :size="16" />
                <MinusCircle v-else-if="assignmentOf(candidate) === 'skip'" class="candidate-skip" :size="16" />
              </button>
            </div>
          </section>

          <section class="assignment-panel assignment-anchor-panel">
            <div class="assignment-panel-heading">
              <div>
                <span class="assignment-panel-kicker"><List :size="12" />本体</span>
                <strong>挂载目标</strong>
              </div>
              <span class="assignment-count">{{ anchors.length }} 项</span>
            </div>
            <div class="assignment-list anchor-list">
              <button
                v-for="anchor in anchors"
                :key="anchor.code"
                type="button"
                class="assignment-anchor"
                :class="{ 'is-active': activeAnchorCode === anchor.code, 'is-drop-target': dropTargetCode === anchor.code, 'is-assigned': assignedCount(anchor.code) > 0 }"
                :disabled="saving"
                @click="selectAnchor(anchor)"
                @dragover.prevent="dragOver(anchor)"
                @dragleave="dropTargetCode = ''"
                @drop.prevent="dropOnAnchor(anchor)"
              >
                <img :src="workImage(anchor.work, anchor.code)" :alt="anchor.code" class="anchor-cover" width="38" height="38" />
                <span class="anchor-main">
                  <strong>{{ anchor.code }}</strong>
                  <small>{{ anchor.title || '选择此作品作为挂载目标' }}</small>
                  <span v-if="assignedCandidates(anchor.code).length" class="anchor-linked-bonuses">
                    <span
                      v-for="candidate in assignedCandidates(anchor.code)"
                      :key="candidate.rjcode"
                      class="anchor-linked-bonus"
                    >
                      <img :src="workImage(candidate.work, candidate.rjcode)" :alt="candidate.rjcode" width="24" height="24" />
                      <span class="anchor-linked-bonus-copy">
                        <strong>{{ candidate.rjcode }}</strong>
                        <small>{{ candidate.title || '未命名特典' }}</small>
                      </span>
                      <span
                        class="anchor-linked-bonus-remove"
                        role="button"
                        tabindex="0"
                        title="取消挂载"
                        :aria-label="`取消挂载 ${candidate.rjcode}`"
                        @click.stop="clearAssignment(candidate)"
                        @keydown.enter.stop.prevent="clearAssignment(candidate)"
                        @keydown.space.stop.prevent="clearAssignment(candidate)"
                      >
                        <X :size="12" />
                      </span>
                    </span>
                  </span>
                </span>
                <span class="anchor-assigned-count" :class="{ 'is-assigned': assignedCount(anchor.code) }">
                  <Link2 v-if="assignedCount(anchor.code)" :size="13" />{{ assignedCount(anchor.code) || '空' }}
                </span>
              </button>
            </div>
          </section>
        </div>
      </div>
    </template>
    <el-empty v-else :description="selectedMode ? '选中的作品中没有可挂载的特典，请至少选择一个特典和一个本体' : '没有待分配的特典'" :image-size="64" />

    <template #footer>
      <div class="assignment-actions">
        <span v-if="changedCount" class="assignment-change-count">已修改 {{ changedCount }} 项</span>
        <button type="button" class="page-head-btn" :disabled="saving" @click="visible = false">关闭</button>
        <StatefulButton
          v-if="current"
          unstyled
          class="page-head-btn is-primary"
          :show-default-icons="false"
          :disabled="!hasChanges || saving"
          @click="submit"
        >
          <Check :size="15" />保存分配
        </StatefulButton>
      </div>
    </template>
  </el-dialog>
</template>

<style scoped>
.assignment-shell { display: flex; flex: 1; flex-direction: column; min-height: 0; gap: 14px; }
.assignment-toolbar { display: grid; grid-template-columns: auto minmax(0, 1fr); gap: 12px 20px; align-items: center; padding-bottom: 12px; border-bottom: 1px solid var(--bonus-border-soft); }
.assignment-toolbar-heading { display: grid; gap: 5px; }
.assignment-toolbar-heading strong { display: inline-flex; align-items: center; gap: 7px; color: var(--bonus-text-strong); font-size: 14px; }
.assignment-eyebrow, .assignment-panel-kicker { color: var(--bonus-text-muted); font-size: 11px; letter-spacing: .04em; }
.assignment-panel-kicker { display: inline-flex; align-items: center; gap: 5px; }
.assignment-flow-summary { display: flex; align-items: center; justify-content: flex-end; gap: 8px; min-width: 0; }
.flow-count { display: inline-flex; align-items: center; gap: 5px; min-height: 28px; padding: 4px 9px; border: 1px solid var(--bonus-border); border-radius: 999px; background: var(--bonus-primary-soft); color: var(--bonus-primary); font-size: 11px; white-space: nowrap; }
.flow-count.is-anchor { background: var(--bonus-surface-soft); color: var(--bonus-text); }
.flow-arrow { color: var(--bonus-text-muted); }
.review-tabs { display: flex; gap: 7px; min-width: 0; overflow-x: auto; padding: 2px; scrollbar-width: thin; scrollbar-color: var(--bonus-scroll-thumb) transparent; }
.review-tab { display: inline-flex; align-items: center; gap: 7px; flex: 0 0 auto; min-height: 32px; padding: 6px 10px; border: 1px solid var(--bonus-border); border-radius: 8px; background: var(--bonus-surface-soft); color: var(--bonus-text); cursor: pointer; transition: all .3s cubic-bezier(.34,1.56,.64,1); }
.review-tab small { color: var(--bonus-text-muted); font-size: 11px; }
.review-tab:hover:not(:disabled), .review-tab.is-active { border-color: var(--bonus-primary); background: var(--bonus-primary-soft); color: var(--bonus-primary); transform: translateY(-1px); }
.review-tab:disabled { cursor: not-allowed; opacity: .55; }
.assignment-workspace { display: grid; flex: 1; grid-template-columns: minmax(0, .92fr) minmax(0, 1.08fr); gap: 14px; min-height: 0; overflow: hidden; }
.assignment-panel { display: flex; min-width: 0; min-height: 0; flex-direction: column; padding: 12px; border: 1px solid var(--bonus-border); border-radius: 12px; background: var(--bonus-surface-soft); overflow: hidden; }
.assignment-panel-heading { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 9px; }
.assignment-panel-heading > div { display: grid; gap: 2px; }
.assignment-panel-heading strong { color: var(--bonus-text-strong); font-size: 14px; }
.assignment-count, .anchor-assigned-count { color: var(--bonus-text-muted); font-size: 11px; white-space: nowrap; }
.assignment-list { display: grid; flex: 1; align-content: start; gap: 7px; min-height: 0; overflow-x: hidden; overflow-y: auto; padding: 12px 3px; scrollbar-width: thin; scrollbar-color: var(--bonus-scroll-thumb) transparent; overscroll-behavior: contain; scrollbar-gutter: stable; }
.assignment-list::-webkit-scrollbar, .review-tabs::-webkit-scrollbar { width: 7px; height: 7px; }
.assignment-list::-webkit-scrollbar-track, .review-tabs::-webkit-scrollbar-track { background: transparent; }
.assignment-list::-webkit-scrollbar-thumb, .review-tabs::-webkit-scrollbar-thumb { border: 2px solid transparent; border-radius: 999px; background: var(--bonus-scroll-thumb); background-clip: padding-box; }
.assignment-candidate, .assignment-anchor { position: relative; display: flex; align-items: center; gap: 10px; width: 100%; min-width: 0; padding: 9px 10px; border: 1px solid var(--bonus-border); border-radius: 9px; background: var(--bonus-surface); color: var(--bonus-text); text-align: left; cursor: pointer; transition: all .3s cubic-bezier(.34,1.56,.64,1); }
.assignment-candidate { cursor: grab; }
.assignment-candidate:active { cursor: grabbing; }
.assignment-candidate:hover:not(:disabled), .assignment-anchor:hover:not(:disabled), .assignment-candidate.is-active, .assignment-anchor.is-active, .assignment-anchor.is-drop-target {
  z-index: 2;
  border-color: var(--bonus-primary);
  background: var(--bonus-primary-soft);
  transform: translateY(-1px);
}
.assignment-candidate.is-active, .assignment-anchor.is-active, .assignment-anchor.is-drop-target {
  z-index: 3;
  border-color: color-mix(in srgb, var(--bonus-primary) 72%, var(--bonus-border));
  background: var(--bonus-surface);
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--bonus-primary) 16%, transparent), 0 5px 14px color-mix(in srgb, var(--bonus-primary) 10%, transparent);
  transform: translateY(-1px);
}
.assignment-candidate.is-assigned, .assignment-anchor.is-assigned { border-color: color-mix(in srgb, var(--bonus-primary) 42%, var(--bonus-border)); }
.assignment-candidate:active:not(:disabled), .assignment-anchor:active:not(:disabled) { transform: translateY(-1px) scale(.98); }
.assignment-candidate:disabled, .assignment-anchor:disabled { cursor: not-allowed; opacity: .58; }
.assignment-candidate.is-dragging { opacity: .5; }
.assignment-candidate img { flex: 0 0 48px; width: 48px; height: 48px; object-fit: contain; border-radius: 7px; background: var(--bonus-surface-muted); }
.candidate-main, .anchor-main { display: grid; min-width: 0; gap: 3px; }
.candidate-main { flex: 1; }
.candidate-main strong, .anchor-main strong { color: var(--bonus-text-strong); font-size: 13px; }
.candidate-title, .anchor-main span, .anchor-main small { overflow: hidden; color: var(--bonus-text-muted); font-size: 11px; line-height: 1.4; text-overflow: ellipsis; white-space: nowrap; }
.candidate-status { display: inline-flex; align-items: center; gap: 4px; overflow: hidden; color: var(--bonus-text-muted); font-size: 11px; text-overflow: ellipsis; white-space: nowrap; }
.candidate-status.is-assigned { color: var(--bonus-primary); }
.candidate-check { flex: 0 0 auto; color: var(--bonus-primary); }
.candidate-skip { flex: 0 0 auto; color: var(--bonus-text-muted); }
.anchor-cover { flex: 0 0 38px; width: 38px; height: 38px; object-fit: cover; border-radius: 7px; background: var(--bonus-surface-muted); }
.anchor-main { flex: 1; }
.anchor-assigned-count { display: inline-flex; align-items: center; gap: 4px; min-width: 28px; justify-content: flex-end; color: var(--bonus-text-muted); font-size: 11px; white-space: nowrap; }
.anchor-assigned-count.is-assigned { color: var(--bonus-primary); }
.anchor-linked-bonuses { display: grid; gap: 4px; margin-top: 5px; padding: 5px 6px; border: 1px solid color-mix(in srgb, var(--bonus-primary) 24%, transparent); border-radius: 7px; background: var(--bonus-primary-soft); white-space: normal !important; }
.anchor-linked-bonus { display: flex; align-items: center; gap: 6px; min-width: 0; color: var(--bonus-primary) !important; font-size: 10px !important; line-height: 1.2; white-space: normal !important; }
.anchor-linked-bonus img { flex: 0 0 24px; width: 24px; height: 24px; object-fit: cover; border-radius: 5px; background: var(--bonus-surface-muted); }
.anchor-linked-bonus-copy { display: grid; min-width: 0; gap: 1px; flex: 1; }
.anchor-linked-bonus strong { overflow: hidden; color: var(--bonus-primary); font-size: 10px; text-overflow: ellipsis; white-space: nowrap; }
.anchor-linked-bonus small { overflow: hidden; color: var(--bonus-text-muted); font-size: 10px; line-height: 1.2; text-overflow: ellipsis; white-space: nowrap; }
.anchor-linked-bonus-remove {
  display: grid;
  place-items: center;
  flex: 0 0 auto;
  width: 22px;
  height: 22px;
  border-radius: 6px;
  color: var(--bonus-text-muted);
  cursor: pointer;
  transition: all .3s cubic-bezier(.34, 1.56, .64, 1);
}
.anchor-linked-bonus-remove:hover { background: color-mix(in srgb, #ef4444 12%, transparent); color: #dc2626; transform: translateY(-1px) scale(1.04); }
.anchor-linked-bonus-remove:active { transform: scale(.94); }
.anchor-linked-bonus-remove:focus, .anchor-linked-bonus-remove:focus-visible { outline: none; box-shadow: none; }
.assignment-anchor.is-drop-target .anchor-cover, .assignment-anchor.is-active .anchor-cover { box-shadow: inset 0 0 0 2px var(--bonus-primary-soft); }
.assignment-actions { display: flex; align-items: center; justify-content: flex-end; gap: 9px; }
.assignment-change-count { margin-right: auto; color: var(--bonus-text-muted); font-size: 12px; }
.page-head-btn { display: inline-flex; align-items: center; justify-content: center; gap: 6px; min-height: 34px; padding: 6px 13px; border: 1px solid var(--bonus-border-strong); border-radius: 8px; background: var(--bonus-surface); color: var(--bonus-text); font-size: 13px; cursor: pointer; transition: all .3s cubic-bezier(.34,1.56,.64,1); }
.page-head-btn.is-primary { border-color: color-mix(in srgb, var(--bonus-primary) 48%, transparent); background: var(--bonus-primary-soft); color: var(--bonus-primary); }
.page-head-btn:hover:not(:disabled) { border-color: var(--bonus-primary); transform: translateY(-2px) scale(1.02); }
.page-head-btn:active:not(:disabled) { transform: scale(.96); }
.page-head-btn:disabled { cursor: not-allowed; opacity: .5; }
.page-head-btn :deep(.stateful-button__label) { display: inline-flex; align-items: center; gap: 6px; }
.bonus-assignment-dialog :is(button, [tabindex]):focus, .bonus-assignment-dialog :is(button, [tabindex]):focus-visible { outline: none; box-shadow: none; }
.assignment-resize-handle {
  position: absolute;
  top: 0;
  bottom: 0;
  z-index: 20;
  width: 12px;
  cursor: ew-resize;
  touch-action: none;
}
.assignment-resize-handle::after {
  content: '';
  position: absolute;
  top: 50%;
  width: 2px;
  height: 42px;
  border-radius: 999px;
  background: color-mix(in srgb, var(--bonus-primary) 44%, transparent);
  opacity: 0;
  transform: translateY(-50%);
  transition: opacity .2s ease;
}
.assignment-resize-handle:hover::after { opacity: 1; }
.assignment-resize-handle.is-left { left: 0; }
.assignment-resize-handle.is-left::after { left: 0; }
.assignment-resize-handle.is-right { right: 0; }
.assignment-resize-handle.is-right::after { right: 0; }

:global(.bonus-assignment-overlay .el-overlay-dialog) {
  display: flex;
  align-items: center;
  justify-content: center;
  box-sizing: border-box;
  height: 100dvh;
  min-height: 100%;
  padding: 24px;
  overflow: auto;
}

:global(.bonus-assignment-dialog.el-dialog) {
  --bonus-surface: #fff;
  --bonus-surface-soft: #f8fafc;
  --bonus-surface-muted: #eef2f7;
  --bonus-border: #e2e8f0;
  --bonus-border-soft: #edf1f5;
  --bonus-border-strong: #cbd5e1;
  --bonus-text: #334155;
  --bonus-text-strong: #111827;
  --bonus-text-muted: #64748b;
  --bonus-primary: #2563eb;
  --bonus-primary-soft: #eff6ff;
  --bonus-warning: #d97706;
  --bonus-scroll-thumb: #aab7c8;
  box-sizing: border-box;
  display: flex;
  flex-direction: column;
  padding: 0;
  width: min(1180px, calc(100vw - 48px));
  min-width: min(760px, calc(100vw - 24px));
  max-width: calc(100vw - 24px);
  height: min(760px, calc(100dvh - 48px));
  max-height: calc(100dvh - 48px);
  margin: 0;
  resize: none;
  overflow: hidden;
  border: 1px solid var(--bonus-border);
  border-radius: 14px;
  background: var(--bonus-surface);
  color: var(--bonus-text);
  box-shadow: 0 20px 56px rgb(15 23 42 / 18%);
}
:global(.bonus-assignment-dialog .el-dialog__header) { display: block; flex: 0 0 auto; margin-right: 0; padding: 17px 20px 13px; border-bottom: 1px solid var(--bonus-border-soft); }
:global(.bonus-assignment-dialog .el-dialog__title) { color: var(--bonus-text-strong); font-size: 16px; font-weight: 700; }
:global(.bonus-assignment-dialog .el-dialog__headerbtn) { top: 14px; right: 15px; }
:global(.bonus-assignment-dialog .el-dialog__body) { display: flex; flex: 1; min-height: 0; overflow: visible; padding: 16px 20px; background: var(--bonus-surface); }
:global(.bonus-assignment-dialog .el-dialog__footer) { flex: 0 0 auto; padding: 12px 20px 16px; border-top: 1px solid var(--bonus-border-soft); background: var(--bonus-surface); }
:global(html.kikoerumanager-dark .bonus-assignment-dialog.el-dialog), :global(body.kikoerumanager-dark .bonus-assignment-dialog.el-dialog) {
  --bonus-surface: #17191d;
  --bonus-surface-soft: #202226;
  --bonus-surface-muted: #292c32;
  --bonus-border: rgba(255, 255, 255, .11);
  --bonus-border-soft: rgba(255, 255, 255, .08);
  --bonus-border-strong: rgba(148, 163, 184, .34);
  --bonus-text: rgba(244, 244, 245, .86);
  --bonus-text-strong: #fff;
  --bonus-text-muted: rgba(212, 212, 216, .68);
  --bonus-primary: #93c5fd;
  --bonus-primary-soft: rgba(59, 130, 246, .16);
  --bonus-warning: #fbbf24;
  --bonus-scroll-thumb: #596579;
  border-color: var(--bonus-border);
  box-shadow: 0 20px 56px rgb(0 0 0 / 44%);
}
:global(html.kikoerumanager-dark .bonus-assignment-dialog .el-dialog__header), :global(html.kikoerumanager-dark .bonus-assignment-dialog .el-dialog__body), :global(html.kikoerumanager-dark .bonus-assignment-dialog .el-dialog__footer), :global(body.kikoerumanager-dark .bonus-assignment-dialog .el-dialog__header), :global(body.kikoerumanager-dark .bonus-assignment-dialog .el-dialog__body), :global(body.kikoerumanager-dark .bonus-assignment-dialog .el-dialog__footer) { border-color: var(--bonus-border-soft); background: var(--bonus-surface); }
:global(html.kikoerumanager-dark .bonus-assignment-dialog .el-dialog__close), :global(body.kikoerumanager-dark .bonus-assignment-dialog .el-dialog__close) { color: var(--bonus-text-muted); }

@media (max-width: 760px) {
  .assignment-toolbar { grid-template-columns: 1fr; align-items: start; }
  .assignment-flow-summary { justify-content: flex-start; }
  .assignment-workspace { grid-template-columns: 1fr; }
  .assignment-list { max-height: 32vh; }
}
@media (min-width: 641px) and (max-height: 860px) {
  :global(.bonus-assignment-overlay .el-overlay-dialog) { align-items: flex-start; }
  :global(.bonus-assignment-dialog.el-dialog) { margin: 24px auto; }
}
@media (max-width: 640px) {
  :global(.bonus-assignment-overlay .el-overlay-dialog) { align-items: stretch; padding: 0; }
  :global(.bonus-assignment-dialog.el-dialog) { display: flex; flex-direction: column; width: 100vw; height: 100vh; max-height: 100vh; min-width: 0; margin: 0; resize: none; }
  :global(.bonus-assignment-dialog .el-dialog__body) { height: auto !important; overflow: auto; }
  .assignment-shell, .assignment-workspace { flex: initial; }
  .assignment-list { max-height: 32vh; overflow-y: auto; }
  .assignment-actions { flex-wrap: wrap; }
}
</style>
