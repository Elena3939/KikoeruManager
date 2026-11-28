<template>
  <div class="single-profile-shell">
    <div class="profile-actions">
      <button
        type="button"
        class="primary-btn"
        :disabled="testingProfileId === profile.id"
        @click="$emit('test-profile', profile)"
      >
        <LoaderCircle v-if="testingProfileId === profile.id" :size="15" :stroke-width="2.5" class="spinning" />
        <PlugZap v-else :size="15" :stroke-width="2.5" />
        测试主连接
      </button>
    </div>
    <div class="field-grid two">
      <SettingsFieldCard label="连接 ID">
        <SettingsInput v-model="profile.id" placeholder="例如 synology-main" />
      </SettingsFieldCard>
      <SettingsFieldCard label="连接名称">
        <SettingsInput v-model="profile.name" placeholder="例如 主群晖连接" />
      </SettingsFieldCard>
    </div>

    <div class="field-grid two">
      <SettingsFieldCard label="群晖地址">
        <SettingsInput v-model="profile.base_url" placeholder="https://nas.example.com:5001" />
      </SettingsFieldCard>
      <SettingsFieldCard label="会话名">
        <SettingsInput v-model="profile.session_name" placeholder="FileStation" />
      </SettingsFieldCard>
    </div>

    <div class="field-grid three">
      <SettingsFieldCard label="用户名">
        <SettingsInput v-model="profile.username" placeholder="DSM 用户名" />
      </SettingsFieldCard>
      <SettingsFieldCard label="密码">
        <AnimatedPasswordInput v-model="profile.password" placeholder="DSM 密码" autocomplete="current-password" />
      </SettingsFieldCard>
      <SettingsFieldCard label="OTP 动态码">
        <SettingsInput v-model="profile.otp_code" placeholder="首次验证或重新验证时填写" />
      </SettingsFieldCard>
    </div>

    <div class="field-grid three">
      <SettingsFieldCard label="设备名称">
        <SettingsInput v-model="profile.device_name" placeholder="例如 KikoeruManager" />
      </SettingsFieldCard>
      <SettingsFieldCard label="设备令牌 ID">
        <SettingsInput v-model="profile.device_id" placeholder="测试成功后自动回填" />
      </SettingsFieldCard>
      <SettingsFieldCard label="超时（秒）">
        <SettingsNumberStepper v-model="profile.timeout" :min="5" :step="5" />
      </SettingsFieldCard>
    </div>

    <div class="toggle-row">
      <SettingsToggleRow
        :model-value="profile.enable_device_token"
        title="记住设备"
        @update:model-value="emitProfileFlag('enable_device_token', $event)"
      />
      <SettingsToggleRow
        :model-value="profile.verify_ssl"
        title="校验 TLS 证书"
        @update:model-value="emitProfileFlag('verify_ssl', $event)"
      />
    </div>

  </div>
</template>

<script setup>
import { LoaderCircle, PlugZap } from 'lucide-vue-next'
import AnimatedPasswordInput from '../common/AnimatedPasswordInput.vue'
import SettingsFieldCard from './SettingsFieldCard.vue'
import SettingsInput from './SettingsInput.vue'
import SettingsNumberStepper from './SettingsNumberStepper.vue'
import SettingsToggleRow from './SettingsToggleRow.vue'

defineProps({
  profile: { type: Object, required: true },
  testingProfileId: { type: String, default: '' }
})

const emit = defineEmits(['test-profile', 'update-profile-flag'])

function emitProfileFlag(key, value) {
  emit('update-profile-flag', { key, value })
}
</script>

<style scoped>
/* Flat 风：去所有独立字段卡/toggle卡，只靠 grid gap 与 space 划分字段与分组 */
.single-profile-shell {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.profile-actions { display: flex; justify-content: flex-end; }

/* 字段网格：平铺二列 / 三列，SettingsFieldCard 负责控件槽、label、hint排版 */
.field-grid {
  display: grid;
  gap: 14px 18px;
  align-items: start;
}

.field-grid.two   { grid-template-columns: repeat(2, minmax(0, 1fr)); }
.field-grid.three { grid-template-columns: repeat(3, minmax(0, 1fr)); }

/* toggle 行外层 grid：SettingsToggleRow 负责行内颜值，外层只负责二列排列 */
.toggle-row {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px 18px;
  align-items: start;
}

/* 主按钮：中性实体按钮，去掉胶质高光 */
.primary-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  height: 38px;
  padding: 0 18px;
  border-radius: 10px;
  border: 1px solid var(--set-primary-border);
  color: var(--set-primary-text);
  background: var(--set-primary-bg);
  box-shadow: none;
  font-size: 13px;
  font-weight: 600;
  letter-spacing: -0.1px;
  cursor: pointer;
  transition: all 0.3s cubic-bezier(0.34, 1.56, 0.64, 1);
}

.primary-btn:not(:disabled):hover {
  transform: translateY(-2px);
  background: var(--set-primary-bg-hover);
  box-shadow: 0 8px 18px -14px rgba(0, 0, 0, 0.55);
}

.primary-btn:not(:disabled):active {
  transform: translateY(0) scale(0.97);
}

.primary-btn:disabled { opacity: 0.55; cursor: not-allowed; }

.spinning {
  animation: spin 1s linear infinite;
}

@keyframes spin {
  to { transform: rotate(360deg); }
}

@media (max-width: 768px) {
  .field-grid.two,
  .field-grid.three,
  .toggle-row { grid-template-columns: 1fr; }
}

</style>
