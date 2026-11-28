export function shouldDeleteListedDownloadTask(task, isHistory) {
  return isHistory || (
    task?.status === 'waiting_manual'
    && task?.task_metadata?.source_action === 'yaas_download'
  )
}
