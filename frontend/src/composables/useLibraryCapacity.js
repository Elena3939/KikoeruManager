import { ref } from 'vue'
import { libraryApi } from '../api'

/**
 * 设置页库存容量：
 * - 本地库存：/library/browser/stats 里 health 带出的所在磁盘（Windows 盘符）/ 挂载卷（Linux）容量
 * - 群晖库存：/library/storage-info 返回的共享文件夹所属卷容量
 * 后端只认已保存的库存；未保存的新库存不请求，避免后端回退到第一个库存而显示错数据。
 */
export function useLibraryCapacity() {
  const capacityMap = ref({})
  const capacityLoading = ref(false)
  let requestSeq = 0

  function errorText(error) {
    return error?.response?.data?.detail || error?.message || '读取失败'
  }

  async function loadCapacity({ refresh = false } = {}) {
    const seq = ++requestSeq
    capacityLoading.value = true
    const next = {}
    let success = true
    try {
      const stats = await libraryApi.getStats(refresh)
      const items = Array.isArray(stats?.libraries) ? stats.libraries : []
      const remoteIds = []
      for (const item of items) {
        const id = item?.library_id
        if (!id) continue
        if (item.library_type === 'synology_filestation') {
          remoteIds.push(id)
          continue
        }
        const health = item.health || {}
        if (Number(health.total_size_bytes) > 0) {
          next[id] = {
            total_size_bytes: health.total_size_bytes,
            used_size_bytes: health.used_size_bytes,
            free_size_bytes: health.free_size_bytes,
            mount_point: health.mount_point
          }
        } else {
          success = false
          next[id] = { error: (health.errors && health.errors[0]) || (health.warnings && health.warnings[0]) || '无法读取磁盘容量' }
        }
      }
      await Promise.all(remoteIds.map(async (id) => {
        try {
          const info = await libraryApi.getStorageInfo(id)
          next[id] = {
            total_size_bytes: info.total_size_bytes,
            used_size_bytes: info.used_size_bytes,
            free_size_bytes: info.free_size_bytes,
            share_name: info.share_name
          }
        } catch (error) {
          success = false
          next[id] = { error: errorText(error) }
        }
      }))
      if (seq === requestSeq) capacityMap.value = next
      return success
    } catch (error) {
      console.warn('[Settings] 读取库存容量失败:', error)
      return false
    } finally {
      // 只采用最新一次请求的结果，避免连点刷新时旧响应覆盖新数据
      if (seq === requestSeq) {
        capacityLoading.value = false
      }
    }
  }

  return { capacityMap, capacityLoading, loadCapacity }
}
