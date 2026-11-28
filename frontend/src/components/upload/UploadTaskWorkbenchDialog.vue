<template>
  <DownloadTaskWorkbenchDialog
    :visible="visible"
    :tasks="mappedTasks"
    :refreshing="refreshing"
    :retrying-keys="retryingKeys"
    title="Upload Manager"
    subtitle="库存上传任务"
    empty-title="暂无符合筛选的上传任务"
    source-path-label="来源目录"
    :show-download-metrics="false"
    :show-upload-eta="showUploadEta"
    :prefer-upload-icon="true"
    transfer-mode="upload"
    :merge-tasks="false"
    :compact="true"
    :enable-task-dismiss="dismissible"
    @update:visible="emit('update:visible', $event)"
    @refresh="emit('refresh')"
    @background="emit('background')"
    @close="emit('close')"
    @pause-task="emit('pause-task', $event)"
    @resume-task="emit('resume-task', $event)"
    @cancel-task="emit('cancel-task', $event)"
    @retry-task="emit('retry-task', $event)"
    @dismiss-task="emit('dismiss-task', $event)"
  >
    <template v-if="$slots['transfer-content']" #transfer-content><slot name="transfer-content" /></template>
    <template v-if="$slots['task-detail']" #task-detail="scope"><slot name="task-detail" v-bind="scope" /></template>
  </DownloadTaskWorkbenchDialog>
</template>

<script setup>
import { computed } from 'vue'
import DownloadTaskWorkbenchDialog from '../download/DownloadTaskWorkbenchDialog.vue'

const props = defineProps({
  dismissible: { type: Boolean, default: false },
  visible: { type: Boolean, default: false },
  tasks: { type: Array, default: () => [] },
  refreshing: { type: Boolean, default: false },
  showUploadEta: { type: Boolean, default: true },
  retryingKeys: { type: Array, default: () => [] },
})

const emit = defineEmits(['update:visible', 'refresh', 'background', 'close', 'pause-task', 'resume-task', 'cancel-task', 'retry-task', 'dismiss-task'])

function clampActiveUploadPercent(transferredBytes, totalBytes, status, fallbackProgress = 0) {
  const normalizedStatus = String(status || '')
  const total = Math.max(0, Number(totalBytes || 0))
  const transferred = Math.max(0, Number(transferredBytes || 0))

  if (normalizedStatus === 'completed') return 100
  if (total <= 0) return Math.max(0, Math.min(99, Math.floor(Number(fallbackProgress || 0))))

  const rawPercent = Math.max(0, Math.min(100, Math.floor((Math.min(transferred, total) / total) * 100)))
  if (transferred < total) return Math.min(rawPercent, 99)
  return Math.min(rawPercent, 99)
}

