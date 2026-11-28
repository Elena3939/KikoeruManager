<template>
  <input
    class="settings-input"
    :class="{ 'is-mono': mono }"
    :type="type"
    :value="modelValue"
    :placeholder="placeholder"
    :readonly="readonly"
    :autocomplete="autocomplete"
    @input="onInput"
  >
</template>

<script setup>
/* 设置页统一文本输入：高度 / 圆角 / 边框 / 聚焦态只在这里写一份。 */
const props = defineProps({
  modelValue: { type: [String, Number], default: '' },
  type: { type: String, default: 'text' },
  placeholder: { type: String, default: '' },
  readonly: { type: Boolean, default: false },
  mono: { type: Boolean, default: false },
  autocomplete: { type: String, default: 'off' },
})

const emit = defineEmits(['update:modelValue', 'input'])

function onInput(event) {
  if (props.readonly) return
  emit('update:modelValue', event.target.value)
  emit('input', event)
}
</script>

<style scoped>
.settings-input {
  width: 100%;
  min-height: 34px;
  padding: 0 10px;
  border: 1px solid var(--set-border);
  outline: none;
  border-radius: 8px;
  background: var(--set-field-bg);
  color: var(--set-text-strong);
  font-size: 12.5px;
  line-height: 1.35;
  transition: border-color 0.18s ease, box-shadow 0.18s ease;
}

.settings-input.is-mono { font-family: ui-monospace, SFMono-Regular, Consolas, monospace; }
.settings-input:hover { border-color: var(--set-border-strong); }
.settings-input:focus { border-color: var(--set-border-strong); box-shadow: 0 0 0 3px var(--set-focus-ring); }
.settings-input::placeholder { color: var(--set-text-subtle); }
.settings-input[readonly] { background: var(--set-surface-muted); color: var(--set-text-muted); cursor: default; }
</style>
