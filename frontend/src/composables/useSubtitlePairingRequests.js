import { computed, onScopeDispose, shallowReactive, watch } from 'vue'

export function subtitlePairingKey(info) {
  if (!info.subtitleDir) return ''
  return JSON.stringify([
    info.taskId || '',
    info.audioLibraryId || info.libraryId || '',
    info.folderPath || '',
    info.subtitleLibraryId || info.libraryId || '',
    info.subtitleDir
  ])
}

export function useSubtitlePairingRequests(contextKey, isLoading) {
  const requests = shallowReactive(new Map())
  const readyKey = computed(() => isLoading() ? '' : contextKey.value)
  const busy = computed(() => requests.has(contextKey.value))

  watch(() => requests.get(readyKey.value)?.deliver, deliver => {
    if (!deliver) return
    requests.delete(readyKey.value)
    deliver()
  }, { flush: 'post' })

  function start() {
    const key = readyKey.value
    if (!key || requests.has(key)) return null

    const isCurrent = () => key === readyKey.value && requests.has(key)
    const request = shallowReactive({ deliver: null })
    requests.set(key, request)
    return {
      isCurrent,
      publish(deliver) {
        if (!requests.has(key)) return false
        if (isCurrent()) return deliver()
        request.deliver = deliver
        return false
      },
      finish() {
        if (!request.deliver) requests.delete(key)
      }
    }
  }

  onScopeDispose(() => requests.clear())
  return { busy, start }
}