const mappedTasks = computed(() => {
  return (Array.isArray(props.tasks) ? props.tasks : []).map((task) => {
    const metadata = task?.task_metadata || {}
    const isBaidu = (task.task_type || metadata.task_kind) === 'baidu_netdisk_upload'
    const selectedPaths = metadata.selected_paths?.length ? metadata.selected_paths : (metadata.source_paths || [])
    const sourceBasePath = String(metadata.source_base_path || task?.source_path || '').trim()
    const selectedDirCount = Number(metadata.selected_dir_count || selectedPaths.length || 0)
    const targetPath = String(metadata.remote_dir || metadata.target_path || '').trim()
    const finalOutputPath = String(metadata.final_output_path || task?.output_path || '').trim()
    const uploadRuntime = task?.upload_runtime || {}
    const currentRelativePath = String(uploadRuntime.current_relative_path || '').trim()
    const currentSpeed = task.status === 'processing'
      ? Number(uploadRuntime.backend_speed_bytes_per_sec ?? uploadRuntime.speed_bytes_per_sec ?? 0)
      : 0
    const currentUploadedBytes = Number(uploadRuntime.current_file_uploaded_bytes || 0)
    const totalBytes = Number(uploadRuntime.total_bytes || 0)
    const transferredBytes = Number(uploadRuntime.transferred_bytes || 0)

    const uploadFiles = (Array.isArray(task?.upload_files) ? task.upload_files : []).map((file) => {
      const relativePath = String(file?.relative_path || '').trim()
      const sizeBytes = Number(file?.size || file?.size_bytes || 0)
      const currentSource = String(uploadRuntime.current_source_dir || '').replaceAll('\\', '/').replace(/\/$/, '')
      const rowSource = String(file?.source_dir || '').replaceAll('\\', '/').replace(/\/$/, '')
      const isCurrent = relativePath && relativePath === currentRelativePath && (!currentSource || !rowSource || currentSource === rowSource)
      const fileStatus = String(file?.status || '')
      const isSkipped = fileStatus === 'skipped'
      const isCompleted = fileStatus === 'completed' || (!isSkipped && !['failed', 'cancelled', 'paused'].includes(fileStatus) && Number(file?.progress || 0) >= 100)
      return {
        id: file.id,
        relative_path: relativePath,
        name: String(file?.name || relativePath || '').trim(),
        size_bytes: sizeBytes,
        progress: isCompleted || isSkipped
          ? 100
          : (isCurrent && sizeBytes > 0
              ? Math.min(99, Math.floor(currentUploadedBytes * 100 / sizeBytes))
              : Math.max(0, Math.min(99, Number(file?.progress || 0)))),
        uploaded: isSkipped ? 0 : isCompleted
          ? sizeBytes
          : Number(file?.uploaded ?? file?.uploaded_bytes ?? (isCurrent ? Math.min(sizeBytes, currentUploadedBytes) : 0)),
        speed_bytes_per_sec: task.status === 'processing' ? Number(file.speed_bytes_per_sec ?? (isCurrent ? currentSpeed : 0)) : 0,
        status: isSkipped ? 'skipped' : isCompleted ? 'completed' : (fileStatus || (isCurrent ? 'processing' : 'pending')),
      }
    })

    const uploadedFiles = (Array.isArray(task?.uploaded_files) ? task.uploaded_files : []).map((file) => ({
      relative_path: String(file?.relative_path || '').trim(),
      name: String(file?.name || file?.relative_path || '').trim(),
      size_bytes: Number(file?.size || file?.size_bytes || file?.uploaded_bytes || 0),
      status: 'completed',
    }))

    const failedFiles = (Array.isArray(task?.failed_files) ? task.failed_files : []).map((file) => ({
      relative_path: String(file?.relative_path || '').trim(),
      name: String(file?.name || file?.relative_path || '').trim(),
      size_bytes: Number(file?.size || file?.size_bytes || 0),
      uploaded: Number(file?.uploaded || file?.uploaded_bytes || 0),
      stage: String(file?.stage || 'upload').trim(),
      reason: String(file?.reason || file?.failure_reason || '失败').trim(),
    }))

    const title = selectedPaths.length === 1
      ? getBaseName(selectedPaths[0])
      : (String(metadata.source_label || '').trim() || getBaseName(sourceBasePath) || '上传任务')

    const subtitle = selectedDirCount > 0 ? `${selectedDirCount}个目录` : '上传任务'

    return {
      id: task?.id,
      task_type: task.task_type || metadata.task_kind,
      task_domain: task.task_domain || metadata.task_domain,
      status: task?.status,
      display_status: task?.display_status || task?.status,
      progress: clampActiveUploadPercent(transferredBytes + Number(uploadRuntime.skipped_bytes || 0), totalBytes, task?.display_status || task?.status, task?.progress || 0),
      current_step: task?.current_step,
      error_message: task?.error_message,
      created_at: task?.created_at,
      started_at: task?.started_at,
      completed_at: task?.completed_at,
      work_title: title,
      source_label: title,
      rjcode: '',
      output_path: finalOutputPath || targetPath,
      progress_log: Array.isArray(task?.progress_log) ? task.progress_log : [],
      upload_files: uploadFiles,
      uploaded_files: uploadedFiles,
      failed_files: failedFiles,
      verification_failures: Array.isArray(task?.verification_failures) ? task.verification_failures : [],
      source_lock_failures: Array.isArray(task?.source_lock_failures) ? task.source_lock_failures : [],
      upload_runtime: uploadRuntime,
      task_metadata: {
        ...metadata,
        source_action: isBaidu ? 'manual_baidu_netdisk_upload' : 'local_library_upload',
        source_root: sourceBasePath,
        target_path: targetPath,
        final_output_path: finalOutputPath || targetPath,
        total_bytes: totalBytes,
        selected_resource_count: uploadFiles.length,
        workbench_subtitle: subtitle,
        selected_resources: uploadFiles.map((file) => ({
          relative_path: file.relative_path,
          file_name: file.name,
          size_bytes: file.size_bytes,
        })),
      },
    }
  })
})

function getBaseName(value) {
  const normalized = String(value || '').trim().replace(/\\/g, '/').replace(/\/+$/, '')
  if (!normalized) return ''
  const parts = normalized.split('/')
  return parts[parts.length - 1] || ''
}
</script>
