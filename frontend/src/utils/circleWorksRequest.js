export function createCircleWorksRequests() {
  const active = new Map()

  return {
    has: key => active.has(key),
    invalidate(key, version) {
      const entry = active.get(key)
      if (entry) entry.version = Math.max(entry.version, version)
    },
    cancelExcept(key) {
      for (const [candidate, entry] of active) {
        if (candidate === key) continue
        entry.controller.abort()
        active.delete(candidate)
      }
    },
    request(key, version, load, minRevision = 0) {
      const current = active.get(key)
      if (current) {
        current.version = Math.max(current.version, version)
        current.minRevision = Math.max(current.minRevision, minRevision)
        return current.promise
      }

      const controller = new AbortController()
      const entry = { version, minRevision, controller, promise: null }
      entry.promise = Promise.resolve().then(async () => {
        while (!controller.signal.aborted) {
          const startedVersion = entry.version
          const startedMinRevision = entry.minRevision
          const result = await load(controller.signal)
          if (controller.signal.aborted) return
          // 只为请求发出后提高的版本要求补拉，避免服务端尚未发布时反复请求。
          if (startedVersion === entry.version && (startedMinRevision === entry.minRevision
            || Number(result.revision || 0) >= entry.minRevision)) {
            return { result, version: startedVersion }
          }
        }
      }).finally(() => {
        if (active.get(key) === entry) active.delete(key)
      })
      active.set(key, entry)
      return entry.promise
    },
    dispose() {
      for (const entry of active.values()) entry.controller.abort()
      active.clear()
    },
  }
}
